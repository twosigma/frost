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

"""Prove speculative-request factoring preserves the complete L2 TLB state."""

from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
# Original idle control with repeated request qualification. Drive the
# response selectors together in both versions.
LEGACY_IDLE = """\
        S_IDLE: begin
          // Capture the idle lookup metadata unconditionally so the request
          // valid path does not gate these registers' clock enables. On a
          // matching speculative request i_spec_valid is clear and i_req_vpn
          // and i_asid already match vpn_q, set_q, and asid_q.
          vpn_q <= i_spec_valid ? i_spec_vpn : i_req_vpn;
          asid_q <= i_asid;
          set_q <= i_spec_valid ? i_spec_vpn[SetBits-1:0] : i_req_vpn[SetBits-1:0];
          victim_q <= victim;
          sp_victim_q <= sp_victim;
          if (i_req_valid && o_req_ready) begin
            if (spec_hit_req) begin
              if (any_hit_all) begin
                {hit_select_q, hit_resp_valid_q} <= '1;
                state_q <= S_IDLE;
              end else begin
                state_q <= i_ptw_req_ready ? S_WAIT : S_FWD;
              end
            end else begin
              state_q <= S_CMP;
            end
          end else if (i_spec_valid && o_req_ready) begin
            spec_valid_q <= 1'b1;
          end
        end
"""


def replace_idle(source: str, branch: str) -> str:
    """Replace only the production idle arm; all other RTL stays identical."""
    start = source.index("        S_IDLE: begin", source.index("  assign spec_hit_req"))
    end = source.index("        S_CMP: begin", start)
    return source[:start] + branch + source[end:]


@pytest.mark.parametrize(
    "corrupt", [False, True], ids=["equivalent", "reject_wrong_state"]
)
def test_request_state_equivalence(tmp_path: Path, corrupt: bool) -> None:
    """Compare all outputs and state, and reject losing a nonspeculative lookup."""
    yosys = shutil.which("yosys")
    if yosys is None:
        pytest.skip("Yosys is required for the sequential equivalence proof")
    source = (ROOT / "hw/rtl/cpu_and_mem/cpu/mmu/l2tlb.sv").read_text()
    gold = tmp_path / "gold.sv"
    gate = tmp_path / "gate.sv"
    gold.write_text(
        replace_idle(source, LEGACY_IDLE)
        .replace("module l2tlb #(", "module gold #(")
        .replace("endmodule : l2tlb", "endmodule : gold")
    )
    if corrupt:
        needle = "state_q <= S_CMP;"
        assert source.count(needle) == 1
        source = source.replace(needle, "state_q <= S_IDLE;")
    gate.write_text(
        source.replace("module l2tlb #(", "module gate #(").replace(
            "endmodule : l2tlb", "endmodule : gate"
        )
    )
    script = tmp_path / "equiv.ys"
    commands = []
    for top in ("gold", "gate"):
        commands += [
            f"read_verilog -sv -DSYNTHESIS {ROOT}/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv {tmp_path}/{top}.sv",
            f"hierarchy -top {top} -chparam SETS 2 -chparam WAYS 2 -chparam SP_ENTRIES 2",
            "proc; memory_map; opt_clean",
            f"design -stash {top}",
        ]
    commands += [
        "design -copy-from gold -as gold gold",
        "design -copy-from gate -as gate gate",
        "equiv_make gold gate equiv",
        "hierarchy -top equiv",
        "equiv_simple -undef -seq 2",
        "equiv_induct -undef -seq 4",
        "equiv_status -assert",
    ]
    script.write_text("\n".join(commands) + "\n")
    result = subprocess.run(
        [yosys, "-Q", "-T", "-s", str(script)],
        check=False,
        capture_output=True,
        text=True,
        timeout=180,
    )
    (tmp_path / "equiv.log").write_text(result.stdout + result.stderr)
    if corrupt:
        assert result.returncode != 0, "The wrong next state passed equivalence"
        assert "unproven $equiv cells" in result.stderr, result.stdout + result.stderr
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Equivalence successfully proven" in result.stdout, result.stdout
