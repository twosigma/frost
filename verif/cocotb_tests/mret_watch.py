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


"""Check trap returns and software results against both ROB retirement slots."""

from typing import Any

from cocotb_tests import test_real_program as program
from cocotb_tests.cpu_structs import COMMIT_FIELDS

# riscv_pkg::serial_state_e
SERIAL_MRET_EXEC = 3
MACHINE_TIMER = (1 << 63) | 7


class MretWatch:
    """Follow a single boot from reset release to its UART verdict."""

    def __init__(self, dut: Any, app_name: str) -> None:
        """Use linked PCs so the checks work in either memory tier."""
        self.cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
        self.rob = self.cpu.u_tomasulo.u_rob
        self.commits = [
            program._PackedStruct(getattr(self.cpu, name), COMMIT_FIELDS, name)
            for name in ("rob_commit_comb", "rob_commit_comb_2")
        ]
        self.timer = app_name == "mtimer_stress"
        if self.timer:
            symbols = program._load_symbol_ranges(
                ["mtimer_handler", "timer_mret", "timer_loop_begin", "timer_loop_end"],
                app_name,
            )
            self.handler = symbols["mtimer_handler"][0]
            self.mret = symbols["timer_mret"][0]
            self.begin = symbols["timer_loop_begin"][0]
            self.end = symbols["timer_loop_end"][0]
        else:
            symbols = program._load_symbol_ranges(
                ["drain_resume", "drain_mret"], app_name
            )
            self.begin = symbols["drain_resume"][0]
            self.end = self.mret = symbols["drain_mret"][0]

        self.stores = 0
        self.returns = 0
        self.wait_cycles = 0
        self.irqs = 0
        self.first = self.last = 0
        self.late_in_loop = False
        self.interrupted_pc: int | None = None
        self.next_pc: int | None = None

    def _interrupt(self, cause: int, pc: int) -> None:
        assert self.timer and cause == MACHINE_TIMER, (
            f"Unexpected trap {cause:#x} at {pc:#x}"
        )
        assert self.interrupted_pc is None, "Trap before handler MRET"
        # A pending MTI can preempt the return before any instruction retires.
        assert self.next_pc is None or pc == self.next_pc, "Lost MRET resume PC"
        self.interrupted_pc = pc
        self.next_pc = self.handler
        self.irqs += 1
        # Each iteration retires g_loop = i, then buf[k] = acc + i. Between
        # those stores and after the pair the handler must see the same i.
        self.last = max(0, (self.stores - 1) // 2)
        if not self.first:
            self.first = self.last
        if self.begin <= pc < self.end and 15000 <= self.last < 20000:
            self.late_in_loop = True

    def _return(self, mepc: int) -> None:
        assert self.next_pc is None, "MRET before the expected instruction retired"
        if self.timer:
            assert self.interrupted_pc == mepc, f"Unexpected timer return to {mepc:#x}"
            self.interrupted_pc = None
        else:
            assert mepc == self.begin, f"Wrong MRET target {mepc:#x}"
            assert self.stores == 4 * (self.returns + 1), (
                f"{self.stores} stores before MRET {self.returns + 1}"
            )
        self.next_pc = mepc
        self.returns += 1

    def _retire(self, pc: int, store: bool) -> None:
        # The core flushes MRET out of the ROB. Only its target retires here.
        assert pc not in (self.mret, self.mret + 4), f"MRET fall-through at {pc:#x}"
        if self.next_pc is not None:
            assert pc == self.next_pc, f"Retired {pc:#x}, expected {self.next_pc:#x}"
            self.next_pc = None
        elif not self.timer:
            assert pc != self.begin, "Return target retired without MRET"
        if store and self.begin <= pc < self.end:
            self.stores += 1

    def sample(self) -> None:
        """Sample the combinational retirement and transfer events at the CPU edge."""
        cpu, rob = self.cpu, self.rob
        if int(cpu.rst_self.value):
            return
        if (
            not self.timer
            and int(rob.serial_state.value) == SERIAL_MRET_EXEC
            and int(rob.head_valid.value)
            and int(rob.head_pc.value) == self.mret
            and not int(cpu.sq_committed_empty.value)
        ):
            assert not int(cpu.mret_start.value), "MRET started before drain"
            self.wait_cycles += 1
        if int(cpu.trap_taken.value):
            self._interrupt(
                int(cpu.trap_cause_internal.value), int(cpu.trap_pc_internal.value)
            )
        if int(cpu.mret_taken.value):
            assert int(rob.head_valid.value) and int(rob.head_pc.value) == self.mret
            assert int(cpu.mret_start.value), "MRET taken without a start"
            assert int(cpu.sq_committed_empty.value), "MRET taken before drain"
            self._return(int(cpu.csr_mepc.value))
        for commit in self.commits:
            packet = int(commit.handle.value)
            if commit.field(packet, "valid"):
                self._retire(
                    commit.field(packet, "pc"), bool(commit.field(packet, "is_store"))
                )

    def verify(self, output: str) -> str:
        """Require a complete trace and exactly one matching record before PASS."""
        assert self.next_pc is None and self.interrupted_pc is None, (
            "Incomplete trap return"
        )
        if self.timer:
            assert self.irqs == self.returns and self.irqs >= 2, (
                f"{self.irqs} MTIs, {self.returns} returns"
            )
            assert self.stores == 40000, f"Retired {self.stores} loop stores"
            assert 0 < self.first < 5000, f"No early MTI, first at {self.first}"
            assert self.late_in_loop, (
                f"No late MTI inside the loop, last at {self.last}"
            )
            expected = (
                f"MTI loop=0x00004E1F irqs=0x{self.irqs:08X} first=0x{self.first:08X} "
                f"last=0x{self.last:08X} acc=0x16F3EB0A"
            )
        else:
            assert self.returns == 16, f"Observed {self.returns} MRET returns"
            assert self.stores == 64, f"Retired {self.stores} drain stores"
            assert self.wait_cycles, "No MRET waited for committed stores"
            expected = f"MRET returns=0x{self.returns:08X} store_or=0x00000000"
        lines = output.splitlines()
        prefix = "MTI loop=" if self.timer else "MRET returns="
        assert (
            lines[-2:] == [expected, program.PASS_MARKER] and output.count(prefix) == 1
        ), f"Expected one final record {expected!r}, got {output!r}"
        detail = (
            f"{self.irqs} MTIs"
            if self.timer
            else f"{self.wait_cycles} drain wait cycles"
        )
        return f"{self.stores} retired stores, {self.returns} returns, {detail}"
