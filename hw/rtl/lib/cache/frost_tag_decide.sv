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

/*
 * frost_tag_decide: what one line operation does to one tag line.
 *
 * frost_tag_controller keeps the capability tags of main memory in tag lines.
 * A tag line holds the tags of 2**POS_BITS memory lines, GRANULES tags each,
 * the tags of line i_pos at bit i_pos * GRANULES; with 128 lines of 64 bytes
 * it is itself one memory line. A root bit per tag line says whether the tag
 * line can hold a set tag; a clear root bit means every tag in it is clear
 * and neither the tag-line cache nor memory is consulted for it.
 *
 * This module is the controller's decision for one operation, a read or a
 * write of the tags of one memory line, from the root bit of its tag line and
 * the tag-line cache entry of its set. It has no state. The rules:
 *
 *   read,  root clear             the tags are clear
 *   read,  entry holds the line   the tags are the entry's
 *   write, root clear, no tag     nothing to record
 *   write, entry holds the line   the entry takes the written tags
 *   write, root clear, a tag set  a new all-clear tag line takes the tags
 *   otherwise                     the tag line is read from memory first
 *
 * A new or fetched tag line takes the entry of its set. An occupant that is
 * another tag line leaves first: one with every tag clear has its root bit
 * cleared and is not written to memory, a modified one is written to memory,
 * and an unmodified one is dropped.
 */
module frost_tag_decide #(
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
    assign o_line[p*Granules+:Granules] = (i_pos != POS_BITS'(p)) ? i_line[p*Granules+:Granules] :
        i_wtag;
  end

  assign o_done = i_write ? (hit || (!i_root && i_wtag == '0)) : (hit || !i_root);
  assign o_rtag = (!i_write && i_root && hit) ? o_tags : '0;
  assign o_update = i_write && hit && (o_tags != i_wtag);
  assign o_install = i_write && !hit && !i_root && (i_wtag != '0);
  assign o_fetch = !hit && i_root;
  assign o_victim_fold = (o_fetch || o_install) && occupied && (i_line == '0);
  assign o_victim_write = (o_fetch || o_install) && occupied && (i_line != '0) && i_dirty;

endmodule : frost_tag_decide
