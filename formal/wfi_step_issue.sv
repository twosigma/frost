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

// Check the path from completed single step through the wrapper's recovery
// hold to the load queue. The implication also covers an empty scalar SQ,
// a clear atomic start hold and arbitrary vector drain duration.
module wfi_step_issue (
    input logic i_step_done,
    input logic i_mem_bus_busy,
    input logic i_read_en,
    input logic i_amo_launch
);
  always_comb begin
    if (i_step_done) begin
      p_step_busy : assert (i_mem_bus_busy);
      p_step_no_read : assert (!i_read_en);
      p_step_no_amo : assert (!i_amo_launch);
    end
  end
endmodule

bind cpu_ooo wfi_step_issue step_issue (
    .i_step_done(step_done_q),
    .i_mem_bus_busy(u_tomasulo.u_lq.i_mem_bus_busy),
    .i_read_en(lq_mem_read_en),
    .i_amo_launch(u_tomasulo.u_lq.amo_launch)
);
