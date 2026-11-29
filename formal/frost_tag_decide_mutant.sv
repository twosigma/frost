/*
 *    Copyright 2026 Two Sigma Open Source, LLC
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

/*
 *    Copyright (c) 2026 John Goodacre.
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

// Broken decisions for the mutation tasks of frost_tag_controller.sby, read
// in place of frost_tag_decide.sv. Each define breaks one rule, and the task
// that sets it must reach a violation of the controller's properties:
//   F_TAGCTL_MUTANT_DROP  a tagged write to a tag line with a clear root bit
//                         is dropped
//   F_TAGCTL_MUTANT_KEEP  a write leaves a set tag set
//   F_TAGCTL_MUTANT_LOSE  a modified tag line leaves the cache without being
//                         written to memory
//   F_TAGCTL_MUTANT_FOLD  a tag line is taken as all clear when its lower
//                         half is
//   F_TAGCTL_MUTANT_MISS  a read of a tag line that is in memory, not in the
//                         cache, is answered as clear instead of fetched
//   F_TAGCTL_MUTANT_FRESH  a tag line that is in memory is started all clear
//                         instead of read back
module frost_tag_decide #(  // verilog_lint: waive module-filename
    // Tags per memory line, and memory lines per tag line as a power of two.
    parameter  int unsigned GRANULES = 4,
    parameter  int unsigned POS_BITS = 7,
    localparam int unsigned Granules = GRANULES,
    localparam int unsigned LineBits = GRANULES << POS_BITS
) (
    // The operation: a write of i_wtag to, or a read of, the tags of memory
    // line i_pos of the tag line.
    input logic i_write,
    input logic [Granules-1:0] i_wtag,
    input logic [POS_BITS-1:0] i_pos,
    // The root bit of the operation's tag line.
    input logic i_root,
    // The tag-line cache entry of the operation's set. i_match: the entry's
    // address is the operation's tag line.
    input logic i_valid,
    input logic i_dirty,
    input logic i_match,
    input logic [LineBits-1:0] i_line,
    // The tags of line i_pos in i_line, and i_line with them replaced by
    // i_wtag.
    output logic [Granules-1:0] o_tags,
    output logic [LineBits-1:0] o_line,
    // Resolved from the root bit and the entry alone; o_rtag is a read's
    // answer and o_update writes o_line back to the entry.
    output logic o_done,
    output logic [Granules-1:0] o_rtag,
    output logic o_update,
    // Not resolved: the tag line comes from memory (o_fetch) or starts all
    // clear (o_install), and the occupant leaves as o_victim_* say.
    output logic o_fetch,
    output logic o_install,
    output logic o_victim_fold,
    output logic o_victim_write
);

  logic hit, occupied;
  assign hit = i_valid && i_match;
  assign occupied = i_valid && !i_match;

  assign o_tags = Granules'(i_line >> (32'(i_pos) * Granules));
  for (genvar p = 0; p < 2 ** POS_BITS; p++) begin : gen_pos
`ifdef F_TAGCTL_MUTANT_KEEP
    assign o_line[p*Granules+:Granules] = (i_pos != POS_BITS'(p)) ? i_line[p*Granules+:Granules] :
        (i_wtag | i_line[p*Granules+:Granules]);
`else
    assign o_line[p*Granules+:Granules] = (i_pos != POS_BITS'(p)) ? i_line[p*Granules+:Granules] :
        i_wtag;
`endif
  end

`ifdef F_TAGCTL_MUTANT_DROP
  assign o_done = hit || !i_root;
`elsif F_TAGCTL_MUTANT_MISS
  assign o_done = i_write ? (hit || (!i_root && i_wtag == '0)) : 1'b1;
`else
  assign o_done = i_write ? (hit || (!i_root && i_wtag == '0)) : (hit || !i_root);
`endif
  assign o_rtag   = (!i_write && i_root && hit) ? o_tags : '0;
  assign o_update = i_write && hit && (o_tags != i_wtag);
`ifdef F_TAGCTL_MUTANT_DROP
  assign o_install = 1'b0;
`elsif F_TAGCTL_MUTANT_FRESH
  assign o_install = !hit && (i_root || (i_write && i_wtag != '0));
`else
  assign o_install = i_write && !hit && !i_root && (i_wtag != '0);
`endif
`ifdef F_TAGCTL_MUTANT_MISS
  assign o_fetch = i_write && !hit && i_root;
`elsif F_TAGCTL_MUTANT_FRESH
  assign o_fetch = 1'b0;
`else
  assign o_fetch = !hit && i_root;
`endif
`ifdef F_TAGCTL_MUTANT_FOLD
  assign o_victim_fold = (o_fetch || o_install) && occupied && (i_line[LineBits/2-1:0] == '0);
  assign o_victim_write = (o_fetch || o_install) && occupied && (i_line[LineBits/2-1:0] != '0) &&
      i_dirty;
`elsif F_TAGCTL_MUTANT_LOSE
  assign o_victim_fold  = (o_fetch || o_install) && occupied && (i_line == '0);
  assign o_victim_write = 1'b0;
`else
  assign o_victim_fold  = (o_fetch || o_install) && occupied && (i_line == '0);
  assign o_victim_write = (o_fetch || o_install) && occupied && (i_line != '0) && i_dirty;
`endif

endmodule : frost_tag_decide
