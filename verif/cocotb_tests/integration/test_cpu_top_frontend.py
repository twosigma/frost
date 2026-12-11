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

"""Exercise instruction fetch and prediction with programs running on cpu_top."""

from typing import Any

import cocotb
from cocotb_tests.integration.test_cpu_top import System, addi, csr, load, store
from encoders.instruction_encode import (
    enc_fence_i,
    enc_i,
    enc_i_jalr,
    enc_j,
    enc_lui,
    enc_mret,
)


@cocotb.test()
async def fence_i_refetches_both_pages(dut: Any) -> None:
    """Execute a warm, split ADDI after replacing both halves and fencing."""
    s = System(dut, boot=0x8000_0100)
    target = 0x8000_1FFE
    second_page = 0x8000_5000
    root, middle, leaves = 0x8000_6000, 0x8000_7000, 0x8000_8000

    def put64(address: int, value: int) -> None:
        s.program([value & 0xFFFF_FFFF, value >> 32], address)

    # Sv39 identity maps the MMIO superpage, caller and first target page.
    # The second halfword needs the translation of the next virtual page.
    put64(root + 8, (s.device_base >> 2) | 0xC7)  # V R W A D
    put64(root + 16, (middle >> 2) | 1)
    put64(middle, (leaves >> 2) | 1)
    for vpn, page in enumerate((0x8000_0000, 0x8000_1000, second_page)):
        put64(leaves + 8 * vpn, (page >> 2) | 0xCF)  # V R W X A D

    old = addi(10, 0, 1)
    new = addi(10, 9, 40)
    # Leave the old high half in the physically adjacent page as a decoy.
    # A mix of old and new halves uses x1 or x8 instead of x9.
    ret = enc_i_jalr(0, 1, 0)
    s.program([old, ret], target)
    s.program([old >> 16], second_page)
    s.program([ret], second_page + 2)
    put64(s.boot + 0x80, (8 << 60) | (root >> 12))
    put64(s.boot + 0x88, target)
    s.program([new], s.boot + 0x90)
    s.program(
        [
            0x0000_0317,  # auipc x6, 0
            load(7, 6, 0x80, 3),
            csr(0, 7, 0x180),  # satp
            0x1200_0073,  # sfence.vma
            addi(7, 0, 1),
            enc_i(11, 7, 1, 7),  # slli x7, x7, 11
            csr(0, 7, 0x300),  # mstatus.MPP = S
            addi(7, 6, 0x100),
            csr(0, 7, 0x341),  # mepc
            enc_mret(),
        ]
    )
    call = enc_i_jalr(0, 8, 1)
    s.program(
        [
            load(8, 6, 0x88, 3),
            addi(9, 0, 2),
            enc_lui(12, s.device_base >> 12),
            call,
            addi(11, 10, 0),  # save the warm result
            load(13, 6, 0x90, 5),  # lhu
            load(14, 6, 0x92, 5),
            store(13, 8, 0, 1),  # sh at page offset 0xffe
            store(14, 8, 2, 1),  # sh at page offset 0
            enc_fence_i(),
            call,
            store(11, 12, 0x10, 3),
            store(10, 12, 0x18, 3),
            enc_j(0, 0),
        ],
        s.boot + 0x100,
    )

    fetch = dut.hart.cached_fetch

    def observe() -> None:
        if int(fetch.i_invalidate.value):
            dut._log.info("cycle %d cached fetch invalidate", s.cycle)
        if int(fetch.o_line_req_valid.value) and int(fetch.i_line_req_ready.value):
            addr = int(fetch.o_line_req_addr.value)
            if addr in (target & ~31, second_page):
                dut._log.info("cycle %d fetch line %#x", s.cycle, addr)

    await s.reset()
    s.before_edge = observe
    after = await s.until_write(s.device_base + 0x18)
    before = next(v for _, a, v in s.effects if a == s.device_base + 0x10)
    dut._log.info("ADDI at %#x before=%#x after=%#x", target, before, after)
    assert before == 1, "failed to warm both instruction pages"
    assert after == 42, f"expected {new:#010x} after FENCE.I, got x10={after:#x}"
