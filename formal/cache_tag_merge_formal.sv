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

// The merge primitive against a byte-by-byte reference of the clearing rule.
// With MUTANT defined the reference honours only the first strobe of each
// granule; the mutant task covers a difference between it and the primitive,
// which shows the comparison can tell the two rules apart.
module cache_tag_merge_formal #(
    parameter int unsigned LINE_BYTES = 32
) (
    input logic [LINE_BYTES/16-1:0] old_tags,
    input logic [LINE_BYTES/16-1:0] wtag,
    input logic [   LINE_BYTES-1:0] wstrb
);
  localparam int unsigned Granules = LINE_BYTES / 16;

  logic [Granules-1:0] touched, merged;
  cache_tag_merge #(
      .LINE_BYTES(LINE_BYTES)
  ) dut (
      .i_old(old_tags),
      .i_wtag(wtag),
      .i_wstrb(wstrb),
      .o_touched(touched),
      .o_merged(merged)
  );

  logic [Granules-1:0] ref_tags, ref_touched;
  always_comb begin
    ref_tags = old_tags;
    ref_touched = '0;
    for (int unsigned b = 0; b < LINE_BYTES; b++) begin
`ifdef MUTANT
      if (wstrb[b] && (b % 16 == 0)) begin
`else
      if (wstrb[b]) begin
`endif
        ref_tags[b/16] = wtag[b/16];
        ref_touched[b/16] = 1'b1;
      end
    end
  end

  always_comb begin
`ifdef MUTANT
    c_mutant_merged_differs : cover (merged != ref_tags);
    c_mutant_touched_differs : cover (touched != ref_touched);
`else
    p_merged_is_rule : assert (merged == ref_tags);
    p_touched_is_rule : assert (touched == ref_touched);
    if (wtag == '0) p_data_write_never_sets : assert ((merged & ~old_tags) == '0);
    if (wstrb == '0) p_no_strobe_no_change : assert (merged == old_tags);
`endif
  end
endmodule : cache_tag_merge_formal
