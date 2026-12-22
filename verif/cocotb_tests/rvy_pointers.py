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

"""Turn the addresses in registers into pointers for RVY capability-mode benches."""

from config import RVY
from models.rvy_cap_model import pack


def rvy_pointer_operand(address: int) -> int:
    """Return the base register value a bench drives for an address.

    With RVY it is the Infinite capability at that address, which authorises
    what the address alone does without RVY; without RVY it is the address.
    """
    return pack(address) if RVY else address


def rvy_pointer_instructions(root_reg: int, pointer_regs: tuple[int, ...]) -> list[int]:
    """Return instructions that turn the addresses in pointer_regs into pointers.

    A capability-mode program gives a capability wherever an address is used:
    the operand a whole CSR write puts in mtvec, stvec, mepc or sepc, and the
    base register of a load, store, LR or SC. An integer there has no tag, so
    the fetch or the access it authorises faults. The sequence is the one a
    program runs at its entry: AUIPC copies PCC, which is the Infinite
    capability from reset and stays it through these suites' traps and
    returns, into root_reg, and YADDRW gives each pointer register that
    capability with the register's own address:

        auipc  root_reg, 0
        yaddrw reg, root_reg, reg      (for each reg)

    root_reg is overwritten. The list is empty without RVY, where the
    registers are used as they are.
    """
    if not RVY:
        return []
    auipc = (root_reg << 7) | 0x17
    # YADDRW rd, cs1, rs2: funct7 0001011, funct3 000, opcode 0x7B.
    return [auipc] + [
        (0b0001011 << 25) | (reg << 20) | (root_reg << 15) | (reg << 7) | 0x7B
        for reg in pointer_regs
    ]
