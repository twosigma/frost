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

"""Exercise the instruction-relative ECALL gate and its failure checks."""

import importlib
import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cocotb.handle import Force, Release

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))
CryptoIrqWatch = importlib.import_module(
    "cocotb_tests.vector.crypto_irq_watch"
).CryptoIrqWatch


@pytest.fixture(autouse=True)
def cocotb_log(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide logging without starting a simulator."""
    module = sys.modules[CryptoIrqWatch.__module__]
    monkeypatch.setattr(
        module.cocotb, "log", logging.getLogger(__name__), raising=False
    )


@dataclass
class Signal:
    """Supply the scalar reads and interrupt writes used by the gate."""

    value: Any = 0
    width: int = 32

    def __len__(self) -> int:
        """Return the vector or ROB bit width."""
        return self.width


def make_watch() -> Any:
    """Place the WFI at the final ROB slot to exercise ring wraparound."""
    rob = SimpleNamespace(
        head_idx=Signal(31),
        head_next_valid=Signal(1),
        head_next_pc=Signal(0x104),
        rob_valid=Signal(0),
        rob_done=Signal(0),
        rob_exception=Signal(0),
    )
    crypto = SimpleNamespace(
        o_wdata=Signal(width=256), state=Signal(), insn_q=Signal(), sew_q=Signal()
    )
    cpu = SimpleNamespace(
        head_valid=Signal(1),
        rob_head_is_wfi=Signal(1),
        rob_trap_pc=Signal(0x100),
        csr_mstatus_mie_direct=Signal(),
        interrupt_pending=Signal(),
        sq_committed_empty=Signal(1),
        vec_vmem_quiet=Signal(1),
        trap_taken=Signal(),
        trap_pc_internal=Signal(),
        trap_cause_internal=Signal(),
        u_tomasulo=SimpleNamespace(u_rob=rob),
        gen_vector_unit=SimpleNamespace(
            u_vec_unit=SimpleNamespace(u_engine=SimpleNamespace(u_crypto_exec=crypto))
        ),
    )
    platform = SimpleNamespace(
        cpu=SimpleNamespace(hart=SimpleNamespace(cpu_inst=cpu)), cpu_interrupts=Signal()
    )
    symbols = dict(
        zip(CryptoIrqWatch.GATE_NAMES, ((0x100, 0x120), (0x200, 0x220), (0x300, 0x320)))
    )
    return CryptoIrqWatch(SimpleNamespace(cpu_and_memory_subsystem=platform), symbols)


def queue_exception(watch: Any) -> None:
    """Queue crypto and complete its five younger scalar instructions."""
    watch.rob.rob_valid.value = 0x3F
    watch.rob.rob_done.value = 0x3E
    watch.rob.rob_exception.value = 1 << 5


def test_gate_waits_for_every_instruction_and_the_exception() -> None:
    """Fetch and execution delays cannot release the gate before ECALL is ready."""
    watch = make_watch()
    queue_exception(watch)
    watch.rob.rob_done.value &= ~(1 << 2)
    watch._gate_exception()
    assert watch.active_gate is None
    watch.rob.rob_done.value = 0x3E
    watch.rob.rob_exception.value = 0
    watch._gate_exception()
    assert watch.active_gate is None
    watch.rob.rob_exception.value = 1 << 5
    watch._gate_exception()
    assert isinstance(watch.platform.cpu_interrupts.value, Force)
    assert watch.active_gate == (0x100, 0x2D)


@pytest.mark.parametrize("cause,state", [(2, 11), (11, 0), (11, 11)])
def test_gate_checks_real_trap_and_active_executor(cause: int, state: int) -> None:
    """A wrong exception or an idle executor cannot satisfy the directed case."""
    watch = make_watch()
    queue_exception(watch)
    watch._gate_exception()
    watch.cpu.rob_trap_pc.value = 0x118
    watch.cpu.trap_pc_internal.value = 0x118
    watch.cpu.trap_taken.value = 1
    watch.cpu.trap_cause_internal.value = cause
    watch.crypto.state.value = state
    watch.crypto.insn_q.value = (0x2D << 26) | 0x77
    watch.crypto.sew_q.value = 2
    if cause != 11 or state == 0:
        with pytest.raises(AssertionError, match="wrong exception|missed its active"):
            watch._gate_exception()
        assert not watch.gate_hits
    else:
        watch._gate_exception()
        assert watch.gate_hits[0x2D, 2] == 1
        assert watch.active_gate is None
    assert isinstance(watch.platform.cpu_interrupts.value, Release)


def test_missing_exception_has_a_bounded_failure() -> None:
    """An ECALL completed as a normal instruction trips the negative control."""
    watch = make_watch()
    queue_exception(watch)
    watch.rob.rob_exception.value = 0
    watch.gate_cycles = watch.GATE_CYCLES
    with pytest.raises(AssertionError, match="did not complete exceptionally"):
        watch._gate_exception()


@pytest.mark.parametrize("signal", ("sq_committed_empty", "vec_vmem_quiet"))
def test_gate_rejects_undrained_memory(signal: str) -> None:
    """The fence and vector drain must finish before releasing WFI."""
    watch = make_watch()
    queue_exception(watch)
    getattr(watch.cpu, signal).value = 0
    with pytest.raises(AssertionError, match="did not drain older memory"):
        watch._gate_exception()


@pytest.mark.parametrize("width", (128, 256))
def test_sha512_requires_events_for_each_form(
    monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    """A passing signature cannot cover a missing interrupt or two-beat crossing."""
    monkeypatch.setenv("FROST_CRYPTO_IRQ_CASE_MASK", "0x038")
    monkeypatch.delenv("FROST_CRYPTO_IRQ_GATES_ONLY", raising=False)
    watch = make_watch()
    watch.vlen = width
    events = ["interrupt", "exception", "flush"]
    if width == 128:
        events.extend(("read_gap", "write_gap"))
    for form in (0x2D, 0x2E, 0x2F):
        watch.gate_hits[form, 3] = 1
        for event in events:
            watch.hits[form, event] = 1
    watch.verify()
    for form in (0x2D, 0x2E, 0x2F):
        for event in events:
            watch.hits[form, event] = 0
            with pytest.raises(
                AssertionError, match=f"funct6={form:#x} missed {event}"
            ):
                watch.verify()
            watch.hits[form, event] = 1
