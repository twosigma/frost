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

The simulation uses the board wrapper with stubs for the CPU system and vendor
primitives. test_fpga_managed_flows.py checks the loader's side.
"""

from pathlib import Path
import re
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "boards/xilinx_frost_subsystem.sv"

# The BRAM controller stub drives its memory port straight from the bench.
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
endmodule

module axi_bram_ctrl_0 (
    input logic s_axi_aclk, s_axi_aresetn,
    input logic [18:0] s_axi_awaddr, s_axi_araddr,
    input logic [31:0] s_axi_wdata,
    input logic [2:0] s_axi_awprot, s_axi_arprot,
    input logic [3:0] s_axi_wstrb,
    input logic s_axi_awvalid, s_axi_wvalid, s_axi_bready, s_axi_arvalid, s_axi_rready,
    output logic s_axi_awready, s_axi_wready, s_axi_bvalid, s_axi_arready, s_axi_rvalid,
    output logic [1:0] s_axi_bresp, s_axi_rresp,
    output logic [31:0] s_axi_rdata,
    output logic bram_clk_a, bram_en_a,
    output logic [3:0] bram_we_a,
    output logic [18:0] bram_addr_a,
    output logic [31:0] bram_wrdata_a,
    input logic [31:0] bram_rddata_a
);
  assign bram_en_a = tb.i_en;
  assign bram_we_a = tb.i_we;
  assign bram_addr_a = tb.i_addr;
  assign bram_wrdata_a = tb.i_data;
endmodule

module BSCANE2 #(parameter int JTAG_CHAIN = 1) (
    output logic CAPTURE, DRCK, RESET, RUNTEST, SEL, SHIFT, TCK, TDI, TMS, UPDATE,
    input logic TDO
);
endmodule

module tb (
    input logic i_clk, i_rst_n, i_en,
    input logic [3:0] i_we,
    input logic [18:0] i_addr,
    input logic [31:0] i_data,
    output logic o_cpu_rst_n, o_mem_en,
    output logic [3:0] o_mem_we,
    output logic [31:0] o_mem_addr, o_mem_data
);
  xilinx_frost_subsystem dut (.i_clk(1'b0), .i_clk_div4(i_clk), .i_rst_n);
  assign o_cpu_rst_n = dut.frost_processor.i_rst_n;
  assign o_mem_en = dut.frost_processor.i_instr_mem_en;
  assign o_mem_we = dut.frost_processor.i_instr_mem_we;
  assign o_mem_addr = dut.frost_processor.i_instr_mem_addr;
  assign o_mem_data = dut.frost_processor.i_instr_mem_wrdata;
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

// Drive one cycle of the memory port and check the forwarded access and the CPU.
static void access(bool en, uint8_t we, uint32_t addr, uint32_t data, bool running) {
    top.i_en = en;
    top.i_we = we;
    top.i_addr = addr;
    top.i_data = data;
    top.eval();
    const bool image = en && addr < 0x40000;
    require(top.o_mem_en == image, "wrong BRAM enable");
    require(!image || (top.o_mem_we == we && top.o_mem_addr == addr && top.o_mem_data == data),
            "wrong BRAM write");
    require(addr < 0x40000 || top.o_mem_we == 0, "a command strobed the BRAM");
    clock(1, running);
    top.i_en = 0;
    top.i_we = 0;
}

int main(int, char** argv) {
    const uint32_t command = 0x7fffc, key = 0x444f4e45, startup = 1 << 16;
    top.i_rst_n = 0;
    clock(8, false);
    top.i_rst_n = 1;
    clock(startup + 1, false);
    clock(1000, true);  // The configured image runs without a loader.

    if (argv[1] == std::string("stall")) {
        access(true, 0xf, 4, 0x13, false);
        clock((1u << 27) + 1000, false);
        // The board reset covers the programming port but does not end the hold.
        top.i_rst_n = 0;
        clock(8, false);
        top.i_rst_n = 1;
        clock(startup + 1000, false);
        access(true, 0xf, 0, 0x13, false);
        access(true, 0xf, command, key, true);
        clock(1000, true);
        access(true, 0xf, 0, 0x13, false);
        clock(1000, false);
        return 0;
    }

    // Neither reads nor idle cycles start a hold.
    access(true, 0, 0, key, true);
    access(true, 0, command, key, true);
    access(false, 0xf, 0, 0x13, true);
    access(true, 0xf, command, 0x484f4c44, false);
    // The key releases the CPU only with all strobes, at the command address.
    for (uint32_t bit = 2; bit < 19; ++bit) access(true, 0xf, command ^ (1u << bit), key, false);
    for (uint32_t bit = 0; bit < 32; ++bit) access(true, 0xf, command, key ^ (1u << bit), false);
    for (uint8_t we = 0; we < 0xf; ++we) access(true, we, command, key, false);
    access(false, 0xf, command, key, false);
    access(true, 0xf, command, key, true);
    // Any byte of the window starts a hold.
    for (uint8_t we = 1; we; we = (we << 1) & 0xf) {
        access(true, we, 0x3fffc, key, false);
        access(true, 0xf, command, key, true);
    }
    // The port ignores commands while it is in reset.
    access(true, 0xf, 0, 0x13, false);
    top.i_rst_n = 0;
    clock(8, false);
    top.i_en = 1;
    top.i_we = 0xf;
    top.i_addr = command;
    top.i_data = key;
    clock(8, false);
    top.i_en = 0;
    top.i_rst_n = 1;
    clock(startup + 1000, false);
    access(true, 0xf, command, key, true);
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
        frost[: frost.index("\n);\n") + 4] + "endmodule\n"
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
    ``decode`` flips each word-address bit of the command address and each key
    bit in turn, and tries each incomplete strobe mask.
    """
    result = subprocess.run(
        [str(wrapper), scenario], capture_output=True, text=True, timeout=300
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_loader_and_controller_match_the_wrapper() -> None:
    """The command, the key and the window size agree across RTL and Tcl."""
    rtl = WRAPPER.read_text()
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
