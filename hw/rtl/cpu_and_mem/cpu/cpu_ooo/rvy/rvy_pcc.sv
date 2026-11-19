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
 * RVY program counter capability (PCC) state.
 *
 * PCC's address is the PC, which the front end and the ROB already carry.
 * This module holds the rest of it (riscv_pkg::ypcc_t: the metadata, its
 * derived fields and the capability tag) in two copies:
 *   - the architectural PCC, the value at commit;
 *   - the speculative PCC beside the fetch PC, which the front end fetches
 *     and decodes under.
 *
 * Both reset to the Infinite capability. A full flush (trap, xRET, fence
 * recovery) restarts the front end from architectural state, so it restores
 * the speculative copy from the architectural one.
 *
 * Nothing writes the metadata yet: capability jumps, traps and returns add
 * the writers and the fetch checks add the readers.
 */
module rvy_pcc (
    input  logic             i_clk,
    input  logic             i_rst,
    input  logic             i_flush_all,
    output riscv_pkg::ypcc_t o_spec_pcc,
    output riscv_pkg::ypcc_t o_arch_pcc
);
  riscv_pkg::ypcc_t arch_pcc_q;
  riscv_pkg::ypcc_t spec_pcc_q;

  always_ff @(posedge i_clk) begin
    if (i_rst) arch_pcc_q <= riscv_pkg::YPccRoot;
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) spec_pcc_q <= riscv_pkg::YPccRoot;
    else if (i_flush_all) spec_pcc_q <= arch_pcc_q;
  end

  assign o_arch_pcc = arch_pcc_q;
  assign o_spec_pcc = spec_pcc_q;
endmodule : rvy_pcc
