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

"""Physical memory attribute boundaries seen through the whole core.

Three groups, each judged at the core's own ports:

* Instruction fetch at the end of executable low BRAM (0x20000), with Bare and
  Sv39 translation. Only a parcel that is really needed may fault.
* Scalar atomics, LR and misaligned loads at the end of low BRAM (0x40000).
* AXI attributes of accesses to low BRAM mapped with each Svpbmt type.
"""

from typing import Any

import cocotb
from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import (
    BRAM_END,
    System,
    addi,
    csr,
    load,
    store,
    trap_program,
)

# Data reaches all 256 KiB of low BRAM, instruction fetch only the first 128 KiB.
CODE_END = 0x20000
# Page tables live in cached DDR, where the walker may read them.
ROOT = 0x80002000
MIDDLE = 0x80003000
LAST = 0x80004000
LEAF_RX = 0x4B  # V, R, X, A
LEAF_RWX = 0xCF  # V, R, W, X, A, D
LEAF_RW = 0xC7  # V, R, W, A, D
DEVICE = 0x40000000
FALL_THROUGH = DEVICE + 8
CAUSE_WRITE = DEVICE + 0x10
EPC_WRITE = DEVICE + 0x18
TVAL_WRITE = DEVICE + 0x20

# The fetch cases link through x13: x1 holds the trap program's MMIO base.
C_NOP = 0x0001
C_JR = 0x8682  # c.jr x13
RET = 0x00068067  # jalr x0, 0(x13)
CALL = 0x000286E7  # jalr x13, 0(x5)


def _halves(*parcels: int) -> bytes:
    """Join 16-bit parcels into memory bytes."""
    return b"".join(parcel.to_bytes(2, "little") for parcel in parcels)


def _word(instruction: int) -> bytes:
    return instruction.to_bytes(4, "little")


def _put(system: System, address: int, data: bytes) -> None:
    system.memory.update(enumerate(data, address))


def _put64(system: System, address: int, value: int) -> None:
    _put(system, address, value.to_bytes(8, "little"))


def _sv39_supervisor(system: System) -> list[int]:
    """Identity-map the code, fetch boundary and MMIO pages, then enter S mode.

    The leaf for page 0x20000 grants X, so only the PMA can refuse a fetch there.
    """
    _put64(system, ROOT, (MIDDLE >> 2) | 1)
    _put64(system, ROOT + 8, (DEVICE >> 2) | LEAF_RW)  # 1 GiB device leaf
    _put64(system, MIDDLE, (LAST >> 2) | 1)
    for page, flags in ((0x1000, LEAF_RX), (0x1F000, LEAF_RX), (0x20000, LEAF_RWX)):
        _put64(system, LAST + 8 * (page >> 12), (page >> 2) | flags)
    code = literal(11, (8 << 60) | (ROOT >> 12)) + [csr(0, 11, 0x180), 0x12000073]
    code += literal(11, 1 << 11) + [csr(0, 11, 0x300)]  # mstatus.MPP = S
    # auipc; addi; csrw mepc; mret: continue in S mode at the next instruction.
    return code + [0x00000597, addi(11, 11, 16), csr(0, 11, 0x341), 0x30200073]


async def _run_until(system: System, dut: Any, *addresses: int) -> dict[int, int]:
    """Step until one of the report addresses is written; return all writes."""
    for _ in range(20000):
        await system.step()
        effects = {address: value for _, address, value in system.effects}
        if any(address in effects for address in addresses):
            return effects
    raise AssertionError(f"no report: {system.transactions[-12:]}")


# (bytes at the address, entry, expected (mcause, mepc, mtval) or None)
FETCH_CASES: dict[str, tuple[int, bytes, int, tuple[int, int, int] | None]] = {
    # A compressed parcel in the last executable halfword needs nothing above it.
    "last_parcel_compressed": (CODE_END - 2, _halves(C_JR), CODE_END - 2, None),
    # A 32-bit instruction that ends at the boundary executes.
    "last_word": (CODE_END - 4, _word(RET), CODE_END - 4, None),
    # A 32-bit RET split by the boundary would return if the upper parcel were
    # read, so completing it would show up as a fall-through instead of a trap.
    "split_across_end": (
        CODE_END - 2,
        _word(RET),
        CODE_END - 2,
        (1, CODE_END - 2, CODE_END),
    ),
    # Sequential fetch off the end: two c.nops retire, then 0x20000 faults
    # although it holds a RET parcel.
    "sequential_off_end": (
        CODE_END - 4,
        _halves(C_NOP, C_NOP, C_JR),
        CODE_END - 4,
        (1, CODE_END, CODE_END),
    ),
}


@cocotb.test()
@cocotb.parametrize(shape=list(FETCH_CASES), translated=[False, True])
async def fetch_at_executable_bram_end(dut: Any, shape: str, translated: bool) -> None:
    """Fault instruction fetch only for parcels at or above 0x20000."""
    address, data, entry, fault = FETCH_CASES[shape]
    system = System(dut)
    _put(system, address, data)
    body = _sv39_supervisor(system) if translated else []
    body += literal(5, entry)
    body.append(CALL)
    trap_program(system, body)
    await system.reset()
    effects = await _run_until(system, dut, FALL_THROUGH, TVAL_WRITE)
    observed = (
        None
        if FALL_THROUGH in effects
        else (effects[CAUSE_WRITE], effects[EPC_WRITE], effects[TVAL_WRITE])
    )
    dut._log.info("fetch %s translated=%d -> %s", shape, translated, observed)
    assert observed == fault, (shape, translated, observed, fault)


def _atomic(funct5: int, rd: int, address: int, value: int = 0) -> int:
    """Encode a doubleword AMO, LR or SC."""
    return (
        (funct5 << 27) | (value << 20) | (address << 15) | (3 << 12) | (rd << 7) | 0x2F
    )


# name: (instruction with rs1 = x4, address, expected mcause or None)
BRAM_END_CASES: dict[str, tuple[int, int, int | None]] = {
    "amoadd_last_dword": (_atomic(0, 5, 4, 6), BRAM_END - 8, None),
    "lr_last_dword": (_atomic(2, 5, 4), BRAM_END - 8, None),
    "amoadd_past_end": (_atomic(0, 5, 4), BRAM_END, 7),
    "lr_past_end": (_atomic(2, 5, 4), BRAM_END, 5),
    # Only the first byte is checked against the PMA. It is mapped BRAM, so the
    # access keeps the address-misaligned cause although later bytes are unmapped.
    "lw_across_end": (load(5, 4, 0, 2), BRAM_END - 2, 4),
    "lw_past_end_misaligned": (load(5, 4, 0, 2), BRAM_END + 1, 5),
}


@cocotb.test()
@cocotb.parametrize(case=list(BRAM_END_CASES))
async def data_at_bram_end(dut: Any, case: str) -> None:
    """Check scalar faults and bus traffic at the 256 KiB end of low BRAM."""
    instruction, address, cause = BRAM_END_CASES[case]
    old = 0x1122334455667788
    addend = 1
    writes = case == "amoadd_last_dword"
    system = System(dut)
    _put64(system, BRAM_END - 8, old)
    body = literal(4, address)
    if writes:
        body.append(addi(6, 0, addend))
    index = len(body)
    body.append(instruction)
    if cause is None:
        body.append(store(5, 1, 0x50, 3))
    fault_pc = trap_program(system, body) + 4 * index
    await system.reset()
    effects = await _run_until(system, dut, FALL_THROUGH, TVAL_WRITE)
    traffic = [
        (kind, addr, size)
        for _, kind, addr, size, *_ in system.transactions
        if BRAM_END - 64 <= addr < BRAM_END + 64
    ]
    dut._log.info("bram end %s: traffic=%s report=%s", case, traffic, effects)
    if cause is None:
        assert TVAL_WRITE not in effects
        expected = [("read", address, 3)]
        if writes:
            expected.append(("write", address, 3))
        assert traffic == expected, traffic
        assert effects[DEVICE + 0x50] == old
        stored = bytes(system.memory[address + lane] for lane in range(8))
        assert int.from_bytes(stored, "little") == old + (addend if writes else 0)
    else:
        assert effects[CAUSE_WRITE] == cause
        assert effects[EPC_WRITE] == fault_pc
        assert effects[TVAL_WRITE] == address
        assert not traffic, traffic


# Svpbmt over low BRAM (no uncached alias): PMA = 0, NC = 1, IO = 2.
DATA_VA = 0x200000
DATA_PA = 0x18000


def map_low_bram(system: System, pbmt: int) -> list[int]:
    """Map x4 (VA 0x200000) to DATA_PA with the given PBMT; use MPRV for data."""
    _put64(system, ROOT, (MIDDLE >> 2) | 1)
    _put64(system, MIDDLE + 8, (LAST >> 2) | 1)
    _put64(system, LAST, (pbmt << 61) | (DATA_PA >> 2) | LEAF_RW)
    return [
        *literal(11, 1 << 62),
        csr(0, 11, 0x30A),  # menvcfg.PBMTE
        *literal(11, (8 << 60) | (ROOT >> 12)),
        csr(0, 11, 0x180),
        0x12000073,  # sfence.vma
        *literal(11, 0x20800),
        csr(0, 11, 0x300),  # MPRV = 1, MPP = S
        *literal(4, DATA_VA),
    ]


def data_transfers(system: System) -> list[tuple[str, int, int, int]]:
    """Return (kind, address, size, cache) for every transfer in the data line."""
    return [
        (kind, addr, size, cache)
        for _, kind, addr, size, cache, _ in system.transactions
        if DATA_PA <= addr < DATA_PA + 64
    ]


def check_device(dut: Any, pbmt: int, transfers: list, accesses: list) -> None:
    """Require one Device transfer per access, with its own address and size.

    accesses lists the (address, size) pairs the program makes, in order. NC and
    IO share the rule.
    """
    dut._log.info(
        "pbmt=%d (address, size, AxCACHE): %s",
        pbmt,
        [(kind, hex(addr), size, hex(cache)) for kind, addr, size, cache in transfers],
    )
    assert [transfer[1:] for transfer in transfers] == [
        (addr, size, 0) for addr, size in accesses
    ], (pbmt, transfers)


async def _scalar_pbmt_access(dut: Any, pbmt: int, write: bool) -> list:
    """Run one byte load or store of DATA_PA + 3 and return its transfers."""
    system = System(dut)
    _put(system, DATA_PA, bytes(range(0xA0, 0xC0)))
    body = map_low_bram(system, pbmt)
    if write:
        body += [addi(5, 0, 0x5A), store(5, 4, 3, 0)]
    else:
        body += [load(5, 4, 3, 4)]  # lbu
    body += [
        0x0FF0000F,  # fence iorw,iorw
        csr(0, 0, 0x300),  # leave MPRV before the MMIO report
        store(5, 1, 0x28, 3),
    ]
    trap_program(system, body)
    await system.reset()
    effects = await _run_until(system, dut, DEVICE + 0x28, TVAL_WRITE)
    assert TVAL_WRITE not in effects, effects
    transfers = data_transfers(system)
    assert [kind for kind, *_ in transfers] == ["write" if write else "read"]
    assert effects[DEVICE + 0x28] == (0x5A if write else 0xA3)
    if write:
        assert system.memory[DATA_PA + 3] == 0x5A
    return transfers


@cocotb.test()
async def bram_pbmt_attribute_controls(dut: Any) -> None:
    """Check the write-through attributes of a PMA page and an IO byte load."""
    assert await _scalar_pbmt_access(dut, 0, False) == [("read", DATA_PA, 3, 0xE)]
    assert await _scalar_pbmt_access(dut, 0, True) == [("write", DATA_PA + 3, 0, 0x6)]
    assert await _scalar_pbmt_access(dut, 2, False) == [("read", DATA_PA + 3, 0, 0)]


@cocotb.test()
@cocotb.parametrize(access=["nc_load", "nc_store", "io_store"])
async def bram_pbmt_scalar_is_device(dut: Any, access: str) -> None:
    """Require Device attributes for scalar NC accesses and IO stores."""
    pbmt = 1 if access.startswith("nc") else 2
    write = access.endswith("store")
    transfers = await _scalar_pbmt_access(dut, pbmt, write)
    check_device(dut, pbmt, transfers, [(DATA_PA + 3, 0)])
