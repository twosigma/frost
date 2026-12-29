#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""Tests for the RTL physical address-width, Svpbmt alias, and DMA window contract."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PERF_MODELING = REPO_ROOT / "perf-modeling"


def _load(relative: str, name: str) -> Any:
    path = PERF_MODELING / relative
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    original_path = sys.path.copy()
    sys.path.insert(0, str(PERF_MODELING))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = original_path
    return module


contract = _load("phys_addr_contract.py", "frost_phys_addr_contract_test")
perf_model = _load("frost_perf_model.py", "frost_perf_model_addr_contract_test")


@pytest.mark.parametrize(
    "c, alias_enabled, alias_bit, cover_limit, fault_limit, direct_bits, rtl_bits",
    [
        (29, False, 30, 0x8000_0000, 0xA000_0000, 32, 32),
        (30, True, 30, 0xC000_0000, 0x1_0000_0000, 32, 32),
        (31, True, 32, 0x1_0000_0000, 0x2_0000_0000, 32, 33),
        (32, True, 32, 0x1_0000_0000, 0x2_0000_0000, 33, 33),
        (36, True, 36, 0x10_0000_0000, 0x20_0000_0000, 37, 37),
        (37, True, 37, 0x20_0000_0000, 0x40_0000_0000, 38, 38),
    ],
)
def test_standard_frost_map_width_and_alias_table(
    c: int,
    alias_enabled: bool,
    alias_bit: int,
    cover_limit: int,
    fault_limit: int,
    direct_bits: int,
    rtl_bits: int,
) -> None:
    """Standard map matches riscv_pkg.sv across c=29,30,31,32,36,37."""
    spec = contract.MemoryMapSpec(map_type="standard_frost", ddr_bytes=1 << c)
    assert spec.pma_uses_frost_map is True
    assert spec.pbmt_alias_enabled is alias_enabled
    assert spec.pbmt_alias_bit == alias_bit
    assert spec.pbmt_alias_cover_limit == cover_limit
    assert spec.pbmt_fault_limit == fault_limit
    assert spec.direct_phys_addr_bits == direct_bits
    assert spec.phys_addr_bits == rtl_bits

    # Documented baseline scope: SocConfig.phys_addr_bits computes the direct PMA
    # width only (32 bits at 2 GiB vs 33 in RTL) until matched replay updates
    # frost_perf_model.py together with its pinned ci_baseline.json digest.
    soc = perf_model.SocConfig(ddr_bytes=1 << c)
    assert soc.phys_addr_bits == direct_bits


def test_relocated_small_custom_and_largest_maps_never_acquire_spurious_aliases() -> (
    None
):
    """Relocated, small, modified-device, custom, and 56-bit maps disable aliases."""
    # Relocated DDR at matching 2 GiB size must NOT acquire Svpbmt alias.
    relocated = contract.MemoryMapSpec(
        map_type="standard_frost", ddr_base=0x1_0000_0000, ddr_bytes=1 << 31
    )
    assert not relocated.pma_uses_frost_map
    assert not relocated.pbmt_alias_enabled
    assert relocated.phys_addr_bits == 33
    assert relocated.translate_ddr_pbmt_nc_io(0x1_0000_0000) is None

    # Small standard map (c=29, 512 MiB) disables Svpbmt alias even at standard base.
    small = contract.MemoryMapSpec(map_type="standard_frost", ddr_bytes=1 << 29)
    assert small.pma_uses_frost_map
    assert not small.pbmt_alias_enabled
    assert small.phys_addr_bits == 32
    assert small.translate_ddr_pbmt_nc_io(0x8000_0000) is None

    # Modified device geometry breaks PmaUsesFrostMap.
    modified_dev = contract.MemoryMapSpec(
        map_type="standard_frost", ddr_bytes=1 << 31, pma_device0_bytes=0x4_0000
    )
    assert not modified_dev.pma_uses_frost_map
    assert not modified_dev.pbmt_alias_enabled
    assert modified_dev.phys_addr_bits == 32

    # Explicit custom_direct map never acquires aliases even with standard bases.
    custom = contract.MemoryMapSpec(map_type="custom_direct", ddr_bytes=1 << 31)
    assert not custom.pma_uses_frost_map
    assert not custom.pbmt_alias_enabled
    assert custom.phys_addr_bits == 32

    # Largest supported external physical limit (56-bit fabric).
    max_ext = contract.MemoryMapSpec(
        map_type="custom_direct",
        ddr_bytes=1 << 37,
        extra_pma_limit=1 << contract.MAX_EXTERNAL_PHYS_ADDR_BITS,
    )
    assert not max_ext.pbmt_alias_enabled
    assert max_ext.phys_addr_bits == 56
    assert max_ext.fabric_addressable((1 << 56) - 1)
    assert not max_ext.fabric_addressable(1 << 56)


@pytest.mark.parametrize("c", [30, 31, 32, 36, 37])
def test_last_legal_first_excluded_wrap_and_fetch_pte_separation(c: int) -> None:
    """Verify last legal, first excluded, alias wrap, and fetch/PTE vs fabric width."""
    spec = contract.MemoryMapSpec(map_type="standard_frost", ddr_bytes=1 << c)
    # Last legal aliased DDR byte and first excluded byte.
    last_aliased = spec.pbmt_alias_cover_limit - 1
    first_excluded = spec.pbmt_alias_cover_limit
    alias_pa = spec.translate_ddr_pbmt_nc_io(last_aliased)
    assert alias_pa == (last_aliased | spec.pbmt_alias_offset)
    assert spec.fabric_addressable(alias_pa)
    assert spec.in_alias_window(alias_pa)
    # Alias PA is fabric-addressable, but raw fetch / untranslated / PTE-own-PPN faults.
    assert not spec.raw_fetch_or_pte_own_ppn_allowed(alias_pa)

    # First excluded address at PbmtAliasCoverLimit faults for NC/IO translation.
    assert spec.translate_ddr_pbmt_nc_io(first_excluded) is None
    assert spec.in_pbmt_fault_window(first_excluded)
    if c >= 32:
        # For c>=32, [2^c, 2^c + 2 GiB) is still cached DDR (legal direct fetch/PTE),
        # while NC/IO translation there is refused.
        assert spec.in_ddr(first_excluded)
        assert spec.raw_fetch_or_pte_own_ppn_allowed(first_excluded)
    elif c == 31:
        # For c=31, [0x1_0000_0000, 0x1_8000_0000) is an unmapped gap inside 33 bits.
        assert spec.fabric_addressable(first_excluded)
        assert not spec.in_ddr(first_excluded)
        assert not spec.raw_fetch_or_pte_own_ppn_allowed(first_excluded)

    # Alias boundary wrap: last legal alias byte vs first byte past PbmtFaultLimit.
    last_alias_byte = spec.pbmt_fault_limit - 1
    first_past_alias = spec.pbmt_fault_limit
    assert spec.in_alias_window(last_alias_byte)
    assert spec.fabric_addressable(last_alias_byte)
    assert not spec.in_alias_window(first_past_alias)
    assert not spec.fabric_addressable(first_past_alias)


def test_dma_window_32bit_and_33bit_reject_alias_high_bits_and_overflow() -> None:
    """Separate 32-bit minimum-width and 33-bit Svpbmt-width 2 GiB DMA controls."""
    base = 0x8000_0000
    cap_2g = 1 << 31
    end = base + cap_2g
    src, dst, status = end - 96, end - 64, end - 32
    low_sentinel_addr = base + 0x40
    spec_2g = contract.MemoryMapSpec(map_type="standard_frost", ddr_bytes=cap_2g)
    cpu_alias_addr = spec_2g.translate_ddr_pbmt_nc_io(low_sentinel_addr)
    assert cpu_alias_addr == 0x1_8000_0040
    assert spec_2g.fabric_addressable(cpu_alias_addr)

    for addr_width in (32, 33):
        # Last aligned in-window copy succeeds at both 32-bit and 33-bit port widths.
        ok = contract.check_dma_transfer_contract(
            aperture_base=base,
            aperture_bytes=cap_2g,
            addr_width=addr_width,
            src=src,
            dst=dst,
            status_addr=status,
            length=32,
        )
        assert ok.accepted, (addr_width, ok.reason)

        # Legal CPU Svpbmt alias (0x1_8000_0040) shares low 32 bits with low_sentinel_addr
        # and fits in 33 bits, yet MUST NOT become an authorized DMA aperture.
        for bad_src, bad_dst, bad_status in (
            (src, cpu_alias_addr, status),
            (cpu_alias_addr, dst, status),
            (src, dst, cpu_alias_addr),
        ):
            rej = contract.check_dma_transfer_contract(
                aperture_base=base,
                aperture_bytes=cap_2g,
                addr_width=addr_width,
                src=bad_src,
                dst=bad_dst,
                status_addr=bad_status,
                length=32,
            )
            assert not rej.accepted


@pytest.mark.parametrize("register", ["src", "dst", "status_addr"])
@pytest.mark.parametrize("width", [32, 33])
def test_dma_port_width_rejects_an_address_inside_the_aperture(
    register: str, width: int
) -> None:
    """Only the DMA port-width check rejects this in-range address."""
    base = 0x8000_0000
    addresses = {"src": base, "dst": base + 32, "status_addr": base + 64}
    addresses[register] |= 1 << width
    config = dict(aperture_base=base, aperture_bytes=(1 << width) + 256, length=32)

    assert contract.check_dma_transfer_contract(
        **config, **addresses, addr_width=width + 1
    ).accepted
    decision = contract.check_dma_transfer_contract(
        **config, **addresses, addr_width=width
    )
    assert not decision.accepted
    assert decision.reason == f"{register} exceeds DMA ADDR_WIDTH"


@pytest.mark.parametrize("register", ["src", "dst"])
def test_dma_end_check_rejects_u64_wrap_from_inside_the_aperture(register: str) -> None:
    """Run the checked addition with a valid start at the end of a 64-bit aperture."""
    limit = 1 << 64
    base = limit - 256
    addresses = {"src": base, "dst": base + 64, "status_addr": base + 128}
    addresses[register] = limit - 32
    config = dict(aperture_base=base, aperture_bytes=256, addr_width=64)

    assert contract.check_dma_transfer_contract(
        **config, **addresses, length=32
    ).accepted
    decision = contract.check_dma_transfer_contract(**config, **addresses, length=64)
    assert not decision.accepted
    assert decision.reason == f"{register} out of DMA aperture or overflows end"


def test_rtl_sources_define_matching_svpbmt_and_dma_equations() -> None:
    """Confirm riscv_pkg.sv and dma_test_engine.sv carry the audited expressions."""
    riscv_pkg = (REPO_ROOT / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv").read_text(
        encoding="utf-8"
    )
    for token in (
        "localparam bit PmaUsesFrostMap =",
        "localparam bit PbmtAliasEnabled = PmaUsesFrostMap && DdrCapacityLog2Bytes >= 30;",
        "(DdrCapacityLog2Bytes == 31) ? 32 : DdrCapacityLog2Bytes;",
        "localparam longint unsigned PbmtFaultLimit =",
        "localparam int unsigned PhysAddrBits = $clog2(PhysAddrLimit) > 32 ? $clog2(PhysAddrLimit) : 32;",
    ):
        assert token in riscv_pkg

    dma_rtl = (REPO_ROOT / "hw/rtl/cpu_and_mem/dma_test_engine.sv").read_text(
        encoding="utf-8"
    )
    for token in (
        "localparam logic [64:0] PortEnd =",
        "localparam logic [64:0] ApertureEnd =",
        "localparam logic [64:0] ReachEnd =",
        "localparam logic [64:0] StatusEnd =",
        "assign dst_end = {1'b0, dst_q} + 65'(len_q);",
        "assign src_end = {1'b0, src_q} + 65'(len_q);",
        "assign dst_ok = in_aperture(dst_q) && (dst_end <= ReachEnd);",
        "(65'(status_addr_q) < StatusEnd)",
    ):
        assert token in dma_rtl


def test_dma_custom_aperture_end_and_status_bounds_model() -> None:
    """Reject transfers wrapping ADDR_WIDTH or status words crossing aperture_end."""
    base = 0x8000_0000
    # 4 GiB aperture on a 32-bit port: 0xFFFF_FFE0 + 32 fits, + 64 wraps to 0.
    ok_fill = contract.check_dma_transfer_contract(
        aperture_base=base,
        aperture_bytes=1 << 32,
        addr_width=32,
        src=base,
        dst=0xFFFF_FFE0,
        length=32,
        mode_fill=True,
        mode_status=False,
    )
    assert ok_fill.accepted, ok_fill.reason
    for mode_fill, src, dst in (
        (True, base, 0xFFFF_FFE0),
        (False, 0xFFFF_FFE0, base),
    ):
        rej = contract.check_dma_transfer_contract(
            aperture_base=base,
            aperture_bytes=1 << 32,
            addr_width=32,
            src=src,
            dst=dst,
            length=64,
            mode_fill=mode_fill,
            mode_status=False,
        )
        assert not rej.accepted
        assert "exceeds DMA ADDR_WIDTH" in rej.reason

    # Non-word-multiple aperture: status_addr + 4 must stay <= aperture_end.
    ok_status = contract.check_dma_transfer_contract(
        aperture_base=base,
        aperture_bytes=0x1002,
        addr_width=32,
        src=base,
        dst=base,
        length=32,
        mode_fill=True,
        mode_status=True,
        status_addr=base + 0x0FFC,
    )
    assert ok_status.accepted, ok_status.reason
    bad_status = contract.check_dma_transfer_contract(
        aperture_base=base,
        aperture_bytes=0x1002,
        addr_width=32,
        src=base,
        dst=base,
        length=32,
        mode_fill=True,
        mode_status=True,
        status_addr=base + 0x1000,
    )
    assert not bad_status.accepted
    assert bad_status.reason == "status_addr out of DMA aperture or unaligned"


@pytest.mark.parametrize(
    "case",
    ["wrap_port_width", "non_word_aperture_status"],
)
def test_dma_custom_aperture_bounds_rtl(tmp_path: Path, case: str) -> None:
    """Verify dma_test_engine RTL rejects ADDR_WIDTH wrap and status overhang."""
    rtl = REPO_ROOT / "hw/rtl/cpu_and_mem/dma_test_engine.sv"
    if case == "wrap_port_width":
        aperture_bytes = "64'h1_0000_0000"
        checks = r"""
        // 32 B fill at last 32-bit line succeeds with one write at 0xFFFF_FFE0.
        run_op(64'h8000_0000, 64'hFFFF_FFE0, 32'd32, 32'h1, 64'h0, 1'b1, 1);
        if (last_addr != 32'hFFFF_FFE0) $fatal(1, "expected last line 0xFFFF_FFE0, got %h", last_addr);
        // 64 B fill at 0xFFFF_FFE0 crosses 2^32 and must reject with zero requests.
        run_op(64'h8000_0000, 64'hFFFF_FFE0, 32'd64, 32'h1, 64'h0, 1'b0, 0);
        // 64 B copy from 0xFFFF_FFE0 crosses 2^32 and must reject with zero requests.
        run_op(64'hFFFF_FFE0, 64'h8000_0000, 32'd64, 32'h0, 64'h0, 1'b0, 0);
        // Zero-length fill at 0x1_0000_0000 must reject with zero requests.
        run_op(64'h8000_0000, 64'h1_0000_0000, 32'd0, 32'h1, 64'h0, 1'b0, 0);
        // Status word at 0xFFFF_FFFC ends at 2^32 (legal); 0x1_0000_0000 rejects.
        run_op(64'h8000_0000, 64'h8000_0000, 32'd32, 32'h3, 64'hFFFF_FFFC, 1'b1, 2);
        run_op(64'h8000_0000, 64'h8000_0000, 32'd32, 32'h3, 64'h1_0000_0000, 1'b0, 0);
"""
    else:
        aperture_bytes = "64'h1002"
        checks = r"""
        // Status word at +0x0FFC ends at +0x1000 <= +0x1002 (legal).
        run_op(64'h8000_0000, 64'h8000_0000, 32'd32, 32'h3, 64'h8000_0FFC, 1'b1, 2);
        // Status word at +0x1000 starts in aperture but ends at +0x1004 > +0x1002.
        run_op(64'h8000_0000, 64'h8000_0000, 32'd32, 32'h3, 64'h8000_1000, 1'b0, 0);
"""
    tb = tmp_path / "tb.sv"
    tb.write_text(
        f"""module tb;
  logic clk = 1'b0, rst = 1'b1;
  logic wr_en = 1'b0, wr64_en = 1'b0;
  logic [7:0] wr_offset = '0, rd_offset = '0;
  logic [31:0] wr_data = '0;
  logic [3:0] wr_strb = 4'hF;
  logic [63:0] wr64_data = '0, rd_pair;
  logic irq, burst, req_valid, req_write;
  logic [31:0] req_addr;
  logic [255:0] req_wdata;
  logic [31:0] req_wstrb;
  logic [2:0] req_id, resp_id = '0;
  logic resp_valid = 1'b0;
  int req_count = 0;
  logic [31:0] last_addr = '0;

  dma_test_engine #(
      .ADDR_WIDTH(32),
      .APERTURE_BASE(64'h8000_0000),
      .APERTURE_BYTES({aperture_bytes})
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_wr_en(wr_en),
      .i_wr_offset(wr_offset),
      .i_wr_data(wr_data),
      .i_wr_strb(wr_strb),
      .i_wr64_en(wr64_en),
      .i_wr64_data(wr64_data),
      .i_rd_offset(rd_offset),
      .o_rd_pair(rd_pair),
      .o_irq(irq),
      .o_burst(burst),
      .o_dma_req_valid(req_valid),
      .i_dma_req_ready(1'b1),
      .o_dma_req_write(req_write),
      .o_dma_req_addr(req_addr),
      .o_dma_req_wdata(req_wdata),
      .o_dma_req_wstrb(req_wstrb),
      .o_dma_req_id(req_id),
      .i_dma_resp_valid(resp_valid),
      .i_dma_resp_id(resp_id),
      .i_dma_resp_rdata(256'd0),
      .i_dma_resp_error(1'b0)
  );

  task automatic tick();
    logic pending_valid;
    logic [2:0] pending_id;
    pending_valid = req_valid;
    pending_id = req_id;
    if (req_valid) begin
      req_count++;
      last_addr = req_addr;
    end
    clk = 1'b1; #5;
    clk = 1'b0; #5;
    resp_valid = pending_valid;
    resp_id = pending_id;
  endtask

  task automatic wr32(input logic [7:0] off, input logic [31:0] val);
    wr_offset = off; wr_data = val; wr_en = 1'b1;
    tick();
    wr_en = 1'b0;
  endtask

  task automatic wr64(input logic [7:0] off, input logic [63:0] val);
    wr_offset = off; wr64_data = val; wr64_en = 1'b1;
    tick();
    wr64_en = 1'b0;
  endtask

  task automatic run_op(
      input logic [63:0] src,
      input logic [63:0] dst,
      input logic [31:0] length,
      input logic [31:0] mode,
      input logic [63:0] status_addr,
      input logic expect_done,
      input int expect_reqs
  );
    wr32(8'h04, 32'h1);  // ACK
    req_count = 0;
    last_addr = '0;
    wr64(8'h40, src);
    wr64(8'h48, dst);
    wr64(8'h50, status_addr);
    wr32(8'h10, length);
    wr32(8'h14, mode);
    wr32(8'h00, 32'h1);  // START
    rd_offset = 8'h00;
    for (int i = 0; i < 64; i++) begin
      tick();
      if (rd_pair[2:1] != 2'b00) break;
    end
    if (rd_pair[1] != expect_done || rd_pair[2] != !expect_done)
      $fatal(1, "unexpected CTRL=%h (expect_done=%0b)", rd_pair[31:0], expect_done);
    if (req_count != expect_reqs)
      $fatal(1, "expected %0d DMA requests, got %0d (last_addr=%h)", expect_reqs, req_count, last_addr);
  endtask

  initial begin
    repeat (3) tick();
    rst = 1'b0;
    wr32(8'h28, 32'h1);  // wide_mode
{checks}
    $display("PASS");
    $finish;
  end
endmodule
"""
    )
    build = subprocess.run(
        [
            "verilator",
            "--binary",
            "--assert",
            "--timing",
            "-DFROST_SIM_ASSERTIONS",
            "--top-module",
            "tb",
            str(rtl),
            str(tb),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert build.returncode == 0, build.stderr
    run = subprocess.run(
        [str(tmp_path / "obj_dir/Vtb")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert run.returncode == 0 and "PASS" in run.stdout, run.stdout + run.stderr
