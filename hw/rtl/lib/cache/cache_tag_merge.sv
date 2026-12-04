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
 * cache_tag_merge: the capability-tag clearing rule for one strobed line write.
 *
 * RVY keeps one tag bit per 16-byte granule. A granule with any byte strobe
 * takes the supplied write tag; an untouched granule retains its old tag.
 * A write of ordinary data supplies a zero write tag, so it clears the tag of
 * every granule it touches; a capability store supplies the stored tag with
 * all sixteen strobes of its granule. Every place in the coherent hierarchy
 * that merges written bytes into a held sector or line uses this module for
 * the tags, and every array that writes by byte enable takes its per-granule
 * tag write enable from o_touched.
 */
module cache_tag_merge #(
    parameter  int unsigned LINE_BYTES = 32,
    localparam int unsigned Granules   = LINE_BYTES / 16
) (
    input  logic [  Granules-1:0] i_old,
    input  logic [  Granules-1:0] i_wtag,
    input  logic [LINE_BYTES-1:0] i_wstrb,
    output logic [  Granules-1:0] o_touched,
    output logic [  Granules-1:0] o_merged
);

`ifndef SYNTHESIS
  initial begin
    if ((LINE_BYTES < 16) || (LINE_BYTES % 16 != 0))
      $fatal(1, "cache_tag_merge: LINE_BYTES must be a multiple of 16");
  end
`endif

  for (genvar g = 0; g < int'(Granules); g++) begin : gen_granule
    assign o_touched[g] = |i_wstrb[g*16+:16];
    assign o_merged[g]  = o_touched[g] ? i_wtag[g] : i_old[g];
  end

endmodule : cache_tag_merge
