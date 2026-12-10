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

// Test-only refusal at both sides of the array update handshake. Releasing
// the force restores the production drivers without duplicating their logic.
module coherence_l1d_eviction_stall;
  logic refuse = 1'b0;
  always_comb begin
    if (refuse) begin
      force coherence_l1d.update_ready = 1'b0;
      force coherence_l1d.array.i_update_valid = 1'b0;
    end else begin
      release coherence_l1d.update_ready;
      release coherence_l1d.array.i_update_valid;
    end
  end
endmodule
bind coherence_l1d coherence_l1d_eviction_stall eviction_stall ();
