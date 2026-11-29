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

// Infinite bounds: the capability CSRs (rvy_csr_caps, code_addr_valid) test a
// capability's bounds for infinite with E == CAP_MAX_E (52); the PCC check
// (riscv_pkg::ypcc_chk) uses the exact definition, base 0 and top >= 2^64.
// For every address and every metadata word that passes integrity, the two
// tests agree, both on riscv_pkg's decode and on the reference transcription
// of the specification. There are no assumptions. The covers show each side
// reached: infinite bounds with top above and at 2^64, E = 51 with base 0,
// a finite exponent with top at or above 2^64 (so the base test matters), and
// E = 52 on malformed metadata (where neither test is used: no tag survives
// on a malformed capability).
module rvy_inf_equiv (
    input logic [63:0] addr,
    input logic [63:0] meta
);
  rvy_cap_reference::ref_bounds_t ref_b;
  riscv_pkg::ydrv_t d;
  riscv_pkg::ybounds_t b;
  riscv_pkg::ypcc_t p;
  riscv_pkg::ypcc_chk_t c;
  logic e_max, exact_inf, ref_exact_inf;
  assign ref_b = rvy_cap_reference::ref_decode(addr, meta);
  assign d = riscv_pkg::yderive(meta);
  assign b = riscv_pkg::ybounds(addr, meta, d);
  assign p = '{meta: meta, drv: d, ctag: 1'b1};
  assign c = riscv_pkg::ypcc_chk(addr, p);
  assign e_max = (d.e == 6'(riscv_pkg::YMaxE));
  assign exact_inf = (b.base == '0) && b.top[64];
  assign ref_exact_inf = (ref_b.base == '0) && ref_b.top[64];

  always_comb begin
    if (!d.malformed) begin
      p_e52_iff_exact : assert (e_max == exact_inf);
      p_e52_iff_pcc_inf : assert (e_max == c.infinite);
    end
    if (!ref_b.mal) begin
      p_ref_e52_iff_exact : assert ((ref_b.e == 6'd52) == ref_exact_inf);
    end
    c_inf_e52 : cover (!d.malformed && e_max && exact_inf && (b.top != {1'b1, 64'd0}));
    c_inf_top_exact : cover (!d.malformed && e_max && (b.top == {1'b1, 64'd0}));
    c_e51_base0 : cover (!d.malformed && (d.e == 6'd51) && (b.base == '0));
    c_finite_top_wraps : cover (!d.malformed && !e_max && b.top[64]);
    c_malformed_e52 : cover (d.malformed && e_max);
  end
endmodule : rvy_inf_equiv
