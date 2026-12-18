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

// With translation off (Bare), the IMMU's ports must equal the reference for
// every PC: PA0 is the PC's physical-address slice, PA1 the address of the next 4-byte
// word, the fault flags come from riscv_pkg::fetch_verdict, and the remaining
// flags are constant. Word 1's fault is also checked against pma_fetch_ok of
// the next page itself, computed with the incrementer that
// riscv_pkg::pma_fetch_next_page_ok avoids.
// The XLEN 32 and 72 variants check only Bare behavior and the PC's
// conversion to riscv_pkg::XLEN, not Sv39 translation at those widths.
module immu_bare_formal #(
    parameter int unsigned XLEN = riscv_pkg::XLEN
) (
    input logic [XLEN-1:0] pc
);
  logic [riscv_pkg::PhysAddrBits-1:0] pa0, pa1;
  logic [riscv_pkg::PhysAddrBits-1:0] reference_pa1;
  logic pa_valid, fault0, fault1, page0, page1, line_after_ok, split_tier;
  logic fault0_early, split_tier_early;
  logic [riscv_pkg::XLEN-1:0] package_pc;
  riscv_pkg::fetch_verdict_t reference_verdict;
  logic [riscv_pkg::XLEN-1:0] next_page_pc;
  assign package_pc = riscv_pkg::XLEN'(pc);
  assign reference_pa1 = {package_pc[riscv_pkg::PhysAddrBits-1:2] + 1'b1, 2'b00};
  assign reference_verdict = riscv_pkg::fetch_verdict(package_pc);
  // The 52-bit page number wraps, as in pma_fetch_next_page_ok.
  assign next_page_pc = {package_pc[riscv_pkg::XLEN-1:12] + 1'b1, 12'h000};

  immu #(
      .XLEN(XLEN)
  ) dut (
      .i_clk(1'b0),
      .i_rst(1'b0),
      .i_active(1'b0),
      .i_priv_u(1'b0),
      .i_tlb_invalidate(1'b0),
      .i_tlb_flush('0),
      .i_asid('0),
      .i_pc(pc),
      .i_pc_page_cross(&pc[11:2]),
      .o_pa0(pa0),
      .o_pa1(pa1),
      .o_split_hint(),
      .o_pa_valid(pa_valid),
      .o_fault0(fault0),
      .o_fault0_page(page0),
      .o_fault1(fault1),
      .o_fault1_page(page1),
      .o_split_tier(split_tier),
      .o_fault0_early(fault0_early),
      .o_split_tier_early(split_tier_early),
      .o_line_after_ok(line_after_ok),
      .i_walk_req_ready(1'b0),
      .i_walk_resp_valid(1'b0),
      .i_walk_resp('0)
  );

  always_comb begin
    p_bare_pa0_matches_original : assert (pa0 == package_pc[riscv_pkg::PhysAddrBits-1:0]);
    p_bare_pa1_matches_original : assert (pa1 == reference_pa1);
    p_bare_fault0_matches_original : assert (fault0 == reference_verdict.bare_fault0);
    p_bare_early_steering_exact : assert ({fault0_early, split_tier_early} == {fault0, split_tier});
    p_bare_fault1_matches_original : assert (fault1 == reference_verdict.bare_fault1);
    p_bare_fault1_matches_next_page_pma :
    assert (fault1 == (reference_verdict.straddle ? !riscv_pkg::pma_fetch_ok(
        next_page_pc
    ) : !riscv_pkg::pma_fetch_ok(
        package_pc
    )));
    p_bare_split_exact :
    assert (split_tier == (reference_verdict.straddle && !fault0 && !fault1 &&
        (riscv_pkg::pma_cached_ok(
        package_pc
    ) != riscv_pkg::pma_cached_ok(
        next_page_pc
    ))));
    p_bare_flags_match_original : assert (pa_valid && !page0 && !page1 && line_after_ok);
  end
endmodule
