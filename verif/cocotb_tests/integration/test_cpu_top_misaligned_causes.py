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

"""Compare exception causes for misaligned accesses across Bare and Sv39 paths."""

from typing import Any

import cocotb

from testrig import atomics

from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import (
    System,
    addi,
    csr,
    load,
    store,
    trap_program,
)

PA_UNMAPPED = 0x40031001
VA_UNMAPPED = 0x200001
LEAF_RW = 0xC7
LEAF_XO = 0x49


def _write_pt(system: System, leaf_flags: int) -> None:
    """Install a 3-level Sv39 map from VA_UNMAPPED to PA_UNMAPPED."""
    for addr, pte in (
        (0x80002000, (0x80003 << 10) | 0x01),
        (0x80003008, (0x80004 << 10) | 0x01),
        (0x80004000, ((PA_UNMAPPED >> 12) << 10) | leaf_flags),
    ):
        for byte in range(8):
            system.memory[addr + byte] = (pte >> (8 * byte)) & 255


async def _run_case(
    dut: Any, insn: int, leaf_flags: int | None
) -> tuple[int, int, int]:
    """Execute one misaligned instruction and return (mcause, mepc, mtval)."""
    system = System(dut)
    translated = leaf_flags is not None
    address = VA_UNMAPPED if translated else PA_UNMAPPED
    body = []
    if translated:
        assert leaf_flags is not None
        _write_pt(system, leaf_flags)
        body += literal(11, (8 << 60) | 0x80002) + [csr(0, 11, 0x180), 0x12000073]
        body += literal(11, 0x20800) + [csr(0, 11, 0x300)]
    body += literal(4, address) + [addi(7, 0, 0x5A)]
    fault_idx = len(body)
    body.append(insn)
    fault_pc = trap_program(system, body) + 4 * fault_idx
    await system.reset()
    for _ in range(20000):
        await system.step()
        effects = {addr: val for _, addr, val in system.effects}
        assert 0x40000008 not in effects, "Misaligned access completed without a trap"
        if 0x40000020 in effects:
            break
    else:
        raise AssertionError("Misaligned access did not report a trap")
    assert not any(
        0x40031000 <= addr < 0x40031040 for _, _, addr, *_ in system.transactions
    )
    cause = effects[0x40000010]
    epc = effects[0x40000018]
    tval = effects[0x40000020]
    assert epc == fault_pc, (hex(epc), hex(fault_pc))
    assert tval == address, (hex(tval), hex(address))
    return cause, epc, tval


@cocotb.test()
async def misaligned_causes_by_path(dut: Any) -> None:
    """Compare Bare and Sv39 trap causes for loads, stores and atomics at PA 0x40031001."""
    assist = bool(int(dut.MISALIGNED_HW.value))
    lw_insn = load(5, 4, 0, 2)
    sw_insn = store(7, 4, 0, 2)
    lr_insn = (2 << 27) | (4 << 15) | (2 << 12) | (5 << 7) | 0x2F
    amo_insn = (1 << 27) | (7 << 20) | (4 << 15) | (2 << 12) | (6 << 7) | 0x2F

    sc_insn = (3 << 27) | (7 << 20) | (4 << 15) | (2 << 12) | (6 << 7) | 0x2F

    # Sv39 must first grant the access. The execute-only leaf denies both
    # reads and writes. With permission, PMA rejects the same PA as Bare.
    for name, insn, access_fault, page_fault in (
        ("lw", lw_insn, 5, 13),
        ("lr", lr_insn, 5, 13),
        ("sw", sw_insn, 7, 15),
        ("sc", sc_insn, 7, 15),
        ("amo", amo_insn, 7, 15),
    ):
        for mode, flags, expected in (
            ("bare", None, access_fault),
            ("sv39_rw", LEAF_RW, access_fault),
            ("sv39_xo", LEAF_XO, page_fault),
        ):
            cause, epc, tval = await _run_case(dut, insn, flags)
            dut._log.info(
                "assist=%d %s_%s cause=%d epc=%#x tval=%#x",
                int(assist),
                name,
                mode,
                cause,
                epc,
                tval,
            )
            assert cause == expected, (name, mode, cause, expected)


@cocotb.test()
async def misaligned_atomics_after_lr(dut: Any) -> None:
    """Check the faulting destination and both sides of a 4 KiB crossing."""
    # Both pages allow aligned atomics. A v2.1 requires aligned LR/SC
    # even for a mismatched SC. FROST has no misaligned AMO granule and
    # raises 4 or 6 for these addresses with either assist setting.
    before = 0xFEDC_BA98_7654_3210
    after = 0x0123_4567_89AB_CDEF
    image = before.to_bytes(8, "little") + after.to_bytes(8, "little")
    for boundary in (0x8000_4000, 0x4000):
        for width, offset in ((4, 3), (8, 4)):
            aligned = boundary - width
            address = aligned + offset
            # LR.W reads the high word and sign extends it on RV64.
            old = 0xFFFF_FFFF_FEDC_BA98 if width == 4 else before
            for insn, cause in (
                (atomics.lr(6, 9, width, aq=1), 4),
                (atomics.sc(6, 7, 9, width, rl=1), 6),
                (atomics.amo("amoswap", 6, 7, 9, width, aq=1, rl=1), 6),
            ):
                tag = f"{insn.text} at {address:#x}"
                system = System(dut)
                for i, byte in enumerate(image, boundary - 8):
                    system.memory[i] = byte
                body = literal(4, aligned) + [
                    addi(9, 4, offset),
                    addi(6, 0, 0x555),
                    addi(7, 0, 0x5A),
                    atomics.lr(5, 4, width).word,
                    insn.word,
                ]
                # Report both registers and read back through the hart,
                # so a partial write still in cache cannot escape detection.
                handler = (
                    store(5, 1, 0x28, 3),
                    store(6, 1, 0x30, 3),
                    load(11, 4, width - 8, 3),
                    load(12, 4, width, 3),
                    store(11, 1, 0x38, 3),
                    store(12, 1, 0x40, 3),
                )
                start = trap_program(system, body, trap_prefix=handler)
                pc = start + 4 * (len(body) - 1)
                await system.reset()
                for _ in range(20000):
                    await system.step()
                    reports = {a: v for _, a, v in system.effects}
                    assert 0x40000008 not in reports, f"{tag} retired"
                    if 0x40000020 in reports:
                        break
                else:
                    raise AssertionError(f"{tag} did not report a trap")
                expected = {
                    0x40000010: cause,
                    0x40000018: pc,
                    0x40000020: address,
                    0x40000028: old,
                    0x40000030: 0x555,
                    0x40000038: before,
                    0x40000040: after,
                }
                for reg, value in expected.items():
                    assert reports.get(reg) == value, (tag, hex(reg), value, reports)
