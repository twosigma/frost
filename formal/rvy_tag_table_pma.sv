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

// The PMA map of main memory with and without an RVY tag table, for every
// address. With RVY and the tag controller the top 1/128 of main memory is
// the controller's table and cached memory ends at its base; otherwise it
// ends at the top of main memory. Checked against limits written out here
// from the base and capacity:
//   - pma_cached_ok is exactly [DdrBase, limit);
//   - an address in the table is no kind of memory or device: no fetch, load,
//     store or atomic passes its PMA check there;
//   - the fetch next-page check is the fetch check of the page after;
//   - the Svpbmt alias names cached memory only, an NC or IO leaf is given
//     the alias exactly when its page is cached memory with an alias, and
//     one in the table takes an access fault at the walk;
//   - the store-issue page decoder (coherent_store_pma), which holds its own
//     copies of the boundary pages, equals pma_store_ok, or pma_atomic_ok for
//     an atomic, of the base plus a sign-extended 12-bit immediate.
// Combinational, so one BMC step covers every input.
module rvy_tag_table_pma (
    input logic [63:0] addr,
    input logic [riscv_pkg::PtePpnBits-1:0] ppn,
    input logic [1:0] pbmt,
    input logic [63:0] base,
    input logic [11:0] imm12,
    input logic atomic
);
  localparam int unsigned XLEN = riscv_pkg::XLEN;
`ifdef RVY_TAG_TABLE_EXPECTED
  localparam bit TableExpected = 1'b1;
`else
  localparam bit TableExpected = 1'b0;
`endif
  localparam longint unsigned Top = riscv_pkg::DdrBase + (64'd1 << riscv_pkg::DdrCapacityLog2Bytes);
  localparam longint unsigned Limit =
      TableExpected ? Top - (64'd1 << (riscv_pkg::DdrCapacityLog2Bytes - 7)) : Top;

  logic in_cached, in_table;
  assign in_cached = (addr >= riscv_pkg::DdrBase) && (addr < Limit);
  assign in_table  = (addr >= Limit) && (addr < Top);

  // The fetch check of the page after addr's (the all-ones page wraps to 0).
  logic [XLEN-1:0] next_page;
  assign next_page = {addr[XLEN-1:12], 12'b0} + 64'd4096;

  // Svpbmt: the address an alias names, and a leaf's page.
  logic [XLEN-1:0] real_addr, leaf_addr;
  logic leaf_cached, leaf_refused;
  assign real_addr = riscv_pkg::pbmt_alias_real(addr);
  assign leaf_addr = XLEN'({ppn, 12'h000});
  assign leaf_cached = (leaf_addr >= riscv_pkg::DdrBase) && (leaf_addr < Limit);
  // What an NC or IO leaf may not name: the table and, on a map with an alias,
  // everything above main memory to the end of the alias window.
  assign leaf_refused  = (leaf_addr >= Limit) &&
      (leaf_addr < Top + (riscv_pkg::PbmtAliasEnabled ? riscv_pkg::PbmtAliasOffset : 64'd0));

  // The store-issue decoder on a base and an S-immediate; an atomic has none.
  logic [XLEN-1:0] imm, effective;
  logic [12:0] page_sum;
  logic store_ok;
  assign imm = atomic ? '0 : {{(XLEN - 12) {imm12[11]}}, imm12};
  assign effective = base + imm;
  assign page_sum = {1'b0, base[11:0]} + {1'b0, imm[11:0]};
  coherent_store_pma store_pma (
      .i_base(base),
      .i_pm_mode(riscv_pkg::EnvcfgPmmOff),
      .i_effective_addr(effective),
      .i_imm_negative(imm[11]),
      .i_page_carry(page_sum[12]),
      .i_atomic(atomic),
      .o_pma_ok(store_ok)
  );

  always_comb begin
    p_table_selected : assert (riscv_pkg::RvyTagTable == TableExpected);
    p_limit : assert (riscv_pkg::PmaCachedLimit == Limit);
    p_cached_exact : assert (riscv_pkg::pma_cached_ok(addr) == in_cached);
    if (in_table) begin
      p_table_no_fetch : assert (!riscv_pkg::pma_fetch_ok(addr));
      p_table_no_data : assert (!riscv_pkg::pma_data_ok(addr) && !riscv_pkg::pma_store_ok(addr));
      p_table_no_atomic : assert (!riscv_pkg::pma_atomic_ok(addr));
      p_table_no_device : assert (!riscv_pkg::pma_device_ok(addr));
      p_table_no_alias : assert (!riscv_pkg::pma_pbmt_alias_ok(addr));
    end
    if (riscv_pkg::PmaUsesFrostMap)
      p_fetch_next_page :
      assert (riscv_pkg::pma_fetch_next_page_ok(addr) == riscv_pkg::pma_fetch_ok(next_page));
    if (riscv_pkg::pma_pbmt_alias_ok(addr))
      p_alias_names_cached : assert (riscv_pkg::pma_cached_ok(real_addr));
    p_alias_exact :
    assert (riscv_pkg::pma_pbmt_alias_ok(
        addr
    ) == (riscv_pkg::PbmtAliasEnabled && addr[riscv_pkg::PbmtAliasBit] &&
          (real_addr >= riscv_pkg::DdrBase) && (real_addr < riscv_pkg::PbmtAliasCoverLimit)));
    p_alias_cover_cached : assert (riscv_pkg::PbmtAliasCoverLimit <= Limit);
    if (pbmt != riscv_pkg::PbmtPma) begin
      // A leaf that is not cached memory keeps its PPN. It takes an access
      // fault here exactly when it is in the table, main memory without an
      // alias, or names the alias window or the addresses below it.
      if (!leaf_cached)
        p_leaf_outside :
        assert (riscv_pkg::pbmt_leaf_ppn(
            ppn, pbmt
        ) == ppn && riscv_pkg::pbmt_leaf_access_fault(
            ppn, pbmt, 2'd0
        ) == leaf_refused);
      // A cached leaf takes the alias, which then passes the alias check, or
      // faults where no alias exists.
      if (leaf_cached && !riscv_pkg::pbmt_leaf_access_fault(ppn, pbmt, 2'd0))
        p_leaf_alias :
        assert (riscv_pkg::pma_pbmt_alias_ok(
            XLEN'({riscv_pkg::pbmt_leaf_ppn(ppn, pbmt), 12'h000})
        ));
    end
    if (riscv_pkg::PmaUsesFrostMap)
      p_store_decoder :
      assert (store_ok == (atomic ? riscv_pkg::pma_atomic_ok(
          effective
      ) : riscv_pkg::pma_store_ok(
          effective
      )));
  end
endmodule
