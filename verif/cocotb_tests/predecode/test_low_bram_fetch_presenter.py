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

"""Test low_bram_fetch_presenter by driving registered IMEM response flags.

Unclaimed slow requests repeat while unready. Publication holds retain ready
slow responses (overlay responses stay valid, with the request pins following
the live inputs), and a claimed slow response must publish only once.
Retargets cancel repeats, and a request captured with its physical address
unresolved is not repeated, so the live address can resolve.
"""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

from cocotb_tests.clock_start import start_clock_low

CLOCK_PERIOD_NS = 10


def _drive_request(
    dut: Any,
    pc: int,
    *,
    pa0: int | None = None,
    pa_valid: int = 1,
    owner_low: int = 1,
    faults: tuple[int, int, int, int] = (0, 0, 0, 0),
) -> None:
    """Drive one complete live VA/PA/fault request bundle."""
    physical0 = pc if pa0 is None else pa0
    dut.i_pc.value = pc
    dut.i_pa0.value = physical0
    dut.i_pa1.value = (physical0 + 4) & 0xFFFF_FFFF
    dut.i_pa_valid.value = pa_valid
    dut.i_owner_low.value = owner_low
    dut.i_fault0.value = faults[0]
    dut.i_fault0_page.value = faults[1]
    dut.i_fault1.value = faults[2]
    dut.i_fault1_page.value = faults[3]


async def _settle() -> None:
    await Timer(1, unit="ns")


def _check_presented(
    dut: Any,
    pc: int,
    pa0: int,
    *,
    pa_valid: int = 1,
    faults: tuple[int, int, int, int] = (0, 0, 0, 0),
) -> None:
    """Check every externally presented request field."""
    assert int(dut.o_fetch_address.value) == (pc & 0xFFFF_FFFF)
    assert int(dut.o_fetch_pc.value) == pc
    assert int(dut.o_fetch_pa0.value) == pa0
    assert int(dut.o_fetch_pa1.value) == (pa0 + 4) & 0xFFFF_FFFF
    assert int(dut.o_fetch_pa_valid.value) == pa_valid
    assert int(dut.o_fetch_fault0.value) == faults[0]
    assert int(dut.o_fetch_fault0_page.value) == faults[1]
    assert int(dut.o_fetch_fault1.value) == faults[2]
    assert int(dut.o_fetch_fault1_page.value) == faults[3]


@cocotb.test()
async def test_high_pc_cannot_alias_low_response_identity(dut: Any) -> None:
    """A faulting upper fetch retains its full PC even on 32-bit BRAM pins."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_response_ready.value = 0
    dut.i_response_overlay_hit.value = 0
    dut.i_response_claim.value = 0
    dut.i_publish_hold.value = 0
    dut.i_retarget.value = 0
    _drive_request(dut, 0, pa_valid=0)
    await RisingEdge(dut.i_clk)
    await RisingEdge(dut.i_clk)
    dut.i_rst.value = 0

    high_pc = 0x20_8000_0200
    _drive_request(dut, high_pc, pa0=0x8000_0200, faults=(1, 0, 1, 0))
    await _settle()
    _check_presented(dut, high_pc, 0x8000_0200, faults=(1, 0, 1, 0))
    await RisingEdge(dut.i_clk)
    _drive_request(dut, 0x8000_0200, pa0=0x8000_0200)
    await _settle()
    _check_presented(dut, high_pc, 0x8000_0200, faults=(1, 0, 1, 0))
    dut.i_retarget.value = 1
    await _settle()
    _check_presented(dut, 0x8000_0200, 0x8000_0200)


@cocotb.test()
async def test_exact_repeat_and_live_bypass(dut: Any) -> None:
    """Cover slow repeat, retarget, high-tier, and unresolved-PA behavior."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_response_ready.value = 0
    dut.i_response_overlay_hit.value = 0
    dut.i_response_claim.value = 1
    dut.i_publish_hold.value = 0
    dut.i_retarget.value = 0
    _drive_request(dut, 0, pa_valid=0)
    await RisingEdge(dut.i_clk)
    await RisingEdge(dut.i_clk)
    dut.i_rst.value = 0

    # A registered overlay hit identifies the preceding request, so response
    # validity is independent of the live provider selection and PA validity.
    _drive_request(dut, 0x8000_0000, pa_valid=0, owner_low=0)
    dut.i_response_ready.value = 1
    dut.i_response_overlay_hit.value = 1
    await _settle()
    assert int(dut.o_response_valid.value) == 1

    # Ready overlay responses keep the live request on the pins and stay valid
    # however the live PC moves, including under publication hold.
    overlay_pc = 0x1200
    _drive_request(dut, overlay_pc)
    dut.i_response_ready.value = 1
    dut.i_response_overlay_hit.value = 1
    await RisingEdge(dut.i_clk)
    await _settle()
    assert int(dut.o_response_valid.value) == 1
    live_pc = 0x1220
    _drive_request(dut, live_pc)
    await _settle()
    _check_presented(dut, live_pc, live_pc)
    dut.i_publish_hold.value = 1
    held_overlay_live_pc = 0x1240
    _drive_request(dut, held_overlay_live_pc)
    await _settle()
    assert int(dut.o_response_valid.value) == 1
    _check_presented(dut, held_overlay_live_pc, held_overlay_live_pc)
    dut.i_publish_hold.value = 0

    # Capture a slow request while the prior response is ready. If its own
    # ready bit drops after the prior response publishes, this already-launched
    # request is the owed fetch and must repeat exactly rather than being
    # skipped for the newly advanced live PC.
    slow_pc = 0x5000
    slow_pa = 0x0001_5000
    slow_faults = (1, 1, 0, 0)
    _drive_request(dut, slow_pc, pa0=slow_pa, faults=slow_faults)
    await RisingEdge(dut.i_clk)
    dut.i_response_ready.value = 0
    dut.i_response_overlay_hit.value = 0
    _drive_request(dut, 0x6000, pa0=0x0001_6000, faults=(0, 0, 1, 1))
    await _settle()
    assert int(dut.o_response_valid.value) == 0
    _check_presented(dut, slow_pc, slow_pa, faults=slow_faults)

    # It continues repeating exactly even if all live fields move again.
    await RisingEdge(dut.i_clk)
    _drive_request(dut, 0x6800, pa0=0x0001_6800, faults=(1, 0, 0, 1))
    await _settle()
    _check_presented(dut, slow_pc, slow_pa, faults=slow_faults)

    # Its now-ready response can publish while the pins immediately launch the
    # latest live request.
    dut.i_response_ready.value = 1
    await _settle()
    assert int(dut.o_response_valid.value) == 1
    _check_presented(dut, 0x6800, 0x0001_6800, faults=(1, 0, 0, 1))

    # That different request is now the owed fetch. Its first slow response is
    # unready, so it must repeat rather than being mistaken for a residual copy
    # of the response that just published.
    await RisingEdge(dut.i_clk)
    dut.i_response_ready.value = 0
    _drive_request(dut, 0x6C00, pa0=0x0001_6C00)
    await _settle()
    assert int(dut.o_response_valid.value) == 0
    _check_presented(dut, 0x6800, 0x0001_6800, faults=(1, 0, 0, 1))

    # A response that becomes ready while publication is held must retain its
    # exact request and remain invalid until the hold is released. Start this
    # episode with a retarget pulse, which cancels the live successor still
    # owed from the preceding slow publication.
    held_pc = 0x7000
    held_pa = 0x0001_7000
    _drive_request(dut, held_pc, pa0=held_pa)
    dut.i_response_ready.value = 0
    dut.i_retarget.value = 1
    await RisingEdge(dut.i_clk)
    dut.i_retarget.value = 0
    _drive_request(dut, 0x7400, pa0=0x0001_7400)
    await RisingEdge(dut.i_clk)
    dut.i_response_ready.value = 1
    dut.i_publish_hold.value = 1
    _drive_request(dut, 0x7800, pa0=0x0001_7800)
    await _settle()
    assert int(dut.o_response_valid.value) == 0
    _check_presented(dut, held_pc, held_pa)
    await RisingEdge(dut.i_clk)
    await _settle()
    assert int(dut.o_response_valid.value) == 0
    _check_presented(dut, held_pc, held_pa)
    dut.i_publish_hold.value = 0
    await _settle()
    assert int(dut.o_response_valid.value) == 1
    _check_presented(dut, 0x7800, 0x0001_7800)

    # Next, a slow request publishes on the first stall cycle, before the
    # registered hold rises, while the pins still carry it. Its published flag
    # must survive the hold, so release moves the pins to the live successor
    # without publishing the old response a second time.
    residual_pc = 0x7900
    residual_pa = 0x0001_7900
    dut.i_response_ready.value = 0
    dut.i_retarget.value = 1
    _drive_request(dut, residual_pc, pa0=residual_pa)
    await RisingEdge(dut.i_clk)
    dut.i_retarget.value = 0
    dut.i_response_ready.value = 1
    await _settle()
    assert int(dut.o_response_valid.value) == 1
    _check_presented(dut, residual_pc, residual_pa)
    await RisingEdge(dut.i_clk)
    dut.i_publish_hold.value = 1
    _drive_request(dut, 0x7A00, pa0=0x0001_7A00)
    await _settle()
    assert int(dut.o_response_valid.value) == 0
    _check_presented(dut, residual_pc, residual_pa)
    await RisingEdge(dut.i_clk)
    await RisingEdge(dut.i_clk)
    dut.i_publish_hold.value = 0
    await _settle()
    assert int(dut.o_response_valid.value) == 0
    _check_presented(dut, 0x7A00, 0x0001_7A00)

    # A true retarget cancels an unready repeat and launches the target now.
    obsolete_pc = 0x7C00
    _drive_request(dut, obsolete_pc)
    await RisingEdge(dut.i_clk)
    dut.i_response_ready.value = 0
    target_pc = 0x2400
    _drive_request(dut, target_pc)
    dut.i_retarget.value = 1
    await _settle()
    _check_presented(dut, target_pc, target_pc)
    await RisingEdge(dut.i_clk)
    dut.i_retarget.value = 0
    await _settle()
    _check_presented(dut, target_pc, target_pc)

    # An unresolved request is never repeated: the live PA must be sampled
    # until it resolves, instead of deadlocking on the placeholder address.
    dut.i_response_ready.value = 1
    unresolved_pc = 0x3800
    _drive_request(dut, unresolved_pc, pa0=0, pa_valid=0)
    await RisingEdge(dut.i_clk)
    dut.i_response_ready.value = 0
    resolved_pa = 0x0001_3800
    _drive_request(dut, unresolved_pc, pa0=resolved_pa, pa_valid=1)
    await _settle()
    _check_presented(dut, unresolved_pc, resolved_pa)

    # Cached traffic does not use low BRAM. Its unready wrapped alias must
    # not delay a subsequent low request.
    dut.i_response_ready.value = 1
    _drive_request(dut, 0x8000_1000, owner_low=0)
    await RisingEdge(dut.i_clk)
    dut.i_response_ready.value = 0
    low_target = 0x3000
    _drive_request(dut, low_target, owner_low=1)
    await _settle()
    _check_presented(dut, low_target, low_target)


@cocotb.test()
async def test_only_claimed_slow_identity_waits_for_live_change(dut: Any) -> None:
    """Retry an unclaimed response, then suppress it once IF claims it."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_response_ready.value = 0
    dut.i_response_overlay_hit.value = 0
    dut.i_response_claim.value = 0
    dut.i_publish_hold.value = 0
    dut.i_retarget.value = 0
    _drive_request(dut, 0, pa_valid=0)
    await RisingEdge(dut.i_clk)
    await RisingEdge(dut.i_clk)
    dut.i_rst.value = 0

    # A ready response that IF squashes (no claim) is not a publication. While
    # the live request stays exactly the same, it must stay valid every cycle.
    held_pc = 0x5200
    held_pa = 0x0001_5200
    held_faults = (1, 0, 0, 1)
    _drive_request(dut, held_pc, pa0=held_pa, faults=held_faults)
    await RisingEdge(dut.i_clk)
    dut.i_response_ready.value = 1
    await _settle()
    assert int(dut.o_response_valid.value) == 1
    _check_presented(dut, held_pc, held_pa, faults=held_faults)
    await RisingEdge(dut.i_clk)

    for _ in range(2):
        await _settle()
        assert int(dut.o_response_valid.value) == 1
        _check_presented(dut, held_pc, held_pa, faults=held_faults)
        await RisingEdge(dut.i_clk)

    # Once IF claims the live packet, suppress the residual synchronous copy
    # until the complete live request identity changes.
    dut.i_response_claim.value = 1
    await _settle()
    assert int(dut.o_response_valid.value) == 1
    await RisingEdge(dut.i_clk)
    for _ in range(3):
        await _settle()
        assert int(dut.o_response_valid.value) == 0
        _check_presented(dut, held_pc, held_pa, faults=held_faults)
        await RisingEdge(dut.i_clk)

    # A physical/fault identity change at the same VA is a new request. The
    # residual old response is suppressed on the transition cycle, then the
    # new slow request observes the ordinary unready/ready fallback cadence.
    changed_pa = 0x0002_5200
    changed_faults = (0, 1, 1, 0)
    _drive_request(dut, held_pc, pa0=changed_pa, faults=changed_faults)
    await _settle()
    assert int(dut.o_response_valid.value) == 0
    _check_presented(dut, held_pc, changed_pa, faults=changed_faults)
    await RisingEdge(dut.i_clk)

    dut.i_response_ready.value = 0
    await _settle()
    assert int(dut.o_response_valid.value) == 0
    _check_presented(dut, held_pc, changed_pa, faults=changed_faults)
    await RisingEdge(dut.i_clk)

    dut.i_response_ready.value = 1
    await _settle()
    assert int(dut.o_response_valid.value) == 1
    _check_presented(dut, held_pc, changed_pa, faults=changed_faults)
    await RisingEdge(dut.i_clk)

    # Switching providers at the same VA and PA ends the low request.
    # High-tier traffic must never publish through this presenter.
    _drive_request(
        dut,
        held_pc,
        pa0=changed_pa,
        owner_low=0,
        faults=changed_faults,
    )
    await _settle()
    assert int(dut.o_response_valid.value) == 0
    _check_presented(dut, held_pc, changed_pa, faults=changed_faults)
    await RisingEdge(dut.i_clk)
    await _settle()
    assert int(dut.o_response_valid.value) == 0


@cocotb.test()
async def test_claimed_slow_response_not_republished_on_readiness_drop(
    dut: Any,
) -> None:
    """Launch the successor when readiness drops after a claimed slow response."""
    start_clock_low(dut, CLOCK_PERIOD_NS, i_rst=1)
    dut.i_response_ready.value = 0
    dut.i_response_overlay_hit.value = 0
    dut.i_response_claim.value = 0
    dut.i_publish_hold.value = 0
    dut.i_retarget.value = 0
    dut.i_address_retarget.value = 0
    _drive_request(dut, 0, pa_valid=0)
    await RisingEdge(dut.i_clk)
    await RisingEdge(dut.i_clk)
    dut.i_rst.value = 0

    # Launch slow request R1 and let it publish and be claimed while the live
    # request stays at R1, setting slow_response_published_q = 1.
    r1_pc, r1_pa = 0x5400, 0x0001_5400
    r1_faults = (0, 0, 1, 0)
    _drive_request(dut, r1_pc, pa0=r1_pa, faults=r1_faults)
    await RisingEdge(dut.i_clk)
    await _settle()
    assert int(dut.o_response_valid.value) == 0
    await RisingEdge(dut.i_clk)
    dut.i_response_claim.value = 1
    dut.i_response_ready.value = 1
    await _settle()
    assert int(dut.o_response_valid.value) == 1
    _check_presented(dut, r1_pc, r1_pa, faults=r1_faults)
    await RisingEdge(dut.i_clk)
    await _settle()
    assert int(dut.o_response_valid.value) == 0

    # Live request advances to R2 without a retarget while readiness drops
    # (as during a predecode write quarantine). Because R1 was already claimed
    # and publication is not held, the presenter must launch R2 immediately
    # instead of repeating R1 and later republishing a duplicate R1 response.
    r2_pc, r2_pa = 0x5600, 0x0001_5600
    r2_faults = (1, 0, 0, 0)
    dut.i_response_claim.value = 0
    dut.i_response_ready.value = 0
    _drive_request(dut, r2_pc, pa0=r2_pa, faults=r2_faults)
    await _settle()
    assert int(dut.o_response_valid.value) == 0
    _check_presented(dut, r2_pc, r2_pa, faults=r2_faults)
    await RisingEdge(dut.i_clk)

    # Next cycle: R2 is now presented and unready, so advancing live to R3
    # repeats R2 until readiness returns, then publishes R2 exactly once.
    r3_pc, r3_pa = 0x5800, 0x0001_5800
    _drive_request(dut, r3_pc, pa0=r3_pa)
    await _settle()
    assert int(dut.o_response_valid.value) == 0
    _check_presented(dut, r2_pc, r2_pa, faults=r2_faults)
    await RisingEdge(dut.i_clk)
    dut.i_response_claim.value = 1
    dut.i_response_ready.value = 1
    await _settle()
    assert int(dut.o_response_valid.value) == 1
    _check_presented(dut, r3_pc, r3_pa)
    await RisingEdge(dut.i_clk)

    # Publish hold with a claimed slow response still holds the presented entry
    # and keeps o_response_valid low until release, then moves cleanly to live.
    dut.i_response_ready.value = 0
    dut.i_retarget.value = 1
    dut.i_response_claim.value = 0
    r4_pc, r4_pa = 0x5A00, 0x0001_5A00
    _drive_request(dut, r4_pc, pa0=r4_pa)
    await RisingEdge(dut.i_clk)
    dut.i_retarget.value = 0
    await _settle()
    assert int(dut.o_response_valid.value) == 0
    await RisingEdge(dut.i_clk)
    dut.i_response_claim.value = 1
    dut.i_response_ready.value = 1
    await _settle()
    assert int(dut.o_response_valid.value) == 1
    await RisingEdge(dut.i_clk)
    dut.i_publish_hold.value = 1
    dut.i_response_ready.value = 0
    dut.i_response_claim.value = 0
    r5_pc, r5_pa = 0x5C00, 0x0001_5C00
    _drive_request(dut, r5_pc, pa0=r5_pa)
    await _settle()
    assert int(dut.o_response_valid.value) == 0
    _check_presented(dut, r4_pc, r4_pa)
    await RisingEdge(dut.i_clk)
    dut.i_publish_hold.value = 0
    await _settle()
    assert int(dut.o_response_valid.value) == 0
    _check_presented(dut, r5_pc, r5_pa)
