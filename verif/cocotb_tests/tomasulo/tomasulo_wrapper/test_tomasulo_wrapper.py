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

"""Tomasulo wrapper integration tests for unified and split RS dispatch."""

import os
import random
import re
from pathlib import Path
from typing import Any

import cocotb
from cocotb.handle import Immediate
from cocotb.triggers import RisingEdge, FallingEdge, ReadOnly, Timer
from config import MASK32, MASK_XLEN, RVY, RVY_HYBRID, VAL_W, XLEN, pma_cached_limit
from models import rvy_cap_model
from models.fp_model import fmadd_d
from cocotb_tests.clock_start import start_clock_low
from cocotb_tests.cpu_structs import PTW_RESP_FIELDS
from utils.packed_structs import pack_struct

from .tomasulo_interface import (
    TomasuloInterface,
    RS_INT,
    RS_MUL,
    RS_MEM,
    RS_FP,
)
from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import (
    pack_fu_complete,
    unpack_cdb_broadcast,
)
from .tomasulo_model import TomasuloModel
from .fence_dispatch import check_fence_retirement

from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_model import (
    CdbBroadcast,
    FuComplete,
    FU_ALU,
    FU_ALU2,
    FU_MUL,
    FU_DIV,
    FU_MEM,
    FU_FP_ADD,
    FU_FP_MUL,
    FU_FP_DIV,
)
from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_interface import (
    unpack_commit,
)
from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_model import (
    AllocationRequest,
    CDBWrite,
    BranchUpdate,
)
from cocotb_tests.tomasulo.register_alias_table.rat_model import (
    LookupResult,
)

NUM_CHECKPOINTS = 12

DDR_CAPACITY_LOG2_BYTES = int(os.environ.get("FROST_DDR_CAPACITY_LOG2_BYTES", "30"))
if not 30 <= DDR_CAPACITY_LOG2_BYTES <= 37:
    raise ValueError("FROST_DDR_CAPACITY_LOG2_BYTES must select 1–128 GiB")
# The end of the memory a store may use (riscv_pkg::PmaCachedLimit): the top of
# DDR, or the base of the tag table when an RVY build has one.
DDR_LIMIT = pma_cached_limit(DDR_CAPACITY_LOG2_BYTES)

# The radix-16 divider uses three setup cycles and up to XLEN/4 recurrence
# cycles. The timeout includes a margin for issue, the DIV adapter and CDB.
DIV_CDB_TIMEOUT_CYCLES = XLEN + 16


# ---------------------------------------------------------------------------
# Parse instr_op_e from riscv_pkg.sv so op values track the RTL source.
# ---------------------------------------------------------------------------
def _parse_instr_op_enum() -> dict[str, int]:
    """Return instr_op_e names and values from riscv_pkg.sv.

    Accept implicit values and assignments such as FOO = 5 or
    BAR = 32'HDEAD_BEEF. Raise RuntimeError on a parse failure to avoid
    silently misnumbering operations.
    """
    pkg_path = (
        Path(__file__).resolve().parents[4]
        / "hw"
        / "rtl"
        / "cpu_and_mem"
        / "cpu"
        / "riscv_pkg.sv"
    )
    text = pkg_path.read_text()
    # Accept either an implicit enum base or a one-line bit/logic base.
    m = re.search(
        r"typedef\s+enum"
        r"(?:\s+(?:bit|logic)(?:\s+(?:signed|unsigned))?(?:\s*\[[^\r\n]+?\])?)?"
        r"\s*\{([^}]*)\}\s*instr_op_e\s*;",
        text,
        re.DOTALL,
    )
    if not m:
        raise RuntimeError("Could not find instr_op_e enum in riscv_pkg.sv")
    body = m.group(1)
    result: dict[str, int] = {}
    next_val = 0
    built = {"`ifdef FROST_RVY": RVY, "`ifdef FROST_RVY_HYBRID": RVY_HYBRID}
    skipped: list[bool] = []
    for line in body.splitlines():
        line = re.sub(r"//.*", "", line)  # strip comments
        line = re.sub(r"/\*.*?\*/", "", line)  # strip inline /* */
        line = line.strip().rstrip(",")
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
        # NAME = VALUE  (explicit assignment)
        # Supports: plain decimal (5), sized (8'd5, 32'hFF), unsized ('hFF),
        # octal (8'o17), binary (4'b1010), with optional _ separators.
        em = re.fullmatch(
            r"([A-Z_][A-Z0-9_]*)\s*=\s*(?:\d*'s?[bBdDhHoO])?([0-9a-fA-F_]+)",
            line,
        )
        if em:
            digits = em.group(2).replace("_", "")
            base = 10
            bm = re.search(r"'s?([bBdDhHoO])", line)
            if bm:
                base = {"b": 2, "d": 10, "h": 16, "o": 8}[bm.group(1).lower()]
            try:
                next_val = int(digits, base)
            except ValueError as exc:
                raise RuntimeError(f"Cannot parse instr_op_e value: {line!r}") from exc
            result[em.group(1)] = next_val
            next_val += 1
            continue
        # NAME  (implicit sequential)
        if re.fullmatch(r"[A-Z_][A-Z0-9_]*", line):
            result[line] = next_val
            next_val += 1
            continue
        raise RuntimeError(f"Cannot parse instr_op_e entry: {line!r}")
    if not result:
        raise RuntimeError("instr_op_e enum body is empty")
    return result


_INSTR_OPS = _parse_instr_op_enum()

OP_ADD = _INSTR_OPS["ADD"]
OP_SUB = _INSTR_OPS["SUB"]
OP_MUL = _INSTR_OPS["MUL"]
OP_MULH = _INSTR_OPS["MULH"]
OP_CLMUL = _INSTR_OPS["CLMUL"]
OP_DIVU = _INSTR_OPS["DIVU"]
OP_LW = _INSTR_OPS["LOAD"]  # W with mem_signed=True, LWU with False
OP_SH = _INSTR_OPS["STORE"]
OP_SW = _INSTR_OPS["STORE"]
OP_SD = _INSTR_OPS["STORE"]
OP_LR_W = _INSTR_OPS["LR"]
OP_SC_W = _INSTR_OPS["SC"]
OP_FADD_D = _INSTR_OPS["FADD_D"]
OP_FMADD_D = _INSTR_OPS["FMADD_D"]
OP_AMOSWAP_W = _INSTR_OPS["AMOSWAP"]
OP_AMOADD_W = _INSTR_OPS["AMOADD"]
OP_AMOXOR_W = _INSTR_OPS["AMOXOR"]
OP_AMOAND_W = _INSTR_OPS["AMOAND"]
OP_AMOOR_W = _INSTR_OPS["AMOOR"]
OP_AMOMIN_W = _INSTR_OPS["AMOMIN"]
OP_AMOMAX_W = _INSTR_OPS["AMOMAX"]
OP_AMOMINU_W = _INSTR_OPS["AMOMINU"]
OP_AMOMAXU_W = _INSTR_OPS["AMOMAXU"]
OP_FDIV_S = _INSTR_OPS["FDIV_S"]
OP_FMUL_S = _INSTR_OPS["FMUL_S"]
OP_FMADD_S = _INSTR_OPS["FMADD_S"]

# RS depths (mirrors riscv_pkg parameters)
RS_DEPTHS = {
    RS_INT: 16,
    RS_MUL: 4,
    RS_MEM: 8,
    RS_FP: 6,
}

ALL_RS_TYPES = [RS_INT, RS_MUL, RS_MEM, RS_FP]
RS_NAMES = {
    RS_INT: "INT_RS",
    RS_MUL: "MUL_RS",
    RS_MEM: "MEM_RS",
    RS_FP: "FP_RS",
}

# Upper bound on one FP engine operation, from FP_RS issue to its CDB
# broadcast, with margin. The engine runs one operation at a time, so an
# FP_RS issue can wait this long behind the previous one.
FP_ENGINE_MAX_CYCLES = 200


# =============================================================================
# Helpers
# =============================================================================


def ybase(addr: int) -> int:
    """Return a memory op's base-register value for the address ``addr``.

    With RVY every load, store, LR, SC and AMO reads the whole capability in
    its base register and that capability authorises the access (riscv-cheri,
    "Changes to Load/Stores"); an untagged base takes the CHERI load or store
    fault. Tests that exercise the access itself give it the root capability
    at ``addr``, whose authority admits every address. Without RVY the base
    register is the integer address.
    """
    if RVY:
        return rvy_cap_model.pack(addr & MASK_XLEN)
    return addr


def make_int_req(
    pc: int = 0x1000,
    rd: int = 1,
    is_branch: bool = False,
    predicted_taken: bool = False,
    predicted_target: int = 0,
) -> AllocationRequest:
    """Create an integer register allocation request."""
    return AllocationRequest(
        pc=pc,
        dest_rf=0,
        dest_reg=rd,
        dest_valid=True,
        is_branch=is_branch,
        predicted_taken=predicted_taken,
        predicted_target=predicted_target,
    )


def make_fp_req(pc: int = 0x1000, fd: int = 1) -> AllocationRequest:
    """Create a floating-point register allocation request."""
    return AllocationRequest(pc=pc, dest_rf=1, dest_reg=fd, dest_valid=True)


def make_store_req(pc: int = 0x1000) -> AllocationRequest:
    """Create a store instruction allocation request."""
    return AllocationRequest(pc=pc, is_store=True, dest_valid=False)


def make_branch_req(
    pc: int = 0x1000,
    rd: int = 0,
    predicted_taken: bool = True,
    predicted_target: int = 0x2000,
) -> AllocationRequest:
    """Create a branch instruction allocation request."""
    return AllocationRequest(
        pc=pc,
        dest_rf=0,
        dest_reg=rd,
        dest_valid=(rd != 0),
        is_branch=True,
        predicted_taken=predicted_taken,
        predicted_target=predicted_target,
    )


def log_random_seed() -> int:
    """Generate, log, and return a random seed for reproducibility."""
    # FROST_TEST_SEED_OVERRIDE pins the bench-level seed inside the container.
    seed = int(os.environ.get("FROST_TEST_SEED_OVERRIDE", "0")) or random.getrandbits(
        32
    )
    random.seed(seed)
    cocotb.log.info(f"Random seed: {seed}")
    return seed


def wbeat(word: int) -> int:
    """Replicate a word across the 64-bit beat ({2{word}}).

    The 8-lane strobe selects the written bytes (hw/rtl/README.md,
    "Data-tier bus contract"). Store-drain and AMO checks use this form.
    """
    word &= MASK32
    return (word << 32) | word


def sext_word_to_xlen(word: int) -> int:
    """Return the architectural destination value of a *.W op."""
    word &= MASK32
    if word & (1 << 31):
        word |= MASK_XLEN ^ MASK32
    return word


def initialize_rvy_inputs(dut: Any) -> None:
    """Zero the wrapper's RVY inputs when the testbench drives them."""
    # The coherent cut harness ties these inputs low inside the DUT.
    if dut._name == "tomasulo_coherent_cut_test_harness":
        return
    if RVY:
        for pin in (
            "i_rvy_asr_denied",
            "i_rvy_tidc_blocked",
            "i_rvy_link_hi",
            "i_walk_resp_rvy",
            "i_mmu_yrge",
            "i_mmu_uyrg",
            "i_lq_mem_read_hi",
            "i_lq_mem_read_ctag",
        ):
            getattr(dut, pin).value = 0
    if RVY_HYBRID:
        for pin in (
            "i_rvy_int_mode",
            "i_rvy_ddc_acc",
            "i_rvy_ddc_yauth",
            "i_rvy_ddc_settling",
        ):
            getattr(dut, pin).value = 0


async def setup_test(dut: Any) -> tuple[TomasuloInterface, TomasuloModel]:
    """Initialize clock, interface, model and reset DUT."""
    start_clock_low(dut, 10, i_rst_n=0)
    dut_if = TomasuloInterface(dut)
    model = TomasuloModel()
    initialize_rvy_inputs(dut)
    await dut_if.reset_dut()
    return dut_if, model


def check_rat_lookup(result: LookupResult, expected: LookupResult, label: str) -> None:
    """Assert RAT lookup result matches expected."""
    assert result.renamed == expected.renamed, (
        f"{label}: renamed mismatch DUT={result.renamed} model={expected.renamed}"
    )
    if expected.renamed:
        assert result.tag == expected.tag, (
            f"{label}: tag mismatch DUT={result.tag} model={expected.tag}"
        )


async def wait_for_commit(dut_if: TomasuloInterface, max_cycles: int = 20) -> dict:
    """Wait for a valid commit, raising TimeoutError if not seen."""
    for _ in range(max_cycles):
        if dut_if.model_coherent_cache:
            await dut_if.step()
            commit = dut_if.coherence_sampled_commit
            if commit["valid"]:
                return commit
            continue
        await RisingEdge(dut_if.clock)
        commit = dut_if.read_commit()
        if commit["valid"]:
            await FallingEdge(dut_if.clock)
            return commit
    raise TimeoutError("No commit observed within timeout")


async def wait_for_cdb(dut_if: TomasuloInterface, max_cycles: int = 30) -> CdbBroadcast:
    """Wait for a valid CDB broadcast, raising TimeoutError if not seen."""
    for _ in range(max_cycles):
        if dut_if.model_coherent_cache:
            await dut_if.step()
        else:
            await RisingEdge(dut_if.clock)
            await FallingEdge(dut_if.clock)
        cdb = dut_if.read_cdb_output()
        if cdb.valid:
            return cdb
    raise TimeoutError("No CDB broadcast observed within timeout")


async def wait_for_rs_issue(
    dut_if: TomasuloInterface,
    rs_type: int = RS_INT,
    max_cycles: int = 10,
) -> dict:
    """Wait for one RS issue pulse and return the observed issue payload."""
    for _ in range(max_cycles):
        await Timer(1, unit="ps")
        issue = dut_if.read_rs_issue_for(rs_type)
        if issue["valid"]:
            return issue
        await dut_if.step()
    raise TimeoutError(f"No issue observed for {RS_NAMES[rs_type]}")


async def collect_rs_issues(
    dut_if: TomasuloInterface,
    rs_types: list[int],
    max_cycles: int = 10,
) -> dict[int, dict]:
    """Collect one issue pulse from each requested RS over a timing window."""
    seen: dict[int, dict] = {}
    for _ in range(max_cycles):
        await Timer(1, unit="ps")
        for rs_type in rs_types:
            if rs_type in seen:
                continue
            issue = dut_if.read_rs_issue_for(rs_type)
            if issue["valid"]:
                seen[rs_type] = dict(issue)
        if len(seen) == len(rs_types):
            return seen
        await dut_if.step()
    return seen


async def drive_dual_alloc(
    dut_if: TomasuloInterface,
    req_1: AllocationRequest,
    req_2: AllocationRequest,
    slot2_checkpoint_id: int | None = None,
    ras_tos: int = 0,
    ras_valid_count: int = 0,
    ras_top: int = 0,
) -> tuple[int, int]:
    """Allocate a 2-wide bundle through the wrapper and drive matching RAT writes."""
    dut_if.drive_alloc_request(req_1)
    dut_if.drive_alloc_request_2(req_2)

    ready_1, tag_1, full_1 = dut_if.read_alloc_response()
    ready_2, tag_2, full_2 = dut_if.read_alloc_response_2()
    assert ready_1 and not full_1, "Slot 1 allocation should be accepted"
    assert ready_2 and not full_2, "Slot 2 allocation should be accepted"

    if req_1.dest_valid:
        dut_if.drive_rat_rename(req_1.dest_rf, req_1.dest_reg, tag_1)
    if req_2.dest_valid:
        dut_if.drive_rat_rename_2(req_2.dest_rf, req_2.dest_reg, tag_2)
    if slot2_checkpoint_id is not None:
        assert req_2.is_branch, "slot2_checkpoint_id only applies to slot-2 branches"
        dut_if.drive_checkpoint_save(
            slot2_checkpoint_id,
            tag_2,
            ras_tos,
            ras_valid_count,
            for_slot2=True,
            ras_top=ras_top,
        )
        dut_if.drive_rob_checkpoint(slot2_checkpoint_id)

    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.record_allocated_tags(tag_1, tag_2)

    dut_if.clear_alloc_requests()
    dut_if.clear_rat_rename()
    dut_if.clear_rat_rename_2()
    if slot2_checkpoint_id is not None:
        dut_if.clear_checkpoint_save()
        dut_if.clear_rob_checkpoint()

    return tag_1, tag_2


async def mark_done_via_cdb(dut_if: TomasuloInterface, tag: int, value: int) -> None:
    """Mark one ROB entry done through the wrapper's external CDB injection."""
    dut_if.drive_cdb_write(CDBWrite(tag=tag, value=value))
    await dut_if.step()
    dut_if.clear_cdb_write()


async def wait_for_rob_done_value(
    dut_if: TomasuloInterface,
    tag: int,
    value: int,
    max_cycles: int = 8,
) -> None:
    """Wait until a CDB write is resident in the ROB and check its value."""
    for _ in range(max_cycles):
        await Timer(1, unit="ps")
        if dut_if.rob_entry_done(tag):
            assert await dut_if.read_rob_entry_value(tag) == value
            return
        await dut_if.step()
    raise TimeoutError(f"ROB tag {tag} did not become done")


async def drain_fp_engine(
    dut_if: TomasuloInterface, max_cycles: int = FP_ENGINE_MAX_CYCLES
) -> None:
    """Wait until the FP engine is idle and the FP adapter holds no result."""
    for _ in range(max_cycles):
        await Timer(1, unit="ps")
        if not int(dut_if.dut.fp_busy.value) and not int(
            dut_if.dut.fp_adapter_result_pending.value
        ):
            return
        await dut_if.step()
    raise TimeoutError(f"FP engine still busy after {max_cycles} cycles")


async def exercise_fp_pending_done_repair(
    dut_if: TomasuloInterface,
    rs_type: int,
    op: int,
    producer_tags: tuple[int, int],
    producer_values: tuple[int, int],
    hold_response: bool,
) -> None:
    """Repair an FP packet through the dispatch buffer's E0/E1/E2 cycles."""
    pending_valid = dut_if.dut.fp_dispatch_pending_valid
    repair_capture = dut_if.dut.fp_pending_repair_capture_q
    repair_block = dut_if.dut.fp_repair_window_block
    dequeue = dut_if.dut.fp_dispatch_dequeue

    consumer_tag = await dut_if.dispatch(
        make_fp_req(pc=0x6800 + rs_type * 4, fd=8 + rs_type)
    )

    dut_if.drive_rs_dispatch(
        rs_type=rs_type,
        rob_tag=consumer_tag,
        op=op,
        src1_ready=False,
        src1_tag=producer_tags[0],
        src2_ready=False,
        src2_tag=producer_tags[1],
        src3_ready=True,
    )
    # E0: capture the raw packet and launch its registered ROB-done query.
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    assert int(pending_valid.value), f"{RS_NAMES[rs_type]}: E0 packet not captured"
    assert int(repair_capture.value), (
        f"{RS_NAMES[rs_type]}: E0 repair phase marker not set"
    )

    if hold_response:
        # Recovery hold suppresses dispatch routing as well as dequeue, so
        # assert it only after the packet is resident in the buffer.
        dut_if.dut.i_backend_recovery_hold.value = 1
        dut_if.dut.i_station_backend_recovery_hold.value = 0xF

    # These are the registered responses produced one cycle after dispatch.
    # They arrive in E1, where the repair-window block defers the dequeue; a
    # recovery hold keeps the repaired packet until dequeue can resume.
    dut_if.drive_dispatch_bypass(1, producer_tags[0])
    dut_if.drive_dispatch_bypass(2, producer_tags[1])
    dut_if.set_fu_ready(rs_type, True)

    # E1: store the aligned repair response before allowing dequeue.
    await Timer(1, unit="ps")
    assert int(repair_block.value), (
        f"{RS_NAMES[rs_type]}: E1 did not block the aligned repair response"
    )
    assert not int(dequeue.value), (
        f"{RS_NAMES[rs_type]}: E1 packet bypassed the repair register"
    )
    assert not dut_if.rs_issue_valid_for(rs_type)
    await dut_if.step()
    dut_if.clear_dispatch_bypasses()

    await Timer(1, unit="ps")
    assert int(pending_valid.value), (
        f"{RS_NAMES[rs_type]}: repaired packet disappeared before E2"
    )
    assert not int(repair_capture.value), (
        f"{RS_NAMES[rs_type]}: repair phase lasted longer than one cycle"
    )
    assert not int(repair_block.value), (
        f"{RS_NAMES[rs_type]}: repair-window block remained set after E1"
    )

    if hold_response:
        assert not int(dequeue.value), (
            f"{RS_NAMES[rs_type]}: recovery hold did not retain repaired packet"
        )
        dut_if.dut.i_backend_recovery_hold.value = 0
        dut_if.dut.i_station_backend_recovery_hold.value = 0
        await Timer(1, unit="ps")

    assert int(dequeue.value), f"{RS_NAMES[rs_type]}: E2 dequeue not presented"
    assert not dut_if.rs_issue_valid_for(rs_type)

    # E2: the RS accepts only the registered, repaired payload.
    await dut_if.step()
    assert not int(pending_valid.value), (
        f"{RS_NAMES[rs_type]}: E2 did not drain the pending packet"
    )
    assert dut_if.rs_count_for(rs_type) == 1, (
        f"{RS_NAMES[rs_type]}: E2 packet was not accepted by the RS"
    )

    # The RS selector presents the newly accepted entry on its next phase.
    issue = await wait_for_rs_issue(dut_if, rs_type, max_cycles=3)
    assert issue["rob_tag"] == consumer_tag
    assert issue["src1_value"] == producer_values[0]
    assert issue["src2_value"] == producer_values[1]

    # Consume the issue before another packet targets this station, and let
    # the engine finish it.
    await dut_if.step()
    dut_if.set_fu_ready(rs_type, False)
    await drain_fp_engine(dut_if)


async def exercise_fp_initially_ready_pending_path(
    dut_if: TomasuloInterface,
    rs_type: int,
    op: int,
    values: tuple[int, int],
) -> None:
    """Show that an initially-ready FP packet does not take the repair hold."""
    pending_valid = dut_if.dut.fp_dispatch_pending_valid
    repair_capture = dut_if.dut.fp_pending_repair_capture_q
    repair_block = dut_if.dut.fp_repair_window_block
    dequeue = dut_if.dut.fp_dispatch_dequeue

    consumer_tag = await dut_if.dispatch(
        make_fp_req(pc=0x6880 + rs_type * 4, fd=16 + rs_type)
    )
    dut_if.drive_rs_dispatch(
        rs_type=rs_type,
        rob_tag=consumer_tag,
        op=op,
        src1_ready=True,
        src1_value=values[0],
        src2_ready=True,
        src2_value=values[1],
        src3_ready=True,
    )
    dut_if.set_fu_ready(rs_type, True)

    # E0 capture is followed directly by E1 dequeue: no valid repair query is
    # present and both operands were already ready.
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    await Timer(1, unit="ps")
    assert int(pending_valid.value)
    assert int(repair_capture.value)
    assert not int(repair_block.value)
    assert int(dequeue.value), (
        f"{RS_NAMES[rs_type]}: initially-ready packet gained a repair bubble"
    )

    await dut_if.step()
    assert not int(pending_valid.value)
    assert dut_if.rs_count_for(rs_type) == 1
    issue = await wait_for_rs_issue(dut_if, rs_type, max_cycles=3)
    assert issue["rob_tag"] == consumer_tag
    assert issue["src1_value"] == values[0]
    assert issue["src2_value"] == values[1]

    await dut_if.step()
    dut_if.set_fu_ready(rs_type, False)
    await drain_fp_engine(dut_if)


async def exercise_fp_done_repair_after_producer_commit(
    dut_if: TomasuloInterface,
    rs_type: int,
    op: int,
    producer_value: int,
) -> None:
    """Capture a done-repair response after its producer commits at E0."""
    repair_block = dut_if.dut.fp_repair_window_block
    pending_valid = dut_if.dut.fp_dispatch_pending_valid

    dut_if.set_commit_hold(True)
    producer_tag = await dut_if.dispatch(make_fp_req(pc=0x6900, fd=1))
    consumer_tag = await dut_if.dispatch(make_fp_req(pc=0x6904, fd=2))
    await mark_done_via_cdb(dut_if, producer_tag, producer_value)
    await wait_for_rob_done_value(dut_if, producer_tag, producer_value)

    dut_if.drive_rs_dispatch(
        rs_type=rs_type,
        rob_tag=consumer_tag,
        op=op,
        src1_ready=False,
        src1_tag=producer_tag,
        src2_ready=False,
        src2_tag=producer_tag,
        src3_ready=True,
    )
    dut_if.set_fu_ready(rs_type, True)

    # Retire the producer as E0 captures the consumer. E1 must read sticky
    # done/value state despite the cleared ROB valid bit.
    dut_if.set_commit_hold(False)
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    assert dut_if.rob_count == 1
    assert dut_if.head_tag == consumer_tag
    assert (int(dut_if.dut.o_rob_entry_done_vec.value) >> producer_tag) & 1

    dut_if.drive_dispatch_bypass(1, producer_tag)
    dut_if.drive_dispatch_bypass(2, producer_tag)
    await Timer(1, unit="ps")
    assert int(repair_block.value), (
        f"{RS_NAMES[rs_type]}: committed producer did not open E1 repair window"
    )

    await dut_if.step()
    dut_if.clear_dispatch_bypasses()
    await Timer(1, unit="ps")
    assert int(pending_valid.value)

    await dut_if.step()
    assert not int(pending_valid.value)
    assert dut_if.rs_count_for(rs_type) == 1
    issue = await wait_for_rs_issue(dut_if, rs_type, max_cycles=3)
    assert issue["rob_tag"] == consumer_tag
    assert issue["src1_value"] == producer_value
    assert issue["src2_value"] == producer_value


async def exercise_fp_late_same_tag_repair_is_ignored(
    dut_if: TomasuloInterface,
    rs_type: int,
    op: int,
    stale_value: int,
    live_value: int,
) -> None:
    """Reject an ABA-shaped same-tag repair after the E1 phase expires."""
    repair_capture = dut_if.dut.fp_pending_repair_capture_q
    repair_block = dut_if.dut.fp_repair_window_block

    dut_if.set_commit_hold(True)
    producer_tag = await dut_if.dispatch(make_fp_req(pc=0x6980, fd=3))
    consumer_tag = await dut_if.dispatch(make_fp_req(pc=0x6984, fd=4))
    await mark_done_via_cdb(dut_if, producer_tag, stale_value)

    dut_if.drive_rs_dispatch(
        rs_type=rs_type,
        rob_tag=consumer_tag,
        op=op,
        src1_ready=False,
        src1_tag=producer_tag,
        src2_ready=False,
        src2_tag=producer_tag,
        src3_ready=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # Hold the pending packet and provide no aligned E1 query, so the
    # one-shot phase expires with both sources still unresolved.
    dut_if.dut.i_backend_recovery_hold.value = 1
    dut_if.dut.i_station_backend_recovery_hold.value = 0xF
    await dut_if.step()
    assert not int(repair_capture.value)

    # A later query can reuse the same physical tag. Its sticky done/value
    # response must not repair a packet whose dispatch query has expired.
    dut_if.drive_dispatch_bypass(1, producer_tag)
    dut_if.drive_dispatch_bypass(2, producer_tag)
    await Timer(1, unit="ps")
    assert not int(repair_block.value)
    await dut_if.step()
    dut_if.clear_dispatch_bypasses()

    # The unresolved packet must remain blocked in the RS; accepting the
    # late repair would issue stale_value.
    dut_if.dut.i_backend_recovery_hold.value = 0
    dut_if.dut.i_station_backend_recovery_hold.value = 0
    dut_if.set_fu_ready(rs_type, True)
    await dut_if.step()
    assert not dut_if.rs_issue_valid_for(rs_type), (
        f"{RS_NAMES[rs_type]}: late same-tag repair escaped the E1 phase gate"
    )
    await dut_if.step()
    assert not dut_if.rs_issue_valid_for(rs_type), (
        f"{RS_NAMES[rs_type]}: stale repair woke the resident RS entry"
    )

    # A real live CDB completion remains able to wake both sources.
    dut_if.drive_cdb_broadcast(tag=producer_tag, value=live_value)
    await dut_if.step()
    dut_if.clear_cdb_broadcast()
    issue = await wait_for_rs_issue(dut_if, rs_type, max_cycles=4)
    assert issue["rob_tag"] == consumer_tag
    assert issue["src1_value"] == live_value
    assert issue["src2_value"] == live_value


async def present_store_via_mem_rs(
    dut_if: TomasuloInterface,
    tag: int,
    base_addr: int,
    store_data: int,
    imm: int = 0,
    op: int = OP_SW,
    mem_size: int = 2,
    max_cycles: int = 6,
) -> dict:
    """Dispatch a store and return while its MEM_RS issue pulse is live.

    ``base_addr`` is the base register's value as given: an integer address
    goes through ``ybase`` first when the store is to be authorised.
    """
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag,
        op=op,
        src1_ready=True,
        src1_value=base_addr,
        src2_ready=True,
        src2_value=store_data,
        src3_ready=True,
        imm=imm,
        use_imm=True,
        mem_needs_sq=True,
        mem_size=mem_size,
        mem_signed=False,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    for _ in range(max_cycles):
        await Timer(1, unit="ps")
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"] and issue["rob_tag"] == tag:
            return dict(issue)
        await dut_if.step()

    raise TimeoutError("SW did not issue from MEM_RS")


async def issue_sw_via_mem_rs(
    dut_if: TomasuloInterface,
    tag: int,
    base_addr: int,
    store_data: int,
    imm: int = 0,
    max_cycles: int = 6,
) -> dict:
    """Dispatch an SW at an authorised integer base and consume its issue pulse."""
    issue = await present_store_via_mem_rs(
        dut_if,
        tag=tag,
        base_addr=ybase(base_addr),
        store_data=store_data,
        imm=imm,
        max_cycles=max_cycles,
    )
    await dut_if.step()
    return issue


async def wait_for_commit_pair(
    dut_if: TomasuloInterface, max_cycles: int = 10
) -> tuple[dict, dict, bool]:
    """Wait for a commit cycle and return slot-1 plus slot-2 observations."""
    for _ in range(max_cycles):
        await RisingEdge(dut_if.clock)
        commit_1 = dut_if.read_commit()
        commit_2 = dut_if.read_commit_2()
        commit_2_valid_raw = dut_if.commit_2_valid_raw
        if commit_1["valid"] or commit_2["valid"]:
            await FallingEdge(dut_if.clock)
            return commit_1, commit_2, commit_2_valid_raw
        await FallingEdge(dut_if.clock)
    raise TimeoutError("No commit observed within timeout")


# =============================================================================
# Store PMA, ROB, and RAT Tests
# =============================================================================


@cocotb.test()
async def test_store_page_carry_pma_and_alignment_exact(dut: Any) -> None:
    """Check store PMA and alignment at signed-offset page boundaries.

    The low-12-bit sum selects a page carry or borrow. PMA changes only at
    legal interval boundaries. Check both directions, XLEN wrap, and
    no-cross cases where the immediate sign alone must not change the page.
    """
    cocotb.log.info("=== Test: Store Page-Carry PMA and Alignment Exactness ===")
    dut_if, _model = await setup_test(dut)

    def pma_store_ok(addr: int) -> bool:
        """Return whether the physical address lies in a writable region."""
        addr &= MASK_XLEN
        return (
            addr < 0x0004_0000
            or 0x4000_0000 <= addr < 0x4003_1000
            or 0x4400_0000 <= addr < 0x4440_0000
            or 0x4800_0000 <= addr < 0x4820_0000
            or 0x8000_0000 <= addr < DDR_LIMIT
        )

    page_max = (1 << (XLEN - 12)) - 1
    page_cases = [
        # Positive low-offset carry: predecessor of each PMA interval edge.
        ("inc-wrap-enters-bram", page_max, 0xFFF, 1, True),
        ("inc-exits-bram", 0x3F, 0xFFF, 1, False),
        ("inc-enters-device", 0x3FFFF, 0xFFF, 1, True),
        ("inc-exits-ddr", (DDR_LIMIT >> 12) - 1, 0xFFF, 1, False),
        # Negative low-offset borrow: each PMA edge viewed in reverse.
        ("dec-wrap-exits-bram", 0, 0, -1, False),
        ("dec-enters-bram", 0x40, 0, -1, True),
        ("dec-exits-device", 0x40000, 0, -1, False),
        ("dec-enters-ddr", DDR_LIMIT >> 12, 0, -1, True),
        ("inc-exits-mmio", 0x40030, 0xFFF, 1, False),
        ("dec-enters-mmio", 0x40031, 0, -1, True),
        ("inc-enters-aplic", 0x43FFF, 0xFFF, 1, True),
        ("dec-exits-aplic", 0x44000, 0, -1, False),
        ("inc-exits-aplic", 0x443FF, 0xFFF, 1, False),
        ("dec-enters-aplic", 0x44400, 0, -1, True),
        ("inc-enters-imsic", 0x47FFF, 0xFFF, 1, True),
        ("dec-exits-imsic", 0x48000, 0, -1, False),
        ("inc-exits-imsic", 0x481FF, 0xFFF, 1, False),
        ("dec-enters-imsic", 0x48200, 0, -1, True),
        ("inc-enters-ddr", 0x7FFFF, 0xFFF, 1, True),
        ("dec-exits-ddr", 0x80000, 0, -1, False),
        # Sign controls with no page movement: carry/borrow gating is required.
        ("positive-no-carry", 0x3F, 0, 1, True),
        ("negative-no-borrow", 0x40000, 1, -1, True),
    ]

    for tag, (name, page, low, imm, expected_ok) in enumerate(page_cases):
        await dut_if.reset_dut()
        dut_if.set_fu_ready(RS_MEM, True)
        dut.i_trap_misaligned_accesses.value = 0
        base = ((page << 12) | low) & MASK_XLEN
        effective = (base + imm) & MASK_XLEN
        assert pma_store_ok(effective) == expected_ok, f"bad test vector {name}"

        issue = await present_store_via_mem_rs(
            dut_if,
            tag=tag,
            base_addr=ybase(base),
            store_data=0xA5A5_0000 | tag,
            imm=imm,
        )
        assert issue["src1_value"] == ybase(base), name
        assert issue["imm"] == (imm & MASK_XLEN), name
        assert int(dut.sq_effective_addr.value) == effective, name
        assert bool(dut.store_addr_pma_ok.value) == expected_ok, name
        assert bool(dut.store_pma_issue.value) != expected_ok, name
        assert bool(dut.store_misalign_issue.value) != expected_ok, name
        assert bool(dut.store_issue_fire.value) == expected_ok, name

    # The same low sum supplies alignment. Exercise every implemented size and
    # both carry directions; the wrapper's simulation-only full-address
    # reference checks the optimized bits on every live issue.
    alignment_cases = [
        ("half-odd", OP_SH, 1, 0x1000, 1, True),
        ("word-bit1", OP_SW, 2, 0x1000, 2, True),
        ("double-bit2", OP_SD, 3, 0x1000, 4, True),
        ("positive-carry-aligns", OP_SD, 3, 0x0FFF, 1, False),
        ("negative-borrow-aligns", OP_SD, 3, 0x1000, -0x800, False),
    ]
    for offset, (name, op, mem_size, base, imm, expected_misaligned) in enumerate(
        alignment_cases, start=len(page_cases)
    ):
        await dut_if.reset_dut()
        dut_if.set_fu_ready(RS_MEM, True)
        dut.i_trap_misaligned_accesses.value = 1
        effective = (base + imm) & MASK_XLEN
        assert pma_store_ok(effective), f"alignment case must remain in-map: {name}"

        await present_store_via_mem_rs(
            dut_if,
            tag=offset,
            base_addr=ybase(base),
            store_data=0x5A5A_0000 | offset,
            imm=imm,
            op=op,
            mem_size=mem_size,
        )
        assert bool(dut.store_addr_misaligned.value) == expected_misaligned, name
        assert bool(dut.store_misalign_issue.value) == expected_misaligned, name
        assert bool(dut.store_issue_fire.value) != expected_misaligned, name

    # A word store that crosses out of BRAM is both out-of-map and misaligned;
    # PMA must still select store-access-fault (7) and preserve the full mtval.
    await dut_if.reset_dut()
    dut_if.set_fu_ready(RS_MEM, True)
    dut.i_trap_misaligned_accesses.value = 1
    priority_tag = 23
    priority_base = 0x0003_FFFF
    priority_imm = 2
    priority_addr = priority_base + priority_imm
    await present_store_via_mem_rs(
        dut_if,
        tag=priority_tag,
        base_addr=ybase(priority_base),
        store_data=0xDEAD_BEEF,
        imm=priority_imm,
    )
    assert bool(dut.store_pma_issue.value)
    assert bool(dut.store_addr_misaligned.value)
    await dut_if.step()
    cdb = dut_if.read_cdb_output()
    if not cdb.valid:
        cdb = await wait_for_cdb(dut_if)
    assert cdb.tag == priority_tag
    assert cdb.exception
    assert cdb.exc_cause == 7, "PMA access fault must outrank store misalignment"
    assert cdb.value == priority_addr

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_sc_to_device_quadrant_faults_at_issue(dut: Any) -> None:
    """An SC to the device quadrant takes a store access fault at issue.

    The device windows take plain stores but no atomics, so an SC there
    faults (cause 7, its address as the trap value) where an SW to the same
    address issues normally; an SC to cached DDR does not fault.
    """
    cocotb.log.info("=== Test: SC to the Device Quadrant Faults at Issue ===")
    dut_if, _model = await setup_test(dut)
    cases = [
        ("sw-mmio-window", OP_SW, 0x4000_101C, False),
        ("sc-mmio-window", OP_SC_W, 0x4000_101C, True),
        ("sc-aplic-window", OP_SC_W, 0x4400_0004, True),
        ("sc-unserved-device", OP_SC_W, 0x4011_8000, True),
        ("sc-ddr", OP_SC_W, 0x8000_0100, False),
    ]
    for tag, (name, op, addr, expected_fault) in enumerate(cases):
        await dut_if.reset_dut()
        dut_if.set_fu_ready(RS_MEM, True)
        dut.i_trap_misaligned_accesses.value = 1
        await present_store_via_mem_rs(
            dut_if, tag=tag, base_addr=ybase(addr), store_data=0x5A, op=op
        )
        assert bool(dut.store_pma_issue.value) == expected_fault, name
        assert bool(dut.store_misalign_issue.value) == expected_fault, name
        assert bool(dut.store_issue_fire.value) == (op == OP_SW), name
        if expected_fault:
            await dut_if.step()
            cdb = dut_if.read_cdb_output()
            if not cdb.valid:
                cdb = await wait_for_cdb(dut_if)
            assert cdb.tag == tag and cdb.exception, name
            assert cdb.exc_cause == 7, name
            assert cdb.value == addr, name

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_dispatch_and_commit_clears_rat(dut: Any) -> None:
    """Commit bus wire: dispatch INT instr -> CDB write -> commit -> RAT cleared."""
    cocotb.log.info("=== Test: Dispatch and Commit Clears RAT ===")
    dut_if, model = await setup_test(dut)

    req = make_int_req(pc=0x1000, rd=5)
    tag = await dut_if.dispatch(req)
    model.dispatch(req)

    dut_if.set_int_src1(5, 0xAAAA)
    await RisingEdge(dut_if.clock)
    result = dut_if.read_int_src1()
    assert result.renamed and result.tag == tag

    await FallingEdge(dut_if.clock)
    dut_if.drive_cdb_write(CDBWrite(tag=tag, value=0xDEADBEEF))
    model.cdb_write(CDBWrite(tag=tag, value=0xDEADBEEF))
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    commit = await wait_for_commit(dut_if)
    model.try_commit()
    assert commit["valid"] and commit["tag"] == tag

    dut_if.set_int_src1(5, 0xBBBB)
    await RisingEdge(dut_if.clock)
    result = dut_if.read_int_src1()
    expected = model.lookup_int(5, 0xBBBB)
    check_rat_lookup(result, expected, "x5 after commit")
    assert not result.renamed

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_waw_commit_preserves_newer_rename(dut: Any) -> None:
    """Tag-match guard: dispatch A(x5,T0), dispatch B(x5,T1), commit A -> RAT still T1."""
    cocotb.log.info("=== Test: WAW Commit Preserves Newer Rename ===")
    dut_if, model = await setup_test(dut)

    req_a = make_int_req(pc=0x1000, rd=5)
    tag_a = await dut_if.dispatch(req_a)
    model.dispatch(req_a)
    req_b = make_int_req(pc=0x1004, rd=5)
    tag_b = await dut_if.dispatch(req_b)
    model.dispatch(req_b)

    await FallingEdge(dut_if.clock)
    dut_if.drive_cdb_write(CDBWrite(tag=tag_a, value=0x1111))
    model.cdb_write(CDBWrite(tag=tag_a, value=0x1111))
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await wait_for_commit(dut_if)
    model.try_commit()

    dut_if.set_int_src1(5, 0)
    await RisingEdge(dut_if.clock)
    result = dut_if.read_int_src1()
    expected = model.lookup_int(5, 0)
    check_rat_lookup(result, expected, "x5 after A commits")
    assert result.renamed and result.tag == tag_b

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_rename_and_commit_same_cycle_priority(dut: Any) -> None:
    """Rename > commit on same register in same cycle."""
    cocotb.log.info("=== Test: Rename and Commit Same Cycle Priority ===")
    dut_if, model = await setup_test(dut)

    req_a = make_int_req(pc=0x1000, rd=5)
    tag_a = await dut_if.dispatch(req_a)
    model.dispatch(req_a)

    await FallingEdge(dut_if.clock)
    dut_if.drive_cdb_write(CDBWrite(tag=tag_a, value=0x1111))
    model.cdb_write(CDBWrite(tag=tag_a, value=0x1111))
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    req_b = make_int_req(pc=0x1004, rd=5)
    dut_if.drive_alloc_request(req_b)
    _, tag_b, _ = dut_if.read_alloc_response()
    dut_if.drive_rat_rename(0, 5, tag_b)
    model.dispatch(req_b)
    await RisingEdge(dut_if.clock)
    model.try_commit()
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()
    dut_if.clear_rat_rename()

    dut_if.set_int_src1(5, 0)
    await RisingEdge(dut_if.clock)
    result = dut_if.read_int_src1()
    expected = model.lookup_int(5, 0)
    check_rat_lookup(result, expected, "x5 after same-cycle rename+commit")
    assert result.renamed and result.tag == tag_b

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_branch_checkpoint_save_and_correct_commit(dut: Any) -> None:
    """Full checkpoint lifecycle: save -> correct prediction -> commit frees checkpoint."""
    cocotb.log.info("=== Test: Branch Checkpoint Save and Correct Commit ===")
    dut_if, model = await setup_test(dut)

    req = make_branch_req(pc=0x1000, predicted_taken=True, predicted_target=0x2000)
    tag = await dut_if.dispatch(req, checkpoint_save=True)
    model.dispatch(req, checkpoint_save=True)

    await FallingEdge(dut_if.clock)
    update = BranchUpdate(tag=tag, taken=True, target=0x2000, mispredicted=False)
    dut_if.drive_branch_update(update)
    model.branch_update(update)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_branch_update()

    commit = await wait_for_commit(dut_if)
    model.try_commit()
    assert commit["valid"] and commit["has_checkpoint"] and not commit["misprediction"]

    cp_id = commit["checkpoint_id"]
    await FallingEdge(dut_if.clock)
    dut_if.drive_checkpoint_free(cp_id)
    model.rat.checkpoint_free(cp_id)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_checkpoint_free()

    assert dut_if.checkpoint_available

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
@cocotb.parametrize(start=[0, 30])
async def test_restore_live_producers_and_jump_link(dut: Any, start: int) -> None:
    """Restore an older f0 and the jump link, dropping a retired x5."""
    b, model = await setup_test(dut)
    b.set_commit_hold()

    async def allocate(req: AllocationRequest, checkpoint: bool = False) -> int:
        tag = await b.dispatch(req, checkpoint_save=checkpoint)
        assert model.dispatch(req, checkpoint_save=checkpoint) == tag
        return tag

    async def retire(tag: int) -> None:
        value = 0x8000 + tag
        await mark_done_via_cdb(b, tag, value)
        model.cdb_write(CDBWrite(tag, value))
        await wait_for_rob_done_value(b, tag, value)
        b.set_commit_hold(False)
        commit = await wait_for_commit(b)
        expected = model.try_commit()
        assert expected and commit["tag"] == expected["tag"] == tag
        b.set_commit_hold()

    for i in range(start):
        await retire(await allocate(make_int_req(pc=0x1000 + 4 * i, rd=8)))

    stale = await allocate(make_int_req(pc=0x2000, rd=5))
    older = await allocate(make_fp_req(pc=0x2004, fd=0))
    cp_id = b.checkpoint_alloc_id
    jalr = make_branch_req(pc=0x2008, rd=1, predicted_target=0x3000)
    jalr.is_jalr = True
    jump = await allocate(jalr, checkpoint=True)
    assert (stale, older, jump) == (start, start + 1, (start + 2) % 32)
    await allocate(make_int_req(pc=0x3000, rd=5))
    await allocate(make_fp_req(pc=0x3004, fd=0))
    wrong_link = await allocate(make_int_req(pc=0x3008, rd=1))
    b.set_int_src2(1, 0)
    await Timer(1, unit="ps")
    assert b.read_int_src2().renamed and b.read_int_src2().tag == wrong_link
    await retire(stale)
    assert b.head_tag == model.rob.head_idx == older

    # The checkpoint restore precedes the backend cut by one cycle.
    update = BranchUpdate(jump, True, 0x4000, mispredicted=True)
    b.drive_branch_update(update)
    model.branch_update(update)
    await b.step()
    b.clear_branch_update()
    dut.i_early_recovery_en.value = 1
    dut.i_early_recovery_tag.value = jump
    b.drive_checkpoint_restore(cp_id)
    await b.step()
    dut.i_early_recovery_en.value = 0
    b.clear_checkpoint_restore()
    b.drive_flush_en(jump)
    await b.step()
    b.clear_flush_en()
    model.misprediction_recovery(cp_id, jump)
    assert b.rob_count == model.rob.count == 2

    b.set_int_src1(5, 0x8000 + stale)
    b.set_int_src2(1, 0)
    b.set_fp_src1(0, 0)
    await Timer(1, unit="ps")
    reg, link, fp = b.read_int_src1(), b.read_int_src2(), b.read_fp_src1()
    assert not reg.renamed and reg.value == 0x8000 + stale
    assert link.renamed and link.tag == jump and fp.renamed and fp.tag == older
    check_rat_lookup(reg, model.lookup_int(5, 0x8000 + stale), "retired x5")
    check_rat_lookup(link, model.lookup_int(1, 0), "live jump link")
    check_rat_lookup(fp, model.lookup_fp(0, 0), "older f0")


@cocotb.test()
async def test_branch_misprediction_recovery(dut: Any) -> None:
    """Dispatch, checkpoint, post-branch renames, misprediction -> recover."""
    cocotb.log.info("=== Test: Branch Misprediction Recovery ===")
    dut_if, model = await setup_test(dut)

    req_pre = make_int_req(pc=0x1000, rd=5)
    tag_pre = await dut_if.dispatch(req_pre)
    model.dispatch(req_pre)

    req_br = make_branch_req(pc=0x1004, predicted_taken=True, predicted_target=0x3000)
    cp_id = dut_if.checkpoint_alloc_id
    tag_br = await dut_if.dispatch(req_br, checkpoint_save=True)
    model.dispatch(req_br, checkpoint_save=True)

    req_post = make_int_req(pc=0x3000, rd=5)
    await dut_if.dispatch(req_post)
    model.dispatch(req_post)

    await FallingEdge(dut_if.clock)
    update = BranchUpdate(tag=tag_br, taken=False, target=0x1008, mispredicted=True)
    dut_if.drive_branch_update(update)
    model.branch_update(update)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_branch_update()

    dut_if.drive_flush_en(tag_br)
    dut_if.drive_checkpoint_restore(cp_id)
    model.misprediction_recovery(cp_id, tag_br)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_flush_en()
    dut_if.clear_checkpoint_restore()

    assert dut_if.rob_count == 2

    dut_if.set_int_src1(5, 0)
    await RisingEdge(dut_if.clock)
    result = dut_if.read_int_src1()
    expected = model.lookup_int(5, 0)
    check_rat_lookup(result, expected, "x5 after recovery")
    assert result.renamed and result.tag == tag_pre

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_multiple_branches_checkpoint_exhaustion(dut: Any) -> None:
    """All branch checkpoints can be exhausted and then recycled."""
    cocotb.log.info("=== Test: Checkpoint Exhaustion ===")
    dut_if, model = await setup_test(dut)

    for i in range(NUM_CHECKPOINTS):
        req = make_branch_req(
            pc=0x1000 + i * 4, predicted_taken=True, predicted_target=0x2000 + i * 0x100
        )
        await dut_if.dispatch(req, checkpoint_save=True)
        model.dispatch(req, checkpoint_save=True)

    assert not dut_if.checkpoint_available

    await FallingEdge(dut_if.clock)
    dut_if.drive_checkpoint_free(0)
    model.rat.checkpoint_free(0)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_checkpoint_free()
    assert dut_if.checkpoint_available

    cocotb.log.info("=== Test Passed ===")  # type: ignore[unreachable]


@cocotb.test()
async def test_full_flush_clears_all(dut: Any) -> None:
    """flush_all clears ROB + RAT + RS."""
    cocotb.log.info("=== Test: Full Flush Clears All ===")
    dut_if, model = await setup_test(dut)

    req = make_int_req(pc=0x1000, rd=5)
    tag = await dut_if.dispatch(req)
    model.dispatch(req)

    dut_if.drive_rs_dispatch(
        rob_tag=tag, op=0, src1_ready=False, src1_tag=10, src3_ready=True
    )
    model.rs_dispatch(rob_tag=tag, op=0, src1_ready=False, src1_tag=10, src3_ready=True)
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    assert not dut_if.rs_empty
    assert not dut_if.rob_empty

    dut_if.drive_flush_all()
    model.flush_all()
    await dut_if.step()
    dut_if.clear_flush_all()

    assert dut_if.rob_empty
    assert dut_if.rs_empty  # type: ignore[unreachable]
    dut_if.set_int_src1(5, 0)
    await RisingEdge(dut_if.clock)
    assert not dut_if.read_int_src1().renamed

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_dispatch_commit_clears_fp_rat(dut: Any) -> None:
    """FP dest_rf=1 propagates through the commit bus."""
    cocotb.log.info("=== Test: FP Dispatch/Commit Clears FP RAT ===")
    dut_if, model = await setup_test(dut)

    req = make_fp_req(pc=0x2000, fd=3)
    tag = await dut_if.dispatch(req)
    model.dispatch(req)

    dut_if.set_fp_src1(3, 0)
    await RisingEdge(dut_if.clock)
    assert dut_if.read_fp_src1().renamed

    await FallingEdge(dut_if.clock)
    dut_if.drive_cdb_write(CDBWrite(tag=tag, value=0x4000000000000000))
    model.cdb_write(CDBWrite(tag=tag, value=0x4000000000000000))
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    commit = await wait_for_commit(dut_if)
    model.try_commit()
    assert commit["dest_rf"] == 1

    dut_if.set_fp_src1(3, 0)
    await RisingEdge(dut_if.clock)
    assert not dut_if.read_fp_src1().renamed

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_store_commit_no_rat_effect(dut: Any) -> None:
    """dest_valid=0 prevents RAT modification for stores."""
    cocotb.log.info("=== Test: Store Commit No RAT Effect ===")
    dut_if, model = await setup_test(dut)

    req_alu = make_int_req(pc=0x1000, rd=5)
    tag_alu = await dut_if.dispatch(req_alu)
    model.dispatch(req_alu)

    req_st = make_store_req(pc=0x1004)
    tag_st = await dut_if.dispatch(req_st)
    model.dispatch(req_st)

    await FallingEdge(dut_if.clock)
    dut_if.drive_cdb_write(CDBWrite(tag=tag_alu, value=0x1234))
    model.cdb_write(CDBWrite(tag=tag_alu, value=0x1234))
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.drive_cdb_write(CDBWrite(tag=tag_st, value=0))
    model.cdb_write(CDBWrite(tag=tag_st, value=0))
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    for _ in range(20):
        await RisingEdge(dut_if.clock)
        if dut_if.rob_empty:
            break
    await FallingEdge(dut_if.clock)

    while model.rob.can_commit():
        model.try_commit()

    assert dut_if.rob_empty

    dut_if.set_int_src1(5, 0x9999)
    await RisingEdge(dut_if.clock)
    result = dut_if.read_int_src1()
    expected = model.lookup_int(5, 0x9999)
    check_rat_lookup(result, expected, "x5 after store commit")
    assert not result.renamed

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_x0_destination_invariant(dut: Any) -> None:
    """x0 remains hardwired zero."""
    cocotb.log.info("=== Test: x0 Destination Invariant ===")
    dut_if, model = await setup_test(dut)

    req = AllocationRequest(pc=0x1000, dest_rf=0, dest_reg=0, dest_valid=False)
    await dut_if.dispatch(req)
    model.dispatch(req)

    dut_if.set_int_src1(0, 0xFFFFFFFF)
    await RisingEdge(dut_if.clock)
    result = dut_if.read_int_src1()
    assert not result.renamed and result.value == 0

    cocotb.log.info("=== Test Passed ===")


# =============================================================================
# Slot-2 Wrapper Integration Tests
# =============================================================================


@cocotb.test()
async def test_slot2_dual_alloc_rename_and_lookup(dut: Any) -> None:
    """Wrapper drives ROB slot 2, RAT slot-2 rename, and slot-2 lookups."""
    cocotb.log.info("=== Test: Slot-2 Dual Alloc Rename and Lookup ===")
    dut_if, _ = await setup_test(dut)

    tag_1, tag_2 = await drive_dual_alloc(
        dut_if,
        make_int_req(pc=0x4000, rd=5),
        make_fp_req(pc=0x4004, fd=8),
    )

    assert dut_if.rob_count == 2
    assert tag_2 == ((tag_1 + 1) & 0x1F)

    dut_if.set_int_src1_2(5, 0x1111_2222)
    dut_if.set_int_src2_2(0, 0x3333_4444)
    dut_if.set_fp_src1_2(8, 0xAAAA_BBBB_CCCC_DDDD)
    await RisingEdge(dut_if.clock)

    int_src = dut_if.read_int_src1_2()
    x0_src = dut_if.read_int_src2_2()
    fp_src = dut_if.read_fp_src1_2()

    assert int_src.renamed and int_src.tag == tag_1
    assert not x0_src.renamed and x0_src.value == 0
    assert fp_src.renamed and fp_src.tag == tag_2

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_slot2_rename_wins_same_register_through_wrapper(dut: Any) -> None:
    """Same-cycle wrapper RAT renames leave slot 2 as newest producer."""
    cocotb.log.info("=== Test: Slot-2 Rename Wins Same Register Through Wrapper ===")
    dut_if, _ = await setup_test(dut)

    _, tag_2 = await drive_dual_alloc(
        dut_if,
        make_int_req(pc=0x4100, rd=5),
        make_int_req(pc=0x4104, rd=5),
    )

    dut_if.set_int_src1(5, 0)
    dut_if.set_int_src1_2(5, 0)
    await RisingEdge(dut_if.clock)

    slot1_lookup = dut_if.read_int_src1()
    slot2_lookup = dut_if.read_int_src1_2()
    assert slot1_lookup.renamed and slot1_lookup.tag == tag_2
    assert slot2_lookup.renamed and slot2_lookup.tag == tag_2

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_slot1_branch_pair_recovery(dut: Any) -> None:
    """Early recovery removes the partner and exposes the prior live x5 mapping."""
    dut_if, _ = await setup_test(dut)
    older = await dut_if.dispatch(make_int_req(pc=0x4100, rd=5))
    cp_id = dut_if.checkpoint_alloc_id
    _, tag, _ = dut_if.read_alloc_response()
    dut_if.drive_checkpoint_save(
        cp_id, tag, ras_tos=2, ras_valid_count=3, ras_top=0x4004
    )
    dut_if.drive_rob_checkpoint(cp_id)
    branch, writer = await drive_dual_alloc(
        dut_if,
        make_branch_req(pc=0x4104, predicted_taken=False),
        make_int_req(pc=0x4108, rd=5),
    )
    dut_if.clear_checkpoint_save()
    dut_if.clear_rob_checkpoint()
    assert branch == tag
    dut_if.set_int_src1(5, 0)
    await Timer(1, unit="ps")
    before = dut_if.read_int_src1()
    assert before.renamed and before.tag == writer
    assert dut_if.rob_count == 3

    dut_if.drive_checkpoint_restore(cp_id)
    dut_if.drive_flush_en(branch)
    await dut_if.step()
    assert int(dut.o_ras_top.value) == 0x4004
    dut_if.clear_checkpoint_restore()
    dut_if.clear_flush_en()
    await Timer(1, unit="ps")
    assert dut_if.rob_count == 2
    restored = dut_if.read_int_src1()
    assert restored.renamed and restored.tag == older


@cocotb.test()
async def test_slot2_branch_checkpoint_overlay_through_wrapper(dut: Any) -> None:
    """A slot-2 branch checkpoint restores slot 1's rename and the branch's own.

    The live branch keeps its own destination (a call's link register, as
    after an early JALR recovery); the younger rename is dropped.
    """
    cocotb.log.info("=== Test: Slot-2 Branch Checkpoint Overlay Through Wrapper ===")
    dut_if, _ = await setup_test(dut)

    cp_id = dut_if.checkpoint_alloc_id
    tag_1, tag_branch = await drive_dual_alloc(
        dut_if,
        make_int_req(pc=0x4200, rd=5),
        make_branch_req(pc=0x4204, rd=6, predicted_taken=True, predicted_target=0x5000),
        slot2_checkpoint_id=cp_id,
        ras_tos=10,
        ras_valid_count=16,
        ras_top=0x4208,
    )
    dut_if.add_rob_entry_epoch_bits(1 << tag_1)

    dut_if.set_int_src1(5, 0)
    dut_if.set_int_src2(6, 0)
    await RisingEdge(dut_if.clock)
    assert dut_if.read_int_src1().renamed
    assert dut_if.read_int_src2().renamed

    await dut_if.dispatch(make_int_req(pc=0x5000, rd=7))

    dut_if.drive_flush_en(tag_branch)
    dut_if.drive_checkpoint_restore(cp_id)
    await dut_if.step()
    # The branch's saved RAS state reaches the wrapper's restore outputs.
    restored_ras = (
        int(dut.o_ras_tos.value),
        int(dut.o_ras_valid_count.value),
        int(dut.o_ras_top.value),
    )
    assert restored_ras == (10, 16, 0x4208), restored_ras
    dut_if.clear_flush_en()
    dut_if.clear_checkpoint_restore()

    assert dut_if.rob_count == 2

    dut_if.set_int_src1(5, 0)
    await RisingEdge(dut_if.clock)
    restored = dut_if.read_int_src1()
    assert restored.renamed and restored.tag == tag_1

    dut_if.set_int_src1(6, 0)
    await RisingEdge(dut_if.clock)
    own = dut_if.read_int_src1()
    assert own.renamed and own.tag == tag_branch

    dut_if.set_int_src1(7, 0)
    await RisingEdge(dut_if.clock)
    assert not dut_if.read_int_src1().renamed

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_widen_commit_slot2_clears_rat_through_wrapper(dut: Any) -> None:
    """Wrapper slot-2 commit observation and RAT clear are wired together."""
    cocotb.log.info("=== Test: Widen Commit Slot-2 Clears RAT Through Wrapper ===")
    dut_if, _ = await setup_test(dut)

    tag_1, tag_2 = await drive_dual_alloc(
        dut_if,
        make_int_req(pc=0x4300, rd=5),
        make_int_req(pc=0x4304, rd=6),
    )

    dut_if.set_commit_hold(True)
    await mark_done_via_cdb(dut_if, tag_2, 0x2222)
    await mark_done_via_cdb(dut_if, tag_1, 0x1111)
    dut_if.set_commit_hold(False)
    dut_if.set_widen_commit_ok(True)

    commit_1, commit_2, commit_2_valid_raw = await wait_for_commit_pair(dut_if)
    assert commit_1["valid"] and commit_1["tag"] == tag_1
    assert commit_1["value"] == 0x1111
    assert commit_2["valid"] and commit_2["tag"] == tag_2
    assert commit_2["value"] == 0x2222
    assert commit_2_valid_raw

    dut_if.set_int_src1(5, 0)
    dut_if.set_int_src1_2(6, 0)
    await RisingEdge(dut_if.clock)
    assert not dut_if.read_int_src1().renamed
    assert not dut_if.read_int_src1_2().renamed

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_slot2_store_raw_commit_blocks_sq_committed_empty(dut: Any) -> None:
    """A raw slot-2 store commit must immediately hold SQ committed_empty low."""
    cocotb.log.info("=== Test: Slot-2 Store Raw Commit Blocks SQ committed_empty ===")
    dut_if, _ = await setup_test(dut)

    dut_if.set_all_fu_ready(True)
    dut_if.set_commit_hold(True)

    tag_1, tag_2 = await drive_dual_alloc(
        dut_if,
        make_int_req(pc=0x4380, rd=11),
        make_store_req(pc=0x4384),
    )

    await mark_done_via_cdb(dut_if, tag_1, 0x5151)
    issue = await issue_sw_via_mem_rs(
        dut_if,
        tag=tag_2,
        base_addr=0x2400,
        store_data=0xA5A5_5A5A,
        imm=4,
    )
    assert issue["rob_tag"] == tag_2
    assert not dut_if.sq_empty, "Store should have an SQ entry before commit"
    assert dut_if.sq_committed_empty, "Uncommitted store should not block traps yet"

    dut_if.set_widen_commit_ok(True)
    dut_if.set_commit_hold(False)

    await Timer(1, unit="ps")
    commit_1 = dut_if.read_commit()
    commit_2 = dut_if.read_commit_2()
    commit_2_valid_raw = dut_if.commit_2_valid_raw
    commit_2_store_like_raw = dut_if.commit_2_store_like_raw

    await RisingEdge(dut_if.clock)
    await Timer(1, unit="ps")
    sq_committed_empty = bool(dut_if.sq_committed_empty)
    await FallingEdge(dut_if.clock)

    assert commit_1["valid"] and commit_1["tag"] == tag_1
    assert commit_2["valid"] and commit_2["tag"] == tag_2
    assert commit_2_valid_raw, "Slot-2 raw commit should be visible"
    assert commit_2_store_like_raw, "Slot-2 raw commit should be store-like"
    assert not sq_committed_empty, (
        "Slot-2 raw store commit must feed SQ's same-cycle committed_empty guard"
    )

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_widen_commit_ok_blocks_slot2_through_wrapper(dut: Any) -> None:
    """Wrapper forwards slot-2 widen-commit back-pressure to the ROB."""
    cocotb.log.info("=== Test: Widen Commit OK Blocks Slot-2 Through Wrapper ===")
    dut_if, _ = await setup_test(dut)

    tag_1, tag_2 = await drive_dual_alloc(
        dut_if,
        make_int_req(pc=0x4400, rd=9),
        make_int_req(pc=0x4404, rd=10),
    )

    dut_if.set_commit_hold(True)
    await mark_done_via_cdb(dut_if, tag_2, 0xBBBB)
    await mark_done_via_cdb(dut_if, tag_1, 0xAAAA)
    dut_if.set_commit_hold(False)
    dut_if.set_widen_commit_ok(False)

    commit_1, commit_2, commit_2_valid_raw = await wait_for_commit_pair(dut_if)
    assert commit_1["valid"] and commit_1["tag"] == tag_1
    assert not commit_2["valid"]
    assert not commit_2_valid_raw
    assert dut_if.rob_count == 1
    assert dut_if.head_tag == tag_2

    dut_if.set_widen_commit_ok(True)
    commit_next, commit_2_next, _ = await wait_for_commit_pair(dut_if)
    assert commit_next["valid"] and commit_next["tag"] == tag_2
    assert commit_next["value"] == 0xBBBB
    assert not commit_2_next["valid"]

    dut_if.set_int_src1(9, 0)
    dut_if.set_int_src2(10, 0)
    await RisingEdge(dut_if.clock)
    assert not dut_if.read_int_src1().renamed
    assert not dut_if.read_int_src2().renamed

    cocotb.log.info("=== Test Passed ===")


# =============================================================================
# RS Integration Tests
# =============================================================================


@cocotb.test()
async def test_dispatch_through_rob_rat_rs(dut: Any) -> None:
    """Dispatch allocates ROB tag, renames in RAT, dispatches to RS."""
    cocotb.log.info("=== Test: Dispatch Through ROB+RAT+RS ===")
    dut_if, model = await setup_test(dut)

    req = make_int_req(pc=0x1000, rd=5)
    tag = await dut_if.dispatch(req)
    model.dispatch(req)

    dut_if.drive_rs_dispatch(
        rob_tag=tag,
        op=0,
        src1_ready=True,
        src1_value=0x1111,
        src2_ready=False,
        src2_tag=10,
        src3_ready=True,
    )
    model.rs_dispatch(
        rob_tag=tag,
        op=0,
        src1_ready=True,
        src1_value=0x1111,
        src2_ready=False,
        src2_tag=10,
        src3_ready=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    assert dut_if.rs_count == 1
    assert dut_if.rob_count == 1

    dut_if.set_rs_fu_ready(True)
    assert not dut_if.rs_issue_valid

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_cdb_wakes_rs_and_completes_rob(dut: Any) -> None:
    """Single CDB broadcast simultaneously wakes RS and marks ROB done."""
    cocotb.log.info("=== Test: CDB Wakes RS and Completes ROB ===")
    dut_if, model = await setup_test(dut)

    req = make_int_req(pc=0x1000, rd=5)
    tag = await dut_if.dispatch(req)
    model.dispatch(req)

    # RS entry: src1 waits on the entry's own ROB tag, so the single
    # broadcast below exercises the wakeup and the ROB-done paths at once.
    dut_if.drive_rs_dispatch(
        rob_tag=tag,
        op=0,
        src1_ready=False,
        src1_tag=tag,
        src2_ready=True,
        src2_value=0x2222,
        src3_ready=True,
    )
    model.rs_dispatch(
        rob_tag=tag,
        op=0,
        src1_ready=False,
        src1_tag=tag,
        src2_ready=True,
        src2_value=0x2222,
        src3_ready=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    dut_if.set_commit_hold(True)

    # CDB broadcast: wakes RS src1 and marks the ROB entry done.
    dut_if.drive_cdb(tag=tag, value=0xCAFE)
    model.cdb_write_and_snoop(tag=tag, value=0xCAFE)
    await dut_if.step()
    dut_if.clear_cdb()

    # Registered CDB can wake and issue in the same downstream cycle.
    dut_if.set_rs_fu_ready(True)
    issue_seen = None
    head_done_seen = False
    for _ in range(5):
        await Timer(1, unit="ps")
        head_done_seen |= dut_if.head_done
        issue = dut_if.read_rs_issue()
        if issue["valid"]:
            issue_seen = issue
        if head_done_seen and issue_seen is not None:
            break
        await dut_if.step()

    assert head_done_seen, "ROB head should be done after CDB"
    assert issue_seen is not None, "RS should issue after CDB wakeup"
    issue = issue_seen
    assert issue["valid"], "RS should issue after CDB wakeup"
    assert issue["rob_tag"] == tag

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_full_pipeline_cycle(dut: Any) -> None:
    """Dispatch -> RS wakeup via CDB -> RS issue -> CDB result -> commit."""
    cocotb.log.info("=== Test: Full Pipeline Cycle ===")
    dut_if, model = await setup_test(dut)

    # 0. Allocate producer entry whose result the consumer will wait on
    producer_req = make_store_req(pc=0x0F00)
    producer_tag = await dut_if.dispatch(producer_req)
    model.dispatch(producer_req)

    # 1. Dispatch consumer instruction to ROB + RAT + RS
    req = make_int_req(pc=0x1000, rd=7)
    tag = await dut_if.dispatch(req)
    model.dispatch(req)

    # RS dispatch: src1 not ready (waiting on producer)
    dut_if.drive_rs_dispatch(
        rob_tag=tag,
        op=0,
        src1_ready=False,
        src1_tag=producer_tag,
        src2_ready=True,
        src2_value=0x42,
        src3_ready=True,
    )
    model.rs_dispatch(
        rob_tag=tag,
        op=0,
        src1_ready=False,
        src1_tag=producer_tag,
        src2_ready=True,
        src2_value=0x42,
        src3_ready=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # 2. CDB from producer wakes RS src1 (also marks producer done in ROB)
    dut_if.drive_cdb_broadcast(tag=producer_tag, value=0xAAAA)
    model.cdb_snoop(tag=producer_tag, value=0xAAAA)
    await dut_if.step()
    dut_if.clear_cdb_broadcast()

    # 2.5 Commit producer (ROB head, in-order commit)
    commit_prod = await wait_for_commit(dut_if)
    model.try_commit()
    assert commit_prod["valid"] and commit_prod["tag"] == producer_tag

    # 3. RS issues
    dut_if.set_rs_fu_ready(True)
    await dut_if.step()  # issue_fire loads stage2 register
    await Timer(1, unit="ps")  # Let combinational logic settle
    issue = dut_if.read_rs_issue()
    assert issue["valid"], "RS should issue"
    assert issue["rob_tag"] == tag
    model_issue = model.rs_try_issue(fu_ready=True)
    assert model_issue is not None

    await dut_if.step()
    assert dut_if.rs_empty, "RS should be empty after issue"

    # 4. ALU pipeline auto-completed: ADD(0xAAAA, 0x42) -> CDB -> ROB done
    alu_result = (0xAAAA + 0x42) & 0xFFFFFFFF
    model.cdb_write(CDBWrite(tag=tag, value=alu_result))

    # 5. ROB commits -> RAT clears
    commit = await wait_for_commit(dut_if)
    model.try_commit()
    assert commit["valid"] and commit["tag"] == tag

    dut_if.set_int_src1(7, 0)
    await RisingEdge(dut_if.clock)
    result = dut_if.read_int_src1()
    expected = model.lookup_int(7, 0)
    check_rat_lookup(result, expected, "x7 after full pipeline")
    assert not result.renamed, "x7 should be cleared after commit"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_flush_coherence_across_modules(dut: Any) -> None:
    """Partial flush invalidates RS and ROB entries, restores RAT checkpoint."""
    cocotb.log.info("=== Test: Flush Coherence Across Modules ===")
    dut_if, model = await setup_test(dut)

    # Pre-branch instruction
    req_pre = make_int_req(pc=0x1000, rd=5)
    tag_pre = await dut_if.dispatch(req_pre)
    model.dispatch(req_pre)

    # Branch with checkpoint
    req_br = make_branch_req(pc=0x1004, predicted_taken=True, predicted_target=0x3000)
    cp_id = dut_if.checkpoint_alloc_id
    tag_br = await dut_if.dispatch(req_br, checkpoint_save=True)
    model.dispatch(req_br, checkpoint_save=True)

    # Post-branch instruction dispatched to RS too
    req_post = make_int_req(pc=0x3000, rd=5)
    tag_post = await dut_if.dispatch(req_post)
    model.dispatch(req_post)

    # RS dispatch for post-branch instruction
    dut_if.drive_rs_dispatch(
        rob_tag=tag_post,
        op=0,
        src1_ready=True,
        src1_value=0x1,
        src2_ready=True,
        src2_value=0x2,
        src3_ready=True,
    )
    model.rs_dispatch(
        rob_tag=tag_post,
        op=0,
        src1_ready=True,
        src1_value=0x1,
        src2_ready=True,
        src2_value=0x2,
        src3_ready=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    assert dut_if.rs_count == 1

    # Branch mispredicts
    update = BranchUpdate(tag=tag_br, taken=False, target=0x1008, mispredicted=True)
    dut_if.drive_branch_update(update)
    model.branch_update(update)
    await dut_if.step()
    dut_if.clear_branch_update()

    # Partial flush + checkpoint restore
    dut_if.drive_flush_en(tag_br)
    dut_if.drive_checkpoint_restore(cp_id)
    model.misprediction_recovery(cp_id, tag_br)
    await dut_if.step()
    dut_if.clear_flush_en()
    dut_if.clear_checkpoint_restore()

    assert dut_if.rs_empty, "RS should be empty after partial flush"
    assert dut_if.rob_count == 2
    dut_if.set_int_src1(5, 0)
    await RisingEdge(dut_if.clock)
    result = dut_if.read_int_src1()
    expected = model.lookup_int(5, 0)
    check_rat_lookup(result, expected, "x5 after flush")
    assert result.renamed and result.tag == tag_pre

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_rs_full_stalls_dispatch(dut: Any) -> None:
    """RS full signal prevents further dispatch."""
    cocotb.log.info("=== Test: RS Full Stalls Dispatch ===")
    dut_if, model = await setup_test(dut)

    # Fill INT_RS to its configured depth.
    for i in range(RS_DEPTHS[RS_INT]):
        dut_if.drive_rs_dispatch(
            rob_tag=i,
            op=0,
            src1_ready=False,
            src1_tag=20,
            src2_ready=False,
            src2_tag=21,
            src3_ready=True,
        )
        model.rs_dispatch(
            rob_tag=i,
            op=0,
            src1_ready=False,
            src1_tag=20,
            src2_ready=False,
            src2_tag=21,
            src3_ready=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()

    assert dut_if.rs_full, "RS should be full"
    assert model.rs.is_full()

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_rob_entry_read_with_rs_state(dut: Any) -> None:
    """The ROB entry stays not done while the RS holds it, then takes the ALU result."""
    cocotb.log.info("=== Test: ROB Entry Read with RS State ===")
    dut_if, model = await setup_test(dut)

    req = make_int_req(pc=0x1000, rd=8)
    tag = await dut_if.dispatch(req)
    model.dispatch(req)

    dut_if.drive_rs_dispatch(
        rob_tag=tag,
        op=0,
        src1_ready=True,
        src1_value=0x100,
        src2_ready=True,
        src2_value=0x200,
        src3_ready=True,
    )
    model.rs_dispatch(
        rob_tag=tag,
        op=0,
        src1_ready=True,
        src1_value=0x100,
        src2_ready=True,
        src2_value=0x200,
        src3_ready=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    await RisingEdge(dut_if.clock)
    assert not dut_if.rob_entry_done(tag), "ROB entry should not be done yet"

    dut_if.set_commit_hold(True)

    dut_if.set_rs_fu_ready(True)
    issue = await wait_for_rs_issue(dut_if, RS_INT)
    assert issue["valid"], "RS should issue"

    for _ in range(3):
        await dut_if.step()
        if dut_if.rs_empty:
            break
    assert dut_if.rs_empty

    # ALU pipeline auto-completed the entry: ADD(0x100, 0x200) = 0x300.
    # The arbiter selects the result combinationally, and the CDB register
    # delivers it to the ROB on the next rising edge.
    alu_result = (0x100 + 0x200) & 0xFFFFFFFF
    model.cdb_write(CDBWrite(tag=tag, value=alu_result))

    for _ in range(5):
        await Timer(1, unit="ps")  # Combinational settle
        if dut_if.rob_entry_done(tag):
            break
        await dut_if.step()
    assert dut_if.rob_entry_done(tag), "ROB entry should be done now"
    assert await dut_if.read_rob_entry_value(tag) == alu_result

    cocotb.log.info("=== Test Passed ===")


def _check_rs_issue(
    dut_if: TomasuloInterface,
    rs_type: int,
    expected: dict | None,
    cycle: int,
) -> int | None:
    """Check the previous cycle's ready selection and return the observed tag."""
    issue = dut_if.read_rs_issue_for(rs_type)
    where = f"Cycle {cycle} {RS_NAMES[rs_type]}"
    assert issue["valid"] == (expected is not None), (
        f"{where} issue valid={issue['valid']} tag={issue['rob_tag']}, expected {expected}"
    )
    if expected is None:
        return None
    fields = ["rob_tag", "op", "src1_value", "src2_value"]
    if rs_type == RS_FP:
        fields.append("src3_value")
    for field in fields:
        assert issue[field] == expected[field], (
            f"{where} issue {field}={issue[field]:#x}, expected {expected[field]:#x}"
        )
    return int(issue["rob_tag"])


def _check_commit_lanes(
    actual: tuple[dict, dict], expected: list[dict | None], cycle: int
) -> None:
    """Compare both retirement slots in program order, including idle slots."""
    for lane, (got, want) in enumerate(zip(actual, expected, strict=True), 1):
        where = f"Cycle {cycle} commit lane {lane}"
        assert got["valid"] == (want is not None), (
            f"{where} valid={got['valid']} tag={got['tag']}, expected {want}"
        )
        if want is not None:
            for field in (
                "tag",
                "pc",
                "dest_valid",
                "dest_rf",
                "dest_reg",
                "value",
                "exception",
            ):
                assert got[field] == want[field], (
                    f"{where} {field}={got[field]:#x}, expected {want[field]:#x}"
                )


async def _random_dispatch_execute_commit(
    dut: Any, stations: tuple[int, ...], cycles: int
) -> None:
    """Check manual MEM completions and the integrated FP pipeline in either order."""
    seed = log_random_seed()
    dut_if, model = await setup_test(dut)
    dut_if.set_all_fu_ready(True)
    dut_if.set_widen_commit_ok(True)
    await Timer(1, unit="ps")
    # A slot consumed by the lowest-index selector is reusable next cycle.
    model.set_strict_alloc_timing(True)
    pending: set[int] = set()  # MEM tags eligible for an external completion
    fp_results: dict[int, int] = {}
    mem_cdb = CdbBroadcast()
    fp_cdb = CdbBroadcast()
    fp_pending: dict[str, Any] | None = None
    fp_insert_cycle = 0
    cycle = 0
    num_dispatches = 0

    async def step(
        dispatch: int | None = None,
        complete: int | None = None,
        *,
        ready: bool = False,
        flush: bool = False,
    ) -> set[int]:
        nonlocal mem_cdb, fp_cdb, fp_pending, fp_insert_cycle, cycle, num_dispatches
        model.tick()
        if flush:
            dut_if.drive_flush_all()
            model.flush_all()
            pending.clear()
            fp_results.clear()
            fp_pending = None
        else:
            # Registered fanout wakes residents and can retire the head by bypass.
            for bus in (mem_cdb, fp_cdb):
                if bus.valid:
                    model.cdb_write_and_snoop(tag=bus.tag, value=bus.value)

        # These register writes can retire on either lane.
        commits = []
        for _ in range(2):
            pc = model.rob.head_entry.pc
            commit = model.try_commit()
            if commit is not None:
                commit.update(pc=pc, exception=False)
            commits.append(commit)

        fp_full = model.fp_rs.is_full()
        issues = {rs: model.rs_try_issue(rs) for rs in stations}

        def insert(rs: int, packet: dict[str, Any]) -> None:
            slot = model.rs_dispatch(
                rs_type=rs,
                **packet,
                cdb_valid=mem_cdb.valid,
                cdb_tag=mem_cdb.tag,
                cdb_value=mem_cdb.value,
            )
            assert slot is not None, f"Cycle {cycle} {RS_NAMES[rs]} overflow"

        if fp_pending is not None:
            if cycle >= fp_insert_cycle and not fp_full:
                insert(RS_FP, fp_pending)
                fp_pending = None
            elif mem_cdb.valid:
                # A held packet snoops broadcasts before station insertion.
                for src in ("src1", "src2", "src3"):
                    if (
                        not fp_pending[src + "_ready"]
                        and fp_pending[src + "_tag"] == mem_cdb.tag
                    ):
                        fp_pending[src + "_ready"] = True
                        fp_pending[src + "_value"] = mem_cdb.value

        if dispatch is not None:
            accepted, tag, _ = dut_if.read_alloc_response()
            assert accepted and not dut_if.rs_full_for(dispatch)
            make_req = make_fp_req if dispatch == RS_FP else make_int_req
            req = make_req(0x1000 + num_dispatches * 4, random.randint(1, 31))
            expected_tag = model.dispatch(req)
            assert expected_tag == tag, (
                f"Cycle {cycle} allocation tag {tag}, expected {expected_tag}"
            )
            dut_if.drive_alloc_request(req)
            dut_if.drive_rat_rename(req.dest_rf, req.dest_reg, tag)

            # Both stations can wait for older MEM results. MEM can also capture
            # this cycle's broadcast on insertion. FP first enters a buffer.
            producers = sorted(pending)
            if dispatch == RS_MEM and mem_cdb.valid:
                producers.append(mem_cdb.tag)
            packet: dict[str, Any] = {
                "rob_tag": tag,
                "op": OP_FMADD_D if dispatch == RS_FP else 0,
            }
            for src in ("src1", "src2", "src3"):
                available = (
                    ready
                    or not producers
                    or (src == "src3" and dispatch == RS_MEM)
                    or random.choice([True, False])
                )
                packet[src + "_ready"] = available
                packet[src + "_tag"] = 0 if available else random.choice(producers)
                packet[src + "_value"] = random.getrandbits(64) if available else 0
            dut_if.drive_rs_dispatch(rs_type=dispatch, **packet)
            if dispatch == RS_FP:
                # Unresolved FP packets wait through the E1 repair window.
                assert fp_pending is None
                fp_pending = packet
                resolved = all(
                    packet[src + "_ready"] for src in ("src1", "src2", "src3")
                )
                fp_insert_cycle = cycle + (1 if resolved else 2)
            else:
                insert(dispatch, packet)
                pending.add(tag)
            num_dispatches += 1

        value = 0
        if complete is not None:
            pending.remove(complete)
            value = random.getrandbits(64)
            dut_if.drive_cdb(tag=complete, value=value)

        await Timer(1, unit="ps")
        # A real FP result and a synthetic MEM result can occupy either lane.
        # The FP pipeline is the only source of completions for its issued tags.
        mem_cdb = CdbBroadcast()
        fp_cdb = CdbBroadcast()
        for bus in _read_cdb_lanes(dut):
            if flush or not bus.valid:
                continue
            assert not bus.exception
            if bus.fu_type == FU_FP_ADD:  # drive_cdb injection port
                assert (
                    not mem_cdb.valid and bus.tag == complete and bus.value == value
                ), f"Cycle {cycle} wrong external broadcast {bus}"
                mem_cdb = bus
            else:
                expected_value = fp_results.pop(bus.tag, None)
                assert not fp_cdb.valid and bus.value == expected_value, (
                    f"Cycle {cycle} FP result {bus}, expected {expected_value}"
                )
                fp_cdb = bus
        assert mem_cdb.valid == (complete is not None), (
            f"Cycle {cycle} missing external broadcast"
        )
        _check_commit_lanes(
            (dut_if.read_commit(), dut_if.read_commit_2()), commits, cycle
        )
        await dut_if.step()
        dut_if.clear_alloc_request()
        dut_if.clear_rat_rename()
        dut_if.clear_rs_dispatch()
        dut_if.clear_cdb()
        dut_if.clear_flush_all()
        await Timer(1, unit="ps")
        _check_commit_lanes(
            (
                unpack_commit(int(dut.o_commit.value)),
                unpack_commit(int(dut.o_commit_2.value)),
            ),
            commits,
            cycle,
        )
        cycle += 1
        issued = set()
        for rs, expected in issues.items():
            observed_tag = _check_rs_issue(dut_if, rs, expected, cycle)
            if observed_tag is not None:
                issued.add(observed_tag)
        fp = issues.get(RS_FP)
        if fp is not None:
            fp_results[fp["rob_tag"]] = fmadd_d(
                fp["src1_value"], fp["src2_value"], fp["src3_value"]
            )
        return issued

    for _ in range(cycles):
        r = random.random()
        if r < 0.35 and not dut_if.rob_full:
            station = random.choice(stations)
            await step(None if dut_if.rs_full_for(station) else station)
        elif r < 0.65:
            # External completion can precede issue. It never counts as execution.
            await step(complete=random.choice(sorted(pending)) if pending else None)
        elif r < 0.70:
            await step(flush=True)
        else:
            await step()

    # Complete all surviving random work without a flush, then let both the
    # ROB and the stations empty. A stalled request must fail within the bound.
    for _ in range(2 * model.rob.depth + 4):
        await step(complete=min(pending) if pending else None)
        if (
            model.rob.empty
            and fp_pending is None
            and not any(model.get_rs(rs).count() for rs in stations)
        ):
            break
    else:
        raise AssertionError(f"Seed {seed} random work did not drain")
    assert not pending and not fp_results
    assert dut_if.rob_empty and all(dut_if.rs_empty_for(rs) for rs in stations)

    # Require an observed issue before completing either ready request. Finish
    # the younger one first so both must retire together, even in the MEM test.
    older = model.rob.tail_idx
    issued = await step(stations[0], ready=True)
    younger = model.rob.tail_idx
    issued.update(await step(stations[-1], ready=True))
    for _ in range(8):
        if issued == {older, younger}:
            break
        issued.update(await step())
    assert issued == {older, younger}, f"Seed {seed} missing issues, saw {issued}"
    if stations[-1] == RS_FP:
        for _ in range(32):
            if model.rob.entries[younger].done:
                break
            await step()
        assert model.rob.entries[younger].done, f"Seed {seed} missing FP completion"
    else:
        await step(complete=younger)
    await step(complete=older)
    await step()
    assert not pending and not fp_results
    assert model.rob.empty and dut_if.rob_empty, f"Seed {seed} missing retirement"
    assert all(dut_if.rs_empty_for(rs) for rs in stations)

    await step(flush=True)
    assert dut_if.rob_empty
    for rs in ALL_RS_TYPES:
        assert dut_if.rs_empty_for(rs), f"{RS_NAMES[rs]} not empty after final flush"
    cocotb.log.info(f"=== Test Passed ({num_dispatches} dispatches, seed={seed}) ===")


@cocotb.test()
async def test_random_dispatch_execute_commit(dut: Any) -> None:
    """Check MEM issue and dual retirement through CDB wakes, flushes and drain."""
    await _random_dispatch_execute_commit(dut, (RS_MEM,), 200)


# =============================================================================
# Multi-RS integration tests
# =============================================================================


@cocotb.test()
async def test_dispatch_routes_to_each_rs_type(dut: Any) -> None:
    """Dispatch with each rs_type routes entry only to the targeted RS."""
    cocotb.log.info("=== Test: Dispatch Routes to Each RS Type ===")
    dut_if, model = await setup_test(dut)

    # Leave all entries resident so each dispatch must change exactly one count.
    dut_if.set_all_fu_ready(False)
    expected = dict.fromkeys(ALL_RS_TYPES, 0)
    for rs_type in ALL_RS_TYPES:
        name = RS_NAMES[rs_type]

        # Dispatch a ROB entry (needed for valid tags)
        req = make_int_req(pc=0x1000 + rs_type * 4, rd=1 + rs_type)
        tag = await dut_if.dispatch(req)
        model.dispatch(req)

        # RS dispatch targeting this RS type
        dut_if.drive_rs_dispatch(
            rs_type=rs_type,
            rob_tag=tag,
            op=rs_type,
            src1_ready=True,
            src1_value=0x100 + rs_type,
            src2_ready=True,
            src2_value=0x200 + rs_type,
            src3_ready=True,
        )
        model.rs_dispatch(
            rs_type=rs_type,
            rob_tag=tag,
            op=rs_type,
            src1_ready=True,
            src1_value=0x100 + rs_type,
            src2_ready=True,
            src2_value=0x200 + rs_type,
            src3_ready=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()

        expected[rs_type] += 1
        for other, count in expected.items():
            actual = dut_if.rs_count_for(other)
            assert actual == count, (
                f"{RS_NAMES[other]} after dispatch to {name}: got {actual}, expected {count}"
            )
            assert dut_if.rs_empty_for(other) == (count == 0), (
                f"{RS_NAMES[other]}: wrong empty flag after dispatch to {name}"
            )

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_cdb_broadcast_wakes_all_rs_types(dut: Any) -> None:
    """CDB broadcast simultaneously wakes pending sources across all RS types."""
    cocotb.log.info("=== Test: CDB Broadcast Wakes All RS Types ===")
    dut_if, model = await setup_test(dut)

    # Use a common producer tag that entries in each RS will wait on
    producer_tag = 0

    # Dispatch one entry per RS type, all waiting on the same producer tag
    tags = {}
    for rs_type in ALL_RS_TYPES:
        req = make_int_req(pc=0x1000 + rs_type * 4, rd=1 + rs_type)
        tag = await dut_if.dispatch(req)
        model.dispatch(req)
        tags[rs_type] = tag

        dut_if.drive_rs_dispatch(
            rs_type=rs_type,
            rob_tag=tag,
            op=0,
            src1_ready=False,
            src1_tag=producer_tag,
            src2_ready=True,
            src2_value=0x42,
            src3_ready=True,
        )
        model.rs_dispatch(
            rs_type=rs_type,
            rob_tag=tag,
            op=0,
            src1_ready=False,
            src1_tag=producer_tag,
            src2_ready=True,
            src2_value=0x42,
            src3_ready=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()

    for rs_type in ALL_RS_TYPES:
        dut_if.set_fu_ready(rs_type, True)
    await Timer(1, unit="ps")
    for rs_type in ALL_RS_TYPES:
        assert not dut_if.rs_issue_valid_for(rs_type), (
            f"{RS_NAMES[rs_type]}: should not issue before CDB wakeup"
        )

    dut_if.drive_cdb_broadcast(tag=producer_tag, value=0xAAAA)
    model.cdb_snoop(tag=producer_tag, value=0xAAAA)
    await dut_if.step()
    dut_if.clear_cdb_broadcast()

    # Registered CDB reaches RS one cycle later, and ready entries may issue
    # immediately via the CDB-bypass path. Collect pulses over a short window.
    issues = await collect_rs_issues(dut_if, ALL_RS_TYPES, max_cycles=6)
    for rs_type in ALL_RS_TYPES:
        model_issue = model.rs_try_issue(rs_type=rs_type, fu_ready=True)
        assert rs_type in issues, f"{RS_NAMES[rs_type]}: should issue after CDB wakeup"
        issue = issues[rs_type]
        assert model_issue is not None
        assert issue["rob_tag"] == tags[rs_type], (
            f"{RS_NAMES[rs_type]}: wrong tag in issued entry"
        )

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_pending_done_repair_uses_registered_window(dut: Any) -> None:
    """FP_RS stores E1 repair responses before its E2 dequeue."""
    cocotb.log.info("=== Test: FP registered pending repair window ===")
    dut_if, _ = await setup_test(dut)
    dut_if.set_commit_hold(True)

    producer_values = (0x3FF0_0000_0000_0000, 0x4000_0000_0000_0000)
    producer_tags = (
        await dut_if.dispatch(make_fp_req(pc=0x6700, fd=1)),
        await dut_if.dispatch(make_fp_req(pc=0x6704, fd=2)),
    )
    await mark_done_via_cdb(dut_if, producer_tags[0], producer_values[0])
    await mark_done_via_cdb(dut_if, producer_tags[1], producer_values[1])
    await wait_for_rob_done_value(dut_if, producer_tags[0], producer_values[0])
    await wait_for_rob_done_value(dut_if, producer_tags[1], producer_values[1])

    for op in (OP_FADD_D, OP_FDIV_S):
        await exercise_fp_pending_done_repair(
            dut_if,
            RS_FP,
            op,
            producer_tags,
            producer_values,
            hold_response=False,
        )

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_pending_done_repair_survives_recovery_hold(dut: Any) -> None:
    """FP_RS retains repair responses while recovery blocks dequeue."""
    cocotb.log.info("=== Test: FP pending repair under recovery hold ===")
    dut_if, _ = await setup_test(dut)
    dut_if.set_commit_hold(True)

    producer_values = (0x4008_0000_0000_0000, 0x4010_0000_0000_0000)
    producer_tags = (
        await dut_if.dispatch(make_fp_req(pc=0x6780, fd=3)),
        await dut_if.dispatch(make_fp_req(pc=0x6784, fd=4)),
    )
    await mark_done_via_cdb(dut_if, producer_tags[0], producer_values[0])
    await mark_done_via_cdb(dut_if, producer_tags[1], producer_values[1])
    await wait_for_rob_done_value(dut_if, producer_tags[0], producer_values[0])
    await wait_for_rob_done_value(dut_if, producer_tags[1], producer_values[1])

    for op in (OP_FADD_D, OP_FDIV_S):
        await exercise_fp_pending_done_repair(
            dut_if,
            RS_FP,
            op,
            producer_tags,
            producer_values,
            hold_response=True,
        )

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_pending_initially_ready_has_no_repair_bubble(dut: Any) -> None:
    """Initially-ready FP packets dequeue on E1, without an E2 hold."""
    cocotb.log.info("=== Test: FP initially-ready pending path ===")
    dut_if, _ = await setup_test(dut)
    dut_if.set_commit_hold(True)

    values = (0x3FF8_0000_0000_0000, 0x4004_0000_0000_0000)
    for op in (OP_FADD_D, OP_FDIV_S):
        await exercise_fp_initially_ready_pending_path(dut_if, RS_FP, op, values)

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_pending_repair_survives_producer_commit(dut: Any) -> None:
    """E1 repair reads sticky raw ROB state after the producer commits at E0."""
    cocotb.log.info("=== Test: FP repair after producer commit ===")
    dut_if, _ = await setup_test(dut)

    for index, op in enumerate((OP_FADD_D, OP_FDIV_S)):
        if index:
            await dut_if.reset_dut()
        await exercise_fp_done_repair_after_producer_commit(
            dut_if,
            RS_FP,
            op,
            producer_value=0x4022_0000_0000_0000 + index,
        )

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_pending_ignores_late_same_tag_repair(dut: Any) -> None:
    """A held packet ignores ABA-shaped repair queries after its E1 phase."""
    cocotb.log.info("=== Test: FP late same-tag repair rejection ===")
    dut_if, _ = await setup_test(dut)

    for index, op in enumerate((OP_FADD_D, OP_FDIV_S)):
        if index:
            await dut_if.reset_dut()
        await exercise_fp_late_same_tag_repair_is_ignored(
            dut_if,
            RS_FP,
            op,
            stale_value=0x4031_0000_0000_0000 + index,
            live_value=0x4041_0000_0000_0000 + index,
        )

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_pending_done_repair_uses_three_registered_channels(
    dut: Any,
) -> None:
    """An FMA stores all three aligned ROB responses before its E2 dequeue."""
    cocotb.log.info("=== Test: FP three-source registered pending repair ===")
    dut_if, _ = await setup_test(dut)
    dut_if.set_commit_hold(True)

    producer_values = (
        0x3FF0_0000_0000_0000,
        0x4000_0000_0000_0000,
        0x4008_0000_0000_0000,
    )
    producer_tags = tuple(
        [
            await dut_if.dispatch(make_fp_req(pc=0x69C0 + index * 4, fd=1 + index))
            for index in range(3)
        ]
    )
    for tag, value in zip(producer_tags, producer_values, strict=True):
        await mark_done_via_cdb(dut_if, tag, value)
        await wait_for_rob_done_value(dut_if, tag, value)

    consumer_tag = await dut_if.dispatch(make_fp_req(pc=0x69D0, fd=8))
    dut_if.drive_rs_dispatch(
        rs_type=RS_FP,
        rob_tag=consumer_tag,
        op=OP_FMADD_D,
        src1_ready=False,
        src1_tag=producer_tags[0],
        src2_ready=False,
        src2_tag=producer_tags[1],
        src3_ready=False,
        src3_tag=producer_tags[2],
    )
    dut_if.set_fu_ready(RS_FP, True)

    # E0 captures the raw packet; the E1 responses on channels 1/2/3 are its
    # repair.
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    assert int(dut.fp_dispatch_pending_valid.value)
    assert int(dut.fp_pending_repair_capture_q.value)
    assert int(dut.fp_pending_repair_wait_q.value)

    for channel, tag in enumerate(producer_tags, start=1):
        dut_if.drive_dispatch_bypass(channel, tag)
    await Timer(1, unit="ps")
    assert int(dut.fp_repair_window_block.value)
    assert not int(dut.fp_dispatch_dequeue.value)
    assert not int(dut.fp_dispatch_slot_available.value)

    # E1 stores all three responses. Only the registered packet may dequeue.
    await dut_if.step()
    dut_if.clear_dispatch_bypasses()
    await Timer(1, unit="ps")
    assert int(dut.fp_dispatch_pending_valid.value)
    assert not int(dut.fp_pending_repair_capture_q.value)
    assert not int(dut.fp_pending_repair_wait_q.value)
    assert not int(dut.fp_repair_window_block.value)
    assert int(dut.fp_dispatch_dequeue.value)

    # E2 inserts the repaired packet into the RS.
    await dut_if.step()
    assert not int(dut.fp_dispatch_pending_valid.value)
    issue = await wait_for_rs_issue(dut_if, RS_FP, max_cycles=4)
    assert issue["rob_tag"] == consumer_tag
    assert issue["src1_value"] == producer_values[0]
    assert issue["src2_value"] == producer_values[1]
    assert issue["src3_value"] == producer_values[2]

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_pending_src3_repair_survives_producer_commit(dut: Any) -> None:
    """Channel 3 reads sticky ROB value state after its producer retires at E0."""
    cocotb.log.info("=== Test: FP source-3 repair after producer commit ===")
    dut_if, _ = await setup_test(dut)
    dut_if.set_commit_hold(True)

    producer_value = 0x4014_0000_0000_0000
    producer_tag = await dut_if.dispatch(make_fp_req(pc=0x69E0, fd=4))
    consumer_tag = await dut_if.dispatch(make_fp_req(pc=0x69E4, fd=5))
    await mark_done_via_cdb(dut_if, producer_tag, producer_value)
    await wait_for_rob_done_value(dut_if, producer_tag, producer_value)

    dut_if.drive_rs_dispatch(
        rs_type=RS_FP,
        rob_tag=consumer_tag,
        op=OP_FMADD_D,
        src1_ready=True,
        src1_value=0x3FF0_0000_0000_0000,
        src2_ready=True,
        src2_value=0x4000_0000_0000_0000,
        src3_ready=False,
        src3_tag=producer_tag,
    )
    dut_if.set_fu_ready(RS_FP, True)

    # The producer retires on the edge that launches the consumer's query.
    dut_if.set_commit_hold(False)
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    assert dut_if.rob_count == 1
    assert dut_if.head_tag == consumer_tag
    assert (int(dut.o_rob_entry_done_vec.value) >> producer_tag) & 1

    dut_if.drive_dispatch_bypass(3, producer_tag)
    await Timer(1, unit="ps")
    assert int(dut.fp_repair_window_block.value)
    assert not int(dut.fp_dispatch_dequeue.value)
    await dut_if.step()
    dut_if.clear_dispatch_bypasses()

    await dut_if.step()
    issue = await wait_for_rs_issue(dut_if, RS_FP, max_cycles=4)
    assert issue["rob_tag"] == consumer_tag
    assert issue["src3_value"] == producer_value

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_pending_captures_both_cdb_lanes_while_held(dut: Any) -> None:
    """A retained FP packet records two distinct simultaneous CDB wakeups."""
    cocotb.log.info("=== Test: FP pending dual-CDB capture ===")
    dut_if, _ = await setup_test(dut)
    dut_if.set_commit_hold(True)

    producer_tags = (
        await dut_if.dispatch(make_fp_req(pc=0x6A00, fd=6)),
        await dut_if.dispatch(make_fp_req(pc=0x6A04, fd=7)),
    )
    producer_values = (0x4018_0000_0000_0000, 0x401C_0000_0000_0000)
    consumer_tag = await dut_if.dispatch(make_fp_req(pc=0x6A08, fd=8))
    dut_if.drive_rs_dispatch(
        rs_type=RS_FP,
        rob_tag=consumer_tag,
        op=OP_FMADD_D,
        src1_ready=False,
        src1_tag=producer_tags[0],
        src2_ready=False,
        src2_tag=producer_tags[1],
        src3_ready=True,
        src3_value=0x3FF0_0000_0000_0000,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # Retain the packet beyond its one-shot done-repair phase, then put one
    # matching completion on each registered CDB lane.
    dut.i_backend_recovery_hold.value = 1
    dut.i_station_backend_recovery_hold.value = 0xF
    dut_if.drive_fu_complete(FU_FP_DIV, tag=producer_tags[0], value=producer_values[0])
    dut_if.drive_fu_complete(FU_FP_MUL, tag=producer_tags[1], value=producer_values[1])
    await dut_if.step()
    lane_0 = unpack_cdb_broadcast(int(dut.o_cdb.value))
    lane_1 = unpack_cdb_broadcast(int(dut.o_cdb_2.value))
    assert lane_0.valid and lane_1.valid
    assert {(lane_0.tag, lane_0.value), (lane_1.tag, lane_1.value)} == set(
        zip(producer_tags, producer_values, strict=True)
    )
    dut_if.clear_fu_complete(FU_FP_DIV)
    dut_if.clear_fu_complete(FU_FP_MUL)

    # Registered broadcasts update pending on this edge.
    await dut_if.step()
    dut.i_backend_recovery_hold.value = 0
    dut.i_station_backend_recovery_hold.value = 0
    dut_if.set_fu_ready(RS_FP, True)
    await dut_if.step()

    issue = await wait_for_rs_issue(dut_if, RS_FP, max_cycles=4)
    assert issue["rob_tag"] == consumer_tag
    assert issue["src1_value"] == producer_values[0]
    assert issue["src2_value"] == producer_values[1]

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_pending_src3_ignores_late_same_tag_repair(dut: Any) -> None:
    """A channel-3 response cannot attach after the packet's E1 phase expires."""
    cocotb.log.info("=== Test: FP source-3 late same-tag repair rejection ===")
    dut_if, _ = await setup_test(dut)
    dut_if.set_commit_hold(True)

    stale_value = 0x4022_0000_0000_0000
    live_value = 0x4024_0000_0000_0000
    producer_tag = await dut_if.dispatch(make_fp_req(pc=0x6A20, fd=9))
    consumer_tag = await dut_if.dispatch(make_fp_req(pc=0x6A24, fd=10))
    await mark_done_via_cdb(dut_if, producer_tag, stale_value)
    await wait_for_rob_done_value(dut_if, producer_tag, stale_value)

    dut_if.drive_rs_dispatch(
        rs_type=RS_FP,
        rob_tag=consumer_tag,
        op=OP_FMADD_D,
        src1_ready=True,
        src1_value=0x3FF0_0000_0000_0000,
        src2_ready=True,
        src2_value=0x4000_0000_0000_0000,
        src3_ready=False,
        src3_tag=producer_tag,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # Expire E1 with no query while recovery retains the unresolved packet.
    dut.i_backend_recovery_hold.value = 1
    dut.i_station_backend_recovery_hold.value = 0xF
    await dut_if.step()
    assert not int(dut.fp_pending_repair_capture_q.value)

    dut_if.drive_dispatch_bypass(3, producer_tag)
    await Timer(1, unit="ps")
    assert not int(dut.fp_repair_window_block.value)
    await dut_if.step()
    dut_if.clear_dispatch_bypasses()

    dut.i_backend_recovery_hold.value = 0
    dut.i_station_backend_recovery_hold.value = 0
    dut_if.set_fu_ready(RS_FP, True)
    await dut_if.step()
    await Timer(1, unit="ps")
    assert not dut_if.rs_issue_valid_for(RS_FP)
    await dut_if.step()
    assert not dut_if.rs_issue_valid_for(RS_FP), (
        "Late same-tag channel-3 traffic woke the FP entry"
    )

    dut_if.drive_cdb_broadcast(tag=producer_tag, value=live_value)
    await dut_if.step()
    dut_if.clear_cdb_broadcast()
    issue = await wait_for_rs_issue(dut_if, RS_FP, max_cycles=5)
    assert issue["rob_tag"] == consumer_tag
    assert issue["src3_value"] == live_value

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_pending_pop_refill_preserves_query_ownership(dut: Any) -> None:
    """A replacement packet consumes only its own following-cycle response."""
    cocotb.log.info("=== Test: FP pending pop/refill query ownership ===")
    dut_if, _ = await setup_test(dut)
    dut_if.set_commit_hold(True)
    dut_if.set_fu_ready(RS_FP, False)

    producer_values = (0x4028_0000_0000_0000, 0x402A_0000_0000_0000)
    producer_tags = (
        await dut_if.dispatch(make_fp_req(pc=0x6A40, fd=11)),
        await dut_if.dispatch(make_fp_req(pc=0x6A44, fd=12)),
    )
    for tag, value in zip(producer_tags, producer_values, strict=True):
        await mark_done_via_cdb(dut_if, tag, value)
        await wait_for_rob_done_value(dut_if, tag, value)
    consumer_tags = (
        await dut_if.dispatch(make_fp_req(pc=0x6A48, fd=13)),
        await dut_if.dispatch(make_fp_req(pc=0x6A4C, fd=14)),
    )

    def drive_consumer(index: int) -> None:
        dut_if.drive_rs_dispatch(
            rs_type=RS_FP,
            rob_tag=consumer_tags[index],
            op=OP_FMADD_D,
            src1_ready=False,
            src1_tag=producer_tags[index],
            src2_ready=True,
            src2_value=0x3FF0_0000_0000_0000,
            src3_ready=True,
            src3_value=0x4000_0000_0000_0000,
        )

    drive_consumer(0)
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    dut_if.drive_dispatch_bypass(1, producer_tags[0])
    await dut_if.step()
    dut_if.clear_dispatch_bypasses()
    await Timer(1, unit="ps")
    assert int(dut.fp_dispatch_dequeue.value)
    assert int(dut.fp_dispatch_slot_available.value)

    # Pop the repaired old packet and capture the raw replacement on one edge
    # while same-tag traffic from the expired old query is still present.
    # Replacement capture must win and establish a fresh phase marker.
    drive_consumer(1)
    dut_if.drive_dispatch_bypass(1, producer_tags[0])
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    dut_if.clear_dispatch_bypasses()
    assert dut_if.rs_count_for(RS_FP) == 2
    assert int(dut.fp_dispatch_pending_valid.value)
    assert int(dut.fp_pending_repair_capture_q.value)
    assert int(dut.fp_pending_repair_wait_q.value)

    dut_if.drive_dispatch_bypass(1, producer_tags[1])
    await Timer(1, unit="ps")
    assert int(dut.fp_repair_window_block.value)
    await dut_if.step()
    dut_if.clear_dispatch_bypasses()
    await dut_if.step()
    assert dut_if.rs_count_for(RS_FP) == 2

    dut_if.set_fu_ready(RS_FP, True)
    first = await wait_for_rs_issue(dut_if, RS_FP, max_cycles=4)
    assert first["rob_tag"] == consumer_tags[0]
    assert first["src1_value"] == producer_values[0]
    await dut_if.step()
    # The engine runs one operation at a time, so the second entry issues
    # once the first one's result has left it.
    second = await wait_for_rs_issue(dut_if, RS_FP, max_cycles=FP_ENGINE_MAX_CYCLES)
    assert second["rob_tag"] == consumer_tags[1]
    assert second["src1_value"] == producer_values[1]

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_pending_fma_initially_ready_has_no_repair_bubble(dut: Any) -> None:
    """An initially-ready FMA is captured in E0 and dequeues in E1, with no repair bubble."""
    cocotb.log.info("=== Test: FP initially-ready FMA pending path ===")
    dut_if, _ = await setup_test(dut)
    dut_if.set_commit_hold(True)

    values = (
        0x3FF0_0000_0000_0000,
        0x4000_0000_0000_0000,
        0x4008_0000_0000_0000,
    )
    consumer_tag = await dut_if.dispatch(make_fp_req(pc=0x6A60, fd=15))
    dut_if.drive_rs_dispatch(
        rs_type=RS_FP,
        rob_tag=consumer_tag,
        op=OP_FMADD_D,
        src1_ready=True,
        src1_value=values[0],
        src2_ready=True,
        src2_value=values[1],
        src3_ready=True,
        src3_value=values[2],
    )
    dut_if.set_fu_ready(RS_FP, True)

    await dut_if.step()
    dut_if.clear_rs_dispatch()
    await Timer(1, unit="ps")
    assert int(dut.fp_dispatch_pending_valid.value)
    assert int(dut.fp_pending_repair_capture_q.value)
    assert not int(dut.fp_pending_repair_wait_q.value)
    assert not int(dut.fp_repair_window_block.value)
    assert int(dut.fp_dispatch_dequeue.value)

    await dut_if.step()
    assert not int(dut.fp_dispatch_pending_valid.value)
    issue = await wait_for_rs_issue(dut_if, RS_FP, max_cycles=4)
    assert issue["rob_tag"] == consumer_tag
    assert issue["src1_value"] == values[0]
    assert issue["src2_value"] == values[1]
    assert issue["src3_value"] == values[2]

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_pending_e1_repair_loses_to_full_flush(dut: Any) -> None:
    """A full flush on E1 kills the pending packet and its aligned response."""
    cocotb.log.info("=== Test: FP E1 repair versus full flush ===")
    dut_if, _ = await setup_test(dut)
    dut_if.set_commit_hold(True)

    producer_value = 0x402C_0000_0000_0000
    producer_tag = await dut_if.dispatch(make_fp_req(pc=0x6A80, fd=16))
    consumer_tag = await dut_if.dispatch(make_fp_req(pc=0x6A84, fd=17))
    await mark_done_via_cdb(dut_if, producer_tag, producer_value)
    await wait_for_rob_done_value(dut_if, producer_tag, producer_value)

    dut_if.drive_rs_dispatch(
        rs_type=RS_FP,
        rob_tag=consumer_tag,
        op=OP_FMADD_D,
        src1_ready=True,
        src1_value=0x3FF0_0000_0000_0000,
        src2_ready=True,
        src2_value=0x4000_0000_0000_0000,
        src3_ready=False,
        src3_tag=producer_tag,
    )
    dut_if.set_fu_ready(RS_FP, True)
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    dut_if.drive_dispatch_bypass(3, producer_tag)
    dut_if.drive_flush_all()
    await Timer(1, unit="ps")
    assert int(dut.fp_repair_window_block.value)
    assert int(dut.fp_pending_repair_wait_q.value)
    assert not int(dut.fp_dispatch_dequeue.value)
    await dut_if.step()
    dut_if.clear_dispatch_bypasses()
    dut_if.clear_flush_all()

    assert not int(dut.fp_dispatch_pending_valid.value)
    assert not int(dut.fp_pending_repair_capture_q.value)
    assert not int(dut.fp_pending_repair_wait_q.value)
    assert dut_if.rs_empty_for(RS_FP)
    assert dut_if.rs_count_for(RS_FP) == 0
    for _ in range(2):
        await dut_if.step()
        assert not dut_if.rs_issue_valid_for(RS_FP)

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_per_rs_full_independence(dut: Any) -> None:
    """Filling one RS does not affect fullness of other RS types."""
    cocotb.log.info("=== Test: Per-RS Full Independence ===")
    dut_if, model = await setup_test(dut)

    # Fill the FP_RS (riscv_pkg::FpRsDepth entries).
    for i in range(RS_DEPTHS[RS_FP]):
        dut_if.drive_rs_dispatch(
            rs_type=RS_FP,
            rob_tag=i,
            op=0,
            src1_ready=False,
            src1_tag=20,
            src2_ready=True,
            src3_ready=True,
        )
        model.rs_dispatch(
            rs_type=RS_FP,
            rob_tag=i,
            op=0,
            src1_ready=False,
            src1_tag=20,
            src2_ready=True,
            src3_ready=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        # The FP buffer holds an unresolved packet through E1 for its repair
        # response and passes it to the station in E2.
        await dut_if.step()
        await dut_if.step()

    assert dut_if.rs_full_for(RS_FP), "FP_RS should be full"
    assert model.get_rs(RS_FP).is_full()

    for rs_type in ALL_RS_TYPES:
        if rs_type != RS_FP:
            assert dut_if.rs_empty_for(rs_type), (
                f"{RS_NAMES[rs_type]}: should be empty when FP_RS is full"
            )
            assert not dut_if.rs_full_for(rs_type), (
                f"{RS_NAMES[rs_type]}: should not be full when FP_RS is full"
            )

    # Verify o_rs_full dispatch-target mux: targeting FP shows full
    dut_if.drive_rs_dispatch(
        rs_type=RS_FP,
        rob_tag=10,
        op=0,
        src1_ready=True,
        src2_ready=True,
        src3_ready=True,
    )
    await Timer(1, unit="ps")
    assert dut_if.dispatch_target_rs_full, "o_rs_full mux should show FP full"
    dut_if.clear_rs_dispatch()

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_flush_all_clears_all_rs_types(dut: Any) -> None:
    """flush_all empties every RS type."""
    cocotb.log.info("=== Test: Flush All Clears All RS Types ===")
    dut_if, model = await setup_test(dut)

    for rs_type in ALL_RS_TYPES:
        dut_if.drive_rs_dispatch(
            rs_type=rs_type,
            rob_tag=rs_type,
            op=0,
            src1_ready=False,
            src1_tag=20,
            src2_ready=True,
            src3_ready=True,
        )
        model.rs_dispatch(
            rs_type=rs_type,
            rob_tag=rs_type,
            op=0,
            src1_ready=False,
            src1_tag=20,
            src2_ready=True,
            src3_ready=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()

    for rs_type in ALL_RS_TYPES:
        assert dut_if.rs_count_for(rs_type) == 1, (
            f"{RS_NAMES[rs_type]}: should have 1 entry"
        )

    dut_if.drive_flush_all()
    model.flush_all()
    await dut_if.step()
    dut_if.clear_flush_all()

    for rs_type in ALL_RS_TYPES:
        assert dut_if.rs_empty_for(rs_type), (
            f"{RS_NAMES[rs_type]}: should be empty after flush_all"
        )
        assert dut_if.rs_count_for(rs_type) == 0

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_partial_flush_across_all_rs(dut: Any) -> None:
    """Partial flush clears younger entries across the populated stations."""
    cocotb.log.info("=== Test: Partial Flush Across All RS ===")
    dut_if, model = await setup_test(dut)

    # Dispatch pre-branch instruction (ROB tag 0)
    req_pre = make_int_req(pc=0x1000, rd=5)
    await dut_if.dispatch(req_pre)
    model.dispatch(req_pre)

    # Branch with checkpoint (ROB tag 1)
    req_br = make_branch_req(pc=0x1004, predicted_taken=True, predicted_target=0x3000)
    cp_id = dut_if.checkpoint_alloc_id
    tag_br = await dut_if.dispatch(req_br, checkpoint_save=True)
    model.dispatch(req_br, checkpoint_save=True)

    # Dispatch post-branch entries into multiple RS types
    post_tags = {}
    for rs_type in [RS_INT, RS_MUL, RS_MEM]:
        req_post = make_int_req(pc=0x3000 + rs_type * 4, rd=10 + rs_type)
        tag_post = await dut_if.dispatch(req_post)
        model.dispatch(req_post)
        post_tags[rs_type] = tag_post

        dut_if.drive_rs_dispatch(
            rs_type=rs_type,
            rob_tag=tag_post,
            op=0,
            src1_ready=True,
            src1_value=0x1,
            src2_ready=True,
            src2_value=0x2,
            src3_ready=True,
        )
        model.rs_dispatch(
            rs_type=rs_type,
            rob_tag=tag_post,
            op=0,
            src1_ready=True,
            src1_value=0x1,
            src2_ready=True,
            src2_value=0x2,
            src3_ready=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()

    for rs_type in [RS_INT, RS_MUL, RS_MEM]:
        assert dut_if.rs_count_for(rs_type) == 1, (
            f"{RS_NAMES[rs_type]}: should have 1 entry"
        )

    # Misprediction: partial flush + checkpoint restore
    update = BranchUpdate(tag=tag_br, taken=False, target=0x1008, mispredicted=True)
    dut_if.drive_branch_update(update)
    model.branch_update(update)
    await dut_if.step()
    dut_if.clear_branch_update()

    dut_if.drive_flush_en(tag_br)
    dut_if.drive_checkpoint_restore(cp_id)
    model.misprediction_recovery(cp_id, tag_br)
    await dut_if.step()
    dut_if.clear_flush_en()
    dut_if.clear_checkpoint_restore()

    for rs_type in [RS_INT, RS_MUL, RS_MEM]:
        assert dut_if.rs_empty_for(rs_type), (
            f"{RS_NAMES[rs_type]}: should be empty after partial flush"
        )

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_pending_dispatch_wakes_while_buffered(dut: Any) -> None:
    """An FMA staged behind a full FP_RS must still snoop the CDB before enqueue."""
    cocotb.log.info("=== Test: FP Pending Dispatch Wakes While Buffered ===")
    dut_if, _ = await setup_test(dut)
    dut_if.set_fu_ready(RS_FP, True)

    blocker_tags: list[int] = []
    blocker_fp_tags: list[int] = []
    for idx in range(RS_DEPTHS[RS_FP]):
        producer_tag = await dut_if.dispatch(make_store_req(pc=0x1F40 + idx * 4))
        blocker_tags.append(producer_tag)

        req = make_fp_req(pc=0x2040 + idx * 4, fd=6 + idx)
        tag = await dut_if.dispatch(req)
        blocker_fp_tags.append(tag)
        dut_if.drive_rs_dispatch(
            rs_type=RS_FP,
            rob_tag=tag,
            op=OP_FMADD_D,
            src1_ready=False,
            src1_tag=producer_tag,
            src2_ready=True,
            src2_value=0x4000000000000000,  # 2.0 double
            src3_ready=True,
            src3_value=0x3FF0000000000000,  # 1.0 double
            rm=0b000,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()

    producer_tag = await dut_if.dispatch(make_store_req(pc=0x1F80))
    req = make_fp_req(pc=0x2080, fd=12)
    tag = await dut_if.dispatch(req)
    dut_if.drive_rs_dispatch(
        rs_type=RS_FP,
        rob_tag=tag,
        op=OP_FMADD_D,
        src1_ready=False,
        src1_tag=producer_tag,
        src2_ready=True,
        src2_value=0x4000000000000000,  # 2.0 double
        src3_ready=True,
        src3_value=0x3FF0000000000000,  # 1.0 double
        rm=0b000,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    assert dut_if.rs_count_for(RS_FP) == RS_DEPTHS[RS_FP] + 1

    dut_if.drive_cdb_broadcast(tag=producer_tag, value=0x4008000000000000)  # 3.0 double
    await dut_if.step()
    dut_if.clear_cdb_broadcast()

    await dut_if.step()  # Snoop the registered CDB into the pending buffer.
    await Timer(1, unit="ps")
    assert not dut_if.rs_issue_valid_for(RS_FP), (
        "Buffered FMA should still be blocked behind the full RS"
    )

    dut_if.drive_cdb_broadcast(tag=blocker_tags[0], value=0x4008000000000000)
    await dut_if.step()
    dut_if.clear_cdb_broadcast()

    issue = await wait_for_rs_issue(dut_if, RS_FP, max_cycles=8)
    assert issue["rob_tag"] == blocker_fp_tags[0]

    cdb = await wait_for_cdb(dut_if, max_cycles=FP_ENGINE_MAX_CYCLES)
    assert cdb.tag == blocker_fp_tags[0]

    cdb = await wait_for_cdb(dut_if, max_cycles=FP_ENGINE_MAX_CYCLES)
    assert cdb.tag == tag
    assert cdb.value == 0x401C000000000000  # 3.0 * 2.0 + 1.0 = 7.0 double

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_pending_dispatch_wakes_after_producer_commits(dut: Any) -> None:
    """A buffered FMA must recover a producer value even after that ROB entry commits."""
    cocotb.log.info("=== Test: FP Pending Dispatch Wakes After Producer Commits ===")
    dut_if, _ = await setup_test(dut)
    dut_if.set_fu_ready(RS_FP, True)

    producer_tag = await dut_if.dispatch(make_store_req(pc=0x2100))

    blocker_tags: list[int] = []
    blocker_fp_tags: list[int] = []
    for idx in range(RS_DEPTHS[RS_FP]):
        blocker_producer_tag = await dut_if.dispatch(
            make_store_req(pc=0x2140 + idx * 4)
        )
        blocker_tags.append(blocker_producer_tag)

        req = make_fp_req(pc=0x2200 + idx * 4, fd=8 + idx)
        tag = await dut_if.dispatch(req)
        blocker_fp_tags.append(tag)
        dut_if.drive_rs_dispatch(
            rs_type=RS_FP,
            rob_tag=tag,
            op=OP_FMADD_D,
            src1_ready=False,
            src1_tag=blocker_producer_tag,
            src2_ready=True,
            src2_value=0x4000000000000000,  # 2.0 double
            src3_ready=True,
            src3_value=0x3FF0000000000000,  # 1.0 double
            rm=0b000,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()

    req = make_fp_req(pc=0x2280, fd=12)
    tag = await dut_if.dispatch(req)
    dut_if.drive_rs_dispatch(
        rs_type=RS_FP,
        rob_tag=tag,
        op=OP_FMADD_D,
        src1_ready=False,
        src1_tag=producer_tag,
        src2_ready=True,
        src2_value=0x4000000000000000,  # 2.0 double
        src3_ready=True,
        src3_value=0x3FF0000000000000,  # 1.0 double
        rm=0b000,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    assert dut_if.rs_count_for(RS_FP) == RS_DEPTHS[RS_FP] + 1

    dut_if.drive_cdb_broadcast(tag=producer_tag, value=0x4008000000000000)  # 3.0 double
    await dut_if.step()
    dut_if.clear_cdb_broadcast()

    commit = await wait_for_commit(dut_if, max_cycles=8)
    assert commit["tag"] == producer_tag
    await Timer(1, unit="ps")
    assert not dut_if.rs_issue_valid_for(RS_FP), (
        "Buffered FMA should still be blocked behind the full RS"
    )

    dut_if.drive_cdb_broadcast(tag=blocker_tags[0], value=0x4008000000000000)
    await dut_if.step()
    dut_if.clear_cdb_broadcast()

    issue = await wait_for_rs_issue(dut_if, RS_FP, max_cycles=8)
    assert issue["rob_tag"] == blocker_fp_tags[0]

    cdb = await wait_for_cdb(dut_if, max_cycles=FP_ENGINE_MAX_CYCLES)
    assert cdb.tag == blocker_fp_tags[0]

    cdb = await wait_for_cdb(dut_if, max_cycles=FP_ENGINE_MAX_CYCLES)
    assert cdb.tag == tag
    assert cdb.value == 0x401C000000000000  # 3.0 * 2.0 + 1.0 = 7.0 double

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_rs_three_source_fma(dut: Any) -> None:
    """FP_RS with 3 source operands (FMA), rounding mode, and CDB wakeup."""
    cocotb.log.info("=== Test: FP_RS Three-Source FMA ===")
    dut_if, model = await setup_test(dut)

    # Allocate producer entry whose result the FMA will wait on (src3)
    producer_req = make_store_req(pc=0x1F00)
    producer_tag = await dut_if.dispatch(producer_req)
    model.dispatch(producer_req)

    # Dispatch FP instruction to ROB
    req = make_fp_req(pc=0x2000, fd=4)
    tag = await dut_if.dispatch(req)
    model.dispatch(req)

    # FMA dispatch to FP_RS: src1 ready, src2 ready, src3 pending (addend)
    fma_rm = 0b001  # RTZ rounding mode
    dut_if.drive_rs_dispatch(
        rs_type=RS_FP,
        rob_tag=tag,
        op=OP_FMADD_D,
        src1_ready=True,
        src1_value=0x3FF0000000000000,  # 1.0 double
        src2_ready=True,
        src2_value=0x4000000000000000,  # 2.0 double
        src3_ready=False,
        src3_tag=producer_tag,  # Waiting on producer
        rm=fma_rm,
    )
    model.rs_dispatch(
        rs_type=RS_FP,
        rob_tag=tag,
        op=OP_FMADD_D,
        src1_ready=True,
        src1_value=0x3FF0000000000000,
        src2_ready=True,
        src2_value=0x4000000000000000,
        src3_ready=False,
        src3_tag=producer_tag,
        rm=fma_rm,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    assert dut_if.rs_count_for(RS_FP) == 1

    dut_if.set_fu_ready(RS_FP, True)
    await Timer(1, unit="ps")
    assert not dut_if.rs_issue_valid_for(RS_FP), "Should not issue without src3"

    # CDB wakes src3 (also marks producer done in ROB)
    dut_if.drive_cdb_broadcast(tag=producer_tag, value=0x4008000000000000)  # 3.0 double
    model.cdb_snoop(tag=producer_tag, value=0x4008000000000000)
    await dut_if.step()
    dut_if.clear_cdb_broadcast()

    issue = await wait_for_rs_issue(dut_if, RS_FP, max_cycles=6)
    model_issue = model.rs_try_issue(rs_type=RS_FP, fu_ready=True)
    assert issue["valid"], "FP_RS should issue after src3 CDB wakeup"
    assert model_issue is not None
    assert issue["rob_tag"] == tag
    assert issue["rm"] == fma_rm, f"Rounding mode mismatch: {issue['rm']} != {fma_rm}"
    assert issue["src1_value"] == 0x3FF0000000000000
    assert issue["src2_value"] == 0x4000000000000000
    assert issue["src3_value"] == 0x4008000000000000

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_mixed_dispatch_and_issue_across_rs(dut: Any) -> None:
    """Dispatch to multiple RS types, issue from each independently."""
    cocotb.log.info("=== Test: Mixed Dispatch and Issue Across RS ===")
    dut_if, model = await setup_test(dut)

    # Dispatch instructions to INT_RS and MEM_RS with sources ready
    req_int = make_int_req(pc=0x1000, rd=1)
    tag_int = await dut_if.dispatch(req_int)
    model.dispatch(req_int)

    dut_if.drive_rs_dispatch(
        rs_type=RS_INT,
        rob_tag=tag_int,
        op=0x01,
        src1_ready=True,
        src1_value=0xAA,
        src2_ready=True,
        src2_value=0xBB,
        src3_ready=True,
    )
    model.rs_dispatch(
        rs_type=RS_INT,
        rob_tag=tag_int,
        op=0x01,
        src1_ready=True,
        src1_value=0xAA,
        src2_ready=True,
        src2_value=0xBB,
        src3_ready=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    req_mem = make_int_req(pc=0x1004, rd=2)
    tag_mem = await dut_if.dispatch(req_mem)
    model.dispatch(req_mem)

    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_mem,
        op=0x02,
        src1_ready=True,
        src1_value=0xCC,
        src2_ready=True,
        src2_value=0xDD,
        src3_ready=True,
        is_fp_mem=True,
        mem_size=2,
        mem_signed=True,
    )
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_mem,
        op=0x02,
        src1_ready=True,
        src1_value=0xCC,
        src2_ready=True,
        src2_value=0xDD,
        src3_ready=True,
        is_fp_mem=True,
        mem_size=2,
        mem_signed=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # Issue from INT_RS only (MEM_RS fu_ready=0)
    dut_if.set_fu_ready(RS_INT, True)
    dut_if.set_fu_ready(RS_MEM, False)
    await dut_if.step()  # issue_fire loads stage2 register
    await Timer(1, unit="ps")

    int_issue = dut_if.read_rs_issue_for(RS_INT)
    assert int_issue["valid"], "INT_RS should issue"
    assert int_issue["rob_tag"] == tag_int
    assert int_issue["op"] == 0x01

    mem_issue = dut_if.read_rs_issue_for(RS_MEM)
    assert not mem_issue["valid"], "MEM_RS should not issue (fu_ready=0)"

    model.rs_try_issue(rs_type=RS_INT, fu_ready=True)

    await dut_if.step()
    assert dut_if.rs_empty_for(RS_INT), "INT_RS should be empty after issue"
    assert dut_if.rs_count_for(RS_MEM) == 1, "MEM_RS should still have 1 entry"

    dut_if.set_fu_ready(RS_MEM, True)
    await dut_if.step()  # issue_fire loads stage2 register
    await Timer(1, unit="ps")

    mem_issue = dut_if.read_rs_issue_for(RS_MEM)
    model_mem_issue = model.rs_try_issue(rs_type=RS_MEM, fu_ready=True)
    assert mem_issue["valid"], "MEM_RS should issue now"
    assert mem_issue["rob_tag"] == tag_mem
    assert mem_issue["is_fp_mem"], "is_fp_mem should be set"
    assert mem_issue["mem_size"] == 2
    assert mem_issue["mem_signed"], "mem_signed should be set"
    assert model_mem_issue is not None

    await dut_if.step()
    assert dut_if.rs_empty_for(RS_MEM), "MEM_RS should be empty after issue"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_random_multi_rs_dispatch_execute_commit(dut: Any) -> None:
    """Check MEM and FP issue, dual retirement, flushes and a bounded drain."""
    await _random_dispatch_execute_commit(dut, (RS_MEM, RS_FP), 300)


@cocotb.test()
async def test_multi_fu_arbitration_contention(dut: Any) -> None:
    """The two highest-priority completions win CDB grants; the third retries."""
    cocotb.log.info("=== Test: Multi-FU Arbitration Contention ===")
    dut_if, model = await setup_test(dut)

    # Allocate 3 instructions for contention test
    req_a = make_int_req(pc=0x1000, rd=1)
    tag_a = await dut_if.dispatch(req_a)
    model.dispatch(req_a)

    req_b = make_int_req(pc=0x1004, rd=2)
    tag_b = await dut_if.dispatch(req_b)
    model.dispatch(req_b)

    req_c = make_int_req(pc=0x1008, rd=3)
    tag_c = await dut_if.dispatch(req_c)
    model.dispatch(req_c)

    # Drive three FU completions at once (FP_ADD, FP_MUL, FP_DIV).
    # Arbiter priority among them: FP_DIV (slot 6) > FP_MUL (5) > FP_ADD (4).
    # FU_MEM (slot 3) is driven internally by the LQ adapter.
    # tag_a (the head) goes to the lowest-priority FU (FP_ADD) so it
    # completes last and the ROB cannot commit during the arbitration.
    dut_if.drive_fu_complete(FU_FP_ADD, tag=tag_a, value=0xAAAA)
    dut_if.drive_fu_complete(FU_FP_MUL, tag=tag_b, value=0xBBBB)
    dut_if.drive_fu_complete(FU_FP_DIV, tag=tag_c, value=0xCCCC)
    await Timer(1, unit="ps")

    # Round 1: 2-wide CDB grants the top two contenders: FP_DIV on lane 0
    # (highest priority) and FP_MUL on lane 1. FP_ADD loses and must retry.
    cdb = dut_if.read_cdb_output()
    grant = dut_if.read_cdb_grant()
    assert cdb.valid, "CDB should be valid with 3 FUs completing"
    assert cdb.tag == tag_c, (
        f"FP_DIV should win lane 0, got tag={cdb.tag} expected={tag_c}"
    )
    assert cdb.value == 0xCCCC
    assert (grant >> FU_FP_DIV) & 1, "FP_DIV grant should be set (lane 0)"
    assert (grant >> FU_FP_MUL) & 1, "FP_MUL grant should be set (lane 1)"
    assert not ((grant >> FU_FP_ADD) & 1), "FP_ADD should not be granted (lost)"

    # Model: both lane winners (FP_DIV + FP_MUL) complete this cycle.
    model.fu_complete(FU_FP_DIV, tag=tag_c, value=0xCCCC)
    model.fu_complete(FU_FP_MUL, tag=tag_b, value=0xBBBB)

    # Register the arbiter results on the CDB.
    await dut_if.step()

    # Clear both granted FUs (FP_DIV, FP_MUL); re-drive only FP_ADD (the loser).
    dut_if.clear_fu_complete(FU_FP_DIV)
    dut_if.clear_fu_complete(FU_FP_MUL)
    dut_if.drive_fu_complete(FU_FP_ADD, tag=tag_a, value=0xAAAA)
    await Timer(1, unit="ps")

    # Round 2: FP_ADD is the only contender and wins lane 0.
    cdb = dut_if.read_cdb_output()
    assert cdb.valid
    assert cdb.tag == tag_a, (
        f"FP_ADD should win now, got tag={cdb.tag} expected={tag_a}"
    )
    assert cdb.value == 0xAAAA

    model.fu_complete(FU_FP_ADD, tag=tag_a, value=0xAAAA)
    await dut_if.step()
    dut_if.clear_fu_complete(FU_FP_ADD)

    # All three entries are done. Commit in order.
    for expected_tag in [tag_a, tag_b, tag_c]:
        commit = await wait_for_commit(dut_if)
        model.try_commit()
        assert commit["valid"] and commit["tag"] == expected_tag, (
            f"Expected commit tag={expected_tag}, got {commit['tag']}"
        )

    cocotb.log.info("=== Test Passed ===")


# =============================================================================
# Integrated FU Pipeline Tests (ALU shim, MUL/DIV shim end-to-end)
# =============================================================================


@cocotb.test()
async def test_alu_shim_end_to_end(dut: Any) -> None:
    """ADD dispatched to INT_RS completes through ALU shim -> CDB -> ROB commit."""
    cocotb.log.info("=== Test: ALU Shim End-to-End ===")
    dut_if, model = await setup_test(dut)

    req = make_int_req(pc=0x1000, rd=5)
    tag = await dut_if.dispatch(req)
    model.dispatch(req)

    # Dispatch to INT_RS: ADD with src1=100, src2=42, both ready
    src1_val = 100
    src2_val = 42
    expected_result = (src1_val + src2_val) & 0xFFFFFFFF
    dut_if.drive_rs_dispatch(
        rs_type=RS_INT,
        rob_tag=tag,
        op=OP_ADD,
        src1_ready=True,
        src1_value=src1_val,
        src2_ready=True,
        src2_value=src2_val,
        src3_ready=True,
    )
    model.rs_dispatch(
        rs_type=RS_INT,
        rob_tag=tag,
        op=OP_ADD,
        src1_ready=True,
        src1_value=src1_val,
        src2_ready=True,
        src2_value=src2_val,
        src3_ready=True,
    )
    # Enable INT_RS FU ready so the ADD issues as soon as it is resident
    dut_if.set_fu_ready(RS_INT, True)
    await dut_if.step()  # dispatch writes the RS entry
    dut_if.clear_rs_dispatch()
    await dut_if.step()  # stage2 valid -> ALU produces result combinationally

    # ALU is single-cycle: result appears on CDB combinationally at this
    # falling edge (same cycle as stage2 valid). Read before next rising edge
    # consumes it.
    cdb = dut_if.read_cdb_output()
    assert cdb.valid, "ALU result should be on CDB same cycle as issue"
    assert cdb.tag == tag, f"CDB tag mismatch: got {cdb.tag}, expected {tag}"
    assert cdb.value == expected_result, (
        f"ALU ADD result mismatch: got {cdb.value:#x}, expected {expected_result:#x}"
    )
    # One dispatch cycle allocates the ADD once, so no second copy waits in
    # INT_RS to broadcast the tag again after the entry commits.
    assert dut_if.rs_empty_for(RS_INT), "INT_RS should hold no second copy of the ADD"

    model.fu_complete(FU_ALU, tag=tag, value=expected_result)

    # Wait for commit (ROB latches CDB on next rising edge, then commits)
    commit = await wait_for_commit(dut_if)
    model.try_commit()
    assert commit["tag"] == tag
    assert commit["value"] == expected_result

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_mul_shim_end_to_end(dut: Any) -> None:
    """MUL dispatched to MUL_RS completes through multiplier -> CDB -> ROB commit."""
    cocotb.log.info("=== Test: MUL Shim End-to-End ===")
    dut_if, model = await setup_test(dut)

    req = make_int_req(pc=0x2000, rd=7)
    tag = await dut_if.dispatch(req)
    model.dispatch(req)

    # Dispatch to MUL_RS: MUL with src1=7, src2=13
    # MUL result = 7 * 13 = 91
    src1_val = 7
    src2_val = 13
    expected_result = (src1_val * src2_val) & 0xFFFFFFFF
    dut_if.drive_rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag,
        op=OP_MUL,
        src1_ready=True,
        src1_value=src1_val,
        src2_ready=True,
        src2_value=src2_val,
        src3_ready=True,
    )
    model.rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag,
        op=OP_MUL,
        src1_ready=True,
        src1_value=src1_val,
        src2_ready=True,
        src2_value=src2_val,
        src3_ready=True,
    )
    dut_if.set_fu_ready(RS_MUL, True)
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # The low product takes four cycles. Wait for the CDB broadcast.
    cdb = await wait_for_cdb(dut_if, max_cycles=10)
    assert cdb.tag == tag, f"CDB tag mismatch: got {cdb.tag}, expected {tag}"
    assert cdb.value == expected_result, (
        f"MUL result mismatch: got {cdb.value:#x}, expected {expected_result:#x}"
    )

    model.fu_complete(FU_MUL, tag=tag, value=expected_result)

    commit = await wait_for_commit(dut_if)
    model.try_commit()
    assert commit["tag"] == tag
    assert commit["value"] == expected_result

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_div_shim_end_to_end(dut: Any) -> None:
    """DIV completes through the XLEN-scaled divider, CDB, and ROB."""
    cocotb.log.info("=== Test: DIV Shim End-to-End ===")
    dut_if, model = await setup_test(dut)

    req = make_int_req(pc=0x3000, rd=10)
    tag = await dut_if.dispatch(req)
    model.dispatch(req)

    # Dispatch to MUL_RS: DIVU with src1=100, src2=7
    # DIVU result = 100 / 7 = 14 (unsigned integer division)
    src1_val = 100
    src2_val = 7
    expected_quotient = src1_val // src2_val  # 14
    dut_if.drive_rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag,
        op=OP_DIVU,
        src1_ready=True,
        src1_value=src1_val,
        src2_ready=True,
        src2_value=src2_val,
        src3_ready=True,
    )
    model.rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag,
        op=OP_DIVU,
        src1_ready=True,
        src1_value=src1_val,
        src2_ready=True,
        src2_value=src2_val,
        src3_ready=True,
    )
    dut_if.set_fu_ready(RS_MUL, True)
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # Wait for the radix-16 divider completion within DIV_CDB_TIMEOUT_CYCLES.
    cdb = await wait_for_cdb(dut_if, max_cycles=DIV_CDB_TIMEOUT_CYCLES)
    assert cdb.tag == tag, f"CDB tag mismatch: got {cdb.tag}, expected {tag}"
    assert cdb.value == expected_quotient, (
        f"DIVU result mismatch: got {cdb.value:#x}, expected {expected_quotient:#x}"
    )

    model.fu_complete(FU_DIV, tag=tag, value=expected_quotient)

    commit = await wait_for_commit(dut_if)
    model.try_commit()
    assert commit["tag"] == tag
    assert commit["value"] == expected_quotient

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_integrated_fu_back_to_back(dut: Any) -> None:
    """An ADD dispatched after a MUL (4-cycle default, 6 if MUL_LOW_EARLY=0) broadcasts first.

    Both instructions still commit in ROB order.
    """
    cocotb.log.info("=== Test: Integrated FU Back-to-Back ===")
    dut_if, model = await setup_test(dut)

    dut_if.set_fu_ready(RS_INT, True)
    dut_if.set_fu_ready(RS_MUL, True)

    # Dispatch instruction A: MUL (4-cycle default, 6 when MUL_LOW_EARLY=0; issues first)
    req_a = make_int_req(pc=0x4000, rd=1)
    tag_a = await dut_if.dispatch(req_a)
    model.dispatch(req_a)
    dut_if.drive_rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag_a,
        op=OP_MUL,
        src1_ready=True,
        src1_value=6,
        src2_ready=True,
        src2_value=9,
        src3_ready=True,
    )
    model.rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag_a,
        op=OP_MUL,
        src1_ready=True,
        src1_value=6,
        src2_ready=True,
        src2_value=9,
        src3_ready=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    expected_mul = (6 * 9) & 0xFFFFFFFF  # 54

    # Dispatch instruction B: ADD (1-cycle latency)
    req_b = make_int_req(pc=0x4004, rd=2)
    tag_b = await dut_if.dispatch(req_b)
    model.dispatch(req_b)
    dut_if.drive_rs_dispatch(
        rs_type=RS_INT,
        rob_tag=tag_b,
        op=OP_ADD,
        src1_ready=True,
        src1_value=0x1000,
        src2_ready=True,
        src2_value=0x2000,
        src3_ready=True,
    )
    model.rs_dispatch(
        rs_type=RS_INT,
        rob_tag=tag_b,
        op=OP_ADD,
        src1_ready=True,
        src1_value=0x1000,
        src2_ready=True,
        src2_value=0x2000,
        src3_ready=True,
    )
    await dut_if.step()  # dispatch writes the ADD's RS entry
    dut_if.clear_rs_dispatch()
    expected_add = 0x3000

    await dut_if.step()  # stage2 valid -> ALU produces result combinationally

    # ALU result is combinational: read the CDB at the current falling edge
    cdb = dut_if.read_cdb_output()
    assert cdb.valid, "ADD result should be on CDB same cycle as issue"
    assert cdb.tag == tag_b, f"Expected ADD tag={tag_b}, got {cdb.tag}"
    assert cdb.value == expected_add, (
        f"ADD result: got {cdb.value:#x}, expected {expected_add:#x}"
    )
    model.fu_complete(FU_ALU, tag=tag_b, value=expected_add)

    # Wait for MUL result on CDB (4-cycle default, 6 when MUL_LOW_EARLY=0). The ADD was
    # dispatched once, so the next broadcast is the MUL, not a second copy of the ADD.
    cdb = await wait_for_cdb(dut_if, max_cycles=10)
    assert cdb.tag == tag_a, f"Expected MUL tag={tag_a}, got {cdb.tag}"
    assert cdb.value == expected_mul, (
        f"MUL result: got {cdb.value:#x}, expected {expected_mul:#x}"
    )
    model.fu_complete(FU_MUL, tag=tag_a, value=expected_mul)

    # Commit both in ROB order (MUL first since it was dispatched first)
    commit_a = await wait_for_commit(dut_if)
    model.try_commit()
    assert commit_a["tag"] == tag_a, f"Expected tag_a={tag_a}, got {commit_a['tag']}"

    commit_b = await wait_for_commit(dut_if)
    model.try_commit()
    assert commit_b["tag"] == tag_b, f"Expected tag_b={tag_b}, got {commit_b['tag']}"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_integrated_fu_flush_inflight(dut: Any) -> None:
    """Flush while MUL operation is in-flight suppresses stale results."""
    cocotb.log.info("=== Test: Integrated FU Flush In-Flight ===")
    dut_if, model = await setup_test(dut)

    dut_if.set_fu_ready(RS_MUL, True)

    # Dispatch a MUL operation (4-cycle default, 6 when MUL_LOW_EARLY=0)
    req = make_int_req(pc=0x5000, rd=3)
    tag = await dut_if.dispatch(req)
    model.dispatch(req)
    dut_if.drive_rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag,
        op=OP_MUL,
        src1_ready=True,
        src1_value=10,
        src2_ready=True,
        src2_value=20,
        src3_ready=True,
    )
    model.rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag,
        op=OP_MUL,
        src1_ready=True,
        src1_value=10,
        src2_ready=True,
        src2_value=20,
        src3_ready=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # Wait 2 cycles (multiplier is mid-pipeline), then flush
    await dut_if.step()
    await dut_if.step()
    dut_if.drive_flush_all()
    model.flush_all()
    await dut_if.step()
    dut_if.clear_flush_all()

    # Wait enough cycles for the multiplier to finish (it runs to completion
    # internally, but the shim should suppress the result)
    for _ in range(10):
        await dut_if.step()
        cdb = dut_if.read_cdb_output()
        assert not cdb.valid, (
            f"Stale MUL result leaked to CDB after flush: tag={cdb.tag}"
        )

    assert dut_if.rob_empty, "ROB should be empty after flush"
    assert dut_if.rs_empty_for(RS_MUL), "MUL_RS should be empty after flush"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_integrated_fu_partial_flush_inflight(dut: Any) -> None:
    """Partial flush (i_flush_en) suppresses in-flight MUL while older entry survives."""
    cocotb.log.info("=== Test: Integrated FU Partial Flush In-Flight ===")
    dut_if, model = await setup_test(dut)

    dut_if.set_fu_ready(RS_MUL, True)

    # Instruction A (tag 0): older, survives the partial flush. ROB-only, no
    # RS entry. It completes later through the external FP_ADD slot.
    req_a = make_int_req(pc=0x6000, rd=1)
    tag_a = await dut_if.dispatch(req_a)
    model.dispatch(req_a)

    # Instruction B (tag 1): younger, flushed. Dispatched to MUL_RS as a MUL
    # (6-cycle multiplier).
    req_b = make_int_req(pc=0x6004, rd=2)
    tag_b = await dut_if.dispatch(req_b)
    model.dispatch(req_b)
    dut_if.drive_rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag_b,
        op=OP_MUL,
        src1_ready=True,
        src1_value=11,
        src2_ready=True,
        src2_value=13,
        src3_ready=True,
    )
    model.rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag_b,
        op=OP_MUL,
        src1_ready=True,
        src1_value=11,
        src2_ready=True,
        src2_value=13,
        src3_ready=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # Wait until tag_b is midway through the multiply pipeline.
    await dut_if.step()
    await dut_if.step()

    # Partial flush: flush_tag = tag_a (0). Everything younger than tag_a
    # (i.e., tag_b = 1) should be flushed. Tag_a itself survives.
    # head_tag is 0 (tag_a), so is_younger(1, 0, 0) = (1-0) > (0-0) = true.
    dut_if.drive_flush_en(flush_tag=tag_a)
    # Update model: partial flush of ROB and all RS (no RAT checkpoint needed)
    model.rob.flush_partial(tag_a)
    for rs in model._all_rs():
        rs.partial_flush(tag_a, model.rob.head_idx)
    await dut_if.step()
    dut_if.clear_flush_en()

    # Wait for multiplier to finish (it runs to completion internally,
    # but the shim should suppress the result via partial flush tracking).
    for _ in range(10):
        await dut_if.step()
        cdb = dut_if.read_cdb_output()
        assert not cdb.valid, (
            f"Stale MUL result leaked to CDB after partial flush: tag={cdb.tag}"
        )

    # Tag_a (older) should still be in ROB and valid
    assert not dut_if.rob_empty, "ROB should still have tag_a"
    assert dut_if.rob_count == 1, f"Expected 1 ROB entry, got {dut_if.rob_count}"

    # Complete tag_a via the external FP_ADD slot (slot 3 is the internal LQ)
    dut_if.drive_fu_complete(FU_FP_ADD, tag=tag_a, value=0xBEEF)
    model.fu_complete(FU_FP_ADD, tag=tag_a, value=0xBEEF)
    await dut_if.step()
    dut_if.clear_fu_complete(FU_FP_ADD)

    commit = await wait_for_commit(dut_if)
    model.try_commit()
    assert commit["tag"] == tag_a, f"Expected commit tag={tag_a}, got {commit['tag']}"
    assert commit["value"] == 0xBEEF
    assert bool(dut_if.rob_empty), "ROB should be empty after committing tag_a"

    cocotb.log.info("=== Test Passed ===")


# =============================================================================
# Load Queue Integration Tests
# =============================================================================


async def snapshot_sq_wait_counters(dut_if: TomasuloInterface) -> dict[int, int]:
    """Capture the wrapper counters and return them by profiling index."""
    dut = dut_if.dut
    dut.i_perf_snapshot_capture.value = 1
    await dut_if.step()
    dut.i_perf_snapshot_capture.value = 0
    await dut_if.step()

    counters = {}
    for index in (63, 85, 86, 90, 92, 93):
        dut.i_perf_counter_select.value = index - 42
        await Timer(1, unit="ps")
        counters[index] = int(dut.o_perf_counter_data.value)
    return counters


async def dispatch_sq_wait_load(dut_if: TomasuloInterface, addr: int, rd: int) -> int:
    """Allocate and dispatch a load that the ROB classifies as MEM_RS."""
    tag = await dut_if.dispatch(
        AllocationRequest(
            pc=0x3000 + 4 * rd, rs_type=RS_MEM, dest_reg=rd, dest_valid=True
        )
    )
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag,
        op=OP_LW,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src3_ready=True,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    return tag


@cocotb.test()
@cocotb.parametrize(trial=["known", "back_to_back", "empty", "resumed"])
async def test_sq_wait_perf_known(dut: Any, trial: str) -> None:
    """Known older addresses yield zero disambiguation waits."""
    dut_if, _ = await setup_test(dut)
    dut_if.set_fu_ready(RS_MEM, True)
    store_addr = 0x2000
    if trial != "empty":
        store_tag = await dut_if.dispatch(make_store_req())
        await issue_sw_via_mem_rs(dut_if, store_tag, store_addr, store_data=1)
        commit = await wait_for_commit(dut_if)
        assert commit["tag"] == store_tag
        for _ in range(12):
            write = dut_if.read_sq_mem_write()
            if write["en"]:
                assert write["addr"] == store_addr
                break
            await dut_if.step()
        else:
            raise TimeoutError("committed store did not launch")
        # Withhold write completion so the retired non-aliasing store remains
        # in the SQ while the load is at the ROB head.
        await dut_if.step()
        assert dut_if.sq_count == 1 and not dut_if.sq_committed_empty
        assert int(dut.u_sq.sq_addr_valid.value) != 0

    assert not dut.sq_check_capture_valid.value
    before = await snapshot_sq_wait_counters(dut_if)
    assert not dut.sq_all_older_addrs_known.value, "SQ check port must start idle"

    # Queue the loads before enabling MEM_RS issue.
    dut_if.set_fu_ready(RS_MEM, False)
    addrs = [0x3000, 0x3100] if trial == "back_to_back" else [0x3000]
    tags = [
        await dispatch_sq_wait_load(dut_if, addr, rd)
        for rd, addr in enumerate(addrs, 5)
    ]
    dut_if.set_fu_ready(RS_MEM, True)

    phase1 = []
    requests = []
    for _ in range(30):
        await Timer(1, unit="ps")
        if dut.sq_check_valid.value and not dut.u_lq.sq_check_phase2.value:
            probe_tag = int(dut.u_lq.sq_check_rob_tag_q.value)
            phase1.append((probe_tag, bool(dut.sq_all_older_addrs_known.value)))
            if probe_tag == tags[0]:
                assert int(dut.o_head_tag.value) == probe_tag
            if trial == "resumed":
                # Stop the probe after phase 2 arms but before the load
                # launches. An idle capture edge clears the SQ result.
                await dut_if.step()
                assert dut.u_lq.sq_check_phase2.value
                assert dut.sq_all_older_addrs_known.value
                dut.i_slow_write_inflight.value = 1
                await Timer(1, unit="ps")
                assert not dut.sq_check_capture_valid.value
                await dut_if.step()
                assert dut.u_lq.sq_check_phase2.value
                assert not dut.sq_all_older_addrs_known.value
                dut.i_slow_write_inflight.value = 0
                await Timer(1, unit="ps")
                assert dut.sq_check_valid.value

        request = dut_if.read_lq_mem_request()
        await dut_if.step()
        dut_if.clear_lq_mem_response()
        if request["en"]:
            requests.append(request["addr"])
            dut_if.drive_lq_mem_response(0x1234)
        if dut_if.rob_empty:
            break
    assert dut_if.rob_empty and requests == addrs
    assert dut_if.sq_count == int(trial != "empty")
    expected_phase1 = [] if trial == "empty" else [(tags[0], False)]
    if trial == "back_to_back":
        expected_phase1.append((tags[1], True))
    assert phase1 == expected_phase1, f"phase-1 probes (tag, previous result): {phase1}"

    after = await snapshot_sq_wait_counters(dut_if)
    delta = {index: after[index] - before[index] for index in before}
    cocotb.log.info("%s counter deltas %s", trial, delta)
    assert delta[86] == delta[90] + delta[92] + delta[93], delta
    sq_wait_cycles = {"empty": 0, "resumed": 2}.get(trial, 1)
    assert (delta[63], delta[85], delta[92]) == (0, 0, sq_wait_cycles), delta


@cocotb.test()
async def test_sq_wait_perf_delayed(dut: Any) -> None:
    """Charge one cycle per unknown result captured for the waiting load."""
    dut_if, _ = await setup_test(dut)
    dut_if.set_fu_ready(RS_MEM, True)
    dut_if.set_commit_hold(True)
    producer = await dut_if.dispatch(make_int_req(rd=1))
    store_tag = await dut_if.dispatch(make_store_req(pc=0x1004))
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=store_tag,
        op=OP_SW,
        src1_ready=False,
        src1_tag=producer,
        src2_ready=True,
        src2_value=1,
        src3_ready=True,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    before = await snapshot_sq_wait_counters(dut_if)
    assert dut_if.sq_count == 1 and not int(dut.u_sq.sq_addr_valid.value)

    load_addr = 0x3000
    load_tag = await dispatch_sq_wait_load(dut_if, load_addr, rd=5)
    for _ in range(12):
        if dut.sq_check_valid.value:
            break
        await dut_if.step()
    else:
        raise TimeoutError("load did not start its SQ check")
    assert int(dut.u_lq.sq_check_rob_tag_q.value) == load_tag
    assert not dut.u_lq.sq_check_phase2.value
    await dut_if.step()

    # The first probe sampled an unresolved store. Subsequent probes sample the
    # SQ entry's address-valid bit, which becomes visible to the LQ one edge later.
    addr_known_at_capture = False
    unknown_cycles = 0
    for cycle in range(24):
        request = dut_if.read_lq_mem_request()
        if request["en"]:
            assert addr_known_at_capture and request["addr"] == load_addr
            break
        assert not addr_known_at_capture and dut.sq_check_valid.value
        assert dut.u_lq.sq_check_phase2.value
        unknown_cycles += 1
        if cycle == 4:
            # RVY: the store's base is a capability, which the FP lanes do
            # not carry, so the producer completes on the divider's slot.
            dut_if.drive_fu_complete(
                FU_DIV if RVY else FU_FP_ADD, tag=producer, value=ybase(0x2000)
            )
        addr_known_at_capture = bool(int(dut.u_sq.sq_addr_valid.value))
        await dut_if.step()
        dut_if.clear_fu_complete(FU_DIV if RVY else FU_FP_ADD)
    else:
        raise TimeoutError("load did not launch after the store address resolved")
    assert unknown_cycles >= 5
    await dut_if.step()
    dut_if.drive_lq_mem_response(0x1234)
    cdb = await wait_for_cdb(dut_if)
    dut_if.clear_lq_mem_response()
    assert cdb.tag == load_tag and cdb.value == 0x1234

    after = await snapshot_sq_wait_counters(dut_if)
    delta = {index: after[index] - before[index] for index in before}
    cocotb.log.info(
        "delayed counter deltas %s, %d unknown cycles", delta, unknown_cycles
    )
    assert (delta[63], delta[85], delta[92]) == (unknown_cycles, 0, 0), (
        f"counter deltas {delta}, expected {unknown_cycles} unknown cycles"
    )


@cocotb.test()
async def test_lq_end_to_end_lw(dut: Any) -> None:
    """LW sign-extends a word with bit 31 set on the CDB and at commit."""
    await _check_lq_word_extension(dut, signed=True)


@cocotb.test()
async def test_lq_end_to_end_lwu(dut: Any) -> None:
    """LWU zero-extends a word with bit 31 set on the CDB and at commit."""
    await _check_lq_word_extension(dut, signed=False)


async def _check_lq_word_extension(dut: Any, *, signed: bool) -> None:
    dut_if, model = await setup_test(dut)

    dut_if.set_fu_ready(RS_MEM, True)

    # Dispatch the load to the ROB (rd=5, dest_valid=True)
    req = make_int_req(pc=0x2000, rd=5)
    tag = await dut_if.dispatch(req)
    model.dispatch(req)

    # Dispatch to MEM_RS with src1 ready (base address) and immediate
    base_addr = 0x1000
    imm = 0x10
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag,
        op=OP_LW,
        src1_ready=True,
        src1_value=ybase(base_addr),
        src2_ready=True,
        src3_ready=True,
        imm=imm,
        use_imm=True,
        mem_size=2,  # MEM_SIZE_WORD
        mem_signed=signed,
    )
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag,
        op=OP_LW,
        src1_ready=True,
        src1_value=ybase(base_addr),
        src2_ready=True,
        src3_ready=True,
        imm=imm,
        use_imm=True,
        mem_size=2,
        mem_signed=signed,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # MEM_RS should issue after operands ready
    for _ in range(3):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            break
        await dut_if.step()
    assert issue["valid"], "MEM_RS should have issued"
    assert issue["rob_tag"] == tag

    # After RS issue, the LQ should have received the address update
    # Wait for the LQ to present the SQ check
    await dut_if.step()
    dut_if.set_fu_ready(RS_MEM, False)  # Only needed one issue

    # SQ is empty, so internal disambiguation resolves immediately:
    # all_older_addrs_known=1, no match -> LQ proceeds to memory.
    expected_addr = (base_addr + imm) & 0xFFFFFFFF

    for _ in range(5):
        mem_req = dut_if.read_lq_mem_request()
        if mem_req["en"]:
            break
        await dut_if.step()

    assert mem_req["en"], "LQ should issue memory read"
    assert mem_req["addr"] == expected_addr

    # Accept the request, then pulse the response while polling for CDB.
    mem_data = 0xDEAD_BEEF
    await dut_if.step()
    dut_if.drive_lq_mem_response(mem_data)
    cdb = await wait_for_cdb(dut_if)
    dut_if.clear_lq_mem_response()
    expected_value = sext_word_to_xlen(mem_data) if signed else mem_data
    assert cdb.tag == tag, f"CDB tag={cdb.tag} expected={tag}"
    assert cdb.value == expected_value, (
        f"CDB value={cdb.value:#x} expected={expected_value:#x}"
    )

    commit = await wait_for_commit(dut_if)
    assert commit["tag"] == tag
    assert commit["value"] == expected_value
    assert dut_if.rob_empty

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_held_load_and_immediate_refill(dut: Any) -> None:
    """Repeat the stalled tag, then announce the next load on release."""
    iface, _ = await setup_test(dut)
    iface.set_fu_ready(RS_MEM)
    for tag in range(2):
        iface.drive_rs_dispatch(
            RS_MEM,
            rob_tag=tag,
            op=OP_LW,
            src1_ready=True,
            src1_value=ybase(0x8000_1000 + 64 * tag),
            src2_ready=True,
            src3_ready=True,
            use_imm=True,
            mem_size=2,
            mem_signed=True,
        )
        req = AllocationRequest(
            pc=4 * tag, rs_type=RS_MEM, dest_valid=True, dest_reg=tag + 1
        )
        assert await iface.dispatch(req) == tag
    iface.clear_rs_dispatch()
    iface.set_fu_ready(RS_MEM, False)
    lq = dut.u_lq
    for _ in range(4):
        await Timer(1, unit="ps")
        assert not iface.rs_issue_valid_for(RS_MEM)
        assert lq.i_pre_issue_needs_lq.value and int(lq.i_pre_issue_rob_tag.value) == 0
        assert int(lq.addr_update_pre_match_q.value) == 1
        await iface.step()
    iface.set_fu_ready(RS_MEM)
    await Timer(1, unit="ps")
    assert iface.rs_issue_valid_for(RS_MEM)
    assert int(lq.addr_update_pre_match_q.value) == 1 and lq.sq_check_capture.value
    assert int(lq.issue_mem_rob_tag.value) == 0
    assert lq.i_pre_issue_needs_lq.value and int(lq.i_pre_issue_rob_tag.value) == 1
    await iface.step()
    assert iface.rs_issue_valid_for(RS_MEM)
    assert iface.read_rs_issue_for(RS_MEM)["rob_tag"] == 1
    assert int(lq.addr_update_pre_match_q.value) == 2


@cocotb.test()
async def test_lq_load_after_store_drain_through_wrapper(dut: Any) -> None:
    """Same-address SW then LW: the store commits and drains, then the load reads memory."""
    cocotb.log.info("=== Test: LQ Load After Store Drain Through Wrapper ===")
    dut_if, model = await setup_test(dut)

    dut_if.set_fu_ready(RS_MEM, True)

    base_addr = 0x2000
    imm = 0x4
    store_data = 0xCAFE_BABE
    expected_addr = (base_addr + imm) & 0xFFFF_FFFF

    # --- Step 1: Dispatch SW to ROB (is_store, no dest) ---
    req_sw = make_store_req(pc=0x3000)
    tag_sw = await dut_if.dispatch(req_sw)
    model.dispatch(req_sw)

    # --- Step 2: Dispatch SW to MEM_RS (allocates SQ entry) ---
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_sw,
        op=OP_SW,
        src1_ready=True,
        src1_value=ybase(base_addr),
        src2_ready=True,
        src2_value=store_data,
        src3_ready=True,
        imm=imm,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_sw,
        op=OP_SW,
        src1_ready=True,
        src1_value=ybase(base_addr),
        src2_ready=True,
        src2_value=store_data,
        src3_ready=True,
        imm=imm,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # --- Step 3: Wait for SW issue from MEM_RS -> addr+data update to SQ ---
    for _ in range(3):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            break
        await dut_if.step()
    assert issue["valid"], "MEM_RS should issue SW"
    assert issue["rob_tag"] == tag_sw

    # Also inject the store completion through external CDB.
    dut_if.drive_fu_complete(FU_FP_ADD, tag=tag_sw, value=0)
    await dut_if.step()
    dut_if.clear_fu_complete(FU_FP_ADD)
    commit_sw = await wait_for_commit(dut_if)
    assert commit_sw["tag"] == tag_sw

    # Drain the committed store to memory before issuing the dependent load.
    for _ in range(20):
        sq_write = dut_if.read_sq_mem_write()
        if sq_write["en"]:
            break
        await dut_if.step()
    assert sq_write["en"], "SQ should drain the committed store"
    assert sq_write["addr"] == expected_addr
    assert sq_write["data"] == wbeat(store_data)

    await dut_if.step()
    dut_if.drive_sq_mem_write_done()
    await dut_if.step()
    dut_if.clear_sq_mem_write_done()
    await dut_if.step()

    # --- Step 4: Dispatch LW to ROB (rd=7) ---
    req_lw = make_int_req(pc=0x3004, rd=7)
    tag_lw = await dut_if.dispatch(req_lw)
    model.dispatch(req_lw)

    # --- Step 5: Dispatch LW to MEM_RS (allocates LQ entry) ---
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_lw,
        op=OP_LW,
        src1_ready=True,
        src1_value=ybase(base_addr),
        src2_ready=True,
        src3_ready=True,
        imm=imm,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_lw,
        op=OP_LW,
        src1_ready=True,
        src1_value=ybase(base_addr),
        src2_ready=True,
        src3_ready=True,
        imm=imm,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # --- Step 6: Wait for LW issue from MEM_RS -> LQ addr update ---
    for _ in range(3):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            break
        await dut_if.step()
    assert issue["valid"], "MEM_RS should issue LW"
    assert issue["rob_tag"] == tag_lw

    for _ in range(10):
        mem_req = dut_if.read_lq_mem_request()
        if mem_req["en"]:
            break
        await dut_if.step()
    assert mem_req["en"], "LQ should issue after the store drains"
    assert mem_req["addr"] == expected_addr

    await dut_if.step()
    dut_if.drive_lq_mem_response(store_data)
    cdb = await wait_for_cdb(dut_if)
    dut_if.clear_lq_mem_response()
    assert cdb.tag == tag_lw, f"CDB tag={cdb.tag} expected={tag_lw}"
    assert cdb.value == sext_word_to_xlen(store_data), (
        f"CDB value={cdb.value:#x} expected={store_data:#x}"
    )

    for _ in range(20):
        if dut_if.rob_empty:
            break
        await dut_if.step()
    assert dut_if.rob_empty, "Load should retire after memory-backed completion"

    assert dut_if.rob_empty
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_sq_commit_scan_flush_race_capture_then_kill(dut: Any) -> None:
    """A full-flush forwarding capture must never affect later instructions.

    The SQ scan uses raw registered commit pulses; full flush masks only
    architectural commits. sq_check_capture_valid also omits flush, so the
    LQ must discard the captured result (load queue README, "Forwarding
    results captured on a flush cycle").

    Drive at falling edges; edge E is the following rising edge:
      edge E:    S1 commits; the commit pipeline registers its pulse and the
                 ROB head advances.
      cycle E:   Assert full flush and clear bus-busy. The architectural
                 commit is masked, but the scan still sees S1 committed.
                 L's phase-2 probe presents match=1, can_forward=1, data=S1
                 to the forwarding result register.
      edge E+1:  The register captures that result while the flush clears
                 LQ, SQ, and ROB state. The result is visible, but phase2=0
                 and the LQ is empty.
      edge E+2:  With capture disabled, match and can_forward clear.

    Keep the probe staged first by withholding S1's data, then by asserting
    i_slow_write_inflight while delivering its data and completion. The
    older S0 targets cached memory to model that slow write. Assert every
    alignment condition before the flush edge.

    After flush, require no memory traffic, commit, or CDB result for killed
    instructions. Reuse the killed ROB tag and physical queue slots; the
    new load must forward data_fresh and the new store must drain it.
    Compare the SQ-write and lane-0 CDB logs with the expected events.
    """
    cocotb.log.info("=== Test: SQ Commit-Scan Flush Race (capture-then-kill) ===")
    dut_if, model = await setup_test(dut)

    # addr_y sits in the cached tier [0x8000_0000, 0xC000_0000): its drain is
    # a slow-tier write, which is what i_slow_write_inflight models below.
    # addr_x is a plain BRAM address (non-MMIO quadrant 00, non-cached).
    addr_y = 0x8000_0100
    data_y0 = 0x0BAD_5EED
    data_y1 = 0x0BAD_F00D
    addr_x = 0x0000_2000
    data_stale = 0x5EAD_D1D1  # flushed store S1's data: must never escape
    data_fresh = 0x600D_D2D2  # post-flush store's data: must win everywhere

    dut.i_slow_write_inflight.value = 0
    dut_if.set_fu_ready(RS_MEM, True)
    dut_if.set_commit_hold(True)

    # Record SQ writes, LQ reads, and lane-0 CDB broadcasts for exact comparison.
    sq_writes: list[tuple[int, int]] = []
    lq_reads: list[int] = []
    cdb_log: list[tuple[int, int]] = []

    async def bus_monitor() -> None:
        while True:
            await FallingEdge(dut_if.clock)
            w = dut_if.read_sq_mem_write()
            if w["en"]:
                sq_writes.append((w["addr"], w["data"]))
            r = dut_if.read_lq_mem_request()
            if r["en"]:
                lq_reads.append(r["addr"])
            cdb = dut_if.read_cdb_output()
            if cdb.valid:
                cdb_log.append((cdb.tag, cdb.value & 0xFFFF_FFFF))

    cocotb.start_soon(bus_monitor())

    # ---------------------------------------------------------------------
    # Phase 0: allocate in program order: S0=0, S1=1, L=2, P2=3.
    #   S0: older store to addr_y (committed + drained before the race)
    #   S1: the store whose commit pulse the flush kills (SW addr_x)
    #   L : the younger probing load (LW addr_x)
    #   P2: ROB-only placeholder; its tag is S1's src2 producer, so waking
    #       S1's data is a plain CDB injection to a valid ROB entry.
    # ---------------------------------------------------------------------
    tag_s0 = await dut_if.dispatch(make_store_req(pc=0x9000))
    tag_s1 = await dut_if.dispatch(make_store_req(pc=0x9004))
    tag_l = await dut_if.dispatch(make_int_req(pc=0x9008, rd=7))
    tag_p2 = await dut_if.dispatch(AllocationRequest(pc=0x900C, dest_valid=False))
    assert (tag_s0, tag_s1, tag_l, tag_p2) == (
        0,
        1,
        2,
        3,
    ), f"unexpected tag layout {(tag_s0, tag_s1, tag_l, tag_p2)}"

    # ---------------------------------------------------------------------
    # Phase 1: S0 issues, commits, and drains (older committed store).
    # ---------------------------------------------------------------------
    await issue_sw_via_mem_rs(dut_if, tag_s0, addr_y, data_y0)

    # Keep commit hold low through S0's retirement edge. Raising it on seeing
    # the combinational commit would cancel retirement. S1 is not done yet;
    # re-arm the hold before delivering its completion.
    dut_if.set_commit_hold(False)
    commit_s0 = await wait_for_commit(dut_if)
    assert commit_s0["tag"] == tag_s0 and commit_s0["is_store"]

    for _ in range(10):
        if dut_if.read_sq_mem_write()["en"]:
            break
        await dut_if.step()
    w = dut_if.read_sq_mem_write()
    assert w["en"] and w["addr"] == addr_y and w["data"] == wbeat(data_y0), (
        f"S0 drain mismatch: {w}"
    )
    await dut_if.step()
    dut_if.drive_sq_mem_write_done()
    await dut_if.step()
    dut_if.clear_sq_mem_write_done()
    await dut_if.step()
    assert dut_if.sq_empty, "S0 should be drained and freed"

    # ---------------------------------------------------------------------
    # Phase 2: dispatch S1 with base ready and src2 waiting on tag_p2.
    # The early-address pipeline resolves addr_x before data arrives,
    # allowing an SQ match while can_forward remains 0.
    # ---------------------------------------------------------------------
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_s1,
        op=OP_SW,
        src1_ready=True,
        src1_value=ybase(addr_x),
        src2_ready=False,
        src2_tag=tag_p2,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # S0 drained from slot 0 and the SQ ring tail is at 1, so S1 occupies
    # physical slot 1, which the per-entry peeks below use.
    s1_slot = 1
    for _ in range(5):
        if (int(dut.u_sq.sq_addr_valid.value) >> s1_slot) & 1:
            break
        await dut_if.step()
    assert (int(dut.u_sq.sq_valid.value) >> s1_slot) & 1, "S1 not in SQ slot 1"
    assert (int(dut.u_sq.sq_addr_valid.value) >> s1_slot) & 1, (
        "S1 early address not delivered"
    )
    assert not ((int(dut.u_sq.sq_data_valid.value) >> s1_slot) & 1), (
        "S1 data must still be pending"
    )

    # ---------------------------------------------------------------------
    # Phase 3: dispatch the load and hold it in phase 2.
    # sq_can_issue is blocked by match=1; sq_do_forward by can_forward=0.
    # ---------------------------------------------------------------------
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_l,
        op=OP_LW,
        src1_ready=True,
        src1_value=ybase(addr_x),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    camped = False
    for _ in range(12):
        assert not dut_if.read_lq_mem_request()["en"], (
            "camped load must never launch to memory"
        )
        if int(dut.u_lq.sq_check_pending.value) and int(dut.u_lq.sq_check_phase2.value):
            camped = True
            break
        await dut_if.step()
    assert camped, "load never reached the staged phase-2 probe state"

    # After two cycles, check the held probe:
    # match=1 (S1 conflicts), can_forward=0 (no data), all-older-known=1.
    await dut_if.step()
    await dut_if.step()
    fwd = int(dut.sq_forward.value)
    assert (fwd >> (VAL_W + 1)) & 1, "camped probe should capture match=1"
    assert not ((fwd >> VAL_W) & 1), "camped probe must not be forwardable yet"
    assert int(dut.sq_all_older_addrs_known.value) == 1

    # ---------------------------------------------------------------------
    # Phase 4: assert slow-write bus-busy. Captures stop and forwarding
    # flags clear, but sq_check_phase2 remains set.
    # ---------------------------------------------------------------------
    dut.i_slow_write_inflight.value = 1
    await dut_if.step()
    await dut_if.step()
    assert int(dut.u_lq.sq_check_phase2.value) == 1, "phase2 must hold under bus-busy"
    fwd = int(dut.sq_forward.value)
    assert not ((fwd >> (VAL_W + 1)) & 1) and not ((fwd >> VAL_W) & 1), (
        "captures must be suppressed (and self-cleared) under bus-busy"
    )

    # While busy, wake S1's data through tag_p2. S1 issues from MEM_RS,
    # writes SQ data, and completes directly to ROB. Assert commit hold
    # first so S1 cannot retire before the flush is aligned.
    dut_if.set_commit_hold(True)
    dut_if.drive_fu_complete(FU_FP_ADD, tag=tag_p2, value=data_stale)
    await dut_if.step()
    dut_if.clear_fu_complete(FU_FP_ADD)

    ready = False
    for _ in range(12):
        await dut_if.step()
        if (
            (int(dut.u_sq.sq_data_valid.value) >> s1_slot) & 1
        ) and dut_if.rob_entry_done(tag_s1):
            ready = True
            break
    assert ready, "S1 never became data-valid + ROB-done under the blanket"

    # Wait two cycles, then check the state before releasing commit.
    await dut_if.step()
    await dut_if.step()
    assert dut_if.head_tag == tag_s1 and dut_if.head_valid and dut_if.head_done, (
        "S1 must be the done instruction at the ROB head"
    )
    assert int(dut.u_lq.sq_check_phase2.value) == 1
    assert int(dut.u_lq.sq_check_pending.value) == 1
    fwd = int(dut.sq_forward.value)
    assert not ((fwd >> (VAL_W + 1)) & 1), "captures must still be suppressed pre-race"
    assert not ((int(dut.u_sq.sq_committed.value) >> s1_slot) & 1)

    # ---------------------------------------------------------------------
    # Phase 5: the race.
    # fe(E-1): release the commit hold -> S1's combinational commit is
    #          sampled at edge E (ROB head advances; commit_bus_pipeline
    #          loads the pulse).
    # ---------------------------------------------------------------------
    dut_if.set_commit_hold(False)
    await dut_if.step()
    # fe(E): check the registered commit pulse before asserting flush.
    reg_commit = unpack_commit(int(dut.o_commit.value))
    assert (
        reg_commit["valid"] and reg_commit["tag"] == tag_s1 and reg_commit["is_store"]
    ), f"registered store-commit pulse not live at E: {reg_commit}"
    assert int(dut.commit_bus_q_valid_raw.value) == 1
    assert int(dut.sq_commit_valid.value) == 1, "arch pulse should be alive pre-kill"
    assert int(dut.sq_commit_valid_scan.value) == 1
    assert not ((int(dut.u_sq.sq_committed.value) >> s1_slot) & 1), (
        "sq_committed must still lag the pulse (the one-cycle window)"
    )

    # Assert flush_all to mask the commit pulse; drop bus-busy to enable
    # forwarding capture. Both are sampled at edge E+1.
    dut_if.drive_flush_all()
    dut.i_slow_write_inflight.value = 0
    dut_if.set_commit_hold(True)
    await Timer(1, unit="ps")

    # Check that masked commit and enabled capture overlap on this cycle.
    assert int(dut.sq_commit_valid_scan.value) == 1, "scan pulse must stay raw"
    assert int(dut.sq_commit_valid.value) == 0, "arch pulse must be comb-killed"
    assert int(dut.commit_bus_q_valid_raw.value) == 1
    reg_commit_killed = unpack_commit(int(dut.o_commit.value))
    assert not reg_commit_killed["valid"], "registered commit output must be masked"
    assert int(dut.u_lq.sq_check_phase2.value) == 1, "phase-2 probe active at flush"
    assert int(dut.u_lq.sq_check_pending.value) == 1
    assert int(dut.sq_check_capture_valid.value) == 1, (
        "capture enable must fire on the flush cycle (flush-free by design)"
    )
    assert int(dut.sq_check_valid.value) == 0, "o_sq_check_valid is flush-gated"
    assert (int(dut.u_sq.sq_valid.value) >> s1_slot) & 1, (
        "the dying store must still be scanned this cycle"
    )
    assert int(dut.u_sq.sq_forwarding_unit_inst.fwd_found_match.value) == 1
    assert int(dut.u_sq.sq_forwarding_unit_inst.fwd_can_fwd.value) == 1, (
        "the poisoned would-be-forward must be at the capture D-pins"
    )

    # ---------------------------------------------------------------------
    # Phase 6: edge E+1, where flush and capture land together.
    # ---------------------------------------------------------------------
    await dut_if.step()
    dut_if.clear_flush_all()

    fwd = int(dut.sq_forward.value)
    assert (fwd >> (VAL_W + 1)) & 1 and (fwd >> VAL_W) & 1, (
        "poisoned capture must be LATCHED at E+1 (proves the window was hit)"
    )
    assert (fwd & 0xFFFF_FFFF) == data_stale, (
        f"captured forward data {fwd & 0xFFFFFFFF:#x} != dead store data"
    )
    assert int(dut.u_lq.sq_check_phase2.value) == 0, "flush must kill phase2"
    assert int(dut.u_lq.sq_check_pending.value) == 0
    # Read the empties into a local so mypy's property narrowing does not
    # mark the later retire-wait loop unreachable.
    all_empty = dut_if.lq_empty and dut_if.sq_empty and dut_if.rob_empty
    assert all_empty, "LQ/SQ/ROB must all be empty right after the flush"
    assert not dut_if.read_sq_mem_write()["en"]

    await dut_if.step()
    fwd = int(dut.sq_forward.value)
    assert not ((fwd >> (VAL_W + 1)) & 1) and not ((fwd >> VAL_W) & 1), (
        "poison must self-clear after exactly one cycle (capture-then-kill)"
    )

    # Killed instructions must produce no CDB completion, commit, or memory traffic.
    for cycle in range(8):
        assert not dut_if.read_cdb_output().valid, (
            f"stray CDB completion {cycle} cycles after flush"
        )
        assert not unpack_commit(int(dut.o_commit.value))["valid"]
        assert not unpack_commit(int(dut.o_commit_comb.value))["valid"]
        assert not dut_if.read_sq_mem_write()["en"], "stray SQ write after flush"
        assert not dut_if.read_lq_mem_request()["en"], "stray LQ read after flush"
        assert not dut_if.read_amo_mem_write()["en"]
        await dut_if.step()

    # ---------------------------------------------------------------------
    # Phase 7: reuse tags and slots. Full flush moves the ROB tail to head
    # tag_l and resets SQ/LQ pointers. The first allocation reuses tag_l;
    # the same-address store reuses SQ slot 1 and the load reuses LQ slot 0.
    # ---------------------------------------------------------------------
    dut_if.set_commit_hold(True)
    tag_ns0 = await dut_if.dispatch(make_store_req(pc=0xA000))
    tag_ns1 = await dut_if.dispatch(make_store_req(pc=0xA004))
    tag_nl = await dut_if.dispatch(make_int_req(pc=0xA008, rd=7))
    assert tag_ns0 == tag_l, (
        f"first post-flush tag {tag_ns0} should reuse the dead load's tag {tag_l}"
    )
    assert tag_ns1 == tag_p2, f"second post-flush tag {tag_ns1} != {tag_p2}"

    await issue_sw_via_mem_rs(dut_if, tag_ns0, addr_y, data_y1)
    await issue_sw_via_mem_rs(dut_if, tag_ns1, addr_x, data_fresh)

    # New stores must occupy SQ slots 0 and 1 (slot 1 == dead S1's slot).
    assert int(dut.u_sq.sq_valid.value) == 0b11, (
        f"SQ slot reuse mismatch: sq_valid={int(dut.u_sq.sq_valid.value):#b}"
    )

    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_nl,
        op=OP_LW,
        src1_ready=True,
        src1_value=ybase(addr_x),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # Hold commits so the new load must forward data_fresh from the new
    # store; data_stale must not survive reuse.
    cdb = await wait_for_cdb(dut_if)
    assert cdb.tag == tag_nl, f"CDB tag {cdb.tag} != fresh load {tag_nl}"
    assert (cdb.value & 0xFFFF_FFFF) == data_fresh, (
        f"fresh load forwarded {cdb.value & 0xFFFFFFFF:#x}, expected data_fresh"
    )

    # ---------------------------------------------------------------------
    # Phase 8: release commits; both new stores drain; everything retires.
    # ---------------------------------------------------------------------
    dut_if.set_commit_hold(False)

    for expect_addr, expect_data in ((addr_y, data_y1), (addr_x, data_fresh)):
        for _ in range(20):
            if dut_if.read_sq_mem_write()["en"]:
                break
            await dut_if.step()
        w = dut_if.read_sq_mem_write()
        assert (
            w["en"] and w["addr"] == expect_addr and w["data"] == wbeat(expect_data)
        ), f"post-flush drain mismatch: {w} != ({expect_addr:#x}, {expect_data:#x})"
        await dut_if.step()
        dut_if.drive_sq_mem_write_done()
        await dut_if.step()
        dut_if.clear_sq_mem_write_done()

    for _ in range(20):
        if dut_if.rob_empty and dut_if.sq_empty and dut_if.lq_empty:
            break
        await dut_if.step()
    assert dut_if.rob_empty and dut_if.sq_empty and dut_if.lq_empty

    # ---------------------------------------------------------------------
    # Check complete logs: only the expected stores write, no load reads
    # memory, and lane 0 carries only P2 and the fresh forwarded result.
    # ---------------------------------------------------------------------
    assert sq_writes == [
        (addr_y, wbeat(data_y0)),
        (addr_y, wbeat(data_y1)),
        (addr_x, wbeat(data_fresh)),
    ], f"unexpected SQ write history: {[(hex(a), hex(d)) for a, d in sq_writes]}"
    assert all(d != wbeat(data_stale) for _, d in sq_writes), "dead store data escaped"
    assert lq_reads == [], f"no load should touch memory in this test: {lq_reads}"
    assert cdb_log == [
        (tag_p2, data_stale),
        (tag_nl, data_fresh),
    ], f"unexpected CDB history: {[(t, hex(v)) for t, v in cdb_log]}"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_lq_flush_all_clears_lq(dut: Any) -> None:
    """flush_all empties LQ alongside ROB+RS."""
    cocotb.log.info("=== Test: LQ Flush All Clears LQ ===")
    dut_if, model = await setup_test(dut)

    dut_if.set_fu_ready(RS_MEM, True)

    # Dispatch a LW so LQ has an entry
    req = make_int_req(pc=0x4000, rd=3)
    tag = await dut_if.dispatch(req)
    model.dispatch(req)

    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag,
        op=OP_LW,
        src1_ready=True,
        src1_value=ybase(0x1000),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag,
        op=OP_LW,
        src1_ready=True,
        src1_value=ybase(0x1000),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    assert dut_if.lq_count > 0, "LQ should not be empty after LW dispatch"

    dut_if.drive_flush_all()
    await dut_if.step()
    dut_if.clear_flush_all()

    assert dut_if.lq_empty, "LQ should be empty after flush_all"
    assert dut_if.rob_empty, "ROB should be empty after flush_all"
    assert dut_if.rs_empty_for(RS_MEM), "MEM_RS should be empty after flush_all"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_lq_cdb_arbitration(dut: Any) -> None:
    """A load and an FP_ADD completion share the CDB: MEM on lane 0, FP_ADD on lane 1."""
    cocotb.log.info("=== Test: LQ CDB Arbitration ===")
    dut_if, model = await setup_test(dut)

    dut_if.set_fu_ready(RS_MEM, True)

    # Dispatch two instructions: LW (tag 0) and dummy INT (tag 1)
    req_lw = make_int_req(pc=0x5000, rd=4)
    tag_lw = await dut_if.dispatch(req_lw)
    model.dispatch(req_lw)

    req_int = make_int_req(pc=0x5004, rd=5)
    tag_int = await dut_if.dispatch(req_int)
    model.dispatch(req_int)

    # Dispatch LW to MEM_RS
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_lw,
        op=OP_LW,
        src1_ready=True,
        src1_value=ybase(0x1000),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_lw,
        op=OP_LW,
        src1_ready=True,
        src1_value=ybase(0x1000),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    for _ in range(3):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            break
        await dut_if.step()
    assert issue["valid"]
    await dut_if.step()
    dut_if.set_fu_ready(RS_MEM, False)

    # SQ is empty -> disambiguation resolves internally (no match).
    # Wait for memory request to appear.
    for _ in range(5):
        mem_req = dut_if.read_lq_mem_request()
        if mem_req["en"]:
            break
        await dut_if.step()
    assert mem_req["en"], "LQ should issue memory read"

    # Register mem_outstanding before responding; a launch-cycle response
    # would be ignored.
    await dut_if.step()

    # Drive the mem response and FP_ADD together. The LQ accepts the
    # response at the next posedge (mem_outstanding=1); until its result
    # reaches the MEM slot, FP_ADD has the CDB to itself.
    dut_if.drive_lq_mem_response(0x1111)
    dut_if.drive_fu_complete(FU_FP_ADD, tag=tag_int, value=0x2222)
    await dut_if.step()
    dut_if.clear_lq_mem_response()

    # MEM wins lane 0 and FP_ADD wins lane 1; both are granted this cycle.
    for _ in range(5):
        lane_0 = dut_if.read_cdb_output()
        if lane_0.valid and lane_0.tag == tag_lw:
            break
        assert lane_0.valid and lane_0.tag == tag_int, (
            f"only FP_ADD should be on the CDB before the load, got {lane_0}"
        )
        await dut_if.step()
    assert lane_0.valid and lane_0.tag == tag_lw, "load should reach CDB lane 0"
    assert lane_0.value == 0x1111, f"load value={lane_0.value:#x}"
    lane_1 = unpack_cdb_broadcast(int(dut.o_cdb_2.value))
    assert lane_1.valid and lane_1.tag == tag_int and lane_1.value == 0x2222, (
        f"FP_ADD should share the load's cycle on lane 1, got {lane_1}"
    )
    grant = dut_if.read_cdb_grant()
    assert (grant >> FU_MEM) & 1 and (grant >> FU_FP_ADD) & 1, (
        f"both MEM and FP_ADD should be granted, grant={grant:#x}"
    )

    # Once the load has gone, the still-driven FP_ADD is back on lane 0.
    await dut_if.step()

    cdb1 = dut_if.read_cdb_output()
    assert cdb1.valid, "CDB should be valid (FP_ADD still driven)"
    assert cdb1.tag == tag_int, f"FP_ADD should be on lane 0, got tag={cdb1.tag}"

    dut_if.clear_fu_complete(FU_FP_ADD)
    await dut_if.step()

    # Both CDB results delivered to ROB.  Wait for commit drain.
    for _ in range(10):
        if dut_if.rob_empty:
            break
        await dut_if.step()

    assert dut_if.rob_empty, "Both instructions should commit after CDB arbitration"
    cocotb.log.info("=== Test Passed ===")


# =============================================================================
# DIV Tests: one divide at a time, adapter contention
# =============================================================================


@cocotb.test()
async def test_div_back_to_back_commit(dut: Any) -> None:
    """Two DIVs run one after the other on the divider and commit in order."""
    cocotb.log.info("=== Test: DIV Back-to-Back Commit ===")
    dut_if, model = await setup_test(dut)
    dut_if.set_fu_ready(RS_MUL, True)
    dut_if.set_commit_hold(True)

    req_a = make_int_req(pc=0xA000, rd=1)
    tag_a = await dut_if.dispatch(req_a)
    model.dispatch(req_a)

    req_b = make_int_req(pc=0xA004, rd=2)
    tag_b = await dut_if.dispatch(req_b)
    model.dispatch(req_b)

    # Issue tag_a: DIVU 100/10 = 10
    dut_if.drive_rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag_a,
        op=OP_DIVU,
        src1_ready=True,
        src1_value=100,
        src2_ready=True,
        src2_value=10,
        src3_ready=True,
    )
    model.rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag_a,
        op=OP_DIVU,
        src1_ready=True,
        src1_value=100,
        src2_ready=True,
        src2_value=10,
        src3_ready=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # Issue tag_b: DIVU 200/10 = 20
    dut_if.drive_rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag_b,
        op=OP_DIVU,
        src1_ready=True,
        src1_value=200,
        src2_ready=True,
        src2_value=10,
        src3_ready=True,
    )
    model.rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag_b,
        op=OP_DIVU,
        src1_ready=True,
        src1_value=200,
        src2_ready=True,
        src2_value=10,
        src3_ready=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # tag_b waits in MUL_RS while tag_a divides, then takes a full divide of
    # its own.
    cdb_a = await wait_for_cdb(dut_if, max_cycles=DIV_CDB_TIMEOUT_CYCLES)
    assert cdb_a.tag == tag_a, f"Expected tag_a={tag_a}, got {cdb_a.tag}"
    assert cdb_a.value == 10, f"Expected 10, got {cdb_a.value}"
    model.fu_complete(FU_DIV, tag=tag_a, value=10)

    cdb_b = await wait_for_cdb(dut_if, max_cycles=DIV_CDB_TIMEOUT_CYCLES)
    assert cdb_b.tag == tag_b, f"Expected tag_b={tag_b}, got {cdb_b.tag}"
    assert cdb_b.value == 20, f"Expected 20, got {cdb_b.value}"
    model.fu_complete(FU_DIV, tag=tag_b, value=20)

    dut_if.set_commit_hold(False)
    commit_a = await wait_for_commit(dut_if)
    model.try_commit()
    assert commit_a["tag"] == tag_a
    assert commit_a["value"] == 10

    commit_b = await wait_for_commit(dut_if)
    model.try_commit()
    assert commit_b["tag"] == tag_b
    assert commit_b["value"] == 20

    assert dut_if.rob_empty, "ROB should be empty after both commits"
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_mul_issues_past_waiting_div(dut: Any) -> None:
    """A MUL behind a divide that waits for the busy divider still issues at once.

    All three ops are resident and ready before MUL_RS may issue, so the second
    DIV is ready in the cycle the first one leaves stage2 for the divider.
    MUL_RS must hold it back then and for the whole divide, and never present
    it to the busy divider (the shim's simulation check would stop the run).
    The MUL, dispatched after both, completes long before either divide.
    """
    cocotb.log.info("=== Test: MUL Issues Past a Waiting DIV ===")
    dut_if, model = await setup_test(dut)
    dut_if.set_fu_ready(RS_MUL, False)
    dut_if.set_commit_hold(True)

    # The radix-16 divider needs 16 RUN steps for the high bit set here
    # (floor((64 - 4) / 4) + 1), so MUL finishes before either divide.
    div1_src = (1 << 63) | 1000
    div2_src = (1 << 63) | 2000
    ops = [
        (OP_DIVU, div1_src, 10, div1_src // 10),
        (OP_DIVU, div2_src, 10, div2_src // 10),
        (OP_MUL, 6, 7, 42),
    ]
    tags = []
    for index, (op, src1, src2, _) in enumerate(ops):
        req = make_int_req(pc=0xC000 + 4 * index, rd=index + 1)
        tag = await dut_if.dispatch(req)
        model.dispatch(req)
        tags.append(tag)
        fields = {
            "rob_tag": tag,
            "op": op,
            "src1_ready": True,
            "src1_value": src1,
            "src2_ready": True,
            "src2_value": src2,
            "src3_ready": True,
        }
        dut_if.drive_rs_dispatch(rs_type=RS_MUL, **fields)
        model.rs_dispatch(rs_type=RS_MUL, **fields)
        await dut_if.step()
        dut_if.clear_rs_dispatch()
    await dut_if.step()
    dut_if.set_fu_ready(RS_MUL, True)

    raw = dut_if.dut
    order = []
    for _ in range(3 * DIV_CDB_TIMEOUT_CYCLES):
        await dut_if.step()
        cdb = dut_if.read_cdb_output()
        if cdb.valid:
            index = tags.index(cdb.tag)
            assert cdb.value == ops[index][3], (index, cdb)
            model.fu_complete(
                FU_MUL if ops[index][0] == OP_MUL else FU_DIV,
                tag=cdb.tag,
                value=cdb.value,
            )
            order.append(index)
            if index == 2:
                # The MUL finished while the first DIV still divides and the
                # second waits in MUL_RS.
                assert int(raw.u_muldiv_shim.div_idle.value) == 0
                assert int(raw.u_muldiv_shim.div_tag_q.value) == tags[0]
        if len(order) == 3:
            break
    assert order == [2, 0, 1], f"completion order {order}"

    dut_if.set_commit_hold(False)
    for index in range(3):
        commit = await wait_for_commit(dut_if)
        model.try_commit()
        assert (commit["tag"], commit["value"]) == (tags[index], ops[index][3])
    assert dut_if.rob_empty
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_div_adapter_contention_partial_flush(dut: Any) -> None:
    """A partial flush preserves an older DIV result while dropping a younger one.

    Fill both CDB lanes so the older result waits in the adapter and the
    younger result waits in the divider. Release contention with the flush:
    the older result must broadcast, and the younger one must not.
    """
    cocotb.log.info("=== Test: DIV Adapter Contention + Partial Flush ===")
    dut_if, model = await setup_test(dut)
    dut_if.set_fu_ready(RS_MUL, True)

    # Dispatch 5 entries:
    #   tag_a (0): head blocker, completed later via FP_ADD
    #   tag_b (1): older DIVU, survives the partial flush
    #   tag_c (2): younger DIVU, flushed
    #   tag_d/tag_e (3/4): higher-priority CDB blockers, flushed
    req_a = make_int_req(pc=0xB000, rd=1)
    tag_a = await dut_if.dispatch(req_a)
    model.dispatch(req_a)

    req_b = make_int_req(pc=0xB004, rd=2)
    tag_b = await dut_if.dispatch(req_b)
    model.dispatch(req_b)

    req_c = make_int_req(pc=0xB008, rd=3)
    tag_c = await dut_if.dispatch(req_c)
    model.dispatch(req_c)

    req_d = make_int_req(pc=0xB00C, rd=4)
    tag_d = await dut_if.dispatch(req_d)
    model.dispatch(req_d)

    req_e = make_int_req(pc=0xB010, rd=5)
    tag_e = await dut_if.dispatch(req_e)
    model.dispatch(req_e)

    # Issue tag_b: DIVU 100/10 = 10
    dut_if.drive_rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag_b,
        op=OP_DIVU,
        src1_ready=True,
        src1_value=100,
        src2_ready=True,
        src2_value=10,
        src3_ready=True,
    )
    model.rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag_b,
        op=OP_DIVU,
        src1_ready=True,
        src1_value=100,
        src2_ready=True,
        src2_value=10,
        src3_ready=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # Issue tag_c: DIVU 200/10 = 20
    dut_if.drive_rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag_c,
        op=OP_DIVU,
        src1_ready=True,
        src1_value=200,
        src2_ready=True,
        src2_value=10,
        src3_ready=True,
    )
    model.rs_dispatch(
        rs_type=RS_MUL,
        rob_tag=tag_c,
        op=OP_DIVU,
        src1_ready=True,
        src1_value=200,
        src2_ready=True,
        src2_value=10,
        src3_ready=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # MUL and MEM both outrank DIV, so their level-held injected completions
    # occupy the two CDB lanes. The allocated blocker tags cannot commit while
    # tag_a remains incomplete at the ROB head.
    dut_if.drive_fu_complete(FU_MUL, tag=tag_d, value=0)
    model.fu_complete(FU_MUL, tag=tag_d, value=0)
    dut_if.drive_fu_complete(FU_MEM, tag=tag_e, value=0)
    model.fu_complete(FU_MEM, tag=tag_e, value=0)

    # Wait for both divides and require the exact staging this test needs:
    # tag_b held by the adapter, with tag_c's result held in the divider.
    raw = dut_if.dut
    for _ in range(2 * DIV_CDB_TIMEOUT_CYCLES):
        await dut_if.step()
        if (
            int(raw.div_adapter_result_pending.value) == 1
            and int(raw.u_muldiv_shim.div_done.value) == 1
        ):
            break
    else:
        raise AssertionError(
            "DIV contention never reached adapter-pending + held-result state"
        )
    assert int(raw.u_muldiv_shim.div_tag_q.value) == tag_c

    # Both higher-priority lanes are still occupied, so DIV must be denied.
    grant = dut_if.read_cdb_grant()
    assert not (grant & (1 << FU_DIV)), (
        "DIV should be denied grant while MUL and MEM occupy both lanes"
    )

    # Release contention + partial flush simultaneously.
    # flush_tag = tag_b: tag_c, tag_d, and tag_e (younger) are flushed.
    # Adapter is pending with tag_b (not younger, survives).
    # The flush kills tag_c in the divider.
    dut_if.clear_fu_complete(FU_MUL)
    dut_if.clear_fu_complete(FU_MEM)
    dut_if.drive_flush_en(flush_tag=tag_b)
    model.rob.flush_partial(tag_b)
    for rs in model._all_rs():
        rs.partial_flush(tag_b, model.rob.head_idx)
    await dut_if.step()
    dut_if.clear_flush_en()

    # DIV broadcasts in the release cycle and the CDB registers it at the
    # next edge. The adapter then clears, so a falling-edge read misses the
    # combinational pulse. Check its later commit instead.
    model.fu_complete(FU_DIV, tag=tag_b, value=10)

    # REGISTER_OUTPUT=1 means DIV can broadcast only a held adapter result,
    # captured from a valid shim output. Both are stable at FallingEdge;
    # if neither is valid, no stale DIV can broadcast. ROB count alone cannot
    # detect this leak because invalid-tag writes are discarded.
    assert int(raw.div_adapter_result_pending.value) == 0, (
        "DIV adapter still pending after flush+release"
    )

    # The kill leaves the divider idle after the release edge.
    assert int(raw.u_muldiv_shim.div_idle.value) == 1
    assert not int(raw.u_muldiv_shim.div_done.value)
    await dut_if.step()
    assert not dut_if.read_cdb_output().valid
    assert not unpack_cdb_broadcast(int(dut.o_cdb_2.value)).valid

    # Confirm quiescence persists: nothing stale can re-arm the adapter or
    # restart the divider.
    for _ in range(5):
        await dut_if.step()
        assert int(raw.div_adapter_result_pending.value) == 0, (
            "DIV adapter became pending unexpectedly"
        )
        assert int(raw.u_muldiv_shim.div_idle.value) == 1, "divider restarted"

    # Complete tag_a via FP_ADD and verify both commit in ROB order.
    # If the adapter failed to deliver tag_b, commit_b will time out.
    dut_if.drive_fu_complete(FU_FP_ADD, tag=tag_a, value=0xAAAA)
    model.fu_complete(FU_FP_ADD, tag=tag_a, value=0xAAAA)
    await dut_if.step()
    dut_if.clear_fu_complete(FU_FP_ADD)

    commit_a = await wait_for_commit(dut_if)
    model.try_commit()
    assert commit_a["tag"] == tag_a

    commit_b = await wait_for_commit(dut_if)
    model.try_commit()
    assert commit_b["tag"] == tag_b
    assert commit_b["value"] == 10

    assert dut_if.rob_empty, "ROB should be empty after both commits"
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_dynamic_rounding_dispatch_capture(dut: Any) -> None:
    """FRM_DYN resolves to i_frm_csr at dispatch and keeps it after frm changes."""
    cocotb.log.info("=== Test: FP Dynamic Rounding Dispatch Capture ===")
    dut_if, model = await setup_test(dut)

    req = make_fp_req(pc=0x3000, fd=5)
    tag = await dut_if.dispatch(req)
    model.dispatch(req)

    # Set frm CSR to RDN (round down) before dispatch
    dut.i_frm_csr.value = 0b010  # FRM_RDN

    # Dispatch with rm=DYN: the wrapper substitutes the current frm.
    dut_if.drive_rs_dispatch(
        rs_type=RS_FP,
        rob_tag=tag,
        op=OP_FADD_D,
        src1_ready=True,
        src1_value=0x3FF0000000000000,  # 1.0 double
        src2_ready=True,
        src2_value=0x4000000000000000,  # 2.0 double
        src3_ready=True,
        rm=0b111,  # FRM_DYN
    )
    model.rs_dispatch(
        rs_type=RS_FP,
        rob_tag=tag,
        op=OP_FADD_D,
        src1_ready=True,
        src1_value=0x3FF0000000000000,
        src2_ready=True,
        src2_value=0x4000000000000000,
        src3_ready=True,
        rm=0b010,  # Model stores resolved value (RDN)
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    assert dut_if.rs_count_for(RS_FP) == 1

    # Changing frm CSR after dispatch must not affect the captured RS payload.
    dut.i_frm_csr.value = 0b011  # FRM_RUP

    dut_if.set_fu_ready(RS_FP, True)
    issue = await wait_for_rs_issue(dut_if, RS_FP)
    assert issue["valid"], "FP_RS should issue"
    assert issue["rob_tag"] == tag
    assert issue["rm"] == 0b010, (
        f"rm should be 0b010 (RDN, resolved from DYN at dispatch), got {issue['rm']}"
    )

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_explicit_rm_unchanged(dut: Any) -> None:
    """Explicit rm (non-DYN) passes through unchanged, ignoring i_frm_csr."""
    cocotb.log.info("=== Test: FP Explicit RM Unchanged ===")
    dut_if, model = await setup_test(dut)

    req = make_fp_req(pc=0x4000, fd=6)
    tag = await dut_if.dispatch(req)
    model.dispatch(req)

    # Set the frm CSR to RDN.  It must not affect an explicit rm.
    dut.i_frm_csr.value = 0b010  # FRM_RDN

    # Dispatch with explicit rm=RTZ (0b001)
    dut_if.drive_rs_dispatch(
        rs_type=RS_FP,
        rob_tag=tag,
        op=OP_FADD_D,
        src1_ready=True,
        src1_value=0x3FF0000000000000,
        src2_ready=True,
        src2_value=0x4000000000000000,
        src3_ready=True,
        rm=0b001,  # FRM_RTZ (explicit, not DYN)
    )
    model.rs_dispatch(
        rs_type=RS_FP,
        rob_tag=tag,
        op=OP_FADD_D,
        src1_ready=True,
        src1_value=0x3FF0000000000000,
        src2_ready=True,
        src2_value=0x4000000000000000,
        src3_ready=True,
        rm=0b001,  # RTZ stays as-is
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    assert dut_if.rs_count_for(RS_FP) == 1

    dut_if.set_fu_ready(RS_FP, True)
    issue = await wait_for_rs_issue(dut_if, RS_FP)
    assert issue["valid"], "FP_RS should issue"
    assert issue["rob_tag"] == tag
    assert issue["rm"] == 0b001, (
        f"rm should be 0b001 (RTZ, unchanged), got {issue['rm']}"
    )

    cocotb.log.info("=== Test Passed ===")


# =============================================================================
# Atomics Integration Tests
# =============================================================================


def _apply_byte_en(beat: int, data: int, byte_en: int) -> int:
    """Apply the enabled bytes of a bus write to one aligned memory beat."""
    mask = sum(0xFF << (8 * i) for i in range(8) if byte_en & (1 << i))
    return (beat & ~mask) | (data & mask)


_LR_BEAT = 0x7654_3210_DEAD_BEEF


async def _watch_sq(dut_if: TomasuloInterface, writes: list[dict]) -> None:
    """Sample every SQ transfer, including any before commit or after failed SC."""
    while True:
        await RisingEdge(dut_if.clock)
        write = dut_if.read_sq_mem_write()
        if write["en"]:
            writes.append(write)


async def _complete_sq_write(dut_if: TomasuloInterface, writes: list[dict]) -> None:
    """Acknowledge only an observed transfer, then require a bounded drain."""
    for _ in range(10):
        if writes:
            break
        await dut_if.step()
    assert len(writes) == 1, f"expected one SQ transfer, got {writes}"
    dut_if.drive_sq_mem_write_done()
    await dut_if.step()
    dut_if.clear_sq_mem_write_done()
    for _ in range(10):
        await dut_if.step()
        if dut_if.sq_empty and dut_if.sq_committed_empty:
            return
    raise AssertionError("SQ did not drain after write completion")


def _check_word_store(writes: list[dict], addr: int, data: int) -> None:
    """Exactly one low-word store must update memory and preserve the neighbor."""
    assert len(writes) == 1, f"expected one SQ transfer, got {writes}"
    write = writes[0]
    assert write["addr"] == addr and write["byte_en"] == 0x0F, write
    memory = _apply_byte_en(_LR_BEAT, write["data"], write["byte_en"])
    assert memory == (_LR_BEAT & ~MASK32) | data, f"wrong final memory: {memory:#x}"


async def _check_sc_arm_at_reset(dut: Any) -> None:
    """Clock inconsistent SC completion state before the first reset edge."""
    TomasuloInterface(dut)._init_inputs()
    # Drive these before the first RTL evaluation when startup is randomized.
    dut.i_clk.value = Immediate(0)
    dut.i_rst_n.value = Immediate(1)
    await Timer(1, unit="ns")
    assert int(dut.sc_check_armed.value) == 0

    # Make the completion-valid copies disagree at the first clock edge.
    dut.sc_valid_issue_q.value = 1 - int(dut.sc_valid_adapter_q.value)
    await Timer(1, unit="ns")
    assert int(dut.sc_valid_issue_q.value) != int(dut.sc_valid_adapter_q.value)
    dut.i_clk.value = 1
    await Timer(1, unit="ns")
    assert int(dut.sc_check_armed.value) == 0

    dut.i_clk.value = 0
    dut.i_rst_n.value = 0
    await Timer(1, unit="ns")
    assert int(dut.sc_check_armed.value) == 0, "reset must be sampled"
    dut.i_clk.value = 1
    await Timer(1, unit="ns")
    assert int(dut.sc_check_armed.value) == 1, "first reset edge must arm the checker"
    dut.i_clk.value = 0
    await Timer(1, unit="ns")
    cocotb.log.info(
        "SC checker stayed disarmed through pre-reset traffic and armed on reset"
    )


async def _corrupt_sc_result(dut_if: TomasuloInterface) -> None:
    """Change the value in a live SC completion before its broadcast edge."""
    dut = dut_if.dut
    for _ in range(30):
        if int(dut.sc_valid_adapter_q.value):
            break
        await dut_if.step()
    else:
        raise AssertionError("SC completion did not reach the MEM adapter")

    value_bit = pack_fu_complete(FuComplete(value=1))
    bad_packet = int(dut.sc_fu_complete_reg.value) ^ value_bit
    dut.sc_fu_complete_reg.value = bad_packet
    await Timer(1, unit="ns")
    assert int(dut.sc_fu_complete_reg.value) == bad_packet
    cocotb.log.info("Corrupted the live SC completion value")
    await dut_if.step()
    raise AssertionError("Corrupted SC escaped the payload checker")


@cocotb.test()
async def test_lr_sc_success_flow(dut: Any) -> None:
    """LR.W sign-extends and a matching SC.W returns 0 and stores one word.

    After MEM_RS issues SC, the wrapper holds it until it reaches the ROB
    head and the SQ has no committed stores. Its result then goes to CDB.
    The SC checker probe also covers arming and can corrupt the live result.
    """
    cocotb.log.info("=== Test: LR/SC Success Flow ===")
    if os.environ.get("FROST_SC_CHECKER_STARTUP") == "1":
        await _check_sc_arm_at_reset(dut)
    dut_if, model = await setup_test(dut)

    dut_if.set_fu_ready(RS_MEM, True)
    addr = 0x1000
    writes: list[dict] = []
    cocotb.start_soon(_watch_sq(dut_if, writes))

    # --- Phase 1: Dispatch and complete LR.W ---
    req_lr = AllocationRequest(
        pc=0x8000,
        dest_reg=5,
        dest_valid=True,
        is_lr=True,
    )
    tag_lr = await dut_if.dispatch(req_lr)
    model.dispatch(req_lr)

    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_lr,
        op=OP_LR_W,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_lr,
        op=OP_LR_W,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    for _ in range(5):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            break
        await dut_if.step()
    assert issue["valid"], "MEM_RS should issue LR"
    assert issue["rob_tag"] == tag_lr

    # After RS issue, LQ gets addr update. Step to register it.
    await dut_if.step()
    dut_if.set_fu_ready(RS_MEM, False)

    # LR is at the ROB head, so it may read memory.
    for _ in range(5):
        mem_req = dut_if.read_lq_mem_request()
        if mem_req["en"]:
            break
        await dut_if.step()
    assert mem_req["en"], "LQ should issue LR memory read"
    assert mem_req["addr"] == addr

    # The LR response sets the reservation and produces a CDB result.
    await dut_if.step()
    dut_if.drive_lq_mem_response(_LR_BEAT, dword=True)
    cdb = await wait_for_cdb(dut_if)
    dut_if.clear_lq_mem_response()
    assert cdb.tag == tag_lr
    assert cdb.value == 0xFFFF_FFFF_DEAD_BEEF

    # LR commits (CDB wrote done; capture before dispatching SC)
    commit_lr = await wait_for_commit(dut_if)
    assert commit_lr["tag"] == tag_lr
    assert commit_lr["value"] == 0xFFFF_FFFF_DEAD_BEEF

    # --- Phase 2: Dispatch SC.W (after LR committed, reservation is set) ---
    store_data = 0xAABBCCDD
    req_sc = AllocationRequest(
        pc=0x8004,
        dest_reg=6,
        dest_valid=True,
        is_sc=True,
        is_store=True,
    )
    # Drive ROB alloc + RS dispatch on the same cycle
    dut_if.drive_alloc_request(req_sc)
    _, tag_sc, _ = dut_if.read_alloc_response()
    dut_if.drive_rat_rename(req_sc.dest_rf, req_sc.dest_reg, tag_sc)
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_sc,
        op=OP_SC_W,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src2_value=store_data,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()
    dut_if.clear_rat_rename()
    dut_if.clear_rs_dispatch()
    model.dispatch(req_sc)
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_sc,
        op=OP_SC_W,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src2_value=store_data,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )

    dut_if.set_fu_ready(RS_MEM, True)

    issue = await wait_for_rs_issue(dut_if, RS_MEM, max_cycles=5)
    assert issue["rob_tag"] == tag_sc
    if "frost_corrupt_sc_result" in cocotb.plusargs:
        await _corrupt_sc_result(dut_if)
    cdb = await wait_for_cdb(dut_if)
    assert cdb.tag == tag_sc
    assert cdb.value == 0, f"SC should succeed (value=0), got {cdb.value}"

    commit_sc = await wait_for_commit(dut_if)
    assert commit_sc["tag"] == tag_sc
    assert commit_sc["value"] == 0

    dut_if.set_fu_ready(RS_MEM, False)
    await _complete_sq_write(dut_if, writes)
    _check_word_store(writes, addr, store_data)
    assert dut_if.rob_empty, "ROB should be empty after LR/SC"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_lr_sc_failure_flow(dut: Any) -> None:
    """Check signed LR.W, then an intervening SW and a failed SC.W with no write."""
    cocotb.log.info("=== Test: LR/SC Failure Flow ===")
    dut_if, model = await setup_test(dut)

    dut_if.set_fu_ready(RS_MEM, True)
    addr = 0x1000
    writes: list[dict] = []
    cocotb.start_soon(_watch_sq(dut_if, writes))

    # --- Phase 1: Dispatch and complete LR.W (sets reservation) ---
    req_lr = AllocationRequest(
        pc=0x9000,
        dest_reg=5,
        dest_valid=True,
        is_lr=True,
    )
    tag_lr = await dut_if.dispatch(req_lr)
    model.dispatch(req_lr)

    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_lr,
        op=OP_LR_W,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_lr,
        op=OP_LR_W,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    for _ in range(5):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            break
        await dut_if.step()
    assert issue["valid"], "MEM_RS should issue LR"
    assert issue["rob_tag"] == tag_lr

    # Step to register addr update, then immediately serve memory request
    await dut_if.step()

    for _ in range(5):
        mem_req = dut_if.read_lq_mem_request()
        if mem_req["en"]:
            break
        await dut_if.step()
    assert mem_req["en"], "LQ should issue LR memory read"
    assert mem_req["addr"] == addr

    await dut_if.step()
    dut_if.drive_lq_mem_response(_LR_BEAT, dword=True)
    cdb = await wait_for_cdb(dut_if)
    dut_if.clear_lq_mem_response()
    assert cdb.tag == tag_lr
    assert cdb.value == 0xFFFF_FFFF_DEAD_BEEF

    commit_lr = await wait_for_commit(dut_if)
    assert commit_lr["tag"] == tag_lr
    assert commit_lr["value"] == 0xFFFF_FFFF_DEAD_BEEF

    # --- Phase 2: Dispatch SW to same address, commit, drain SQ ---
    req_sw = make_store_req(pc=0x9004)
    tag_sw = await dut_if.dispatch(req_sw)
    model.dispatch(req_sw)

    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_sw,
        op=OP_SW,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src2_value=0x1111_2222,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_sw,
        op=OP_SW,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src2_value=0x1111_2222,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    issue = await wait_for_rs_issue(dut_if, RS_MEM, max_cycles=5)
    assert issue["rob_tag"] == tag_sw

    # Also inject the store completion through external CDB.
    dut_if.drive_fu_complete(FU_FP_ADD, tag=tag_sw, value=0)
    await dut_if.step()
    dut_if.clear_fu_complete(FU_FP_ADD)

    commit_sw = await wait_for_commit(dut_if)
    assert commit_sw["tag"] == tag_sw

    # The SW write invalidates the reservation at the same address.
    await _complete_sq_write(dut_if, writes)
    _check_word_store(writes, addr, 0x1111_2222)

    # --- Phase 3: SC.W fails with an invalid reservation ---
    # SC is CDB-driven: pends until ROB head + SQ committed-empty.
    req_sc = AllocationRequest(
        pc=0x9008,
        dest_reg=7,
        dest_valid=True,
        is_sc=True,
        is_store=True,
    )
    dut_if.drive_alloc_request(req_sc)
    _, tag_sc, _ = dut_if.read_alloc_response()
    dut_if.drive_rat_rename(req_sc.dest_rf, req_sc.dest_reg, tag_sc)
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_sc,
        op=OP_SC_W,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src2_value=0,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()
    dut_if.clear_rat_rename()
    dut_if.clear_rs_dispatch()
    model.dispatch(req_sc)

    # MEM_RS issue places the SC in sc_pending.
    dut_if.set_fu_ready(RS_MEM, True)

    # Wait for MEM_RS to issue SC
    for _ in range(5):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            break
        await dut_if.step()
    assert issue["valid"], "MEM_RS should issue SC"
    assert issue["rob_tag"] == tag_sc

    # SC fires on CDB with value=1 (failure: reservation was invalidated)
    cdb = await wait_for_cdb(dut_if)
    assert cdb.tag == tag_sc
    assert cdb.value == 1, f"SC should fail (value=1), got {cdb.value}"

    # SC commits with value=1
    commit_sc = await wait_for_commit(dut_if)
    assert commit_sc["tag"] == tag_sc
    assert commit_sc["value"] == 1

    # SC's SQ entry discarded (sc_discard fires on failed SC commit), ROB drains
    dut_if.set_fu_ready(RS_MEM, False)
    for _ in range(10):
        await dut_if.step()
    assert dut_if.rob_empty and dut_if.sq_empty and dut_if.sq_committed_empty
    _check_word_store(writes, addr, 0x1111_2222)

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_amo_swap_integration(dut: Any) -> None:
    """AMOSWAP.W writes rs2 and returns the sign-extended old word."""
    await _run_amo_test(
        dut,
        OP_AMOSWAP_W,
        "AMOSWAP",
        old_val=0xDEAD_BEEF,
        rs2_val=0xCAFE_1234,
        expected_write=0xCAFE_1234,
    )


@cocotb.test()
async def test_mmio_load_integration(dut: Any) -> None:
    """MMIO waits for head and its router-pending stage blocks re-handoff."""
    cocotb.log.info("=== Test: MMIO Load Integration ===")
    dut_if, model = await setup_test(dut)

    dut_if.set_fu_ready(RS_MEM, True)
    mmio_addr = 0x4000_0000

    # --- Dispatch a dummy older instruction first (tag 0) ---
    req_older = make_int_req(pc=0xB000, rd=1)
    tag_older = await dut_if.dispatch(req_older)
    model.dispatch(req_older)

    # --- Dispatch MMIO LW (tag 1) ---
    req_mmio = make_int_req(pc=0xB004, rd=9)
    tag_mmio = await dut_if.dispatch(req_mmio)
    model.dispatch(req_mmio)

    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_mmio,
        op=OP_LW,
        src1_ready=True,
        src1_value=ybase(mmio_addr),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_mmio,
        op=OP_LW,
        src1_ready=True,
        src1_value=ybase(mmio_addr),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # Wait for MEM_RS to issue the MMIO load
    for _ in range(5):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            break
        await dut_if.step()
    assert issue["valid"], "MEM_RS should issue MMIO LW"

    # Step to register addr update, then disable fu_ready
    await dut_if.step()
    dut_if.set_fu_ready(RS_MEM, False)

    # MMIO must not issue yet (not at head, tag_mmio=1 vs head=0)
    mem_req = dut_if.read_lq_mem_request()
    assert not mem_req["en"], "MMIO load should wait for ROB head"

    # Complete the older instruction so MMIO can reach the ROB head.
    dut_if.drive_fu_complete(FU_FP_ADD, tag=tag_older, value=0x42)
    model.fu_complete(FU_FP_ADD, tag=tag_older, value=0x42)
    await dut_if.step()
    dut_if.clear_fu_complete(FU_FP_ADD)

    commit_older = await wait_for_commit(dut_if)
    assert commit_older["tag"] == tag_older

    # The MMIO load can read memory at the ROB head.
    for _ in range(10):
        mem_req = dut_if.read_lq_mem_request()
        if mem_req["en"]:
            break
        await dut_if.step()
    assert mem_req["en"], "MMIO load should issue when at ROB head"
    assert mem_req["addr"] == mmio_addr

    # Let the LQ record the handoff before modeling the router's mandatory
    # pending stage: the router raises pending only for a handoff the LQ
    # already counts as outstanding (a wrapper integration invariant).
    await dut_if.step()
    dut_if.drive_lq_mem_request_pending(True)
    for cycle in range(3):
        await Timer(1, unit="ns")
        mem_req = dut_if.read_lq_mem_request()
        assert not mem_req["en"], (
            f"cycle {cycle}: duplicate handoff escaped while router pending was high"
        )
        await dut_if.step()
    dut_if.drive_lq_mem_request_pending(False)

    mmio_data = 0xFEED_FACE
    dut_if.drive_lq_mem_response(mmio_data)
    cdb = await wait_for_cdb(dut_if)
    dut_if.clear_lq_mem_response()
    assert cdb.tag == tag_mmio
    assert cdb.value == sext_word_to_xlen(mmio_data)

    commit_mmio = await wait_for_commit(dut_if)
    assert commit_mmio["tag"] == tag_mmio
    assert commit_mmio["value"] == sext_word_to_xlen(mmio_data)
    assert dut_if.rob_empty

    cocotb.log.info("=== Test Passed ===")


# =============================================================================
# SC Deadlock and Flush Hazard Tests
# =============================================================================


@cocotb.test()
async def test_sc_pending_does_not_block_older_load(dut: Any) -> None:
    """A pending SC must not block other MEM_RS issues.

    Scenario: dispatch a load (src1 not ready), then an SC (all ready).
    SC issues first because it is ready first, not because of RS index.
    After sc_pending is set, deliver the load's operand via CDB snoop.
    The load must still issue from MEM_RS despite sc_pending being high.
    """
    cocotb.log.info("=== Test: SC Pending Does Not Block Older Load ===")
    dut_if, model = await setup_test(dut)

    addr = 0x1000

    # --- Phase 1: Dispatch LR.W and complete it (sets reservation) ---
    req_lr = AllocationRequest(pc=0x8000, dest_reg=5, dest_valid=True, is_lr=True)
    tag_lr = await dut_if.dispatch(req_lr)
    model.dispatch(req_lr)

    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_lr,
        op=OP_LR_W,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_lr,
        op=OP_LR_W,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    dut_if.set_fu_ready(RS_MEM, True)
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # Wait for LR to issue and complete through LQ
    for _ in range(5):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            break
        await dut_if.step()
    assert issue["valid"], "MEM_RS should issue LR"

    await dut_if.step()
    dut_if.set_fu_ready(RS_MEM, False)

    for _ in range(5):
        mem_req = dut_if.read_lq_mem_request()
        if mem_req["en"]:
            break
        await dut_if.step()
    assert mem_req["en"], "LQ should issue LR memory read"

    await dut_if.step()
    dut_if.drive_lq_mem_response(0xDEAD_BEEF)
    cdb = await wait_for_cdb(dut_if)
    dut_if.clear_lq_mem_response()
    assert cdb.tag == tag_lr

    commit_lr = await wait_for_commit(dut_if)
    assert commit_lr["tag"] == tag_lr

    # --- Phase 2: Dispatch load (src1 not ready) then SC (all ready) ---
    # Allocate a "producer" instruction whose result will provide the load's
    # address.  A real ROB entry is needed so the CDB write does not hit an
    # invalid tag.
    req_producer = make_int_req(pc=0x8800, rd=10)
    tag_producer = await dut_if.dispatch(req_producer)
    model.dispatch(req_producer)

    # Load: src1 pending on the producer's tag (address not known yet)
    req_load = make_int_req(pc=0x9000, rd=7)
    tag_load = await dut_if.dispatch(req_load)
    model.dispatch(req_load)

    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_load,
        op=OP_LW,
        src1_ready=False,
        src1_tag=tag_producer,
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_load,
        op=OP_LW,
        src1_ready=False,
        src1_tag=tag_producer,
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # SC: all sources ready
    req_sc = AllocationRequest(
        pc=0x9004,
        dest_reg=8,
        dest_valid=True,
        is_sc=True,
        is_store=True,
    )
    dut_if.drive_alloc_request(req_sc)
    _, tag_sc, _ = dut_if.read_alloc_response()
    dut_if.drive_rat_rename(req_sc.dest_rf, req_sc.dest_reg, tag_sc)
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_sc,
        op=OP_SC_W,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src2_value=0xCAFE,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()
    dut_if.clear_rat_rename()
    dut_if.clear_rs_dispatch()

    # Enable fu_ready: SC issues first (it's ready), setting sc_pending
    dut_if.set_fu_ready(RS_MEM, True)
    await Timer(1, unit="ps")  # Let combinational logic settle
    sc_issued = False
    for _ in range(5):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"] and issue["op"] == OP_SC_W:
            sc_issued = True
            break
        await dut_if.step()
    assert sc_issued, "SC should issue"
    await dut_if.step()

    assert int(dut.sc_pending.value), "sc_pending should be set after SC issues"

    # --- Phase 3: Wake load's src1 via CDB, verify it still issues ---
    # Deliver address operand via external FU complete (FP_ADD slot)
    load_addr_value = 0x2000
    dut_if.drive_fu_complete(FU_FP_ADD, tag=tag_producer, value=load_addr_value)
    await dut_if.step()
    dut_if.clear_fu_complete(FU_FP_ADD)

    load_issued = False
    for _ in range(5):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"] and issue["op"] == OP_LW:
            load_issued = True
            break
        await dut_if.step()
    assert load_issued, (
        "Load should issue from MEM_RS despite sc_pending being high "
        "(sc_pending does not gate MEM_RS issue)"
    )

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_partial_flush_preserves_older_sc_pending(dut: Any) -> None:
    """An SC behind an incomplete head entry survives a younger branch's partial flush."""
    cocotb.log.info("=== Test: Partial Flush Preserves Older SC Pending ===")
    dut_if, model = await setup_test(dut)

    addr = 0x1000

    # --- Phase 1: LR to set reservation ---
    req_lr = AllocationRequest(pc=0x8000, dest_reg=5, dest_valid=True, is_lr=True)
    tag_lr = await dut_if.dispatch(req_lr)
    model.dispatch(req_lr)

    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_lr,
        op=OP_LR_W,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_lr,
        op=OP_LR_W,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    dut_if.set_fu_ready(RS_MEM, True)
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    for _ in range(5):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            break
        await dut_if.step()
    assert issue["valid"]

    await dut_if.step()
    dut_if.set_fu_ready(RS_MEM, False)

    for _ in range(5):
        mem_req = dut_if.read_lq_mem_request()
        if mem_req["en"]:
            break
        await dut_if.step()
    assert mem_req["en"]

    await dut_if.step()
    dut_if.drive_lq_mem_response(0xBEEF)
    await wait_for_cdb(dut_if)
    dut_if.clear_lq_mem_response()
    commit_lr = await wait_for_commit(dut_if)
    assert commit_lr["tag"] == tag_lr

    # --- Phase 2: Dispatch a "blocker" at ROB head (keeps SC off head) ---
    # Without this, SC would be at head with SQ empty, causing sc_can_fire
    # to clear sc_pending at once, before the flush guard can be tested.
    req_blocker = make_int_req(pc=0x8004, rd=9)
    await dut_if.dispatch(req_blocker)
    model.dispatch(req_blocker)

    # --- Phase 3: Dispatch SC (behind blocker) ---
    req_sc = AllocationRequest(
        pc=0x8008,
        dest_reg=6,
        dest_valid=True,
        is_sc=True,
        is_store=True,
    )
    dut_if.drive_alloc_request(req_sc)
    _, tag_sc, _ = dut_if.read_alloc_response()
    dut_if.drive_rat_rename(req_sc.dest_rf, req_sc.dest_reg, tag_sc)
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_sc,
        op=OP_SC_W,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src2_value=0xAAAA,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()
    dut_if.clear_rat_rename()
    dut_if.clear_rs_dispatch()

    # --- Phase 4: Dispatch a branch (younger than SC) ---
    req_branch = make_branch_req(
        pc=0x800C, predicted_taken=True, predicted_target=0x9000
    )
    tag_branch = await dut_if.dispatch(req_branch, checkpoint_save=True)

    # --- Phase 5: Issue SC from MEM_RS ---
    dut_if.set_fu_ready(RS_MEM, True)
    await Timer(1, unit="ps")  # Let combinational logic settle
    sc_issued = False
    for _ in range(5):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"] and issue["op"] == OP_SC_W:
            sc_issued = True
            break
        await dut_if.step()
    assert sc_issued, "SC should issue from MEM_RS"
    await dut_if.step()
    dut_if.set_fu_ready(RS_MEM, False)

    assert int(dut.sc_pending.value), "sc_pending should be set"

    # --- Phase 6: Partial flush with tag=branch (younger than SC) ---
    dut_if.drive_flush_en(tag_branch)
    await dut_if.step()
    dut_if.clear_flush_en()

    assert int(dut.sc_pending.value), (
        f"sc_pending should survive partial flush: SC tag={tag_sc}, "
        f"flush tag={tag_branch}"
    )

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_partial_flush_clears_younger_sc_pending(dut: Any) -> None:
    """An issued SC loses its pending record when an older branch flushes it."""
    cocotb.log.info("=== Test: Partial Flush Clears Younger SC Pending ===")
    dut_if, model = await setup_test(dut)

    addr = 0x1000

    # --- Phase 1: LR to set reservation ---
    req_lr = AllocationRequest(pc=0x8000, dest_reg=5, dest_valid=True, is_lr=True)
    tag_lr = await dut_if.dispatch(req_lr)
    model.dispatch(req_lr)

    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_lr,
        op=OP_LR_W,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_lr,
        op=OP_LR_W,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    dut_if.set_fu_ready(RS_MEM, True)
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    for _ in range(5):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            break
        await dut_if.step()
    assert issue["valid"]

    await dut_if.step()
    dut_if.set_fu_ready(RS_MEM, False)

    for _ in range(5):
        mem_req = dut_if.read_lq_mem_request()
        if mem_req["en"]:
            break
        await dut_if.step()
    assert mem_req["en"]

    await dut_if.step()
    dut_if.drive_lq_mem_response(0xBEEF)
    await wait_for_cdb(dut_if)
    dut_if.clear_lq_mem_response()
    commit_lr = await wait_for_commit(dut_if)
    assert commit_lr["tag"] == tag_lr

    # --- Phase 2: Dispatch branch (tag 1), then SC (tag 2) ---
    req_branch = make_branch_req(
        pc=0x8004, predicted_taken=True, predicted_target=0x9000
    )
    tag_branch = await dut_if.dispatch(req_branch, checkpoint_save=True)

    req_sc = AllocationRequest(
        pc=0x8008,
        dest_reg=6,
        dest_valid=True,
        is_sc=True,
        is_store=True,
    )
    dut_if.drive_alloc_request(req_sc)
    _, tag_sc, _ = dut_if.read_alloc_response()
    dut_if.drive_rat_rename(req_sc.dest_rf, req_sc.dest_reg, tag_sc)
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_sc,
        op=OP_SC_W,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src2_value=0xBBBB,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()
    dut_if.clear_rat_rename()
    dut_if.clear_rs_dispatch()

    # --- Phase 3: Issue SC ---
    dut_if.set_fu_ready(RS_MEM, True)
    await Timer(1, unit="ps")  # Let combinational logic settle
    sc_issued = False
    for _ in range(5):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"] and issue["op"] == OP_SC_W:
            sc_issued = True
            break
        await dut_if.step()
    assert sc_issued, "SC should issue from MEM_RS"
    await dut_if.step()
    dut_if.set_fu_ready(RS_MEM, False)

    assert int(dut.sc_pending.value), "sc_pending should be set"

    # --- Phase 4: Partial flush with flush_tag=branch (older than SC) ---
    # Flush must clear the SC, which is younger than tag_branch.
    dut_if.drive_flush_en(tag_branch)
    await dut_if.step()
    dut_if.clear_flush_en()

    assert not int(dut.sc_pending.value), (
        f"sc_pending should be cleared by partial flush: SC tag={tag_sc} is "
        f"younger than flush tag={tag_branch}"
    )

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_sc_table_holds_a_full_store_queue_of_scs(dut: Any) -> None:
    """Every SQ entry can wait in the SC table without losing an issued SC.

    Hold the ROB head until SqDepth SCs issue, then release it. Each SC must
    fire and commit in order. No reservation exists, so each returns 1.
    """
    cocotb.log.info("=== Test: SC Table Holds A Full Store Queue Of SCs ===")
    dut_if, _model = await setup_test(dut)
    sq_depth = len(dut.sc_pending_unit_inst.sct_valid)
    assert sq_depth == 16, f"expected 16-entry SC table, got {sq_depth}"
    dut_if.set_fu_ready(RS_MEM, True)

    blocker_tag = await dut_if.dispatch(make_int_req(pc=0x8000, rd=5))
    sc_tags: list[int] = []
    expected_addrs: dict[int, int] = {}
    for i in range(sq_depth):
        sc_addr = 0x1000 + 8 * i
        req_sc = AllocationRequest(
            pc=0x8004 + 4 * i,
            dest_reg=6 + i,
            dest_valid=True,
            is_sc=True,
            is_store=True,
        )
        dut_if.drive_alloc_request(req_sc)
        _, tag_sc, _ = dut_if.read_alloc_response()
        dut_if.drive_rat_rename(req_sc.dest_rf, req_sc.dest_reg, tag_sc)
        dut_if.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=tag_sc,
            op=OP_SC_W,
            src1_ready=True,
            src1_value=ybase(sc_addr),
            src2_ready=True,
            src2_value=i,
            src3_ready=True,
            imm=0,
            use_imm=True,
            mem_size=2,
            mem_signed=False,
        )
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_alloc_request()
        dut_if.clear_rat_rename()
        dut_if.clear_rs_dispatch()
        sc_tags.append(tag_sc)
        expected_addrs[tag_sc] = sc_addr

    # Let MEM_RS issue the last SC into the table.
    for _ in range(6):
        await dut_if.step()
    table = int(dut.sc_pending_unit_inst.sct_valid.value)
    full_mask = (1 << sq_depth) - 1
    assert table == full_mask, (
        f"expected all {sq_depth} SC table slots occupied ({full_mask:#x}), got mask {table:#x}"
    )

    dut_if.drive_fu_complete(FU_FP_ADD, tag=blocker_tag, value=0)
    await dut_if.step()
    dut_if.clear_fu_complete(FU_FP_ADD)

    committed: list[tuple[int, int]] = []
    fired_addrs: dict[int, tuple[int, int]] = {}
    for _ in range(300):
        await RisingEdge(dut_if.clock)
        if int(dut.sc_pending_unit_inst.sc_fire_now.value):
            fired_tag = int(dut.sc_pending_unit_inst.sct_head_tag_q.value)
            fired_addrs[fired_tag] = (
                int(dut.sc_pending_unit_inst.o_sc_head_addr.value),
                int(dut.sc_pending_unit_inst.sct_head_vaddr_q.value),
            )
        for commit in (dut_if.read_commit(), dut_if.read_commit_2()):
            if commit["valid"]:
                committed.append((commit["tag"], commit["value"]))
        await FallingEdge(dut_if.clock)
        if len(committed) == sq_depth + 1:
            break
    assert [tag for tag, _ in committed] == [blocker_tag, *sc_tags], (
        f"commit order {committed} does not match blocker {blocker_tag} "
        f"then SCs {sc_tags}"
    )
    assert all(value == 1 for _, value in committed[1:]), (
        f"every SC should fail without a reservation: {committed[1:]}"
    )
    for tag in sc_tags:
        assert tag in fired_addrs, f"SC tag {tag} did not fire through sc_pending_unit"
        got_pa, got_va = fired_addrs[tag]
        want_addr = expected_addrs[tag]
        assert got_pa == want_addr and got_va == want_addr, (
            f"SC tag {tag} fired with PA={got_pa:#x} VA={got_va:#x}, expected {want_addr:#x}"
        )
    assert not int(dut.sc_pending.value), "SC table should be empty after the SCs fire"

    cocotb.log.info("=== Test Passed ===")


# =============================================================================
# MMIO Store Integration Test
# =============================================================================


@cocotb.test()
async def test_mmio_store_integration(dut: Any) -> None:
    """MMIO store end-to-end: dispatches SW to MMIO address, commits, SQ drains."""
    cocotb.log.info("=== Test: MMIO Store Integration ===")
    dut_if, model = await setup_test(dut)

    dut_if.set_fu_ready(RS_MEM, True)
    mmio_addr = 0x4000_0010
    store_data = 0xBAAD_F00D

    # --- Dispatch SW to MMIO address ---
    req_sw = make_store_req(pc=0xC000)
    tag_sw = await dut_if.dispatch(req_sw)
    model.dispatch(req_sw)

    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_sw,
        op=OP_SW,
        src1_ready=True,
        src1_value=ybase(mmio_addr),
        src2_ready=True,
        src2_value=store_data,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_sw,
        op=OP_SW,
        src1_ready=True,
        src1_value=ybase(mmio_addr),
        src2_ready=True,
        src2_value=store_data,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # Wait for MEM_RS issue (SQ gets address)
    for _ in range(5):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            break
        await dut_if.step()
    assert issue["valid"], "MEM_RS should issue SW"

    # Also inject the store completion through external CDB.
    dut_if.drive_fu_complete(FU_FP_ADD, tag=tag_sw, value=0)
    model.fu_complete(FU_FP_ADD, tag=tag_sw, value=0)
    await dut_if.step()
    dut_if.clear_fu_complete(FU_FP_ADD)

    commit_sw = await wait_for_commit(dut_if)
    assert commit_sw["tag"] == tag_sw

    # SQ should drain the store to memory
    sq_write_captured = False
    for _ in range(10):
        sq_write = dut_if.read_sq_mem_write()
        if sq_write["en"]:
            sq_write_captured = True
            break
        if int(dut.u_sq.write_inflight_cnt.value) != 0:
            sq_write_captured = True
            break
        await dut_if.step()
    assert sq_write_captured, "SQ should write MMIO store data"

    sq_write = dut_if.read_sq_mem_write()
    if sq_write["en"]:
        assert sq_write["addr"] == mmio_addr, (
            f"SQ write addr={sq_write['addr']:#x}, expected {mmio_addr:#x}"
        )

    # Drive done only once the write is in flight (write_inflight_cnt != 0)
    if not (int(dut.u_sq.write_inflight_cnt.value) != 0):
        await dut_if.step()
    dut_if.drive_sq_mem_write_done()
    await dut_if.step()
    dut_if.clear_sq_mem_write_done()
    await dut_if.step()

    assert dut_if.rob_empty, "ROB should be empty after MMIO store"

    cocotb.log.info("=== Test Passed ===")


# =============================================================================
# AMO Opcode Integration Tests
# =============================================================================


async def _run_amo_test(
    dut: Any,
    op: int,
    op_name: str,
    old_val: int,
    rs2_val: int,
    expected_write: int,
) -> None:
    """Exercise both W lanes, the untouched neighbor, and independent ack delays."""
    b, _ = await setup_test(dut)
    for offset in (0, 4):
        await b.reset_dut()
        await _amo_beat(
            b, op, op_name, old_val, rs2_val, expected_write, 0x2000 + offset, 2, offset
        )


@cocotb.test()
async def test_amo_dword_and_cached_lanes(dut: Any) -> None:
    """Check the cached tier, both negative W lanes and a full-width swap."""
    b, _ = await setup_test(dut)
    for offset, size in ((4, 2), (0, 2), (0, 3)):
        await b.reset_dut()
        new = 0xDEADBEA7 if size == 2 else 0xABCD0123456789EF
        old = 0x80000001 if size == 2 else 0x8112233445566778
        await _amo_beat(
            b,
            OP_AMOSWAP_W,
            "AMOSWAP",
            old,
            new,
            new,
            0x80002000 + offset,
            size,
            2 + size,
        )


async def _amo_beat(
    dut_if: TomasuloInterface,
    op: int,
    op_name: str,
    old_val: int,
    rs2_val: int,
    expected_write: int,
    addr: int,
    size: int,
    delay: int,
) -> None:
    """Act as a byte-addressed memory and check both post-update LW reads."""
    model = TomasuloModel()
    dut_if.set_fu_ready(RS_MEM, True)
    expected_old_value = old_val if size == 3 else sext_word_to_xlen(old_val)
    lane = addr & 7
    width = 1 << size
    memory = bytearray.fromhex("f1e2d3c48596a7b8")
    memory[lane : lane + width] = old_val.to_bytes(width, "little")
    expected = memory.copy()
    expected[lane : lane + width] = expected_write.to_bytes(width, "little")

    req = AllocationRequest(
        pc=0xA100,
        dest_reg=8,
        dest_valid=True,
        is_amo=True,
    )
    tag = await dut_if.dispatch(req)
    assert tag == model.dispatch(req) == 0

    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag,
        op=op,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src2_value=rs2_val,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=size,
        mem_signed=False,
    )
    model.rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag,
        op=op,
        src1_ready=True,
        src1_value=ybase(addr),
        src2_ready=True,
        src2_value=rs2_val,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=size,
        mem_signed=False,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    for _ in range(5):
        issue = dut_if.read_rs_issue_for(RS_MEM)
        if issue["valid"]:
            break
        await dut_if.step()
    assert issue["valid"], f"MEM_RS should issue {op_name}"
    assert issue["rob_tag"] == tag

    await dut_if.step()
    dut_if.set_fu_ready(RS_MEM, False)

    # The AMO is at the ROB head and committed stores have drained.
    for _ in range(5):
        mem_req = dut_if.read_lq_mem_request()
        if mem_req["en"]:
            break
        await dut_if.step()
    assert mem_req["en"], f"LQ should issue {op_name} memory read"
    assert mem_req["addr"] == addr

    assert (mem_req["size"], mem_req["no_merge"], mem_req["kind"], mem_req["tag"]) == (
        size,
        True,
        2,
        tag,
    )
    await dut_if.step()  # accept the request
    dut_if.drive_lq_mem_response(int.from_bytes(memory, "little"), dword=True)
    await dut_if.step()  # response captures operands; MIN/MAX write immediately
    dut_if.clear_lq_mem_response()
    if op not in (OP_AMOMIN_W, OP_AMOMAX_W, OP_AMOMINU_W, OP_AMOMAXU_W):
        assert not dut_if.read_amo_mem_write()["en"], f"{op_name} skipped COMPUTE"
        await dut_if.step()  # The registered AMO result starts AMO_WRITE_ACTIVE.

    # The write is one held offer, accepted exactly on done.
    for cycle in range(delay + 1):
        amo_write = dut_if.read_amo_mem_write()
        assert amo_write == dict(
            en=True,
            addr=addr,
            tag=tag,
            cached=addr >= 0x80000000,
            dword=size == 3,
            data=expected_write if size == 3 else wbeat(expected_write),
        ), (op_name, amo_write)
        assert not dut_if.read_lq_mem_request()["en"]
        if cycle < delay:
            assert not dut_if.read_cdb_output().valid
            await dut_if.step()
    start = amo_write["addr"] & 7
    n = 8 if amo_write["dword"] else 4
    memory[start : start + n] = amo_write["data"].to_bytes(8, "little")[
        start : start + n
    ]
    assert memory == expected
    dut_if.drive_amo_mem_write_done()
    await dut_if.step()
    dut_if.clear_amo_mem_write_done()
    assert not dut_if.read_amo_mem_write()["en"]
    cdb = dut_if.read_cdb_output()
    if not cdb.valid:
        cdb = await wait_for_cdb(dut_if)
    assert cdb.tag == tag and not cdb.exception
    assert cdb.value == expected_old_value, (
        f"{op_name} CDB: expected old_val={expected_old_value:#x}, got {cdb.value:#x}"
    )

    commit = await wait_for_commit(dut_if)
    assert commit["tag"] == tag and commit["dest_valid"] and not commit["exception"]
    assert (
        commit["value"] == expected_old_value
        and commit["dest_reg"] == 8
        and commit["pc"] == 0xA100
    )
    assert dut_if.rob_empty
    dut_if.set_fu_ready(RS_MEM, True)
    for off in (0, 4):
        address = (addr & ~7) + off
        rd = 10 + off
        t = await dut_if.dispatch(make_int_req(pc=0xA104 + off, rd=rd))
        assert t == 1 + off // 4
        dut_if.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=t,
            op=OP_LW,
            src1_ready=True,
            src1_value=ybase(address),
            src2_ready=True,
            src3_ready=True,
            imm=0,
            use_imm=True,
            mem_size=2,
            mem_signed=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        served = False
        for _ in range(30):
            assert not dut_if.read_amo_mem_write()["en"]
            response = dut_if.read_cdb_output()
            if response.valid:
                break
            read = dut_if.read_lq_mem_request()
            await dut_if.step()
            if read["en"]:
                assert not served
                assert (read["addr"], read["size"], read["tag"], read["no_merge"]) == (
                    address,
                    2,
                    t,
                    False,
                )
                dut_if.drive_lq_mem_response(
                    int.from_bytes(memory, "little"), dword=True
                )
                served = True
        else:
            raise AssertionError("AMO neighbor read timed out")
        value = sext_word_to_xlen(int.from_bytes(expected[off : off + 4], "little"))
        assert response.tag == t and not response.exception and response.value == value
        retired = await wait_for_commit(dut_if)
        assert (
            retired["pc"] == 0xA104 + off
            and retired["dest_valid"]
            and not retired["exception"]
        )
        assert (retired["tag"], retired["dest_reg"], retired["value"]) == (t, rd, value)

    cocotb.log.info(f"=== {op_name} Passed ===")


@cocotb.test()
async def test_amo_add_integration(dut: Any) -> None:
    """AMOADD: mem[addr] = old + rs2, CDB = old."""
    cocotb.log.info("=== Test: AMOADD Integration ===")
    await _run_amo_test(
        dut,
        OP_AMOADD_W,
        "AMOADD",
        old_val=0x0000_1000,
        rs2_val=0x0000_0234,
        expected_write=0x0000_1234,
    )


@cocotb.test()
async def test_amo_xor_integration(dut: Any) -> None:
    """AMOXOR: mem[addr] = old ^ rs2, CDB = old."""
    cocotb.log.info("=== Test: AMOXOR Integration ===")
    await _run_amo_test(
        dut,
        OP_AMOXOR_W,
        "AMOXOR",
        old_val=0xFF00_FF00,
        rs2_val=0x0F0F_0F0F,
        expected_write=0xF00F_F00F,
    )


@cocotb.test()
async def test_amo_and_integration(dut: Any) -> None:
    """AMOAND: mem[addr] = old & rs2, CDB = old."""
    cocotb.log.info("=== Test: AMOAND Integration ===")
    await _run_amo_test(
        dut,
        OP_AMOAND_W,
        "AMOAND",
        old_val=0xFF00_FF00,
        rs2_val=0x0F0F_0F0F,
        expected_write=0x0F00_0F00,
    )


@cocotb.test()
async def test_amo_or_integration(dut: Any) -> None:
    """AMOOR: mem[addr] = old | rs2, CDB = old."""
    cocotb.log.info("=== Test: AMOOR Integration ===")
    await _run_amo_test(
        dut,
        OP_AMOOR_W,
        "AMOOR",
        old_val=0xFF00_FF00,
        rs2_val=0x0F0F_0F0F,
        expected_write=0xFF0F_FF0F,
    )


@cocotb.test()
async def test_amo_min_integration(dut: Any) -> None:
    """AMOMIN (signed): mem[addr] = min(old, rs2), CDB = old."""
    cocotb.log.info("=== Test: AMOMIN Integration ===")
    # -1 (0xFFFFFFFF) < 5 in signed comparison
    await _run_amo_test(
        dut,
        OP_AMOMIN_W,
        "AMOMIN",
        old_val=0xFFFF_FFFF,
        rs2_val=0x0000_0005,
        expected_write=0xFFFF_FFFF,
    )


@cocotb.test()
async def test_amo_max_integration(dut: Any) -> None:
    """AMOMAX (signed): mem[addr] = max(old, rs2), CDB = old."""
    cocotb.log.info("=== Test: AMOMAX Integration ===")
    # max(-1, 5) = 5 in signed comparison
    await _run_amo_test(
        dut,
        OP_AMOMAX_W,
        "AMOMAX",
        old_val=0xFFFF_FFFF,
        rs2_val=0x0000_0005,
        expected_write=0x0000_0005,
    )


@cocotb.test()
async def test_amo_minu_integration(dut: Any) -> None:
    """AMOMINU (unsigned): mem[addr] = min(old, rs2), CDB = old."""
    cocotb.log.info("=== Test: AMOMINU Integration ===")
    # 0xFFFFFFFF > 5 unsigned, so min = 5
    await _run_amo_test(
        dut,
        OP_AMOMINU_W,
        "AMOMINU",
        old_val=0xFFFF_FFFF,
        rs2_val=0x0000_0005,
        expected_write=0x0000_0005,
    )


@cocotb.test()
async def test_amo_maxu_integration(dut: Any) -> None:
    """AMOMAXU (unsigned): mem[addr] = max(old, rs2), CDB = old."""
    cocotb.log.info("=== Test: AMOMAXU Integration ===")
    # 0xFFFFFFFF > 5 unsigned, so max = 0xFFFFFFFF
    await _run_amo_test(
        dut,
        OP_AMOMAXU_W,
        "AMOMAXU",
        old_val=0xFFFF_FFFF,
        rs2_val=0x0000_0005,
        expected_write=0xFFFF_FFFF,
    )


# =============================================================================
# Stale-CDB producer-discipline probes (tag-ABA hazard)
#
# Every producer must suppress completions for flushed tags. The ROB drops
# them while the entry is free and flags writes one cycle after reallocation.
# Later writes can corrupt the new entry and wake consumers with stale data.
# Sweep flushes through FP execution and held-result cycles, then reuse the
# tag and check both CDB lanes, consumer issue, and retirement.
# =============================================================================

FP_ONE_S = 0xFFFF_FFFF_3F80_0000  # NaN-boxed 1.0f
FP_TWO_S = 0xFFFF_FFFF_4000_0000  # NaN-boxed 2.0f
FP_THREE_S = 0xFFFF_FFFF_4040_0000  # NaN-boxed 3.0f
FP_FOUR_S = 0xFFFF_FFFF_4080_0000  # NaN-boxed 4.0f
FP_SEVEN_S = 0xFFFF_FFFF_40E0_0000  # NaN-boxed 7.0f


def _read_cdb_lanes(dut: Any) -> list[CdbBroadcast]:
    """Sample both combinational CDB broadcast lanes."""
    return [
        unpack_cdb_broadcast(int(dut.o_cdb.value)),
        unpack_cdb_broadcast(int(dut.o_cdb_2.value)),
    ]


class _CdbDeliveries:
    """Track each producer by allocation, checking its registered copy separately."""

    def __init__(self, interface: TomasuloInterface) -> None:
        self.interface = interface
        self.generation: dict[int, int] = {}
        self.due: dict[tuple[int, int], CdbBroadcast] = {}
        self.delivered: dict[tuple[int, int], int] = {}

    def allocate(self, tag: int, packet: CdbBroadcast | None = None) -> None:
        generation = self.generation.get(tag, 0) + 1
        self.generation[tag] = generation
        if packet is not None:
            self.due[tag, generation] = packet

    def kill(self, tag: int) -> None:
        # A held result must still owe its transfer when the flush arrives.
        del self.due[tag, self.generation[tag]]

    async def step(self) -> None:
        dut = self.interface.dut
        await Timer(1, unit="ps")
        lanes = _read_cdb_lanes(dut)
        if all(p.valid for p in lanes):
            assert lanes[0].tag != lanes[1].tag
        for lane, packet in enumerate(lanes):
            if packet.valid:
                key = packet.tag, self.generation[packet.tag]
                assert self.due.pop(key, None) == packet, (key, packet, self.delivered)
                self.delivered[key] = lane
        await self.interface.step()
        signals = (dut.cdb_bus_qualified, dut.cdb_bus_2_qualified)
        for before, signal in zip(lanes, signals, strict=True):
            after = unpack_cdb_broadcast(int(signal.value))
            assert before.valid == after.valid
            if before.valid:
                assert after == before


def _add_pair(tags: tuple[int, int], base: int) -> tuple[CdbBroadcast, CdbBroadcast]:
    return (
        CdbBroadcast(valid=True, tag=tags[0], value=base + tags[0], fu_type=FU_ALU),
        CdbBroadcast(valid=True, tag=tags[1], value=base + tags[1], fu_type=FU_ALU2),
    )


async def _issue_adds(
    score: _CdbDeliveries, adds: tuple[CdbBroadcast, CdbBroadcast]
) -> None:
    """Queue both real ADDs before letting the integer station issue."""
    interface = score.interface
    interface.set_rs_fu_ready(False)
    for packet in adds:
        interface.drive_split_rs_dispatch(
            op=OP_ADD,
            rob_tag=packet.tag,
            src1_ready=True,
            src1_value=packet.value - packet.tag,
            src2_ready=True,
            src2_value=packet.tag,
            src3_ready=True,
        )
        await score.step()
    interface.clear_split_rs_dispatch()
    interface.set_rs_fu_ready()
    await score.step()
    issues = interface.read_rs_issue(), interface.read_int_rs_issue_2()
    assert [i["rob_tag"] for i in issues if i["valid"]] == [p.tag for p in adds]
    assert (
        interface.dut.alu_value_is_live.value and interface.dut.alu2_value_is_live.value
    )


async def _flush_held_adds(
    interface: TomasuloInterface, recovery: str, first: int, tags: tuple[int, int]
) -> _CdbDeliveries:
    """Return on the first allocation cycle after flushing two waiting ALUs.

    Use unwrapped indices through the cut. The first free index is the
    successor of the branch or, for a full flush, the old head.
    """
    dut = interface.dut
    await interface.reset_dut()
    score = _CdbDeliveries(interface)
    early = recovery == "early"
    commit = recovery == "commit"
    cut = first - 1
    if early:
        # Keep MUL and MEM immediately before the surviving ADD or branch.
        head = cut - 2 - int(tags[0] == 30)
        blockers = head, head + 1
    else:
        head = cut if commit else first
        blockers = tags[1] + 1, tags[1] + 2
    adds = _add_pair(tags, 0xA000)
    packets = {p.tag: p for p in adds}
    for fu, tag in zip((FU_MUL, FU_MEM), blockers, strict=True):
        packets[tag] = CdbBroadcast(valid=True, tag=tag, value=0xB000 + tag, fu_type=fu)

    for i in range(head):
        await interface.dispatch(AllocationRequest(pc=4 * i, is_fence=True))
    for _ in range(3):
        await interface.step()
    assert interface.rob_empty and interface.head_tag == head & 31
    interface.set_commit_hold()
    cp = interface.checkpoint_alloc_id
    last = 32 + (tags[1] if early else blockers[1])
    for index in range(head, last + 1):
        tag = index & 31
        branch = index == cut and (early or commit)
        req = AllocationRequest(pc=0x4000 + 4 * index, is_branch=branch)
        assert await interface.dispatch(req, checkpoint_save=branch) == tag
        score.allocate(tag, packets.get(tag))
    assert interface.head_tag == head & 31

    update = BranchUpdate(tag=cut, taken=True, target=0x8000, mispredicted=True)
    if commit:
        interface.drive_branch_update(update)
        await score.step()
        interface.clear_branch_update()
    await _issue_adds(score, adds)
    for tag in blockers:
        p = packets[tag]
        interface.drive_fu_complete(p.fu_type, tag, p.value)
    if early:
        interface.drive_branch_update(update)
        dut.i_early_recovery_en.value = 1
        dut.i_early_recovery_tag.value = cut
    elif commit:
        interface.set_commit_hold(False)
    await Timer(1, unit="ps")
    assert interface.read_cdb_grant() == (1 << FU_MUL) | (1 << FU_MEM), (
        "undecided: MUL and MEM did not occupy both lanes"
    )
    if commit:
        retiring = interface.read_commit()
        assert (
            retiring["valid"] and retiring["tag"] == cut and retiring["misprediction"]
        )
    await score.step()
    interface.set_commit_hold()
    interface.clear_all_fu_completes()
    interface.clear_branch_update()
    dut.i_early_recovery_en.value = 0
    await Timer(1, unit="ps")
    assert (
        dut.alu_adapter_result_pending.value and dut.alu2_adapter_result_pending.value
    )
    assert _read_cdb_lanes(dut) == list(adds), "undecided: expected both held results"

    if early or commit:
        dut.i_flush_en.value = 1
        dut.i_flush_tag.value = cut
        dut.i_early_recovery_flush.value = int(early)
        dut.i_flush_after_head_commit.value = int(commit)
        interface.drive_checkpoint_restore(cp)
    else:
        interface.drive_flush_all()
    for tag in tags:
        if not early or (tag - head) & 31 > cut - head:
            score.kill(tag)
    await score.step()
    interface.clear_flush_all()
    interface.clear_flush_en()
    interface.clear_checkpoint_restore()
    dut.i_flush_after_head_commit.value = 0
    await Timer(1, unit="ps")
    assert interface.read_alloc_response()[:2] == (True, first & 31)
    assert not score.due, score.due
    cocotb.log.info(
        f"{recovery} head={head & 31} held={tags} first={first & 31} "
        f"deliveries={score.delivered}"
    )
    return score


@cocotb.test(skip=os.getenv("FROST_TEST_SHARED_LINK") != "1")
async def test_cdb_exactly_once_wrap_and_reuse(dut: Any) -> None:
    """Only surviving ADDs may broadcast after the two higher priority grants."""
    interface, _ = await setup_test(dut)
    for recovery in ("early", "full", "commit"):
        first = 32 if recovery == "early" else 30
        score = await _flush_held_adds(interface, recovery, first, (30, 0))
        new = _add_pair((0, 1) if first == 32 else (30, 0), 0xC000)
        last = 32 + new[1].tag
        for index in range(first, last + 1):
            tag = index & 31
            interface.drive_alloc_request(
                AllocationRequest(pc=0x8000 + 4 * index, is_fence=tag == 31)
            )
            assert interface.read_alloc_response()[:2] == (True, tag)
            score.allocate(tag, next((p for p in new if p.tag == tag), None))
            await score.step()
            interface.record_allocated_tags(tag)
        interface.clear_alloc_request()
        await _issue_adds(score, new)
        for _ in range(6):
            await score.step()
        assert not score.due, score.due
        for packet in new:
            assert interface.rob_entry_done(packet.tag)
            assert await interface.read_rob_entry_value(packet.tag) == packet.value
        cocotb.log.info(f"{recovery} after reuse {score.delivered}")


@cocotb.test(skip=os.getenv("FROST_TEST_SHARED_LINK") != "1")
async def test_rob_reuse_after_flush_cdb_drain(dut: Any) -> None:
    """The first new allocation can give tag zero to a JAL in either slot."""
    interface, _ = await setup_test(dut)
    for recovery in ("early", "full", "commit"):
        for slot, tags in ((1, (0, 1)), (2, (31, 0)), (2, (0, 1)), (1, (30, 0))):
            if tags == (30, 0) and recovery != "early":
                # Rewinding to zero on a full or commit flush excludes old tag 30.
                continue
            # Tag zero is the unwrapped allocation index 32.
            first = 32 - (slot - 1)
            score = await _flush_held_adds(interface, recovery, first, tags)
            pc = 0x8000 + 4 * (slot - 1)
            jal = AllocationRequest(
                pc=pc,
                dest_valid=True,
                dest_reg=1,
                is_branch=True,
                is_jal=True,
                predicted_taken=True,
                predicted_target=pc + 16,
                branch_target=pc + 16,
            )
            if slot == 2:
                interface.drive_alloc_request(AllocationRequest(pc=pc - 4))
                interface.drive_alloc_request_2(jal)
                interface.drive_rat_rename_2(0, 1, 0)
                assert interface.read_alloc_response_2()[:2] == (True, 0)
                score.allocate(
                    31, CdbBroadcast(valid=True, tag=31, value=99, fu_type=FU_ALU)
                )
            else:
                interface.drive_alloc_request(jal)
                interface.drive_rat_rename(0, 1, 0)
            score.allocate(0)
            await score.step()
            interface.record_allocated_tags(*(i & 31 for i in range(first, 33)))
            interface.clear_alloc_requests()
            interface.clear_rat_rename()
            interface.clear_rat_rename_2()
            interface.drive_dispatch_bypass(6, 0)
            await Timer(1, unit="ps")
            assert interface.rob_entry_done(0) and dut.done_repair_valid_6.value
            for signal, enable in (
                (dut.cdb_bus, dut.u_rob.cdb_ram_wr_en),
                (dut.cdb_bus_2, dut.u_rob.cdb_ram_wr_en_2),
            ):
                assert (
                    not enable.value or unpack_cdb_broadcast(int(signal.value)).tag != 0
                )
            assert int(dut.o_bypass_value_6.value) == pc + 4
            await score.step()
            assert (
                dut.done_repair_valid_6.value
                and int(dut.o_bypass_value_6.value) == pc + 4
            )
            interface.clear_dispatch_bypasses()
            if slot == 2:
                interface.drive_fu_complete(FU_ALU, 31, 99)
                await score.step()
                interface.clear_all_fu_completes()
            await score.step()
            interface.set_commit_hold(False)
            for _ in range(12):
                await Timer(1, unit="ps")
                retiring = interface.read_commit()
                await score.step()
                if retiring["valid"] and retiring["tag"] == 0:
                    assert retiring["is_jal"] and retiring["pc"] == pc
                    assert retiring["dest_valid"] and retiring["value"] == pc + 4
                    break
            else:
                raise AssertionError("reallocated JAL did not retire")
            assert interface.rob_empty and not score.due
            cocotb.log.info(
                f"{recovery} slot={slot} repair and commit link={pc + 4:#x}"
            )


async def _drive_mispredict_partial_flush(
    dut_if: TomasuloInterface, tag_br: int, cp_id: int
) -> None:
    """Drive a branch update, then flush_en + checkpoint restore the next cycle.

    Mirrors the early-recovery shape: the resolution precedes the backend
    partial-flush pulse by one cycle.
    """
    update = BranchUpdate(tag=tag_br, taken=False, target=0x1008, mispredicted=True)
    dut_if.drive_branch_update(update)
    await dut_if.step()
    dut_if.clear_branch_update()

    dut_if.drive_flush_en(tag_br)
    dut_if.drive_checkpoint_restore(cp_id)
    await dut_if.step()
    dut_if.clear_flush_en()
    dut_if.clear_checkpoint_restore()


async def _watch_stale(
    dut_if: TomasuloInterface,
    dead_tags: set[int],
    cycles: int,
    consumer_rs: int | None = None,
) -> None:
    """Assert no CDB broadcast of any dead tag, no consumer wakeup, no commit.

    Samples both CDB lanes every cycle for `cycles` cycles.  If consumer_rs is
    given, also asserts that RS never issues (its only entry waits on a
    producer that never completes, so an issue means a false CDB wakeup).
    """
    for cyc in range(cycles):
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        for lane, cdb in enumerate(_read_cdb_lanes(dut_if.dut)):
            assert not (cdb.valid and cdb.tag in dead_tags), (
                f"STALE CDB delivery: lane{lane} broadcast tag={cdb.tag} "
                f"value=0x{cdb.value:x} {cyc} cycles into the post-flush window"
            )
        if consumer_rs is not None:
            issue = dut_if.read_rs_issue_for(consumer_rs)
            assert not issue["valid"], (
                f"False wakeup: consumer RS issued rob_tag={issue['rob_tag']} "
                f"{cyc} cycles into the post-flush window (its source producer "
                f"never completed, so only a stale broadcast can have woken it)"
            )
        commit = dut_if.read_commit()
        assert not commit["valid"], (
            f"Unexpected commit tag={commit['tag']} {cyc} cycles into the "
            f"post-flush window (head is parked on an incomplete anchor; a "
            f"commit means a stale delivery marked an entry done)"
        )


async def _stale_probe_drain_and_check_alive(
    dut_if: TomasuloInterface,
    anchor_tag: int,
    blocker_tag: int,
    expected_commits: int,
) -> None:
    """Release the head and consumer blockers to check that observation still works.

    Complete anchor_tag and blocker_tag through FP_ADD. Surviving entries
    must retire on the same signals used to watch for stale results.
    """

    async def count_commits(cycles: int) -> int:
        seen = 0
        for _ in range(cycles):
            await RisingEdge(dut_if.clock)
            await FallingEdge(dut_if.clock)
            for commit in (dut_if.read_commit(), dut_if.read_commit_2()):
                if commit["valid"]:
                    seen += 1
                    cocotb.log.info(
                        f"drain: commit tag={commit['tag']} value=0x{commit['value']:x}"
                    )
        return seen

    commits = 0
    for tag in (anchor_tag, blocker_tag):
        dut_if.drive_fu_complete(FU_FP_ADD, tag=tag, value=0x1234)
        commits += await count_commits(1)
        dut_if.clear_fu_complete(FU_FP_ADD)
        commits += await count_commits(1)

    for _ in range(10):
        commits += await count_commits(1)
        if commits >= expected_commits:
            break
    assert commits >= expected_commits, (
        f"Pipeline did not drain after releasing the anchor: "
        f"{commits}/{expected_commits} commits"
    )


async def _fp_dispatch_to_cdb_cycles(dut: Any, op: int, src1: int, src2: int) -> int:
    """Count steps from FP_RS dispatch to the result's CDB broadcast.

    Flush sweeps use this measured latency to reach both execution and
    completion cycles.
    """
    dut_if, _model = await setup_test(dut)
    tag = await dut_if.dispatch(make_fp_req(pc=0x2000, fd=3))
    dut_if.set_fu_ready(RS_FP, True)
    dut_if.drive_rs_dispatch(
        rs_type=RS_FP,
        rob_tag=tag,
        op=op,
        src1_ready=True,
        src1_value=src1,
        src2_ready=True,
        src2_value=src2,
        src3_ready=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    for steps in range(FP_ENGINE_MAX_CYCLES):
        if any(cdb.valid and cdb.tag == tag for cdb in _read_cdb_lanes(dut_if.dut)):
            return steps
        await dut_if.step()
    raise TimeoutError(f"FP op {op} did not reach the CDB")


async def _run_fp_stale_probe(
    dut: Any,
    ops: list[tuple[int, int, int, int]],
    flush_delay: int,
    watch_cycles: int,
) -> None:
    """Hold the ROB head, flush younger FP operations, and watch for stale results.

    ops contains (op, src1, src2, src3) packets dispatched consecutively.
    flush_delay counts cycles from the last RS dispatch to branch update.
    """
    dut_if, _model = await setup_test(dut)

    # Hold anchor_tag incomplete at the ROB head until the drain phase.
    anchor_tag = await dut_if.dispatch(make_int_req(pc=0x1000, rd=5))
    # Blocker feeds the post-flush consumer (never completes until drain).
    blocker_tag = await dut_if.dispatch(make_int_req(pc=0x1004, rd=6))

    cp_id = dut_if.checkpoint_alloc_id
    tag_br = await dut_if.dispatch(
        make_branch_req(pc=0x1008, predicted_taken=True, predicted_target=0x3000),
        checkpoint_save=True,
    )

    dead_tags = set()
    dut_if.set_fu_ready(RS_FP, True)
    for i, (op, src1, src2, src3) in enumerate(ops):
        tag = await dut_if.dispatch(make_fp_req(pc=0x3000 + 4 * i, fd=3 + i))
        dead_tags.add(tag)
        dut_if.drive_rs_dispatch(
            rs_type=RS_FP,
            rob_tag=tag,
            op=op,
            src1_ready=True,
            src1_value=src1,
            src2_ready=True,
            src2_value=src2,
            src3_ready=True,
            src3_value=src3,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()

    for _ in range(flush_delay):
        await dut_if.step()

    await _drive_mispredict_partial_flush(dut_if, tag_br, cp_id)

    # Reuse tag_br+1 for an INT consumer whose producer stays incomplete.
    # Any wakeup or completion before drain is stale. Wait 1 ps for
    # alloc_ready to settle, then dispatch on the first legal post-flush cycle.
    await Timer(1, unit="ps")
    reused_tag = await dut_if.dispatch(make_int_req(pc=0x4000, rd=7))
    assert reused_tag == min(dead_tags), (
        f"probe expects tag reuse at tail rewind: got {reused_tag}, "
        f"expected {min(dead_tags)}"
    )
    dut_if.set_fu_ready(RS_INT, True)
    dut_if.drive_rs_dispatch(
        rs_type=RS_INT,
        rob_tag=reused_tag,
        op=OP_ADD,
        src1_ready=False,
        src1_tag=blocker_tag,
        src2_ready=True,
        src2_value=0x10,
        src3_ready=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    await _watch_stale(dut_if, dead_tags, watch_cycles, consumer_rs=RS_INT)

    # Both blockers, the branch, and the reused consumer must drain.
    await _stale_probe_drain_and_check_alive(
        dut_if, anchor_tag, blocker_tag, expected_commits=4
    )


@cocotb.test()
async def test_stale_cdb_fdiv_partial_flush_probe(dut: Any) -> None:
    """A partially-flushed in-flight FDIV must never reach the CDB.

    Sweeps the flush alignment from before the FP_RS issue pulse to the end
    of the single-precision divide in the FP engine, reallocates the killed
    tag to an un-issuable consumer, and watches both CDB lanes for longer
    than the divide for the flushed op, false wakeups, or bogus commits.
    """
    cocotb.log.info("=== Test: Stale-CDB FDIV Partial-Flush Probe ===")
    # Use a non-pow2, non-exact divisor (7.0f / 3.0f) for full iterative S_DIV
    # coverage, and also sweep a pow2 divisor (4.0f / 2.0f) early-out path.
    latency = await _fp_dispatch_to_cdb_cycles(dut, OP_FDIV_S, FP_SEVEN_S, FP_THREE_S)
    cocotb.log.info(f"FDIV.S (7/3) dispatch-to-CDB: {latency} cycles")
    fdiv = [(OP_FDIV_S, FP_SEVEN_S, FP_THREE_S, 0)]
    # The partial flush lands two cycles after flush_delay (branch update,
    # then the flush pulse), so the last delays reach the result cycle.
    for flush_delay in sorted(
        {0, 1, 2, 3, 4, 6, 10, 20, latency - 4, latency - 3, latency - 2}
    ):
        cocotb.log.info(f"--- 7/3 flush_delay={flush_delay} ---")
        await _run_fp_stale_probe(
            dut, fdiv, flush_delay=flush_delay, watch_cycles=latency + 40
        )
    pow2_latency = await _fp_dispatch_to_cdb_cycles(dut, OP_FDIV_S, FP_FOUR_S, FP_TWO_S)
    cocotb.log.info(f"FDIV.S (4/2 pow2) dispatch-to-CDB: {pow2_latency} cycles")
    fdiv_pow2 = [(OP_FDIV_S, FP_FOUR_S, FP_TWO_S, 0)]
    for flush_delay in sorted(
        {0, 1, 2, 3, max(0, pow2_latency - 3), max(0, pow2_latency - 2)}
    ):
        cocotb.log.info(f"--- 4/2 pow2 flush_delay={flush_delay} ---")
        await _run_fp_stale_probe(
            dut, fdiv_pow2, flush_delay=flush_delay, watch_cycles=pow2_latency + 40
        )
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_stale_cdb_fmul_partial_flush_probe(dut: Any) -> None:
    """A partially-flushed FMUL in the engine and an FMA queued behind it stay dead.

    The FP engine runs one operation at a time, so the FMA waits in FP_RS
    while the FMUL runs; the flush must kill the FMUL in the engine and the
    FMA in the station, whichever is where when it lands.
    """
    cocotb.log.info("=== Test: Stale-CDB FMUL/FMA Partial-Flush Probe ===")
    ops = [
        (OP_FMUL_S, FP_TWO_S, FP_TWO_S, 0),
        (OP_FMADD_S, FP_ONE_S, FP_TWO_S, FP_FOUR_S),
    ]
    for flush_delay in [0, 1, 2, 3, 4, 6, 12, 20, 30]:
        cocotb.log.info(f"--- flush_delay={flush_delay} ---")
        await _run_fp_stale_probe(
            dut, ops, flush_delay=flush_delay, watch_cycles=FP_ENGINE_MAX_CYCLES // 2
        )
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_mem_single_delivery_misalign_collision(dut: Any) -> None:
    """A load broadcasts once despite a store fault on its grant cycle.

    The grant must pop the LQ staged result while the misaligned store's
    fault registers for the next MEM slot. Otherwise the load could
    broadcast again after retirement, corrupting a reused ROB tag.
    Sweep the store wakeup to force the collision.
    """
    cocotb.log.info("=== Test: MEM Single Delivery Under Misalign Collision ===")
    misalign_seen = 0
    for wake_delta in [-3, -2, -1, 0, 1]:
        cocotb.log.info(f"--- wake_delta={wake_delta} ---")
        dut_if, _model = await setup_test(dut)
        dut_if.dut.i_trap_misaligned_accesses.value = 1
        dut_if.set_fu_ready(RS_MEM, True)

        # Load at the ROB head: its first CDB delivery commits it via the
        # head-done bypass, so a duplicate delivery hits a freed entry.
        load_tag = await dut_if.dispatch(make_int_req(pc=0x2000, rd=5))
        blocker_tag = await dut_if.dispatch(make_int_req(pc=0x2004, rd=6))
        store_tag = await dut_if.dispatch(make_store_req(pc=0x2008))

        dut_if.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=load_tag,
            op=OP_LW,
            src1_ready=True,
            src1_value=ybase(0x1000),
            src2_ready=True,
            src3_ready=True,
            imm=0x10,
            use_imm=True,
            mem_size=2,
            mem_signed=True,
        )
        await dut_if.step()
        # Misaligned SW (addr = 0x3002, word store): src1 pending on the
        # blocker so the issue timing is controlled by the wake below.
        dut_if.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=store_tag,
            op=OP_SW,
            src1_ready=False,
            src1_tag=blocker_tag,
            src2_ready=True,
            src2_value=0xCAFE,
            src3_ready=True,
            imm=2,
            use_imm=True,
            mem_size=2,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()

        # Let the load issue and reach the memory request.
        mem_req = {"en": False}
        for _ in range(8):
            mem_req = dut_if.read_lq_mem_request()
            if mem_req["en"]:
                break
            await dut_if.step()
        assert mem_req["en"], "LQ should issue the load's memory read"
        # Let the launch register (mem_outstanding) before responding: a
        # response pulse on the launch cycle itself is not yet expected and
        # would be ignored.
        await dut_if.step()

        # Wake the store wake_delta cycles relative to the memory response,
        # so one sweep iteration lands its misalign-issue cycle exactly on
        # the load-completion grant cycle.  Negative deltas wake before the
        # response; non-negative deltas wake inside the counted window.
        if wake_delta < 0:
            dut_if.drive_fu_complete(FU_FP_ADD, tag=blocker_tag, value=0x3000)
            await dut_if.step()
            dut_if.clear_fu_complete(FU_FP_ADD)
            for _ in range(-wake_delta - 1):
                await dut_if.step()

        # Single per-cycle window: drive the response at index 0, perform a
        # delayed wake at index wake_delta, and count every CDB delivery.
        load_broadcasts = 0
        dut_if.drive_lq_mem_response(0xDEAD_BEEF)
        for idx in range(16):
            if wake_delta >= 0:
                if idx == wake_delta:
                    dut_if.drive_fu_complete(FU_FP_ADD, tag=blocker_tag, value=0x3000)
                elif idx == wake_delta + 1:
                    dut_if.clear_fu_complete(FU_FP_ADD)
            for cdb in _read_cdb_lanes(dut_if.dut):
                if cdb.valid and cdb.tag == load_tag:
                    load_broadcasts += 1
                if cdb.valid and cdb.tag == store_tag and cdb.exception:
                    misalign_seen += 1
            await RisingEdge(dut_if.clock)
            await FallingEdge(dut_if.clock)
            if idx == 0:
                dut_if.clear_lq_mem_response()
        assert load_broadcasts == 1, (
            f"load tag {load_tag} broadcast {load_broadcasts} times "
            f"(wake_delta={wake_delta}); MEM completions must deliver "
            f"exactly once"
        )
    assert misalign_seen >= 1, (
        "sweep never produced the misaligned-store exception delivery: "
        "collision alignment lost, tighten wake_delta sweep"
    )
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_stale_cdb_fdiv_full_flush_probe(dut: Any) -> None:
    """A flushed FDIV cannot broadcast, even if its result is held by contention.

    The engine kills running work, arbiter i_kill masks a same-cycle result,
    and adapter flush clears held results. Sweep the flush over execution
    and over a completed result held under contention. Reuse two dead tags
    for a blocker and a consumer that cannot issue; release contention
    before reuse in the held-result case.
    """
    cocotb.log.info("=== Test: Stale-CDB FDIV Full-Flush Probe ===")
    latency = await _fp_dispatch_to_cdb_cycles(dut, OP_FDIV_S, FP_SEVEN_S, FP_THREE_S)
    cocotb.log.info(f"FDIV.S (7/3) dispatch-to-CDB: {latency} cycles")
    for flush_delay, contend in [
        (0, False),
        (1, False),
        (2, False),
        (4, False),
        (8, False),
        (20, False),
        (latency - 2, False),
        (latency, False),
        (latency - 1, True),
        (latency + 2, True),
    ]:
        cocotb.log.info(f"--- flush_delay={flush_delay} contend={contend} ---")
        dut_if, _model = await setup_test(dut)

        tag_a = await dut_if.dispatch(make_int_req(pc=0x1000, rd=5))
        filler_a = filler_b = -1  # only used (and dispatched) when contending
        if contend:
            filler_a = await dut_if.dispatch(make_int_req(pc=0x1004, rd=8))
            filler_b = await dut_if.dispatch(make_int_req(pc=0x1008, rd=9))
        tag_div = await dut_if.dispatch(make_fp_req(pc=0x2000, fd=3))
        dut_if.set_fu_ready(RS_FP, True)
        dut_if.drive_rs_dispatch(
            rs_type=RS_FP,
            rob_tag=tag_div,
            op=OP_FDIV_S,
            src1_ready=True,
            src1_value=FP_SEVEN_S,
            src2_ready=True,
            src2_value=FP_THREE_S,
            src3_ready=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        if contend:
            dut_if.drive_fu_complete(FU_ALU, tag=filler_a, value=0xA)
            dut_if.drive_fu_complete(FU_MUL, tag=filler_b, value=0xB)

        for _ in range(flush_delay):
            await dut_if.step()

        dut_if.drive_flush_all()
        await dut_if.step()
        dut_if.clear_flush_all()

        if contend:
            # Hold contention for a few cycles after the flush, then stop.
            # The ROB discards injections for the freed filler tags.
            for _ in range(4):
                await dut_if.step()
            dut_if.clear_fu_complete(FU_ALU)
            dut_if.clear_fu_complete(FU_MUL)

        dead_tags = {tag_a, tag_div} | ({filler_a, filler_b} if contend else set())

        # Reallocate immediately: blocker takes the old head index, the
        # consumer takes the next dead index (the old FDIV index when not
        # contending) and waits on the blocker.
        await Timer(1, unit="ps")
        new_blocker = await dut_if.dispatch(make_int_req(pc=0x4000, rd=6))
        new_consumer = await dut_if.dispatch(make_int_req(pc=0x4004, rd=7))
        assert new_blocker == tag_a, (
            f"full flush should rewind tail to head: got {new_blocker}, "
            f"expected {tag_a}"
        )
        assert new_consumer in dead_tags, "consumer must reuse a dead index"
        dut_if.set_fu_ready(RS_INT, True)
        dut_if.drive_rs_dispatch(
            rs_type=RS_INT,
            rob_tag=new_consumer,
            op=OP_ADD,
            src1_ready=False,
            src1_tag=new_blocker,
            src2_ready=True,
            src2_value=0x10,
            src3_ready=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()

        # The reused tag denotes the consumer: any broadcast of it (or
        # any other dead tag) before the drain phase is a stale delivery.
        await _watch_stale(dut_if, dead_tags, latency + 40, consumer_rs=RS_INT)

        await _stale_probe_drain_and_check_alive(
            dut_if, new_blocker, new_consumer, expected_commits=2
        )
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_stale_cdb_fdiv_contention_partial_flush_probe(dut: Any) -> None:
    """A completed-but-unbroadcast FDIV killed by a partial flush stays dead.

    Injected ALU+MUL completions occupy both CDB lanes so the finished FDIV
    result waits in the FP adapter. The partial flush then lands around the
    divide's completion (swept), the contention is released, and the flushed
    result must never broadcast.
    """
    cocotb.log.info("=== Test: Stale-CDB FDIV Contention Partial-Flush Probe ===")
    latency = await _fp_dispatch_to_cdb_cycles(dut, OP_FDIV_S, FP_SEVEN_S, FP_THREE_S)
    cocotb.log.info(f"FDIV.S (7/3) dispatch-to-CDB: {latency} cycles")
    # Sweep around the completion so the kill lands while the divide is still
    # in the engine, on its result cycle, or while the adapter holds it (the
    # flush pulse follows flush_delay by two cycles).
    for flush_delay in [latency - 5, latency - 3, latency - 2, latency, latency + 3]:
        cocotb.log.info(f"--- flush_delay={flush_delay} ---")
        dut_if, _model = await setup_test(dut)

        anchor_tag = await dut_if.dispatch(make_int_req(pc=0x1000, rd=5))
        filler_a = await dut_if.dispatch(make_int_req(pc=0x1004, rd=8))
        filler_b = await dut_if.dispatch(make_int_req(pc=0x1008, rd=9))
        blocker_tag = await dut_if.dispatch(make_int_req(pc=0x100C, rd=6))

        cp_id = dut_if.checkpoint_alloc_id
        tag_br = await dut_if.dispatch(
            make_branch_req(pc=0x1010, predicted_taken=True, predicted_target=0x3000),
            checkpoint_save=True,
        )

        tag_div = await dut_if.dispatch(make_fp_req(pc=0x3000, fd=3))
        dut_if.set_fu_ready(RS_FP, True)
        dut_if.drive_rs_dispatch(
            rs_type=RS_FP,
            rob_tag=tag_div,
            op=OP_FDIV_S,
            src1_ready=True,
            src1_value=FP_SEVEN_S,
            src2_ready=True,
            src2_value=FP_THREE_S,
            src3_ready=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()

        # Occupy both CDB lanes: repeated completions of the two pre-branch
        # fillers.  ALU (slot 0) and MUL (slot 1) both outrank the FP slot, so
        # the divide's result cannot win a grant.
        dut_if.drive_fu_complete(FU_ALU, tag=filler_a, value=0xA)
        dut_if.drive_fu_complete(FU_MUL, tag=filler_b, value=0xB)

        for _ in range(flush_delay):
            await dut_if.step()

        await _drive_mispredict_partial_flush(dut_if, tag_br, cp_id)

        # Hold contention a few more cycles across the flush, then release.
        for _ in range(4):
            await dut_if.step()
        dut_if.clear_fu_complete(FU_ALU)
        dut_if.clear_fu_complete(FU_MUL)

        await _watch_stale(dut_if, {tag_div}, 60, consumer_rs=None)

        # Both blockers, the fillers, and the branch must drain.
        await _stale_probe_drain_and_check_alive(
            dut_if, anchor_tag, blocker_tag, expected_commits=5
        )
    cocotb.log.info("=== Test Passed ===")


# =============================================================================
# Ghost-alloc-during-flush probes
# =============================================================================
# LQ/SQ allocation inputs may remain valid during flush. Like the ROB, each
# queue must reject them. Otherwise allocation could overwrite a flush clear,
# creating a valid entry with no ROB allocation. It would leak capacity and
# could duplicate a tag on reuse, causing duplicate load completions.


def _pending_load_kwargs(rob_tag: int) -> dict[str, Any]:
    """Return rs_dispatch kwargs for a load whose src1 pends forever (never issues)."""
    return dict(
        rs_type=RS_MEM,
        rob_tag=rob_tag,
        op=OP_LW,
        src1_ready=False,
        src1_tag=31,
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )


def _pending_store_kwargs(rob_tag: int) -> dict[str, Any]:
    """Return rs_dispatch kwargs for a store whose src1 pends forever (never issues)."""
    return dict(
        rs_type=RS_MEM,
        rob_tag=rob_tag,
        op=OP_SW,
        src1_ready=False,
        src1_tag=31,
        src2_ready=True,
        src2_value=0xCAFE,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
    )


@cocotb.test()
async def test_lq_no_ghost_alloc_during_partial_flush(dut: Any) -> None:
    """LQ must ignore an alloc presented on a partial-flush cycle (ROB parity)."""
    cocotb.log.info("=== Test: LQ No Ghost Alloc During Partial Flush ===")
    dut_if, _model = await setup_test(dut)

    # Survivor load (older than the flush point): must outlive the flush.
    tag_l0 = await dut_if.dispatch(make_int_req(pc=0x1000, rd=5))
    dut_if.drive_rs_dispatch(**_pending_load_kwargs(tag_l0))
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    assert dut_if.lq_count == 1, "survivor load must allocate"

    # Flush point: a branch the partial flush recovers to.
    tag_br = await dut_if.dispatch(make_branch_req(pc=0x1004))

    # Victim load (younger than the branch): killed by the flush.
    tag_l2 = await dut_if.dispatch(make_int_req(pc=0x1008, rd=6))
    dut_if.drive_rs_dispatch(**_pending_load_kwargs(tag_l2))
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    assert dut_if.lq_count == 2, "victim load must allocate"

    # The event: a younger load's alloc presented on the same cycle as the
    # partial-flush pulse, carrying the tag a same-cycle dispatch would carry
    # (the pre-flush ROB tail).  The ROB rejects this alloc, and the LQ must
    # too.
    ghost_tag = (tag_l2 + 1) % 32
    dut_if.drive_rs_dispatch(**_pending_load_kwargs(ghost_tag))
    dut_if.drive_flush_en(flush_tag=tag_br)
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    dut_if.clear_flush_en()
    await dut_if.step()  # Wait before reusing flushed tags.

    assert dut_if.lq_count == 1, (
        f"lq_count={dut_if.lq_count} after flush-cycle alloc: a ghost LQ "
        f"entry was written by the un-flush-gated alloc arm (tag "
        f"{ghost_tag} was never ROB-allocated)"
    )

    # Tag-reuse phase: the ROB tail retreated to the flush point, so real
    # dispatches reuse the squashed tags, including the ghost's.
    # With the ghost present this creates a duplicate-tag LQ pair.
    tag_r1 = await dut_if.dispatch(make_int_req(pc=0x2000, rd=7))
    tag_r2 = await dut_if.dispatch(make_int_req(pc=0x2004, rd=8))
    dut_if.drive_rs_dispatch(**_pending_load_kwargs(tag_r2))
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    cocotb.log.info(f"post-flush tags: {tag_r1}, {tag_r2} (ghost was {ghost_tag})")
    assert dut_if.lq_count == 2, (
        f"lq_count={dut_if.lq_count} after tag-reuse dispatch: ghost entry "
        f"still resident (duplicate-tag pair if {ghost_tag} in "
        f"({tag_r1}, {tag_r2}))"
    )
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_sq_no_ghost_alloc_during_partial_flush(dut: Any) -> None:
    """The SQ must reject allocations during partial flush, as the ROB does.

    Flush and deferred tail pullback take priority over tail advancement.
    Accepting an allocation would leave a valid entry outside the ring,
    where a later allocation could overwrite it.
    """
    cocotb.log.info("=== Test: SQ No Ghost Alloc During Partial Flush ===")
    dut_if, _model = await setup_test(dut)

    # Survivor store (older than the flush point).
    tag_s0 = await dut_if.dispatch(make_store_req(pc=0x1000))
    dut_if.drive_rs_dispatch(**_pending_store_kwargs(tag_s0))
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    assert dut_if.sq_count == 1, "survivor store must allocate"

    # Flush point.
    tag_br = await dut_if.dispatch(make_branch_req(pc=0x1004))

    # Victim store (younger).
    tag_s2 = await dut_if.dispatch(make_store_req(pc=0x1008))
    dut_if.drive_rs_dispatch(**_pending_store_kwargs(tag_s2))
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    assert dut_if.sq_count == 2, "victim store must allocate"

    # The event: a store alloc presented on the partial-flush pulse cycle.
    ghost_tag = (tag_s2 + 1) % 32
    dut_if.drive_rs_dispatch(**_pending_store_kwargs(ghost_tag))
    dut_if.drive_flush_en(flush_tag=tag_br)
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    dut_if.clear_flush_en()
    await dut_if.step()  # pullback cycle: no alloc here by contract

    assert dut_if.sq_count == 1, (
        f"sq_count={dut_if.sq_count} after flush-cycle alloc: a ghost SQ "
        f"entry was written by the un-flush-gated alloc arm (tag "
        f"{ghost_tag} was never ROB-allocated, tail never advanced)"
    )

    # Tag-reuse phase: a real store after the pullback must allocate without
    # colliding with a ghost.
    await dut_if.dispatch(make_int_req(pc=0x2000, rd=7))  # takes one tag
    tag_r2 = await dut_if.dispatch(make_store_req(pc=0x2004))
    dut_if.drive_rs_dispatch(**_pending_store_kwargs(tag_r2))
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    assert dut_if.sq_count == 2, (
        f"sq_count={dut_if.sq_count} after tag-reuse dispatch: ghost entry "
        f"still resident"
    )
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_lq_sq_alloc_during_full_flush_ignored(dut: Any) -> None:
    """LQ and SQ reject full-flush-cycle allocations, as the ROB does.

    On trap, MRET, and FENCE-class recovery, frontend kill arrives a cycle
    later. A wrong-path or refetched instruction may still present an
    allocation during the full-flush pulse.
    """
    cocotb.log.info("=== Test: LQ/SQ Alloc During Full Flush Ignored ===")
    dut_if, _model = await setup_test(dut)

    # Pre-populate one load + one store, then raise flush_all in the same
    # cycle as a fresh load alloc, and again with a fresh store alloc.
    tag_l0 = await dut_if.dispatch(make_int_req(pc=0x1000, rd=5))
    dut_if.drive_rs_dispatch(**_pending_load_kwargs(tag_l0))
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    tag_s1 = await dut_if.dispatch(make_store_req(pc=0x1004))
    dut_if.drive_rs_dispatch(**_pending_store_kwargs(tag_s1))
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    assert dut_if.lq_count == 1 and dut_if.sq_count == 1

    dut_if.drive_rs_dispatch(**_pending_load_kwargs((tag_s1 + 1) % 32))
    dut_if.drive_flush_all()
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    dut_if.clear_flush_all()
    await dut_if.step()

    assert dut_if.lq_count == 0, (
        f"lq_count={dut_if.lq_count}: flush_all must clear the LQ and squash "
        f"the coincident alloc"
    )
    assert dut_if.sq_count == 0, (
        f"sq_count={dut_if.sq_count}: flush_all must clear the SQ and squash "
        f"the coincident alloc"
    )

    dut_if.drive_rs_dispatch(**_pending_store_kwargs((tag_s1 + 2) % 32))
    dut_if.drive_flush_all()
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    dut_if.clear_flush_all()
    await dut_if.step()

    assert dut_if.sq_count == 0, (
        f"sq_count={dut_if.sq_count}: flush_all must squash the coincident store alloc"
    )
    cocotb.log.info("=== Test Passed ===")


async def _exercise_translated_store_kill_capture(
    dut_if: TomasuloInterface, *, full_flush: bool
) -> None:
    """Kill a translated store in DMMU S2 and check payload-only capture."""
    dut = dut_if.dut
    dut_if.set_translation_active(True)

    flush_tag = 0
    if not full_flush:
        flush_tag = await dut_if.dispatch(make_branch_req(pc=0x7100))

    store_tag = await dut_if.dispatch(make_store_req(pc=0x7104))
    dut_if.set_fu_ready(RS_MEM, True)
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=store_tag,
        op=OP_SW,
        src1_ready=True,
        # Sv39 bit 38 is zero while bit 39 is one: resolve immediately as a
        # noncanonical translated-store fault without a PTW response.
        src1_value=ybase(1 << 39),
        src2_ready=True,
        src2_value=0x5A17_C0DE,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    assert dut_if.sq_count == 1, "translated store must own one SQ entry"

    # Stop at the falling edge of the first DMMU S2 cycle.  No architectural
    # consumer has sampled that cycle's outputs yet, so asserting recovery now
    # makes the next rising edge capture the raw payload in the same cycle
    # the recovery kills dmmu_out_valid.
    for _ in range(10):
        await Timer(1, unit="ps")
        if int(dut.dmmu_out_sq_capture_valid.value):
            break
        await dut_if.step()
    else:
        raise TimeoutError("translated store never reached the DMMU S2 capture stage")

    assert int(dut.dmmu_out_valid.value), (
        "negative control: S2 result was already killed"
    )
    if full_flush:
        dut_if.drive_flush_all()
    else:
        dut_if.drive_flush_en(flush_tag=flush_tag)

    await Timer(1, unit="ps")
    assert int(dut.dmmu_out_sq_capture_valid.value), (
        "recovery masked raw SQ payload capture"
    )
    assert not int(dut.dmmu_out_valid.value), "recovery did not kill dmmu_out_valid"
    assert int(dut.sq_addr_update_capture_valid.value), (
        "SQ did not take the raw payload capture"
    )
    assert not int(dut.dmmu_store_ok.value)
    assert not int(dut.dmmu_store_fault.value)
    assert not int(dut.store_issue_fire.value)

    await dut_if.step()
    if full_flush:
        dut_if.clear_flush_all()
    else:
        dut_if.clear_flush_en()

    assert dut_if.sq_count == 0, (
        "killed translated store remained architecturally visible"
    )
    for _ in range(3):
        assert not dut_if.read_sq_mem_write()["en"], (
            "killed translated store reached memory"
        )
        assert not dut_if.read_cdb_output().valid, (
            "killed translated-store fault reached CDB"
        )
        await dut_if.step()


@cocotb.test()
async def test_translated_store_raw_capture_full_flush_stays_hidden(dut: Any) -> None:
    """Full flush kills DMMU store visibility but not hidden SQ payload capture."""
    cocotb.log.info("=== Test: Translated Store Raw Capture + Full Flush ===")
    dut_if, _model = await setup_test(dut)
    await _exercise_translated_store_kill_capture(dut_if, full_flush=True)
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_translated_store_raw_capture_partial_flush_stays_hidden(
    dut: Any,
) -> None:
    """Younger partial flush kills DMMU store visibility, retaining raw capture."""
    cocotb.log.info("=== Test: Translated Store Raw Capture + Partial Flush ===")
    dut_if, _model = await setup_test(dut)
    await _exercise_translated_store_kill_capture(dut_if, full_flush=False)
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_sc_fire_yields_to_colliding_store_fault(dut: Any) -> None:
    """A store fault takes the MEM slot before a colliding SC completion.

    The fault has no separate holding state, so the SC completion waits.
    Both must broadcast exactly once, fault first, and the SC must succeed.
    SC fire ignores the live fault decision; sweep store wakeup to align it.
    """
    cocotb.log.info("=== Test: SC Fire Yields To Colliding Store Fault ===")
    collisions = 0
    for producer_at in range(0, 6):
        cocotb.log.info(f"--- producer completes at cycle {producer_at} ---")
        dut_if, _model = await setup_test(dut)
        dut_if.dut.i_trap_misaligned_accesses.value = 1
        dut_if.set_fu_ready(RS_MEM, True)
        addr = 0x1000

        # LR sets the reservation and commits.
        tag_lr = await dut_if.dispatch(
            AllocationRequest(pc=0x8000, dest_reg=5, dest_valid=True, is_lr=True)
        )
        dut_if.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=tag_lr,
            op=OP_LR_W,
            src1_ready=True,
            src1_value=ybase(addr),
            src2_ready=True,
            src3_ready=True,
            imm=0,
            use_imm=True,
            mem_size=2,
            mem_signed=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        mem_req = {"en": False}
        for _ in range(8):
            mem_req = dut_if.read_lq_mem_request()
            if mem_req["en"]:
                break
            await dut_if.step()
        assert mem_req["en"], "LQ should issue the LR memory read"
        await dut_if.step()
        dut_if.drive_lq_mem_response(0x1234_5678)
        cdb = await wait_for_cdb(dut_if)
        dut_if.clear_lq_mem_response()
        assert cdb.tag == tag_lr
        commit = await wait_for_commit(dut_if)
        assert commit["tag"] == tag_lr

        # A blocker ahead of the SC decides when the SC reaches the head; a
        # producer ahead of the store decides when the misaligned SW issues.
        blocker_tag = await dut_if.dispatch(make_int_req(pc=0x8004, rd=6))
        tag_sc = await dut_if.dispatch(
            AllocationRequest(
                pc=0x8008, dest_reg=7, dest_valid=True, is_sc=True, is_store=True
            )
        )
        producer_tag = await dut_if.dispatch(make_int_req(pc=0x800C, rd=8))
        store_tag = await dut_if.dispatch(make_store_req(pc=0x8010))
        dut_if.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=tag_sc,
            op=OP_SC_W,
            src1_ready=True,
            src1_value=ybase(addr),
            src2_ready=True,
            src2_value=0xAABB_CCDD,
            src3_ready=True,
            imm=0,
            use_imm=True,
            mem_size=2,
            mem_signed=False,
        )
        await dut_if.step()
        # Misaligned SW (addr = 0x2002, word store), waiting on the producer.
        dut_if.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=store_tag,
            op=OP_SW,
            src1_ready=False,
            src1_tag=producer_tag,
            src2_ready=True,
            src2_value=0xCAFE,
            src3_ready=True,
            imm=2,
            use_imm=True,
            mem_size=2,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        for _ in range(3):
            await dut_if.step()

        fault_at: int | None = None
        sc_at: int | None = None
        fault_count = 0
        sc_count = 0
        sc_value = None
        sc_commits = 0
        sc_commit_value = None
        sc_commit_at: int | None = None
        collided = False

        def note_sc_commits(idx: int) -> None:
            nonlocal sc_commits, sc_commit_value, sc_commit_at
            for commit in (dut_if.read_commit(), dut_if.read_commit_2()):
                if commit["valid"] and commit["tag"] == tag_sc:
                    sc_commits += 1
                    sc_commit_value = commit["value"]
                    sc_commit_at = idx if sc_commit_at is None else sc_commit_at

        def note_cdb(idx: int) -> None:
            nonlocal fault_count, fault_at, sc_count, sc_value, sc_at
            for cdb in _read_cdb_lanes(dut_if.dut):
                if cdb.valid and cdb.tag == store_tag and cdb.exception:
                    fault_count += 1
                    fault_at = idx if fault_at is None else fault_at
                if cdb.valid and cdb.tag == tag_sc:
                    sc_count += 1
                    sc_value = cdb.value
                    sc_at = idx if sc_at is None else sc_at

        # Hold the completed blocker until the fault wakeup can reach MEM.
        dut_if.set_commit_hold(True)
        for idx in range(28):
            if idx == 3:
                dut_if.set_commit_hold(False)
            if idx == 0:
                dut_if.drive_fu_complete(FU_FP_ADD, tag=blocker_tag, value=0x2000)
            elif idx == 1:
                dut_if.clear_fu_complete(FU_FP_ADD)
            if idx == producer_at and producer_at != 0:
                dut_if.drive_fu_complete(FU_FP_ADD, tag=producer_tag, value=0x2000)
            elif idx == producer_at + 1 and producer_at != 0:
                dut_if.clear_fu_complete(FU_FP_ADD)
            if producer_at == 0 and idx == 2:
                dut_if.drive_fu_complete(FU_FP_ADD, tag=producer_tag, value=0x2000)
            elif producer_at == 0 and idx == 3:
                dut_if.clear_fu_complete(FU_FP_ADD)
            await RisingEdge(dut_if.clock)
            # The SC commits inside this window; sample commits as
            # wait_for_commit does, right after the edge.
            note_sc_commits(idx)
            await FallingEdge(dut_if.clock)
            if int(dut.sc_pending_unit_inst.sc_fire_now.value) and int(
                dut.store_misalign_issue.value
            ):
                collided = True
            note_cdb(idx)
        # Keep both monitors running through a grace window that ends a few
        # cycles after the SC commit, so a repeated completion or commit
        # right after the first one is still counted.
        for idx in range(28, 56):
            if sc_commit_at is not None and idx > sc_commit_at + 4:
                break
            await RisingEdge(dut_if.clock)
            note_sc_commits(idx)
            await FallingEdge(dut_if.clock)
            note_cdb(idx)
        assert fault_count == 1, f"store fault broadcast {fault_count} times"
        assert sc_count == 1, f"SC completion broadcast {sc_count} times"
        assert sc_value == 0, f"SC should succeed, got {sc_value}"
        if collided:
            collisions += 1
            assert fault_at is not None and sc_at is not None
            assert fault_at < sc_at, (
                f"colliding fault must reach the CDB before the SC: fault {fault_at}, "
                f"SC {sc_at}"
            )
        assert sc_commits == 1, f"SC committed {sc_commits} times"
        assert sc_commit_value == 0, f"SC should commit success, got {sc_commit_value}"
    assert collisions >= 1, "the sweep never landed a fault on the SC's fire cycle"
    cocotb.log.info(f"=== Test Passed ({collisions} colliding iterations) ===")


@cocotb.test()
async def test_sc_completion_release_under_cdb_contention(dut: Any) -> None:
    """Release a held SC completion while MUL and ALU request both CDB lanes.

    A colliding store fault takes the MEM slot first. MUL wins lane 0; MEM
    outranks ALU and must win lane 1 when the SC is released. The MEM adapter
    uses ALWAYS_GRANTED=1 and ALLOW_GRANT_REFILL=0: it cannot hold a pending
    result across release without losing the incoming SC completion.
    """
    cocotb.log.info("=== Test: SC Completion Release Under CDB Contention ===")
    collisions = 0
    contended_releases = 0
    for producer_at in range(0, 6):
        cocotb.log.info(f"--- producer completes at cycle {producer_at} ---")
        dut_if, _model = await setup_test(dut)
        dut_if.dut.i_trap_misaligned_accesses.value = 1
        dut_if.set_fu_ready(RS_MEM, True)
        addr = 0x1000

        # LR sets the reservation and commits.
        tag_lr = await dut_if.dispatch(
            AllocationRequest(pc=0x8000, dest_reg=5, dest_valid=True, is_lr=True)
        )
        dut_if.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=tag_lr,
            op=OP_LR_W,
            src1_ready=True,
            src1_value=ybase(addr),
            src2_ready=True,
            src3_ready=True,
            imm=0,
            use_imm=True,
            mem_size=2,
            mem_signed=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        mem_req = {"en": False}
        for _ in range(8):
            mem_req = dut_if.read_lq_mem_request()
            if mem_req["en"]:
                break
            await dut_if.step()
        assert mem_req["en"], "LQ should issue the LR memory read"
        await dut_if.step()
        dut_if.drive_lq_mem_response(0x1234_5678)
        cdb = await wait_for_cdb(dut_if)
        dut_if.clear_lq_mem_response()
        assert cdb.tag == tag_lr
        commit = await wait_for_commit(dut_if)
        assert commit["tag"] == tag_lr

        # Two younger entries supply contention. They cannot commit while SC
        # is at the head, keeping the injected completions' tags live.
        blocker_tag = await dut_if.dispatch(make_int_req(pc=0x8004, rd=6))
        tag_sc = await dut_if.dispatch(
            AllocationRequest(
                pc=0x8008, dest_reg=7, dest_valid=True, is_sc=True, is_store=True
            )
        )
        producer_tag = await dut_if.dispatch(make_int_req(pc=0x800C, rd=8))
        store_tag = await dut_if.dispatch(make_store_req(pc=0x8010))
        jam_mul_tag = await dut_if.dispatch(make_int_req(pc=0x8014, rd=9))
        jam_alu_tag = await dut_if.dispatch(make_int_req(pc=0x8018, rd=10))
        dut_if.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=tag_sc,
            op=OP_SC_W,
            src1_ready=True,
            src1_value=ybase(addr),
            src2_ready=True,
            src2_value=0xAABB_CCDD,
            src3_ready=True,
            imm=0,
            use_imm=True,
            mem_size=2,
            mem_signed=False,
        )
        await dut_if.step()
        # Misaligned SW (addr = 0x2002, word store), waiting on the producer.
        dut_if.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=store_tag,
            op=OP_SW,
            src1_ready=False,
            src1_tag=producer_tag,
            src2_ready=True,
            src2_value=0xCAFE,
            src3_ready=True,
            imm=2,
            use_imm=True,
            mem_size=2,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        for _ in range(3):
            await dut_if.step()

        # Start contention after FP_ADD delivers the wakeups, or they would
        # starve. The store fault follows the producer by at least two cycles,
        # leaving time to contend across the SC hold and release.
        producer_drive_at = producer_at if producer_at != 0 else 2
        jam_from = producer_drive_at + 1

        fault_at: int | None = None
        sc_at: int | None = None
        fault_count = 0
        sc_count = 0
        sc_value = None
        sc_commits = 0
        sc_commit_value = None
        sc_commit_at: int | None = None
        collided = False
        sc_had_lane_partner = False

        def note_sc_commits(idx: int) -> None:
            nonlocal sc_commits, sc_commit_value, sc_commit_at
            for commit in (dut_if.read_commit(), dut_if.read_commit_2()):
                if commit["valid"] and commit["tag"] == tag_sc:
                    sc_commits += 1
                    sc_commit_value = commit["value"]
                    sc_commit_at = idx if sc_commit_at is None else sc_commit_at

        def note_cdb(idx: int) -> None:
            nonlocal fault_count, fault_at, sc_count, sc_value, sc_at
            nonlocal sc_had_lane_partner
            lanes = _read_cdb_lanes(dut_if.dut)
            for lane, cdb in enumerate(lanes):
                if cdb.valid and cdb.tag == store_tag and cdb.exception:
                    fault_count += 1
                    fault_at = idx if fault_at is None else fault_at
                if cdb.valid and cdb.tag == tag_sc:
                    sc_count += 1
                    sc_value = cdb.value
                    sc_at = idx if sc_at is None else sc_at
                    # The SC won its lane against a simultaneous request on
                    # the other one: the release really was contended.
                    if lanes[1 - lane].valid:
                        sc_had_lane_partner = True

        # Hold the completed blocker until the fault wakeup can reach MEM.
        dut_if.set_commit_hold(True)
        for idx in range(28):
            if idx == 3:
                dut_if.set_commit_hold(False)
            if idx == 0:
                dut_if.drive_fu_complete(FU_FP_ADD, tag=blocker_tag, value=0x2000)
            elif idx == 1:
                dut_if.clear_fu_complete(FU_FP_ADD)
            if idx == producer_at and producer_at != 0:
                dut_if.drive_fu_complete(FU_FP_ADD, tag=producer_tag, value=0x2000)
            elif idx == producer_at + 1 and producer_at != 0:
                dut_if.clear_fu_complete(FU_FP_ADD)
            if producer_at == 0 and idx == 2:
                dut_if.drive_fu_complete(FU_FP_ADD, tag=producer_tag, value=0x2000)
            elif producer_at == 0 and idx == 3:
                dut_if.clear_fu_complete(FU_FP_ADD)
            if idx == jam_from:
                # Keep both lanes requested. MUL wins lane 0; each MEM result,
                # including the SC completion, must beat ALU for lane 1.
                dut_if.drive_fu_complete(FU_MUL, tag=jam_mul_tag, value=0xB)
                dut_if.drive_fu_complete(FU_ALU, tag=jam_alu_tag, value=0xA)
            await RisingEdge(dut_if.clock)
            note_sc_commits(idx)
            await FallingEdge(dut_if.clock)
            if int(dut.sc_pending_unit_inst.sc_fire_now.value) and int(
                dut.store_misalign_issue.value
            ):
                collided = True
            # The release cycle proper: the SC completion wins the MEM lane
            # while the injected jam is requesting the other one.
            if int(dut.sc_cdb_transfer.value) and int(dut.o_cdb_grant.value) != (
                1 << FU_MEM
            ):
                contended_releases += 1
            note_cdb(idx)
        for idx in range(28, 56):
            if sc_commit_at is not None and idx > sc_commit_at + 4:
                break
            await RisingEdge(dut_if.clock)
            note_sc_commits(idx)
            await FallingEdge(dut_if.clock)
            note_cdb(idx)
        dut_if.clear_fu_complete(FU_MUL)
        dut_if.clear_fu_complete(FU_ALU)
        assert fault_count == 1, f"store fault broadcast {fault_count} times"
        assert sc_count == 1, f"SC completion broadcast {sc_count} times"
        assert sc_value == 0, f"SC should succeed, got {sc_value}"
        if collided:
            collisions += 1
            assert fault_at is not None and sc_at is not None
            assert fault_at < sc_at, (
                f"colliding fault must reach the CDB before the SC: fault {fault_at}, "
                f"SC {sc_at}"
            )
            # A colliding SC broadcasts after the fault, within the contention window.
            assert sc_had_lane_partner, (
                "the released SC broadcast never shared a cycle with the "
                "injected jam: CDB contention was not in place across the "
                "release"
            )
        assert sc_commits == 1, f"SC committed {sc_commits} times"
        assert sc_commit_value == 0, f"SC should commit success, got {sc_commit_value}"
    assert collisions >= 1, "the sweep never landed a fault on the SC's fire cycle"
    assert contended_releases >= 1, "no SC completion was presented under contention"
    cocotb.log.info(
        f"=== Test Passed ({collisions} colliding iterations, "
        f"{contended_releases} contended presentation cycles) ==="
    )


@cocotb.test()
async def test_older_store_fault_survives_flush_of_held_younger_fault(dut: Any) -> None:
    """Keep an older store fault when partial flush kills the held younger fault.

    The younger fault is held when the older fault arrives. A flush between
    their tags must discard the held packet while capturing the survivor;
    clearing the register would lose the older completion. Sweep the older
    store's wakeup to align this collision.
    """
    cocotb.log.info(
        "=== Test: Older Store Fault Survives Flush Of Held Younger Fault ==="
    )
    collisions = 0
    width = len(dut.store_misalign_fu_complete_reg)
    tag_width = len(dut.i_flush_tag)
    for wake_at in range(0, 6):
        cocotb.log.info(f"--- older store wakes at cycle {wake_at} ---")
        dut_if, _model = await setup_test(dut)
        dut_if.dut.i_trap_misaligned_accesses.value = 1
        dut_if.set_fu_ready(RS_MEM, True)

        # Program order: producer P, older store O (waits on P), boundary D,
        # younger store Y (ready).  The flush tag is D: Y is killed, O survives.
        producer_tag = await dut_if.dispatch(make_int_req(pc=0x3000, rd=5))
        older_tag = await dut_if.dispatch(make_store_req(pc=0x3004))
        boundary_tag = await dut_if.dispatch(make_int_req(pc=0x3008, rd=6))
        younger_tag = await dut_if.dispatch(make_store_req(pc=0x300C))

        dut_if.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=older_tag,
            op=OP_SW,
            src1_ready=False,
            src1_tag=producer_tag,
            src2_ready=True,
            src2_value=0x1111,
            src3_ready=True,
            imm=2,
            use_imm=True,
            mem_size=2,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        for _ in range(2):
            await dut_if.step()

        older_faults = 0
        younger_faults = 0
        flush_cycles = 0
        collided = False
        for idx in range(24):
            # The younger store issues at cycle 2 (its fault registers two
            # cycles later); the older store wakes at wake_at; the flush
            # boundary D is driven for the one cycle in which the younger
            # store's registered fault presents.
            if idx == 2:
                dut_if.drive_rs_dispatch(
                    rs_type=RS_MEM,
                    rob_tag=younger_tag,
                    op=OP_SW,
                    src1_ready=True,
                    src1_value=ybase(0x2000),
                    src2_ready=True,
                    src2_value=0x2222,
                    src3_ready=True,
                    imm=2,
                    use_imm=True,
                    mem_size=2,
                )
            elif idx == 3:
                dut_if.clear_rs_dispatch()
            if idx == wake_at:
                dut_if.drive_fu_complete(FU_FP_ADD, tag=producer_tag, value=0x1000)
            elif idx == wake_at + 1:
                dut_if.clear_fu_complete(FU_FP_ADD)
            held = bool(int(dut.store_misalign_fu_complete_reg.value) >> (width - 1))
            held_tag = (
                int(dut.store_misalign_fu_complete_reg.value) >> (width - 1 - tag_width)
            ) & ((1 << tag_width) - 1)
            flushing = held and held_tag == younger_tag
            if flushing:
                dut_if.drive_flush_en(boundary_tag)
                flush_cycles += 1
            # Sample the settled cycle: the flush and wakes driven above are
            # applied, so the combinational CDB lanes show exactly what the
            # ROB consumes at the coming edge.
            await ReadOnly()
            if flushing and int(dut.store_misalign_issue.value):
                collided = True
            for cdb in _read_cdb_lanes(dut_if.dut):
                if cdb.valid and cdb.exception and cdb.tag == older_tag:
                    older_faults += 1
                if cdb.valid and cdb.exception and cdb.tag == younger_tag:
                    younger_faults += 1
            await RisingEdge(dut_if.clock)
            await FallingEdge(dut_if.clock)
            if flushing:
                dut_if.clear_flush_en()
        assert flush_cycles == 1, f"younger fault held for {flush_cycles} cycles"
        assert older_faults == 1, f"older store fault broadcast {older_faults} times"
        assert younger_faults == 0, "the flushed younger fault must not broadcast"
        if collided:
            collisions += 1
    assert collisions >= 1, (
        "the sweep never aligned the older fault with the flush cycle"
    )
    cocotb.log.info(f"=== Test Passed ({collisions} colliding iterations) ===")


@cocotb.test()
async def test_unready_short_mul_does_not_backpressure_full_mul(dut: Any) -> None:
    """An unready short multiply in MUL_RS entry 0 must not stall a ready full-width MUL.

    Sweep the idle gap between two full-width MULs while an unready CLMUL holds
    entry 0 of MUL_RS. Neither the short-multiply insertion slot check nor the
    MUL_RS issue pipe may delay the second full-width MUL.
    """
    cocotb.log.info(
        "=== Test: Unready Short MUL Does Not Backpressure Full-Width MUL ==="
    )
    for delay in range(0, 5):
        dut_if, _model = await setup_test(dut)
        dut_if.set_fu_ready(RS_MUL, True)

        producer_tag = await dut_if.dispatch(make_int_req(pc=0x4000, rd=1))
        short_tag = await dut_if.dispatch(make_int_req(pc=0x4004, rd=2))
        mul1_tag = await dut_if.dispatch(make_int_req(pc=0x4008, rd=3))
        mul2_tag = await dut_if.dispatch(make_int_req(pc=0x400C, rd=4))

        # Place an unready CLMUL in MUL_RS entry 0.
        dut_if.drive_rs_dispatch(
            rs_type=RS_MUL,
            rob_tag=short_tag,
            op=OP_CLMUL,
            src1_ready=False,
            src1_tag=producer_tag,
            src2_ready=True,
            src2_value=5,
            src3_ready=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()

        # Issue the first full-width MUL from entry 1.
        dut_if.drive_rs_dispatch(
            rs_type=RS_MUL,
            rob_tag=mul1_tag,
            op=OP_MUL,
            src1_ready=True,
            src1_value=6,
            src2_ready=True,
            src2_value=7,
            src3_ready=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()

        await dut_if.step()
        issue1 = dut_if.read_rs_issue_for(RS_MUL)
        assert issue1["valid"] and issue1["rob_tag"] == mul1_tag

        seen_cdb: dict[int, int] = {}

        def record_cdb() -> None:
            for cdb in _read_cdb_lanes(dut_if.dut):
                if cdb.valid and cdb.tag in (short_tag, mul1_tag, mul2_tag):
                    seen_cdb[cdb.tag] = cdb.value

        for _ in range(delay):
            await dut_if.step()
            record_cdb()
            assert int(dut.muldiv_busy.value) == 0, (
                f"delay={delay}: empty stage2 asserted muldiv_busy from unready CLMUL"
            )

        # Dispatch a second ready full-width MUL and verify immediate issue.
        dut_if.drive_rs_dispatch(
            rs_type=RS_MUL,
            rob_tag=mul2_tag,
            op=OP_MUL,
            src1_ready=True,
            src1_value=8,
            src2_ready=True,
            src2_value=9,
            src3_ready=True,
        )
        await dut_if.step()
        record_cdb()
        dut_if.clear_rs_dispatch()
        assert int(dut.muldiv_busy.value) == 0, (
            f"delay={delay}: muldiv_busy blocked ready full-width MUL"
        )

        await dut_if.step()
        record_cdb()
        issue2 = dut_if.read_rs_issue_for(RS_MUL)
        assert issue2["valid"] and issue2["rob_tag"] == mul2_tag, (
            f"delay={delay}: second full-width MUL did not issue immediately: {issue2}"
        )

        # Wake the CLMUL and drain all three results on CDB.
        dut_if.drive_fu_complete(FU_FP_ADD, tag=producer_tag, value=3)
        await dut_if.step()
        record_cdb()
        dut_if.clear_fu_complete(FU_FP_ADD)

        for _ in range(24):
            record_cdb()
            if len(seen_cdb) == 3:
                break
            await dut_if.step()
        assert seen_cdb.get(mul1_tag) == 42
        assert seen_cdb.get(mul2_tag) == 72
        assert seen_cdb.get(short_tag) == 15
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_mmio_stores_do_not_starve_older_ready_load(dut: Any) -> None:
    """Back-to-back MMIO stores must not starve an older ready load via hole reuse.

    Two back-to-back MMIO stores commit and drain while an older producer holds
    the ROB head. A completed early load frees LQ slot 1, and a younger ready
    load reuses that hole ahead of an older ready load in slot 2 while a younger
    load in slot 3 sits staged in sq_check behind an unresolved intervening
    store. When the older load's address arrives, it must evict the younger
    staged load and complete without waiting to reach the ROB head.
    """
    cocotb.log.info("=== Test: Back-To-Back MMIO Stores Do Not Starve Older Load ===")
    dut_if, _model = await setup_test(dut)
    dut_if.set_fu_ready(RS_MEM, True)
    dut_if.set_commit_hold(True)

    mmio_addr = 0x4000_0000

    # Back-to-back MMIO stores at ROB head: S0 (tag 0) and S1 (tag 1).
    tag_s0 = await dut_if.dispatch(make_store_req(pc=0x5000))
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_s0,
        op=OP_SW,
        src1_ready=True,
        src1_value=ybase(mmio_addr),
        src2_ready=True,
        src2_value=0x11,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    await wait_for_rs_issue(dut_if, RS_MEM)
    await dut_if.step()

    tag_s1 = await dut_if.dispatch(make_store_req(pc=0x5004))
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_s1,
        op=OP_SW,
        src1_ready=True,
        src1_value=ybase(mmio_addr),
        src2_ready=True,
        src2_value=0x22,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    await wait_for_rs_issue(dut_if, RS_MEM)
    await dut_if.step()

    # Producers for the anchor load/intervening store and the older load.
    tag_p_anchor = await dut_if.dispatch(make_int_req(pc=0x5008, rd=1))
    tag_p_old = await dut_if.dispatch(make_int_req(pc=0x500C, rd=2))

    # LQ slot 0: unaddressed anchor load waiting on tag_p_anchor.
    tag_l_anchor = await dut_if.dispatch(make_int_req(pc=0x5010, rd=3))
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_l_anchor,
        op=OP_LW,
        src1_ready=False,
        src1_tag=tag_p_anchor,
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # LQ slot 1: load that completes immediately to leave a hole at slot 1.
    tag_l_hole = await dut_if.dispatch(make_int_req(pc=0x5014, rd=4))
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_l_hole,
        op=OP_LW,
        src1_ready=True,
        src1_value=ybase(0x1000),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    for _ in range(12):
        mem_req = dut_if.read_lq_mem_request()
        if mem_req["en"]:
            break
        await dut_if.step()
    assert mem_req["en"] and mem_req["addr"] == 0x1000
    await dut_if.step()
    dut_if.drive_lq_mem_response(0x1111_2222)
    cdb = await wait_for_cdb(dut_if)
    dut_if.clear_lq_mem_response()
    assert cdb.tag == tag_l_hole
    await dut_if.step()
    assert int(dut.u_lq.lq_valid.value) == 0b0000_0001

    # LQ slot 2: older load waiting on tag_p_old.
    tag_l_old = await dut_if.dispatch(make_int_req(pc=0x5018, rd=5))
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_l_old,
        op=OP_LW,
        src1_ready=False,
        src1_tag=tag_p_old,
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # Intervening store with unknown address (blocks all younger loads in SQ).
    tag_s_mid = await dut_if.dispatch(make_store_req(pc=0x501C))
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_s_mid,
        op=OP_SW,
        src1_ready=False,
        src1_tag=tag_p_anchor,
        src2_ready=True,
        src2_value=0x33,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=False,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()

    # LQ slot 3: younger load that stages in sq_check and blocks on tag_s_mid.
    tag_l_staged = await dut_if.dispatch(make_int_req(pc=0x5020, rd=6))
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_l_staged,
        op=OP_LW,
        src1_ready=True,
        src1_value=ybase(0x3000),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    for _ in range(10):
        if (
            int(dut.u_lq.sq_check_pending.value)
            and int(dut.u_lq.sq_check_rob_tag_q.value) == tag_l_staged
        ):
            break
        await dut_if.step()
    assert int(dut.u_lq.sq_check_pending.value)
    assert int(dut.u_lq.sq_check_rob_tag_q.value) == tag_l_staged

    # Fill LQ slots 4..7 with younger ready loads (all blocked by tag_s_mid).
    for idx in range(4):
        tag_fill = await dut_if.dispatch(make_int_req(pc=0x5024 + 4 * idx, rd=7 + idx))
        dut_if.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=tag_fill,
            op=OP_LW,
            src1_ready=True,
            src1_value=ybase(0x3100 + 0x100 * idx),
            src2_ready=True,
            src3_ready=True,
            imm=0,
            use_imm=True,
            mem_size=2,
            mem_signed=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        await wait_for_rs_issue(dut_if, RS_MEM)
        await dut_if.step()
    assert int(dut.u_lq.lq_valid.value) == 0b1111_1101

    # Reuse the hole at LQ slot 1 with an even younger ready load.
    tag_l_ring = await dut_if.dispatch(make_int_req(pc=0x5034, rd=11))
    dut_if.drive_rs_dispatch(
        rs_type=RS_MEM,
        rob_tag=tag_l_ring,
        op=OP_LW,
        src1_ready=True,
        src1_value=ybase(0x4000),
        src2_ready=True,
        src3_ready=True,
        imm=0,
        use_imm=True,
        mem_size=2,
        mem_signed=True,
    )
    await dut_if.step()
    dut_if.clear_rs_dispatch()
    await wait_for_rs_issue(dut_if, RS_MEM)
    await dut_if.step()
    assert int(dut.u_lq.lq_valid.value) == 0xFF
    assert int(dut.u_lq.lq_rob_tag[1].value) == tag_l_ring
    assert int(dut.u_lq.lq_rob_tag[2].value) == tag_l_old

    # Release commit hold so both back-to-back MMIO stores (S0 and S1) commit
    # and begin draining while tag_p_anchor holds the ROB head.
    dut_if.set_commit_hold(False)
    for _ in range(10):
        if dut_if.head_tag == tag_p_anchor:
            break
        await dut_if.step()
    assert dut_if.head_tag == tag_p_anchor, (
        f"Expected S0 and S1 to commit and leave tag_p_anchor at head, got {dut_if.head_tag}"
    )

    sq_draining = False
    for _ in range(10):
        sq_write = dut_if.read_sq_mem_write()
        if sq_write["en"] or int(dut.u_sq.write_inflight_cnt.value) != 0:
            sq_draining = True
            break
        await dut_if.step()
    assert sq_draining, "Back-to-back MMIO stores should begin draining"

    # Wake tag_p_old so the older load (slot 2) resolves its address (0x2000)
    # while the back-to-back MMIO stores are draining.
    # With RVY the base is a capability, which only a unit that produces
    # capabilities may broadcast (the CDB's scalar-value check): the ALU.
    wake_fu = FU_ALU if RVY else FU_FP_ADD
    dut_if.drive_fu_complete(wake_fu, tag=tag_p_old, value=ybase(0x2000))
    await dut_if.step()
    dut_if.clear_fu_complete(wake_fu)

    # The older load must evict tag_l_staged from sq_check and launch its read
    # at 0x2000 without waiting to reach the ROB head. Drain both MMIO writes
    # if needed while watching for the older load's read request.
    launched = False
    writes_completed = 0
    for _ in range(24):
        mem_req = dut_if.read_lq_mem_request()
        if mem_req["en"] and mem_req["addr"] == 0x2000:
            launched = True
            break
        if int(dut.u_sq.write_inflight_cnt.value) != 0 and writes_completed < 2:
            dut_if.drive_sq_mem_write_done()
            await dut_if.step()
            dut_if.clear_sq_mem_write_done()
            writes_completed += 1
            continue
        await dut_if.step()
    assert launched, (
        "Older ready load was starved behind younger staged load and reused hole "
        f"(staged_tag={int(dut.u_lq.sq_check_rob_tag_q.value)})"
    )
    assert dut_if.head_tag == tag_p_anchor, (
        "Older load should launch while tag_p_anchor still holds the ROB head"
    )

    await dut_if.step()
    dut_if.drive_lq_mem_response(0xCAFE_6666)
    cdb_old = await wait_for_cdb(dut_if)
    dut_if.clear_lq_mem_response()
    assert cdb_old.tag == tag_l_old
    assert cdb_old.value == sext_word_to_xlen(0xCAFE_6666)
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fences_retain_retirement_ordering(dut: Any) -> None:
    """Shared dispatch preserves fence store draining and instruction synchronization."""
    dut_if, _ = await setup_test(dut)
    await check_fence_retirement(dut_if, split=False)


@cocotb.test()
async def test_sc_behind_load_returns(dut: Any) -> None:
    """Move a failed SC to the head in a burst of disjoint cached replies."""
    port, _ = await setup_test(dut)
    port.set_fu_ready(RS_MEM, True)
    blocker = await port.dispatch(make_int_req(rd=1))
    sc = await port.dispatch(
        AllocationRequest(
            pc=0x1004, dest_reg=2, dest_valid=True, is_sc=True, is_store=True
        )
    )
    loads = [await port.dispatch(make_int_req(0x1008 + 4 * i, 3 + i)) for i in range(8)]
    slots = {}
    for cycle in range(80):
        if cycle <= len(loads):
            port.drive_rs_dispatch(
                rs_type=RS_MEM,
                rob_tag=loads[cycle - 1] if cycle else sc,
                op=OP_LW if cycle else OP_SC_W,
                src1_ready=True,
                src1_value=ybase(0x8000_0000 + 64 * cycle if cycle else 0x1000),
                src2_ready=True,
                src2_value=0xCAFE,
                src3_ready=True,
                imm=0,
                use_imm=True,
                mem_size=2,
                mem_signed=False,
            )
        else:
            port.clear_rs_dispatch()
        await Timer(1, unit="ns")
        req = port.read_lq_mem_request()
        if req["en"]:
            tag = loads[(req["addr"] - 0x8000_0000) // 64 - 1]
            assert req["id"] not in slots
            slots[req["id"]] = tag
        await port.step()
        if len(slots) == len(loads):
            break
    assert len(slots) == len(loads), slots
    port.clear_rs_dispatch()
    # Allow the final probe verdict before returning that slot. A reply
    # during its verdict requests a replay in the probe-launch configuration.
    await port.step()
    assert dut.sc_pending.value
    expected = {tag: 100 + tag for tag in loads}
    expected[sc] = 1
    port.drive_fu_complete(FU_ALU, blocker, 42)
    pending = dut.sc_pending_unit_inst
    losses = fires = 0
    for cycle in range(64):
        if cycle:
            port.clear_fu_complete(FU_ALU)
        if slots:
            slot, tag = slots.popitem()
            port.drive_lq_mem_response(100 + tag, cached=True, slot=slot)
        else:
            port.clear_lq_mem_response()
        await Timer(1, unit="ns")
        if pending.sc_can_fire.value:
            busy = bool(int(dut.lq_fu_complete.value) >> (len(dut.lq_fu_complete) - 1))
            assert bool(pending.sc_slot_ready.value) == (not busy)
            assert bool(pending.sc_fire_now.value) == (not busy)
            losses += int(busy)
            fires += int(not busy)
        for lane in _read_cdb_lanes(dut):
            if lane.valid and lane.tag != blocker:
                assert not lane.exception and lane.value == expected.pop(lane.tag)
        await port.step()
    dut._log.info("Head SC lost %d load returns, %d resolutions", losses, fires)
    assert 1 <= losses <= len(loads) and fires == 1
    assert not expected and port.rob_empty and port.lq_empty and port.sq_empty


@cocotb.test()
async def test_slot_six_vector_and_queued_fp(dut: Any) -> None:
    """Only a grant owned by the FP pipeline may advance its queued results."""
    from cocotb_tests.tomasulo.fu_shims.fp_shim_interface import unpack_fu_complete

    port, _ = await setup_test(dut)
    fp = [await port.dispatch(make_fp_req(0x1000 + 4 * i, i + 1)) for i in range(4)]
    vector = [
        await port.dispatch(make_int_req(0x1010 + 4 * i, i + 1)) for i in range(6)
    ]
    high = [await port.dispatch(make_int_req(0x1028 + 4 * i, i + 7)) for i in range(3)]
    port.set_fu_ready(RS_FP)
    for i, tag in enumerate(fp):
        value = (1023 + i) << 52
        port.drive_rs_dispatch(
            rs_type=RS_FP,
            rob_tag=tag,
            op=OP_FADD_D,
            src1_ready=True,
            src1_value=value,
            src2_ready=True,
            src2_value=value,
            src3_ready=True,
        )
        await port.step()
    port.clear_rs_dispatch()
    for _ in range(64):
        if unpack_fu_complete(int(dut.fp_pipe_adapter_to_arbiter.value))["valid"]:
            break
        await port.step()
    else:
        raise AssertionError("No pipelined add reached slot 6")

    # Three external grants, a hole with two competing winners, then
    # a hole with just MUL. Alternate the owners for the remaining adds.
    owners = [
        *vector[:3],
        None,
        fp[0],
        vector[3],
        fp[1],
        vector[4],
        fp[2],
        vector[5],
        fp[3],
    ]
    seen: list[int] = []
    for turn, owner in enumerate(owners):
        if owner in vector:
            port.drive_fu_complete(FU_FP_DIV, owner, 0xC000 + owner)
        if turn == 3:
            port.drive_fu_complete(FU_MUL, high[0], 42)
            port.drive_fu_complete(FU_MEM, high[1], 43)
        if turn == 4:
            port.drive_fu_complete(FU_MUL, high[2], 44)
        await Timer(1, unit="ns")
        result = unpack_fu_complete(int(dut.fp_pipe_adapter_to_arbiter.value))
        assert result["valid"] and result["tag"] == fp[len(seen)]
        assert result["value"] == (1024 + len(seen)) << 52
        assert bool(port.read_cdb_grant() & (1 << FU_FP_DIV)) == (owner is not None)
        lanes = [lane for lane in _read_cdb_lanes(dut) if lane.valid]
        if owner is None:
            assert [lane.tag for lane in lanes] == high[:2]
        else:
            assert [lane.tag for lane in lanes] == (
                [high[2], owner] if turn == 4 else [owner]
            )
            assert lanes[-1].fu_type == FU_FP_DIV
            if owner in fp:
                assert lanes[-1].value == result["value"]
                seen.append(owner)
            else:
                assert lanes[-1].value == 0xC000 + owner
        await port.step()
        port.clear_all_fu_completes()
    assert seen == fp
    for _ in range(16):
        await Timer(1, unit="ns")
        assert not port.read_cdb_grant()
        await port.step()
    assert port.rob_empty


@cocotb.test()
async def test_direct_mul_full_pipe_and_cdb_contention(dut: Any) -> None:
    """Direct MUL reaches occupancy 4/6 with zero credit stalls and wins CDB lane 0 under full contention."""
    dut_if, _model = await setup_test(dut)
    dut_if.set_fu_ready(RS_MUL, True)
    dut_if.set_fu_ready(RS_INT, True)
    dut_if.set_commit_hold(True)

    # Part 1: Sustained homogeneous 6-stage MULH burst (10 ops, 1/cycle) and
    # 4-stage MUL burst (10 ops, 1/cycle) through real MUL_RS + u_muldiv_shim.
    for burst_idx, (op, op_name, want_occ) in enumerate(
        ((OP_MULH, "MULH", 6), (OP_MUL, "MUL", 4))
    ):
        tags = [
            await dut_if.dispatch(
                make_int_req(pc=0xD000 + burst_idx * 0x100 + 4 * i, rd=(i % 15) + 1)
            )
            for i in range(10)
        ]
        expected_vals: dict[int, int] = {}
        peak_occ = 0
        busy_seen = 0
        for i, tag in enumerate(tags):
            src1 = (0x8000_0000_0000_0001 + (burst_idx << 8) + i * 17) & MASK_XLEN
            src2 = (0x7FFF_FFFF_FFFF_0003 + i * 29) & MASK_XLEN
            if op == OP_MULH:
                s1 = src1 - (1 << 64) if src1 & (1 << 63) else src1
                s2 = src2 - (1 << 64) if src2 & (1 << 63) else src2
                expected_vals[tag] = ((s1 * s2) >> 64) & MASK_XLEN
            else:
                expected_vals[tag] = (src1 * src2) & MASK_XLEN
            dut_if.drive_rs_dispatch(
                rs_type=RS_MUL,
                rob_tag=tag,
                op=op,
                src1_ready=True,
                src1_value=src1,
                src2_ready=True,
                src2_value=src2,
                src3_ready=True,
            )
            await Timer(1, unit="ns")
            occ = int(dut.u_muldiv_shim.mul_total_occupancy.value)
            peak_occ = max(peak_occ, occ)
            if int(dut.u_muldiv_shim.o_fu_busy.value):
                busy_seen += 1
            assert int(dut.mul_adapter_result_pending.value) == 0
            await dut_if.step()
        dut_if.clear_rs_dispatch()
        # Drain remaining in-flight ops while checking peak occupancy and zero stalls.
        for _ in range(16):
            await Timer(1, unit="ns")
            occ = int(dut.u_muldiv_shim.mul_total_occupancy.value)
            peak_occ = max(peak_occ, occ)
            if int(dut.u_muldiv_shim.o_fu_busy.value):
                busy_seen += 1
            assert int(dut.mul_adapter_result_pending.value) == 0
            await dut_if.step()
        assert peak_occ == want_occ, (op_name, peak_occ, want_occ)
        assert busy_seen == 0, f"{op_name} saw {busy_seen} unexpected o_fu_busy cycles"
        dut_if.set_commit_hold(False)
        for tag in tags:
            commit = await wait_for_commit(dut_if)
            assert commit["tag"] == tag
            assert commit["value"] == expected_vals[tag], (
                op_name,
                tag,
                hex(commit["value"]),
                hex(expected_vals[tag]),
            )
        assert dut_if.rob_empty
        dut_if.set_commit_hold(True)

    # Part 2: Simultaneous CDB contention with direct MUL completing alongside
    # MEM, both ALUs (FU_ALU + FU_ALU2), pending DIV, and FP_ADD.
    # Allocate instructions in ROB order; keep head on FP_ADD so nothing commits
    # during arbitration contention.
    t_fp = await dut_if.dispatch(make_fp_req(pc=0xE000, fd=1))
    t_div = await dut_if.dispatch(make_int_req(pc=0xE004, rd=2))
    t_mem = await dut_if.dispatch(make_int_req(pc=0xE008, rd=3))
    t_alu1 = await dut_if.dispatch(make_int_req(pc=0xE00C, rd=4))
    t_alu2 = await dut_if.dispatch(make_int_req(pc=0xE010, rd=5))
    mul_tags = [
        await dut_if.dispatch(make_int_req(pc=0xE014 + 4 * i, rd=6 + i))
        for i in range(6)
    ]

    # Start 6 consecutive MULHs so the pipeline fills to occupancy 6 and starts
    # completing one MULH per cycle.
    mul_expect: dict[int, int] = {}
    for i, tag in enumerate(mul_tags):
        a = 0x7000_0000_0000_0001 + i
        b = 0x0000_0000_0000_0004 + i
        mul_expect[tag] = ((a * b) >> 64) & MASK_XLEN
        dut_if.drive_rs_dispatch(
            rs_type=RS_MUL,
            rob_tag=tag,
            op=OP_MULH,
            src1_ready=True,
            src1_value=a,
            src2_ready=True,
            src2_value=b,
            src3_ready=True,
        )
        await dut_if.step()
    dut_if.clear_rs_dispatch()

    # Wait until the first MULH is about to complete on o_mul_fu_complete, then
    # inject simultaneous FU_MEM, FU_ALU, FU_ALU2, FU_DIV, and FU_FP_ADD requests.
    contention_started = False
    contention_checked = False
    other_expect = {
        t_fp: 0x1111_0000_0000_0001,
        t_div: 0x2222_0000_0000_0002,
        t_mem: 0x3333_0000_0000_0003,
        t_alu1: 0x4444_0000_0000_0004,
        t_alu2: 0x5555_0000_0000_0005,
    }
    remaining_external = {
        FU_FP_ADD: (t_fp, other_expect[t_fp]),
        FU_DIV: (t_div, other_expect[t_div]),
        FU_MEM: (t_mem, other_expect[t_mem]),
        FU_ALU: (t_alu1, other_expect[t_alu1]),
        FU_ALU2: (t_alu2, other_expect[t_alu2]),
    }
    mul_granted: dict[int, int] = {}
    mul_seen_counts: dict[int, int] = {tag: 0 for tag in mul_tags}
    mul_valid_cycles = 0
    for _ in range(24):
        await Timer(1, unit="ns")
        mul_valid = bool(
            int(dut.u_muldiv_shim.o_mul_fu_complete.value)
            >> (len(dut.u_muldiv_shim.o_mul_fu_complete) - 1)
        )
        if mul_valid:
            contention_started = True
        if contention_started and remaining_external:
            for fu, (tag, val) in remaining_external.items():
                dut_if.drive_fu_complete(fu, tag, val)
            await Timer(1, unit="ns")
        grant = dut_if.read_cdb_grant()
        lane0, lane1 = _read_cdb_lanes(dut)
        if mul_valid:
            mul_valid_cycles += 1
            assert (grant >> FU_MUL) & 1, "Direct MUL must always win CDB grant bit"
            assert int(dut.mul_adapter_result_pending.value) == 0
            assert lane0.valid and lane0.fu_type == FU_MUL, (lane0, lane1)
            assert lane0.tag in mul_expect, (lane0, mul_expect)
            assert lane0.value == mul_expect[lane0.tag], (
                lane0,
                hex(mul_expect[lane0.tag]),
            )
            assert not (lane1.valid and lane1.tag in mul_expect), (lane0, lane1)
            if not contention_checked and FU_MEM in remaining_external:
                # On the peak 6-way contention cycle, MUL (slot 1) takes output
                # lane 0 and MEM (slot 3) takes output lane 1; ALU, ALU2, DIV,
                # and FP_ADD wait for later cycles.
                assert int(dut.u_muldiv_shim.mul_total_occupancy.value) == 6
                assert (grant >> FU_MEM) & 1
                assert not ((grant >> FU_ALU) & 1)
                assert not ((grant >> FU_ALU2) & 1)
                assert not ((grant >> FU_DIV) & 1)
                assert not ((grant >> FU_FP_ADD) & 1)
                assert lane1.valid and lane1.fu_type == FU_MEM, (lane0, lane1)
                assert lane1.tag == t_mem and lane1.value == other_expect[t_mem], (
                    lane1,
                    t_mem,
                    hex(other_expect[t_mem]),
                )
                contention_checked = True
        if contention_started and remaining_external:
            for fu in list(remaining_external):
                if (grant >> fu) & 1:
                    del remaining_external[fu]
        for lane in (lane0, lane1):
            if lane.valid and lane.tag in mul_expect:
                mul_seen_counts[lane.tag] += 1
                assert lane.tag not in mul_granted, (
                    f"Duplicate MUL CDB broadcast for tag {lane.tag}"
                )
                mul_granted[lane.tag] = lane.value
        await dut_if.step()
        dut_if.clear_all_fu_completes()
        if len(mul_granted) == len(mul_tags) and not remaining_external:
            break

    assert contention_checked, "Never observed peak MUL+MEM+ALU+ALU2+DIV+FP contention"
    assert not remaining_external, remaining_external
    assert mul_valid_cycles == len(mul_tags), (mul_valid_cycles, len(mul_tags))
    assert all(count == 1 for count in mul_seen_counts.values()), mul_seen_counts
    assert mul_granted == mul_expect, (mul_granted, mul_expect)

    # Release commit hold and verify exact in-order architectural retirement.
    dut_if.set_commit_hold(False)
    all_order = [t_fp, t_div, t_mem, t_alu1, t_alu2, *mul_tags]
    all_vals = {**other_expect, **mul_expect}
    for tag in all_order:
        commit = await wait_for_commit(dut_if)
        assert commit["tag"] == tag
        assert commit["value"] == all_vals[tag], (
            tag,
            hex(commit["value"]),
            hex(all_vals[tag]),
        )
    assert dut_if.rob_empty


@cocotb.test()
@cocotb.parametrize(head_lane=[None, 0, 1])
async def test_mixed_products_with_both_integer_adapters_blocked(
    dut: Any, head_lane: int | None
) -> None:
    """Reserve mixed completion slots, fill ALU2, then drain in program order."""
    iface, _ = await setup_test(dut)
    iface.set_commit_hold(True)
    iface.set_fu_ready(RS_INT, False)
    iface.set_fu_ready(RS_MUL, True)
    products = [
        ("MULH", 6, 1 << 62, 12, 3),
        ("MUL", 4, 9, 7, 63),
        ("MULW", 1, 5, 7, 35),
        ("CLMUL", 1, 7, 3, 9),
        ("MULW", 1, 0x8000_0000, 1, 0xFFFF_FFFF_8000_0000),
        ("CLMUL", 1, 13, 3, 23),
    ]
    tags = [await iface.dispatch(make_int_req(rd=i + 1)) for i in range(15)]
    mul, alu, mem = tags[:6], tags[6:9], tags[9:]
    if head_lane == 1:
        # Put the first memory response at the head instead of the high product.
        mem, mul, alu = [tags[0], *tags[10:]], tags[1:7], tags[7:10]
    expected = {t: p[4] for t, p in zip(mul, products, strict=True)}
    expected.update(zip(alu, (12, 23, 14), strict=True))
    expected.update({t: 0x100 + t for t in mem})
    for i, op in enumerate(("ADD", "SH1ADD", "ADD")):
        iface.drive_rs_dispatch(
            RS_INT,
            rob_tag=alu[i],
            op=_INSTR_OPS[op],
            src1_ready=True,
            src1_value=10 + i,
            src2_ready=True,
            src2_value=1 if i == 1 else 2,
            src3_ready=True,
        )
        await iface.step()
    iface.clear_rs_dispatch()

    due: dict[int, int] = {}
    issued: set[int] = set()
    seen: set[int] = set()
    observed_full = False
    blocked = False
    mem_sent = 0
    retired = 0
    if head_lane is not None:
        iface.set_commit_hold(False)
    for cycle in range(30):
        if cycle < len(mul):
            name, _, a, b, _ = products[cycle]
            iface.drive_rs_dispatch(
                RS_MUL,
                rob_tag=mul[cycle],
                op=_INSTR_OPS[name],
                src1_ready=True,
                src1_value=a,
                src2_ready=True,
                src2_value=b,
                src3_ready=True,
            )
        if cycle in due:
            # Only a real product can take lane zero. Occupy the other lane
            # with a different live memory tag on each such cycle.
            tag = mem[mem_sent]
            iface.drive_fu_complete(FU_MEM, tag, expected[tag])
            mem_sent += 1
        await Timer(1, unit="ps")
        issue = iface.read_rs_issue_for(RS_MUL)
        if issue["valid"]:
            tag = issue["rob_tag"]
            assert tag not in issued
            issued.add(tag)
            target = cycle + products[mul.index(tag)][1]
            assert target not in due, (cycle, target, due)
            due[target] = tag
            if tag == mul[2]:
                # The two oldest integer rows present with the first word product.
                iface.set_fu_ready(RS_INT, True)
                await Timer(1, unit="ps")
        blocked |= bool(dut.muldiv_busy.value)
        observed_full |= bool(dut.alu2_adapter_full.value)
        lane0, lane1 = _read_cdb_lanes(dut)
        if cycle in due:
            assert lane0.valid and lane0.tag == due[cycle] and lane0.fu_type == FU_MUL
            assert lane1.valid and lane1.tag == mem[mem_sent - 1]
            if due[cycle] == mul[2]:
                # The older ADD takes port 0 before the younger SH1ADD.
                first = iface.read_rs_issue()
                second = iface.read_int_rs_issue_2()
                assert first["valid"] and first["rob_tag"] == alu[0]
                assert second["valid"] and second["rob_tag"] == alu[1]
        for lane in (lane0, lane1):
            if lane.valid:
                assert lane.tag not in seen and not lane.exception
                assert lane.value == expected[lane.tag], (cycle, lane, expected)
                seen.add(lane.tag)
        if head_lane is not None:
            packets = [
                unpack_cdb_broadcast(int(signal.value))
                for signal in (dut.cdb_bus_qualified, dut.cdb_bus_2_qualified)
            ]
            matches = [
                lane
                for lane, packet in enumerate(packets)
                if packet.valid
                and not packet.exception
                and retired < len(tags)
                and packet.tag == tags[retired]
            ]
            assert bool(dut.u_rob.head_successful_cdb.value) == bool(matches)
            commit = iface.read_commit()
            if not retired:
                assert commit["valid"] == bool(matches)
                if matches:
                    assert matches == [head_lane]
            if commit["valid"]:
                tag = tags[retired]
                assert (commit["tag"], commit["value"]) == (tag, expected[tag])
                retired += 1
        await iface.step()
        iface.clear_rs_dispatch()
        iface.clear_all_fu_completes()
    assert issued == set(mul) and seen == set(tags)
    assert blocked and observed_full, (blocked, observed_full)
    if head_lane is not None:
        assert retired == len(tags)
    iface.set_commit_hold(False)
    for tag in tags[retired:]:
        commit = await wait_for_commit(iface)
        assert (commit["tag"], commit["value"]) == (tag, expected[tag])
    assert iface.rob_empty


# ============================================================================
# RVY: a capability reaches an INT_RS operand whole by every route
# ============================================================================
if RVY:

    @cocotb.test()
    async def test_rvy_capability_operand_survives_cdb_wakeup(dut: Any) -> None:
        """An INT_RS operand woken from the CDB keeps its metadata and tag.

        The capability unit completes on the divider's slot. The operand must
        issue with the same value whether it was ready at dispatch or arrived
        on a registered CDB lane.
        """
        dut_if, _ = await setup_test(dut)
        cap = rvy_cap_model.pack(0x8000_1230)
        assert rvy_cap_model.tag_of(cap) and cap >> 64 != 0
        fu_div = 2

        # Route 1: ready at dispatch.
        tag = await dut_if.dispatch(make_int_req(pc=0x1000, rd=5))
        dut_if.drive_rs_dispatch(
            rob_tag=tag,
            op=0,
            src1_ready=True,
            src1_value=cap,
            src2_ready=True,
            src2_value=0,
            src3_ready=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        dut_if.set_rs_fu_ready(True)
        ready_issue = None
        for _ in range(5):
            await Timer(1, unit="ps")
            issue = dut_if.read_rs_issue()
            if issue["valid"] and issue["rob_tag"] == tag:
                ready_issue = issue
                break
            await dut_if.step()
        assert ready_issue is not None, "the ready operand did not issue"
        assert ready_issue["src1_value"] == cap, f"got {ready_issue['src1_value']:#x}"
        dut_if.set_rs_fu_ready(False)
        await dut_if.step()

        # Route 2: waiting on a producer that completes on the divider's slot.
        producer = await dut_if.dispatch(make_int_req(pc=0x1004, rd=6))
        consumer = await dut_if.dispatch(make_int_req(pc=0x1008, rd=7))
        dut_if.drive_rs_dispatch(
            rob_tag=consumer,
            op=0,
            src1_ready=False,
            src1_tag=producer,
            src2_ready=True,
            src2_value=0,
            src3_ready=True,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        dut_if.set_commit_hold(True)
        dut_if.drive_fu_complete(fu_div, tag=producer, value=cap)
        await dut_if.step()
        dut_if.clear_fu_complete(fu_div)
        dut_if.set_rs_fu_ready(True)
        woken_issue = None
        for _ in range(6):
            await Timer(1, unit="ps")
            issue = dut_if.read_rs_issue()
            if issue["valid"] and issue["rob_tag"] == consumer:
                woken_issue = issue
                break
            await dut_if.step()
        assert woken_issue is not None, "the woken operand did not issue"
        assert woken_issue["src1_value"] == cap, f"got {woken_issue['src1_value']:#x}"


# ============================================================================
# RVY: every data access is authorised by the capability in its base register
# ============================================================================
if RVY:
    _Y_W, _Y_R, _Y_LM, _Y_LG, _Y_SL = 46, 47, 50, 51, 52
    _Y_ROOT = rvy_cap_model.ROOT_META
    # Root without W (and SL, which needs W) and without R (and LM, LG, which
    # need R): both pass integrity, so only the permission refuses.
    _Y_NO_W = _Y_ROOT & ~((1 << _Y_W) | (1 << _Y_SL))
    _Y_NO_R = _Y_ROOT & ~((1 << _Y_R) | (1 << _Y_LM) | (1 << _Y_LG))
    # Exact bounds [0x8000_1000, 0x8000_1020) at address 0x8000_1000.
    _Y_BOUNDED = _Y_ROOT | (1 << 26) | (0x200 << 3) | (0x004 << 17)
    _CHERI_LOAD, _CHERI_STORE = 17, 18  # riscv_pkg::ExcCodeCheri*Fault

    def _rvy_access_ok(
        addr: int, meta: int, tag: bool, eff: int, nbytes: int, read: bool, write: bool
    ) -> bool:
        """Apply riscv_pkg::yaccess_ok without translation, from the model."""
        d = rvy_cap_model.decode(addr, meta)
        infinite = d.base == 0 and d.top >= 1 << 64
        in_range = not d.malformed and eff >= d.base and eff + nbytes <= d.top
        return (
            tag
            and not (meta >> 27) & 1
            and not d.malformed
            and (not read or bool((meta >> _Y_R) & 1))
            and (not write or bool((meta >> _Y_W) & 1))
            and (infinite or in_range)
        )

    @cocotb.test()
    async def test_rvy_store_authority(dut: Any) -> None:
        """A store its base capability refuses takes the CHERI store fault.

        The refusal is decided at MEM_RS issue over every byte of the store,
        withholds the store's issue as a PMA fault does, and completes with
        internal cause 18 and the effective address.
        """
        dut_if, _model = await setup_test(dut)
        base = 0x8000_1000
        for meta in (_Y_NO_W, _Y_NO_R, _Y_BOUNDED):
            assert not rvy_cap_model.decode(base, meta).malformed
        bounds = rvy_cap_model.decode(base, _Y_BOUNDED)
        assert (bounds.base, bounds.top) == (0x8000_1000, 0x8000_1020)
        cases = [
            # name, metadata, tag, immediate, log2(bytes)
            ("root", _Y_ROOT, True, 0, 2),
            ("untagged", _Y_ROOT, False, 0, 2),
            ("null", 0, False, 0, 2),
            ("sealed", _Y_ROOT | (1 << 27), True, 0, 2),
            ("reserved-bit", _Y_ROOT | (1 << 53), True, 0, 2),
            ("no-write", _Y_NO_W, True, 0, 2),
            ("no-read-still-stores", _Y_NO_R, True, 0, 2),
            ("bounded-first-byte", _Y_BOUNDED, True, 0, 0),
            ("bounded-last-dword", _Y_BOUNDED, True, 0x18, 3),
            ("bounded-last-byte", _Y_BOUNDED, True, 0x1F, 0),
            ("bounded-one-past", _Y_BOUNDED, True, 0x20, 0),
            ("bounded-dword-crosses-top", _Y_BOUNDED, True, 0x1C, 3),
            ("bounded-word-crosses-top", _Y_BOUNDED, True, 0x1E, 2),
            ("bounded-half-crosses-top", _Y_BOUNDED, True, 0x1F, 1),
            ("bounded-below-base", _Y_BOUNDED, True, -1, 0),
            ("bounded-dword-below-base", _Y_BOUNDED, True, -8, 3),
        ]
        refused = 0
        for tag, (name, meta, ctag, imm, size) in enumerate(cases):
            await dut_if.reset_dut()
            dut_if.set_fu_ready(RS_MEM, True)
            dut.i_trap_misaligned_accesses.value = 0
            cap = rvy_cap_model.pack(base, meta, ctag)
            eff = (base + imm) & MASK_XLEN
            ok = _rvy_access_ok(base, meta, ctag, eff, 1 << size, False, True)
            issue = await present_store_via_mem_rs(
                dut_if,
                tag=tag,
                base_addr=cap,
                store_data=0xC0DE_0000 | tag,
                imm=imm,
                op=OP_SD,
                mem_size=size,
            )
            assert issue["src1_value"] == cap, name
            assert int(dut.sq_effective_addr.value) == eff, name
            assert bool(dut.mem_iss_cheri_fault.value) != ok, name
            assert bool(dut.store_misalign_issue.value) != ok, name
            assert bool(dut.store_issue_fire.value) == ok, name
            if not ok:
                refused += 1
                await dut_if.step()
                cdb = dut_if.read_cdb_output()
                if not cdb.valid:
                    cdb = await wait_for_cdb(dut_if)
                assert cdb.tag == tag and cdb.exception, name
                assert cdb.exc_cause == _CHERI_STORE, name
                assert cdb.value == eff, name
        assert refused == 11, refused

        # Isolate the bounds veto from PMA and the ordinary alignment trap.
        # The second interval ends at 2**64. The last four bytes fit, but
        # the other four bytes of the doubleword would wrap to address zero.
        for name, addr, meta, lo, hi in (
            ("empty", base, _Y_ROOT | (1 << 26) | 0x1000, base, base),
            (
                "wrap",
                MASK_XLEN - 3,
                _Y_ROOT | (1 << 26) | 0x3FE0,
                MASK_XLEN - 31,
                1 << 64,
            ),
        ):
            span = rvy_cap_model.decode(addr, meta)
            assert not span.malformed and (span.base, span.top) == (lo, hi), name
            await dut_if.reset_dut()
            dut_if.set_fu_ready(RS_MEM, True)
            dut.i_trap_misaligned_accesses.value = 0
            await present_store_via_mem_rs(
                dut_if,
                tag=9,
                base_addr=rvy_cap_model.pack(addr, meta),
                store_data=0xDEAD_BEEF,
                op=OP_SD,
                mem_size=3,
            )
            assert not dut.store_update_without_pma.value, name
            assert dut.mem_iss_cheri_fault.value, name
            await dut_if.step()
            cdb = dut_if.read_cdb_output()
            if not cdb.valid:
                cdb = await wait_for_cdb(dut_if)
            assert cdb.valid and cdb.tag == 9 and cdb.exception, name
            assert cdb.exc_cause == _CHERI_STORE and cdb.value == addr, name

    _CBO_BLOCK = 64
    _Y_CBO_INVAL_MARK = 1 << 1  # riscv_pkg::YMemCboInvalRmBit

    def _rvy_cbo_ok(addr: int, meta: int, tag: bool, op: str, mark: bool) -> bool:
        """Apply riscv_pkg::yaccess_block_ok without translation, from the model.

        The block is the 64 bytes containing addr. Every operation needs W and
        all but CBO.ZERO need R; CBO.ZERO, CBO.INVAL and a cbo.inval executed as
        a flush (the mark) need every byte in bounds, the others one byte.
        """
        d = rvy_cap_model.decode(addr, meta)
        block = addr & ~(_CBO_BLOCK - 1)
        end = block + _CBO_BLOCK
        infinite = not d.malformed and d.base == 0 and d.top >= 1 << 64
        if op in ("CBO_ZERO", "CBO_INVAL") or mark:
            bounds_ok = block >= d.base and end <= d.top
        else:
            bounds_ok = d.top > d.base and block < d.top and end > d.base
        return (
            tag
            and not (meta >> 27) & 1
            and not d.malformed
            and (op == "CBO_ZERO" or bool((meta >> _Y_R) & 1))
            and bool((meta >> _Y_W) & 1)
            and (infinite or bounds_ok)
        )

    @cocotb.test()
    async def test_rvy_cbo_authority(dut: Any) -> None:
        """A cache-block operation its base capability refuses is the CHERI store fault.

        The check covers the 64-byte block containing cs1's address: one byte in
        bounds for CBO.CLEAN and CBO.FLUSH, every byte for CBO.INVAL, CBO.ZERO
        and a cbo.inval executed as a flush (dispatch's mark on CBO_FLUSH); R
        and W, or W alone for CBO.ZERO. A refused operation is withheld from the
        store queue and completes with internal cause 18 and cs1's address.
        """
        dut_if, _model = await setup_test(dut)
        ops = (
            ("CBO_CLEAN", False),
            ("CBO_FLUSH", False),
            ("CBO_INVAL", False),
            ("CBO_FLUSH", True),
            ("CBO_ZERO", False),
        )
        subjects = [
            # name, metadata, tag, address
            ("root", _Y_ROOT, True, 0x8000_1010),
            ("untagged", _Y_ROOT, False, 0x8000_1010),
            ("sealed", _Y_ROOT | (1 << 27), True, 0x8000_1010),
            ("no-write", _Y_NO_W, True, 0x8000_1010),
            ("no-read", _Y_NO_R, True, 0x8000_1010),
            ("bounded-part-of-block", _Y_BOUNDED, True, 0x8000_1010),
            ("bounded-block-above", _Y_BOUNDED, True, 0x8000_1040),
            ("bounded-block-below", _Y_BOUNDED, True, 0x8000_0FFF),
        ]
        tag = 0
        refused = 0
        verdicts = set()
        for name, meta, ctag, addr in subjects:
            if meta == _Y_BOUNDED:
                decoded = rvy_cap_model.decode(addr, meta)
                assert (decoded.base, decoded.top) == (0x8000_1000, 0x8000_1020), name
            for op, mark in ops:
                where = f"{name} {op}{' (inval as flush)' if mark else ''}"
                ok = _rvy_cbo_ok(addr, meta, ctag, op, mark)
                verdicts.add((op, mark, ok))
                await dut_if.reset_dut()
                dut_if.set_fu_ready(RS_MEM, True)
                dut.i_trap_misaligned_accesses.value = 0
                dut_if.drive_rs_dispatch(
                    rs_type=RS_MEM,
                    rob_tag=tag,
                    op=_INSTR_OPS[op],
                    src1_ready=True,
                    src1_value=rvy_cap_model.pack(addr, meta, ctag),
                    src2_ready=True,
                    src2_value=0,
                    src3_ready=True,
                    imm=0,
                    use_imm=True,
                    mem_needs_sq=True,
                    mem_size=3,
                    mem_signed=False,
                    rm=_Y_CBO_INVAL_MARK if mark else 0,
                )
                await dut_if.step()
                dut_if.clear_rs_dispatch()
                for _ in range(6):
                    await Timer(1, unit="ps")
                    issue = dut_if.read_rs_issue_for(RS_MEM)
                    if issue["valid"] and issue["rob_tag"] == tag:
                        break
                    await dut_if.step()
                else:
                    raise TimeoutError(f"{where}: did not issue from MEM_RS")
                assert int(dut.sq_effective_addr.value) == addr, where
                assert bool(dut.mem_iss_cheri_fault.value) != ok, where
                if not ok:
                    refused += 1
                    assert bool(dut.store_misalign_issue.value), where
                    assert not bool(dut.store_issue_fire.value), where
                    await dut_if.step()
                    cdb = dut_if.read_cdb_output()
                    if not cdb.valid:
                        cdb = await wait_for_cdb(dut_if)
                    assert cdb.tag == tag and cdb.exception, where
                    assert cdb.exc_cause == _CHERI_STORE, where
                    assert cdb.value == addr, where
                tag = (tag + 1) % 8
        # Each operation is seen both allowed and refused.
        for op, mark in ops:
            assert {(op, mark, True), (op, mark, False)} <= verdicts, (op, mark)
        assert refused == 32, refused

    @cocotb.test()
    async def test_rvy_store_authority_outranks_pma_and_alignment(dut: Any) -> None:
        """A refused store out of the PMA map and misaligned is the CHERI fault."""
        dut_if, _model = await setup_test(dut)
        await dut_if.reset_dut()
        dut_if.set_fu_ready(RS_MEM, True)
        dut.i_trap_misaligned_accesses.value = 1
        base = 0x0003_FFFF
        cap = rvy_cap_model.pack(base, _Y_ROOT, False)
        await present_store_via_mem_rs(
            dut_if, tag=9, base_addr=cap, store_data=0xDEAD_BEEF, imm=2
        )
        assert bool(dut.store_pma_issue.value)
        assert bool(dut.store_addr_misaligned.value)
        assert bool(dut.mem_iss_cheri_fault.value)
        await dut_if.step()
        cdb = dut_if.read_cdb_output()
        if not cdb.valid:
            cdb = await wait_for_cdb(dut_if)
        assert cdb.tag == 9 and cdb.exception
        assert cdb.exc_cause == _CHERI_STORE
        assert cdb.value == base + 2

    @cocotb.test()
    async def test_rvy_load_authority(dut: Any) -> None:
        """A load its base capability refuses takes the CHERI load fault.

        The refused load never asks memory for its address and completes with
        internal cause 17 and the effective address; a load without W on its
        authority is not refused.
        """
        dut_if, _model = await setup_test(dut)
        base = 0x8000_1000
        # Moving the bottom just below the cursor wraps R above it.
        # The same top then uses the other correction of both bounds.
        wrapped = _Y_ROOT | (1 << 26) | 0xFF0 | (0x004 << 17)
        decoded = rvy_cap_model.decode(base, wrapped)
        assert (decoded.base, decoded.top) == (base - 16, base + 32)
        cases = [
            ("untagged", _Y_ROOT, False, 0, False),
            ("no-read", _Y_NO_R, True, 0, False),
            ("sealed", _Y_ROOT | (1 << 27), True, 0, False),
            ("bounded-word-crosses-top", _Y_BOUNDED, True, 0x1E, False),
            ("no-write-still-loads", _Y_NO_W, True, 0, True),
            ("bounded-last-word", _Y_BOUNDED, True, 0x1C, True),
            ("wrapped-below-base", wrapped, True, -20, False),
            ("wrapped-first-word", wrapped, True, -16, True),
            ("wrapped-last-word", wrapped, True, 0x1C, True),
            ("wrapped-past-top", wrapped, True, 0x20, False),
        ]
        for name, meta, ctag, imm, expected_ok in cases:
            await dut_if.reset_dut()
            dut_if.set_fu_ready(RS_MEM, True)
            dut.i_trap_misaligned_accesses.value = 0
            eff = base + imm
            assert (
                _rvy_access_ok(base, meta, ctag, eff, 4, True, False) == expected_ok
            ), name
            tag = await dut_if.dispatch(make_int_req(pc=0xB004, rd=9))
            dut_if.drive_rs_dispatch(
                rs_type=RS_MEM,
                rob_tag=tag,
                op=OP_LW,
                src1_ready=True,
                src1_value=rvy_cap_model.pack(base, meta, ctag),
                src2_ready=True,
                src3_ready=True,
                imm=imm,
                use_imm=True,
                mem_size=2,
                mem_signed=False,
            )
            await dut_if.step()
            dut_if.clear_rs_dispatch()
            launched = False
            cdb = None
            for _ in range(12):
                await Timer(1, unit="ps")
                request = dut_if.read_lq_mem_request()
                if request["en"]:
                    launched = True
                    assert request["addr"] >> 3 == eff >> 3, name
                    break
                seen = dut_if.read_cdb_output()
                if seen.valid and seen.tag == tag:
                    cdb = seen
                    break
                await dut_if.step()
            assert launched == expected_ok, name
            if not expected_ok:
                assert cdb is not None and cdb.exception, name
                assert cdb.exc_cause == _CHERI_LOAD, name
                assert cdb.value == eff, name

    # ------------------------------------------------------------------------
    # LY and SY: the LOAD and STORE operations at capability width, marked in
    # the station's rounding-mode field (riscv_pkg::YMemCapRmBit)
    # ------------------------------------------------------------------------
    _Y_C, _Y_G = 45, 43
    _Y_NO_C = _Y_ROOT & ~((1 << _Y_C) | (1 << _Y_LM) | (1 << _Y_LG) | (1 << _Y_SL))
    _Y_NO_SL = _Y_ROOT & ~(1 << _Y_SL)
    _LOAD_ACCESS, _STORE_ACCESS = 5, 7

    async def _capability_load(
        dut: Any, dut_if: TomasuloInterface, base: int, meta: int, imm: int
    ) -> tuple[bool, Any, int]:
        """Dispatch an LY; return whether it launched, its CDB result and its tag."""
        await dut_if.reset_dut()
        dut_if.set_fu_ready(RS_MEM, True)
        dut.i_trap_misaligned_accesses.value = 0
        dut.i_lq_mem_read_hi.value = 0
        dut.i_lq_mem_read_ctag.value = 0
        tag = await dut_if.dispatch(make_int_req(pc=0xB004, rd=9))
        dut_if.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=tag,
            op=OP_LW,
            src1_ready=True,
            src1_value=rvy_cap_model.pack(base, meta, True),
            src2_ready=True,
            src3_ready=True,
            imm=imm,
            use_imm=True,
            mem_size=3,
            mem_signed=False,
            rm=1,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        for _ in range(12):
            await Timer(1, unit="ps")
            request = dut_if.read_lq_mem_request()
            if request["en"]:
                assert request["addr"] == (base + imm) & MASK_XLEN
                return True, None, tag
            seen = dut_if.read_cdb_output()
            if seen.valid and seen.tag == tag:
                return False, seen, tag
            await dut_if.step()
        raise TimeoutError("the capability load neither launched nor completed")

    @cocotb.test()
    async def test_rvy_capability_load(dut: Any) -> None:
        """An LY returns the granule and tag from memory under its authority's rules."""
        dut_if, _model = await setup_test(dut)
        base = 0x8000_1000
        low, high = 0x0000_0000_8020_0040, rvy_cap_model.ROOT_META | (1 << 27)
        # (authority, tag in memory, tag expected in the register)
        cases = [(_Y_ROOT, 1, True), (_Y_ROOT, 0, False), (_Y_NO_C, 1, False)]
        for meta, mem_tag, expected_tag in cases:
            launched, _cdb, tag = await _capability_load(dut, dut_if, base, meta, 0)
            assert launched
            assert int(dut.o_lq_mem_read_cap.value) == 1
            await dut_if.step()
            dut.i_lq_mem_read_hi.value = high
            dut.i_lq_mem_read_ctag.value = mem_tag
            dut_if.drive_lq_mem_response(low, dword=True)
            await dut_if.step()
            dut_if.clear_lq_mem_response()
            dut.i_lq_mem_read_hi.value = 0
            dut.i_lq_mem_read_ctag.value = 0
            cdb = dut_if.read_cdb_output()
            if not (cdb.valid and cdb.tag == tag):
                cdb = await wait_for_cdb(dut_if)
            assert cdb.tag == tag and not cdb.exception
            # The sealed capability keeps its metadata whatever the authority.
            assert cdb.value == rvy_cap_model.pack(low, high, expected_tag), (
                f"authority {meta:#x} tag {mem_tag}: got {cdb.value:#x}"
            )

    @cocotb.test()
    async def test_rvy_capability_load_faults(dut: Any) -> None:
        """An LY checks 16 bytes, must be aligned, and must be in cached memory."""
        dut_if, _model = await setup_test(dut)
        cases = [
            # 16 bytes do not fit the last 8 of [base, base + 0x20).
            ("bounds over 16 bytes", 0x8000_1000, _Y_BOUNDED, 0x18, _CHERI_LOAD),
            ("misaligned", 0x8000_1000, _Y_ROOT, 8, _LOAD_ACCESS),
            # The authority's refusal outranks the alignment fault.
            ("misaligned and refused", 0x8000_1000, _Y_NO_R, 8, _CHERI_LOAD),
            ("low RAM", 0x0002_0000, _Y_ROOT, 0, _LOAD_ACCESS),
            ("device window", 0x4000_0000, _Y_ROOT, 0, _LOAD_ACCESS),
            ("carry to device", 0x3FFF_FFF0, _Y_ROOT, 16, _LOAD_ACCESS),
            ("below DDR", 0x8000_0000, _Y_ROOT, -16, _LOAD_ACCESS),
            ("high alias", 0x1000_8000_0000, _Y_ROOT, 0, _LOAD_ACCESS),
        ]
        for name, base, meta, imm, cause in cases:
            launched, cdb, _tag = await _capability_load(dut, dut_if, base, meta, imm)
            assert not launched, name
            assert cdb.exception and cdb.exc_cause == cause, f"{name}: {cdb.exc_cause}"
            assert cdb.value == base + imm, name

    @cocotb.test()
    async def test_rvy_capability_store(dut: Any) -> None:
        """An SY stores the tag its authority allows, or faults before the queue."""
        dut_if, _model = await setup_test(dut)
        base = 0x8000_1000
        global_meta = rvy_cap_model.ROOT_META
        local_meta = rvy_cap_model.ROOT_META & ~(1 << _Y_G)
        cases = [
            # name, base, authority, imm, stored metadata, stored tag, tag out, cause
            ("tagged", base, _Y_ROOT, 0, global_meta, True, 1, None),
            ("untagged", base, _Y_ROOT, 0, global_meta, False, 0, None),
            ("no C", base, _Y_NO_C, 0, global_meta, True, 0, None),
            ("no SL, global", base, _Y_NO_SL, 0, global_meta, True, 1, None),
            ("no SL, local", base, _Y_NO_SL, 0, local_meta, True, 0, None),
            ("SL, local", base, _Y_ROOT, 0, local_meta, True, 1, None),
            ("bounds over 16 bytes", base, _Y_BOUNDED, 0x18, global_meta, True, 1, 18),
            ("misaligned", base, _Y_ROOT, 8, global_meta, True, 1, _STORE_ACCESS),
            ("misaligned and refused", base, _Y_NO_W, 8, global_meta, True, 0, 18),
            ("low RAM", 0x2_0000, _Y_ROOT, 0, global_meta, True, 1, _STORE_ACCESS),
            ("device", 0x4000_0000, _Y_ROOT, 0, global_meta, True, 1, _STORE_ACCESS),
            (
                "carry to device",
                0x3FFF_FFF0,
                _Y_ROOT,
                16,
                global_meta,
                True,
                1,
                _STORE_ACCESS,
            ),
            ("carry to DDR", 0x7FFF_F810, _Y_ROOT, 2032, global_meta, True, 1, None),
            (
                "borrow from DDR",
                0x8000_07F0,
                _Y_ROOT,
                -2048,
                global_meta,
                True,
                1,
                _STORE_ACCESS,
            ),
            (
                "high alias",
                0x1000_8000_0000,
                _Y_ROOT,
                0,
                global_meta,
                True,
                1,
                _STORE_ACCESS,
            ),
        ]
        for tag, case in enumerate(cases):
            name, addr, auth, imm, meta, ctag, tag_out, cause = case
            await dut_if.reset_dut()
            dut_if.set_fu_ready(RS_MEM, True)
            dut.i_trap_misaligned_accesses.value = 0
            value = rvy_cap_model.pack(0x8030_0000, meta, ctag)
            dut_if.drive_rs_dispatch(
                rs_type=RS_MEM,
                rob_tag=tag,
                op=OP_SD,
                src1_ready=True,
                src1_value=rvy_cap_model.pack(addr, auth, True),
                src2_ready=True,
                src2_value=value,
                src3_ready=True,
                imm=imm,
                use_imm=True,
                mem_needs_sq=True,
                mem_size=3,
                mem_signed=False,
                rm=1,
            )
            await dut_if.step()
            dut_if.clear_rs_dispatch()
            for _ in range(6):
                await Timer(1, unit="ps")
                issue = dut_if.read_rs_issue_for(RS_MEM)
                if issue["valid"] and issue["rob_tag"] == tag:
                    break
                await dut_if.step()
            else:
                raise TimeoutError(name)
            eff = addr + imm
            assert int(dut.sq_effective_addr.value) == eff, name
            assert int(dut.mem_iss_is_cap.value) == 1, name
            assert bool(dut.store_issue_fire.value) == (cause is None), name
            assert bool(dut.store_misalign_issue.value) == (cause is not None), name
            if cause is None:
                # The queue takes the granule as memory holds it, with the
                # tag the authority allows.
                update = int(dut.sq_data_update.value)
                granule = update & ((1 << 129) - 1)
                assert granule == (tag_out << 128) | (meta << 64) | 0x8030_0000, name
            else:
                await dut_if.step()
                cdb = dut_if.read_cdb_output()
                if not cdb.valid:
                    cdb = await wait_for_cdb(dut_if)
                assert cdb.tag == tag and cdb.exception, name
                assert cdb.exc_cause == cause, f"{name}: {cdb.exc_cause}"
                assert cdb.value == eff, name

    # ------------------------------------------------------------------------
    # LR.Y, SC.Y and AMOSWAP.Y: the LR, SC and AMOSWAP operations at capability
    # width, with the same mark. They may use cached main memory only
    # (riscv_pkg::pma_cap_atomic_ok).
    # ------------------------------------------------------------------------
    _Y_NO_R_W = _Y_ROOT & ~(
        (1 << _Y_W) | (1 << _Y_SL) | (1 << _Y_R) | (1 << _Y_LM) | (1 << _Y_LG)
    )

    async def _capability_lq_atomic(
        dut: Any,
        dut_if: TomasuloInterface,
        op: int,
        base: int,
        meta: int,
        src2: int = 0,
    ) -> tuple[bool, Any, int]:
        """Dispatch an LR.Y or AMOSWAP.Y; return launched, its fault and its tag."""
        await dut_if.reset_dut()
        dut_if.set_fu_ready(RS_MEM, True)
        dut.i_trap_misaligned_accesses.value = 0
        dut.i_lq_mem_read_hi.value = 0
        dut.i_lq_mem_read_ctag.value = 0
        is_lr = op == OP_LR_W
        req = AllocationRequest(
            pc=0xB100, dest_reg=9, dest_valid=True, is_lr=is_lr, is_amo=not is_lr
        )
        tag = await dut_if.dispatch(req)
        dut_if.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=tag,
            op=op,
            src1_ready=True,
            src1_value=rvy_cap_model.pack(base, meta, True),
            src2_ready=True,
            src2_value=src2,
            src3_ready=True,
            imm=0,
            use_imm=True,
            mem_size=3,
            mem_signed=False,
            rm=1,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        for _ in range(30):
            await Timer(1, unit="ps")
            request = dut_if.read_lq_mem_request()
            if request["en"]:
                assert request["addr"] == base
                assert int(dut.o_lq_mem_read_cap.value) == 1
                return True, None, tag
            seen = dut_if.read_cdb_output()
            if seen.valid and seen.tag == tag:
                return False, seen, tag
            await dut_if.step()
        raise TimeoutError("the capability atomic neither launched nor completed")

    async def _respond_granule(
        dut: Any, dut_if: TomasuloInterface, low: int, high: int, tag: int, cycles: int
    ) -> None:
        """Answer the launched read with one granule, {tag, high, low}."""
        await dut_if.step()
        dut.i_lq_mem_read_hi.value = high
        dut.i_lq_mem_read_ctag.value = tag
        dut_if.drive_lq_mem_response(low, dword=True)
        for _ in range(cycles):
            await dut_if.step()
        dut_if.clear_lq_mem_response()
        dut.i_lq_mem_read_hi.value = 0
        dut.i_lq_mem_read_ctag.value = 0

    @cocotb.test()
    async def test_rvy_lr_y(dut: Any) -> None:
        """LR.Y returns the granule and tag under its authority's load rules."""
        dut_if, _model = await setup_test(dut)
        base = 0x8000_1000
        low, high = 0x0000_0000_8020_0040, rvy_cap_model.ROOT_META
        # (authority, tag in memory, tag expected in the register)
        for meta, mem_tag, expected_tag in [
            (_Y_ROOT, 1, True),
            (_Y_ROOT, 0, False),
            (_Y_NO_C, 1, False),
        ]:
            launched, _cdb, tag = await _capability_lq_atomic(
                dut, dut_if, OP_LR_W, base, meta
            )
            assert launched
            await _respond_granule(dut, dut_if, low, high, mem_tag, 1)
            cdb = dut_if.read_cdb_output()
            if not (cdb.valid and cdb.tag == tag):
                cdb = await wait_for_cdb(dut_if)
            assert cdb.tag == tag and not cdb.exception
            got = cdb.value
            assert rvy_cap_model.addr_of(got) == low
            assert rvy_cap_model.tag_of(got) == expected_tag, (
                f"authority {meta:#x} tag {mem_tag}: got {got:#x}"
            )
            if meta == _Y_ROOT:
                assert got == rvy_cap_model.pack(low, high, expected_tag)
            # The reservation is the granule's address at doubleword size.
            assert int(dut.u_lq.reservation_valid.value) == 1
            assert int(dut.u_lq.reservation_addr.value) == base
            assert int(dut.u_lq.reservation_size.value) == 3

    @cocotb.test()
    async def test_rvy_amoswap_y(dut: Any) -> None:
        """AMOSWAP.Y writes cs2's granule and tag and returns the old granule."""
        dut_if, _model = await setup_test(dut)
        base = 0x8000_1000
        old_low, old_high = 0x0000_0000_8020_0040, rvy_cap_model.ROOT_META
        global_meta = rvy_cap_model.ROOT_META
        local_meta = rvy_cap_model.ROOT_META & ~(1 << _Y_G)
        cases = [
            # name, authority, cs2 metadata, cs2 tag, stored tag, loaded tag
            ("tagged", _Y_ROOT, global_meta, True, 1, True),
            ("untagged cs2", _Y_ROOT, global_meta, False, 0, True),
            ("no C", _Y_NO_C, global_meta, True, 0, False),
            ("no SL, local", _Y_NO_SL, local_meta, True, 0, True),
            ("no SL, global", _Y_NO_SL, global_meta, True, 1, True),
        ]
        for name, auth, meta, ctag, stored, loaded in cases:
            cs2 = rvy_cap_model.pack(0x8030_0000, meta, ctag)
            launched, _cdb, tag = await _capability_lq_atomic(
                dut, dut_if, OP_AMOSWAP_W, base, auth, src2=cs2
            )
            assert launched, name
            await _respond_granule(dut, dut_if, old_low, old_high, 1, 2)
            write = None
            for _ in range(6):
                write = dut_if.read_amo_mem_write()
                if write["en"]:
                    break
                await dut_if.step()
            assert write is not None and write["en"], name
            assert write["addr"] == base, name
            assert write["data"] == 0x8030_0000, name
            assert int(dut.o_amo_mem_write_cap.value) == 1, name
            assert int(dut.o_amo_mem_write_hi.value) == meta, name
            assert int(dut.o_amo_mem_write_ctag.value) == stored, name
            # The wide result is selected while the memory port waits.
            # It must stay invisible until the write is acknowledged.
            for _ in range(3):
                await dut_if.step()
                assert dut_if.read_amo_mem_write() == write, name
                assert not int(dut.u_lq.lq_data_valid.value), name
                assert not any(lane.valid for lane in _read_cdb_lanes(dut)), name
            dut_if.drive_amo_mem_write_done()
            cdb = await wait_for_cdb(dut_if)
            dut_if.clear_amo_mem_write_done()
            assert cdb.tag == tag and not cdb.exception, name
            assert rvy_cap_model.addr_of(cdb.value) == old_low, name
            assert rvy_cap_model.tag_of(cdb.value) == loaded, name
            if loaded:
                assert cdb.value == rvy_cap_model.pack(old_low, old_high, True), name

    @cocotb.test()
    async def test_rvy_capability_atomic_faults(dut: Any) -> None:
        """Capability atomics check 16 bytes, alignment and cached memory."""
        dut_if, _model = await setup_test(dut)
        ddr, low_ram = 0x8000_1000, 0x0002_0000
        cases = [
            # name, operation, base, authority, cause
            ("lr.y in low RAM", OP_LR_W, low_ram, _Y_ROOT, _LOAD_ACCESS),
            ("lr.y misaligned", OP_LR_W, ddr + 8, _Y_ROOT, _LOAD_ACCESS),
            ("lr.y in a device window", OP_LR_W, 0x4000_0000, _Y_ROOT, _LOAD_ACCESS),
            ("lr.y without R", OP_LR_W, ddr, _Y_NO_R, _CHERI_LOAD),
            ("lr.y without R, misaligned", OP_LR_W, ddr + 8, _Y_NO_R, _CHERI_LOAD),
            ("amoswap.y in low RAM", OP_AMOSWAP_W, low_ram, _Y_ROOT, _STORE_ACCESS),
            ("amoswap.y misaligned", OP_AMOSWAP_W, ddr + 8, _Y_ROOT, _STORE_ACCESS),
            ("amoswap.y without W", OP_AMOSWAP_W, ddr, _Y_NO_W, _CHERI_STORE),
            ("amoswap.y without R", OP_AMOSWAP_W, ddr, _Y_NO_R, _CHERI_STORE),
        ]
        for name, op, base, meta, cause in cases:
            launched, cdb, _tag = await _capability_lq_atomic(
                dut, dut_if, op, base, meta
            )
            assert not launched, name
            assert cdb.exception and cdb.exc_cause == cause, f"{name}: {cdb.exc_cause}"
            assert cdb.value == base, name

    @cocotb.test()
    async def test_rvy_sc_y(dut: Any) -> None:
        """SC.Y takes the granule and stored tag into its queue entry, or faults."""
        dut_if, _model = await setup_test(dut)
        base = 0x8000_1000
        global_meta = rvy_cap_model.ROOT_META
        cases = [
            # name, base, authority, stored tag out, cause
            ("tagged", base, _Y_ROOT, 1, None),
            ("no C", base, _Y_NO_C, 0, None),
            ("in low RAM", 0x2_0000, _Y_ROOT, 1, _STORE_ACCESS),
            ("misaligned", base + 8, _Y_ROOT, 1, _STORE_ACCESS),
            ("without W", base, _Y_NO_W, 0, 18),
        ]
        for tag, (name, addr, auth, tag_out, cause) in enumerate(cases):
            await dut_if.reset_dut()
            dut_if.set_fu_ready(RS_MEM, True)
            dut.i_trap_misaligned_accesses.value = 0
            dut_if.drive_rs_dispatch(
                rs_type=RS_MEM,
                rob_tag=tag,
                op=OP_SC_W,
                src1_ready=True,
                src1_value=rvy_cap_model.pack(addr, auth, True),
                src2_ready=True,
                src2_value=rvy_cap_model.pack(0x8030_0000, global_meta, True),
                src3_ready=True,
                imm=0,
                use_imm=True,
                mem_needs_sq=True,
                mem_size=3,
                mem_signed=False,
                rm=1,
            )
            await dut_if.step()
            dut_if.clear_rs_dispatch()
            for _ in range(6):
                await Timer(1, unit="ps")
                issue = dut_if.read_rs_issue_for(RS_MEM)
                if issue["valid"] and issue["rob_tag"] == tag:
                    break
                await dut_if.step()
            else:
                raise TimeoutError(name)
            assert int(dut.mem_iss_is_cap.value) == 1, name
            assert bool(dut.store_misalign_issue.value) == (cause is not None), name
            if cause is None:
                update = int(dut.sq_data_update.value)
                granule = update & ((1 << 129) - 1)
                assert (
                    granule == (tag_out << 128) | (global_meta << 64) | 0x8030_0000
                ), name
                # The page rules see the tag the SC.Y would store.
                assert int(dut.mem_iss_y_store_tag.value) == tag_out, name
            else:
                await dut_if.step()
                cdb = dut_if.read_cdb_output()
                if not cdb.valid:
                    cdb = await wait_for_cdb(dut_if)
                assert cdb.tag == tag and cdb.exception, name
                assert cdb.exc_cause == cause, f"{name}: {cdb.exc_cause}"
                assert cdb.value == addr, name

    @cocotb.test()
    async def test_rvy_amoswap_y_page_bits(dut: Any) -> None:
        """AMOSWAP.Y gives the page rules both its stored tag and its load C."""
        dut_if, _model = await setup_test(dut)
        await dut_if.reset_dut()
        dut_if.set_fu_ready(RS_MEM, True)
        tag = await dut_if.dispatch(
            AllocationRequest(pc=0xB200, dest_reg=9, dest_valid=True, is_amo=True)
        )
        dut_if.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=tag,
            op=OP_AMOSWAP_W,
            src1_ready=True,
            src1_value=rvy_cap_model.pack(0x8000_1000, _Y_ROOT, True),
            src2_ready=True,
            src2_value=rvy_cap_model.pack(0x8030_0000, rvy_cap_model.ROOT_META, True),
            src3_ready=True,
            imm=0,
            use_imm=True,
            mem_size=3,
            mem_signed=False,
            rm=1,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        for _ in range(6):
            await Timer(1, unit="ps")
            issue = dut_if.read_rs_issue_for(RS_MEM)
            if issue["valid"] and issue["rob_tag"] == tag:
                break
            await dut_if.step()
        else:
            raise TimeoutError("AMOSWAP.Y did not issue")
        assert int(dut.mem_iss_y_cap.value) == 1
        assert int(dut.mem_iss_y_store_tag.value) == 1
        assert int(dut.mem_iss_y_load_c.value) == 1

    # ------------------------------------------------------------------------
    # A capability load keeps the tag of a tagged capability
    # with malformed metadata; the register value carries the malformed flag
    # in its derived fields, and every access it authorises faults.
    # ------------------------------------------------------------------------
    @cocotb.test()
    async def test_rvy_malformed_capability_load_keeps_tag(dut: Any) -> None:
        """LY and LR.Y keep a malformed capability's tag; using it faults.

        The test bench is memory: it answers each load with a tagged
        capability whose metadata fails integrity (a reserved bit set), which
        no store of this hart can create. The register value must equal the
        model's packing of it, tag set and malformed flag set, and the CDB
        well-formedness check (derived fields equal those of the metadata)
        must hold. A load and a store through it take the CHERI faults.
        """
        dut_if, _model = await setup_test(dut)
        base = 0x8000_1000
        low = 0x0000_0000_8020_0040
        malformed_meta = rvy_cap_model.ROOT_META | (1 << 53)
        assert rvy_cap_model.decode(low, malformed_meta).malformed
        expected = rvy_cap_model.pack(low, malformed_meta, True)
        assert rvy_cap_model.tag_of(expected)
        assert (expected >> 129) & 1 != (rvy_cap_model.pack(0, 0, False) >> 129) & 1
        values = []
        # LY.
        launched, _cdb, tag = await _capability_load(dut, dut_if, base, _Y_ROOT, 0)
        assert launched
        await dut_if.step()
        dut.i_lq_mem_read_hi.value = malformed_meta
        dut.i_lq_mem_read_ctag.value = 1
        dut_if.drive_lq_mem_response(low, dword=True)
        await dut_if.step()
        dut_if.clear_lq_mem_response()
        dut.i_lq_mem_read_hi.value = 0
        dut.i_lq_mem_read_ctag.value = 0
        cdb = dut_if.read_cdb_output()
        if not (cdb.valid and cdb.tag == tag):
            cdb = await wait_for_cdb(dut_if)
        assert cdb.tag == tag and not cdb.exception
        values.append(("ly", cdb.value))
        # The wrapper's CDB value checks watch the registered broadcast, one
        # edge after o_cdb, and only out of reset: take that edge before the
        # next case resets the wrapper.
        await dut_if.step()
        # LR.Y.
        launched, _cdb, tag = await _capability_lq_atomic(
            dut, dut_if, OP_LR_W, base, _Y_ROOT
        )
        assert launched
        await _respond_granule(dut, dut_if, low, malformed_meta, 1, 1)
        cdb = dut_if.read_cdb_output()
        if not (cdb.valid and cdb.tag == tag):
            cdb = await wait_for_cdb(dut_if)
        assert cdb.tag == tag and not cdb.exception
        values.append(("lr.y", cdb.value))
        await dut_if.step()
        for name, value in values:
            assert value == expected, f"{name}: got {value:#x}, expected {expected:#x}"
        # Every access through it faults: a load, and a store.
        value = values[0][1]
        await dut_if.reset_dut()
        dut_if.set_fu_ready(RS_MEM, True)
        dut.i_trap_misaligned_accesses.value = 0
        tag = await dut_if.dispatch(make_int_req(pc=0xB004, rd=9))
        dut_if.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=tag,
            op=OP_LW,
            src1_ready=True,
            src1_value=value,
            src2_ready=True,
            src3_ready=True,
            imm=0,
            use_imm=True,
            mem_size=2,
            mem_signed=False,
        )
        await dut_if.step()
        dut_if.clear_rs_dispatch()
        hit: CdbBroadcast | None = None
        for _ in range(12):
            await Timer(1, unit="ps")
            assert not dut_if.read_lq_mem_request()["en"], "load through it launched"
            seen = dut_if.read_cdb_output()
            if seen.valid and seen.tag == tag:
                hit = seen
                break
            await dut_if.step()
        assert hit is not None and hit.exception and hit.exc_cause == _CHERI_LOAD
        assert hit.value == low
        await dut_if.reset_dut()
        dut_if.set_fu_ready(RS_MEM, True)
        issue = await present_store_via_mem_rs(
            dut_if,
            tag=3,
            base_addr=value,
            store_data=0x1234,
            imm=0,
            op=OP_SD,
            mem_size=3,
        )
        assert issue["src1_value"] == value
        assert bool(dut.mem_iss_cheri_fault.value)
        await dut_if.step()
        cdb = dut_if.read_cdb_output()
        if not cdb.valid:
            cdb = await wait_for_cdb(dut_if)
        assert cdb.tag == 3 and cdb.exception and cdb.exc_cause == _CHERI_STORE

    async def _step_legal_probe(
        bus: TomasuloInterface, load: int, addr: int, previous: int | None
    ) -> int | None:
        """Only the legal load can probe. Return other data after its verdict."""
        req = bus.read_lq_mem_request()
        if req["en"]:
            assert bus.dut.u_lq.probe_launch_fire.value
            assert req["tag"] == load and req["addr"] == addr
        await bus.step()
        bus.clear_lq_mem_response()
        if previous is not None:
            bus.drive_lq_mem_response(
                0x1234_5678, cached=True, dword=True, slot=previous
            )
        return req["id"] if req["en"] else None

    @cocotb.test()
    async def test_rvy_forwarded_granule(dut: Any) -> None:
        """An uncommitted SY forwards the granule under the LY's load rules."""
        bus, _ = await setup_test(dut)
        addr = 0x8000_1020
        value = rvy_cap_model.pack(0x8000_5078, _Y_ROOT, True)
        for auth, tag_out in ((_Y_ROOT, True), (_Y_NO_C, False)):
            await bus.reset_dut()
            bus.set_commit_hold(True)
            bus.set_fu_ready(RS_MEM, True)
            store = await bus.dispatch(make_store_req())
            load = await bus.dispatch(make_int_req(pc=0x1004))
            for op, tag, meta in ((OP_SD, store, _Y_ROOT), (OP_LW, load, auth)):
                bus.drive_rs_dispatch(
                    rs_type=RS_MEM,
                    rob_tag=tag,
                    op=op,
                    src1_ready=True,
                    src1_value=rvy_cap_model.pack(addr, meta, True),
                    src2_ready=True,
                    src2_value=value,
                    src3_ready=True,
                    mem_needs_sq=op == OP_SD,
                    mem_size=3,
                    mem_signed=False,
                    use_imm=True,
                    rm=1,
                )
                await bus.step()
                bus.clear_rs_dispatch()
            probe = None
            replies = []
            for _ in range(16):
                await Timer(1, unit="ps")
                assert not bus.read_sq_mem_write()["en"]
                for lane in _read_cdb_lanes(dut):
                    if lane.valid:
                        replies.append((lane.tag, lane.exception, lane.value))
                probe = await _step_legal_probe(bus, load, addr, probe)
            expected = rvy_cap_model.pack(0x8000_5078, _Y_ROOT, tag_out)
            assert replies == [(load, False, expected)]

    @cocotb.test()
    async def test_rvy_refusal_replay(dut: Any) -> None:
        """Kill a refused load on its answer and replay it beside a same-address store."""
        bus, _ = await setup_test(dut)
        addr = 0x8000_1020
        for store_first in (False, True):
            await bus.reset_dut()
            bus.set_commit_hold(True)
            bus.set_fu_ready(RS_MEM, True)
            for kill in (True, False):
                # Allocate in age order. Resolve the store first in both cases
                # so that its data is ready when the refused load probes.
                if store_first:
                    store = await bus.dispatch(make_store_req())
                    load = await bus.dispatch(make_int_req(pc=0x1004))
                else:
                    load = await bus.dispatch(make_int_req())
                    store = await bus.dispatch(make_store_req(pc=0x1004))
                await issue_sw_via_mem_rs(bus, store, addr, 0xBAD0_F00D)
                assert int(dut.u_sq.sq_data_valid.value)
                bus.drive_rs_dispatch(
                    rs_type=RS_MEM,
                    rob_tag=load,
                    op=OP_LW,
                    src1_ready=True,
                    src1_value=rvy_cap_model.pack(addr, _Y_BOUNDED, True),
                    src2_ready=True,
                    src3_ready=True,
                    mem_size=2,
                    mem_signed=False,
                    use_imm=True,
                )
                await bus.step()
                bus.clear_rs_dispatch()
                waited = 0
                for _ in range(10):
                    await Timer(1, unit="ps")
                    assert not bus.read_lq_mem_request()["en"]
                    assert not any(lane.valid for lane in _read_cdb_lanes(dut))
                    if bus.read_rs_issue_for(RS_MEM)["valid"]:
                        break
                    waited += int(dut.mem_auth_wait.value)
                    await bus.step()
                else:
                    raise TimeoutError("refused load did not issue")
                assert waited == 1
                assert int(dut.mem_iss_cheri_fault.value)
                if kill:
                    bus.drive_flush_all()
                await bus.step()
                bus.clear_flush_all()
                replies = []
                for _ in range(12):
                    await Timer(1, unit="ps")
                    assert not bus.read_lq_mem_request()["en"]
                    assert not bus.read_sq_mem_write()["en"]
                    for seen in _read_cdb_lanes(dut):
                        if seen.valid:
                            replies.append(
                                (seen.tag, seen.exception, seen.exc_cause, seen.value)
                            )
                    await bus.step()
                assert replies == ([] if kill else [(load, True, _CHERI_LOAD, addr)])

    @cocotb.test()
    async def test_rvy_refused_store_blocks_forward(dut: Any) -> None:
        """An older refused store cannot feed a same-address load before squash."""
        bus, _ = await setup_test(dut)
        addr = 0x8000_1020
        bus.set_commit_hold(True)
        bus.set_fu_ready(RS_MEM, True)
        store = await bus.dispatch(make_store_req())
        load = await bus.dispatch(make_int_req(pc=0x1004))
        await present_store_via_mem_rs(
            bus, store, rvy_cap_model.pack(addr, _Y_BOUNDED, True), 0xBAD0_F00D
        )
        assert int(dut.mem_iss_cheri_fault.value)
        bus.drive_rs_dispatch(
            rs_type=RS_MEM,
            rob_tag=load,
            op=OP_LW,
            src1_ready=True,
            src1_value=ybase(addr),
            src2_ready=True,
            src3_ready=True,
            mem_size=2,
            mem_signed=False,
            use_imm=True,
        )
        await bus.step()
        bus.clear_rs_dispatch()
        probe = None
        replies = []
        load_issued = False
        for _ in range(16):
            await Timer(1, unit="ps")
            issue = bus.read_rs_issue_for(RS_MEM)
            load_issued |= bool(issue["valid"] and issue["rob_tag"] == load)
            assert not int(dut.u_sq.sq_data_valid.value)
            assert not ((int(dut.sq_forward.value) >> VAL_W) & 1)
            assert not bus.read_sq_mem_write()["en"]
            for seen in _read_cdb_lanes(dut):
                if seen.valid:
                    replies.append(
                        (seen.tag, seen.exception, seen.exc_cause, seen.value)
                    )
            probe = await _step_legal_probe(bus, load, addr, probe)
        assert load_issued
        assert replies == [(store, True, _CHERI_STORE, addr)]

    @cocotb.test()
    async def test_rvy_refused_translation(dut: Any) -> None:
        """A bounds fault takes precedence over a walk and over misalignment."""
        bus, _ = await setup_test(dut)
        for is_store, cap in (
            (True, True),
            (False, True),
            (True, False),
            (False, False),
        ):
            await bus.reset_dut()
            bus.set_translation_active(True)
            dut.i_trap_misaligned_accesses.value = 1
            bus.set_commit_hold(True)
            bus.set_fu_ready(RS_MEM, True)
            addr = 0x8000_101F
            tag = await bus.dispatch(make_store_req() if is_store else make_int_req())
            bus.drive_rs_dispatch(
                rs_type=RS_MEM,
                rob_tag=tag,
                op=OP_SW if is_store else OP_LW,
                src1_ready=True,
                src1_value=rvy_cap_model.pack(addr, _Y_BOUNDED, True),
                src2_ready=True,
                src2_value=0xBAD0_F00D,
                src3_ready=True,
                mem_needs_sq=is_store,
                mem_size=3 if cap else 2,
                rm=int(cap),
                mem_signed=False,
                use_imm=True,
            )
            await bus.step()
            bus.clear_rs_dispatch()
            replies = []
            pending = False
            for _ in range(18):
                await Timer(1, unit="ps")
                assert not int(dut.mem_auth_wait.value)
                if int(dut.dmmu_iss_valid.value):
                    assert int(dut.mem_range_pending.value)
                    assert bool(dut.mem_iss_cap_fault.value) == cap
                    pending = True
                assert not int(dut.o_walk_req_valid.value)
                assert not int(dut.u_sq.sq_data_valid.value)
                assert not bus.read_lq_mem_request()["en"]
                assert not bus.read_sq_mem_write()["en"]
                for seen in _read_cdb_lanes(dut):
                    if seen.valid:
                        replies.append(
                            (seen.tag, seen.exception, seen.exc_cause, seen.value)
                        )
                await bus.step()
            assert pending
            cause = _CHERI_STORE if is_store else _CHERI_LOAD
            assert replies == [(tag, True, cause, addr)]

    @cocotb.test()
    async def test_rvy_translated_cap_region(dut: Any) -> None:
        """A store page fault, a local RAM refusal and a stale read retain the VA."""
        bus, _ = await setup_test(dut)
        va = 0x4000_1020
        # The wrapper's default local RAM has no tags. With Y clear, a
        # tagged store first takes CHERI Store/AMO Page Fault (CDB code 20).
        # A stale read generation (CDB code 19) comes after a local
        # RAM access fault. The same generation on DDR takes code 19.
        for store, ppn, field, cause in (
            (True, 0x10, 0, 20),
            (True, 0x10, 8, _STORE_ACCESS),
            (False, 0x10, 8, _LOAD_ACCESS),
            (False, 0x10, 15, _LOAD_ACCESS),
            (False, 0x80000, 15, 19),
            (False, 0x80000, 0, None),
            (False, 0x80000, 8, None),
        ):
            await bus.reset_dut()
            bus.set_commit_hold(True)
            bus.set_fu_ready(RS_MEM, True)
            bus.set_translation_active(True)
            dut.i_mmu_yrge.value = int(field == 15)
            dut.i_mmu_syrg.value = 0
            dut.i_walk_req_ready.value = 1
            tag = await bus.dispatch(make_store_req() if store else make_int_req())
            bus.drive_rs_dispatch(
                rs_type=RS_MEM,
                rob_tag=tag,
                op=OP_SD if store else OP_LW,
                src1_ready=True,
                src1_value=ybase(va),
                src2_ready=True,
                src2_value=ybase(0xABCD),
                src3_ready=True,
                mem_needs_sq=store,
                mem_size=3,
                mem_signed=False,
                use_imm=True,
                rm=1,
            )
            await bus.step()
            bus.clear_rs_dispatch()
            for _ in range(10):
                await Timer(1, unit="ps")
                if int(dut.o_walk_req_valid.value):
                    break
                await bus.step()
            else:
                raise TimeoutError("no translation request")
            assert int(dut.o_walk_vpn.value) == va >> 12
            await bus.step()
            dut.i_walk_resp.value = pack_struct(
                PTW_RESP_FIELDS,
                {"vpn": va >> 12, "ppn": ppn, "perm_r": 1, "perm_w": 1, "perm_d": 1},
            )
            dut.i_walk_resp_rvy.value = field
            dut.i_walk_resp_valid.value = 1
            await bus.step()
            dut.i_walk_resp_valid.value = 0
            dut.i_walk_resp_rvy.value = 0
            requested = False
            for _ in range(18):
                await Timer(1, unit="ps")
                assert not bus.read_sq_mem_write()["en"]
                assert not int(dut.u_sq.sq_data_valid.value)
                bus.clear_lq_mem_response()
                request = bus.read_lq_mem_request()
                if request["en"]:
                    assert not requested and cause is None
                    assert request["addr"] == (ppn << 12) + (va & 0xFFF)
                    requested = True
                    await bus.step()
                    dut.i_lq_mem_read_ctag.value = 1
                    dut.i_lq_mem_read_hi.value = _Y_ROOT
                    bus.drive_lq_mem_response(0xABCD, dword=True)
                else:
                    replies = [c for c in _read_cdb_lanes(dut) if c.valid]
                    if replies:
                        (reply,) = replies
                        assert reply.tag == tag and reply.exception == (
                            cause is not None
                        )
                        if cause is None:
                            assert requested
                            assert reply.value == rvy_cap_model.pack(
                                0xABCD, _Y_ROOT, bool(field)
                            )
                        else:
                            assert (reply.exc_cause, reply.value) == (cause, va)
                        break
                await bus.step()
            else:
                raise TimeoutError("no translated capability result")


if RVY_HYBRID:

    @cocotb.test()
    async def test_rvy_integer_ddc_wait(dut: Any) -> None:
        """Hide pending masked stores and reuse a flushed slot for a halfword."""
        bus, _ = await setup_test(dut)
        writes: list[dict] = []
        cocotb.start_soon(_watch_sq(bus, writes))
        for finite, offset, refused, kill in (
            (False, 32, False, False),
            (True, 28, False, False),
            (True, 30, True, False),
            (True, 28, False, True),
            (True, 30, True, True),
        ):
            await bus.reset_dut()
            writes.clear()
            bus.set_commit_hold(True)
            bus.set_fu_ready(RS_MEM, True)
            base, top = (0x8000_1000, 0x8000_1020) if finite else (0, 1 << 64)
            # yacc_t with two identical candidates, a_hi clear and both R and W.
            ddc = top
            for field, width in (
                (base, 64),
                (top, 65),
                (top, 65),
                (base, 64),
                (base, 64),
            ):
                ddc = (ddc << width) | field
            dut.i_rvy_ddc_acc.value = (ddc << 5) | 0b01110 | int(not finite)
            dut.i_rvy_int_mode.value = 1
            dut.i_mmu_pm_mode.value = 3
            tag = await bus.dispatch(make_store_req())
            bus.drive_rs_dispatch(
                rs_type=RS_MEM,
                rob_tag=tag,
                op=OP_SW,
                src1_ready=True,
                src1_value=0xFFFF_0000_8000_1000,
                src2_ready=True,
                src2_value=0xBAD0_F00D,
                src3_ready=True,
                imm=offset,
                mem_needs_sq=True,
                mem_size=2,
                mem_signed=False,
                use_imm=True,
            )
            await bus.step()
            bus.clear_rs_dispatch()
            slot = None
            waited = 0
            for _ in range(8):
                await Timer(1, unit="ps")
                if bus.read_rs_issue_for(RS_MEM)["valid"]:
                    break
                if int(dut.mem_auth_wait.value):
                    waited += 1
                    assert int(dut.sq_addr_update_capture_valid.value)
                    assert int(dut.u_sq.sq_data_we.value)
                    slot = int(dut.u_sq.sq_data_wr_idx.value)
                    assert not int(dut.u_sq.sq_data_valid.value)
                    assert not bus.read_sq_mem_write()["en"]
                await bus.step()
            else:
                raise TimeoutError("integer store did not issue")
            assert not int(dut.u_sq.sq_addr_valid.value)
            assert not int(dut.u_sq.sq_data_valid.value)
            assert waited == int(finite)
            assert bool(dut.mem_iss_cheri_fault.value) == refused
            if kill:
                bus.drive_flush_all()
            await bus.step()
            bus.clear_flush_all()
            visible = not (kill or refused)
            assert bool(dut.u_sq.sq_data_valid.value) == visible
            assert bool(dut.u_sq.sq_addr_valid.value) == visible
            if kill:
                for _ in range(6):
                    await Timer(1, unit="ps")
                    assert not bus.read_sq_mem_write()["en"]
                    assert not any(lane.valid for lane in _read_cdb_lanes(dut))
                    await bus.step()

                # No reset. Reuse the hidden word's slot at the last legal
                # halfword. Check both reads of the entire row, including the
                # unstrobed bytes, before allowing the replacement to drain.
                assert slot is not None
                copies = (dut.u_sq.u_sq_data_fwd, dut.u_sq.u_sq_data_drain)
                for copy in copies:
                    assert int(copy.ram[slot].value) == 0xBAD0_F00D
                replacement = await bus.dispatch(make_store_req(pc=0x1004))
                await present_store_via_mem_rs(
                    bus,
                    tag=replacement,
                    base_addr=0xFFFF_0000_8000_1000,
                    store_data=0xCAFE,
                    imm=30,
                    op=OP_SH,
                    mem_size=1,
                )
                assert not int(dut.mem_iss_cheri_fault.value)
                assert int(dut.u_sq.sq_data_wr_idx.value) == slot
                assert not int(dut.u_sq.sq_data_valid.value)
                await bus.step()
                assert int(dut.u_sq.sq_data_valid.value) == 1 << slot
                for copy in copies:
                    assert int(copy.ram[slot].value) == 0xCAFE
                assert not (int(dut.u_sq.sq_is_cap.value) & (1 << slot))
                assert not writes
                bus.set_commit_hold(False)
                await _complete_sq_write(bus, writes)
                assert len(writes) == 1
                assert writes[0]["addr"] == base + 30
                assert writes[0]["byte_en"] == 0xC0
                assert writes[0]["data"] == 0xCAFE_CAFE_CAFE_CAFE
