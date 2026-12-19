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

"""Architectural state shared by the CPU and commit-level Zicsr tests."""

from dataclasses import dataclass

FFLAGS, FRM, FCSR, MSCRATCH = 1, 2, 3, 0x340
ADDRESSES = (FFLAGS, FRM, FCSR, MSCRATCH)
# x1 contains zero, distinguishing CSRRS x1 from a suppressed CSRRS x0.
CSR_CASES = [
    (address, op, field)
    for address in ADDRESSES
    for op in (1, 2, 3, 5, 6, 7)
    for field in ((0, 1, 31) if op & 4 else (0, 1, 3, 4, 31))
]


@dataclass
class CsrState:
    """Store the aliased FP fields once and keep all 64 bits of mscratch."""

    flags: int = 0
    rounding: int = 0
    scratch: int = 0

    def read(self, address: int) -> int:
        """Read an architectural alias before applying a write."""
        return {
            FFLAGS: self.flags,
            FRM: self.rounding,
            FCSR: self.rounding << 5 | self.flags,
            MSCRATCH: self.scratch,
        }[address]

    def apply(self, address: int, op: int, operand: int) -> int:
        """Apply register or immediate write, set or clear and return old data."""
        old = self.read(address)
        if op in (1, 5):
            new = operand
        elif op in (2, 6):
            new = old | operand
        else:
            assert op in (3, 7)
            new = old & ~operand
        if address in (FFLAGS, FCSR):
            self.flags = new & 31
        if address in (FRM, FCSR):
            self.rounding = (new >> (5 if address == FCSR else 0)) & 7
        if address == MSCRATCH:
            self.scratch = new
        return old
