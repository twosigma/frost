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

// Shared block. The entry edge samples the arm tag, the next edge compares it.
logic [TAG_BITS-1:0] saved68;
logic [2:0] step68;
always @(posedge i_clk) begin
  if (i_rst) step68 <= 0;
  else begin
    step68 <= 0;
    case (step68)
      0:
      if (start68 && !i_own_fault && request68[TAG_BITS-1]) begin
        saved68 <= request68;
        step68  <= 1;
      end
      1:
      if (fresh68 && tag68 == saved68 && i_head_valid && i_head_tag == saved68) begin
        if (trap68 && !i_home_live && !i_commit_valid) step68 <= 4;
        else if (!i_own_fault && i_commit_valid && i_commit_tag == saved68 && i_home_live)
          step68 <= 2;
        else if (!i_commit_valid && !i_own_fault) step68 <= 1;
      end
      2: if (done68 && tag68 == saved68 && i_home_live && !i_own_fault) step68 <= 3;
      3: if (done68 && tag68 == saved68 && !i_own_fault) step68 <= i_home_live ? 3 : 5;
      4: c_fault_exit : cover (idle68);
      5: c_retire_exit : cover (idle68);
      default: step68 <= 0;
    endcase
  end
end
