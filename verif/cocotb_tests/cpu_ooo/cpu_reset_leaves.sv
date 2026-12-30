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

// Select the core reset distribution for the directed warm reset tests.
// cpu_tb exposes the same instruction feed for each configuration.
module cpu_reset_leaves;
  /* verilator lint_off DEFPARAM */
  // verilog_lint: waive forbid-defparam
  defparam cpu_tb.device_under_test.RESET_LEAVES = 1'(`TEST_RESET_LEAVES);
  // verilog_lint: waive forbid-defparam
  defparam cpu_tb.device_under_test.RESET_ASYNC_SET = 1'(`TEST_RESET_ASYNC_SET);
  /* verilator lint_on DEFPARAM */
endmodule

bind cpu_tb cpu_reset_leaves reset_distribution ();
