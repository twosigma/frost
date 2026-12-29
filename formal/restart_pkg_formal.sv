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

module restart_pkg_formal (
    input logic clk,
    fp,
    fetch,
    illegal
);
  import riscv_pkg::*;
  from_id_to_ex_t d;
  logic [2:0] checks;
  logic [1:0] ok;
  always_comb begin
    d = '0;
    d.insn_bits = fp ? 32'h42055457 : 32'h42056857;
    d.instruction = instr_t'(d.insn_bits);
    d.instruction_operation = fp ? VARITH_F : VARITH_X;
    d.is_fp_instruction = fp;
    d.is_fetch_fault = fetch;
    d.is_illegal_instruction = illegal;
    checks = vector_exception_checks(d, 1, 256);
    ok = vector_restart_ok(d.insn_bits);
  end
  always @(posedge clk) begin
    assert (!ok[0]);
    assert (checks == ((fetch || illegal) ? 0 : 7));
    assert (vector_restart_forbidden(d, 1, 256) == checks[2]);
    if (!fp) assert (vector_restart_forbidden(d, 0, 256) == !(fetch || illegal));
    cover (fp && checks[2]);
    cover (!fp && checks[2]);
    cover (fetch && !illegal);
    cover (!fetch && illegal);
  end
endmodule
