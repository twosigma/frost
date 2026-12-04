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

"""Case matrices and reference checks for the cached DDR profile tests."""

from itertools import product

from config import RVY_TAG_TABLE_BYTES

BASE = 0x8000_0000
# The end of cached memory: RVY's tag table takes the top of DDR.
END = 0xC000_0000 - RVY_TAG_TABLE_BYTES
MASK64 = (1 << 64) - 1
CBO = ("inval", "clean", "flush", "zero")


def opposite_frame(pa: int) -> int:
    """Return pa's offset in the frame as far from the end as pa's is from the start."""
    return BASE + END - 0x1000 - (pa & ~0xFFF) + (pa & 0xFFF)


CBO_CASES = tuple(product(CBO, (0, 31, 32, 63)))
RESERVATIONS = tuple(product((4, 8), (0, 8, 31, 32, 63, 64)))

# A cold image and a different dirty image of three consecutive blocks.
# No byte in either image is zero. Each byte identifies its position.
COLD = bytes(range(1, 193))
DIRTY = bytes(255 - b for b in COLD)


def check_block(kind: str, coherent: bytes, memory: bytes) -> None:
    """Check the two complete guard blocks as well as the operated block."""
    visible = {"inval": COLD[64:128], "zero": bytes(64)}.get(kind, DIRTY[64:128])
    backing = DIRTY if kind in ("clean", "flush") else COLD
    assert coherent == DIRTY[:64] + visible + DIRTY[128:], (kind, coherent.hex())
    assert memory == COLD[:64] + backing[64:128] + COLD[128:], (kind, memory.hex())


def check_reservation(offset: int, held: list[bool], cuts: list[int]) -> None:
    """Separate the profile ceiling from FROST's narrower invalidation set."""
    assert len(held) >= 2 and held[0]
    if offset >= 64:
        assert all(held), "DMA outside the 64-byte block cancelled the LR"
    if offset < 32:
        assert len(cuts) == 1, cuts
        edge = cuts[0]
        assert 0 <= edge < len(held) - 1
        assert all(held[: edge + 1]) and not any(held[edge + 1 :]), (offset, held)
    else:
        assert all(held) and not cuts, (offset, held, cuts)


def edge_addresses(width: int) -> tuple[int, ...]:
    """First and last operand and each side of page, line and sector edges."""
    page = BASE + 0x2000
    return (
        BASE,
        page - width,
        page,
        page + 64 - width,
        page + 64,
        page + 160 - width,
        page + 160,
        END - width,
    )


LRSC_CASES = tuple((w, pa) for w in (4, 8) for pa in edge_addresses(w))
PROGRESS_LIMIT = 2000


def extend(value: int, width: int) -> int:
    """RV64 sign extension of a word or doubleword at retirement."""
    sign = 1 << (8 * width - 1)
    return ((value ^ sign) - sign) & MASK64


def check_progress(
    width: int,
    before: int,
    after: int,
    lrs: list[int],
    scs: list[int],
    elapsed: int,
    final: int,
) -> None:
    """Require a lost first attempt and a bounded successful retry."""
    assert len(lrs) == len(scs) >= 2
    assert lrs[0] == extend(before, width)
    assert all(value == extend(after, width) for value in lrs[1:])
    assert all(scs[:-1]) and scs[-1] == 0, scs
    assert 0 < elapsed <= PROGRESS_LIMIT
    assert final == (after + 1) % (1 << (8 * width))


FETCH_OFFSETS = (0, 28, 32, 60)
# ADDI x10,x0,0x135 and XORI x11,x9,0x6ca with x9=0x517. Both
# halfwords differ, as do the destination register and the result.
ENCODINGS = {0x13500513: (10, 0x135), 0x6CA4C593: (11, 0x3DD)}


def check_fetch(
    fill: int, decoded: int, rd: int, value: int, published: int | None
) -> None:
    """Allow either whole instruction during replacement, then only the new one."""
    assert fill in ENCODINGS, hex(fill)
    assert decoded == fill, (hex(decoded), hex(fill))
    assert (rd, value) == ENCODINGS[fill]
    if published is not None:
        assert fill == published, (hex(fill), hex(published))


AMO_OPS = (
    "amoadd",
    "amoswap",
    "amoxor",
    "amoand",
    "amoor",
    "amomin",
    "amomax",
    "amominu",
    "amomaxu",
)
AMO_CASES = tuple(
    (op, width, pa, order)
    for op, width, order in product(AMO_OPS, (4, 8), range(4))
    for pa in (BASE, END - width)
)
OPERAND = 0x3123_5716_712D_A29E
COMPETITOR = 0x9342_E1D0_9155_673B


def amo_result(op: str, width: int, old: int, operand: int = OPERAND) -> int:
    """Compute the value to install using width-limited integer arithmetic."""
    modulus = 1 << (width * 8)
    arg = operand % modulus
    # Compare signed operands by flipping the sign bit of their order key.
    sign = modulus // 2
    return {
        "amoadd": old + arg,
        "amoswap": arg,
        "amoxor": old ^ arg,
        "amoand": old & arg,
        "amoor": old | arg,
        "amomin": min(old, arg, key=lambda x: x ^ sign),
        "amomax": max(old, arg, key=lambda x: x ^ sign),
        "amominu": min(old, arg),
        "amomaxu": max(old, arg),
    }[op] % modulus


def check_amo(
    op: str,
    width: int,
    initial: int,
    old: int,
    installed: int,
    final: int,
    dma_read: int | None,
) -> None:
    """Check the entire serial history, including a subsequently overwritten AMO."""
    initial_new = amo_result(op, width, initial)
    if dma_read is not None:
        assert dma_read in (initial, initial_new)
        assert (old, installed, final) == (
            extend(initial, width),
            initial_new,
            initial_new,
        )
    else:
        other = COMPETITOR % (1 << (8 * width))
        other_new = amo_result(op, width, other)
        assert initial != other
        assert (old, installed, final) in (
            (extend(initial, width), initial_new, other),
            (extend(other, width), other_new, other_new),
        ), (op, width, initial, old, installed, final)


def check_external(case: int, phase: int, observed: bool) -> None:
    """Check live reservation retention or dirty writeback at the AXI boundary."""
    if case == 14:
        assert phase in (31, 64)
        assert observed == (phase == 64), f"14/{phase} DMA reservation"
    else:
        assert case == 17 and phase in (0, 1)
        assert observed == bool(phase), f"17/{phase} dirty writeback"


def challenge_external(case: int, phase: int, observed: bool) -> None:
    """Require the opposite external outcome to fail at the named check."""
    check_external(case, phase, observed)
    try:
        check_external(case, phase, not observed)
    except AssertionError as error:
        reason = "DMA reservation" if case == 14 else "dirty writeback"
        assert str(error).splitlines()[0] == f"{case}/{phase} {reason}"
    else:
        raise AssertionError(f"{case}/{phase} external mutant escaped")
    check_external(case, phase, observed)
