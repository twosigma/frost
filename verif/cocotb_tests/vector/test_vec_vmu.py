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

"""Byte-accurate VMU checks with delayed, reordered responses and request stalls."""

import random
from typing import Any

import cocotb
from cocotb.triggers import Timer


async def edge(dut: Any) -> None:
    """Advance one edge, leaving the clock low for input changes."""
    dut.i_clk.value = 1
    await Timer(1, unit="ns")
    dut.i_clk.value = 0
    await Timer(1, unit="ns")


def put(dut: Any, **values: int) -> None:
    """Write the named input ports."""
    if values.get("rst") == 1:
        for name in ("xr_grant", "vrf_read_grant"):
            if name not in values and hasattr(dut, "i_" + name):
                getattr(dut, "i_" + name).value = 1
        for name in (
            "prepare_enable",
            "older_vec_store_busy",
            "vcfg_commit_valid",
            "vl_trim_pending",
            "flush_en",
            "run_sector",
            "stride2",
            "cancel_run",
            "vmu_run_error",
        ):
            if name not in values and hasattr(dut, "i_" + name):
                getattr(dut, "i_" + name).value = 0
    for name, value in values.items():
        getattr(dut, "i_" + name).value = value


@cocotb.test()
async def test_sectors_and_writeback(dut: Any) -> None:
    """Check active bytes, unique ordered sectors, and stalled preparation."""
    rng = random.Random(0x4C)
    vlen = len(dut.i_active_mask)
    regbytes = vlen // 8
    stalled_slots = 0
    reordered = 0
    for case in range(36):
        store = case % 2
        eew = (case // 2) % 4
        first = case % 3
        last = min(vlen - 1, regbytes * 8 // (1 << eew) - 1)
        offset = [0, 1, 31, 4093][(case // 8) % 4]
        active = sum(1 << e for e in range(first, last + 1) if case < 8 or e % 3 != 1)
        if case >= 32:
            # A partial page-fault descriptor ends at element one even though
            # the original instruction's mask enables the faulting suffix.
            eew, first, last, offset = 2, 0, 1, 4088
            active = (1 << vlen) - 1
            if case >= 34:
                # Element one would straddle the page boundary. Its first
                # byte shares the last issued sector and must stay untouched.
                eew, last, offset = 3, 0, 4087
        regs = [bytearray(rng.randbytes(regbytes)) for _ in range(32)]
        original = [bytes(r) for r in regs]
        # Model the descriptor as a byte interval; page one is deliberately
        # non-contiguous with page zero.
        expected: dict[int, dict[int, int]] = {}
        for e in range(first, last + 1):
            if not (active >> e) & 1:
                continue
            for b in range(1 << eew):
                vb = (e << eew) + b
                linear = offset + vb - (first << eew)
                pa = ((0x83100 if linear >= 4096 else 0x83000) << 12) + (linear & 4095)
                expected.setdefault(pa & ~31, {})[pa & 31] = vb
        addresses = sorted(expected)
        wanted = [bytearray(r) for r in regs]
        for pa, mapping in expected.items():
            for b, vb in mapping.items():
                if not store:
                    wanted[8 + vb // regbytes][vb % regbytes] = (
                        (pa + b) * 13 + 7
                    ) & 255
        segbits = len(dut.i_seg0)
        ppnbits = segbits - 15
        seg0 = (1 << (ppnbits + 14)) | (0x83000 << 14) | 127
        seg1 = (1 << (ppnbits + 14)) | (0x83100 << 14) | 127
        put(
            dut,
            clk=0,
            rst=1,
            fatal_stop=0,
            cmd_valid=0,
            ppn0=0x83000,
            ppn1=0x83100,
            page_offset=offset,
            first_elem=first,
            last_elem=last,
            eew_log2=eew,
            row_stride=0,
            row_count=1,
            active_mask=active,
            is_store=store,
            vd_vs3=8,
            vmt_idx=2,
            free_vmt_on_done=case % 3 != 0,
            seg0=seg0,
            seg1=seg1,
            xr_data=0,
            lc_req_ready=0,
            lc_resp_valid=0,
            lc_resp_id=2,
            lc_resp_data=0,
            lc_resp_error=0,
        )
        await edge(dut)
        await edge(dut)
        put(dut, rst=0, cmd_valid=1)
        await edge(dut)
        put(dut, cmd_valid=0)
        pending: dict[int, tuple[int, int]] = {}
        issued: list[int] = []
        previous_prep = None
        previous_request = None
        for cycle in range(3000):
            ready = cycle % 13 >= 5
            put(dut, lc_req_ready=ready, lc_resp_valid=0, xr_grant=int(cycle % 7 >= 2))
            if pending and cycle > 180 and rng.randrange(3) != 0:
                ids = list(pending)
                rid = rng.choice(ids)
                reordered += rid != ids[0]
                pa, _ = pending.pop(rid)
                data = int.from_bytes(
                    bytes(((pa + b) * 13 + 7) & 255 for b in range(32)), "little"
                )
                put(dut, lc_resp_valid=1, lc_resp_id=rid, lc_resp_data=data)
            await Timer(1, unit="ns")
            prep = tuple(
                int(getattr(dut, n).value)
                for n in (
                    "prep_vrf_base_q",
                    "prep_vrf_base_rep_q",
                    "prep_reg_lo_q",
                    "prep_reg_hi_q",
                    "prep_pa_q",
                    "prep_byte_mask_q",
                    "prep_byte_any_grp_q",
                )
            )
            if previous_prep is not None:
                assert prep == previous_prep, (
                    "sector preparation changed while its slot was full"
                )
            full = int(dut.buf_valid_q.value) >> int(dut.alloc_ptr_q.value) & 1
            previous_prep = prep if int(dut.issue_state_q.value) == 3 and full else None
            stalled_slots += previous_prep is not None
            request = tuple(
                int(getattr(dut, "o_lc_req_" + n).value)
                for n in ("addr", "data", "mask", "id", "write")
            )
            if previous_request is not None:
                assert int(dut.o_lc_req_valid.value) and request == previous_request
            previous_request = (
                request if int(dut.o_lc_req_valid.value) and not ready else None
            )
            if int(dut.o_lc_req_valid.value) and ready:
                pa, data, mask, rid, write = request
                assert write == store and rid not in pending and 2 <= rid <= 7
                assert len(issued) < len(addresses) and pa == addresses[len(issued)], (
                    "sector duplicated, skipped or reordered"
                )
                issued.append(pa)
                if store:
                    assert mask == sum(1 << b for b in expected[pa])
                    for b, vb in expected[pa].items():
                        assert (data >> (8 * b)) & 255 == original[8 + vb // regbytes][
                            vb % regbytes
                        ]
                pending[rid] = (pa, cycle)
            if int(dut.o_xw_en.value):
                assert not store
                addr, be, data = (
                    int(getattr(dut, "o_xw_" + n).value) for n in ("addr", "be", "data")
                )
                for b in range(regbytes):
                    if be >> b & 1:
                        vb = (addr - 8) * regbytes + b
                        assert (
                            first <= (vb >> eew) <= last and active >> (vb >> eew) & 1
                        ), "write beyond active/fault boundary"
                        regs[addr][b] = data >> (8 * b) & 255
            assert not int(dut.o_xr_en.value) or int(dut.i_xr_grant.value)
            xr = (
                int.from_bytes(regs[int(dut.o_xr_addr.value)], "little")
                if int(dut.o_xr_en.value)
                else 0
            )
            done = int(dut.o_done.value)
            if done:
                assert not pending and issued == addresses
                assert int(dut.o_vmt_done_valid.value) == (case % 3 != 0)
                assert regs == wanted
                break
            await edge(dut)
            put(dut, xr_data=xr)
        else:
            raise AssertionError("VMU did not release all identities")
    if vlen >= 256:
        assert stalled_slots > 0
    assert reordered > 0
    cocotb.log.info(
        "slot-stall cycles=%d reordered replies=%d", stalled_slots, reordered
    )


@cocotb.test()
async def test_response_error_is_fatal(dut: Any) -> None:
    """An errored sector cannot update the VRF or release its VMT entry."""
    ppnbits = len(dut.i_seg0) - 15
    put(
        dut,
        clk=0,
        rst=1,
        fatal_stop=0,
        cmd_valid=0,
        ppn0=0x83000,
        ppn1=0x83100,
        page_offset=0,
        first_elem=0,
        last_elem=15,
        eew_log2=0,
        row_stride=0,
        row_count=1,
        active_mask=0xFFFF,
        is_store=0,
        vd_vs3=8,
        vmt_idx=2,
        free_vmt_on_done=1,
        seg0=(1 << (ppnbits + 14)) | (0x83000 << 14),
        seg1=0,
        xr_data=0,
        lc_req_ready=1,
        lc_resp_valid=0,
        lc_resp_id=2,
        lc_resp_data=0,
        lc_resp_error=0,
    )
    await edge(dut)
    put(dut, rst=0, cmd_valid=1)
    await edge(dut)
    put(dut, cmd_valid=0)
    for _ in range(30):
        if int(dut.o_lc_req_valid.value):
            rid = int(dut.o_lc_req_id.value)
            break
        await edge(dut)
    else:
        raise AssertionError("no request to fault")
    await edge(dut)
    put(dut, lc_resp_valid=1, lc_resp_id=rid, lc_resp_error=1)
    await edge(dut)
    put(dut, lc_resp_valid=0, lc_resp_error=0)
    for _ in range(20):
        assert int(dut.o_fatal.value)
        assert int(dut.o_fatal_addr.value) == 0x83000000
        assert not int(dut.o_xw_en.value)
        assert not int(dut.o_vmt_done_valid.value)
        assert not int(dut.o_done.value)
        await edge(dut)
    put(dut, rst=1)
    await edge(dut)
    assert int(dut.o_idle.value) and not int(dut.o_fatal.value)


def seg_bits(ppnbits: int, ppn: int, lo: int, hi: int) -> int:
    """Pack a riscv_pkg::vmt_seg_t {valid, ppn, s_lo, s_hi}."""
    return (1 << (ppnbits + 14)) | (ppn << 14) | (lo << 7) | hi


def command(
    regbytes: int, ppnbits: int, store: int, vd: int, nregs: int, offset: int, page: int
) -> dict[str, int]:
    """Describe a byte-element command and its VMT segments."""
    nbytes = nregs * regbytes
    ppn0, ppn1 = 0x83000 + page, 0x83100 + page
    last = offset + nbytes - 1
    if last < 4096:
        seg0, seg1 = seg_bits(ppnbits, ppn0, offset >> 5, last >> 5), 0
    else:
        seg0 = seg_bits(ppnbits, ppn0, offset >> 5, 127)
        seg1 = seg_bits(ppnbits, ppn1, 0, (last - 4096) >> 5)
    return {
        "store": store,
        "vd": vd,
        "nbytes": nbytes,
        "offset": offset,
        "ppn0": ppn0,
        "ppn1": ppn1,
        "seg0": seg0,
        "seg1": seg1,
    }


def pa_of(cmd: dict[str, int], b: int) -> int:
    """Return the physical address of command byte b."""
    linear = cmd["offset"] + b
    page = cmd["ppn1"] if linear >= 4096 else cmd["ppn0"]
    return (page << 12) | (linear & 4095)


async def run_program(
    dut: Any, rng: random.Random, cmds: list[dict[str, int]], spans: list[int]
) -> dict[str, int]:
    """Run commands through the unit against an in-order byte model."""
    vlen = len(dut.i_active_mask)
    regbytes = vlen // 8
    regs = [bytearray(rng.randbytes(regbytes)) for _ in range(32)]
    mem: dict[int, int] = {}
    for c in cmds:
        for b in range(c["nbytes"]):
            mem.setdefault(pa_of(c, b), rng.randrange(256))
    # The architectural result: every command in order.
    want_regs = [bytearray(r) for r in regs]
    want_mem = dict(mem)
    for c in cmds:
        for b in range(c["nbytes"]):
            reg, off = c["vd"] + b // regbytes, b % regbytes
            if c["store"]:
                want_mem[pa_of(c, b)] = want_regs[reg][off]
            else:
                want_regs[reg][off] = want_mem[pa_of(c, b)]
    put(
        dut,
        clk=0,
        rst=1,
        fatal_stop=0,
        cmd_valid=0,
        row_stride=0,
        row_count=1,
        eew_log2=0,
        first_elem=0,
        active_mask=(1 << vlen) - 1,
        xr_data=0,
        lc_req_ready=0,
        lc_resp_valid=0,
        lc_resp_id=2,
        lc_resp_data=0,
        lc_resp_error=0,
    )
    await edge(dut)
    await edge(dut)
    put(dut, rst=0)
    stats = {"overlapped": 0, "posted": 0, "two_live": 0, "store_released": 0}
    pending: list[dict[str, int]] = []
    nxt = 0
    live: dict[int, int] = {}  # vmt index -> command index
    xr = 0
    for cycle in range(20000):
        inputs: dict[str, int] = {
            "lc_req_ready": int(rng.random() < 0.7),
            "lc_resp_valid": 0,
            "xr_grant": int(rng.random() < 0.8),
            "xr_data": xr,
        }
        if nxt < len(cmds) and rng.random() < 0.8:
            c = cmds[nxt]
            inputs.update(
                cmd_valid=1,
                ppn0=c["ppn0"],
                ppn1=c["ppn1"],
                page_offset=c["offset"],
                last_elem=c["nbytes"] - 1,
                is_store=c["store"],
                vd_vs3=c["vd"],
                vmt_idx=nxt % 4,
                free_vmt_on_done=spans[nxt],
                seg0=c["seg0"],
                seg1=c["seg1"],
            )
        else:
            inputs["cmd_valid"] = 0
        due = [p for p in pending if p["due"] <= cycle]
        if due and rng.random() < 0.6:
            pick = rng.choice(due)
            pending.remove(pick)
            inputs.update(
                lc_resp_valid=1, lc_resp_id=pick["id"], lc_resp_data=pick["data"]
            )
        put(dut, **inputs)
        await Timer(1, unit="ns")
        # Sample before the edge: acceptance, the request, the VRF ports.
        if inputs["cmd_valid"] and int(dut.o_ready.value):
            if live:
                stats["overlapped"] += 1
                if any(cmds[i]["store"] for i in live.values()):
                    stats["posted"] += 1
            assert len(live) < 2, "a third command entered the unit"
            if not spans[nxt]:
                assert not live, "a serial command started beside another"
            live[nxt % 4] = nxt
            nxt += 1
        if len(live) == 2:
            stats["two_live"] += 1
        # A live store whose source registers are already free for writers.
        if int(dut.o_store_busy.value) and int(dut.o_store_mask.value) == 0:
            stats["store_released"] += 1
        if int(dut.o_lc_req_valid.value) and inputs["lc_req_ready"]:
            rid = int(dut.o_lc_req_id.value)
            addr = int(dut.o_lc_req_addr.value)
            assert all(p["id"] != rid for p in pending), "identity reused"
            if int(dut.o_lc_req_write.value):
                data = int(dut.o_lc_req_data.value)
                mask = int(dut.o_lc_req_mask.value)
                for b in range(32):
                    if mask >> b & 1:
                        mem[addr + b] = (data >> (8 * b)) & 255
                payload = 0
            else:
                payload = int.from_bytes(
                    bytes(mem.get(addr + b, 0) for b in range(32)), "little"
                )
            delay = rng.choice([1, 3, 8, 17, 30])
            pending.append({"id": rid, "data": payload, "due": cycle + delay})
        # A read takes the register as it was before this edge's write.
        xr = (
            int.from_bytes(regs[int(dut.o_xr_addr.value)], "little")
            if int(dut.o_xr_en.value)
            else 0
        )
        if int(dut.o_xw_en.value):
            addr = int(dut.o_xw_addr.value)
            be = int(dut.o_xw_be.value)
            data = int(dut.o_xw_data.value)
            for b in range(regbytes):
                if be >> b & 1:
                    regs[addr][b] = (data >> (8 * b)) & 255
        if int(dut.o_done.value):
            idx = int(dut.o_vmt_done_idx.value)
            assert idx in live, "completion of a command that is not live"
            assert int(dut.o_vmt_done_valid.value) == spans[live.pop(idx)]
        await edge(dut)
        if nxt == len(cmds) and not live and not pending and int(dut.o_idle.value):
            break
    else:
        raise AssertionError(f"program did not drain: {nxt}/{len(cmds)}, live {live}")
    assert regs == want_regs, "register contents differ from in-order execution"
    for addr, value in want_mem.items():
        assert mem[addr] == value, f"memory byte {addr:#x} differs"
    return stats


@cocotb.test()
async def test_two_contexts_against_in_order_execution(dut: Any) -> None:
    """Random programs on shared registers and sectors match in-order execution."""
    vlen = len(dut.i_active_mask)
    regbytes = vlen // 8
    ppnbits = len(dut.i_seg0) - 15
    rng = random.Random(0xC7 + vlen)
    totals = {"overlapped": 0, "posted": 0, "two_live": 0, "store_released": 0}
    for _ in range(24):
        cmds = []
        spans = []
        for _ in range(rng.randrange(4, 9)):
            nregs = rng.choice([1, 2])
            vd = rng.choice([8, 10, 12, 14])
            offset = rng.choice([0, 8, 32, 96, 4096 - regbytes, 4096 - 40])
            cmds.append(
                command(
                    regbytes,
                    ppnbits,
                    rng.randrange(2),
                    vd,
                    nregs,
                    offset,
                    rng.randrange(2),
                )
            )
            spans.append(int(rng.random() < 0.85))
        stats = await run_program(dut, rng, cmds, spans)
        for k, v in stats.items():
            totals[k] += v
    cocotb.log.info("context overlap %s", totals)
    assert totals["overlapped"] > 0 and totals["two_live"] > 0, totals
    assert totals["store_released"] > 0 and totals["posted"] > 0, totals


@cocotb.test()
async def test_checked_sector_loads(dut: Any) -> None:
    """One checked sector gathers words, reports errors and drains cancellation."""
    vlen = len(dut.i_active_mask)
    rb = vlen // 8
    ppnbits = len(dut.i_seg0) - 15
    for stride2 in (0, 1):
        for case in range(64):
            eew = 2 if stride2 else case % 4
            step = 8 if stride2 else 1 << eew
            offset = ((case // 4) * (1 << eew)) % 32
            count = (31 - offset) // step + 1
            first = (case % 7) * 2
            last = first + count - 1
            active = sum(
                1 << e
                for e in range(first, last + 1)
                if e == first or case % 3 == 0 or e % 3 != 1
            )
            error = case % 8 == 6
            cancel_at = {1: 1, 2: 5, 3: 14, 4: 21}.get(case % 8)
            regs = [bytearray([0xA5] * rb) for _ in range(32)]
            want = [bytearray(r) for r in regs]
            wanted_bytes = set()
            data = bytes((b * 13 + 7) & 255 for b in range(32))
            for e in range(first, last + 1):
                if (active >> e) & 1:
                    for b in range(1 << eew):
                        vb = (e << eew) + b
                        wanted_bytes.add((8 + vb // rb, vb % rb))
                        want[8 + vb // rb][vb % rb] = data[
                            offset + (e - first) * step + b
                        ]
            seg = (1 << (ppnbits + 14)) | (0x83000 << 14)
            put(
                dut,
                clk=0,
                rst=1,
                fatal_stop=0,
                cmd_valid=0,
                ppn0=0x83000,
                ppn1=0x83100,
                page_offset=offset,
                first_elem=first,
                last_elem=last,
                eew_log2=eew,
                run_sector=1,
                stride2=stride2,
                cancel_run=0,
                row_stride=0,
                row_count=1,
                active_mask=active,
                is_store=0,
                vd_vs3=8,
                vmt_idx=2,
                free_vmt_on_done=0,
                seg0=seg,
                seg1=0,
                xr_data=0,
                lc_req_ready=0,
                lc_resp_valid=0,
                lc_resp_id=2,
                lc_resp_data=0,
                lc_resp_error=0,
            )
            await edge(dut)
            await edge(dut)
            put(dut, rst=0, cmd_valid=1)
            await edge(dut)
            put(dut, cmd_valid=0)
            pending = None
            issued = 0
            writes = 0
            done = 0
            done_at = None
            for cycle in range(100):
                cancelled = cancel_at is not None and cycle >= cancel_at
                put(
                    dut,
                    cancel_run=int(cycle == cancel_at),
                    lc_req_ready=int(cycle >= 10),
                    lc_resp_valid=0,
                    lc_resp_error=0,
                )
                if pending is not None and cycle == pending[0]:
                    put(
                        dut,
                        lc_resp_valid=1,
                        lc_resp_id=pending[1],
                        lc_resp_data=int.from_bytes(data, "little"),
                        lc_resp_error=int(error),
                    )
                    pending = None
                await Timer(1, unit="ns")
                if int(dut.o_lc_req_valid.value) and int(dut.i_lc_req_ready.value):
                    assert not cancelled and issued == 0
                    assert int(dut.o_lc_req_addr.value) == 0x83000000
                    assert not int(dut.o_lc_req_write.value)
                    pending = (cycle + 8, int(dut.o_lc_req_id.value))
                    issued += 1
                if int(dut.o_xw_en.value):
                    assert not cancelled and not error
                    writes += 1
                    addr = int(dut.o_xw_addr.value)
                    beat = int(dut.o_xw_data.value).to_bytes(rb, "little")
                    be = int(dut.o_xw_be.value)
                    for b in range(rb):
                        if (be >> b) & 1:
                            assert (addr, b) in wanted_bytes
                            wanted_bytes.remove((addr, b))
                            regs[addr][b] = beat[b]
                assert not int(dut.o_fatal.value)
                assert not int(dut.o_vmt_done_valid.value)
                if int(dut.o_done.value):
                    done += 1
                    done_at = cycle
                    assert int(dut.o_run_error.value) == (error and not cancelled)
                if done_at is not None and cycle >= done_at + 5:
                    assert done == 1 and int(dut.o_idle.value)
                    if cancel_at is None:
                        assert issued == 1
                        assert regs == (
                            [bytearray([0xA5] * rb) for _ in range(32)]
                            if error
                            else want
                        )
                        assert error or writes > 0
                    break
                await edge(dut)
            else:
                raise AssertionError(f"sector did not drain: {stride2=} {case=}")


@cocotb.test()
async def test_response_class_handoff(dut: Any) -> None:
    """A waiting command cannot change the outstanding response's error class."""
    # Alternate retired spans and checked loads without resetting. The final
    # ordinary response faults while another checked command waits to enter.
    commands = [(0, 0), (1, 0), (0, 0), (1, 1), (0, 1), (1, 0)]
    ppnbits = len(dut.i_seg0) - 15
    put(
        dut,
        clk=0,
        rst=1,
        fatal_stop=0,
        cmd_valid=0,
        ppn0=0x83000,
        ppn1=0x83100,
        page_offset=0,
        first_elem=0,
        last_elem=3,
        eew_log2=0,
        row_stride=0,
        row_count=1,
        active_mask=15,
        is_store=0,
        vd_vs3=8,
        vmt_idx=2,
        free_vmt_on_done=1,
        seg0=(1 << (ppnbits + 14)) | (0x83000 << 14),
        seg1=0,
        xr_data=0,
        lc_req_ready=1,
        lc_resp_valid=0,
        lc_resp_id=2,
        lc_resp_data=int.from_bytes(bytes(range(32)), "little"),
        lc_resp_error=0,
    )
    await edge(dut)
    await edge(dut)
    put(dut, rst=0)
    accepted = issued = completed = releases = writes = 0
    pending = None
    held_classes: set[int] = set()
    for cycle in range(200):
        checked, _ = commands[accepted]
        put(
            dut,
            cmd_valid=1,
            run_sector=checked,
            free_vmt_on_done=1 - checked,
            lc_resp_valid=0,
            lc_resp_error=0,
        )
        if pending is not None and cycle == pending[0]:
            _, rid, index = pending
            put(dut, lc_resp_valid=1, lc_resp_id=rid, lc_resp_error=commands[index][1])
            pending = None
        await Timer(1, unit="ns")
        if int(dut.o_fatal.value):
            assert (accepted, issued, completed, releases, writes) == (5, 5, 4, 2, 3)
            assert held_classes == {0, 1}
            assert int(dut.o_fatal_addr.value) == 0x83000000
            assert not int(dut.o_xw_en.value)
            assert not int(dut.o_done.value)
            assert not int(dut.o_vmt_done_valid.value)
            break
        if pending is not None:
            held_classes.add(checked)
            assert not int(dut.o_ready.value)
        if int(dut.o_ready.value):
            accepted += 1
        if int(dut.o_lc_req_valid.value):
            assert pending is None and issued < accepted
            assert int(dut.o_lc_req_addr.value) == 0x83000000
            pending = (cycle + 9, int(dut.o_lc_req_id.value), issued)
            issued += 1
        if int(dut.o_xw_en.value):
            assert int(dut.o_xw_addr.value) == 8
            assert int(dut.o_xw_be.value) == 15
            assert int(dut.o_xw_data.value) & 0xFFFFFFFF == 0x03020100
            writes += 1
        if int(dut.o_done.value):
            checked_done, error = commands[completed]
            assert int(dut.o_run_error.value) == error
            assert int(dut.o_vmt_done_valid.value) == 1 - checked_done
            releases += int(dut.o_vmt_done_valid.value)
            completed += 1
        await edge(dut)
    else:
        raise AssertionError(
            "alternating response classes did not reach the final fault"
        )
