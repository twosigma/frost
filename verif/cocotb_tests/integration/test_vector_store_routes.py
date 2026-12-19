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

"""Check vector store ordering and the older store's drain across store routes."""

from collections import Counter
from typing import Any

import cocotb

from cocotb_tests.integration.test_cpu_top import System, addi, csr, load, store
from cocotb_tests.vector.test_vec_unit_offhead import enc_vadd_vx, enc_vse32
from encoders.instruction_encode import enc_fence, enc_lui

DATA = 0x80000100
ROUTES = ("direct", "buffered", "direct")


def _program(system: System) -> dict[int, int]:
    """Place an older SD and younger scalar accesses around each VSE32."""
    # Route selection needs an empty SQ at fence retirement. The MSCRATCH
    # write serializes dispatch so younger stores cannot already occupy it.
    fence = (enc_fence(), csr(0, 0, 0x340))
    insns = [
        enc_lui(10, system.device_base >> 12),
        0x00151213,  # slli x4,x10,1 (cached DDR)
        addi(4, 4, DATA - 0x80000000),
        addi(5, 4, 0x300),  # Disjoint line range for route selection.
        addi(1, 0, 0x600),
        csr(0, 1, 0x300, 2),  # csrs mstatus,x1 (VS Dirty)
        0xC101F057,  # vsetivli zero,3,e32,m1,tu,mu
        0x5208A457,  # vid.v v8
        store(0, 5, 0, 3),
        *fence,  # A short nonempty interval selects direct.
    ]
    checks: dict[int, int] = {}

    def check_load(offset: int, value: int) -> None:
        checks[system.boot + 4 * len(insns)] = value
        insns.append(load(11, 4, offset, 3))

    for phase, route in enumerate(ROUTES, start=1):
        if route == "buffered":
            # Saturate the cached store count in an interval without vector
            # activity. The previous phase's fence ended its vector interval.
            insns.extend(store(0, 5, 8 * beat, 3) for beat in range(32))
            insns.extend(fence)

        first = 0x100 * phase
        tail = 0x50 + phase
        younger = 0x70 + phase
        insns.extend(
            [
                addi(6, 0, first),
                enc_vadd_vx(9, 8, 6),
                addi(7, 0, tail),
                0x02039393,  # slli x7,x7,32
                addi(7, 7, 0x5AD),
                addi(8, 0, younger),
                store(7, 4, 8, 3),
                enc_vse32(9, 4),
            ]
        )
        vector_and_tail = (tail << 32) | (first + 2)
        overwritten = (younger << 32) | first
        check_load(0, ((first + 1) << 32) | first)
        check_load(8, vector_and_tail)
        insns.append(store(8, 4, 4, 2))
        check_load(0, overwritten)
        # Vector activity selects direct at the next nonempty fence.
        insns.extend(fence)
        check_load(0, overwritten)
        check_load(8, vector_and_tail)

    insns.extend([store(0, 10, 0, 3), 0x6F])  # Completion marker and spin.
    system.program(insns)
    system.memory.update({DATA + byte: 0xA5 for byte in range(16)})
    return checks


@cocotb.test()
async def vector_store_routes(dut: Any) -> None:
    """Observe both drain routes and the older store's drain at vector admission."""
    system = System(dut)
    checks = _program(system)
    await system.reset()
    cpu = dut.hart.cpu_inst
    wrapper = cpu.u_tomasulo
    route = wrapper.gen_store_wbuf
    wbuf = route.u_wbuf
    head = cpu.gen_vector_unit.u_vec_unit.u_head_mmu
    l1d = dut.hart.gen_coherent_tier.hart_cache.l1d
    scalar_routes: list[str] = []
    vector_routes: list[str] = []
    # One record per phase, with the cycle of each step of the older SD's drain:
    # it leaves the SQ ("sq"), its write reaches the L1D, at that pulse or, when
    # the buffer holds it, at the buffer's drain pulse ("write"), the L1D's store
    # counter shows it in flight ("busy"), the L1D and the buffer are empty again
    # ("idle"), the vector unit commits to the store ("shield") and admits its
    # descriptor ("desc").
    drains: list[dict[str, int]] = []

    def l1d_stores() -> int:
        # The number of stores in the L1D's own store buffer. Its pending-store
        # output is derived from this count.
        return int(l1d.store_count.value)

    def draining() -> bool:
        # The L1D's pending-store flag and the buffer's empty flag are the two
        # sources behind the SQ's committed-empty output. Read them directly, and
        # read the L1D's store count too, so neither a gate nor a flag that stops
        # waiting for the older store can vouch for itself.
        return (
            bool(wrapper.i_coherent_store_pending.value)
            or l1d_stores() != 0
            or not route.wbuf_empty.value
        )

    def sample() -> None:
        cycle = system.cycle
        direct = bool(route.direct_q.value)
        selected = "direct" if direct else "buffered"
        if wrapper.sq_wr_en.value and int(wrapper.sq_wr_addr.value) == DATA + 8:
            if direct:
                assert wrapper.o_sq_mem_write_en.value and not wbuf.i_sq_write_en.value
            else:
                assert wbuf.absorb.value
            scalar_routes.append(selected)
            drains.append({"sq": cycle})

        if drains:
            step = drains[-1]
            if "write" not in step:
                if (
                    wrapper.o_sq_mem_write_en.value
                    and int(wrapper.o_sq_mem_write_addr.value) == DATA + 8
                ):
                    step["write"] = cycle
            elif "busy" not in step:
                if l1d_stores():
                    step["busy"] = cycle
            elif "idle" not in step and not draining():
                step["idle"] = cycle
            if "shield" not in step and head.o_vmem_head_shield.value:
                step["shield"] = cycle
            if "shield" in step and "desc" not in step:
                # Nothing older may still drain from the cycle the vector unit
                # commits to the store until its descriptor is admitted.
                assert not draining(), (
                    f"c{cycle}: vector store admitted mid-drain {step}"
                )

        if head.o_desc_valid.value and head.o_desc_is_store.value:
            assert head.o_retire_vstore.value and head.i_sq_committed_empty.value
            assert len(scalar_routes) == len(vector_routes) + 1, scalar_routes
            drains[-1]["desc"] = cycle
            vector_routes.append(selected)

        for commit in ("dbg_commit", "dbg_commit_2"):
            if getattr(cpu, f"{commit}_valid").value:
                pc = int(getattr(cpu, f"{commit}_pc").value)
                if pc in checks:
                    actual = int(getattr(cpu, f"{commit}_value").value)
                    expected = checks.pop(pc)
                    assert actual == expected, (
                        f"load at {pc:#x}: {actual:#x} != {expected:#x}"
                    )

    system.before_edge = sample
    assert await system.until_write(system.device_base) == 0
    assert not checks, f"missing load retirements at {[hex(pc) for pc in checks]}"
    hits = Counter(vector_routes)
    dut._log.info(
        "Vector store admissions: direct=%d buffered=%d",
        hits["direct"],
        hits["buffered"],
    )
    assert hits["direct"] > 0 and hits["buffered"] > 0, f"missing store route: {hits}"
    assert tuple(vector_routes) == ROUTES, vector_routes
    assert scalar_routes == vector_routes, scalar_routes
    assert len(drains) == len(ROUTES), drains
    for name, drain in zip(ROUTES, drains, strict=True):
        dut._log.info("Older store drain, %s route: %s", name, drain)
        assert drain.keys() == {"sq", "write", "busy", "idle", "shield", "desc"}, (
            name,
            drain,
        )
        # Direct reaches the L1D at the SQ pulse; buffered, at a later drain pulse.
        assert (drain["write"] == drain["sq"]) == (name == "direct"), (name, drain)
        # The L1D counted the store in flight after its write, and the drain ended
        # before the vector unit committed to the store, let alone admitted it.
        steps = [drain[key] for key in ("write", "busy", "idle", "shield", "desc")]
        assert steps == sorted(set(steps)), (name, drain)
