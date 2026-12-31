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

"""DUT interface for the Tomasulo wrapper.

Reuse ROB, RAT, and RS packing helpers. dispatch drives ROB allocation,
RAT rename, and optional checkpoint save together.
"""

import re
import os
from dataclasses import dataclass
import cocotb
from pathlib import Path
from typing import Any
from cocotb.triggers import RisingEdge, FallingEdge, Timer
from config import MASK32, MASK_XLEN, RVY, RVY_HYBRID

from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_interface import (
    pack_alloc_request,
    unpack_alloc_response,
    pack_branch_update,
    read_commit_output,
    read_commit_output_2,
)
from cocotb_tests.tomasulo.register_alias_table.rat_interface import (
    unpack_rat_lookup,
)
from cocotb_tests.tomasulo.reservation_station.rs_interface import (
    pack_rs_dispatch,
    unpack_rs_issue,
    MASK_TAG,
    MASK64,
)
from cocotb_tests.tomasulo.load_queue.lq_interface import CACHED_BASE
from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_model import (
    AllocationRequest,
    CDBWrite,
    BranchUpdate,
)
from cocotb_tests.tomasulo.register_alias_table.rat_model import (
    LookupResult,
    MASK_RAS_COUNT,
    MASK_RAS_TOS,
    MASK_REG,
)
from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import (
    pack_fu_complete,
    unpack_cdb_broadcast,
)
from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_model import (
    FuComplete,
    CdbBroadcast,
    NUM_FUS,
    FU_FP_ADD,
)

# RS type constants (mirrors riscv_pkg::rs_type_e)
RS_INT = 0
RS_MUL = 1
RS_MEM = 2
RS_FP = 3


def _parse_instr_op_enum() -> dict[str, int]:
    """Parse riscv_pkg::instr_op_e from riscv_pkg.sv so op encodings track the RTL."""
    pkg_path = (
        Path(__file__).resolve().parents[4]
        / "hw"
        / "rtl"
        / "cpu_and_mem"
        / "cpu"
        / "riscv_pkg.sv"
    )
    text = pkg_path.read_text()
    match = re.search(
        r"typedef\s+enum"
        r"(?:\s+(?:bit|logic)(?:\s+(?:signed|unsigned))?(?:\s*\[[^\r\n]+?\])?)?"
        r"\s*\{([^}]*)\}\s*instr_op_e\s*;",
        text,
        re.DOTALL,
    )
    if not match:
        raise RuntimeError("Could not find instr_op_e enum in riscv_pkg.sv")

    result: dict[str, int] = {}
    next_val = 0
    built = {"`ifdef FROST_RVY": RVY, "`ifdef FROST_RVY_HYBRID": RVY_HYBRID}
    skipped: list[bool] = []
    for raw_line in match.group(1).splitlines():
        line = re.sub(r"//.*", "", raw_line).strip().rstrip(",")
        if not line:
            continue
        # The capability operations are members of an RVY build only,
        # Zyhybrid's of the hybrid build only.
        if line in built:
            skipped.append(not built[line])
            continue
        if line == "`endif" and skipped:
            skipped.pop()
            continue
        if any(skipped):
            continue

        assigned = re.fullmatch(
            r"([A-Z_][A-Z0-9_]*)\s*=\s*(?:\d*'s?[bBdDhHoO])?([0-9a-fA-F_]+)",
            line,
        )
        if assigned:
            digits = assigned.group(2).replace("_", "")
            base = 10
            base_match = re.search(r"'s?([bBdDhHoO])", line)
            if base_match:
                base = {"b": 2, "d": 10, "h": 16, "o": 8}[base_match.group(1).lower()]
            next_val = int(digits, base)
            result[assigned.group(1)] = next_val
            next_val += 1
            continue

        if re.fullmatch(r"[A-Z_][A-Z0-9_]*", line):
            result[line] = next_val
            next_val += 1
            continue

        raise RuntimeError(f"Cannot parse instr_op_e entry: {line!r}")

    return result


_INSTR_OPS = _parse_instr_op_enum()


def instr_op_value(name: str) -> int:
    """Return the ``riscv_pkg::instr_op_e`` encoding of a member name."""
    try:
        return _INSTR_OPS[name]
    except KeyError as exc:
        raise ValueError(f"Unknown instr_op_e member: {name}") from exc


_LQ_OPS = {
    _INSTR_OPS[name]
    for name in (
        "LOAD",
        "LOAD_FP",
        "LR",
        "AMOSWAP",
        "AMOADD",
        "AMOXOR",
        "AMOAND",
        "AMOOR",
        "AMOMIN",
        "AMOMAX",
        "AMOMINU",
        "AMOMAXU",
    )
}
_SQ_OPS = {_INSTR_OPS[name] for name in ("STORE", "STORE_FP", "SC")}
_FP_MEM_OPS = {_INSTR_OPS[name] for name in ("LOAD_FP", "STORE_FP")}
_MEM_OPS = _LQ_OPS | _SQ_OPS
_LOAD_OP = _INSTR_OPS["LOAD"]
_LR_OP = _INSTR_OPS["LR"]


# Use each station's full flag. o_rs_full instead follows the station
# targeted by i_rs_dispatch; the INT-only flag is o_int_rs_full.
_RS_SIGNAL_MAP = {
    RS_INT: {
        "issue": "o_rs_issue",
        "fu_ready": "i_rs_fu_ready",
        "full": "o_int_rs_full",
        "empty": "o_rs_empty",
        "count": "o_rs_count",
    },
    RS_MUL: {
        "issue": "o_mul_rs_issue",
        "fu_ready": "i_mul_rs_fu_ready",
        "full": "o_mul_rs_full",
        "empty": "o_mul_rs_empty",
        "count": "o_mul_rs_count",
    },
    RS_MEM: {
        "issue": "o_mem_rs_issue",
        "fu_ready": "i_mem_rs_fu_ready",
        "full": "o_mem_rs_full",
        "empty": "o_mem_rs_empty",
        "count": "o_mem_rs_count",
    },
    RS_FP: {
        "issue": "o_fp_rs_issue",
        "fu_ready": "i_fp_rs_fu_ready",
        "full": "o_fp_rs_full",
        "empty": "o_fp_rs_empty",
        "count": "o_fp_rs_count",
    },
}

_RS_DISPATCH_INPUT_MAP = {
    RS_INT: ("i_int_rs_dispatch", "i_int_rs_dispatch_2"),
    RS_MUL: ("i_mul_rs_dispatch", "i_mul_rs_dispatch_2"),
    RS_MEM: ("i_mem_rs_dispatch", "i_mem_rs_dispatch_2"),
    RS_FP: ("i_fp_rs_dispatch", "i_fp_rs_dispatch_2"),
}


@dataclass
class ReadOwner:
    """Accepted read generation. Flush changes disposition, never response debt."""

    tag: int
    addr: int
    size: int
    cached: bool
    slot: int
    dropped: bool = False
    beat: int | None = None
    error: bool = False


@dataclass
class Atomic:
    """One independently dispatched operation in the single-head cache fixture."""

    kind: str
    tag: int
    addr: int
    size: int
    value: int
    pc: int
    rd: int
    read: bool = False
    result: int | None = None
    committed: bool = False
    installed: bool = False


@dataclass(frozen=True)
class StoreWrite:
    """Dispatched store and its expected path to the external write port."""

    addr: int
    size: int
    value: int
    sc: bool = False
    buffered: bool = False
    cached: bool = True
    mmio: bool = False


class TomasuloInterface:
    """Interface to the Tomasulo integration wrapper DUT."""

    def __init__(self, dut: Any) -> None:
        """Initialize interface with DUT handle."""
        self.dut = dut
        # Driven allocation valids, mirrored onto dispatch's candidate inputs.
        self._alloc_drv: dict[str, int] = {
            "rat": 0,
            "rat_2": 0,
            "save": 0,
            "save_slot2": 0,
        }
        self._rob_entry_epoch_mask = 0
        cut_harness = (
            getattr(dut, "_name", None) == "tomasulo_coherent_cut_test_harness"
        )
        # The harness derives station and translation copies from the generic inputs.
        self._drive_copy_ports = not cut_harness
        # It also ties off the CMO, vector-invalidate and mstatus.VS inputs.
        self._drive_cmo_vector_ports = not cut_harness
        self.external_reads = True
        self._reading = False
        self.reads: dict[tuple[bool, int], ReadOwner] = {}
        self.read_history: list[ReadOwner] = []
        self.read_operands: dict[int, tuple[int | None, int, int]] = {}
        self._pulse: ReadOwner | None = None
        # Generic done-repair requests, mirrored into the per-station copies.
        self._bypass_valid = [0] * 6
        self._bypass_tag = [0] * 6
        # Tier/slot of the most recent LQ memory launch, for response tagging.
        self.last_lq_launch_cached = False
        self.last_lq_launch_slot = 0
        self.model_coherent_cache = False
        self._reset_coherent_cache()

    # =========================================================================
    # Clock and Reset
    # =========================================================================

    @property
    def clock(self) -> Any:
        """Return clock signal."""
        return self.dut.i_clk

    def set_translation_active(self, active: bool) -> None:
        """Drive the CSR data mode and its queue copies on the same edge."""
        self.dut.i_translation_active.value = int(active)
        if self._drive_copy_ports:
            self.dut.i_queue_translation_active.value = 0b111111 if active else 0

    async def reset_dut(self, cycles: int = 5) -> None:
        """Reset the DUT and init all inputs."""
        self._init_inputs()
        if self.external_reads and not self._reading:
            self._reading = True
            cocotb.start_soon(self._track_reads())
        self.dut.i_rst_n.value = 0

        for _ in range(cycles):
            await RisingEdge(self.clock)

        self.dut.i_rst_n.value = 1
        await RisingEdge(self.clock)
        await FallingEdge(self.clock)

    async def step(self) -> None:
        """Drive the peer, then sample handshakes on the active edge."""
        if self.model_coherent_cache:
            # The peer also consumes this edge's freshly driven SQ done.
            await Timer(1, unit="ps")
            self._drive_coherent_cache()
        await RisingEdge(self.clock)
        if self.model_coherent_cache:
            self._sample_coherent_cache()
        elif self.external_reads:
            if self.coherence_admit_ready():
                self.coherence_cut_owned = True
            if self.dut.i_coh_release_valid.value:
                self.coherence_cut_owned = False
        await FallingEdge(self.clock)
        if self.model_coherent_cache:
            self._drive_coherent_cache()
            await Timer(1, unit="ps")

    def _reset_coherent_cache(self) -> None:
        """Clear the fixture's CPU protection and memory-completion contexts."""
        self.atomic: Atomic | None = None
        self.reservation: tuple[int, int] | None = None
        self.cut_clean: bool | None = None
        self.sc_fired = False
        self.write_outstanding: int | None = None
        # The write port carries a ROB tag for direct writes and zero for buffer drains.
        self.stores: dict[int, StoreWrite] = {}
        self.image: dict[int, int] = {}
        self.home_release = 0
        self.coherence_admit_requested = False
        self.coherence_cut_owned = False
        self.coherence_atomic_active = False
        self.coherence_atomic_retired = False
        self.coherence_atomic_tag = 0
        self.coherence_home_live = False
        self.coherence_sc_pending = False
        self.coherence_sc_result = False
        self.coherence_sc_success = False
        self.coherence_sampled_commit = {"valid": False, "tag": 0}

    def coherence_admit_ready(self) -> bool:
        """Report admission at the protected CPU/cache boundary."""
        return bool(
            self.dut.i_coh_admit_valid.value and self.dut.o_coh_admit_ready.value
        )

    def _drive_coherent_cache(self) -> None:
        """Drive the abstract cache and the CPU guard outside this unit."""
        d = self.dut
        d.i_coh_admit_valid.value = int(
            self.coherence_admit_requested
            and not self.coherence_cut_owned
            and not self.coherence_atomic_active
        )
        d.i_coherent_atomic_protected.value = int(
            self.coherence_atomic_active and not self.coherence_atomic_retired
        )
        d.i_coherent_atomic_live.value = int(self.coherence_home_live)
        d.i_coherent_cut_hold.value = int(
            (self.coherence_admit_requested or self.coherence_cut_owned)
            and not self.coherence_atomic_active
        )
        d.i_coherent_sc_pending.value = int(self.coherence_sc_pending)
        d.i_coherent_sc_ready.value = int(not self.coherence_sc_result)
        d.i_coherent_sc_result_valid.value = int(self.coherence_sc_result)
        d.i_coherent_sc_success.value = int(self.coherence_sc_success)
        d.i_coherent_sc_write_done.value = int(
            self.coherence_sc_pending
            and self.write_outstanding is not None
            and d.i_sq_mem_write_done.value
        )
        d.i_coherent_sc_write_tag.value = (
            self.write_outstanding if self.write_outstanding is not None else 0
        )

    def _sample_coherent_cache(self) -> None:
        """Sample acquisition, result, write completion and retirement handshakes."""
        d = self.dut
        active = self.coherence_atomic_active
        retired = self.coherence_atomic_retired
        live = self.coherence_home_live
        op = self.atomic
        self.sc_fired = False
        if self.coherence_admit_ready():
            assert not active
            self.coherence_cut_owned = True
            self.cut_clean = bool(d.o_coh_admit_clean.value)
            if (
                self.reservation
                and self.reservation[0] >> 5 == int(d.i_coh_admit_addr.value) >> 5
            ):
                assert not self.cut_clean, "matching LR admission reported clean"
        if d.i_coh_inval_valid.value and d.o_coh_inval_done.value:
            if (
                self.reservation
                and self.reservation[0] >> 5 == int(d.i_coh_admit_addr.value) >> 5
            ):
                self.reservation = None
                assert not d.o_coherent_reservation_valid.value
        if d.i_coh_release_valid.value:
            assert self.coherence_cut_owned
            self.coherence_cut_owned = False
        if d.o_coherent_arm_valid.value:
            assert op and op.kind in ("sc", "amo") and not op.committed
            assert d.o_head_valid.value and int(d.o_head_tag.value) == op.tag
            assert int(d.o_coherent_arm_tag.value) == op.tag
            if op.kind == "sc":
                self.check_reservation()
                assert self.reservation == (op.addr, op.size)
            if not active and not (
                self.coherence_admit_requested
                or self.coherence_cut_owned
                or d.i_flush_all.value
            ):
                self.coherence_atomic_active = True
                self.coherence_atomic_retired = False
                self.coherence_atomic_tag = op.tag
        if d.i_flush_all.value:
            if op and not op.committed:
                assert not active, "unrelated flush inside protected operation"
                self.stores.pop(op.tag, None)
                self.atomic = None
                op = None
            self.reservation = None
        if d.o_lq_mem_read_en.value and op:
            assert op.kind in ("amo", "lr") and not op.read
            assert int(d.o_lq_mem_read_addr.value) == op.addr
            assert int(d.o_lq_mem_read_size.value) == op.size
            assert d.o_lq_mem_read_no_merge.value
            assert int(d.o_coherent_read_tag.value) == op.tag
            assert int(d.o_coherent_read_kind.value) == (2 if op.kind == "amo" else 1)
            op.read = True
            if op.kind == "amo":
                assert active and not self.coherence_cut_owned
                self.coherence_home_live = True
        if d.i_lq_mem_read_valid.value and op:
            assert op.read and d.i_lq_mem_read_is_cached.value
            if op.kind == "lr":
                self.reservation = (op.addr, op.size)
        if d.o_amo_mem_write_en.value:
            assert (
                op
                and active
                and live
                and op.kind == "amo"
                and op.read
                and not op.installed
            )
            beat = op.value if op.size == 3 else op.value * 0x100000001
            assert self.read_amo_mem_write() == dict(
                en=True,
                addr=op.addr,
                data=beat,
                tag=op.tag,
                dword=op.size == 3,
                cached=True,
            )
        if d.i_amo_mem_write_done.value:
            assert d.o_amo_mem_write_en.value and op
            op.installed = True
            self.image[op.addr] = op.value
            self.home_release = 3
        if self.coherence_sc_result and d.o_coherent_sc_result_ready.value:
            self.coherence_sc_result = False
        if d.o_coherent_sc_valid.value:
            assert op and op.kind == "sc" and active and not self.coherence_cut_owned
            assert (
                int(d.o_coherent_sc_tag.value),
                int(d.o_coherent_sc_addr.value),
                int(d.o_coherent_sc_size.value),
            ) == (op.tag, op.addr, op.size)
            self.check_reservation()
            if d.i_coherent_sc_ready.value:
                assert not self.coherence_sc_pending
                self.sc_fired = True
                self.coherence_sc_success = self.reservation == (op.addr, op.size)
                self.coherence_sc_result = True
                self.coherence_sc_pending = self.coherence_sc_success
                self.coherence_home_live = self.coherence_sc_success
        commit = self.read_commit()
        self.coherence_sampled_commit = commit
        if op:
            cdb = self.read_cdb_output()
            if cdb.valid:
                assert cdb.tag == op.tag and not cdb.exception and op.result is None
                if op.kind == "sc":
                    assert cdb.value == int(self.reservation != (op.addr, op.size))
                    self.reservation = None
                op.result = cdb.value
            if commit["valid"]:
                assert not op.committed and op.result is not None
                assert (
                    commit["tag"],
                    commit["value"],
                    commit["pc"],
                    commit["dest_reg"],
                ) == (op.tag, op.result, op.pc, op.rd)
                assert commit["dest_valid"] and not commit["exception"]
                op.committed = True
                if active:
                    self.coherence_atomic_retired = True
        # A registered SQ launch transfers once. Acknowledgement is a
        # separate edge, and the abstract home retains the line through U.
        if d.o_sq_mem_write_en.value:
            tag = int(d.o_coherent_sq_write_tag.value)
            assert self.write_outstanding is None and tag in self.stores
            store = self.stores.pop(tag)
            if store.sc:
                assert (
                    op
                    and op.committed
                    and self.coherence_sc_pending
                    and active
                    and live
                )
            assert bool(d.o_coherent_write_sc.value) == store.sc
            assert bool(d.o_sq_mem_write_is_cached.value) == store.cached
            assert bool(d.o_sq_mem_write_is_mmio.value) == store.mmio
            port_size = 3 if store.buffered else store.size
            assert int(d.o_sq_mem_write_size.value) == port_size
            width = 1 << store.size
            value_mask = (1 << (8 * width)) - 1
            # Replicate the store value across the beat. The mask selects its lanes.
            beat = (store.value & value_mask) * (MASK64 // value_mask)
            assert self.read_sq_mem_write() == dict(
                en=True,
                addr=store.addr & ~7 if store.buffered else store.addr,
                data=beat,
                byte_en=((1 << width) - 1) << (store.addr & 7),
            )
            self.write_outstanding = tag
            if store.cached:
                self.image[store.addr] = store.value
                if self.reservation and self.reservation[0] >> 5 == store.addr >> 5:
                    self.reservation = None
        if d.i_sq_mem_write_done.value:
            assert self.write_outstanding is not None
            if self.coherence_sc_pending:
                assert (
                    op
                    and int(d.i_coherent_sc_write_tag.value) == op.tag
                    and d.i_coherent_sc_write_done.value
                )
                op.installed = True
                self.coherence_sc_pending = False
                self.home_release = 4
            self.write_outstanding = None
        if self.home_release:
            self.home_release -= 1
            if not self.home_release:
                self.coherence_home_live = False
        if active and retired and not live:
            self.coherence_atomic_active = False

    def check_reservation(self) -> None:
        """Compare the LR tuple to the dispatched address and width."""
        d = self.dut
        assert bool(d.o_coherent_reservation_valid.value) == (
            self.reservation is not None
        )
        if self.reservation:
            assert (
                int(d.o_coherent_reservation_addr.value),
                int(d.o_coherent_reservation_size.value),
            ) == self.reservation

    async def _track_reads(self) -> None:
        """Observe each edge, including direct RisingEdge calls outside step()."""
        d = self.dut
        limit = CACHED_BASE + (
            1 << int(os.environ.get("FROST_DDR_CAPACITY_LOG2_BYTES", "30"))
        )
        while True:
            await RisingEdge(self.clock)
            if not d.i_rst_n.value:
                self.reads.clear()
                self.read_history.clear()
                self.read_operands.clear()
                self._pulse = None
                continue
            if d.i_flush_all.value or d.i_flush_en.value:
                head = int(d.o_head_tag.value)
                last = (int(d.i_flush_tag.value) - head) & MASK_TAG
                for req in self.reads.values():
                    req.dropped |= (
                        bool(d.i_flush_all.value)
                        or ((req.tag - head) & MASK_TAG) > last
                    )
            # Return precedes allocation so a launch can never pay its own debt.
            if d.i_lq_mem_read_valid.value:
                cached = bool(d.i_lq_mem_read_is_cached.value)
                key = (cached, int(d.i_lq_mem_read_id.value) if cached else 0)
                assert key in self.reads, ("orphan response", key, self.reads)
                req = self.reads.pop(key)
                assert self._pulse is None or req is self._pulse
                req.beat = int(d.i_lq_mem_read_data.value)
                req.error = bool(d.i_lq_mem_read_error.value)
            if d.o_lq_mem_read_en.value:
                addr = int(d.o_lq_mem_read_addr.value)
                tag = int(d.o_coherent_read_tag.value)
                size = int(d.o_lq_mem_read_size.value)
                if tag in self.read_operands:
                    base, width, kind = self.read_operands[tag]
                    if base is not None and not d.i_translation_active.value:
                        assert addr == base, ("load address", tag, hex(addr), hex(base))
                    assert size == width and int(d.o_coherent_read_kind.value) == kind
                    assert bool(d.o_lq_mem_read_no_merge.value) == (kind != 0)
                cached = CACHED_BASE <= addr < limit
                slot = int(d.o_lq_mem_read_id.value) if cached else 0
                key = (cached, slot)
                assert key not in self.reads, (
                    "owner reused before response",
                    self.reads,
                )
                req = ReadOwner(tag, addr, size, cached, slot)
                self.reads[key] = req
                self.read_history.append(req)
            if self._pulse is not None:
                assert self._pulse.beat is not None
                await Timer(1, unit="ps")
                self.clear_lq_mem_response()

    def _drive_alloc_candidates(self) -> None:
        """Drive dispatch's early candidate inputs to match the valid drives.

        In the core, the RAT's rename valids are the bundle fire and each
        slot's destination, a checkpoint save implies the fire, and a save's
        slot-2 flag equals the slot-2 checkpoint candidate.
        """
        drv = self._alloc_drv
        self.dut.i_alloc_has_dest.value = drv["rat"]
        self.dut.i_alloc_has_dest_2.value = drv["rat_2"]
        self.dut.i_alloc_fire.value = int(
            bool(drv["rat"] or drv["rat_2"] or drv["save"])
        )
        self.dut.i_checkpoint_slot2_candidate.value = drv["save_slot2"]

    def _set_alloc_drv(self, **values: int) -> None:
        """Record driven allocation valids and refresh the candidates."""
        self._alloc_drv.update(values)
        self._drive_alloc_candidates()

    def _init_inputs(self) -> None:
        """Initialize all input signals to safe defaults.

        Drive every input except the clock and reset here. Under random
        power-up state an undriven input holds a random value; one whose port
        declares a default reads zero, because Verilator does not apply the
        default at the top level.
        """
        self._reset_coherent_cache()
        if hasattr(self.dut, "i_vmt"):
            self.dut.i_vmt.value = 0
        # ROB allocation
        self.dut.i_alloc_req.value = 0
        self.dut.i_alloc_req_2.value = 0
        # Dispatch's early allocation candidates follow the valid drives.
        self._alloc_drv = dict.fromkeys(self._alloc_drv, 0)
        self._drive_alloc_candidates()

        # FU completion requests (to CDB arbiter)
        self.clear_all_fu_completes()

        # ROB branch
        self.dut.i_branch_update.value = 0

        # ROB checkpoint recording
        self.dut.i_rob_checkpoint_valid.value = 0
        self.dut.i_rob_checkpoint_id.value = 0

        # ROB external coordination
        # FENCE.I cache sync completes at once, as in a build without the
        # cached tier.
        self.dut.i_fence_i_sync_done.value = 1
        # Use M-mode with FP enabled. Allocation still checks instruction
        # legality; a fault traps at the head instead of committing.
        self.dut.i_sepc.value = 0
        self.dut.i_dpc.value = 0
        self.dut.i_debug_mode.value = 0
        self.dut.i_priv.value = 3  # PrivM
        self.dut.i_counter_blocked.value = 0
        self.dut.i_stimecmp_blocked.value = 0
        self.dut.i_sret_illegal.value = 0
        self.dut.i_sfence_illegal.value = 0
        self.dut.i_wfi_illegal.value = 0
        self.dut.i_mireg_illegal.value = 0
        self.dut.i_sireg_illegal.value = 0
        self.dut.i_stopei_illegal.value = 0
        self.dut.i_stateen_blocked.value = 0
        self.dut.i_priv_is_u.value = 0
        self.dut.i_mcounteren.value = 0x7FF
        self.dut.i_mstatus_fs_off.value = 0
        if self._drive_cmo_vector_ports:
            self.dut.i_mstatus_vs_off.value = 1  # mstatus.VS Off
        # Data translation off: the data MMU stays on its combinational bypass
        # paths, and the CSR translation-invalidate pulse stays low.
        self.set_translation_active(False)
        self.dut.i_mmu_sum.value = 0
        self.dut.i_mmu_mxr.value = 0
        self.dut.i_mmu_eff_priv_u.value = 0
        self.dut.i_mmu_pm_mode.value = 0
        self.dut.i_mmu_asid.value = 0
        self.dut.i_csr_translation_flush_req.value = 0
        self.dut.i_csr_tlb_flush_all_req.value = 0
        self.dut.i_walk_req_ready.value = 0
        self.dut.i_walk_resp_valid.value = 0
        self.dut.i_walk_resp.value = 0
        self.dut.i_csr_done.value = 0
        self.dut.i_trap_taken.value = 0
        self.dut.i_mret_done.value = 0
        self.dut.i_mepc.value = 0
        self.dut.i_interrupt_pending.value = 0
        self.dut.i_trap_misaligned_accesses.value = 0
        self.dut.i_widen_commit_ok.value = 0
        self.dut.i_commit_hold.value = 0
        if hasattr(self.dut, "i_atomic_start_hold"):
            self.dut.i_atomic_start_hold.value = 0
        # No vector memory instruction is in flight (Verilator does not apply
        # the port default at the top level).
        if hasattr(self.dut, "i_vmem_quiet"):
            self.dut.i_vmem_quiet.value = 1

        # Flush
        self.dut.i_flush_en.value = 0
        self.dut.i_flush_tag.value = 0
        self.dut.i_flush_all.value = 0
        self.dut.i_flush_after_head_commit.value = 0
        self.dut.i_backend_recovery_hold.value = 0
        if self._drive_copy_ports:
            self.dut.i_station_backend_recovery_hold.value = 0
        self.dut.i_early_recovery_flush.value = 0
        self.dut.i_early_recovery_en.value = 0
        self.dut.i_early_recovery_tag.value = 0

        # ROB entry state and dispatch done-repair reads
        self._rob_entry_epoch_mask = 0
        self._drive_rob_entry_epoch()
        self.dut.i_bypass_valid_1.value = 0
        self.dut.i_bypass_tag_1.value = 0
        self.dut.i_bypass_valid_2.value = 0
        self.dut.i_bypass_tag_2.value = 0
        self.dut.i_bypass_valid_3.value = 0
        self.dut.i_bypass_tag_3.value = 0
        self.dut.i_bypass_valid_4.value = 0
        self.dut.i_bypass_tag_4.value = 0
        self.dut.i_bypass_valid_5.value = 0
        self.dut.i_bypass_tag_5.value = 0
        self.dut.i_bypass_valid_6.value = 0
        self.dut.i_bypass_tag_6.value = 0
        # Per-station copies of the requests (dispatch drives them equal).
        self._bypass_valid = [0] * 6
        self._bypass_tag = [0] * 6
        self._drive_station_bypass_copies()

        # RAT source lookup addresses - slot 1
        self.dut.i_int_src1_addr.value = 0
        self.dut.i_int_src2_addr.value = 0
        self.dut.i_fp_src1_addr.value = 0
        self.dut.i_fp_src2_addr.value = 0
        self.dut.i_fp_src3_addr.value = 0

        # RAT source lookup addresses - slot 2 (2-wide dispatch).
        self.dut.i_int_src1_addr_2.value = 0
        self.dut.i_int_src2_addr_2.value = 0
        self.dut.i_fp_src1_addr_2.value = 0
        self.dut.i_fp_src2_addr_2.value = 0
        self.dut.i_fp_src3_addr_2.value = 0

        # RAT regfile data - slot 1
        self.dut.i_int_regfile_data1.value = 0
        self.dut.i_int_regfile_data2.value = 0
        self.dut.i_fp_regfile_data1.value = 0
        self.dut.i_fp_regfile_data2.value = 0
        self.dut.i_fp_regfile_data3.value = 0

        # RAT regfile data - slot 2 (2-wide dispatch)
        self.dut.i_int_regfile_data1_2.value = 0
        self.dut.i_int_regfile_data2_2.value = 0
        self.dut.i_fp_regfile_data1_2.value = 0
        self.dut.i_fp_regfile_data2_2.value = 0
        self.dut.i_fp_regfile_data3_2.value = 0

        # RAT rename - slot 1
        self.dut.i_rat_alloc_valid.value = 0
        self.dut.i_rat_alloc_dest_rf.value = 0
        self.dut.i_rat_alloc_dest_reg.value = 0
        self.dut.i_rat_alloc_rob_tag.value = 0

        # RAT rename - slot 2
        self.dut.i_rat_alloc_valid_2.value = 0
        self.dut.i_rat_alloc_dest_rf_2.value = 0
        self.dut.i_rat_alloc_dest_reg_2.value = 0
        self.dut.i_rat_alloc_rob_tag_2.value = 0

        # RAT checkpoint save
        self.dut.i_checkpoint_save.value = 0
        self.dut.i_checkpoint_id.value = 0
        self.dut.i_checkpoint_branch_tag.value = 0
        self.dut.i_ras_tos.value = 0
        self.dut.i_ras_valid_count.value = 0
        self.dut.i_ras_top.value = 0
        # Slot-2-branch checkpoint flag.
        self.dut.i_checkpoint_save_for_slot2.value = 0

        # RAT checkpoint restore
        self.dut.i_checkpoint_restore.value = 0
        self.dut.i_checkpoint_restore_id.value = 0
        self.dut.i_checkpoint_restore_reclaim_all.value = 0

        # RAT checkpoint free
        self.dut.i_checkpoint_free.value = 0
        self.dut.i_checkpoint_free_id.value = 0
        self.dut.i_checkpoint_free_2.value = 0
        self.dut.i_checkpoint_free_id_2.value = 0
        self.dut.i_checkpoint_flush_free_mask.value = 0

        # Profiling inputs
        self.dut.i_perf_snapshot_capture.value = 0
        self.dut.i_perf_counter_select.value = 0

        # FRM CSR (dynamic rounding-mode resolution)
        self.dut.i_frm_csr.value = 0  # Default: RNE

        # SQ: memory write done
        self.dut.i_sq_mem_write_done.value = 0
        self.dut.i_sq_mem_write_error.value = 0
        self.dut.i_uncached_store_shield.value = 0

        # LQ: memory interface
        self.dut.i_lq_mem_read_data.value = 0
        self.dut.i_lq_mem_read_valid.value = 0
        self.dut.i_lq_mem_read_error.value = 0
        self.dut.i_lq_mem_read_is_cached.value = 0
        self.dut.i_lq_mem_read_id.value = 0
        self.dut.i_lq_mem_request_pending.value = 0
        self.dut.i_cached_read_held.value = 0
        self.dut.i_slow_write_inflight.value = 0
        self.dut.i_uncached_read_busy.value = 0

        # The memory fixture has no pending store or coherence cut.
        self.dut.i_coherent_store_pending.value = 0
        self.dut.i_coherent_store_ready.value = 1
        self.dut.i_coherent_sc_pending.value = 0
        self.dut.i_coherent_atomic_live.value = 0
        self.dut.i_coherent_block_valid.value = 0
        self.dut.i_coherent_block_word_mask.value = (1 << 64) - 1
        self.dut.i_coherent_block_addr.value = 0
        self.dut.i_coherent_cut_hold.value = 0
        self.dut.i_coherent_atomic_protected.value = int(not self.model_coherent_cache)
        self.dut.i_coherent_sc_ready.value = 0
        self.dut.i_coherent_sc_result_valid.value = 0
        self.dut.i_coherent_sc_success.value = 0
        self.dut.i_coherent_sc_error.value = 0
        self.dut.i_coherent_sc_write_done.value = 0
        self.dut.i_coherent_sc_write_tag.value = 0
        self.dut.i_coherent_store_push.value = 0
        self.dut.i_coherent_store_push_addr.value = 0

        # No cache-maintenance request or vector invalidation is in flight.
        if self._drive_cmo_vector_ports:
            self.dut.i_cmo_ready.value = 0
            self.dut.i_cmo_done.value = 0
            self.dut.i_vec_inval_valid.value = 0
            self.dut.i_vec_inval_addr.value = 0

        # DMA coherence handshake: idle.
        self.dut.i_coh_admit_valid.value = 0
        self.dut.i_coh_admit_slot.value = 0
        self.dut.i_coh_admit_addr.value = 0
        if hasattr(self.dut, "i_coh_cut_capture_addr"):
            self.dut.i_coh_cut_capture_addr.value = 0
        self.dut.i_coh_inval_valid.value = 0
        self.dut.i_coh_inval_slot.value = 0
        self.dut.i_coh_release_valid.value = 0
        self.dut.i_coh_release_slot.value = 0

        # AMO memory write interface
        self.dut.i_amo_mem_write_done.value = 0
        self.dut.i_amo_mem_write_error.value = 0

        # RS dispatch
        self.dut.i_rs_dispatch.value = 0
        for slot1_name, _ in _RS_DISPATCH_INPUT_MAP.values():
            getattr(self.dut, slot1_name).value = 0

        # Slot-2 RS dispatch ports.
        for _, slot2_name in _RS_DISPATCH_INPUT_MAP.values():
            getattr(self.dut, slot2_name).value = 0

        # Per-RS FU ready signals
        self.dut.i_rs_fu_ready.value = 0
        self.dut.i_mul_rs_fu_ready.value = 0
        self.dut.i_mem_rs_fu_ready.value = 0
        self.dut.i_fp_rs_fu_ready.value = 0

    # =========================================================================
    # ROB Allocation
    # =========================================================================

    def drive_alloc_request(self, req: AllocationRequest) -> None:
        """Drive ROB allocation request."""
        self.dut.i_alloc_req.value = pack_alloc_request(req)

    def clear_alloc_request(self) -> None:
        """Clear ROB allocation request."""
        self.dut.i_alloc_req.value = 0

    def drive_alloc_request_2(self, req: AllocationRequest) -> None:
        """Drive slot-2 ROB allocation request."""
        self.dut.i_alloc_req_2.value = pack_alloc_request(req)

    def clear_alloc_request_2(self) -> None:
        """Clear slot-2 ROB allocation request."""
        self.dut.i_alloc_req_2.value = 0

    def clear_alloc_requests(self) -> None:
        """Clear both ROB allocation request ports."""
        self.clear_alloc_request()
        self.clear_alloc_request_2()

    def read_alloc_response(self) -> tuple[bool, int, bool]:
        """Read ROB allocation response."""
        val = int(self.dut.o_alloc_resp.value)
        return unpack_alloc_response(val)

    def read_alloc_response_2(self) -> tuple[bool, int, bool]:
        """Read slot-2 ROB allocation response."""
        val = int(self.dut.o_alloc_resp_2.value)
        return unpack_alloc_response(val)

    # =========================================================================
    # FU Completion (drives CDB arbiter, which feeds ROB + all RS)
    # =========================================================================

    def drive_fu_complete(
        self,
        fu_index: int = FU_FP_ADD,
        tag: int = 0,
        value: int = 0,
        exception: bool = False,
        exc_cause: int = 0,
        fp_flags: int = 0,
    ) -> None:
        """Inject one FU completion into the two-lane CDB feeding ROB and RS.

        Internal adapters take priority on slots 0-4 and 7 (ALU, MUL, DIV, MEM,
        FP, ALU2). Injection reaches those slots only while their adapters have
        no valid output. Slots 5 and 6 always accept injection.

        Injected ALU values use the arbiter tree, not its live-value bypass
        (CDB arbiter README, "Live ALU values").
        """
        req = FuComplete(
            valid=True,
            tag=tag,
            value=value,
            exception=exception,
            exc_cause=exc_cause,
            fp_flags=fp_flags,
        )
        self._get_fu_signal(fu_index).value = pack_fu_complete(req)

    def _get_fu_signal(self, fu_index: int) -> Any:
        """Get the test-injection port for a specific FU completion slot."""
        return getattr(self.dut, f"i_fu_complete_{fu_index}")

    def clear_fu_complete(self, fu_index: int = FU_FP_ADD) -> None:
        """Clear a single FU completion slot."""
        self._get_fu_signal(fu_index).value = 0

    def clear_all_fu_completes(self) -> None:
        """Clear all FU completion slots."""
        for i in range(NUM_FUS):
            self._get_fu_signal(i).value = 0

    def read_cdb_output(self) -> CdbBroadcast:
        """Read the CDB broadcast output for observation."""
        raw = int(self.dut.o_cdb.value)
        return unpack_cdb_broadcast(raw)

    def read_cdb_grant(self) -> int:
        """Read the CDB grant vector."""
        return int(self.dut.o_cdb_grant.value)

    # CDB shorthands inject on FU_FP_ADD (slot 4) while its adapter is idle.
    def drive_cdb(
        self,
        tag: int,
        value: int = 0,
        exception: bool = False,
        exc_cause: int = 0,
        fp_flags: int = 0,
    ) -> None:
        """Drive CDB via FU_FP_ADD completion."""
        self.drive_fu_complete(
            FU_FP_ADD,
            tag=tag,
            value=value,
            exception=exception,
            exc_cause=exc_cause,
            fp_flags=fp_flags,
        )

    def clear_cdb(self) -> None:
        """Clear CDB by clearing all FU completions."""
        self.clear_all_fu_completes()

    def drive_cdb_write(self, write: CDBWrite) -> None:
        """Drive CDB write via FU_FP_ADD completion."""
        self.drive_fu_complete(
            FU_FP_ADD,
            tag=write.tag,
            value=write.value,
            exception=write.exception,
            exc_cause=write.exc_cause,
            fp_flags=write.fp_flags,
        )

    def clear_cdb_write(self) -> None:
        """Clear CDB write by clearing FU_FP_ADD."""
        self.clear_fu_complete(FU_FP_ADD)

    def drive_cdb_broadcast(self, tag: int, value: int = 0, **kwargs: Any) -> None:
        """Drive CDB broadcast via FU_FP_ADD completion."""
        self.drive_fu_complete(
            FU_FP_ADD,
            tag=tag,
            value=value,
            exception=kwargs.get("exception", False),
            exc_cause=kwargs.get("exc_cause", 0),
            fp_flags=kwargs.get("fp_flags", 0),
        )

    def clear_cdb_broadcast(self) -> None:
        """Clear CDB broadcast by clearing FU_FP_ADD."""
        self.clear_fu_complete(FU_FP_ADD)

    # =========================================================================
    # ROB Branch Update
    # =========================================================================

    def drive_branch_update(self, update: BranchUpdate) -> None:
        """Drive branch update to ROB."""
        self.dut.i_branch_update.value = pack_branch_update(update)

    def clear_branch_update(self) -> None:
        """Clear branch update signals."""
        self.dut.i_branch_update.value = 0

    # =========================================================================
    # ROB Checkpoint Recording
    # =========================================================================

    def drive_rob_checkpoint(self, checkpoint_id: int) -> None:
        """Drive ROB checkpoint recording signals."""
        self.dut.i_rob_checkpoint_valid.value = 1
        self.dut.i_rob_checkpoint_id.value = checkpoint_id

    def clear_rob_checkpoint(self) -> None:
        """Clear ROB checkpoint recording signals."""
        self.dut.i_rob_checkpoint_valid.value = 0

    # =========================================================================
    # Commit Observation
    # =========================================================================

    def read_commit(self) -> dict:
        """Read and unpack commit output."""
        return read_commit_output(self.dut)

    def read_commit_2(self) -> dict[str, Any]:
        """Read and unpack widen-commit slot-2 output."""
        return read_commit_output_2(self.dut)

    def set_commit_hold(self, hold: bool = True) -> None:
        """Hold ROB commit while still allowing CDB writes to mark entries done."""
        self.dut.i_commit_hold.value = 1 if hold else 0

    def set_widen_commit_ok(self, ok: bool = True) -> None:
        """Set downstream readiness for slot-2 widen commit."""
        self.dut.i_widen_commit_ok.value = 1 if ok else 0

    @property
    def commit_valid(self) -> bool:
        """Return whether commit output is valid."""
        return self.read_commit()["valid"]

    @property
    def commit_2_valid_raw(self) -> bool:
        """Return unregistered widen-commit slot-2 valid."""
        return bool(self.dut.o_commit_2_valid_raw.value)

    @property
    def commit_2_store_like_raw(self) -> bool:
        """Return the ROB's unregistered slot-2 store-like commit marker (an internal net)."""
        return bool(self.dut.commit_2_store_like_raw.value)

    # =========================================================================
    # ROB Status
    # =========================================================================

    @property
    def rob_full(self) -> bool:
        """Return whether ROB is full."""
        return bool(self.dut.o_rob_full.value)

    @property
    def rob_empty(self) -> bool:
        """Return whether ROB is empty."""
        return bool(self.dut.o_rob_empty.value)

    @property
    def rob_count(self) -> int:
        """Return number of valid ROB entries."""
        return int(self.dut.o_rob_count.value)

    @property
    def head_tag(self) -> int:
        """Return ROB head tag."""
        return int(self.dut.o_head_tag.value)

    @property
    def head_valid(self) -> bool:
        """Return whether ROB head is valid."""
        return bool(self.dut.o_head_valid.value)

    @property
    def head_done(self) -> bool:
        """Return whether ROB head is done."""
        return bool(self.dut.o_head_done.value)

    # =========================================================================
    # ROB Entry Reads
    # =========================================================================

    def rob_entry_done(self, tag: int) -> bool:
        """Return whether ROB entry tag is valid and done."""
        valid = int(self.dut.rob_entry_valid.value)
        done = int(self.dut.o_rob_entry_done_vec.value)
        return bool((valid & done) >> tag & 1)

    async def read_rob_entry_value(self, tag: int) -> int:
        """Read the ROB value through done-repair channel 6, waiting 1 ps to settle.

        Call away from a rising edge with i_bypass_valid_6 low. This helper
        changes only the tag; it must not overlap a channel-6 repair query.
        """
        self._set_dispatch_bypass(6, self._bypass_valid[5], tag)
        await Timer(1, unit="ps")
        return int(self.dut.o_bypass_value_6.value)

    def _drive_station_bypass_copies(self) -> None:
        """Drive the standalone wrapper's copies equal to the six generic requests.

        Dispatch registers i_station_bypass_valid/tag from the same D as
        i_bypass_valid_N/tag_N. The wrapper checks equality after reset, so
        direct wrapper tests mirror each generic write into all copies.
        """
        if not self._drive_copy_ports:
            return
        tag_width = len(self.dut.i_bypass_tag_1)
        copies = len(self.dut.i_station_bypass_valid) // 6
        valid_row = 0
        tag_row = 0
        for ch in range(6):
            valid_row |= (self._bypass_valid[ch] & 1) << ch
            tag_row |= (self._bypass_tag[ch] & ((1 << tag_width) - 1)) << (
                ch * tag_width
            )
        valid_all = 0
        tag_all = 0
        for copy in range(copies):
            valid_all |= valid_row << (copy * 6)
            tag_all |= tag_row << (copy * 6 * tag_width)
        self.dut.i_station_bypass_valid.value = valid_all
        self.dut.i_station_bypass_tag.value = tag_all

    def _set_dispatch_bypass(self, channel: int, valid: int, tag: int) -> None:
        """Drive one generic request channel and its per-station copies."""
        getattr(self.dut, f"i_bypass_valid_{channel}").value = valid
        getattr(self.dut, f"i_bypass_tag_{channel}").value = tag
        self._bypass_valid[channel - 1] = valid
        self._bypass_tag[channel - 1] = tag
        self._drive_station_bypass_copies()

    def drive_dispatch_bypass(self, channel: int, tag: int) -> None:
        """Drive one registered dispatch done-repair query channel."""
        if channel not in range(1, 7):
            raise ValueError(f"Dispatch bypass channel must be 1..6, got {channel}")
        self._set_dispatch_bypass(channel, 1, tag)

    def clear_dispatch_bypasses(self) -> None:
        """Clear all registered dispatch done-repair query channels."""
        for channel in range(1, 7):
            self._set_dispatch_bypass(channel, 0, 0)

    def set_rob_entry_epoch_mask(self, epoch_mask: int) -> None:
        """Drive synthetic ROB entry epochs for direct wrapper tests."""
        self._rob_entry_epoch_mask = epoch_mask
        self._drive_rob_entry_epoch()

    def add_rob_entry_epoch_bits(self, epoch_mask: int) -> None:
        """Set selected synthetic ROB epoch bits without clearing existing bits."""
        self._rob_entry_epoch_mask |= epoch_mask
        self._drive_rob_entry_epoch()

    def _drive_rob_entry_epoch(self) -> None:
        """Drive synthetic ROB entry epochs for the wrapper's RAT instance."""
        self.dut.i_rob_entry_epoch.value = self._rob_entry_epoch_mask

    def record_allocated_tags(self, *tags: int) -> None:
        """Flip the epoch bit of each tag allocated this cycle, as cpu_ooo does."""
        for tag in set(tags):
            self._rob_entry_epoch_mask ^= 1 << (tag & MASK_TAG)
        self._drive_rob_entry_epoch()

    # =========================================================================
    # Flush
    # =========================================================================

    def drive_flush_en(self, flush_tag: int) -> None:
        """Drive a partial flush, raising i_early_recovery_flush with it.

        The wrapper asserts the two agree whenever speculative_flush_all is low
        (tomasulo_wrapper README, "Flush coordination").
        """
        self.dut.i_flush_en.value = 1
        self.dut.i_flush_tag.value = flush_tag
        self.dut.i_early_recovery_flush.value = 1

    def clear_flush_en(self) -> None:
        """Deassert the partial flush and i_early_recovery_flush."""
        self.dut.i_flush_en.value = 0
        self.dut.i_early_recovery_flush.value = 0

    def drive_flush_all(self) -> None:
        """Assert flush_all signal."""
        self.dut.i_flush_all.value = 1

    def clear_flush_all(self) -> None:
        """Deassert flush_all signal."""
        self.dut.i_flush_all.value = 0

    # =========================================================================
    # RAT Source Lookups
    # =========================================================================

    def set_int_src1(self, addr: int, regfile_data: int) -> None:
        """Drive integer source 1 lookup address and regfile data."""
        self.dut.i_int_src1_addr.value = addr & MASK_REG
        self.dut.i_int_regfile_data1.value = regfile_data & MASK_XLEN

    def set_int_src2(self, addr: int, regfile_data: int) -> None:
        """Drive integer source 2 lookup address and regfile data."""
        self.dut.i_int_src2_addr.value = addr & MASK_REG
        self.dut.i_int_regfile_data2.value = regfile_data & MASK_XLEN

    def set_int_src1_2(self, addr: int, regfile_data: int) -> None:
        """Drive slot-2 integer source 1 lookup address and regfile data."""
        self.dut.i_int_src1_addr_2.value = addr & MASK_REG
        self.dut.i_int_regfile_data1_2.value = regfile_data & MASK_XLEN

    def set_int_src2_2(self, addr: int, regfile_data: int) -> None:
        """Drive slot-2 integer source 2 lookup address and regfile data."""
        self.dut.i_int_src2_addr_2.value = addr & MASK_REG
        self.dut.i_int_regfile_data2_2.value = regfile_data & MASK_XLEN

    def read_int_src1(self) -> LookupResult:
        """Read integer source 1 RAT lookup result."""
        return unpack_rat_lookup(int(self.dut.o_int_src1.value))

    def read_int_src2(self) -> LookupResult:
        """Read integer source 2 RAT lookup result."""
        return unpack_rat_lookup(int(self.dut.o_int_src2.value))

    def read_int_src1_2(self) -> LookupResult:
        """Read slot-2 integer source 1 RAT lookup result."""
        return unpack_rat_lookup(int(self.dut.o_int_src1_2.value))

    def read_int_src2_2(self) -> LookupResult:
        """Read slot-2 integer source 2 RAT lookup result."""
        return unpack_rat_lookup(int(self.dut.o_int_src2_2.value))

    def set_fp_src1(self, addr: int, regfile_data: int) -> None:
        """Drive FP source 1 lookup address and regfile data."""
        self.dut.i_fp_src1_addr.value = addr & MASK_REG
        self.dut.i_fp_regfile_data1.value = regfile_data & MASK64

    def set_fp_src2(self, addr: int, regfile_data: int) -> None:
        """Drive FP source 2 lookup address and regfile data."""
        self.dut.i_fp_src2_addr.value = addr & MASK_REG
        self.dut.i_fp_regfile_data2.value = regfile_data & MASK64

    def set_fp_src3(self, addr: int, regfile_data: int) -> None:
        """Drive FP source 3 lookup address and regfile data."""
        self.dut.i_fp_src3_addr.value = addr & MASK_REG
        self.dut.i_fp_regfile_data3.value = regfile_data & MASK64

    def set_fp_src1_2(self, addr: int, regfile_data: int) -> None:
        """Drive slot-2 FP source 1 lookup address and regfile data."""
        self.dut.i_fp_src1_addr_2.value = addr & MASK_REG
        self.dut.i_fp_regfile_data1_2.value = regfile_data & MASK64

    def set_fp_src2_2(self, addr: int, regfile_data: int) -> None:
        """Drive slot-2 FP source 2 lookup address and regfile data."""
        self.dut.i_fp_src2_addr_2.value = addr & MASK_REG
        self.dut.i_fp_regfile_data2_2.value = regfile_data & MASK64

    def set_fp_src3_2(self, addr: int, regfile_data: int) -> None:
        """Drive slot-2 FP source 3 lookup address and regfile data."""
        self.dut.i_fp_src3_addr_2.value = addr & MASK_REG
        self.dut.i_fp_regfile_data3_2.value = regfile_data & MASK64

    def read_fp_src1(self) -> LookupResult:
        """Read FP source 1 RAT lookup result."""
        return unpack_rat_lookup(int(self.dut.o_fp_src1.value))

    def read_fp_src2(self) -> LookupResult:
        """Read FP source 2 RAT lookup result."""
        return unpack_rat_lookup(int(self.dut.o_fp_src2.value))

    def read_fp_src3(self) -> LookupResult:
        """Read FP source 3 RAT lookup result."""
        return unpack_rat_lookup(int(self.dut.o_fp_src3.value))

    def read_fp_src1_2(self) -> LookupResult:
        """Read slot-2 FP source 1 RAT lookup result."""
        return unpack_rat_lookup(int(self.dut.o_fp_src1_2.value))

    def read_fp_src2_2(self) -> LookupResult:
        """Read slot-2 FP source 2 RAT lookup result."""
        return unpack_rat_lookup(int(self.dut.o_fp_src2_2.value))

    def read_fp_src3_2(self) -> LookupResult:
        """Read slot-2 FP source 3 RAT lookup result."""
        return unpack_rat_lookup(int(self.dut.o_fp_src3_2.value))

    # =========================================================================
    # RAT Rename
    # =========================================================================

    def drive_rat_rename(self, dest_rf: int, dest_reg: int, rob_tag: int) -> None:
        """Drive RAT rename signals."""
        self.dut.i_rat_alloc_valid.value = 1
        self.dut.i_rat_alloc_dest_rf.value = dest_rf & 1
        self.dut.i_rat_alloc_dest_reg.value = dest_reg & MASK_REG
        self.dut.i_rat_alloc_rob_tag.value = rob_tag & MASK_TAG
        self._set_alloc_drv(rat=1)

    def clear_rat_rename(self) -> None:
        """Clear RAT rename signals."""
        self.dut.i_rat_alloc_valid.value = 0
        self._set_alloc_drv(rat=0)

    def drive_rat_rename_2(self, dest_rf: int, dest_reg: int, rob_tag: int) -> None:
        """Drive slot-2 RAT rename signals."""
        self.dut.i_rat_alloc_valid_2.value = 1
        self.dut.i_rat_alloc_dest_rf_2.value = dest_rf & 1
        self.dut.i_rat_alloc_dest_reg_2.value = dest_reg & MASK_REG
        self.dut.i_rat_alloc_rob_tag_2.value = rob_tag & MASK_TAG
        self._set_alloc_drv(rat_2=1)

    def clear_rat_rename_2(self) -> None:
        """Clear slot-2 RAT rename signals."""
        self.dut.i_rat_alloc_valid_2.value = 0
        self._set_alloc_drv(rat_2=0)

    # =========================================================================
    # RAT Checkpoint Save/Restore/Free
    # =========================================================================

    def drive_checkpoint_save(
        self,
        checkpoint_id: int,
        branch_tag: int,
        ras_tos: int = 0,
        ras_valid_count: int = 0,
        for_slot2: bool = False,
        ras_top: int = 0,
    ) -> None:
        """Drive RAT checkpoint save signals."""
        self.dut.i_checkpoint_save.value = 1
        self.dut.i_checkpoint_id.value = checkpoint_id & 0xF
        self.dut.i_checkpoint_branch_tag.value = branch_tag & MASK_TAG
        self.dut.i_ras_tos.value = ras_tos & MASK_RAS_TOS
        self.dut.i_ras_valid_count.value = ras_valid_count & MASK_RAS_COUNT
        self.dut.i_ras_top.value = ras_top & ((1 << 64) - 1)
        self.dut.i_checkpoint_save_for_slot2.value = 1 if for_slot2 else 0
        self._set_alloc_drv(save=1, save_slot2=1 if for_slot2 else 0)

    def clear_checkpoint_save(self) -> None:
        """Deassert checkpoint save."""
        self.dut.i_checkpoint_save.value = 0
        self.dut.i_checkpoint_save_for_slot2.value = 0
        self._set_alloc_drv(save=0, save_slot2=0)

    def drive_checkpoint_restore(self, checkpoint_id: int) -> None:
        """Drive RAT checkpoint restore signals."""
        self.dut.i_checkpoint_restore.value = 1
        self.dut.i_checkpoint_restore_id.value = checkpoint_id & 0xF

    def clear_checkpoint_restore(self) -> None:
        """Deassert checkpoint restore."""
        self.dut.i_checkpoint_restore.value = 0

    def drive_checkpoint_free(self, checkpoint_id: int) -> None:
        """Drive RAT checkpoint free signals."""
        self.dut.i_checkpoint_free.value = 1
        self.dut.i_checkpoint_free_id.value = checkpoint_id & 0xF

    def clear_checkpoint_free(self) -> None:
        """Deassert checkpoint free."""
        self.dut.i_checkpoint_free.value = 0

    @property
    def checkpoint_available(self) -> bool:
        """Return whether a checkpoint slot is available."""
        return bool(self.dut.o_checkpoint_available.value)

    @property
    def checkpoint_alloc_id(self) -> int:
        """Return next available checkpoint ID."""
        return int(self.dut.o_checkpoint_alloc_id.value)

    # =========================================================================
    # RS Dispatch (i_rs_dispatch routed by rs_type, or per-RS split inputs)
    # =========================================================================

    def _rs_dispatch_kwargs(
        self, rs_type: int, valid: bool, kwargs: dict[str, Any]
    ) -> dict[str, Any]:
        """Build the pack_rs_dispatch kwargs for one packet.

        For RS_MEM, the LQ/SQ and FP-memory flags default to values derived
        from ``op``; real memory operations require an explicit ``mem_size``
        and integer loads require an explicit ``mem_signed``.
        """
        dispatch_kwargs = dict(kwargs)
        dispatch_kwargs["valid"] = valid
        dispatch_kwargs["rs_type"] = rs_type
        if rs_type == RS_MEM:
            op = int(dispatch_kwargs.get("op", 0))
            if op in _MEM_OPS:
                if dispatch_kwargs.get("mem_size") is None:
                    raise ValueError(
                        "RS_MEM memory operations require an explicit mem_size"
                    )
                if op == _LOAD_OP and dispatch_kwargs.get("mem_signed") is None:
                    raise ValueError("LOAD dispatch requires an explicit mem_signed")
            dispatch_kwargs.setdefault("mem_needs_lq", op in _LQ_OPS)
            dispatch_kwargs.setdefault("mem_needs_sq", op in _SQ_OPS)
            dispatch_kwargs.setdefault("is_fp_mem", op in _FP_MEM_OPS)
            dispatch_kwargs.setdefault("mem_size", 2)
            dispatch_kwargs.setdefault("mem_signed", op == _LR_OP)
        return dispatch_kwargs

    def drive_rs_dispatch(self, rs_type: int = RS_INT, **kwargs: Any) -> None:
        """Drive RS dispatch signals. rs_type selects which RS receives it."""
        packet = self._rs_dispatch_kwargs(rs_type, True, kwargs)
        self.dut.i_rs_dispatch.value = pack_rs_dispatch(**packet)
        if rs_type == RS_MEM and packet["mem_needs_lq"]:
            # The directed memory drivers supply the base directly. For
            # unresolved operands only check the semantic operation here.
            op = packet.get("op", 0)
            kind = (
                1
                if op == _LR_OP
                else 0
                if op in (_LOAD_OP, _INSTR_OPS["LOAD_FP"])
                else 2
            )
            addr = None
            if packet.get("src1_ready"):
                imm = 0 if kind else packet.get("imm", 0)
                addr = (packet.get("src1_value", 0) + imm) & MASK_XLEN
            self.read_operands[packet.get("rob_tag", 0)] = (
                addr,
                packet["mem_size"],
                kind,
            )

    def clear_rs_dispatch(self) -> None:
        """Clear RS dispatch signals."""
        self.dut.i_rs_dispatch.value = 0

    def drive_split_rs_dispatch(self, rs_type: int = RS_INT, **kwargs: Any) -> None:
        """Drive slot-1 per-RS dispatch inputs used when SPLIT_RS_DISPATCH=1."""
        base = pack_rs_dispatch(**self._rs_dispatch_kwargs(rs_type, False, kwargs))
        selected = pack_rs_dispatch(**self._rs_dispatch_kwargs(rs_type, True, kwargs))
        target_name = _RS_DISPATCH_INPUT_MAP[rs_type][0]
        for slot1_name, _ in _RS_DISPATCH_INPUT_MAP.values():
            getattr(self.dut, slot1_name).value = (
                selected if slot1_name == target_name else base
            )

    def clear_split_rs_dispatch(self) -> None:
        """Clear all slot-1 per-RS dispatch inputs."""
        for slot1_name, _ in _RS_DISPATCH_INPUT_MAP.values():
            getattr(self.dut, slot1_name).value = 0

    def drive_split_rs_dispatch_2(self, rs_type: int = RS_INT, **kwargs: Any) -> None:
        """Drive slot-2 per-RS dispatch inputs used when SPLIT_RS_DISPATCH=1."""
        base = pack_rs_dispatch(**self._rs_dispatch_kwargs(rs_type, False, kwargs))
        selected = pack_rs_dispatch(**self._rs_dispatch_kwargs(rs_type, True, kwargs))
        target_name = _RS_DISPATCH_INPUT_MAP[rs_type][1]
        for _, slot2_name in _RS_DISPATCH_INPUT_MAP.values():
            getattr(self.dut, slot2_name).value = (
                selected if slot2_name == target_name else base
            )

    def clear_split_rs_dispatch_2(self) -> None:
        """Clear all slot-2 per-RS dispatch inputs."""
        for _, slot2_name in _RS_DISPATCH_INPUT_MAP.values():
            getattr(self.dut, slot2_name).value = 0

    # =========================================================================
    # RS Issue (per-RS type)
    # =========================================================================

    def set_fu_ready(self, rs_type: int = RS_INT, ready: bool = True) -> None:
        """Set functional unit ready for the specified RS type."""
        sig_name = _RS_SIGNAL_MAP[rs_type]["fu_ready"]
        getattr(self.dut, sig_name).value = 1 if ready else 0

    def set_rs_fu_ready(self, ready: bool = True) -> None:
        """Set INT_RS functional unit ready."""
        self.set_fu_ready(RS_INT, ready)

    def set_all_fu_ready(self, ready: bool = True) -> None:
        """Set all RS functional units ready."""
        for rs_type in _RS_SIGNAL_MAP:
            self.set_fu_ready(rs_type, ready)

    def read_rs_issue_for(self, rs_type: int) -> dict:
        """Read and unpack issue output for the specified RS type."""
        sig_name = _RS_SIGNAL_MAP[rs_type]["issue"]
        return unpack_rs_issue(int(getattr(self.dut, sig_name).value))

    def read_rs_issue(self) -> dict:
        """Read and unpack INT_RS issue output."""
        return unpack_rs_issue(int(self.dut.o_rs_issue.value))

    def read_int_rs_issue_2(self) -> dict:
        """Read the dual-issue INT_RS's second issue port (an internal signal)."""
        return unpack_rs_issue(int(self.dut.int_rs_issue_2_raw.value))

    def rs_issue_valid_for(self, rs_type: int) -> bool:
        """Return whether issue output is valid for the specified RS type."""
        return self.read_rs_issue_for(rs_type)["valid"]

    @property
    def rs_issue_valid(self) -> bool:
        """Return whether INT_RS issue output is valid."""
        return self.read_rs_issue()["valid"]

    # =========================================================================
    # RS Status (per-RS type)
    # =========================================================================

    def rs_full_for(self, rs_type: int) -> bool:
        """Return whether the specified RS is full.

        Reads the dedicated per-RS full signal (o_int_rs_full, o_mul_rs_full,
        and so on), not the dispatch-target mux o_rs_full.
        """
        sig_name = _RS_SIGNAL_MAP[rs_type]["full"]
        return bool(getattr(self.dut, sig_name).value)

    def rs_empty_for(self, rs_type: int) -> bool:
        """Return whether the specified RS is empty."""
        sig_name = _RS_SIGNAL_MAP[rs_type]["empty"]
        return bool(getattr(self.dut, sig_name).value)

    def rs_count_for(self, rs_type: int) -> int:
        """Return number of valid entries in the specified RS."""
        sig_name = _RS_SIGNAL_MAP[rs_type]["count"]
        return int(getattr(self.dut, sig_name).value)

    @property
    def dispatch_target_rs_full(self) -> bool:
        """Return o_rs_full (dispatch-target mux, not the dedicated INT_RS full)."""
        return bool(self.dut.o_rs_full.value)

    # INT_RS shorthands
    @property
    def rs_full(self) -> bool:
        """Return whether INT_RS is full (dedicated o_int_rs_full signal)."""
        return self.rs_full_for(RS_INT)

    @property
    def rs_empty(self) -> bool:
        """Return whether INT_RS is empty."""
        return self.rs_empty_for(RS_INT)

    @property
    def rs_count(self) -> int:
        """Return number of valid INT_RS entries."""
        return self.rs_count_for(RS_INT)

    # =========================================================================
    # Compound Transactions
    # =========================================================================

    async def dispatch(
        self,
        req: AllocationRequest,
        checkpoint_save: bool = False,
        ras_tos: int = 0,
        ras_valid_count: int = 0,
    ) -> int:
        """Allocate a ROB entry, rename its destination, and save a checkpoint if asked.

        Returns the allocated ROB tag.
        """
        self.drive_alloc_request(req)

        # The allocation response is combinational, so the tag is known
        # before the edge and can feed the rename and checkpoint drives.
        alloc_ready, tag, _ = self.read_alloc_response()
        assert alloc_ready, "dispatch() called when ROB is not ready"

        if req.dest_valid:
            self.drive_rat_rename(req.dest_rf, req.dest_reg, tag)

        if checkpoint_save:
            cp_id = self.checkpoint_alloc_id
            self.drive_checkpoint_save(cp_id, tag, ras_tos, ras_valid_count)
            self.drive_rob_checkpoint(cp_id)

        await self.step()
        self.record_allocated_tags(tag)

        self.clear_alloc_request()
        self.clear_rat_rename()
        if checkpoint_save:
            self.clear_checkpoint_save()
            self.clear_rob_checkpoint()

        return tag

    # =========================================================================
    # Store Queue: Memory Write Interface
    # =========================================================================

    def read_sq_mem_write(self) -> dict:
        """Read SQ memory write request outputs."""
        return {
            "en": bool(self.dut.o_sq_mem_write_en.value),
            "addr": int(self.dut.o_sq_mem_write_addr.value),
            "data": int(self.dut.o_sq_mem_write_data.value),
            "byte_en": int(self.dut.o_sq_mem_write_byte_en.value),
        }

    def drive_sq_mem_write_done(self) -> None:
        """Assert SQ memory write done."""
        self.dut.i_sq_mem_write_done.value = 1

    def clear_sq_mem_write_done(self) -> None:
        """Deassert SQ memory write done."""
        self.dut.i_sq_mem_write_done.value = 0

    # =========================================================================
    # Store Queue: Status
    # =========================================================================

    @property
    def sq_full(self) -> bool:
        """Return whether SQ is full."""
        return bool(self.dut.o_sq_full.value)

    @property
    def sq_empty(self) -> bool:
        """Return whether SQ is empty."""
        return bool(self.dut.o_sq_empty.value)

    @property
    def sq_committed_empty(self) -> bool:
        """Return whether SQ has no committed stores waiting to drain."""
        return bool(self.dut.o_sq_committed_empty.value)

    @property
    def sq_count(self) -> int:
        """Return number of valid SQ entries."""
        return int(self.dut.o_sq_count.value)

    # =========================================================================
    # Load Queue: Memory Interface
    # =========================================================================

    def drive_lq_mem_response(
        self,
        data: int,
        *,
        dword: bool = False,
        cached: bool | None = None,
        slot: int | None = None,
    ) -> None:
        """Pulse one accepted owner. An implicit selection must be unambiguous.

        Full beats pass through. Word-only fixtures poison the other lane.
        Callers with several cached reads must name the accepted slot.
        """
        owners = [
            r
            for r in self.reads.values()
            if (cached is None or r.cached == cached)
            and (slot is None or r.slot == slot)
        ]
        assert len(owners) == 1 and self._pulse is None, (cached, slot, owners)
        self._pulse = req = owners[0]
        beat = data & MASK64
        if not dword:
            assert req.size <= 2, req
            word = data & MASK32
            other = word ^ MASK32
            beat = (word << 32) | other if req.addr & 4 else (other << 32) | word
        self.dut.i_lq_mem_read_data.value = beat
        self.dut.i_lq_mem_read_is_cached.value = int(req.cached)
        self.dut.i_lq_mem_read_id.value = req.slot
        self.dut.i_lq_mem_read_valid.value = 1

    def clear_lq_mem_response(self) -> None:
        """Clear LQ memory response."""
        self._pulse = None
        self.dut.i_lq_mem_read_data.value = 0
        self.dut.i_lq_mem_read_valid.value = 0
        self.dut.i_lq_mem_read_is_cached.value = 0

    def drive_lq_mem_request_pending(self, pending: bool = True) -> None:
        """Drive the router's registered pending bit for its one-entry LQ hold."""
        self.dut.i_lq_mem_request_pending.value = 1 if pending else 0

    def read_lq_mem_request(self) -> dict:
        """Inspect the current offer without acquiring a response owner."""
        return {
            "en": bool(self.dut.o_lq_mem_read_en.value),
            "addr": int(self.dut.o_lq_mem_read_addr.value),
            "size": int(self.dut.o_lq_mem_read_size.value),
            "id": int(self.dut.o_lq_mem_read_id.value),
            "tag": int(self.dut.o_coherent_read_tag.value),
            "kind": int(self.dut.o_coherent_read_kind.value),
            "no_merge": bool(self.dut.o_lq_mem_read_no_merge.value),
        }

    # =========================================================================
    # AMO Memory Write Interface
    # =========================================================================

    def read_amo_mem_write(self) -> dict:
        """Read AMO memory write request outputs."""
        return {
            "en": bool(self.dut.o_amo_mem_write_en.value),
            "addr": int(self.dut.o_amo_mem_write_addr.value),
            "data": int(self.dut.o_amo_mem_write_data.value),
            "tag": int(self.dut.o_coherent_amo_write_tag.value),
            "dword": bool(self.dut.o_amo_mem_write_is_dword.value),
            "cached": bool(self.dut.o_amo_mem_write_is_cached.value),
        }

    def drive_amo_mem_write_done(self) -> None:
        """Assert AMO memory write done."""
        self.dut.i_amo_mem_write_done.value = 1

    def clear_amo_mem_write_done(self) -> None:
        """Deassert AMO memory write done."""
        self.dut.i_amo_mem_write_done.value = 0

    # =========================================================================
    # Load Queue: Status
    # =========================================================================

    @property
    def lq_full(self) -> bool:
        """Return whether LQ is full."""
        return bool(self.dut.o_lq_full.value)

    @property
    def lq_empty(self) -> bool:
        """Return whether LQ is empty."""
        return bool(self.dut.o_lq_empty.value)

    @property
    def lq_count(self) -> int:
        """Return number of valid LQ entries."""
        return int(self.dut.o_lq_count.value)
