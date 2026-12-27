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

"""Check the BTB entries that IF installs for correct returns and JALs at commit.

With COLD_RETURN set, a correct return or JAL commits a jump update without a
recovery. The if_stage_cold_return entry runs these cases after the other IF
cases. The install-specific cases need COLD_RETURN set. The rules for a return
to another 4 GiB region and for a return that recovers are the same with it
clear, where those two cases pass too.
"""

from typing import Any

import cocotb
from cocotb_tests.if_stage.test_if_stage import (
    BASE_PC,
    BRANCH_INSTR,
    BRANCH_TARGET,
    CALL_RA_INSTR,
    JAL_INSTR,
    RETURN_RA_INSTR,
    _backing_targets,
    _drive_from_ex,
    _evict_from_fast_btb,
    _fast_btb_rows,
    _launch_and_present,
    _look_up_fast_btb,
    _ras_state,
    _read_packet,
    _redirect_fence,
    _reset_with_backing_btb,
    _settle,
    _SimpleFetchMem,
    _step,
    _train_btb,
)

WEAKLY_TAKEN = 2


async def _commit_return(dut: Any, *, pc: int, target: int) -> None:
    """Commit one correct return, whose update carries no recovery."""
    _drive_from_ex(
        dut,
        {
            "btb_update": 1,
            "btb_update_pc": pc,
            "btb_update_target": target,
            "btb_update_taken": 1,
            "btb_update_return": 1,
            "btb_update_jump": 1,
        },
    )
    await _step(dut)
    _drive_from_ex(dut, {})
    await _step(dut)


async def _commit_jal(
    dut: Any,
    *,
    pc: int,
    target: int,
    call: bool = False,
    compressed: bool = False,
) -> None:
    """Commit one correct JAL, whose weak-install update carries no recovery."""
    _drive_from_ex(
        dut,
        {
            "btb_update": 1,
            "btb_update_pc": pc,
            "btb_update_target": target,
            "btb_update_taken": 1,
            "btb_update_compressed": int(compressed),
            "btb_update_call": int(call),
            "btb_update_return": 0,
            "btb_update_jump": 1,
        },
    )
    await _step(dut)
    _drive_from_ex(dut, {})
    await _step(dut)


async def _stored_counter(dut: Any, pc: int) -> int | None:
    """Read pc's fast-BTB counter through the training lookup, None for a miss."""
    dut.i_btb_late_update_pc.value = pc
    await _step(dut)
    table = dut.u_fetch_btb_2w
    return int(table.late_cnt_rd.value) if int(table.late_tag_matches.value) else None


@cocotb.test()
async def test_hot_return_needs_one_pd_redirect_and_stays_weak(dut: Any) -> None:
    """Fetch predicts a return from its second visit on, with a weak counter.

    The first of 100 visits misses both BTBs, so PD sends the return to the
    stack's top. Each visit commits a correct return. The backing BTB learns
    nothing from them.
    """
    assert int(dut.COLD_RETURN.value)
    call_pc, ret_pc = BASE_PC, BASE_PC + 0x100
    link = call_pc + 4
    mem = _SimpleFetchMem({call_pc: CALL_RA_INSTR, ret_pc: RETURN_RA_INSTR})
    await _reset_with_backing_btb(dut)
    await _train_btb(dut, pc=call_pc, target=ret_pc, call=True, jump=True, repeats=1)

    pd_redirects = []
    for visit in range(100):
        await _redirect_fence(dut, call_pc)
        assert _ras_state(dut)[1] == 0, "the last return left its call's link"
        await _launch_and_present(dut, mem)
        assert int(dut.o_pc.value) == ret_pc
        predicted = bool(int(dut.u_fetch_btb_2w.o_w0_taken.value))
        assert not (predicted and int(dut.btb_strong.value)), visit
        mem.capture_request(dut)
        await _step(dut)
        mem.present(dut)
        await _settle()
        packet = _read_packet(dut)
        assert not packet["sel_nop"] and packet["program_counter"] == ret_pc
        assert packet["btb_predicted_taken"] == predicted
        if not predicted:
            assert not int(dut.o_backing_hit.value) & 1
            assert packet["ras_checkpoint_valid_count"] == 1
            assert packet["ras_checkpoint_top"] == link
            pd_redirects.append(visit)
            await _step(dut)
            dut.i_pd_redirect.value = 1
            dut.i_pd_redirect_target.value = link
            dut.i_pd_redirect_ras_pop.value = 1
            await _step(dut)
            dut.i_pd_redirect.value = 0
            dut.i_pd_redirect_ras_pop.value = 0
        assert int(dut.o_pc.value) == link, visit
        await _commit_return(dut, pc=ret_pc, target=link)
    assert pd_redirects == [0]
    assert await _stored_counter(dut, ret_pc) == WEAKLY_TAKEN

    await _evict_from_fast_btb(dut, ret_pc)
    assert await _backing_targets(dut, [ret_pc]) == [None]


@cocotb.test()
async def test_install_keeps_a_taken_counter(dut: Any) -> None:
    """An install writes the new target while keeping a taken entry's counter."""
    assert int(dut.COLD_RETURN.value)
    old_target = BASE_PC + 0x40
    await _reset_with_backing_btb(dut)
    outcomes: tuple[tuple[tuple[bool, ...], int | None, int], ...] = (
        # Earlier outcomes at this PC, their counter, and the installed counter.
        ((), None, 2),
        ((False,), None, 2),
        ((True, False, False), 0, 2),
        ((True, False), 1, 2),
        ((True,), 2, 2),
        ((True, True), 3, 3),
    )
    for index, (earlier, before, after) in enumerate(outcomes):
        pc = BASE_PC + 0x100 + 8 * index
        for taken in earlier:
            await _train_btb(dut, pc=pc, target=old_target, taken=taken, repeats=1)
        assert await _stored_counter(dut, pc) == before, earlier
        for link in (BASE_PC + 4, BASE_PC + 8, BASE_PC + 12):
            await _commit_return(dut, pc=pc, target=link)
            assert await _stored_counter(dut, pc) == after, earlier
            assert await _look_up_fast_btb(dut, pc) == (pc, link), (
                f"return at {pc:#x} did not install target {link:#x}"
            )


@cocotb.test()
@cocotb.parametrize(held=["nothing", "branch", "return"])
async def test_far_return_leaves_no_entry_at_its_index(dut: Any, held: str) -> None:
    """A return to another 4 GiB region gets no entry and removes the one it finds.

    An entry stores the lower 32 target bits, and fetch takes the rest from its
    own PC. If the write left the index valid, a later fetch of the return would
    go to the right offset in the wrong region. The index holds nothing, a branch
    with another tag, or this return's own entry from a nearer call. The return
    stack is empty, so a hit would use the stored target.
    """
    ret_pc, near = BASE_PC + 0x100, BASE_PC + 4
    far = near + (1 << 32)
    branch_pc = ret_pc + 8 * _fast_btb_rows(dut)
    code = {ret_pc: RETURN_RA_INSTR, branch_pc: BRANCH_INSTR}
    await _reset_with_backing_btb(dut)

    async def next_fetch(pc: int) -> int:
        """Fetch pc and return the PC that fetch requests after it."""
        await _redirect_fence(dut, pc)
        await _launch_and_present(dut, _SimpleFetchMem(code))
        return int(dut.o_pc.value)

    if held == "branch":
        await _train_btb(dut, pc=branch_pc, target=BRANCH_TARGET, repeats=1)
        assert await next_fetch(branch_pc) == BRANCH_TARGET
    elif held == "return":
        await _commit_return(dut, pc=ret_pc, target=near)
        assert await next_fetch(ret_pc) == near

    await _commit_return(dut, pc=ret_pc, target=far)
    for pc in (ret_pc, branch_pc):
        assert await _stored_counter(dut, pc) is None
        assert await next_fetch(pc) == pc + 8

    # The next return inside the region starts from a weak entry again.
    await _commit_return(dut, pc=ret_pc, target=near)
    assert await _stored_counter(dut, ret_pc) == WEAKLY_TAKEN
    assert await next_fetch(ret_pc) == near


@cocotb.test()
async def test_recovered_return_still_strengthens_its_entry(dut: Any) -> None:
    """A return that recovers trains the backing BTB and a strong counter."""
    ret_pc, link = BASE_PC + 0x100, BASE_PC + 4
    await _reset_with_backing_btb(dut)
    await _commit_return(dut, pc=ret_pc, target=link)
    await _train_btb(dut, pc=ret_pc, target=link, ret=True, jump=True, repeats=1)
    assert await _stored_counter(dut, ret_pc) == WEAKLY_TAKEN + 1
    await _evict_from_fast_btb(dut, ret_pc)
    for _ in range(2):
        await _step(dut)
    assert await _backing_targets(dut, [ret_pc]) == [link]


@cocotb.test()
async def test_jal_install_sets_call_not_return(dut: Any) -> None:
    """A commit-time JAL install writes weakly taken, leaves backing BTB alone, and pushes calls."""
    assert int(dut.COLD_RETURN.value)
    call_pc, call_target = BASE_PC, BASE_PC + 0x100
    call_link = call_pc + 4
    jal_pc, jal_target = BASE_PC + 0x40, BASE_PC + 0x140
    mem = _SimpleFetchMem({call_pc: CALL_RA_INSTR, jal_pc: JAL_INSTR})
    await _reset_with_backing_btb(dut)

    # Promoted JAL call installs weakly taken, predicts at F0, pushes link onto
    # the RAS, and does not write the backing BTB.
    await _commit_jal(dut, pc=call_pc, target=call_target, call=True)
    assert await _stored_counter(dut, call_pc) == WEAKLY_TAKEN

    await _redirect_fence(dut, call_pc)
    assert _ras_state(dut)[1] == 0
    assert int(dut.u_fetch_btb_2w.o_w0_taken.value) == 1
    assert int(dut.btb_strong.value) == 0
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == call_target
    assert _ras_state(dut) == (1, 1, call_link)

    await _evict_from_fast_btb(dut, call_pc)
    assert await _backing_targets(dut, [call_pc]) == [None]

    # Promoted non-call JAL installs weakly taken, predicts at F0 without
    # modifying the RAS, and does not write the backing BTB.
    await _commit_jal(dut, pc=jal_pc, target=jal_target, call=False)
    assert await _stored_counter(dut, jal_pc) == WEAKLY_TAKEN

    ras_before = _ras_state(dut)
    await _redirect_fence(dut, jal_pc)
    assert int(dut.u_fetch_btb_2w.o_w0_taken.value) == 1
    assert int(dut.btb_strong.value) == 0
    await _launch_and_present(dut, mem)
    assert int(dut.o_pc.value) == jal_target
    assert _ras_state(dut) == ras_before

    await _evict_from_fast_btb(dut, jal_pc)
    assert await _backing_targets(dut, [jal_pc]) == [None]

    # A JAL install targeting another 4 GiB region invalidates the slot.
    await _commit_jal(dut, pc=jal_pc, target=jal_target, call=False)
    assert await _stored_counter(dut, jal_pc) == WEAKLY_TAKEN
    await _commit_jal(dut, pc=jal_pc, target=jal_target + (1 << 32), call=False)
    assert await _stored_counter(dut, jal_pc) is None
