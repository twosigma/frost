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

"""Run short vector writes with every register unknown after reset.

Verilator gives each register a known start value. Yosys sim keeps it unknown
until something writes it, and an assertion on an unknown value fails there.
A short vl leaves tail bytes unknown, and a packed dot may accumulate into a
register that no instruction has written. Both are legal, so the checks of
vec_unit and vec_engine must accept them. The idle FP reader can also
have an unknown owner while this program runs.
"""

from pathlib import Path
import re
import shutil
import subprocess

import pytest

from slang_frontend import ROOT, expand_filelist

CPU = ROOT / "hw/rtl/cpu_and_mem/cpu"

# Word, vtype and vl of each instruction, in program order.
PROGRAM = (
    (0x5E02B257, 0x10, 1),  # vmv.v.i v4, 5       (e32, m1)
    (0x2E40B457, 0x10, 1),  # vxor.vi v8, v4, 1   (e32, m1)
    (0x96422657, 0x10, 1),  # vmul.vv v12, v4, v4 (e32, m1)
    (0xB342E057, 0x12, 32),  # vdot4a.vx v0, v20, x5 (e32, m4)
)

TESTBENCH = """
module four_state_tb (input logic i_clk);
  localparam int TagWidth = riscv_pkg::ReorderBufferTagWidth;
  localparam int Count = @COUNT@;
  logic [31:0] words[Count];
  logic [8:0] vtypes[Count];
  logic [15:0] lengths[Count];
@PROGRAM@
  // Allocate one instruction a clock, then retire them in order. The commit
  // appears on the clock after its instruction leaves the head.
  logic [6:0] cycle = '0;
  logic [2:0] head_q, commit_tag_q;
  logic commit_q, commit_hold, idle;
  wire rst = cycle < 7'd3;
  wire [2:0] slot = 3'(cycle - 7'd3);
  wire leave = cycle >= 7'd10 && head_q < 3'(Count) && !commit_hold;
  always_ff @(posedge i_clk) begin
    if (cycle != '1) cycle <= cycle + 7'd1;
    commit_tag_q <= head_q;
    if (rst) begin
      head_q <= '0;
      commit_q <= 1'b0;
    end else begin
      commit_q <= leave;
      if (leave) head_q <= head_q + 3'd1;
    end
  end
  vec_unit #(
      .VLEN(256),
      .CACHED_TIER_EN(1),
      .VMU_CONCURRENT(1),
      .DOT_FP_PAIR(1)
  ) dut (
      .i_clk(i_clk), .i_rst(rst), .i_fatal_stop(1'b0),
      .i_alloc(!rst && cycle < 7'(3 + Count)), .i_alloc_tag(TagWidth'(slot)),
      .i_alloc_is_varith(1'b1), .i_alloc_fault(1'b0), .i_alloc_is_vtox(1'b0),
      .i_alloc_is_vmem(1'b0), .i_alloc_is_vload(1'b0), .i_alloc_is_vcfg(1'b0),
      .i_alloc_vtype(vtypes[slot[1:0]]), .i_alloc_vmt_idx('0), .i_alloc_insn(words[slot[1:0]]),
      .i_alloc_2(1'b0), .i_alloc_tag_2('0),
      .i_commit_valid(commit_q), .i_commit_tag(TagWidth'(commit_tag_q)),
      .i_commit_exception(1'b0), .i_commit_value(64'h7f01),
      .i_vcfg_commit_valid(1'b0), .i_vl(lengths[commit_tag_q[1:0]]),
      .i_vtype(vtypes[commit_tag_q[1:0]]), .i_vstart('0), .i_vxrm('0), .i_frm('0),
      .i_alloc_is_vfscalar(1'b0), .i_fp_read_data('0),
      .i_head_tag(TagWidth'(head_q)), .i_rob_empty(head_q == 3'(Count)), .i_head_safe(1'b1),
      .i_flush_all(1'b0), .i_flush_spec(1'b0), .i_flush_en(1'b0), .i_flush_tag('0),
      .i_csr_wb_pending(1'b0), .i_sq_committed_empty(1'b1), .i_int_take_armed(1'b0),
      .i_rf_read_data('0), .i_translate(1'b0), .i_eff_priv_u(1'b0), .i_sum(1'b0), .i_mxr(1'b0),
      .i_pm_mode('0), .i_tlb_invalidate(1'b0),
      .i_walk_req_ready(1'b1), .i_walk_resp_valid(1'b0), .i_walk_resp('0),
      .i_lc_req_ready(1'b1), .i_lc_resp_valid(1'b0), .i_lc_resp_id('0), .i_lc_resp_data('0),
      .i_lc_resp_error(1'b0),
      .i_unc_port_ready(1'b1), .i_unc_resp_valid(1'b0), .i_unc_resp_data('0),
      .i_unc_resp_error(1'b0),
      .i_grant(1'b1), .o_commit_hold(commit_hold), .o_idle(idle)
  );
  // The same comparisons as p_pair_group_write and p_pair_aux_write, without
  // case equality. Unknown result bytes must make them fail, which shows that
  // the simulation is four-state and that the program writes such bytes.
  wire [4:0] port_row = dut.u_engine.rf_waddr[0];
  wire [31:0] port_enable = dut.u_engine.rf_wbe[0];
  wire [255:0] port_data = dut.u_engine.rf_wdata[0];
  always_ff @(posedge i_clk) begin
    if (!rst) begin
      if (dut.u_engine.int_we)
        plain_group_write :
        assert ({port_row, port_enable, port_data} ==
            {dut.u_engine.int_waddr, dut.u_engine.int_wbe, dut.u_engine.int_wdata});
      if (dut.u_engine.aux_we)
        plain_aux_write :
        assert ({port_row, port_enable, port_data} ==
            {dut.u_engine.aux_waddr, dut.u_engine.aux_wbe, dut.u_engine.aux_wdata});
      // The first group writes one word of v4, and v8 receives its known word
      // beside a tail copied from the unknown rest of v4.
      short_tail : cover (dut.u_engine.int_we && port_row == 5'd8 && port_enable == 32'hf &&
          port_data[31:0] == 32'd4 && (^port_data[255:32]) === 1'bx);
      short_product : cover (dut.u_engine.aux_we && port_row == 5'd12 &&
          port_data[31:0] == 32'd25);
      unwritten_dot : cover (dut.u_engine.aux_we && port_row < 5'd4 && (|port_enable) &&
          (^port_data) === 1'bx);
      drained : cover (cycle > 7'd20 && head_q == 3'(Count) && idle);
    end
  end
endmodule
"""


@pytest.mark.synthesis
def test_unknown_result_bytes(tmp_path: Path) -> None:
    """Accept unknown data that port 0 carries unchanged; report any other check."""
    yosys = shutil.which("yosys")
    if yosys is None:
        pytest.skip("Yosys is required")
    program = "\n".join(
        f"  assign words[{i}] = 32'h{word:08x};\n"
        f"  assign vtypes[{i}] = 9'h{vtype:03x};\n"
        f"  assign lengths[{i}] = 16'd{vl};"
        for i, (word, vtype, vl) in enumerate(PROGRAM)
    )
    bench = tmp_path / "four_state_tb.sv"
    bench.write_text(
        TESTBENCH.replace("@PROGRAM@", program).replace("@COUNT@", str(len(PROGRAM)))
    )
    # The checks are simulation code, so SYNTHESIS stays undefined. The reader
    # does not support $isunknown, so the one module that calls it loses its checks.
    (tmp_path / "checks_off.sv").write_text("`define SYNTHESIS\n")
    (tmp_path / "checks_on.sv").write_text("`undef SYNTHESIS\n")
    sources = [
        str(CPU / "riscv_pkg.sv"),
        str(CPU / "misaligned/ma_pkg.sv"),
        str(CPU / "ex_stage/fpu/bf16_convert.sv"),
        str(CPU / "ex_stage/fpu/fp_pipe_lzc.sv"),
        str(CPU / "ex_stage/fpu/fp_fma_pipe.sv"),
        *expand_filelist(CPU / "vector/vector.f"),
    ]
    at = sources.index(str(CPU / "vector/vec_fp_contexts.sv"))
    sources[at : at + 1] = ["checks_off.sv", sources[at], "checks_on.sv"]
    script = "\n".join(
        (
            "read_slang --no-synthesis-define --single-unit --top four_state_tb "
            f"-I {CPU / 'vector'} {' '.join(sources)} {bench.name}",
            "hierarchy -check -top four_state_tb",
            "proc",
            "flatten",
            "opt_clean",
            "async2sync",
            "chformal -lower",
            "select -assert-count 1 c:*.p_pair_group_write",
            "select -assert-count 1 c:*.p_pair_aux_write",
            "select -assert-count 1 c:*.p_return_ready",
            "sim -clock i_clk -n 64",
        )
    )
    result = subprocess.run(
        [yosys, "-Q", "-T", "-p", script],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=300,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output[-4000:]
    failed = set(re.findall(r"Assertion four_state_tb\.(\S+) .*failed", output))
    reached = set(re.findall(r"Cover four_state_tb\.(\S+) .*reached", output))
    assert failed == {"plain_group_write", "plain_aux_write"}, sorted(failed)
    assert reached == {"short_tail", "short_product", "unwritten_dot", "drained"}
