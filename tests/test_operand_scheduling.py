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


"""Check data independence of the scheduling logic between execution units.

For each control bit, walk *all* of its possible drivers, including the
previous value of each register and every write to every RAM location.
A disjoint cone is a simple inductive certificate. If its state starts
equal and its boundary controls stay equal, both its outputs and its next
state stay equal, even with different payloads on every cycle.
"""

from collections.abc import Iterator
import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
FAST_PYTHON_WEIGHT = 475.0
FAST_PYTHON_SHARDABLE = True
FORMAL = ROOT / "formal"
CPU = ROOT / "hw/rtl/cpu_and_mem/cpu"

# These peers supply equal control streams. Mark their data outputs
# separately below. Keep the real stations, shims, adapters, CDB, VIQ,
# group sequencer and VRF arbitration in the traversed netlists.
_SCALAR_PEERS = """
coherent_atomic_select tomasulo_perf_counters
sc_pending_unit sq_early_addr_pipeline lq_coherence_port dmmu
fp_engine fp_div_unit fp_fma_pipe
load_queue vec_cfg_unit divider store_queue
""".split()
_VECTOR_PEERS = """
vec_matrix_exec vec_crypto_exec vec_fp_exec vec_int_exec vec_vrf
vec_head_mmu vec_vmt_completion vec_vmu
""".split()

# Get the bit positions from the same SystemVerilog types as the RTL.
_MASKS = """
module packets(
  output riscv_pkg::rat_lookup_t lookup,
  output riscv_pkg::reorder_buffer_commit_t retire,
  output riscv_pkg::rs_dispatch_t dispatch,
  output riscv_pkg::rs_issue_t issue,
  output riscv_pkg::rs_issue_t address,
  output riscv_pkg::cdb_broadcast_t result,
  output riscv_pkg::cdb_broadcast_t broadcast,
  output riscv_pkg::fu_complete_t completion
);
  always_comb begin
    lookup = '0;
    lookup.value = '1;
    retire = '0;
    retire.value = '1;
    retire.fp_flags = '1;
    dispatch = '0;
    dispatch.src1_value = '1;
    dispatch.src2_value = '1;
    dispatch.src3_value = '1;
    dispatch.imm = '1;
    issue = '0;
    issue.src1_value = '1;
    issue.src2_value = '1;
    issue.src3_value = '1;
    issue.imm = '1;
    address = '0;
    address.src1_value = '1;
    address.imm = '1;
    result = '0;
    result.value = '1;
    broadcast = '0;
    broadcast.value = '1;
    broadcast.fp_flags = '1;
    completion = '0;
    completion.value = '1;
    completion.fp_flags = '1;
  end
endmodule
"""
type Cell = dict[str, Any]
type Bits = list[str | int]


def _elaborate(
    tmp: Path, top: str, options: str, sources: list[Path]
) -> dict[str, Any]:
    script = tmp / f"{top}.ys"
    script.write_text(
        f"read_slang --single-unit --top {top} -DSYNTHESIS {options} "
        + " ".join(str(s) for s in sources)
        + f"\nhierarchy -top {top}\n"
        + f"script {FORMAL}/free_undefined.ys\n"
        + "setattr -mod -unset keep_hierarchy *\nflatten\n"
        + "memory_map -keepdc\nopt -full -keepdc\ntechmap t:$shiftx\nopt_clean\nwrite_json net.json\n"
    )
    subprocess.run(["yosys", "-q", "-s", script], cwd=tmp, timeout=240, check=True)
    return json.loads((tmp / "net.json").read_text())["modules"][top]


def _drivers(cell: Cell, bit: int) -> Iterator[str | int]:
    """Preserve bit positions through packed words and include every control."""
    conn: dict[str, Bits] = cell["connections"]
    kind = cell["type"]
    if kind in {"$mux", "$pmux"}:
        yield conn["A"][bit]
        yield from conn["B"][bit :: len(conn["Y"])]
        yield from conn["S"]
    elif kind == "$bmux":
        yield from conn["A"][bit :: len(conn["Y"])]
        yield from conn["S"]
    elif kind in {"$dff", "$dffe", "$sdff", "$sdffe", "$sdffce"}:
        yield conn["D"][bit]
        for name, bits in conn.items():
            if name not in {"Q", "D"}:
                yield from bits
    elif kind == "$_MUX_":
        yield conn["A"][0]
        yield conn["B"][0]
        yield conn["S"][0]
    elif kind in {"$and", "$or", "$xor", "$xnor", "$not"} and all(
        len(v) == len(conn["Y"]) for v in conn.values()
    ):
        for name, bits in conn.items():
            if name != "Y":
                yield bits[bit]
    else:
        # Conservatively include every input for arithmetic, comparisons,
        # variable shifts and other cells without a bit rule.
        for name, direction in cell["port_directions"].items():
            if direction == "input":
                yield from conn[name]


class _Model:
    def __init__(
        self, module: dict[str, Any], masks: dict[str, Any], peers: list[str]
    ) -> None:
        """Index every output pin by its unique driver."""
        self.nets = module["netnames"]
        self.masks = masks
        self.secrets: dict[int, str] = {}
        self.controls: dict[int, str] = {}
        self.drivers: dict[int, tuple[Cell, int]] = {}
        self.inputs = {
            bit
            for port in module["ports"].values()
            if port["direction"] == "input"
            for bit in port["bits"]
        }
        for cell in module["cells"].values():
            kind = cell["type"]
            for name, bits in cell["connections"].items():
                if cell["port_directions"][name] != "output":
                    continue
                if kind in peers:
                    self.inputs.update(bits)
                else:
                    assert kind.startswith("$") and not kind.startswith("$paramod"), (
                        kind
                    )
                    for i, bit in enumerate(bits):
                        assert bit not in self.drivers
                        self.drivers[bit] = (cell, i)

    def mark(
        self, names: str, *, private: bool = False, packet: str = "", prefix: str = ""
    ) -> None:
        """Mark data fields as secret and scheduling fields as observations."""
        for name in names.split():
            wire = prefix + name
            bits = self.nets[wire]["bits"]
            mask = (
                self.masks[packet]["bits"]
                if packet
                else ["1" if private else "0"] * len(bits)
            )
            for bit, m in zip(bits, mask, strict=True):
                assert m in {"0", "1"}
                if isinstance(bit, int):
                    if m == "1":
                        self.secrets[bit] = wire
                    elif not private:
                        self.controls[bit] = wire

    def public_address(self) -> None:
        """Cut the two public memory address operands at issue."""
        # The misalignment check in the wrapper feeds a store exception
        # into the CDB. A non-Zkt store must use the same address operands.
        bits = self.nets["o_mem_rs_issue"]["bits"]
        mask = self.masks["address"]["bits"]
        assert mask.count("1") == 128
        for bit, field in zip(bits, mask, strict=True):
            if field == "1" and isinstance(bit, int):
                self.inputs.add(bit)
                self.secrets.pop(bit)

    def _cone(
        self, roots: dict[int, str], *, stop_at: set[int] | None = None
    ) -> dict[int, str]:
        """Trace all drivers. Only a connectivity check can stop at a match."""
        queue = list(roots)
        reached = dict(roots)
        for bit in queue:
            if stop_at is not None and bit in stop_at:
                break
            if bit in self.inputs:
                continue
            assert bit in self.drivers, (bit, reached[bit])
            for src in _drivers(*self.drivers[bit]):
                if isinstance(src, int) and src not in reached:
                    reached[src] = reached[bit]
                    queue.append(src)
        return reached

    def check(self) -> None:
        """Reject even a single operand bit in a control cone."""
        assert self.controls and self.secrets
        reached = self._cone(self.controls)
        for bit, name in self.secrets.items():
            assert bit not in reached, f"{name} can reach {reached[bit]}"

    def require_path(self, source: str, dest: str, *, packet: str = "") -> None:
        """Guard against a disconnected data path passing vacuously."""
        src = self.nets[source]["bits"]
        mask = self.masks[packet]["bits"] if packet else ["1"] * len(src)
        data = {
            bit
            for bit, field in zip(src, mask, strict=True)
            if field == "1" and isinstance(bit, int)
        }
        assert data and data <= self.secrets.keys()
        reached = self._cone(
            {bit: dest for bit in self.nets[dest]["bits"] if isinstance(bit, int)},
            stop_at=data,
        )
        assert data.intersection(reached), (source, dest)


def _model(tmp: Path, *, vlen: int, vector: bool) -> _Model:
    mask = tmp / "packets.sv"
    mask.write_text(_MASKS)
    fields = _elaborate(tmp, "packets", "", [CPU / "riscv_pkg.sv", mask])["ports"]
    args = f"-GVLEN={vlen}"
    if vector:
        top, manifest, peers = "vec_unit", "vec_issue_admission", _VECTOR_PEERS
        if vlen == 128:
            args += " -GFP_ROLLING=0 -GDOT_FP_PAIR=0"
    else:
        top, manifest, peers = "tomasulo_wrapper", "tomasulo_wrapper", _SCALAR_PEERS
        args += (
            " -GSPLIT_RS_DISPATCH=1 -GENABLE_DISPATCH_DONE_REPAIR=1"
            " -GCL_PRODUCT_WAKEUP=1 -GROB_SHARED_LINK_BANK=1 -GVECTOR=1"
        )
    files = (FORMAL / f"{manifest}.sby").read_text().split("[files]")[-1]
    paths = [
        (FORMAL / s).resolve()
        for s in files.splitlines()
        if s.startswith("../hw/") and s.endswith(".sv")
    ]
    if not vector:
        paths.append(CPU / "vector/vec_cfg_unit.sv")
        paths.append(CPU / "tomasulo/reorder_buffer/rob_link_value_ram.sv")
    args += "".join(f" --blackboxed-module {peer}" for peer in peers)
    return _Model(_elaborate(tmp, top, args, paths), fields, peers)


@pytest.mark.parametrize("vlen", [128, 256, 512])
def test_integer_scheduling(tmp_path: Path, vlen: int) -> None:
    """Cover rename, issue, early wakeups, both CDB lanes and retirement."""
    m = _model(tmp_path, vlen=vlen, vector=False)
    for kind in ("int", "mul", "mem", "fp"):
        port = f"i_{kind}_rs_dispatch"
        m.mark(f"{port} {port}_2", packet="dispatch", private=True)
        m.mark(f"{kind}_rs_wakeup_0 {kind}_rs_wakeup_1", packet="broadcast")
    for i in range(8):
        m.mark(f"i_fu_complete_{i}", packet="completion", private=True)
        m.mark(f"cdb_arb_in_{i}", packet="completion")
    for i in range(1, 7):
        m.mark(f"bypass_value_{i}", private=True)
    m.mark(
        "alu_shim_out alu2_shim_out mul_shim_out lq_early_wakeup_load",
        packet="completion",
    )
    m.mark(
        """o_rs_issue int_rs_issue_w int_rs_issue_2_w int_rs_issue_raw int_rs_issue_2_raw
              mul_rs_issue_raw o_mul_rs_issue o_mem_rs_issue o_fp_rs_issue""",
        packet="issue",
    )
    # VFSLIDE1UP/DOWN.VF pass the scalar input through VARITH_F on
    # the fast FP pipeline. Keep the tracker and its actual competition
    # with FMA for forwarding, skid space and the result FIFO.
    m.mark("fp_shim_out fp_pipe_out", packet="completion")
    m.mark("fp_fwd_value", private=True)
    m.mark("e_result d_result e_flags d_flags", private=True, prefix="u_fp_shim.")
    m.mark(
        "pipe_result pipe_flags fast_result fast_flags",
        private=True,
        prefix="u_fp_shim.g_pipe.",
    )
    m.mark("""
        fp_busy fp_pipe_busy fp_pipe_active fp_pipe_adapter_result_pending fp_rs_fu_ready
        fp_fwd_wake_tag fp_fwd_wake_valid
    """)
    m.mark(
        """
        fast_in fast_trk_valid fast_trk_flushed fast_direct_push fast_offer fma_offer
        fast_skid_push fast_skid_pop fast_skid_count fifo_push fifo_pop fifo_count
    """,
        prefix="u_fp_shim.g_pipe.",
    )
    # Both rename slots and the ROB's registered and live outputs.
    for suffix in ("", "_2"):
        for kind, count in (("int", 2), ("fp", 3)):
            for src in range(1, count + 1):
                m.mark(f"i_{kind}_regfile_data{src}{suffix}", private=True)
                m.mark(f"o_{kind}_src{src}{suffix}", packet="lookup")
    m.mark("cdb_bus cdb_bus_2", packet="broadcast")
    m.mark("o_commit_comb o_commit_comb_2 o_commit o_commit_2", packet="retire")
    m.mark("""
        o_alloc_resp o_alloc_resp_2 o_rob_full o_rob_full_for_2 o_rob_empty o_rob_count
        rob_entry_valid rob_entry_done o_checkpoint_available o_checkpoint_alloc_id
        o_commit_valid_raw o_commit_2_valid_raw o_trap_pending
        o_head_bypass_int_we_early o_head_bypass_fp_we_early
        o_head_next_bypass_int_we_early o_head_next_bypass_fp_we_early
    """)
    # A store conditional is outside Zkt. Its success indication also
    # controls store retirement. Compare under the same SC outcome.
    (sc,) = m.nets["commit_q_sc_failed"]["bits"]
    assert isinstance(sc, int) and sc in m.drivers
    m.inputs.add(sc)
    m.public_address()
    m.mark(
        """o_cdb o_cdb_2 cdb_bus_comb cdb_bus_2_comb int_rs_lane_1
              int_issue_wakeup_0 int_issue_wakeup_1""",
        packet="broadcast",
    )
    m.mark("""
        o_cdb_grant o_int_rs_full o_mul_rs_full o_rs_full o_rs_count o_rs_empty o_int_rs_full_for_2
        o_mem_rs_full o_fp_rs_full o_mul_rs_full_for_2 o_mul_rs_count o_mul_rs_empty int_cl_injected int_cl_offer
        int_rs_fu_ready int_rs_fu_ready_2 int_rs_port0_admit_ready mul_rs_fu_ready
        int_rs_issue_staged_ready int_rs_issue_staged int_b2b_allow_next
        int_rs_issue_cdb_tag int_rs_issue_cdb_2_tag
        int_b2b_lane_valid int_b2b_lane_tag int_b2b_lane_admitted int_b2b_allow_q
        alu_fu_busy alu2_fu_busy muldiv_busy div_busy mul_shim_next_tag mul_shim_is_cl
        alu_adapter_result_pending alu2_adapter_result_pending
        mul_adapter_result_pending int_rs_issue_cdb_tag_bank int_rs_issue_cdb_2_tag_bank
        int_rs_issue_cdb_valid int_rs_issue_cdb_2_valid
        cdb_lane0_select_alu_live_comb cdb_lane0_select_alu2_live_comb
        cdb_lane1_select_alu_live_comb cdb_lane1_select_alu2_live_comb
    """)
    m.check()
    m.require_path("i_int_rs_dispatch", "o_rs_issue", packet="dispatch")
    m.require_path("i_mul_rs_dispatch_2", "o_mul_rs_issue", packet="dispatch")
    m.require_path("alu_shim_out", "o_cdb_2", packet="completion")
    m.require_path("mul_shim_out", "o_cdb", packet="completion")
    m.require_path("i_int_regfile_data1", "o_int_src1")
    m.require_path("i_fp_regfile_data2_2", "o_fp_src2_2")
    # The ROB takes the registered buses after live-value restoration.
    m.require_path("cdb_bus", "o_commit", packet="result")
    m.require_path("cdb_bus_2", "o_commit_2", packet="result")
    m.require_path("cdb_bus", "bypass_value_1", packet="result")
    fast = "u_fp_shim.g_pipe.fast_result"
    m.require_path("o_fp_rs_issue", fast, packet="issue")
    m.require_path(fast, "fp_fwd_value")
    m.require_path(fast, "fp_pipe_out")
    m.require_path("fp_pipe_out", "o_cdb", packet="completion")


@pytest.mark.parametrize("vlen", [128, 256, 512])
def test_vector_scheduling(tmp_path: Path, vlen: int) -> None:
    """Cover queue admission, cross-unit hazards, ownership and port selection."""
    m = _model(tmp_path, vlen=vlen, vector=True)
    m.mark(
        "i_commit_value i_rf_read_data i_fp_read_data xr_data e_scalar", private=True
    )
    m.mark(
        "rf_rdata rf_rdata_q int_exec_wdata crypto_wdata fp_wdata int_wdata",
        private=True,
        prefix="u_engine.",
    )
    m.mark("o_vtox_complete", packet="completion")
    m.mark("""
        push pop count_q pop_int_exec pop_crypto_exec pop_grp pop_fp_exec pop_mx_exec
        vtox_backend_ready vec_backend_idle xs_start group_memory_ready fp_prepare
        o_commit_hold o_idle port4_grant eng_rd_mask eng_wr_mask eng_idle eng_fp_ready
        eng_grp_ready eng_int_finishing eng_int_stream_ready eng_int_final_read
        eng_crypto_final_read eng_crypto_stream_ready eng_pair_rd_done eng_pair_starved
        aux_idle crypto_idle stream_clear_q crypto_clear_q ov_accept ov_done ov_state_q
        ov_grant_admit vhead_cdb_done arith_may_issue vmu_hazard_q xr_addr
        arith_res_wr backend_wr_mask_q viq_all_wr_mask tail_wr
    """)
    m.mark(
        """
        rf_we rf_waddr rf_raddr int_we fp_rd_grant fp_wr_grant int_exec_rd_slot_next
        seq_valid_q r1_valid_q w_valid_q fp_wr_sel fp_rd_sel grp_pipe_busy e0_valid_q e1_valid_q e2_valid_q
    """,
        prefix="u_engine.",
    )
    m.check()
    m.require_path("i_commit_value", "e_scalar")
    m.require_path("u_engine.crypto_wdata", "u_engine.rf_wdata")
    m.require_path("xr_data", "o_vtox_complete")
