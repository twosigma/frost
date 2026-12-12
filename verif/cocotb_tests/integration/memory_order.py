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


"""Cycle observations for the full-core memory ordering tests."""

from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from cocotb_tests.integration.test_cpu_top import System

DELAYS = (0, 3, 15)
NOP = 0x00000013
SPIN = 0x0000006F


def word(s: "System", addr: int, size: int = 8) -> int:
    """Read little-endian bytes from the test image or private RAM."""
    return int.from_bytes(
        bytes(s.memory.get(addr + i, 0) for i in range(size)), "little"
    )


def put(s: "System", addr: int, value: int, size: int = 8) -> None:
    """Initialize one little-endian field."""
    s.memory.update(enumerate(value.to_bytes(size, "little"), addr))


def signals(instance: Any, names: str) -> tuple[int, ...]:
    """Sample a small named group of signals at a single clock phase."""
    return tuple(int(getattr(instance, name).value) for name in names.split())


class Commit(NamedTuple):
    """A retiring instruction sampled before the rising edge."""

    cycle: int
    pc: int
    tag: int
    rd: int
    value: int


class Trace:
    """Track both commit lanes, AXI obligations and the most recent stalled cycles."""

    def __init__(self, s: "System", delay: int) -> None:
        """Attach after reset. Delay counts extra cycles beyond the first legal reply."""
        self.s = s
        self.d = s.dut
        self.cpu = s.dut.hart.cpu_inst
        self.wrapper = self.cpu.u_tomasulo
        self.lq = self.wrapper.u_lq
        self.sq = self.wrapper.u_sq
        self.cache = s.dut.hart.gen_coherent_tier.hart_cache.l1d
        self.home = s.dut.cluster_memory.gen_coherent_tier.home
        self.monitor: Callable[[], None] | None = None
        self.start = s.cycle
        self.commits: list[Commit] = []
        self.events: deque[str] = deque(maxlen=80)
        self.history: deque[str] = deque(maxlen=16)
        self.pending: dict[int, int] = {}
        self.last_response = ""
        self.recovery: list[tuple[int, int]] = []
        s.ar_stalls = 0
        s.read_latency = lambda addr: 1 + delay
        s.write_latency = 1 + delay
        s.before_edge = self.sample
        self.d.i_coherent_req_valid.value = 0
        self.d.i_coherent_req_non_alloc.value = 0

    def log(self, message: str) -> None:
        """Retain compact event history for a failure or coverage record."""
        self.events.append(f"{self.s.cycle} {message}")

    def sample(self) -> None:
        """Observe the settled inputs to each clock edge, including actual accepts."""
        s, d, cpu = self.s, self.d, self.cpu
        assert not int(cpu.trap_taken.value), self.dump("unexpected trap")
        if int(cpu.early_mispredict_active.value) or int(
            cpu.rob_commit_misprediction_raw.value
        ):
            pc = int(
                cpu.early_mispredict_pc.value
                if int(cpu.early_mispredict_active.value)
                else cpu.dbg_commit_pc.value
            )
            self.recovery.append((s.cycle, pc))
            self.log(f"recover {pc:#x}")
        for lane, prefix in enumerate(("dbg_commit_", "dbg_commit_2_")):
            if not int(getattr(cpu, prefix + "valid").value):
                continue
            pc, rd, value = signals(cpu, f"{prefix}pc {prefix}dest_reg {prefix}value")
            tag = (int(cpu.head_tag.value) + lane) % (1 << len(cpu.head_tag))
            self.commits.append(Commit(s.cycle, pc, tag, rd, value))
            if word(s, pc, 4) != SPIN:
                self.log(f"ret {pc:x}/{word(s, pc, 4):08x} #{tag} x{rd}={value:x}")
        if int(d.o_axi_arvalid.value) and int(d.i_axi_arready.value):
            ident, addr = signals(d, "o_axi_arid o_axi_araddr")
            assert ident not in self.pending
            self.pending[ident] = addr
            self.log(f"AR{ident} {addr:x}")
        if s.r and int(d.o_axi_rready.value):
            _, ident, data, status = s.r
            addr = self.pending.pop(ident)
            self.last_response = f"R{ident} {addr:x}={(data >> (8 * (addr % 64))) & ((1 << 64) - 1):x} status={status}"
            self.log(self.last_response)
        if s.b and int(d.o_axi_bready.value):
            _, ident, status, addr = s.b
            self.last_response = f"B{ident} {addr:x} status={status}"
            self.log(self.last_response)
        if int(self.lq.o_mem_read_en.value):
            self.log(
                f"LQ #{int(self.lq.o_sq_check_rob_tag.value)} {int(self.lq.o_mem_read_addr.value):x}"
            )
        if int(self.lq.i_mem_read_valid.value):
            self.log(
                f"reply #{int(self.lq.issued_rob_tag.value)} {int(self.lq.issued_addr.value):x} drop={int(self.lq.drop_mem_response_now.value)}"
            )
        if self.monitor:
            self.monitor()

    def dump(self, why: str) -> str:
        """Report outstanding offers and the head instruction at a deadline."""
        s = self.s
        return (
            f"{why} at {s.cycle}, head PC/tag={signals(self.cpu, 'rob_trap_pc head_tag')} "
            f"held={s.held} pending={self.pending} R={s.r} B={s.b} AW={s.aw} W={s.w} replies={s.replies} "
            f"DMA valid/ready/id/addr={signals(self.d, 'i_coherent_req_valid o_coherent_req_ready i_coherent_req_id i_coherent_req_addr')} "
            f"last={self.last_response}, events={list(self.events)}, stalls={list(self.history)}"
        )

    async def tick(self, deadline: int, why: str) -> None:
        """Advance with absolute deadlines that include retries and recovery."""
        if self.s.cycle >= min(deadline, self.start + 262144):
            raise AssertionError(self.dump(f"timeout {why}"))
        await self.s.step()
