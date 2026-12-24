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

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "boards/xilinx_frost_subsystem.sv"
LOADER = ROOT / "boards/xilinx_bram_loader.sv"

# The bridge stub offers one write for each request of the bench, or a read for as
# long as it is asked to. Both clocks run at the same rate, and the CPU system
# answers with its registered reset.
BENCH = """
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
