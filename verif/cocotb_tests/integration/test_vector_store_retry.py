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

"""Retired vector store competing for a pinned L2 set at the CPU boundary."""

from typing import Any

import cocotb

from cocotb_tests.cache.vector_store_retry import A, COLD, X, StoreWatch, expected
from cocotb_tests.integration.test_cpu_top import System, addi, load, store


def program(system: System) -> dict[int, int]:
    """Install the Bare program and return the PC to address map of its checks."""
    insns = [
        addi(1, 0, 0x600),
        0x3000A073,  # csrs mstatus,x1 (VS Dirty)
        addi(10, 0, 1),
        0x01F51513,  # slli a0,a0,31 (zero-extended A)
        addi(11, 0, 480),
        0x0035F057,  # vsetvli zero,a1,e8,m8,tu,mu
        addi(9, 0, 0x400),
        0x01449493,  # completion MMIO
    ]
    for reg, addr in enumerate(COLD, 12):
        insns.extend(
            [
                ((addr - A) & ~4095) | (reg << 7) | 0x37,
                (10 << 20) | (reg << 15) | (reg << 7) | 0x33,
            ]
        )
    insns.extend([0x5208A457, 0x02050427])  # vid.v v8, vse8.v v8,(a0)
    insns.extend(load(reg + 4, reg, 448, 3) for reg in range(12, 16))
    checks = {}
    for addr in [X, *(a for a in range(A, A + 512, 8) if a != X)]:
        checks[system.boot + len(insns) * 4] = addr
        insns.append(load(20, 10, addr - A, 3))
    insns.extend([store(20, 9, 0, 3), 0x6F])
    system.program(insns)
    system.memory.update({A + n: 0xA5 for n in range(512)})
    return checks


async def exercise(dut: Any, phase: int | None) -> None:
    """Hold only unpublished responses, never a presented AXI beat."""
    system = System(dut)
    system.always_ready = True
    await system.reset()
    checks = program(system)
    cpu = dut.hart.cpu_inst
    vec = cpu.gen_vector_unit.u_vec_unit
    watch = StoreWatch(
        dut.cluster_memory.gen_coherent_tier.home,
        dut.hart.gen_line_client.line_client,
        phase,
    )
    held: dict[int, tuple[int, int, int, int]] = {}

    def sample() -> None:
        cycles = system.cycle
        watch.sample(cycles)
        if int(vec.i_lc_resp_valid.value):
            watch.answer(int(vec.i_lc_resp_id.value), int(vec.i_lc_resp_error.value))
        if int(vec.o_lc_req_valid.value) and int(vec.i_lc_req_ready.value):
            assert int(vec.o_lc_req_write.value)
            watch.accept(
                cycles,
                int(vec.o_lc_req_id.value),
                int(vec.o_lc_req_addr.value),
                int(vec.o_lc_req_data.value),
                int(vec.o_lc_req_mask.value),
            )
        for prefix in ("dbg_commit", "dbg_commit_2"):
            if int(getattr(cpu, prefix + "_valid").value):
                pc = int(getattr(cpu, prefix + "_pc").value)
                if pc in checks:
                    addr = checks.pop(pc)
                    value = int(getattr(cpu, prefix + "_value").value)
                    assert value == expected(addr, 8), (phase, hex(addr), hex(value))

    system.before_edge = sample
    for _ in range(100000):
        await system.step()
        if int(dut.o_commit_valid.value):
            break
    else:
        raise AssertionError("CPU boot timeout")
    for _ in range(32768):
        await system.step()
        now = system.cycle
        if system.transactions and system.transactions[-1][:2] == (now, "read"):
            addr = system.transactions[-1][2]
            _, rid, data, status = system.reads.pop()
            assert all(item[1] != rid for item in held.values())
            if phase is not None and (addr in COLD or A <= addr < X):
                assert addr not in held
                held[addr] = now, rid, data, status
            else:
                system.reads.append((now + 1, rid, data, status))
        if held and phase is not None:
            for addr, (start, rid, data, status) in list(held.items()):
                if addr in COLD:
                    assert now - start < 1024, (
                        f"undecided: scalar hold expired {watch.attempts[:8]}"
                    )
                    if not watch.retry or now < watch.retry + phase + 8 * COLD.index(
                        addr
                    ):
                        continue
                else:
                    assert now - start < 512, (
                        "undecided: four scalar refills did not arrive"
                    )
                    if now - start < 8 or (
                        not watch.retry and not all(a in held for a in COLD)
                    ):
                        continue
                system.reads.append((now + 1, rid, data, status))
                del held[addr]
        if watch.retry and now - watch.retry > 4096:
            raise AssertionError("vector store did not drain after release")
        if system.effects and not held and watch.drained():
            break
    else:
        raise AssertionError(f"did not drain: {watch.attempts[:8]} {watch.live} {held}")
    assert not checks and int(cpu.vec_vmem_quiet.value) and int(vec.o_idle.value)
    assert not int(vec.u_vmu.buf_valid_q.value)
    watch.verify()


@cocotb.test()
async def vector_store_retry(dut: Any) -> None:
    """Read the entire image after all-ready and fully pinned sector service."""
    for phase in (None, 0):
        await exercise(dut, phase)
