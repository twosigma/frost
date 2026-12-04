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

// A broken capability-tag merge for mutation tasks: only the first byte
// strobe of a granule counts as touching it. A task that reads this file in
// place of cache_tag_merge.sv must be able to violate the tag properties of
// the design built on the primitive.
module cache_tag_merge #(  // verilog_lint: waive module-filename
    parameter  int unsigned LINE_BYTES = 32,
    localparam int unsigned Granules   = LINE_BYTES / 16
) (
    input  logic [  Granules-1:0] i_old,
    input  logic [  Granules-1:0] i_wtag,
    input  logic [LINE_BYTES-1:0] i_wstrb,
    output logic [  Granules-1:0] o_touched,
    output logic [  Granules-1:0] o_merged
);
  for (genvar g = 0; g < int'(Granules); g++) begin : gen_granule
    assign o_touched[g] = i_wstrb[g*16];
    assign o_merged[g]  = o_touched[g] ? i_wtag[g] : i_old[g];
  end
endmodule : cache_tag_merge
