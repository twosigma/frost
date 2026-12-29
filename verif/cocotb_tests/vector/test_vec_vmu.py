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
from cocotb_tests.boundary import Bins
from cocotb_tests.vector.memory_service import Command, Service
from cocotb_tests.vector.vector_options import vector_option
import pytest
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
            "run_sector",
            "wb_hold",
            "vmu_run_error",
            "vmu_run_error_upper",
            "stride2",
            "cancel_run",
            "prepare_enable",
            "older_vec_store_busy",
            "vcfg_commit_valid",
            "vl_trim_pending",
            "flush_en",
        ):
            if name not in values and hasattr(dut, "i_" + name):
                getattr(dut, "i_" + name).value = 0
    for name, value in values.items():
        getattr(dut, "i_" + name).value = value


@cocotb.test()
async def test_sectors_and_writeback(dut: Any) -> None:
    """Check active bytes, stalled preparation, and isolated runs at every offset."""
    rng = random.Random(0x4C)
    vlen = len(dut.i_active_mask)
    regbytes = vlen // 8
    ppnbits = len(dut.i_seg0) - 15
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
                    "l_last_q",
                    "l_vrf_base_q",
                    "l_abs_base_q",
                    "l_reg_lo_q",
                    "l_reg_hi_q",
                    "l_pa_q",
                    "l_byte_mask_q",
                    "l_empty_q",
                )
            )
            if previous_prep is not None:
                assert prep == previous_prep, (
                    "stage L preparation changed while its slot was full"
                )
            l_stalled = bool(int(dut.l_valid_q.value)) and not bool(
                int(dut.l_adv.value)
            )
            full = int(dut.buf_valid_q.value) >> int(dut.alloc_ptr_q.value) & 1
            previous_prep = prep if l_stalled and full else None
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

    # In an indexed m8 transfer the head can dispatch just the final
    # element in v31 while all earlier mask bits remain set. Both ends
    # of that one-element descriptor must constrain the enabled bytes.
    # Cross every sector offset with each EEW. Split elements continue
    # on a noncontiguous frame, including the one-byte fragments.
    for eew in range(4):
        size = 1 << eew
        vl = vlen // size
        for offset in range(32):
            cmds = []
            for store in (0, 1):
                cmd = command(size, ppnbits, store, 24, 1, 4064 + offset, store)
                cmd.update(eew=eew, first=vl - 1, active=(1 << vl) - 1, run=1)
                cmds.append(cmd)
            try:
                await run_program(dut, rng, cmds, [0, 0])
            except AssertionError as error:
                raise AssertionError(
                    f"checked e{size * 8} element {vl - 1} at offset {offset}"
                ) from error

    if vlen >= 256:
        assert stalled_slots > 0
    assert reordered > 0
    cocotb.log.info(
        "slot-stall cycles=%d reordered replies=%d", stalled_slots, reordered
    )


@cocotb.test()
@cocotb.parametrize(retired=[False, True])
async def test_response_error_is_fatal(dut: Any, retired: bool) -> None:
    """A retired span or first-page partial command stops on a failed response."""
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
        free_vmt_on_done=int(retired),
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
    unit_bytes: int,
    ppnbits: int,
    store: int,
    vd: int,
    count: int,
    offset: int,
    page: int,
) -> dict[str, int]:
    """Describe a span in register or element units and its VMT segments."""
    nbytes = count * unit_bytes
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


def stride8_load(
    ppnbits: int, vd: int, count: int, offset: int, page: int
) -> dict[str, int]:
    """Describe a retired load of count words, eight bytes apart, inside one page."""
    last = offset + 8 * (count - 1) + 3
    assert offset % 4 == 0 and last < 4096
    return {
        "store": 0,
        "vd": vd,
        "nbytes": 4 * count,
        "eew": 2,
        "stride8": 1,
        "offset": offset,
        "ppn0": 0x83000 + page,
        "ppn1": 0x83100 + page,
        "seg0": seg_bits(ppnbits, 0x83000 + page, offset >> 5, last >> 5),
        "seg1": 0,
    }


def signed16(value: int) -> int:
    """Read a 16-bit two's-complement signal value."""
    return value - (1 << 16) if value >> 15 else value


def pa_of(cmd: dict[str, int], b: int) -> int:
    """Return the physical address of command byte b."""
    linear = cmd["offset"] + (b // 4 * 8 + b % 4 if cmd.get("stride8") else b)
    page = cmd["ppn1"] if linear >= 4096 else cmd["ppn0"]
    return (page << 12) | (linear & 4095)


# Command generations in split_context_boundaries, in program order.
PREFIX, OLDER, YOUNGER, OVERWRITE, RELOAD = range(5)


async def run_program(
    dut: Any,
    rng: random.Random,
    cmds: list[dict[str, int]],
    spans: list[int],
    *,
    split: tuple[Bins, tuple] | None = None,
    first_latency: int | None = None,
) -> dict[str, int]:
    """Run commands through the unit against an in-order byte model."""
    vlen = len(dut.i_active_mask)
    regbytes = vlen // 8
    regs = [bytearray(rng.randbytes(regbytes)) for _ in range(32)]
    mem: dict[int, int] = {}
    for c in cmds:
        for b in range(c["nbytes"]):
            mem.setdefault(pa_of(c, b), rng.randrange(256))
    if split:
        # Distinct generations for the two overlapping loads and the store.
        # Store bytes come from an independent register group.
        store = cmds[OVERWRITE]
        for b in range(store["nbytes"]):
            vb = b + (store["first"] << store["eew"])
            regs[store["vd"] + vb // regbytes][vb % regbytes] = (
                mem[pa_of(store, b)] ^ 0x55
            )
    # The architectural result: every command in order.
    want_regs = [bytearray(r) for r in regs]
    want_mem = dict(mem)
    service = Service(regbytes)
    commands = []
    for gen, c in enumerate(cmds):
        cmd = Command(gen, bool(c["store"]), bool(spans[gen]))
        commands.append(cmd)
        if split and gen == YOUNGER:
            # An external writer flips the span between the two snapshots.
            for sector, lanes in commands[OLDER].sectors.items():
                for lane in lanes:
                    want_mem[sector + lane] ^= 0xFF
        eew = c.get("eew", 0)
        for b in range(c["nbytes"]):
            vb = (c.get("first", 0) << eew) + b
            if not (c.get("active", -1) >> (vb >> eew)) & 1:
                continue
            reg, off = c["vd"] + vb // regbytes, vb % regbytes
            if c["store"]:
                want_mem[pa_of(c, b)] = want_regs[reg][off]
            else:
                want_regs[reg][off] = want_mem[pa_of(c, b)]
            cmd.add(pa_of(c, b), reg * regbytes + off, want_regs[reg][off])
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
    stats = {
        "overlapped": 0,
        "posted": 0,
        "two_live": 0,
        "three_live": 0,
        "store_released": 0,
        "forwarded": 0,
        "loads_share": 0,
        "byte_range": 0,
        "stream_reads": 0,
        "three_reg_handoffs": 0,
        "b2b_reads": 0,
        "all_stages_busy": 0,
        "negative_window": 0,
    }
    pending: list[dict[str, int]] = []
    nxt = 0
    live: dict[int, int] = {}  # vmt index -> command index
    cur_vmt: int | None = None
    xr = 0
    drained = False
    first_accept: int | None = None
    write_due: int | None = None
    overlapping: set[int] = set()
    blocked: set[int] = set()
    # With EARLY_LOAD the caller may hold back a retired load's register
    # writes: context -> the load and the cycle that ends its hold.
    early = vector_option(dut, "EARLY_LOAD")
    held: dict[int, tuple[Command, int]] = {}
    for cycle in range(20000):
        inputs: dict[str, int] = {
            "lc_req_ready": int(rng.random() < 0.7),
            "lc_resp_valid": 0,
            "xr_grant": int(rng.random() < 0.8),
            "xr_data": xr,
            "wb_hold": sum((cycle < end) << ctx for ctx, (_, end) in held.items()),
        }
        if nxt < len(cmds) and rng.random() < 0.8:
            if cur_vmt is None:
                cur_vmt = next(i for i in range(4) if i not in live)
            c = cmds[nxt]
            inputs.update(
                cmd_valid=1,
                ppn0=c["ppn0"],
                ppn1=c["ppn1"],
                page_offset=c["offset"],
                first_elem=c.get("first", 0),
                last_elem=c.get("first", 0) + (c["nbytes"] >> c.get("eew", 0)) - 1,
                eew_log2=c.get("eew", 0),
                stride2=c.get("stride8", 0),
                run_sector=c.get("run", 0),
                active_mask=c.get("active", (1 << vlen) - 1),
                is_store=c["store"],
                vd_vs3=c["vd"],
                vmt_idx=cur_vmt,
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
        # A completing command can coincide with a new admission. Its
        # service belongs to earlier edges, including the final VRF write.
        done = bool(dut.o_done.value)
        free = bool(dut.o_vmt_done_valid.value)
        assert not free or done
        if done:
            idx = int(dut.o_vmt_done_idx.value)
            assert idx in live and free == bool(spans[live[idx]])
            assert service.done(idx, free) is commands[live.pop(idx)]
        if split and inputs["cmd_valid"] and nxt in (OVERWRITE, RELOAD):
            # A store cannot meet either live load, nor a reload a live store.
            conflicts = (OLDER, YOUNGER) if nxt == OVERWRITE else (OVERWRITE,)
            if any(
                owner.generation in conflicts
                for owner, _ in service.outstanding.values()
            ):
                assert not dut.o_ready.value
                blocked.add(nxt)
        if inputs["cmd_valid"] and int(dut.o_ready.value):
            c = cmds[nxt]
            if nxt == 0 and first_latency is not None:
                first_accept = cycle
            if live:
                stats["overlapped"] += 1
                if any(cmds[i]["store"] for i in live.values()):
                    stats["posted"] += 1

            # A store that starts while an older load of its registers is
            # still live gathers them as that load writes them.
            def group(k: dict[str, int]) -> set[int]:
                return set(range(k["vd"], k["vd"] + (k["nbytes"] - 1) // regbytes + 1))

            if c["store"] and any(
                not cmds[i]["store"] and group(cmds[i]) & group(c)
                for i in live.values()
            ):
                stats["forwarded"] += 1
            # Two contexts and the posted-store record.
            assert len(live) < 3, "a fourth command entered the unit"
            if not spans[nxt]:
                assert not live, "a serial command started beside another"
            assert cur_vmt is not None and cur_vmt not in live
            service.start(commands[nxt], cur_vmt, early=early)
            stats["loads_share"] += bool(commands[nxt].after)
            if early and spans[nxt] and not c["store"] and rng.random() < 0.4:
                end = cycle + rng.choice([2, 9, 40])
                held[int(dut.o_accept_ctx.value)] = commands[nxt], end
            if split:
                split[0].accept((*split[1], nxt))
            live[cur_vmt] = nxt
            cur_vmt = None
            nxt += 1
        if len(live) >= 2:
            stats["two_live"] += 1
        if len(live) == 3:
            stats["three_live"] += 1
        # A live store whose source registers are already free for writers.
        if int(dut.o_store_busy.value) and int(dut.o_store_mask.value) == 0:
            stats["store_released"] += 1
        if first_accept is not None and int(dut.o_lc_req_valid.value):
            assert cycle - first_accept == first_latency, cmds[0]
            first_accept = None
        req = service.offer(dut, bool(inputs["lc_req_ready"]), cycle)
        if inputs["lc_resp_valid"]:
            service.response(inputs["lc_resp_id"], inputs["lc_resp_data"], cycle)
            if first_latency == 2:
                # This isolated load has exactly one reply. A held result
                # starts alignment when the older reader lets go.
                release = max((end for _, end in held.values()), default=0)
                write_due = max(cycle, release) + 2
                assert bool(dut.o_pmu_wait.value) == (cycle < release)
        if write_due is not None:
            assert bool(dut.o_xw_en.value) == (cycle == write_due), (cycle, write_due)
            if cycle == write_due:
                write_due = None
        if req is not None:
            rid, addr, write, data, mask = req
            assert all(p["id"] != rid for p in pending), "identity reused"
            if write:
                for b in range(32):
                    if mask >> b & 1:
                        mem[addr + b] = (data >> (8 * b)) & 255
                payload = 0
            else:
                payload = int.from_bytes(
                    bytes(mem.get(addr + b, 0) for b in range(32)), "little"
                )
            delay = rng.choice([1, 3, 8, 17, 30])
            if split:
                owner, _ = service.outstanding[rid]
                if owner.generation == OLDER:
                    # The line client took a snapshot. Change the live bytes
                    # now, while the older reply is still held by the peer.
                    for lane in owner.sectors[addr]:
                        mem[addr + lane] ^= 0xFF
                    delay = 80
                elif owner.generation == YOUNGER:
                    assert (commands[OLDER], addr) in service.outstanding.values()
                    overlapping.add(addr)
                    delay = 2
                elif owner.generation == OVERWRITE:
                    delay = 40
            pending.append({"id": rid, "data": payload, "due": cycle + delay})
        # Stage occupancy and streaming stats.
        if int(dut.l_stream_rd_fire.value):
            stats["stream_reads"] += 1
        if (
            int(dut.l_handoff.value)
            and ((int(dut.l_reg_hi_q.value) - int(dut.l_reg_lo_q.value)) & 7) == 2
        ):
            stats["three_reg_handoffs"] += 1
        if int(dut.g_rd_fire.value) and int(dut.g_cap_valid_q.value):
            stats["b2b_reads"] += 1
        if (
            int(dut.a_valid_q.value)
            and int(dut.m_valid_q.value)
            and int(dut.l_valid_q.value)
            and int(dut.g_valid_q.value)
        ):
            stats["all_stages_busy"] += 1
        # A store read of a register that a valid load identity still has to
        # write, in bytes outside the store sector's window.
        if int(dut.o_xr_en.value):
            rd = int(dut.o_xr_addr.value)
            meet_bits = (
                int(dut.g_meet_q.value)
                if int(dut.g_rd_valid_q.value)
                else int(dut.l_meet_q.value)
            )
            for sl in range(6):
                if (
                    int(dut.buf_valid_q.value) >> sl & 1
                    and not int(dut.buf_store_q.value) >> sl & 1
                    and int(dut.buf_abs_lo_q[sl].value)
                    <= rd
                    <= int(dut.buf_abs_hi_q[sl].value)
                    and not meet_bits >> sl & 1
                ):
                    stats["byte_range"] += 1
                    break
        # A store read decided against a window that starts below v0's first
        # byte: vd = 0 with a page offset that is not a multiple of 32.
        if (
            int(dut.m_adv.value)
            and int(dut.is_store_q.value)
            and signed16(int(dut.m_abs_base_q.value)) < 0
        ):
            stats["negative_window"] += 1
        if int(dut.o_xr_en.value):
            loads_below = any(
                int(dut.buf_valid_q.value) >> sl & 1
                and not int(dut.buf_store_q.value) >> sl & 1
                and signed16(int(dut.buf_abs_base_q[sl].value)) < 0
                for sl in range(6)
            )
            store_stream_below = (
                int(dut.l_stream_rd_fire.value)
                and signed16(int(dut.l_abs_base_q.value)) < 0
            )
            if store_stream_below or loads_below:
                stats["negative_window"] += 1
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
            writer = service.writeback(addr, be, data)
            assert all(writer is not cmd or cycle >= end for cmd, end in held.values())
            for b in range(regbytes):
                if be >> b & 1:
                    regs[addr][b] = (data >> (8 * b)) & 255
        await edge(dut)
        if drained:
            # Check an extra edge with no command, request, reply or owner.
            assert int(dut.o_idle.value)
            break
        drained = (
            nxt == len(cmds) and not live and not pending and bool(dut.o_idle.value)
        )
    else:
        raise AssertionError(f"program did not drain: {nxt}/{len(cmds)}, live {live}")
    service.drain(commands)
    assert mem.keys() == want_mem.keys()
    assert regs == want_regs, "register contents differ from in-order execution"
    for addr, value in want_mem.items():
        assert mem[addr] == value, f"memory byte {addr:#x} differs"
    if split:
        assert overlapping == commands[OLDER].sectors.keys()
        assert blocked == {OVERWRITE, RELOAD}, blocked
        for sector in overlapping:
            assert (
                commands[YOUNGER].returned[sector] != commands[OLDER].returned[sector]
            )
        for cmd in commands:
            split[0].check(
                (*split[1], cmd.generation), len(cmd.returned), len(cmd.sectors)
            )
    return stats


@cocotb.test()
async def test_short_load_first_request(dut: Any) -> None:
    """Time the first offer and writeback, and check every enabled byte."""
    rng = random.Random(0x16_20)
    ppnbits = len(dut.i_seg0) - 15
    for eew in range(4):
        for offset, size in ((0, 16), (4080, 16), (4064, 32)):
            # The high half of a sector can map below the start of v0.
            # Disable element zero and leave elements beyond the end live.
            load = command(1, ppnbits, 0, 0, size, offset, 0)
            load.update(eew=eew, active=(1 << len(dut.i_active_mask)) - 2)
            await run_program(dut, rng, [load], [1], first_latency=2)
    # A short tail, a sector crossing, a restart and a page crossing
    # still use the general address and byte selection stages.
    for offset, size, first in ((0, 15, 0), (16, 32, 0), (0, 15, 1), (4088, 16, 0)):
        load = command(1, ppnbits, 0, 8, size, offset, 0)
        load.update(eew=0, first=first)
        await run_program(dut, rng, [load], [1], first_latency=4)


@cocotb.test()
async def test_two_contexts_against_in_order_execution(dut: Any) -> None:
    """Random programs on shared registers and sectors match in-order execution."""
    vlen = len(dut.i_active_mask)
    regbytes = vlen // 8
    ppnbits = len(dut.i_seg0) - 15
    # Overwrite a partial sector and cross a page with a short first
    # fragment. A final-image check alone can miss a bad first store.
    directed = [
        command(regbytes, ppnbits, 1, vd, 1, offset, 0)
        for vd, offset in ((8, 8), (10, 4093), (12, 8))
    ]
    await run_program(dut, random.Random(vlen), directed, [1] * len(directed))
    rng = random.Random(0xC7 + vlen)
    totals = {
        "overlapped": 0,
        "posted": 0,
        "two_live": 0,
        "three_live": 0,
        "store_released": 0,
        "forwarded": 0,
        "loads_share": 0,
        "byte_range": 0,
        "stream_reads": 0,
        "three_reg_handoffs": 0,
        "b2b_reads": 0,
        "all_stages_busy": 0,
        "negative_window": 0,
    }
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
    assert totals["forwarded"] > 0 and totals["three_live"] > 0, totals
    # Two live loads share registers only where the younger one can wait.
    assert bool(totals["loads_share"]) == vector_option(dut, "EARLY_LOAD"), totals


class DirectedLoads:
    """Step commands one clock at a time against an in-order byte model."""

    def __init__(self, dut: Any, rng: random.Random) -> None:
        """Start with random registers and an empty memory image."""
        self.dut = dut
        self.rng = rng
        self.regbytes = len(dut.i_active_mask) // 8
        self.early = vector_option(dut, "EARLY_LOAD")
        self.regs = [bytearray(rng.randbytes(self.regbytes)) for _ in range(32)]
        self.want_regs = [bytearray(r) for r in self.regs]
        self.mem: dict[int, int] = {}
        self.want_mem: dict[int, int] = {}
        self.service = Service(self.regbytes)
        self.descs: list[dict[str, int]] = []
        self.commands: list[Command] = []
        self.log: list[tuple[str, int]] = []
        self.context: dict[int, int] = {}
        self.live_vmt: dict[int, int] = {}
        self.offered_vmt: dict[int, int] = {}
        self.xr = 0
        self.cycle = 0

    def add(self, desc: dict[str, int]) -> int:
        """Append the next command in program order and apply it to the model."""
        gen = len(self.commands)
        cmd = Command(gen, bool(desc["store"]), True)
        for b in range(desc["nbytes"]):
            pa = pa_of(desc, b)
            if pa not in self.mem:
                self.mem[pa] = self.want_mem[pa] = self.rng.randrange(256)
            reg, off = desc["vd"] + b // self.regbytes, b % self.regbytes
            if desc["store"]:
                self.want_mem[pa] = self.want_regs[reg][off]
            else:
                self.want_regs[reg][off] = self.want_mem[pa]
            cmd.add(pa, reg * self.regbytes + off, self.want_regs[reg][off])
        self.descs.append(desc)
        self.commands.append(cmd)
        return gen

    async def reset(self) -> None:
        """Reset with no command, response or backpressure."""
        put(
            self.dut,
            clk=0,
            rst=1,
            fatal_stop=0,
            cmd_valid=0,
            row_stride=0,
            row_count=1,
            first_elem=0,
            active_mask=(1 << (8 * self.regbytes)) - 1,
            xr_data=0,
            lc_req_ready=1,
            lc_resp_valid=0,
            lc_resp_id=2,
            lc_resp_data=0,
            lc_resp_error=0,
        )
        await edge(self.dut)
        await edge(self.dut)
        put(self.dut, rst=0)

    async def step(self, present: int | None = None, answer: int | None = None) -> bool:
        """Offer one command, answer one request of another, and clock once.

        Returns whether the offered command was accepted.
        """
        dut = self.dut
        inputs = {
            "cmd_valid": 0,
            "lc_req_ready": 1,
            "lc_resp_valid": 0,
            "xr_grant": 1,
            "xr_data": self.xr,
        }
        if present is not None:
            desc = self.descs[present]
            if present not in self.offered_vmt:
                self.offered_vmt[present] = next(
                    i for i in range(4) if i not in self.live_vmt
                )
            inputs.update(
                cmd_valid=1,
                ppn0=desc["ppn0"],
                ppn1=desc["ppn1"],
                page_offset=desc["offset"],
                last_elem=(desc["nbytes"] >> desc["eew"]) - 1,
                eew_log2=desc["eew"],
                stride2=desc.get("stride8", 0),
                is_store=desc["store"],
                vd_vs3=desc["vd"],
                vmt_idx=self.offered_vmt[present],
                free_vmt_on_done=1,
                seg0=desc["seg0"],
                seg1=desc["seg1"],
            )
        reply = None
        if answer is not None:
            reply = next(
                (
                    rid
                    for rid, (owner, _) in self.service.outstanding.items()
                    if owner is self.commands[answer]
                ),
                None,
            )
        if reply is not None:
            addr = self.service.outstanding[reply][1]
            data = int.from_bytes(
                bytes(self.mem.get(addr + b, 0) for b in range(32)), "little"
            )
            inputs.update(lc_resp_valid=1, lc_resp_id=reply, lc_resp_data=data)
        put(dut, **inputs)
        await Timer(1, unit="ns")
        if int(dut.o_done.value):
            gen = self.live_vmt.pop(int(dut.o_vmt_done_idx.value))
            assert (
                self.service.done(
                    int(dut.o_vmt_done_idx.value), bool(dut.o_vmt_done_valid.value)
                )
                is (self.commands[gen])
            )
            self.log.append(("done", gen))
        accepted = present is not None and bool(int(dut.o_ready.value))
        if present is not None and accepted:
            vmt = self.offered_vmt.pop(present)
            self.service.start(self.commands[present], vmt, early=self.early)
            self.live_vmt[vmt] = present
            self.context[present] = int(dut.o_accept_ctx.value)
        req = self.service.offer(dut, True, self.cycle)
        if reply is not None:
            self.service.response(reply, data, self.cycle)
        if req is not None and req[2]:
            _, addr, _, wdata, mask = req
            for b in range(32):
                if mask >> b & 1:
                    self.mem[addr + b] = (wdata >> (8 * b)) & 255
        # A read takes the register as it was before this edge's write.
        self.xr = (
            int.from_bytes(self.regs[int(dut.o_xr_addr.value)], "little")
            if int(dut.o_xr_en.value)
            else 0
        )
        if int(dut.o_xw_en.value):
            reg, be, wdata = (
                int(getattr(dut, "o_xw_" + n).value) for n in ("addr", "be", "data")
            )
            writer = self.service.writeback(reg, be, wdata)
            self.log.append(("write", writer.generation))
            for b in range(self.regbytes):
                if be >> b & 1:
                    self.regs[reg][b] = (wdata >> (8 * b)) & 255
        await edge(dut)
        self.cycle += 1
        return accepted

    async def accept(self, gen: int) -> None:
        """Offer command gen until the unit takes it."""
        for _ in range(100):
            if await self.step(present=gen):
                return
        raise AssertionError(f"command {gen} was not accepted")

    async def serve(self, gen: int, gap: int = 0) -> None:
        """Answer every request of command gen, with gap idle clocks between them."""
        cmd = self.commands[gen]
        for _ in range(400):
            if cmd.returned.keys() == cmd.sectors.keys():
                return
            await self.step(answer=gen)
            for _ in range(gap):
                await self.step()
        raise AssertionError(f"command {gen} was not served")

    async def finish(self, gen: int) -> None:
        """Clock until command gen has completed."""
        for _ in range(400):
            if self.commands[gen].finished:
                return
            await self.step()
        raise AssertionError(f"command {gen} did not complete")


@cocotb.test()
async def test_overlapping_loads_of_different_widths(dut: Any) -> None:
    """One- and two-register loads that overlap write in program order.

    The younger load is answered first. With EARLY_LOAD it enters beside the
    older one and writes no register, not even one that the older load does not
    use, until the older load has completed. Without it the unit takes the
    younger load only then. The two rounds trade widths, and each context serves
    once as the older and once as the younger load. A disjoint pair then shows
    that no wait carries over to later loads, and a store copies the registers
    to memory.
    """
    regbytes = len(dut.i_active_mask) // 8
    ppnbits = len(dut.i_seg0) - 15
    unit = DirectedLoads(dut, random.Random(0x5A1 + regbytes))
    await unit.reset()
    pages = iter(range(16))

    def add(vd: int, nregs: int, eew: int, store: int = 0) -> int:
        desc = command(regbytes, ppnbits, store, vd, nregs, 0, next(pages))
        desc["eew"] = eew
        return unit.add(desc)

    # One register (e8) of v9, and two registers (e32) over v8 and v9.
    narrow, wide = (9, 1, 0), (8, 2, 2)
    contexts = set()
    for older, younger, ahead in ((narrow, wide, None), (wide, narrow, (12, 1, 0))):
        # A third load ahead of the older one leaves context 0 to the younger.
        lead = None if ahead is None else add(*ahead)
        if lead is not None:
            await unit.accept(lead)
        old = add(*older)
        await unit.accept(old)
        if lead is not None:
            await unit.serve(lead)
            await unit.finish(lead)
        new = add(*younger)
        mark = len(unit.log)
        if unit.early:
            await unit.accept(new)
            contexts.add((unit.context[old], unit.context[new]))
            # The younger load has all of its data and writes nothing.
            await unit.serve(new)
            for _ in range(40):
                await unit.step()
            assert not [e for e in unit.log[mark:] if e[0] == "write"], unit.log[mark:]
            await unit.serve(old, gap=6)
        else:
            for _ in range(40):
                assert not await unit.step(present=new), "overlapping load entered"
            await unit.serve(old, gap=6)
            await unit.finish(old)
            await unit.accept(new)
            await unit.serve(new)
        await unit.finish(old)
        await unit.finish(new)
        tail = unit.log[mark:]
        assert tail.index(("done", old)) < tail.index(("write", new)), tail
        assert unit.regs == unit.want_regs
    assert not unit.early or contexts == {(0, 1), (1, 0)}, contexts

    # Disjoint registers: the younger load writes while the older one waits.
    first = add(12, 1, 0)
    second = add(14, 2, 2)
    await unit.accept(first)
    await unit.accept(second)
    mark = len(unit.log)
    await unit.serve(second)
    await unit.finish(second)
    assert ("write", first) not in unit.log[mark:]
    assert ("write", second) in unit.log[mark:]
    await unit.serve(first)
    await unit.finish(first)

    copy = add(8, 4, 0, store=1)
    await unit.accept(copy)
    await unit.serve(copy)
    await unit.finish(copy)
    for _ in range(50):
        if int(dut.o_idle.value):
            break
        await unit.step()
    assert int(dut.o_idle.value)
    unit.service.drain(unit.commands)
    assert unit.regs == unit.want_regs
    assert unit.mem == unit.want_mem


@cocotb.test()
async def test_load_replacement_beside_partial_write(dut: Any) -> None:
    """Reuse a context while the other load still owes its second sector."""
    ppnbits = len(dut.i_seg0) - 15
    fast = vector_option(dut, "FAST_TURN")
    stride = vector_option(dut, "STRIDE_SPAN")
    for slot in (0, 1):
        for vd in (29, 31, 30):
            unit = DirectedLoads(dut, random.Random(0xB50 + 32 * slot + vd))
            await unit.reset()
            # v31 takes the upper half of a sector. v30 starts with one
            # word in the last lane, then three words from the next sector.
            short = dict(command(4, ppnbits, 0, 31, 4, 16, 0), eew=2)
            split = (
                stride8_load(ppnbits, 30, 4, 28, 1)
                if stride
                else dict(command(4, ppnbits, 0, 30, 4, 28, 1), eew=2)
            )
            old = unit.add(split if slot else short)
            other = unit.add(short if slot else split)
            await unit.accept(old)
            await unit.accept(other)
            released, peer = (other, old) if slot else (old, other)
            assert unit.context[released] == slot
            for _ in range(40):
                partial = unit.commands[peer]
                if partial.written:
                    break
                await unit.step(answer=None if partial.returned else peer)
            assert len(partial.written) == 4 and len(partial.returned) == 1

            # Offer a short load before answering v31. Capture whether the
            # old VMT completion and the replacement use the very same edge.
            new = unit.add(dict(command(2, ppnbits, 0, vd, 8, 16, 2), eew=1))
            blocked = vd == 30 and not unit.early
            for cycle in range(64):
                was_done = unit.commands[released].finished
                release_peer = blocked and cycle >= 24
                answer = peer if release_peer else released
                if await unit.step(present=new, answer=answer):
                    assert unit.commands[released].finished
                    if blocked:
                        assert release_peer and len(partial.written) == 16
                    else:
                        assert unit.context[new] == slot
                        assert (not was_done) == (fast and (vd != 31 or unit.early))
                    break
            else:
                raise AssertionError((slot, vd, unit.log))

            await unit.serve(new)
            if vd == 30 and unit.early:
                for _ in range(12):
                    await unit.step()
                assert not unit.commands[new].written
            elif vd != 30:
                await unit.finish(new)
                assert len(partial.written) == 4
            await unit.serve(peer)
            await unit.finish(peer)
            await unit.finish(new)
            unit.service.drain(unit.commands)
            assert unit.regs == unit.want_regs


@cocotb.test()
async def test_stride_spans(dut: Any) -> None:
    """Stride-8 loads of many sectors match in-order execution beside other spans."""
    if not vector_option(dut, "STRIDE_SPAN"):
        pytest.skip("requires STRIDE_SPAN = 1")
    vlen = len(dut.i_active_mask)
    regbytes = vlen // 8
    ppnbits = len(dut.i_seg0) - 15
    rng = random.Random(0x5D8 + vlen)
    # Every word position in a sector, one word to a whole group of eight
    # registers, and a last word at the end of the page.
    longest = 2 * regbytes
    shapes = [(offset, n) for offset in range(0, 32, 4) for n in (1, 2, 5, longest)]
    shapes += [(4096 - 8 * n + 4, n) for n in (1, 4, longest)]
    for offset, count in shapes:
        await run_program(dut, rng, [stride8_load(ppnbits, 8, count, offset, 0)], [1])
    # Copies whose stores gather registers that a live stride-8 load has yet to
    # write, between contiguous spans on shared registers and sectors.
    forwarded = two_live = 0
    for _ in range(24):
        cmds = []
        for _ in range(rng.randrange(2, 5)):
            vd = rng.choice([8, 10, 12])
            words = rng.randrange(1, regbytes // 2 + 1)
            offset = rng.choice([0, 32, 96]) + 4 * rng.randrange(8)
            cmds.append(stride8_load(ppnbits, vd, words, offset, 0))
            offset = rng.choice([64, 256, 512]) + rng.randrange(32)
            cmds.append(command(regbytes, ppnbits, 1, vd, 2, offset, 1))
            if rng.random() < 0.3:
                store = rng.randrange(2)
                cmds.append(command(regbytes, ppnbits, store, vd, 2, 128, 0))
        stats = await run_program(dut, rng, cmds, [1] * len(cmds))
        forwarded += stats["forwarded"]
        two_live += stats["two_live"]
    cocotb.log.info("stride-8 spans: %d forwarded, %d shared", forwarded, two_live)
    assert forwarded > 0 and two_live > 0


@cocotb.test()
async def test_store_gathers_bytes_of_partly_written_register(dut: Any) -> None:
    """Copies whose load and store share sector windows within a register.

    A register spans two load sectors: two windows per register at VLEN 512,
    and a window that starts mid-register at VLEN 128 and 256. The store's
    windows line up with its load's or start up to 24 bytes before or after
    them. A store sector reads a register once every load sector with bytes
    in its window has written them, while another load sector of that
    register may still be outstanding, and the result matches in-order
    execution.
    """
    vlen = len(dut.i_active_mask)
    regbytes = vlen // 8
    ppnbits = len(dut.i_seg0) - 15
    rng = random.Random(0xB7E + vlen)
    totals = {
        "overlapped": 0,
        "posted": 0,
        "two_live": 0,
        "three_live": 0,
        "store_released": 0,
        "forwarded": 0,
        "loads_share": 0,
        "byte_range": 0,
        "stream_reads": 0,
        "three_reg_handoffs": 0,
        "b2b_reads": 0,
        "all_stages_busy": 0,
        "negative_window": 0,
    }
    for _ in range(24):
        cmds = []
        for _ in range(rng.randrange(2, 4)):
            within = rng.choice([0, 8, 16, 24] if vlen == 512 else [8, 16, 24])
            shift = (
                rng.choice([0, 0, within])
                if rng.random() < 0.5
                else rng.choice([8, 16, 24])
            )
            vd = rng.choice([8, 10, 12])
            cmds.append(
                command(regbytes, ppnbits, 0, vd, 2, rng.choice([0, 64]) + within, 0)
            )
            cmds.append(
                command(regbytes, ppnbits, 1, vd, 2, rng.choice([256, 512]) + shift, 1)
            )
        stats = await run_program(dut, rng, cmds, [1] * len(cmds))
        for k, v in stats.items():
            totals[k] += v
    cocotb.log.info("partly written registers %s", totals)
    assert totals["forwarded"] > 0 and totals["byte_range"] > 0, totals


@cocotb.test()
async def test_pipeline_streaming_and_directed_edges(dut: Any) -> None:
    """Directed checks for pipelined issue, streaming gather, and empty skips.

    Covers:
    1. Multi-sector store (8 sectors at VLEN 256/512, 4+4 sectors at VLEN 128)
       filling all six identities while streaming reads every cycle.
    2. Forwarded store whose hand-off into stage G meets an active forwarding
       wait on the next sector's first register.
    3. Masked store with an empty sector between active sectors and an empty
       final sector while stage G gathers an earlier sector.
    """
    vlen = len(dut.i_active_mask)
    regbytes = vlen // 8
    ppnbits = len(dut.i_seg0) - 15
    rng = random.Random(0x2A01 + vlen)

    # 1. Eight-sector store filling all 6 identities (at VLEN 128: two m8
    #    128-byte stores back-to-back; at VLEN 256/512: one 256-byte store).
    nregs_full = min(8, 256 // regbytes)
    n_cmds = 256 // (nregs_full * regbytes)
    regs = [bytearray(rng.randbytes(regbytes)) for _ in range(32)]
    mem: dict[int, int] = {}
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
        lc_req_ready=1,
        lc_resp_valid=0,
        lc_resp_id=2,
        lc_resp_data=0,
        lc_resp_error=0,
        xr_grant=1,
    )
    await edge(dut)
    await edge(dut)
    put(dut, rst=0)

    cmds = [
        command(regbytes, ppnbits, 1, 8, nregs_full, i * nregs_full * regbytes, 0)
        for i in range(n_cmds)
    ]
    pending: list[dict[str, int]] = []
    nxt = 0
    done_count = 0
    max_inflight = 0
    stream_reads = 0
    b2b_reads = 0
    req_cycles: list[int] = []
    xr = 0
    for cycle in range(500):
        inputs: dict[str, int] = {
            "lc_req_ready": 1,
            "lc_resp_valid": 0,
            "xr_grant": 1,
            "xr_data": xr,
        }
        if nxt < len(cmds):
            c = cmds[nxt]
            inputs.update(
                cmd_valid=1,
                ppn0=c["ppn0"],
                ppn1=c["ppn1"],
                page_offset=c["offset"],
                last_elem=c["nbytes"] - 1,
                is_store=1,
                vd_vs3=c["vd"],
                vmt_idx=nxt,
                free_vmt_on_done=1,
                seg0=c["seg0"],
                seg1=c["seg1"],
            )
        else:
            inputs["cmd_valid"] = 0
        # Hold responses for 27 cycles so all 6 identities fill.
        due = [p for p in pending if p["due"] <= cycle]
        if due:
            pick = due[0]
            pending.remove(pick)
            inputs.update(lc_resp_valid=1, lc_resp_id=pick["id"], lc_resp_data=0)
        put(dut, **inputs)
        await Timer(1, unit="ns")
        if inputs["cmd_valid"] and int(dut.o_ready.value):
            nxt += 1
        if int(dut.l_stream_rd_fire.value):
            stream_reads += 1
        if int(dut.g_rd_fire.value) and int(dut.g_cap_valid_q.value):
            b2b_reads += 1
        if int(dut.o_lc_req_valid.value):
            rid = int(dut.o_lc_req_id.value)
            addr = int(dut.o_lc_req_addr.value)
            data = int(dut.o_lc_req_data.value)
            mask = int(dut.o_lc_req_mask.value)
            assert mask == 0xFFFFFFFF
            for b in range(32):
                mem[addr + b] = (data >> (8 * b)) & 255
            req_cycles.append(cycle)
            pending.append({"id": rid, "due": cycle + 27})
            max_inflight = max(max_inflight, len(pending))
        xr = (
            int.from_bytes(regs[int(dut.o_xr_addr.value)], "little")
            if int(dut.o_xr_en.value)
            else 0
        )
        if int(dut.o_done.value):
            done_count += 1
        await edge(dut)
        if nxt == len(cmds) and done_count == len(cmds) and int(dut.o_idle.value):
            break
    else:
        raise AssertionError("8-sector store did not finish")
    assert max_inflight == 6, f"expected 6 live identities, got {max_inflight}"
    assert stream_reads > 0, "expected streaming hand-off reads"
    if vlen == 128:
        assert b2b_reads > 0, "expected back-to-back intra-sector reads at VLEN 128"
        # First 4 sectors of m8 store at VLEN 128 stream 2 cycles apart.
        diffs = [req_cycles[i + 1] - req_cycles[i] for i in range(3)]
        assert diffs == [2, 2, 2], f"expected 2-cycle streaming spacing, got {diffs}"
    for c in cmds:
        for b in range(c["nbytes"]):
            want = regs[c["vd"] + b // regbytes][b % regbytes]
            assert mem[pa_of(c, b)] == want

    # 2. Forwarded store whose hand-off meets an active forwarding wait:
    #    load 4 sectors (2..8 regs), return sector 0 promptly and delay
    #    sector 1..3 so the store's sector 1 waits at hand-off.
    nregs_fwd = min(8, 128 // regbytes)
    ld_cmd = command(regbytes, ppnbits, 0, 8, nregs_fwd, 0, 0)
    st_cmd = command(regbytes, ppnbits, 1, 8, nregs_fwd, 0, 1)
    src_mem = {pa_of(ld_cmd, b): rng.randrange(256) for b in range(ld_cmd["nbytes"])}
    dst_mem: dict[int, int] = {}
    regs2 = [bytearray(regbytes) for _ in range(32)]
    put(dut, rst=1, cmd_valid=0, lc_resp_valid=0, xr_data=0)
    await edge(dut)
    await edge(dut)
    put(dut, rst=0)
    fwd_cmds = [ld_cmd, st_cmd]
    nxt = 0
    done_count = 0
    pending2: list[dict[str, int]] = []
    handoff_wait_seen = 0
    xr = 0
    for cycle in range(400):
        inputs = {
            "lc_req_ready": 1,
            "lc_resp_valid": 0,
            "xr_grant": 1,
            "xr_data": xr,
        }
        if nxt < len(fwd_cmds):
            c = fwd_cmds[nxt]
            inputs.update(
                cmd_valid=1,
                ppn0=c["ppn0"],
                ppn1=c["ppn1"],
                page_offset=c["offset"],
                last_elem=c["nbytes"] - 1,
                is_store=c["store"],
                vd_vs3=c["vd"],
                vmt_idx=nxt,
                free_vmt_on_done=1,
                seg0=c["seg0"],
                seg1=c["seg1"],
            )
        else:
            inputs["cmd_valid"] = 0
        due = [p for p in pending2 if p["due"] <= cycle]
        if due:
            pick = due[0]
            pending2.remove(pick)
            inputs.update(
                lc_resp_valid=1, lc_resp_id=pick["id"], lc_resp_data=pick["data"]
            )
        put(dut, **inputs)
        await Timer(1, unit="ns")
        if inputs["cmd_valid"] and int(dut.o_ready.value):
            nxt += 1
        if int(dut.l_handoff.value) and int(dut.l_pending0.value):
            handoff_wait_seen += 1
        if int(dut.o_lc_req_valid.value):
            rid = int(dut.o_lc_req_id.value)
            addr = int(dut.o_lc_req_addr.value)
            if int(dut.o_lc_req_write.value):
                data = int(dut.o_lc_req_data.value)
                mask = int(dut.o_lc_req_mask.value)
                for b in range(32):
                    if mask >> b & 1:
                        dst_mem[addr + b] = (data >> (8 * b)) & 255
                pending2.append({"id": rid, "data": 0, "due": cycle + 5})
            else:
                sec_idx = (addr - pa_of(ld_cmd, 0)) >> 5
                payload = int.from_bytes(
                    bytes(src_mem[addr + b] for b in range(32)), "little"
                )
                delay = 2 if sec_idx == 0 else 20 + sec_idx * 4
                pending2.append({"id": rid, "data": payload, "due": cycle + delay})
        xr = (
            int.from_bytes(regs2[int(dut.o_xr_addr.value)], "little")
            if int(dut.o_xr_en.value)
            else 0
        )
        if int(dut.o_xw_en.value):
            addr = int(dut.o_xw_addr.value)
            be = int(dut.o_xw_be.value)
            data = int(dut.o_xw_data.value)
            for b in range(regbytes):
                if be >> b & 1:
                    regs2[addr][b] = (data >> (8 * b)) & 255
        if int(dut.o_done.value):
            done_count += 1
        await edge(dut)
        if nxt == len(fwd_cmds) and done_count == 2 and int(dut.o_idle.value):
            break
    else:
        raise AssertionError("forwarded hand-off store did not finish")
    assert handoff_wait_seen > 0, "expected hand-off with forwarding wait active"
    for b in range(ld_cmd["nbytes"]):
        assert dst_mem[pa_of(st_cmd, b)] == src_mem[pa_of(ld_cmd, b)]

    # 3. Masked store with an empty middle sector and an empty final sector:
    #    4 sectors (128 bytes): active in sector 0 and sector 2, all-zero mask
    #    in sector 1 and sector 3 (checks empty skip in L while G gathers, and
    #    empty last sector waiting for G to finish).
    mask_128 = 0
    for b in range(32):
        mask_128 |= 1 << b
        mask_128 |= 1 << (64 + b)
    # Use eew=0 (bytes): elements 0..127 fit in active_mask for all VLEN >= 128.
    put(
        dut,
        rst=1,
        cmd_valid=0,
        lc_resp_valid=0,
        xr_data=0,
        active_mask=mask_128,
        eew_log2=0,
        first_elem=0,
        last_elem=127,
        page_offset=0,
        ppn0=0x83000,
        ppn1=0x83100,
        is_store=1,
        vd_vs3=8,
        vmt_idx=1,
        free_vmt_on_done=1,
        seg0=seg_bits(ppnbits, 0x83000, 0, 3),
        seg1=0,
        lc_req_ready=1,
        xr_grant=1,
    )
    await edge(dut)
    await edge(dut)
    put(dut, rst=0, cmd_valid=1)
    await edge(dut)
    put(dut, cmd_valid=0)
    skip_with_g = 0
    seen_addrs: list[int] = []
    pending3: list[dict[str, int]] = []
    xr = 0
    for cycle in range(200):
        inputs = {"lc_req_ready": 1, "lc_resp_valid": 0, "xr_grant": 1, "xr_data": xr}
        due = [p for p in pending3 if p["due"] <= cycle]
        if due:
            pick = due[0]
            pending3.remove(pick)
            inputs.update(lc_resp_valid=1, lc_resp_id=pick["id"], lc_resp_data=0)
        put(dut, **inputs)
        await Timer(1, unit="ns")
        if int(dut.l_skip.value) and int(dut.g_valid_q.value):
            skip_with_g += 1
        if int(dut.o_lc_req_valid.value):
            rid = int(dut.o_lc_req_id.value)
            addr = int(dut.o_lc_req_addr.value)
            data = int(dut.o_lc_req_data.value)
            mask = int(dut.o_lc_req_mask.value)
            assert mask == 0xFFFFFFFF
            seen_addrs.append(addr)
            off = addr - (0x83000 << 12)
            for b in range(32):
                vb = off + b
                want = regs[8 + vb // regbytes][vb % regbytes]
                assert ((data >> (8 * b)) & 255) == want
            pending3.append({"id": rid, "due": cycle + 4})
        xr = (
            int.from_bytes(regs[int(dut.o_xr_addr.value)], "little")
            if int(dut.o_xr_en.value)
            else 0
        )
        if int(dut.o_done.value):
            assert seen_addrs == [(0x83000 << 12) + 0, (0x83000 << 12) + 64]
            break
        await edge(dut)
    else:
        raise AssertionError(
            "masked store with empty middle/last sectors did not finish"
        )
    assert skip_with_g > 0, "expected empty sector skipped in L while G gathered"
    cocotb.log.info(
        "directed pipeline stats: max_inflight=%d stream_reads=%d b2b_reads=%d "
        "handoff_wait=%d skip_with_g=%d",
        max_inflight,
        stream_reads,
        b2b_reads,
        handoff_wait_seen,
        skip_with_g,
    )


@cocotb.test()
async def test_three_register_store_sectors(dut: Any) -> None:
    """Exercise 4- and 8-register copies at VLEN 128 whose store sectors span three registers."""
    vlen = len(dut.i_active_mask)
    if vlen != 128:
        pytest.skip(f"requires VLEN 128 for three-register store sectors (got {vlen})")
    regbytes = vlen // 8
    ppnbits = len(dut.i_seg0) - 15
    rng = random.Random(0x3A9)
    forwarded = 0
    three_reg_handoffs = 0
    for _ in range(32):
        cmds = []
        for _ in range(rng.randrange(1, 3)):
            nregs = rng.choice([4, 8])
            vd = rng.choice([8, 16]) if nregs == 8 else rng.choice([8, 12, 16, 20])
            ld_off = rng.choice([0, 5, 13, 19, 24, 27]) + 64 * rng.randrange(3)
            st_off = rng.choice([2, 8, 14, 18, 24, 30]) + 64 * rng.randrange(3)
            cmds.append(command(regbytes, ppnbits, 0, vd, nregs, ld_off, 0))
            cmds.append(command(regbytes, ppnbits, 1, vd, nregs, 512 + st_off, 1))
        stats = await run_program(dut, rng, cmds, [1] * len(cmds))
        forwarded += stats["forwarded"]
        three_reg_handoffs += stats["three_reg_handoffs"]
    cocotb.log.info(
        "three-register hand-offs %d, forwarded stores %d",
        three_reg_handoffs,
        forwarded,
    )
    assert forwarded > 0, "expected forwarded stores across three-register sectors"
    assert three_reg_handoffs > 0, "expected three-register sector hand-offs"


@cocotb.test()
async def test_store_gathers_v0_windows_below_the_register_file(dut: Any) -> None:
    """Copies through v0 whose first sector windows start below its first byte.

    With vd = 0 and a page offset that is not a multiple of 32, the first load
    and store sectors' 32-byte windows begin before v0, so their absolute
    window bases are negative. The window test must still compare them as
    signed values, and the result matches in-order execution.
    """
    vlen = len(dut.i_active_mask)
    regbytes = vlen // 8
    ppnbits = len(dut.i_seg0) - 15
    rng = random.Random(0x0B0 + vlen)
    totals = {
        "overlapped": 0,
        "posted": 0,
        "two_live": 0,
        "three_live": 0,
        "store_released": 0,
        "forwarded": 0,
        "loads_share": 0,
        "byte_range": 0,
        "stream_reads": 0,
        "three_reg_handoffs": 0,
        "b2b_reads": 0,
        "all_stages_busy": 0,
        "negative_window": 0,
    }
    for _ in range(12):
        cmds = []
        for _ in range(rng.randrange(2, 4)):
            within = rng.choice([8, 16, 24])
            shift = rng.choice([0, 8, 16, 24])
            cmds.append(
                command(regbytes, ppnbits, 0, 0, 2, rng.choice([0, 64]) + within, 0)
            )
            cmds.append(
                command(regbytes, ppnbits, 1, 0, 2, rng.choice([256, 512]) + shift, 1)
            )
        stats = await run_program(dut, rng, cmds, [1] * len(cmds))
        for k, v in stats.items():
            totals[k] += v
    cocotb.log.info("windows below v0 %s", totals)
    assert totals["forwarded"] > 0 and totals["negative_window"] > 0, totals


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


@cocotb.test()
@cocotb.parametrize(offset=[30, 62, 4094])
async def test_split_run_responses(dut: Any, offset: int) -> None:
    """Hold a word split across sectors, lines or pages until both replies arrive."""
    ppnbits = len(dut.i_seg0) - 15
    pages = (0x83000, 0x83100)
    sector = offset // 32
    lower = (pages[0] << 12) + sector * 32
    addresses = [lower, pages[1] << 12 if sector == 127 else lower + 32]
    for store in (0, 1):
        for first in (0, 1):
            # Cancel during gather, with the upper request stalled as
            # the lower error returns, or after both requests issue.
            for errors, cancel in (
                (0, None),
                (1, None),
                (2, None),
                (3, None),
                (0, 4),
                (1, 17),
                (2, 18),
            ):
                if cancel == 17 and first:
                    continue  # Only the lower request will be accepted.
                put(
                    dut,
                    clk=0,
                    rst=1,
                    fatal_stop=0,
                    cmd_valid=0,
                    ppn0=pages[0],
                    ppn1=pages[1],
                    page_offset=offset,
                    first_elem=1,
                    last_elem=1,
                    eew_log2=2,
                    active_mask=2,
                    run_sector=1,
                    row_stride=0,
                    row_count=1,
                    is_store=store,
                    vd_vs3=8,
                    vmt_idx=2,
                    free_vmt_on_done=0,
                    seg0=seg_bits(ppnbits, pages[0], sector, min(sector + 1, 127)),
                    seg1=seg_bits(ppnbits, pages[1], 0, 0) if sector == 127 else 0,
                    xr_data=0x44332211 << 32,
                    lc_req_ready=0,
                    lc_resp_valid=0,
                    lc_resp_id=2,
                    lc_resp_error=0,
                    lc_resp_data=0,
                )
                await edge(dut)
                await edge(dut)
                put(dut, rst=0, cmd_valid=1)
                await edge(dut)
                put(dut, cmd_valid=0)
                ids: list[int] = []
                written = 0
                replies = (17,) if cancel == 17 else (17, 30)
                for cycle in range(60):
                    put(
                        dut,
                        lc_req_ready=int(
                            cycle >= 10 and (cancel != 17 or not ids or cycle >= 17)
                        ),
                        cancel_run=int(cycle == cancel),
                        lc_resp_valid=0,
                        lc_resp_error=0,
                    )
                    if cycle in replies and cancel != 4:
                        assert len(ids) == len(replies)
                        half = first if cycle == 17 else 1 - first
                        put(
                            dut,
                            lc_resp_valid=1,
                            lc_resp_id=ids[half],
                            lc_resp_error=(errors >> half) & 1,
                            lc_resp_data=0x4433 if half else 0x2211 << 240,
                        )
                    await Timer(1, unit="ns")
                    assert not int(dut.o_fatal.value) and not int(
                        dut.o_vmt_done_valid.value
                    )
                    if cancel == 17:
                        if cycle == 16:
                            assert int(dut.o_lc_req_valid.value)
                            assert int(dut.o_lc_req_addr.value) == addresses[1]
                        if cycle >= 17:
                            assert not int(dut.o_lc_req_valid.value)
                    if int(dut.o_lc_req_valid.value) and int(dut.i_lc_req_ready.value):
                        assert cancel != 4 and len(ids) < 2
                        assert int(dut.o_lc_req_addr.value) == addresses[len(ids)]
                        assert int(dut.o_lc_req_write.value) == store
                        if store:
                            assert int(dut.o_lc_req_mask.value) == (
                                3 if ids else 3 << 30
                            )
                            assert int(dut.o_lc_req_data.value) == (
                                0x4433 if ids else 0x2211 << 240
                            )
                        ids.append(int(dut.o_lc_req_id.value))
                    if int(dut.o_xw_en.value):
                        assert (
                            cycle > 30 and not store and not errors and cancel is None
                        )
                        assert int(dut.o_xw_addr.value) == 8
                        be = int(dut.o_xw_be.value)
                        assert be in (0x30, 0xC0) and not written & be
                        written |= be
                        shift = 32 if be == 0x30 else 48
                        assert (int(dut.o_xw_data.value) >> shift) & 0xFFFF == (
                            0x2211 if be == 0x30 else 0x4433
                        )
                    if int(dut.o_done.value):
                        assert cancel == 4 or cycle > replies[-1]
                        assert int(dut.o_run_error.value) == (
                            bool(errors) and cancel is None
                        )
                        if int(dut.o_run_error.value):
                            assert int(dut.o_run_error_upper.value) == (errors == 2)
                        assert written == (
                            0 if store or errors or cancel is not None else 0xF0
                        )
                        await edge(dut)
                        assert int(dut.o_idle.value)
                        break
                    await edge(dut)
                else:
                    raise AssertionError(
                        f"split run did not drain: {store=} {first=} {errors=} {cancel=}"
                    )


@cocotb.test()
@cocotb.parametrize(hold_first=[False, True])
async def test_last_slot_writeback_under_lower_id_reuse(
    dut: Any, hold_first: bool
) -> None:
    """Recycle lower IDs during writeback, including with the first ID held."""
    vlen = len(dut.i_active_mask)
    regbytes = vlen // 8
    # Two disjoint five-sector loads. At VLEN 128 each inner sector
    # spans three registers because the first byte is displaced by one.
    cmds = [
        command(regbytes, len(dut.i_seg0) - 15, 0, vd, 128 // regbytes, 1, i)
        for i, vd in enumerate((8, 16))
    ]
    sectors = [pa_of(cmd, 0) - 1 + k * 32 for cmd in cmds for k in range(5)]
    expected = {
        cmd["vd"] * regbytes + i: (pa_of(cmd, i) * 13 + cmd["vd"]) & 255
        for cmd in cmds
        for i in range(128)
    }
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
        last_elem=127,
        active_mask=(1 << 128) - 1,
        is_store=0,
        free_vmt_on_done=1,
        xr_data=0,
        lc_req_ready=1,
        lc_resp_valid=0,
        lc_resp_id=2,
        lc_resp_error=0,
        lc_resp_data=0,
    )
    await edge(dut)
    await edge(dut)
    put(dut, rst=0)
    pending: dict[int, int] = {}
    done: set[int] = set()
    issued = accepted = reused = 0
    ready = picked = -1
    replies = 0
    for cycle in range(2048):
        put(dut, cmd_valid=int(accepted < 2), lc_resp_valid=0)
        if accepted < 2:
            cmd = cmds[accepted]
            put(
                dut,
                ppn0=cmd["ppn0"],
                ppn1=cmd["ppn1"],
                page_offset=cmd["offset"],
                vd_vs3=cmd["vd"],
                vmt_idx=accepted,
                seg0=cmd["seg0"],
                seg1=cmd["seg1"],
            )
        # In the second run keep the oldest identity until every later
        # sector has issued. Waiting for it in ring order would deadlock.
        eligible = pending.keys() - ({2} if hold_first and issued < 10 else set())
        if eligible and issued >= 6:
            rid = min(eligible)
            # With an idle bypass a one-beat load can finish as ID 7
            # arrives. Return two lower IDs first so a ready lower
            # slot still competes when the last slot becomes ready.
            if replies >= 2 and 7 in eligible and dut.wb_state_q.value:
                rid = 7
                ready = cycle + 1
            replies += 1
            pa = pending.pop(rid)
            vd = 8 if pa < sectors[5] else 16
            data = bytes(((pa + i) * 13 + vd) & 255 for i in range(32))
            put(
                dut,
                lc_resp_valid=1,
                lc_resp_id=rid,
                lc_resp_data=int.from_bytes(data, "little"),
            )
        await Timer(1, unit="ns")
        if accepted < 2 and dut.o_ready.value:
            accepted += 1
        if dut.o_lc_req_valid.value:
            rid = int(dut.o_lc_req_id.value)
            assert 2 <= rid <= 7 and rid not in pending
            if issued < 6:
                assert rid == 2 + issued
            elif hold_first:
                assert 2 in pending and rid != 2
            assert int(dut.o_lc_req_addr.value) == sectors[issued]
            pending[rid] = sectors[issued]
            if issued >= 6 and picked < 0:
                reused += 1
            issued += 1
        if 0 <= ready <= cycle and picked < 0:
            assert int(dut.buf_ready_q.value) & 32
            if (
                not dut.wb_state_q.value
                and dut.wb_pick_valid.value
                and int(dut.wb_pick_slot.value) == 5
            ):
                picked = cycle
        if dut.o_xw_en.value:
            addr = int(dut.o_xw_addr.value) * regbytes
            for i in range(regbytes):
                if int(dut.o_xw_be.value) & (1 << i):
                    assert (int(dut.o_xw_data.value) >> (8 * i)) & 255 == expected.pop(
                        addr + i
                    )
        if dut.o_done.value:
            idx = int(dut.o_vmt_done_idx.value)
            assert dut.o_vmt_done_valid.value and idx not in done
            done.add(idx)
        await edge(dut)
        if done == {0, 1} and dut.o_idle.value:
            break
    else:
        raise AssertionError("Two load contexts did not drain")
    assert not pending and not expected and issued == 10
    dut._log.info("ID 7 ready=%d pick=%d lower ID reuses=%d", ready, picked, reused)
    assert ready >= 0 and 0 < picked - ready <= 40
    assert 0 < reused <= 5


@cocotb.test()
async def split_context_boundaries(dut: Any) -> None:
    """Clip or mask a suffix, restart, and overlap two loads of changing bytes."""
    ppnbits = len(dut.i_seg0) - 15
    cases = [
        (edge, eew, distance, active, clipped)
        for edge in (32, 64, 4096)
        for eew in range(4)
        # Zero starts on the far side. A whole element ends exactly at
        # the boundary. The interior offsets split a single wide element.
        for distance in range((1 << eew) + 1)
        for active in (0b0010, 0b1000, 0b1010, 0b1110)
        for clipped in (False, True)
    ]
    bins = Bins("split", ((*case, gen) for case in cases for gen in range(5)))
    bins.rng.shuffle(cases)
    for key in cases:
        edge, eew, distance, active, clipped = key
        size = 1 << eew
        # Put the last-only lane itself across the cut, rather than
        # splitting an inactive element two lanes before it.
        start = edge - distance - (2 * size if active == 0b1000 else 0)
        # For a faulting suffix the head supplies a clipped descriptor.
        # Its masked counterpart leaves the suffix in range but disabled.
        prefix = command(size, ppnbits, 0, 8, 1 if clipped else 4, start - size, 0)
        prefix.update(eew=eew, active=15 if clipped else 1)
        if edge == 4096:
            # No translation for the faulting page before restart.
            prefix.update(seg1=0, ppn1=0)
        cmds = [prefix]
        for store, vd in ((0, 8), (0, 12), (1, 16), (0, 20)):
            span = command(size, ppnbits, store, vd, 3, start % 4096, 0)
            if start == 4096:
                span.update(ppn0=0x83100, seg0=seg_bits(ppnbits, 0x83100, 0, 0))
            span.update(eew=eew, first=1, active=active)
            cmds.append(span)
        await run_program(dut, bins.rng, cmds, [0, 1, 1, 1, 1], split=(bins, key))
    bins.report()
