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

"""Check that only the loader's release command ends the image-load reset.

The simulation uses the board wrapper with its BRAM loader, a model of the
generated BRAM controller, and stubs for the CPU system and the other vendor
primitives. test_fpga_managed_flows.py checks the loader script's side.
"""

from pathlib import Path
import re
import shutil
import subprocess

import pytest

import formal_process

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "boards/xilinx_frost_subsystem.sv"
LOADER = ROOT / "boards/xilinx_bram_loader.sv"

# The bridge stub offers one write for each request of the bench, or a read for as
# long as it is asked to. Both clocks run at the same rate, and the CPU system
# answers with its registered reset.
LOADER_STUBS = """
module jtag_axi_0 (
    input logic aclk, aresetn,
    output logic [31:0] m_axi_awaddr, m_axi_wdata, m_axi_araddr,
    output logic [2:0] m_axi_awprot, m_axi_arprot,
    output logic [3:0] m_axi_wstrb,
    output logic m_axi_awvalid, m_axi_wvalid, m_axi_bready, m_axi_arvalid, m_axi_rready,
    input logic m_axi_awready, m_axi_wready, m_axi_bvalid, m_axi_arready, m_axi_rvalid,
    input logic [1:0] m_axi_bresp, m_axi_rresp,
    input logic [31:0] m_axi_rdata
);
  logic awvalid = 0, wvalid = 0;
  always_ff @(posedge aclk) begin
    if (!aresetn) {awvalid, wvalid} <= '0;
    else begin
      if (m_axi_awready) awvalid <= 0;
      if (m_axi_wready) wvalid <= 0;
      if (tb.i_offer) {awvalid, wvalid} <= '1;
    end
  end
  assign m_axi_awvalid = awvalid, m_axi_wvalid = wvalid, m_axi_bready = 1;
  assign m_axi_awaddr = tb.i_addr, m_axi_wdata = tb.i_data, m_axi_wstrb = tb.i_we;
  assign m_axi_arvalid = tb.i_read, m_axi_araddr = tb.i_addr;
endmodule

module BSCANE2 #(parameter int JTAG_CHAIN = 1) (
    output logic CAPTURE, DRCK, RESET, RUNTEST, SEL, SHIFT, TCK, TDI, TMS, UPDATE,
    input logic TDO
);
endmodule
"""

BENCH = (
    LOADER_STUBS
    + """
module tb (
    input logic i_clk, i_rst_n, i_offer, i_read,
    input logic [3:0] i_we,
    input logic [31:0] i_addr, i_data,
    output logic o_cpu_rst_n, o_mem_en, o_response,
    output logic [3:0] o_mem_we,
    output logic [31:0] o_mem_addr, o_mem_data
);
  xilinx_frost_subsystem dut (.i_clk, .i_clk_div4(i_clk), .i_rst_n);
  assign o_cpu_rst_n = dut.frost_processor.i_rst_n;
  assign o_mem_en = dut.frost_processor.i_instr_mem_en;
  assign o_mem_we = dut.frost_processor.i_instr_mem_we;
  assign o_mem_addr = dut.frost_processor.i_instr_mem_addr;
  assign o_mem_data = dut.frost_processor.i_instr_mem_wrdata;
  assign o_response = dut.bram_loader.axi_write_response_valid;
endmodule
"""
)

MAIN = r"""
#include "Vtb.h"
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <string>

static Vtb top;
static unsigned cycle;

static void require(bool ok, const char* message) {
    if (ok) return;
    std::printf("cycle %u: %s\n", cycle, message);
    std::exit(1);
}

static void clock(uint32_t cycles, bool running) {
    for (; cycles; --cycles) {
        ++cycle;
        top.i_clk = 1;
        top.eval();
        require(top.o_cpu_rst_n == running,
                running ? "the CPU left its running state" : "the CPU was released");
        top.i_clk = 0;
        top.eval();
    }
}

// Offer one write, check the BRAM port until its response, and then the CPU.
static void access(uint8_t we, uint32_t addr, uint32_t data, bool running) {
    const bool image = we && addr < 0x40000;
    unsigned writes = 0;
    top.i_we = we;
    top.i_addr = addr;
    top.i_data = data;
    for (unsigned wait = 0;; ++wait) {
        require(wait < 2000, "no response");
        top.i_offer = wait == 0;
        top.i_clk = 1;
        top.eval();
        ++cycle;
        // The offer starts the hold on its second clock.
        require(!wait || !top.o_cpu_rst_n, "the CPU ran during a write");
        if (top.o_mem_en && top.o_mem_we) {
            ++writes;
            require(top.o_mem_we == we && top.o_mem_addr == addr && top.o_mem_data == data,
                    "wrong BRAM write");
        }
        top.i_clk = 0;
        top.eval();
        if (top.o_response) break;
    }
    require(writes == image, image ? "no BRAM write" : "a command strobed the BRAM");
    for (int i = 0; i < 4; ++i) {
        top.i_clk = 1;
        top.eval();
        top.i_clk = 0;
        top.eval();
        ++cycle;
    }
    require(top.o_cpu_rst_n == running, running ? "the key did not release the CPU"
                                                : "the CPU was released");
}

int main(int, char** argv) {
    const uint32_t command = 0x7fffc, key = 0x444f4e45, startup = 1 << 16;
    top.i_rst_n = 0;
    clock(8, false);
    top.i_rst_n = 1;
    clock(startup + 1, false);
    clock(1000, true);  // The configured image runs without a loader.

    if (argv[1] == std::string("stall")) {
        access(0xf, 4, 0x13, false);
        clock((1u << 27) + 1000, false);
        // The board reset covers the programming port but does not end the hold.
        top.i_rst_n = 0;
        clock(8, false);
        top.i_rst_n = 1;
        clock(startup + 1000, false);
        access(0xf, 0, 0x13, false);
        access(0xf, command, key, true);
        clock(1000, true);
        access(0xf, 0, 0x13, false);
        clock(1000, false);
        return 0;
    }

    // A read does not start a hold.
    top.i_addr = command;
    top.i_read = 1;
    clock(1000, true);
    top.i_read = 0;
    access(0xf, command, 0x484f4c44, false);
    // No address above the image reaches the BRAM.
    for (uint32_t bit = 18; bit < 32; ++bit) access(0xf, 0x44 | 1u << bit, 0x13, false);
    // The key releases the CPU only with all strobes, at the command address.
    for (uint32_t bit = 2; bit < 32; ++bit) access(0xf, command ^ (1u << bit), key, false);
    for (uint32_t bit = 0; bit < 32; ++bit) access(0xf, command, key ^ (1u << bit), false);
    for (uint8_t we = 0; we < 0xf; ++we) access(we, command, key, false);
    access(0xf, command, key, true);
    // Any write starts a hold, even one without strobes or above the window.
    for (uint8_t we = 0; we < 0xf; ++we) {
        access(we, 0x3fffc, key, false);
        access(0xf, command, key, true);
    }
    access(0xf, 0x80000000, 0x13, false);
    access(0xf, command, key, true);
    // The port ignores commands while it is in reset.
    access(0xf, 0, 0x13, false);
    top.i_rst_n = 0;
    clock(8, false);
    top.i_we = 0xf;
    top.i_addr = command;
    top.i_data = key;
    top.i_offer = 1;
    clock(8, false);
    top.i_offer = 0;
    top.i_rst_n = 1;
    clock(startup + 1000, false);
    access(0xf, command, key, true);
    return 0;
}
"""


@pytest.fixture(scope="module")
def wrapper(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the wrapper around a stub with the CPU system's module header."""
    if shutil.which("verilator") is None:
        pytest.skip("verilator is not installed in this environment")
    directory = tmp_path_factory.mktemp("image_load_hold")
    frost = (ROOT / "hw/rtl/frost.sv").read_text()
    (directory / "frost.sv").write_text(
        frost[: frost.index("\n);\n") + 4]
        + "  always_ff @(posedge i_clk) o_soc_rst <= !i_rst_n;\nendmodule\n"
    )
    (directory / "tb.sv").write_text(BENCH)
    (directory / "main.cpp").write_text(MAIN)
    subprocess.run(
        [
            "verilator",
            "--cc",
            "--exe",
            "--build",
            "-O3",
            "-j",
            "4",
            "-Wno-fatal",
            "-Wno-lint",
            "-DSYNTHESIS",
            "--top-module",
            "tb",
            "-CFLAGS",
            "-flto",
            "-LDFLAGS",
            "-flto -O3",
            "-MAKEFLAGS",
            "OPT_FAST=-O3 OPT_GLOBAL=-O3",
            str(ROOT / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv"),
            "frost.sv",
            str(ROOT / "hw/rtl/lib/cdc/cdc_sync.sv"),
            str(ROOT / "tests/fixtures/x3/axi_bram_ctrl_0.sv"),
            str(LOADER),
            str(WRAPPER),
            "tb.sv",
            "main.cpp",
        ],
        cwd=directory,
        check=True,
        capture_output=True,
        text=True,
    )
    return directory / "obj_dir/Vtb"


@pytest.mark.parametrize("scenario", ["stall", "decode"])
def test_only_the_release_command_ends_the_hold(wrapper: Path, scenario: str) -> None:
    """Hold through a long stall and a board reset, and reject every near miss.

    ``stall`` idles for more than 2^27 cycles, longer than the release timer of an
    FPGA image that lacks the command word.
    ``decode`` flips each word-address bit of the 32-bit command address and each
    key bit in turn, tries each incomplete strobe mask, and writes above the image.
    """
    result = subprocess.run(
        [str(wrapper), scenario], capture_output=True, text=True, timeout=300
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_script_and_controller_match_the_loader() -> None:
    """The command, the key and the window size agree across RTL and Tcl."""
    rtl = LOADER.read_text()
    loader = (ROOT / "fpga/load_software/file_to_bram.tcl").read_text()
    build = (ROOT / "fpga/build/build_step.tcl").read_text()

    def rtl_constant(name: str) -> int:
        match = re.search(rf"\b{name} = \d+'h([0-9A-F_]+);", rtl)
        assert match is not None, name
        return int(match[1].replace("_", ""), 16)

    def tcl_constant(name: str) -> int:
        match = re.search(rf"^set ::{name} (?:0x)?([0-9A-Fa-f]+)\b", loader, re.M)
        assert match is not None, name
        return int(match[1], 16)

    command = rtl_constant("LoadCommandAddress")
    assert command == tcl_constant("load_command_address")
    assert rtl_constant("LoadCompleteKey") == tcl_constant("load_complete_key")
    assert tcl_constant("load_hold_command") != tcl_constant("load_complete_key")
    depth = re.search(r"CONFIG\.MEM_DEPTH \{(\d+)\}", build)
    assert depth is not None and command == 4 * int(depth[1]) - 4


FORMAL_HARNESS = r"""
module jtag_axi_0 (
    input  logic        aclk,
    input  logic        aresetn,
    output logic [31:0] m_axi_awaddr,
    output logic [ 2:0] m_axi_awprot,
    output logic        m_axi_awvalid,
    input  logic        m_axi_awready,
    output logic [31:0] m_axi_wdata,
    output logic [ 3:0] m_axi_wstrb,
    output logic        m_axi_wvalid,
    input  logic        m_axi_wready,
    input  logic [ 1:0] m_axi_bresp,
    input  logic        m_axi_bvalid,
    output logic        m_axi_bready,
    output logic [31:0] m_axi_araddr,
    output logic [ 2:0] m_axi_arprot,
    output logic        m_axi_arvalid,
    input  logic        m_axi_arready,
    input  logic [31:0] m_axi_rdata,
    input  logic [ 1:0] m_axi_rresp,
    input  logic        m_axi_rvalid,
    output logic        m_axi_rready
);
  logic        awvalid_q = 1'b0, wvalid_q = 1'b0;
  logic [31:0] awaddr_q = '0, wdata_q = '0;
  logic [ 3:0] wstrb_q = '0;

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      awvalid_q <= 1'b0;
      wvalid_q  <= 1'b0;
    end else begin
      if (!awvalid_q || m_axi_awready) begin
        awvalid_q <= xilinx_bram_loader_hold_formal.i_offer_aw;
        awaddr_q  <= xilinx_bram_loader_hold_formal.i_awaddr;
      end
      if (!wvalid_q || m_axi_wready) begin
        wvalid_q <= xilinx_bram_loader_hold_formal.i_offer_w;
        wdata_q  <= xilinx_bram_loader_hold_formal.i_wdata;
        wstrb_q  <= xilinx_bram_loader_hold_formal.i_wstrb;
      end
    end
  end

  assign m_axi_awaddr  = awaddr_q;
  assign m_axi_awprot  = 3'd0;
  assign m_axi_awvalid = awvalid_q;
  assign m_axi_wdata   = wdata_q;
  assign m_axi_wstrb   = wstrb_q;
  assign m_axi_wvalid  = wvalid_q;
  assign m_axi_bready  = xilinx_bram_loader_hold_formal.i_bready;
  assign m_axi_araddr  = 32'd0;
  assign m_axi_arprot  = 3'd0;
  assign m_axi_arvalid = 1'b0;
  assign m_axi_rready  = 1'b1;
endmodule

module axi_bram_ctrl_0 (
    input  logic        s_axi_aclk,
    input  logic        s_axi_aresetn,
    input  logic [18:0] s_axi_awaddr,
    input  logic [ 2:0] s_axi_awprot,
    input  logic        s_axi_awvalid,
    output logic        s_axi_awready,
    input  logic [31:0] s_axi_wdata,
    input  logic [ 3:0] s_axi_wstrb,
    input  logic        s_axi_wvalid,
    output logic        s_axi_wready,
    output logic [ 1:0] s_axi_bresp,
    output logic        s_axi_bvalid,
    input  logic        s_axi_bready,
    input  logic [18:0] s_axi_araddr,
    input  logic [ 2:0] s_axi_arprot,
    input  logic        s_axi_arvalid,
    output logic        s_axi_arready,
    output logic [31:0] s_axi_rdata,
    output logic [ 1:0] s_axi_rresp,
    output logic        s_axi_rvalid,
    input  logic        s_axi_rready,
    output logic        bram_clk_a,
    output logic        bram_en_a,
    output logic [ 3:0] bram_we_a,
    output logic [18:0] bram_addr_a,
    output logic [31:0] bram_wrdata_a,
    input  logic [31:0] bram_rddata_a
);
  logic aw_held_q = 1'b0, w_held_q = 1'b0, bvalid_q = 1'b0;
  logic [ 1:0] bresp_q = '0;
  logic early_accept_q = 1'b0, late_strobe_q = 1'b0;
  logic [18:0] addr_q = '0;
  logic [31:0] data_q = '0;
  logic [ 3:0] strb_q = '0;

  logic early_fire;
  assign early_fire = xilinx_bram_loader_hold_formal.i_early_strobe &&
      s_axi_awvalid && s_axi_wvalid && !aw_held_q && !w_held_q &&
      !early_accept_q && !bvalid_q &&
      xilinx_bram_loader_hold_formal.i_ctrl_awready &&
      xilinx_bram_loader_hold_formal.i_ctrl_wready;

  assign s_axi_awready = early_accept_q ||
      (!xilinx_bram_loader_hold_formal.i_early_strobe &&
       !aw_held_q && !bvalid_q && xilinx_bram_loader_hold_formal.i_ctrl_awready);
  assign s_axi_wready = early_accept_q ||
      (!xilinx_bram_loader_hold_formal.i_early_strobe &&
       !w_held_q && !bvalid_q && xilinx_bram_loader_hold_formal.i_ctrl_wready);

  always_ff @(posedge s_axi_aclk) begin
    late_strobe_q  <= 1'b0;
    early_accept_q <= early_fire && s_axi_aresetn;
    if (!s_axi_aresetn) begin
      aw_held_q <= 1'b0;
      w_held_q  <= 1'b0;
      bvalid_q  <= 1'b0;
      bresp_q   <= '0;
    end else begin
      if (s_axi_awvalid && s_axi_awready) begin
        aw_held_q <= 1'b1;
        addr_q    <= s_axi_awaddr;
      end
      if (s_axi_wvalid && s_axi_wready) begin
        w_held_q <= 1'b1;
        data_q   <= s_axi_wdata;
        strb_q   <= s_axi_wstrb;
      end
      if (bvalid_q) begin
        if (s_axi_bready) begin
          bvalid_q  <= 1'b0;
          aw_held_q <= 1'b0;
          w_held_q  <= 1'b0;
        end
      end else if (early_accept_q) begin
        bvalid_q <= 1'b1;
        bresp_q <= xilinx_bram_loader_hold_formal.i_ctrl_bresp;
      end else if (aw_held_q && w_held_q && xilinx_bram_loader_hold_formal.i_ctrl_bvalid) begin
        late_strobe_q <= 1'b1;
        bvalid_q      <= 1'b1;
        bresp_q       <= xilinx_bram_loader_hold_formal.i_ctrl_bresp;
      end
    end
  end

  assign s_axi_bresp   = bresp_q;
  assign s_axi_bvalid  = bvalid_q;
  assign s_axi_arready = 1'b0;
  assign s_axi_rdata   = 32'd0;
  assign s_axi_rresp   = 2'd0;
  assign s_axi_rvalid  = 1'b0;
  assign bram_clk_a    = s_axi_aclk;
  assign bram_en_a     = early_fire || late_strobe_q;
  assign bram_we_a     = early_fire ? s_axi_wstrb : (late_strobe_q ? strb_q : 4'd0);
  assign bram_addr_a   = early_fire ? s_axi_awaddr : addr_q;
  assign bram_wrdata_a = early_fire ? s_axi_wdata : data_q;
endmodule

module xilinx_bram_loader_hold_formal (
    input logic        i_clk,
    input logic        i_rst_n,
    input logic        i_startup_done,
    input logic        i_core_rst,
    input logic        i_ddr_write_waiting,
    input logic        i_offer_aw,
    input logic        i_offer_w,
    input logic [31:0] i_awaddr,
    input logic [31:0] i_wdata,
    input logic [ 3:0] i_wstrb,
    input logic        i_bready,
    input logic        i_early_strobe,
    input logic        i_ctrl_awready,
    input logic        i_ctrl_wready,
    input logic        i_ctrl_bvalid,
    input logic [ 1:0] i_ctrl_bresp,
    input logic [15:0] i_skew_late,
    input logic [15:0] i_skew_mask
);
  logic prog_rst_n, img_rst_n, mem_en;
  logic [ 3:0] mem_we;
  logic [17:0] mem_addr;
  logic [31:0] mem_wrdata;

  (* keep *) logic startup_done_wire;
  assign startup_done_wire = i_startup_done;

  logic prev_prog_rst_n_q = 1'b0;
  always_ff @(posedge i_clk) prev_prog_rst_n_q <= prog_rst_n;

  // The reset rewrite connects one bit per sink. Ignore spare mask bits
  // when deciding whether any or all of those sinks see a late reset.
  wire any_late = |(i_skew_late & i_skew_mask);
  wire all_late = &(i_skew_late | ~i_skew_mask);

  (* keep *) logic [15:0] skew_rst_n;
  genvar k;
  generate
    for (k = 0; k < 16; k = k + 1) begin : gen_skew
      assign skew_rst_n[k] = (prev_prog_rst_n_q && i_skew_late[k]) ? 1'b1 : prog_rst_n;
    end
  endgenerate

  xilinx_bram_loader #(
      .DRAIN_CYCLES(1)
  ) dut (
      .i_clk              (i_clk),
      .i_clk_div4         (i_clk),
      .i_rst_n            (i_rst_n),
      .i_core_rst         (i_core_rst),
      .i_ddr_write_waiting(i_ddr_write_waiting),
      .o_programming_rst_n(prog_rst_n),
      .o_image_load_rst_n (img_rst_n),
      .o_mem_en           (mem_en),
      .o_mem_we           (mem_we),
      .o_mem_addr         (mem_addr),
      .o_mem_wrdata       (mem_wrdata)
  );

  localparam logic [31:0] CmdAddr = 32'h0007_FFFC;
  localparam logic [31:0] KeyData = 32'h444F_4E45;

  logic aw_acc, w_acc, b_hs, any_offer, mem_write;
  assign aw_acc    = dut.controller_awvalid && dut.controller_awready;
  assign w_acc     = dut.controller_wvalid && dut.controller_wready;
  assign b_hs      = dut.axi_write_response_valid && dut.axi_write_response_ready;
  assign any_offer = dut.bridge_awvalid || dut.bridge_wvalid;
  assign mem_write = mem_en && (|mem_we);

  logic sb_aw_seen_q = 1'b0, sb_w_seen_q = 1'b0;
  logic sb_aw_key_q = 1'b0, sb_w_key_q = 1'b0;
  logic sb_image_written_q = 1'b0;
  logic sb_key_completed_q = 1'b0;
  logic sb_release_armed_q = 1'b0;
  logic sb_expect_e1_q = 1'b0;
  logic sb_expect_e2_q = 1'b0;
  logic sb_expect_released_q = 1'b0;
  logic prev_img_rst_n_q = 1'b1;
  logic prev_offer_q = 1'b0;
  logic prev_release_allowed_on_edge_q = 1'b0;
  logic prev_reset_forbids_release_q = 1'b0;
  logic started_q = 1'b0;
  logic saw_image_write_q = 1'b0;
  logic saw_skew_reset_after_write_q = 1'b0;
  logic saw_early_strobe_q = 1'b0;
  logic saw_early_strobe_skew_reset_q = 1'b0;

  wire sb_active = prog_rst_n && (any_offer || sb_aw_seen_q || sb_w_seen_q);
  wire sb_key_b = prog_rst_n && b_hs && sb_aw_seen_q && sb_w_seen_q &&
      sb_aw_key_q && sb_w_key_q && !any_offer;
  wire sb_successful_key = sb_key_b && !(|dut.axi_write_response);
  wire sb_nonkey_accept =
      mem_write ||
      (aw_acc && (dut.axi_write_address != CmdAddr)) ||
      (w_acc  && !((&dut.axi_write_strobe) && (dut.axi_write_data == KeyData)));
  wire early_strobe_write =
      i_early_strobe && mem_write && !dut.controller_awready && !dut.controller_wready;

  always_ff @(posedge i_clk) begin
    started_q        <= 1'b1;
    prev_img_rst_n_q <= img_rst_n;
    prev_offer_q     <= any_offer;
    prev_release_allowed_on_edge_q <= sb_release_armed_q && !sb_image_written_q &&
        (prog_rst_n || (prev_prog_rst_n_q && any_late));
    prev_reset_forbids_release_q <= !prog_rst_n &&
        (!prev_prog_rst_n_q || !any_late);

    if (early_strobe_write) begin
      saw_early_strobe_q <= 1'b1;
    end

    if (!prog_rst_n) begin
      sb_aw_seen_q         <= 1'b0;
      sb_w_seen_q          <= 1'b0;
      sb_aw_key_q          <= 1'b0;
      sb_w_key_q           <= 1'b0;
      sb_key_completed_q   <= 1'b0;
      sb_release_armed_q   <= 1'b0;
      sb_expect_e1_q       <= 1'b0;
      sb_expect_e2_q       <= 1'b0;
      sb_expect_released_q <= 1'b0;
      if (prev_prog_rst_n_q && sb_image_written_q && any_late && !all_late) begin
        saw_skew_reset_after_write_q <= 1'b1;
        if (saw_early_strobe_q) begin
          saw_early_strobe_skew_reset_q <= 1'b1;
        end
      end
    end else begin
      sb_expect_e1_q       <= !img_rst_n && sb_successful_key;
      sb_expect_e2_q       <= sb_expect_e1_q && !any_offer;
      sb_expect_released_q <= sb_expect_e2_q && !any_offer;

      if (sb_key_completed_q && !sb_active && !img_rst_n) begin
        sb_release_armed_q <= 1'b1;
      end else if (sb_active || img_rst_n) begin
        sb_release_armed_q <= 1'b0;
      end

      if (img_rst_n || any_offer) begin
        sb_key_completed_q <= 1'b0;
      end

      if (b_hs) begin
        sb_aw_seen_q <= 1'b0;
        sb_w_seen_q  <= 1'b0;
        sb_aw_key_q  <= 1'b0;
        sb_w_key_q   <= 1'b0;
        sb_key_completed_q <= sb_successful_key && !img_rst_n;
      end else begin
        if (aw_acc) begin
          sb_aw_seen_q <= 1'b1;
          sb_aw_key_q  <= (dut.axi_write_address == CmdAddr);
        end
        if (w_acc) begin
          sb_w_seen_q <= 1'b1;
          sb_w_key_q  <= (&dut.axi_write_strobe) && (dut.axi_write_data == KeyData);
        end
      end
    end

    if (sb_nonkey_accept) begin
      sb_image_written_q <= 1'b1;
      saw_image_write_q  <= 1'b1;
    end else if (prog_rst_n && sb_key_completed_q && !sb_active && !img_rst_n) begin
      sb_image_written_q <= 1'b0;
    end

    if (started_q) begin
      p_hold_after_image_write: assert (!sb_image_written_q || !img_rst_n);
      p_release_requires_armed_key: assert (
          !(!prev_img_rst_n_q && img_rst_n) || prev_release_allowed_on_edge_q
      );
      p_reset_cancels_release: assert (
          !(!prev_img_rst_n_q && img_rst_n && prev_reset_forbids_release_q)
      );
      p_strobe_under_hold: assert (
          !mem_write || (!img_rst_n && (prog_rst_n || (prev_prog_rst_n_q && any_late)))
      );
      p_hold_through_e1: assert (!sb_expect_e1_q || !img_rst_n);
      p_hold_through_e2: assert (!sb_expect_e2_q || !img_rst_n);
      p_release_exact_e2: assert (!sb_expect_released_q || img_rst_n);
      p_stays_released: assert (!(prev_img_rst_n_q && !img_rst_n) || prev_offer_q);
    end

    c_normal_load_release: cover (saw_image_write_q && !prev_img_rst_n_q && img_rst_n);
    c_skew_reset_then_fresh_key: cover (
        saw_skew_reset_after_write_q && !prev_img_rst_n_q && img_rst_n
    );
    c_early_strobe_and_skew_reset: cover (
        saw_early_strobe_skew_reset_q && !img_rst_n && !prog_rst_n
    );
    c_release_exact_e2: cover (sb_expect_released_q && img_rst_n);
    c_failed_key_response: cover (!img_rst_n && sb_key_b && (|dut.axi_write_response));
  end
endmodule
"""

SKEW_TCL = r"""
yosys -import

proc yosys_capture {args} {
    set tmp "yosys_capture_tmp.txt"
    yosys tee -q -o $tmp {*}$args
    set f [open $tmp r]
    set data [read $f]
    close $f
    file delete -force $tmp
    return $data
}

set top xilinx_bram_loader_hold_formal
yosys cd $top

# Soundly over-approximate the 16-bit startup timer so startup can finish in >= 1 clock.
set red_out [yosys_capture select -list w:dut.programming_reset_counter %co1 t:\$reduce_and %i]
set red_list {}
foreach line [split $red_out "\n"] {
    set line [string trim $line]
    if {$line ne ""} { lappend red_list $line }
}
if {[llength $red_list] != 1} {
    error "Expected exactly 1 \$reduce_and on dut.programming_reset_counter, found: $red_list"
}
set dump_red [yosys_capture dump w:dut.programming_reset_counter %co1 t:\$reduce_and %i]
set red_y ""
foreach line [split $dump_red "\n"] {
    if {[regexp {connect \\Y (\S+)} $line -> wire]} { set red_y $wire }
}
if {$red_y eq ""} { error "Could not find Y wire of startup reduce_and" }
yosys delete w:dut.programming_reset_counter %co1 t:\$reduce_and %i
yosys connect -set $red_y {\startup_done_wire}

# Fan out dut.programming_reset_n independently to each async-reset loader flop
# and to write_active so async2sync checks every arrival order of reset at the
# hold flop when every clear and its effect arrive within one CPU/4 clock.
# The two vendor IP stand-ins (jtag_to_axi_bridge, axi_to_bram_controller) are
# not split.
set fanout [yosys_capture select -list w:dut.programming_reset_n %co1 t:* %i]
set sinks {}
foreach line [split $fanout "\n"] {
    set line [string trim $line]
    if {$line eq ""} { continue }
    set cname [string range $line [expr {[string length $top] + 1}] end]
    if {[string match "*jtag_to_axi_bridge*" $cname]} { continue }
    if {[string match "*axi_to_bram_controller*" $cname]} { continue }
    if {$cname eq "\$driver\$dut.programming_reset_n"} { continue }
    if {[string match "\$driver\$dut.*" $cname] || [string match "dut.*" $cname]} {
        lappend sinks $cname
    }
}
set wa_fanin [yosys_capture select -list w:dut.write_active %ci1 t:* %i]
foreach line [split $wa_fanin "\n"] {
    set line [string trim $line]
    if {$line eq ""} { continue }
    set cname [string range $line [expr {[string length $top] + 1}] end]
    if {$cname ni $sinks} { lappend sinks $cname }
}
set sinks [lsort -unique $sinks]
if {[llength $sinks] < 5 || [llength $sinks] > 16} {
    error "Unexpected sink count [llength $sinks]: $sinks"
}

set idx 0
foreach cname $sinks {
    if {[string match "\$driver\$*" $cname]} {
        set cdump [yosys_capture dump "c:$cname"]
    } else {
        set cdump [yosys_capture dump w:dut.write_active %ci1 t:* %i]
    }
    set reconnected 0
    foreach line [split $cdump "\n"] {
        if {[regexp {connect \\(\S+) \\dut\.programming_reset_n$} $line -> port]} {
            yosys connect -port $cname "\\$port" "\\skew_rst_n\[$idx\]"
            incr reconnected
        }
    }
    if {$reconnected == 0} { error "Sink $cname had no programming_reset_n port" }
    incr idx
}
# Keep the mask live through elaboration, then tie it to the rewritten ports.
yosys delete -input w:i_skew_mask
yosys connect -set {\i_skew_mask} "16'h[format %04x [expr {(1 << $idx) - 1}]]"

# Stop with an error if any design cell outside the startup timer still reads
# the unskewed reset, at this or an earlier stage and from any source file. Only
# cells written in the harness (with its two vendor IP stand-ins) are exempt.
set allowed_timer_ffs [list "\$driver\$dut.programming_reset_n" "\$driver\$dut.programming_reset_counter" "\$driver\$dut.rst_n_div4_sync"]
set all_ffs {}
foreach line [split [yosys_capture select -list t:\$*dff*] "\n"] {
    set line [string trim $line]
    if {$line ne ""} { lappend all_ffs [string range $line [expr {[string length $top] + 1}] end] }
}
foreach net {dut.programming_reset_n dut.rst_n_div4 dut.rst_n_div4_sync dut.i_rst_n i_rst_n} {
    set rem_out [yosys_capture select -list w:$net %co1 t:* %i a:src=*xilinx_bram_loader_hold_formal.sv* %d w:$net %co1 t:* %i a:src=*xilinx_bram_loader.sv* %i %u]
    foreach line [split $rem_out "\n"] {
        set line [string trim $line]
        if {$line eq ""} { continue }
        set start [string range $line [expr {[string length $top] + 1}] end]
        set queue [list $start]
        set visited [list $start]
        set reached {}
        while {[llength $queue] > 0} {
            set cur [lindex $queue 0]
            set queue [lrange $queue 1 end]
            if {$cur in $all_ffs} {
                lappend reached $cur
                continue
            }
            foreach nline [split [yosys_capture select -list "c:$cur" %co2 t:* %i] "\n"] {
                set nline [string trim $nline]
                if {$nline eq ""} { continue }
                set nxt [string range $nline [expr {[string length $top] + 1}] end]
                if {$nxt ni $visited} {
                    lappend visited $nxt
                    lappend queue $nxt
                }
            }
        }
        if {[llength $reached] == 0} {
            error "Unskewed loader cell still reads $net (reaches no timer flop): $start"
        }
        foreach r $reached {
            if {$r ni $allowed_timer_ffs} {
                error "Unskewed loader cell still reads $net: $start (reaches $r)"
            }
        }
    }
}
yosys cd ..
"""


def _run_hold_sby(
    tmp_path: Path, loader_source: str, task: str
) -> subprocess.CompletedProcess[str]:
    """Run the unbounded reset-skew hold proof or cover check in ``tmp_path``."""
    if shutil.which("sby") is None or shutil.which("yosys") is None:
        pytest.skip("sby or yosys is not installed in this environment")
    (tmp_path / "xilinx_bram_loader.sv").write_text(loader_source)
    (tmp_path / "xilinx_bram_loader_hold_formal.sv").write_text(FORMAL_HARNESS)
    (tmp_path / "skew.tcl").write_text(SKEW_TCL)
    (tmp_path / "loader_hold.sby").write_text(
        f"""[tasks]
prove
cover

[options]
prove: mode prove
prove: depth 12
prove: aigsmt boolector
cover: mode cover
cover: depth 32
cover: vcd_sim on
timeout 120

[engines]
prove: abc pdr
cover: btor btormc

[script]
read_slang --top xilinx_bram_loader_hold_formal --single-unit -DSYNTHESIS -DFORMAL cdc_sync.sv xilinx_bram_loader.sv xilinx_bram_loader_hold_formal.sv
hierarchy -check -top xilinx_bram_loader_hold_formal
flatten
proc
opt_clean
tcl skew.tcl
check -assert
prep -top xilinx_bram_loader_hold_formal
select -assert-count 8 t:$check r:FLAVOR=assert %i
select -assert-count 5 t:$check r:FLAVOR=cover %i
select -assert-none t:$check r:FLAVOR=assume %i

[files]
{ROOT / "hw/rtl/lib/cdc/cdc_sync.sv"}
xilinx_bram_loader.sv
xilinx_bram_loader_hold_formal.sv
skew.tcl
"""
    )
    return formal_process.run(
        ["sby", "-f", "-d", f"work_{task}", "loader_hold.sby", task],
        cwd=tmp_path,
        capture_output=True,
        timeout=180,
    )


@pytest.mark.parametrize("task", ["prove", "cover"])
def test_hold_survives_reset_skew_proof(tmp_path: Path, task: str) -> None:
    """Prove hold retention across reset skew within one CPU/4 clock and exact B+2 release.

    Every asynchronous reset clear and its effect are bounded to arrive within
    one CPU/4 clock (at most one mixed edge). The proof also verifies that an
    uninterrupted release key with no new offer lifts the hold exactly two
    CPU/4 edges after its OKAY write response. Errors cannot authorize release.
    """
    result = _run_hold_sby(tmp_path, LOADER.read_text(), task)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "fault",
    [
        "half_write_no_cancel",
        "no_reset_cancel",
        "gate_closure_alone",
        "gate_closure_decode",
        "release_never",
        "release_one_cycle_late",
        "hold_returns_after_release",
        "release_on_failed_response",
    ],
)
def test_hold_proof_catches_planted_faults(tmp_path: Path, fault: str) -> None:
    """Verify the reset-skew hold proof rejects each planted safety or liveness defect."""
    src = LOADER.read_text()
    if fault == "half_write_no_cancel":
        mutated = (
            src.replace(
                "release_auth_q <= !image_load_reset_n && release_q && !write_active && !release_auth_q;",
                "release_auth_q <= !image_load_reset_n && release_q && !(aw_taken_q || w_taken_q) && !release_auth_q;",
                1,
            )
            .replace(
                "if (image_load_reset_n || write_offer) release_q <= 1'b0;",
                "if (image_load_reset_n) release_q <= 1'b0;",
                1,
            )
            .replace(
                "aw_command_q && w_key_q && !write_offer;",
                "aw_command_q && w_key_q;",
                1,
            )
        )
    elif fault == "no_reset_cancel":
        mutated = (
            src.replace("      release_auth_q <= 1'b0;\n", "", 1)
            .replace(
                "      release_auth_q <= !image_load_reset_n && release_q && !write_active && !release_auth_q;\n",
                "",
                1,
            )
            .replace(
                "  always_ff @(posedge i_clk_div4) begin\n"
                "    if (write_active) image_load_reset_n <= 1'b0;\n"
                "    else if (release_auth_q) image_load_reset_n <= 1'b1;\n"
                "  end",
                "  always_ff @(posedge i_clk_div4) begin\n"
                "    release_auth_q <= !image_load_reset_n && release_q && !write_active && !release_auth_q;\n"
                "    if (write_active) image_load_reset_n <= 1'b0;\n"
                "    else if (release_auth_q) image_load_reset_n <= 1'b1;\n"
                "  end",
                1,
            )
        )
    elif fault == "gate_closure_alone":
        mutated = src.replace(
            "release_auth_q <= !image_load_reset_n && release_q && !write_active && !release_auth_q;",
            "release_auth_q <= !image_load_reset_n && !gate_open && !write_active && !release_auth_q;",
            1,
        )
    elif fault == "gate_closure_decode":
        mutated = (
            src.replace(
                "else if (release_auth_q) image_load_reset_n <= 1'b1;",
                "else if (release_q && !gate_open) image_load_reset_n <= 1'b1;",
                1,
            )
            .replace(
                "if (image_load_reset_n || write_offer) release_q <= 1'b0;",
                "if (image_load_reset_n) release_q <= 1'b0;",
                1,
            )
            .replace(
                "aw_command_q && w_key_q && !write_offer;",
                "aw_command_q && w_key_q;",
                1,
            )
        )
    elif fault == "release_never":
        mutated = src.replace(
            "else if (release_auth_q) image_load_reset_n <= 1'b1;",
            "else if (1'b0) image_load_reset_n <= 1'b1;",
            1,
        )
    elif fault == "hold_returns_after_release":
        mutated = src.replace(
            "if (write_active) image_load_reset_n <= 1'b0;",
            "if (write_active || (image_load_reset_n && release_q)) image_load_reset_n <= 1'b0;",
            1,
        )
    elif fault == "release_on_failed_response":
        mutated = src.replace("(axi_write_response == 2'b00)", "1'b1", 1)
    else:
        assert fault == "release_one_cycle_late"
        mutated = src.replace(
            "release_auth_q <= !image_load_reset_n && release_q && !write_active && !release_auth_q;",
            "release_auth_q <= !image_load_reset_n && release_q && !gate_open && !write_active && !release_auth_q;",
            1,
        )
    assert mutated != src, f"mutation {fault} did not change RTL"
    result = _run_hold_sby(tmp_path, mutated, "prove")
    assert result.returncode == 2, (
        f"expected formal FAIL (rc=2) for {fault}, got rc={result.returncode}\n"
        + result.stdout
        + result.stderr
    )


@pytest.mark.parametrize("reset", ["programming_reset_n", "rst_n_div4", "i_rst_n"])
def test_skew_rewrite_rejects_unskewed_comb_reset(tmp_path: Path, reset: str) -> None:
    """Verify skew.tcl aborts if a loader cell outside the startup timer reads raw reset."""
    src = LOADER.read_text()
    mutated = (
        src.replace(
            "else if (release_auth_q) image_load_reset_n <= 1'b1;",
            f"else if (release_q && !gate_open && {reset}) image_load_reset_n <= 1'b1;",
            1,
        )
        .replace(
            "if (image_load_reset_n || write_offer) release_q <= 1'b0;",
            "if (image_load_reset_n) release_q <= 1'b0;",
            1,
        )
        .replace(
            "aw_command_q && w_key_q && !write_offer;",
            "aw_command_q && w_key_q;",
            1,
        )
    )
    assert mutated != src
    result = _run_hold_sby(tmp_path, mutated, "prove")
    assert result.returncode != 0
    assert re.search(
        rf"Unskewed loader cell still reads (dut\.)?{reset}",
        result.stdout + result.stderr,
    )


DDR_BENCH = r"""
module tb #(parameter integer DDR_BITS = 30);
  localparam logic [31:0] N = 32'd1 << DDR_BITS;
  localparam logic [31:0] T = N - (N >> 7);

  logic clk, rst_n, cpu_idle;
  logic i_offer, i_read;
  logic [31:0] i_addr, i_data;
  logic [3:0] i_we;
  wire load_enable, load_busy;
  xilinx_frost_subsystem dut (
      .i_clk(clk), .i_clk_div4(clk), .i_rst_n(rst_n),
      .o_ddr_load_enable(load_enable), .i_ddr_load_busy(load_busy)
  );
  wire running = dut.frost_processor.i_rst_n;
  wire response = dut.bram_loader.axi_write_response_valid;

  // Drive both directions at once and let their responses stall independently.
  logic [31:0] addr;
  logic [7:0] len;
  logic [2:0] size;
  logic [1:0] burst;
  logic ax, w, last, wlast, accept, b, r, take_b, take_r;
  wire awready, wready, arready, bvalid, rvalid, bid, rid, rlast;
  wire [1:0] bresp, rresp;
  wire [31:0] data;
  wire maw, mw, mar, mbready, mrready, mlast;
  wire [31:0] mawa, mara, mdata;
  wire [7:0] mawl, marl;
  wire [3:0] mstrb;
  xilinx_ddr_guard #(.DDR_BITS(DDR_BITS)) guard (
      .jtag_clk(clk), .jtag_aresetn(rst_n), .load_enable, .load_busy,
      .s_axi_awvalid(ax), .s_axi_awready(awready), .s_axi_awid(1'b1),
      .s_axi_awaddr(addr), .s_axi_awlen(len), .s_axi_awsize(size), .s_axi_awburst(burst),
      .s_axi_wvalid(w), .s_axi_wready(wready), .s_axi_wlast(wlast),
      .s_axi_wdata(32'hcafef00d), .s_axi_wstrb(4'h7),
      .s_axi_bready(take_b), .s_axi_bvalid(bvalid), .s_axi_bid(bid), .s_axi_bresp(bresp),
      .s_axi_arvalid(ax), .s_axi_arready(arready), .s_axi_arid(1'b1),
      .s_axi_araddr(addr), .s_axi_arlen(len), .s_axi_arsize(size), .s_axi_arburst(burst),
      .s_axi_rready(take_r), .s_axi_rvalid(rvalid), .s_axi_rid(rid), .s_axi_rresp(rresp),
      .s_axi_rdata(data), .s_axi_rlast(rlast),
      .m_axi_awvalid(maw), .m_axi_awready(accept), .m_axi_awaddr(mawa), .m_axi_awlen(mawl),
      .m_axi_wvalid(mw), .m_axi_wready(accept), .m_axi_wdata(mdata),
      .m_axi_wstrb(mstrb), .m_axi_wlast(mlast),
      .m_axi_bready(mbready), .m_axi_bvalid(b), .m_axi_bresp(2'b00),
      .m_axi_arvalid(mar), .m_axi_arready(accept), .m_axi_araddr(mara), .m_axi_arlen(marl),
      .m_axi_rready(mrready), .m_axi_rvalid(r), .m_axi_rdata(32'h1234abcd),
      .m_axi_rresp(2'b00), .m_axi_rlast(last)
  );

  task automatic tick;
    #1;
    assert (!running || (!load_enable && !load_busy));
    clk = 1;
    #1;
    clk = 0;
    #1;
  endtask

  task automatic command(input logic [31:0] word);
    i_data = word;
    i_offer = 1;
    tick();
    i_offer = 0;
  endtask

  task automatic transfer(input logic [31:0] start, input integer beats,
                          input bit wr_ok, rd_ok, input bit release_during_stall = 0,
                          input bit invert_wlast = 0);
    bit b_first;
    b_first = release_during_stall && DDR_BITS == 31;
    addr = start;
    len = 8'(beats-1);
    last = beats == 1;
    wlast = invert_wlast ? !last : last;
    w = 1;
    tick();
    assert (!wready && !mw && awready && arready);
    ax = 1;
    tick();
    ax = 0;
    addr = ~start;
    len = 0;
    // Hold the address channels stalled. Rejected write data can drain.
    assert (maw == wr_ok && mar == rd_ok && mw == wr_ok);
    assert (!wr_ok || (mawa == start && mawl == beats - 1));
    assert (!rd_ok || (mara == start && marl == beats - 1));
    if (release_during_stall) begin
      command(32'h444f4e45);
      repeat (20) tick();
      assert (!running && !load_enable && load_busy && maw && mar && mw);
    end
    accept = 1;
    for (int beat = 0; beat < beats; beat++) begin
      last = beat == beats-1;
      wlast = invert_wlast ? !last : last;
      #1;
      assert (wready && !bvalid && mw == wr_ok);
      assert (!mw || (mdata == 32'hcafef00d && mstrb == 7 && mlast == last));
      assert (maw == (wr_ok && beat == 0) && mar == (rd_ok && beat == 0));
      tick();
    end
    w = 0;
    accept = 0;
    b = wr_ok;
    r = rd_ok;
    if (b_first) begin
      take_b = 1;
      #1;
      assert (mbready && bvalid && bid && bresp == 0);
      tick();
      b = 0;
      take_b = 0;
    end
    for (int beat = 0; beat < beats; beat++) begin
      last = beat == beats-1;
      repeat (2) begin
        #1;
        assert (!maw && !mw && !mar && !mrready && !mbready);
        assert (bvalid == !b_first && bid && bresp == (wr_ok ? 0 : 3));
        if (release_during_stall) assert (!running && load_busy);
        assert (rvalid && rid && rresp == (rd_ok ? 0 : 3) && rlast == last);
        assert (data == (rd_ok ? 32'h1234abcd : 0));
        tick();
      end
      take_r = 1;
      #1;
      assert (mrready == rd_ok);
      tick();
      take_r = 0;
    end
    r = 0;
    assert (!rvalid);
    if (!b_first) begin
      assert (bvalid);
      if (release_during_stall) assert (!running && load_busy);
      take_b = 1;
      #1;
      assert (mbready == wr_ok);
      tick();
      b = 0;
      take_b = 0;
    end
    assert (!bvalid && !load_busy);
  endtask

  initial begin
    clk = 0;
    rst_n = 0;
    cpu_idle = 0;
    i_offer = 0;
    i_read = 0;
    ax = 0;
    w = 0;
    accept = 0;
    b = 0;
    r = 0;
    take_b = 0;
    take_r = 0;
    i_addr = 32'h7fffc;
    i_we = 15;
    size = 2;
    burst = 1;
    repeat (8) tick();
    rst_n = 1;
    repeat (66000) tick();
    assert (running);
    transfer(0, 2, 0, 0);
    transfer(T, 1, 0, 0);
    transfer(N, 1, 1, 1);
    transfer(N+12, 1, 1, 1);
    transfer(N+'h300, 1, 0, 1);
    transfer(N, 2, 0, 1);
    transfer(N+'h8000, 1, 0, 0);

    // An outstanding CPU response outlasts the BRAM drain timer.
    command(32'h484f4c44);
    repeat (1200) begin
      tick();
      assert (!load_enable && !response);
    end
    transfer(0, 1, 0, 0);
    cpu_idle = 1;
    repeat (1200) tick();
    assert (load_enable && !running);
    transfer(0, 1, 1, 1);
    transfer(0, 2, 1, 1, 0, 1);
    transfer(T, 2, 0, 0, 0, 1);
    transfer(T, 256, 0, 0);
    transfer(T-4, 2, 0, 0);
    transfer(N-4, 1, 0, 0);
    transfer(32'hfffffffc, 2, 0, 0);
    transfer(1, 1, 0, 0);
    size = 3;
    transfer(0, 1, 0, 0);
    size = 2;
    burst = 2;
    transfer(0, 4, 0, 0);
    burst = 1;
    transfer(T-1024, 256, 1, 1, 1);
    repeat (5) tick();
    assert (running);
    transfer(T-4, 1, 0, 0);
    $finish;
  end
endmodule
"""


@pytest.mark.parametrize("bits", [30, 31])
def test_ddr_image_interlock(tmp_path: Path, bits: int) -> None:
    """Check JTAG admission, CPU drain, burst errors and reset through the last response."""
    if shutil.which("verilator") is None:
        pytest.skip("verilator is not installed in this environment")
    frost = (ROOT / "hw/rtl/frost.sv").read_text()
    (tmp_path / "frost.sv").write_text(
        frost[: frost.index("\n);\n") + 4]
        + "  always_ff @(posedge i_clk) o_soc_rst <= !i_rst_n;\n"
        + "  assign o_cpu_axi_idle = tb.cpu_idle;\nendmodule\n"
    )
    (tmp_path / "tb.sv").write_text(LOADER_STUBS + DDR_BENCH)
    for command in (
        [
            "verilator",
            "--binary",
            "--timing",
            "--assert",
            "-j",
            "4",
            "-Wno-fatal",
            "-Wno-lint",
            "-DSYNTHESIS",
            "-DFROST_RVY=1",
            "-DFROST_RVY_HYBRID=1",
            "--top-module",
            "tb",
            f"-GDDR_BITS={bits}",
            str(ROOT / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv"),
            "frost.sv",
            str(ROOT / "hw/rtl/lib/cdc/cdc_sync.sv"),
            str(ROOT / "tests/fixtures/x3/axi_bram_ctrl_0.sv"),
            str(LOADER),
            str(WRAPPER),
            str(ROOT / "boards/xilinx_ddr_guard.v"),
            "tb.sv",
        ],
        ["obj_dir/Vtb"],
    ):
        result = subprocess.run(
            command, cwd=tmp_path, capture_output=True, text=True, timeout=120
        )
        assert result.returncode == 0, result.stdout + result.stderr
