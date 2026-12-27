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

"""CDB arbiter unit tests."""

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import Timer

from .cdb_arbiter_interface import CdbArbiterInterface
from .cdb_arbiter_model import (
    CdbArbiterModel,
    CdbBroadcast,
    FuComplete,
    NUM_FUS,
    FU_ALU,
    FU_MUL,
    FU_DIV,
    FU_MEM,
    FU_FP_ADD,
    FU_FP_MUL,
    FU_FP_DIV,
    FU_ALU2,
    PRIORITY_ORDER,
    MASK64,
    MASK_TAG,
)

CLOCK_PERIOD_NS = 10


async def setup(dut: Any) -> tuple[CdbArbiterInterface, CdbArbiterModel]:
    """Start clock, reset DUT, and return interface and model."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    dut_if = CdbArbiterInterface(dut)
    model = CdbArbiterModel()
    await dut_if.reset_dut()
    return dut_if, model


def make_fu_completes(specs: dict[int, dict] | None = None) -> list[FuComplete]:
    """Create a list of NUM_FUS FuComplete with given specs.

    specs: dict mapping fu_index -> kwargs for FuComplete (valid defaults True).
    """
    reqs = [FuComplete() for _ in range(NUM_FUS)]
    if specs:
        for fu_idx, kwargs in specs.items():
            kwargs.setdefault("valid", True)
            reqs[fu_idx] = FuComplete(**kwargs)
    return reqs


def drive_and_check(
    dut_if: CdbArbiterInterface,
    model: CdbArbiterModel,
    fu_completes: list[FuComplete],
    live_alu_fus: set[int] | None = None,
) -> tuple[CdbBroadcast, CdbBroadcast, list[bool]]:
    """Drive FU completes to the DUT and return the model's (cdb, cdb_2, grants)."""
    from .cdb_arbiter_interface import pack_fu_complete

    # ALU uses the live value; ALU2 uses the fallback value by default.
    if live_alu_fus is None:
        live_alu_fus = {FU_ALU}
    for i, req in enumerate(fu_completes):
        dut_if._get_fu_signal(i).value = pack_fu_complete(req)
        if i in (FU_ALU, FU_ALU2):
            dut_if.drive_alu_value_source(
                i,
                effective_value=req.value,
                value_is_live=req.valid and i in live_alu_fus,
            )

    return model.arbitrate(fu_completes)


def assert_cdb_match(
    dut_cdb: CdbBroadcast, model_cdb: CdbBroadcast, context: str = ""
) -> None:
    """Assert DUT CDB output matches model."""
    prefix = f"[{context}] " if context else ""
    assert dut_cdb.valid == model_cdb.valid, (
        f"{prefix}valid: DUT={dut_cdb.valid} model={model_cdb.valid}"
    )
    if not model_cdb.valid:
        return
    assert dut_cdb.tag == model_cdb.tag, (
        f"{prefix}tag: DUT={dut_cdb.tag} model={model_cdb.tag}"
    )
    assert dut_cdb.value == model_cdb.value, (
        f"{prefix}value: DUT=0x{dut_cdb.value:x} model=0x{model_cdb.value:x}"
    )
    assert dut_cdb.exception == model_cdb.exception, (
        f"{prefix}exception: DUT={dut_cdb.exception} model={model_cdb.exception}"
    )
    assert dut_cdb.exc_cause == model_cdb.exc_cause, (
        f"{prefix}exc_cause: DUT={dut_cdb.exc_cause} model={model_cdb.exc_cause}"
    )
    assert dut_cdb.fp_flags == model_cdb.fp_flags, (
        f"{prefix}fp_flags: DUT={dut_cdb.fp_flags} model={model_cdb.fp_flags}"
    )
    assert dut_cdb.fu_type == model_cdb.fu_type, (
        f"{prefix}fu_type: DUT={dut_cdb.fu_type} model={model_cdb.fu_type}"
    )


def assert_grants_match(
    dut_grants: list[bool], model_grants: list[bool], context: str = ""
) -> None:
    """Assert DUT grant vector matches model."""
    prefix = f"[{context}] " if context else ""
    assert dut_grants == model_grants, (
        f"{prefix}grants: DUT={dut_grants} model={model_grants}"
    )


# ============================================================================
# Without requests, both CDB lanes are invalid and all grants are zero
# ============================================================================
@cocotb.test()
async def test_reset_no_output(dut: Any) -> None:
    """Without requests, both CDB lanes are invalid and all grants are zero."""
    dut_if, model = await setup(dut)

    await Timer(1, unit="ns")  # Let combinational logic settle

    cdb = dut_if.read_cdb_output()
    grants = dut_if.read_grant()

    assert not cdb.valid, "CDB should be invalid when no FU is valid"
    assert cdb.value == 0, "Cleared invalid lane-0 payload should remain zero"
    assert dut_if.read_cdb_2_output().value == 0, (
        "Cleared invalid lane-1 payload should remain zero"
    )
    assert grants == [False] * NUM_FUS, f"All grants should be 0, got {grants}"


# ============================================================================
# i_kill suppresses broadcast and grants even with valid inputs
# ============================================================================
@cocotb.test()
async def test_kill_blocks_output_and_grants(dut: Any) -> None:
    """i_kill forces invalid output and zero grants."""
    dut_if, _ = await setup(dut)

    dut_if.drive_fu_complete(FU_FP_DIV, tag=7, value=0x1234)
    dut_if.drive_fu_complete(FU_ALU, tag=3, value=0x5678, value_is_live=True)
    dut_if.set_kill(True)
    await Timer(1, unit="ns")

    cdb = dut_if.read_cdb_output()
    grants = dut_if.read_grant()

    assert not cdb.valid, "CDB should be invalid while i_kill is asserted"
    assert grants == [False] * NUM_FUS, (
        f"All grants should be 0 under kill, got {grants}"
    )
    assert dut_if.read_grant_raw() == (1 << FU_ALU) | (1 << FU_FP_DIV)
    assert cdb.value == 0x5678, "Kill must not alter the raw-selected live payload"

    dut_if.set_kill(False)
    dut_if.clear_all_fu_completes()


# ============================================================================
# A lone ALU request is granted and broadcast
# ============================================================================
@cocotb.test()
async def test_single_fu_alu(dut: Any) -> None:
    """A lone ALU request is granted and broadcast."""
    dut_if, model = await setup(dut)

    fu_completes = make_fu_completes(
        {
            FU_ALU: {"tag": 5, "value": 0xDEADBEEF},
        }
    )
    model_cdb, model_cdb_2, model_grants = drive_and_check(dut_if, model, fu_completes)
    await Timer(1, unit="ns")

    dut_cdb = dut_if.read_cdb_output()
    dut_grants = dut_if.read_grant()

    assert_cdb_match(dut_cdb, model_cdb, "single_alu")
    assert_grants_match(dut_grants, model_grants, "single_alu")
    assert dut_cdb.fu_type == FU_ALU


# ============================================================================
# A lone request broadcasts its payload and FU type
# ============================================================================
@cocotb.test()
async def test_single_fu_each(dut: Any) -> None:
    """A lone request broadcasts its payload and FU type."""
    dut_if, model = await setup(dut)

    fu_names = {
        FU_ALU: "ALU",
        FU_MUL: "MUL",
        FU_DIV: "DIV",
        FU_MEM: "MEM",
        FU_FP_ADD: "FP_ADD",
        FU_FP_MUL: "FP_MUL",
        FU_FP_DIV: "FP_DIV",
        FU_ALU2: "ALU2",
    }

    for fu_idx, name in fu_names.items():
        tag = fu_idx + 1
        value = (fu_idx + 1) * 0x1111_1111_1111_1111 & MASK64

        fu_completes = make_fu_completes(
            {
                fu_idx: {"tag": tag, "value": value},
            }
        )
        model_cdb, model_cdb_2, model_grants = drive_and_check(
            dut_if, model, fu_completes
        )
        await Timer(1, unit="ns")

        dut_cdb = dut_if.read_cdb_output()
        dut_grants = dut_if.read_grant()

        assert_cdb_match(dut_cdb, model_cdb, f"single_{name}")
        assert_grants_match(dut_grants, model_grants, f"single_{name}")
        assert dut_cdb.fu_type == fu_idx, (
            f"{name}: fu_type={dut_cdb.fu_type} expected={fu_idx}"
        )

        dut_if.clear_all_fu_completes()
        await Timer(1, unit="ns")


# ============================================================================
# ALU takes lane 0 ahead of FP_DIV
# ============================================================================
@cocotb.test()
async def test_priority_alu_over_fp_div(dut: Any) -> None:
    """ALU takes lane 0 ahead of FP_DIV."""
    dut_if, model = await setup(dut)

    fu_completes = make_fu_completes(
        {
            FU_ALU: {"tag": 1, "value": 0xAAAA},
            FU_FP_DIV: {"tag": 2, "value": 0xBBBB},
        }
    )
    model_cdb, model_cdb_2, model_grants = drive_and_check(dut_if, model, fu_completes)
    await Timer(1, unit="ns")

    dut_cdb = dut_if.read_cdb_output()
    dut_grants = dut_if.read_grant()

    assert_cdb_match(dut_cdb, model_cdb, "alu_over_fp_div")
    assert dut_cdb.fu_type == FU_ALU
    assert dut_cdb.tag == 1
    assert dut_grants[FU_ALU] is True
    # The runner-up goes out on lane 1.
    dut_cdb_2 = dut_if.read_cdb_2_output()
    assert_cdb_match(dut_cdb_2, model_cdb_2, "alu_over_fp_div lane1")
    assert dut_cdb_2.fu_type == FU_FP_DIV
    assert dut_grants[FU_FP_DIV] is True


# ============================================================================
# MUL takes lane 0 ahead of DIV
# ============================================================================
@cocotb.test()
async def test_priority_mul_over_div(dut: Any) -> None:
    """MUL takes lane 0 ahead of DIV."""
    dut_if, model = await setup(dut)

    fu_completes = make_fu_completes(
        {
            FU_MUL: {"tag": 3, "value": 0x3333},
            FU_DIV: {"tag": 4, "value": 0x4444},
        }
    )
    model_cdb, model_cdb_2, model_grants = drive_and_check(dut_if, model, fu_completes)
    await Timer(1, unit="ns")

    dut_cdb = dut_if.read_cdb_output()
    dut_grants = dut_if.read_grant()

    assert_cdb_match(dut_cdb, model_cdb, "mul_over_div")
    assert dut_cdb.fu_type == FU_MUL
    assert dut_grants[FU_MUL] is True
    # DIV is the runner-up and goes out on lane 1.
    dut_cdb_2 = dut_if.read_cdb_2_output()
    assert_cdb_match(dut_cdb_2, model_cdb_2, "mul_over_div lane1")
    assert dut_cdb_2.fu_type == FU_DIV
    assert dut_grants[FU_DIV] is True


# ============================================================================
# All FUs contend
# ============================================================================
@cocotb.test()
async def test_priority_all_valid(dut: Any) -> None:
    """With all FUs valid, MUL wins lane 0 and MEM wins lane 1."""
    dut_if, model = await setup(dut)

    specs = {}
    for fu_idx in range(NUM_FUS):
        specs[fu_idx] = {"tag": fu_idx, "value": (fu_idx + 1) * 0x100}

    fu_completes = make_fu_completes(specs)
    model_cdb, model_cdb_2, model_grants = drive_and_check(dut_if, model, fu_completes)
    await Timer(1, unit="ns")

    dut_cdb = dut_if.read_cdb_output()
    dut_grants = dut_if.read_grant()

    assert_cdb_match(dut_cdb, model_cdb, "all_valid")
    assert dut_cdb.fu_type == FU_MUL
    assert dut_grants[FU_MUL] is True
    # MEM, second in priority, is granted on lane 1.
    dut_cdb_2 = dut_if.read_cdb_2_output()
    assert_cdb_match(dut_cdb_2, model_cdb_2, "all_valid lane1")
    assert dut_cdb_2.fu_type == FU_MEM
    assert dut_grants[FU_MEM] is True
    for i in range(NUM_FUS):
        if i not in (FU_MUL, FU_MEM):
            assert dut_grants[i] is False, f"FU {i} should not be granted"


# ============================================================================
# Exhaustive valid-vector, kill, and pre-kill grant equivalence
# ============================================================================
@cocotb.test()
async def test_exhaustive_valid_vectors_and_kill(dut: Any) -> None:
    """All 256 request vectors match the flat model with kill low and high."""
    dut_if, model = await setup(dut)

    # Give every source unique payload and metadata so a correct valid/grant
    # result cannot hide a packet-routing error.
    base_requests = [
        FuComplete(
            valid=False,
            tag=(3 * fu_idx + 1) & 0x1F,
            value=(0x1020_3040_5060_7080 * (fu_idx + 1)) & MASK64,
            exception=bool(fu_idx & 1),
            exc_cause=(5 * fu_idx + 3) & 0x1F,
            fp_flags=(7 * fu_idx + 1) & 0x1F,
        )
        for fu_idx in range(NUM_FUS)
    ]

    for kill in (False, True):
        dut_if.set_kill(kill)
        for valid_mask in range(1 << NUM_FUS):
            requests = [
                FuComplete(
                    valid=bool(valid_mask & (1 << fu_idx)),
                    tag=base_requests[fu_idx].tag,
                    value=base_requests[fu_idx].value,
                    exception=base_requests[fu_idx].exception,
                    exc_cause=base_requests[fu_idx].exc_cause,
                    fp_flags=base_requests[fu_idx].fp_flags,
                )
                for fu_idx in range(NUM_FUS)
            ]

            model_cdb, model_cdb_2, model_grants = drive_and_check(
                dut_if, model, requests
            )
            await Timer(1, unit="ns")

            expected_raw = sum(
                (1 << fu_idx) for fu_idx, granted in enumerate(model_grants) if granted
            )
            assert dut_if.read_grant_raw() == expected_raw, (
                f"mask=0x{valid_mask:02x} kill={kill}: pre-kill grant "
                f"0x{dut_if.read_grant_raw():02x} expected 0x{expected_raw:02x}"
            )

            dut_cdb = dut_if.read_cdb_output()
            dut_cdb_2 = dut_if.read_cdb_2_output()
            dut_grants = dut_if.read_grant()
            if kill:
                assert not dut_cdb.valid
                assert not dut_cdb_2.valid
                assert dut_grants == [False] * NUM_FUS
            else:
                assert_cdb_match(dut_cdb, model_cdb, f"mask=0x{valid_mask:02x} lane0")
                assert_cdb_match(
                    dut_cdb_2, model_cdb_2, f"mask=0x{valid_mask:02x} lane1"
                )
                assert_grants_match(
                    dut_grants, model_grants, f"mask=0x{valid_mask:02x}"
                )

    dut_if.set_kill(False)


@cocotb.test()
async def test_registered_lane_value_sources(dut: Any) -> None:
    """Check the inputs to the wrapper's registered restore on every grant pair."""
    port, model = await setup(dut)
    lanes = (
        (
            dut.o_lane0_select_alu_live,
            dut.o_lane0_select_alu2_live,
            dut.o_lane0_tree_fallback_value,
        ),
        (
            dut.o_lane1_select_alu_live,
            dut.o_lane1_select_alu2_live,
            dut.o_lane1_tree_fallback_value,
        ),
    )
    # Each ALU can be absent, held or live. The driver puts the complement
    # on the unused value input so a wrong selection cannot pass by accident.
    cases = 0
    for mask in range(1 << NUM_FUS):
        requests = [
            FuComplete(
                valid=bool(mask & (1 << fu)),
                tag=(31 - fu) & MASK_TAG,
                value=0x8000_0100_0100_0000 * (fu + 1) & MASK64 | mask,
            )
            for fu in range(NUM_FUS)
        ]
        for live in (set(), {FU_ALU}, {FU_ALU2}, {FU_ALU, FU_ALU2}):
            if any(not requests[fu].valid for fu in live):
                continue
            first, second, grants = drive_and_check(port, model, requests, live)
            raw = sum(1 << fu for fu, won in enumerate(grants) if won)
            for kill in (False, True):
                port.set_kill(kill)
                await Timer(1, unit="ns")
                cases += 1
                assert port.read_grant_raw() == raw
                assert port.read_grant() == ([False] * NUM_FUS if kill else grants)
                for expected, (alu, alu2, fallback) in zip(
                    (first, second), lanes, strict=True
                ):
                    if not expected.valid:
                        continue
                    # The value controls travel with the raw winner even
                    # when a flush suppresses the visible grant.
                    fu = expected.fu_type
                    select = (bool(alu.value), bool(alu2.value))
                    assert select == (
                        fu == FU_ALU and fu in live,
                        fu == FU_ALU2 and fu in live,
                    ), (mask, live, kill, fu)
                    if not any(select):
                        assert int(fallback.value) == expected.value, (
                            mask,
                            live,
                            kill,
                            fu,
                        )
    assert cases == 2 * 3**2 * 2**6
    port.set_kill(False)


# ============================================================================
# Effective ALU2 packet on lane 0, lane 1, and ungranted
# ============================================================================
@cocotb.test()
async def test_alu2_effective_packet_lane_positions(dut: Any) -> None:
    """A distinctive ALU2 packet remains exact at every arbitration rank."""
    dut_if, model = await setup(dut)

    alu2_packet = {
        "tag": 0x1B,
        "value": 0xD1E2_F304_1526_3748,
        "exception": True,
        "exc_cause": 0x13,
        "fp_flags": 0x16,
    }
    cases = [
        (
            "lane0",
            {
                FU_ALU2: alu2_packet.copy(),
                FU_DIV: {"tag": 2, "value": 0x2222},
            },
            True,
            0,
        ),
        (
            "lane1",
            {
                FU_MUL: {"tag": 1, "value": 0x1111},
                FU_ALU2: alu2_packet.copy(),
                FU_DIV: {"tag": 2, "value": 0x2222},
            },
            True,
            1,
        ),
        (
            "ungranted",
            {
                FU_MUL: {"tag": 1, "value": 0x1111},
                FU_MEM: {"tag": 3, "value": 0x3333},
                FU_ALU2: alu2_packet.copy(),
            },
            False,
            -1,
        ),
    ]

    for name, specs, alu2_granted, expected_lane in cases:
        requests = make_fu_completes(specs)
        model_cdb, model_cdb_2, model_grants = drive_and_check(dut_if, model, requests)
        await Timer(1, unit="ns")

        dut_cdb = dut_if.read_cdb_output()
        dut_cdb_2 = dut_if.read_cdb_2_output()
        dut_grants = dut_if.read_grant()
        assert_cdb_match(dut_cdb, model_cdb, f"ALU2 {name} lane0")
        assert_cdb_match(dut_cdb_2, model_cdb_2, f"ALU2 {name} lane1")
        assert_grants_match(dut_grants, model_grants, f"ALU2 {name}")
        assert dut_grants[FU_ALU2] is alu2_granted

        if expected_lane >= 0:
            selected = dut_cdb if expected_lane == 0 else dut_cdb_2
            assert selected.fu_type == FU_ALU2
            assert selected.tag == alu2_packet["tag"]
            assert selected.value == alu2_packet["value"]
            assert selected.exception == alu2_packet["exception"]
            assert selected.exc_cause == alu2_packet["exc_cause"]
            assert selected.fp_flags == alu2_packet["fp_flags"]

        dut_if.clear_all_fu_completes()


# ============================================================================
# Live and fallback ALU value partitions on both output lanes
# ============================================================================
@cocotb.test()
async def test_alu_value_source_partitions(dut: Any) -> None:
    """ALU/ALU2 live and fallback sources recompose on either CDB lane."""
    dut_if, model = await setup(dut)

    cases = [
        (
            "alu_live_lane0",
            {
                FU_ALU: {"tag": 1, "value": 0x1111_2222_3333_4444},
                FU_DIV: {"tag": 2, "value": 0x2222},
            },
            {FU_ALU},
        ),
        (
            "alu_live_lane1",
            {
                FU_MUL: {"tag": 3, "value": 0x3333},
                FU_ALU: {"tag": 4, "value": 0x4444_5555_6666_7777},
            },
            {FU_ALU},
        ),
        (
            "alu2_live_lane0",
            {
                FU_ALU2: {"tag": 5, "value": 0x8888_9999_AAAA_BBBB},
                FU_DIV: {"tag": 6, "value": 0x6666},
            },
            {FU_ALU2},
        ),
        (
            "alu2_live_lane1",
            {
                FU_MUL: {"tag": 7, "value": 0x7777},
                FU_ALU2: {"tag": 8, "value": 0xCCCC_DDDD_EEEE_FFFF},
            },
            {FU_ALU2},
        ),
        (
            "dual_fallback",
            {
                FU_ALU: {"tag": 9, "value": 0x0123_4567_89AB_CDEF},
                FU_ALU2: {"tag": 10, "value": 0xFEDC_BA98_7654_3210},
            },
            set(),
        ),
    ]

    for name, specs, live_fus in cases:
        requests = make_fu_completes(specs)
        model_cdb, model_cdb_2, model_grants = drive_and_check(
            dut_if, model, requests, live_alu_fus=live_fus
        )
        await Timer(1, unit="ns")

        assert_cdb_match(dut_if.read_cdb_output(), model_cdb, f"{name} lane0")
        assert_cdb_match(dut_if.read_cdb_2_output(), model_cdb_2, f"{name} lane1")
        assert_grants_match(dut_if.read_grant(), model_grants, name)
        dut_if.clear_all_fu_completes()


# ============================================================================
# All FUs except MUL contend
# ============================================================================
@cocotb.test()
async def test_priority_all_except_highest(dut: Any) -> None:
    """Without MUL, MEM takes lane 0 and ALU takes lane 1."""
    dut_if, model = await setup(dut)

    specs = {}
    for fu_idx in range(NUM_FUS):
        if fu_idx != FU_MUL:
            specs[fu_idx] = {"tag": fu_idx + 10, "value": fu_idx * 0x1000}

    fu_completes = make_fu_completes(specs)
    model_cdb, model_cdb_2, model_grants = drive_and_check(dut_if, model, fu_completes)
    await Timer(1, unit="ns")

    dut_cdb = dut_if.read_cdb_output()
    dut_grants = dut_if.read_grant()

    assert_cdb_match(dut_cdb, model_cdb, "all_except_highest")
    assert dut_cdb.fu_type == FU_MEM
    assert dut_grants[FU_MEM] is True
    # ALU, next after MEM, is granted on lane 1.
    dut_cdb_2 = dut_if.read_cdb_2_output()
    assert_cdb_match(dut_cdb_2, model_cdb_2, "all_except_highest lane1")
    assert dut_cdb_2.fu_type == FU_ALU
    assert dut_grants[FU_ALU] is True


# ============================================================================
# Grant popcount: 1 for one requester, 2 for two or more
# ============================================================================
@cocotb.test()
async def test_grant_exclusivity(dut: Any) -> None:
    """Grant popcount is 1 for a single requester and 2 for two or more."""
    dut_if, model = await setup(dut)

    combos = [
        {FU_ALU: {"tag": 1, "value": 1}},
        {FU_MUL: {"tag": 2, "value": 2}, FU_DIV: {"tag": 3, "value": 3}},
        {
            FU_FP_ADD: {"tag": 4, "value": 4},
            FU_FP_MUL: {"tag": 5, "value": 5},
            FU_FP_DIV: {"tag": 6, "value": 6},
        },
        {FU_ALU: {"tag": 7, "value": 7}, FU_MEM: {"tag": 8, "value": 8}},
    ]

    for i, specs in enumerate(combos):
        fu_completes = make_fu_completes(specs)
        model_cdb, model_cdb_2, model_grants = drive_and_check(
            dut_if, model, fu_completes
        )
        await Timer(1, unit="ns")

        grant_raw = dut_if.read_grant_raw()
        num_requesting = len(specs)
        expected_grants = min(num_requesting, 2)
        assert grant_raw != 0, f"combo {i}: grant should not be zero"
        assert bin(grant_raw).count("1") == expected_grants, (
            f"combo {i}: grant=0b{grant_raw:08b} has "
            f"{bin(grant_raw).count('1')} bits, expected {expected_grants}"
        )

        dut_if.clear_all_fu_completes()
        await Timer(1, unit="ns")


# ============================================================================
# FLEN-wide (64-bit) value correctly forwarded
# ============================================================================
@cocotb.test()
async def test_value_propagation(dut: Any) -> None:
    """FLEN-wide (64-bit) value correctly forwarded."""
    dut_if, model = await setup(dut)

    test_values = [
        0x0000_0000_0000_0000,
        0xFFFF_FFFF_FFFF_FFFF,
        0xDEAD_BEEF_CAFE_BABE,
        0x8000_0000_0000_0001,
        0x0000_0000_0000_0001,
    ]

    for val in test_values:
        fu_completes = make_fu_completes(
            {
                FU_MEM: {"tag": 10, "value": val},
            }
        )
        model_cdb, model_cdb_2, _ = drive_and_check(dut_if, model, fu_completes)
        await Timer(1, unit="ns")

        dut_cdb = dut_if.read_cdb_output()
        assert dut_cdb.value == val, (
            f"value: DUT=0x{dut_cdb.value:016x} expected=0x{val:016x}"
        )

        dut_if.clear_all_fu_completes()
        await Timer(1, unit="ns")


# ============================================================================
# FP flags (nv/dz/of/uf/nx) forwarded from winning FU
# ============================================================================
@cocotb.test()
async def test_fp_flags_propagation(dut: Any) -> None:
    """FP flags (nv/dz/of/uf/nx) forwarded from winning FU."""
    dut_if, model = await setup(dut)

    for flag_bit in range(5):
        fp_flags = 1 << flag_bit
        fu_completes = make_fu_completes(
            {
                FU_FP_ADD: {"tag": 15, "value": 42, "fp_flags": fp_flags},
            }
        )
        model_cdb, model_cdb_2, _ = drive_and_check(dut_if, model, fu_completes)
        await Timer(1, unit="ns")

        dut_cdb = dut_if.read_cdb_output()
        assert dut_cdb.fp_flags == fp_flags, (
            f"flag bit {flag_bit}: DUT=0x{dut_cdb.fp_flags:02x} expected=0x{fp_flags:02x}"
        )

        dut_if.clear_all_fu_completes()
        await Timer(1, unit="ns")

    fu_completes = make_fu_completes(
        {
            FU_FP_MUL: {"tag": 16, "value": 99, "fp_flags": 0x1F},
        }
    )
    model_cdb, model_cdb_2, _ = drive_and_check(dut_if, model, fu_completes)
    await Timer(1, unit="ns")

    dut_cdb = dut_if.read_cdb_output()
    assert dut_cdb.fp_flags == 0x1F


# ============================================================================
# Exception + cause forwarded correctly
# ============================================================================
@cocotb.test()
async def test_exception_propagation(dut: Any) -> None:
    """Exception + cause forwarded correctly."""
    dut_if, model = await setup(dut)

    fu_completes = make_fu_completes(
        {
            FU_DIV: {"tag": 20, "value": 0, "exception": True, "exc_cause": 0x0B},
        }
    )
    model_cdb, model_cdb_2, _ = drive_and_check(dut_if, model, fu_completes)
    await Timer(1, unit="ns")

    dut_cdb = dut_if.read_cdb_output()
    assert dut_cdb.exception is True
    assert dut_cdb.exc_cause == 0x0B

    dut_if.clear_all_fu_completes()
    fu_completes = make_fu_completes(
        {
            FU_ALU: {"tag": 21, "value": 100, "exception": False, "exc_cause": 0},
        }
    )
    model_cdb, model_cdb_2, _ = drive_and_check(dut_if, model, fu_completes)
    await Timer(1, unit="ns")

    dut_cdb = dut_if.read_cdb_output()
    assert dut_cdb.exception is False
    assert dut_cdb.exc_cause == 0


# ============================================================================
# ROB tag forwarded correctly
# ============================================================================
@cocotb.test()
async def test_tag_propagation(dut: Any) -> None:
    """ROB tag forwarded correctly."""
    dut_if, model = await setup(dut)

    for tag in [0, 1, 15, 16, 31]:
        fu_completes = make_fu_completes(
            {
                FU_MUL: {"tag": tag, "value": tag * 100},
            }
        )
        model_cdb, model_cdb_2, _ = drive_and_check(dut_if, model, fu_completes)
        await Timer(1, unit="ns")

        dut_cdb = dut_if.read_cdb_output()
        assert dut_cdb.tag == tag, f"tag: DUT={dut_cdb.tag} expected={tag}"

        dut_if.clear_all_fu_completes()
        await Timer(1, unit="ns")


# ============================================================================
# o_cdb.fu_type matches the granted FU
# ============================================================================
@cocotb.test()
async def test_fu_type_field(dut: Any) -> None:
    """o_cdb.fu_type matches the granted FU."""
    dut_if, model = await setup(dut)

    for fu_idx in range(NUM_FUS):
        fu_completes = make_fu_completes(
            {
                fu_idx: {"tag": fu_idx, "value": fu_idx},
            }
        )
        model_cdb, model_cdb_2, model_grants = drive_and_check(
            dut_if, model, fu_completes
        )
        await Timer(1, unit="ns")

        dut_cdb = dut_if.read_cdb_output()
        dut_grants = dut_if.read_grant()

        assert dut_cdb.fu_type == fu_idx, f"FU {fu_idx}: fu_type={dut_cdb.fu_type}"
        assert dut_grants[fu_idx] is True

        dut_if.clear_all_fu_completes()
        await Timer(1, unit="ns")


# ============================================================================
# Different FUs win across consecutive cycles
# ============================================================================
@cocotb.test()
async def test_sequential_different_fus(dut: Any) -> None:
    """Different FUs win across consecutive cycles."""
    dut_if, model = await setup(dut)

    for cycle, fu_idx in enumerate(PRIORITY_ORDER):
        dut_if.clear_all_fu_completes()
        dut_if.drive_fu_complete(fu_idx, tag=cycle, value=cycle * 0x1000)
        await dut_if.step()

        # Read after clock edge (combinational settles)
        await Timer(1, unit="ns")
        dut_cdb = dut_if.read_cdb_output()
        assert dut_cdb.valid, f"cycle {cycle}: CDB should be valid"
        assert dut_cdb.fu_type == fu_idx, (
            f"cycle {cycle}: fu_type={dut_cdb.fu_type} expected={fu_idx}"
        )
        assert dut_cdb.tag == cycle


# ============================================================================
# FU that lost arbitration: grant=0, must re-present next cycle
# ============================================================================
@cocotb.test()
async def test_loser_must_retry(dut: Any) -> None:
    """A third requester (beyond the two CDB lanes) loses and must re-present."""
    dut_if, model = await setup(dut)

    # Cycle 1: MUL, MEM, and ALU all request. MUL takes lane 0 and MEM lane 1;
    # ALU loses and must retry.
    dut_if.drive_fu_complete(FU_MUL, tag=1, value=0x1111)
    dut_if.drive_fu_complete(FU_MEM, tag=2, value=0x2222)
    dut_if.drive_fu_complete(FU_ALU, tag=3, value=0x3333)
    await Timer(1, unit="ns")

    dut_cdb = dut_if.read_cdb_output()
    dut_cdb_2 = dut_if.read_cdb_2_output()
    dut_grants = dut_if.read_grant()
    assert dut_cdb.fu_type == FU_MUL
    assert dut_cdb_2.fu_type == FU_MEM
    assert dut_grants[FU_MUL] is True
    assert dut_grants[FU_MEM] is True
    assert dut_grants[FU_ALU] is False  # lost arbitration, must retry

    # Cycle 2: MUL + MEM clear (were granted), ALU remains valid and wins lane 0.
    dut_if.clear_fu_complete(FU_MUL)
    dut_if.clear_fu_complete(FU_MEM)
    await dut_if.step()
    await Timer(1, unit="ns")

    dut_cdb = dut_if.read_cdb_output()
    dut_grants = dut_if.read_grant()
    assert dut_cdb.valid
    assert dut_cdb.fu_type == FU_ALU
    assert dut_cdb.tag == 3
    assert dut_grants[FU_ALU] is True


# ============================================================================
# Constrained random: random subset of FUs valid, verify model match
# ============================================================================
@cocotb.test()
async def test_random_multi_fu_stress(dut: Any) -> None:
    """Constrained random: random subset of FUs valid each cycle, verify model match."""
    dut_if, model = await setup(dut)

    rng = random.Random(cocotb.RANDOM_SEED)
    num_cycles = 200

    for cycle in range(num_cycles):
        fu_completes = [FuComplete() for _ in range(NUM_FUS)]
        for fu_idx in range(NUM_FUS):
            if rng.random() < 0.5:
                fu_completes[fu_idx] = FuComplete(
                    valid=True,
                    tag=rng.randint(0, 31),
                    value=rng.randint(0, MASK64),
                    exception=rng.random() < 0.1,
                    exc_cause=rng.randint(0, 0x1F),
                    fp_flags=rng.randint(0, 0x1F),
                )

        model_cdb, model_cdb_2, model_grants = drive_and_check(
            dut_if, model, fu_completes
        )

        await dut_if.step()
        await Timer(1, unit="ns")

        dut_cdb = dut_if.read_cdb_output()
        dut_cdb_2 = dut_if.read_cdb_2_output()
        dut_grants = dut_if.read_grant()

        assert_cdb_match(dut_cdb, model_cdb, f"random cycle {cycle}")
        assert_cdb_match(dut_cdb_2, model_cdb_2, f"random cycle {cycle} lane1")
        assert_grants_match(dut_grants, model_grants, f"random cycle {cycle}")


@cocotb.test()
@cocotb.parametrize(recycle=[False, True])
async def test_oldest_result_under_two_busy_lanes(dut: Any, recycle: bool) -> None:
    """Hold six packets against one ROB of completions or a renewable MUL/MEM pair."""
    port, model = await setup(dut)
    requests = [FuComplete(True, i, 0x100 + i) for i in range(NUM_FUS)]
    # The first pair is already present. Without recovery or retirement
    # the other pairs can consume only previously unused ROB tags.
    pairs = 2048 if recycle else 1 + (MASK_TAG + 1 - NUM_FUS) // 2
    unused = iter(range(NUM_FUS, MASK_TAG + 1))
    delivered: set[int] = set()
    waited = -1
    for cycle in range(pairs + 4):
        first, second, expected = drive_and_check(port, model, requests)
        await Timer(1, unit="ns")
        grants = port.read_grant()
        assert_grants_match(grants, expected)
        assert_cdb_match(port.read_cdb_output(), first)
        assert_cdb_match(port.read_cdb_2_output(), second)
        await port.step()
        for slot, won in enumerate(grants):
            if not won:
                continue
            tag = requests[slot].tag
            if not recycle:
                assert tag not in delivered
                delivered.add(tag)
            if cycle + 1 < pairs and slot in (FU_MUL, FU_MEM):
                tag = slot if recycle else next(unused)
                requests[slot] = FuComplete(True, tag, 0x200 + 2 * cycle + slot)
            else:
                requests[slot] = FuComplete()
        if grants[FU_FP_ADD]:
            waited = cycle
    assert not any(r.valid for r in requests)
    dut._log.info("recycle=%s slot 4 denied for %d clocks", recycle, waited)
    if recycle:
        # After the last pair, four higher priority packets still precede slot 4.
        assert waited == pairs + 2
    else:
        assert delivered == set(range(MASK_TAG + 1))
        assert waited == MASK_TAG // 2
