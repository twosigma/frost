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

"""Drive straight-line words and check every instruction and integer write."""

from dataclasses import dataclass

from cocotb.triggers import FallingEdge, RisingEdge

from cocotb_tests.directed import CheckedBins
from cocotb_tests.test_helpers import DUTInterface
from config import NOP_INSTRUCTION


@dataclass(frozen=True)
class Result:
    """Expected retirement of one parcel or native instruction, including x0."""

    code: int
    rd: int
    value: int
    key: tuple

    @property
    def csr(self) -> bool:
        """Only Zicsr instructions in these streams use SYSTEM."""
        return (self.code & 127) == 0x73


async def run_stream(
    bus: DUTInterface, program: list[Result], bins: CheckedBins
) -> None:
    """Match PCs in order and both write ports, including disabled cycles.

    Place words by fetch PC so a held or re-requested window gets the same
    bytes. Start a fresh stream only after the preceding writes drain.
    """
    core = bus.dut.device_under_test
    words: list[int] = []
    offsets = []
    size = 0
    for inst in program:
        offsets.append(size)
        if size & 2:
            assert inst.code & 3 != 3
            words[-1] |= inst.code << 16
        else:
            words.append(inst.code)
        size += 4 if inst.code & 3 == 3 else 2
    assert size % 4 == 0

    base = None
    retired = 0
    last_retire = 0
    due: dict[tuple[int, int], Result] = {}
    csr = None
    final = {}
    for cycle in range(100 + 30 * len(program)):
        await FallingEdge(bus.clock)
        pc = int(bus.dut.o_pc.value)
        if base is None and bus.is_ready() and not pc & 3:
            base = pc
        index = (pc - base) // 4 if base is not None else -1
        bus.instruction = words[index] if 0 <= index < len(words) else NOP_INSTRUCTION
        await RisingEdge(bus.clock)
        assert not core.trap_taken.value, (cycle, retired)
        assert bool(core.csr_commit_fire.value) == (csr is not None)
        if csr is not None:
            op, source = (csr.code >> 12) & 7, (csr.code >> 15) & 31
            intent = (op & 3) == 1 or source != 0
            assert int(core.csr_file_inst.i_csr_op.value) == (
                op if intent else op & 4
            ), csr
            assert int(core.csr_file_inst.i_csr_address.value) == csr.code >> 20
            csr = None
        for port, prefix in enumerate(("dbg_commit", "dbg_commit_2")):
            # ALU writes follow retirement by one cycle. Reading a CSR
            # adds the registered read stage before port zero writes rd.
            write = due.pop((cycle, port), None)
            enabled = int(getattr(core, f"dbg_port{port}_int_we").value)
            assert enabled == (write is not None), (cycle, port, write, enabled)
            if write is not None:
                addr = int(getattr(core, f"dbg_port{port}_int_addr").value)
                data = int(getattr(core, f"dbg_port{port}_int_data").value)
                bins.check(write.key, (addr, data), (write.rd, write.value))
                final[addr] = data
            if not int(getattr(core, f"{prefix}_valid").value):
                continue
            address = int(getattr(core, f"{prefix}_pc").value)
            valid = int(getattr(core, f"{prefix}_dest_valid").value)
            if base is None or not base <= address < base + size:
                assert not valid, (cycle, address)
                continue
            inst = program[retired]
            assert address == base + offsets[retired], (address, retired, inst)
            retired += 1
            last_retire = cycle
            bins.accept(inst.key)
            if inst.csr:
                assert port == 0
                csr = inst
            if not inst.rd:
                bins.check(inst.key, valid, 0)
                continue
            assert valid and not int(getattr(core, f"{prefix}_dest_rf").value), inst
            assert int(getattr(core, f"{prefix}_dest_reg").value) == inst.rd, inst
            if not inst.csr:
                assert int(getattr(core, f"{prefix}_value").value) == inst.value, inst
            slot = (cycle + 1 + int(inst.csr), port)
            assert slot not in due
            due[slot] = inst
        # Also observe the no-write cycles following a final x0.
        if (
            retired == len(program)
            and not due
            and csr is None
            and cycle >= last_retire + 3
        ):
            break
    else:
        raise AssertionError(("missing retirement", retired, len(program), due))
    for reg, value in final.items():
        assert bus.read_register(reg) == value, (reg, value)
