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

module ptw_pbmt_alias_ref #(
    parameter bit ExpectAlias = 1'b1
) (
    input logic [riscv_pkg::XLEN-1:0] i_addr,
    input logic i_io
);
  localparam int unsigned PpnLsb = riscv_pkg::Sv39PageOffsetBits;
  localparam int unsigned PpnMsb = PpnLsb + riscv_pkg::PtePpnBits - 1;
  localparam int unsigned VpnFieldBits = riscv_pkg::Sv39VpnFieldBits;
  // At 1 and 2 GiB the tag table shortens the aliased DDR range. The
  // refused window still includes the corresponding hole above the alias.
  // On larger maps the top 2 GiB of DDR have no alias at all.
  localparam logic [riscv_pkg::XLEN-1:0] WindowLimit =
      riscv_pkg::DdrCapacityLog2Bytes <= 31 ? riscv_pkg::DdrLimit : riscv_pkg::DdrCapacityBytes;
  localparam logic [riscv_pkg::XLEN-1:0] RefusedBase = !ExpectAlias ? riscv_pkg::DdrBase :
      WindowLimit < riscv_pkg::PmaCachedLimit ? WindowLimit : riscv_pkg::PmaCachedLimit;
  localparam logic [riscv_pkg::XLEN-1:0] RefusedEnd =
      ExpectAlias ? WindowLimit + riscv_pkg::PbmtAliasOffset : riscv_pkg::DdrLimit;

  wire alias_hit = riscv_pkg::pma_pbmt_alias_ok(i_addr);
  wire [1:0] pbmt = i_io ? riscv_pkg::PbmtIo : riscv_pkg::PbmtNc;
  wire [2:0] leaf_matches;
  wire [2:0] fault_witness;

  for (genvar level = 0; level < 3; level++) begin : gen_leaf
    localparam int unsigned OffsetBits = PpnLsb + VpnFieldBits * level;
    localparam logic [riscv_pkg::XLEN-1:0] LeafBytes = riscv_pkg::XLEN'(1) << OffsetBits;
    // Zero the page offset and the low PPN fields required by Sv39 alignment.
    wire [riscv_pkg::XLEN-1:0] leaf_base = riscv_pkg::XLEN'({
      i_addr[PpnMsb:OffsetBits], {OffsetBits{1'b0}}
    });
    wire [riscv_pkg::PtePpnBits-1:0] ppn = leaf_base[PpnMsb:PpnLsb];
    wire [riscv_pkg::PtePpnBits-1:0] leaf_ppn = riscv_pkg::pbmt_leaf_ppn(ppn, pbmt);
    wire access_fault = riscv_pkg::pbmt_leaf_access_fault(ppn, pbmt, 2'(level));
    // Compare half-open byte ranges at XLEN so the leaf end can be 2**56.
    wire [riscv_pkg::XLEN-1:0] leaf_end = leaf_base + LeafBytes;
    wire refused = (leaf_base < RefusedEnd) && (leaf_end > RefusedBase);
    // The response translates the first page even when the leaf as a
    // whole faults. A 1 GiB leaf can start below the table and reach it.
    wire mapped = (leaf_base >= riscv_pkg::DdrBase) && (leaf_base < RefusedBase);
    wire [riscv_pkg::XLEN-1:0] answer = mapped ? leaf_base + riscv_pkg::PbmtAliasOffset : leaf_base;
    assign leaf_matches[level] = (access_fault == refused) && (leaf_ppn == answer[PpnMsb:PpnLsb]);
    // Enabled maps fault on a leaf naming the alias window. With no alias,
    // a superpage witness must miss the range with the next smaller leaf.
    wire smaller_misses = (leaf_base + (LeafBytes >> VpnFieldBits)) <= RefusedBase;
    assign fault_witness[level] = access_fault &&
        (ExpectAlias ? alias_hit : (level == 0 || smaller_misses));
  end

  always_comb begin
    p_leaf_4k : assert (leaf_matches[0]);
    p_leaf_2m : assert (leaf_matches[1]);
    p_leaf_1g : assert (leaf_matches[2]);
  end

  if (ExpectAlias) begin : gen_alias
    logic [riscv_pkg::XLEN-1:0] real_addr;
    logic expected;
    always_comb begin
      real_addr = i_addr;
      real_addr[riscv_pkg::PbmtAliasBit] = 1'b0;
      expected = i_addr[riscv_pkg::PbmtAliasBit] && (real_addr >= riscv_pkg::DdrBase) &&
          (real_addr < RefusedBase);
      p_alias_range_exact : assert (riscv_pkg::PbmtAliasEnabled && alias_hit == expected);
      c_nc_4k : cover (fault_witness[0] && !i_io);
      c_io_4k : cover (fault_witness[0] && i_io);
      c_nc_2m : cover (fault_witness[1] && !i_io);
      c_io_2m : cover (fault_witness[1] && i_io);
      c_nc_1g : cover (fault_witness[2] && !i_io);
      c_io_1g : cover (fault_witness[2] && i_io);
    end
  end else begin : gen_no_alias
    always_comb begin
      p_no_alias :
      assert (riscv_pkg::DdrCapacityLog2Bytes == 28 && !riscv_pkg::PbmtAliasEnabled && !alias_hit);
      c_fault_4k : cover (fault_witness[0]);
      c_fault_2m : cover (fault_witness[1]);
      c_fault_1g : cover (fault_witness[2]);
    end
  end
endmodule
