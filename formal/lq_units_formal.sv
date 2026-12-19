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

// Each block has its own free inputs. No queue invariant is assumed.
module lq_units_formal #(
    parameter bit INCLUDE_LANES = 1'b1
);
  lq_issue_formal issue ();
  if (INCLUDE_LANES) begin : gen_lanes
    load_unit_formal lanes ();
  end
  lq_result_valid_prepare_formal results ();
  for (genvar cfg = 0; cfg < 4; cfg++) begin : gen_paths
    lq_capture_prepare_formal #(
        .L0(cfg[0]),
        .Forward(cfg[1])
    ) capture ();
  end
endmodule
