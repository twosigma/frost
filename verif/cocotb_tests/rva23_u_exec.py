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

"""RVA23U64 case selection, independent instruction bytes and raw result oracles."""

from __future__ import annotations

import ctypes
import struct
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from functools import cache

from .rva23_common import ALIAS, POISON, Events, Image, Layout, parse

NAMES = """RV64I M A F D C B Zicsr Zicntr Zihpm Ziccif Ziccrse Ziccamoa Zicclsm
Za64rs Zihintpause Zic64b Zicbom Zicbop Zicboz Zfhmin Zkt V Zvfhmin Zvbb Zvkt
Zihintntl Zicond Zimop Zcmop Zcb Zfa Zawrs Supm""".split()
MASK = (1 << 64) - 1
HIGH = 1 << 63
BLOCK = 0x40000040
INITIAL = struct.pack("<24Q", *(0x8877665544332211 + i for i in range(24)))
BOX = 0xFFFFFFFF00000000
PHASES = {8: 14, 9: 7, 17: 10, 19: 6, 21: 2, 25: 2, 29: 2, 32: 7, 33: 5}
MEMORY = {0, 2, *range(11, 21), 23, 30, 32, 33}
META = 17


@dataclass(frozen=True)
class Trial:
    """Identify one invocation, including negative protection settings."""

    case: int
    phase: int = 0

    @property
    def key(self) -> str:
        """Identify every mismatch by family and phase."""
        return f"{self.case}/{self.phase}"

    @property
    def op(self) -> int:
        """Map the phase to the leaf that must actually execute."""
        i, p = self.case, self.phase
        if i == 8 and p >= 2:
            return 35 + (p - 2) // 4
        if i == 9 and p >= 3:
            return 38
        if i == 17 and p:
            return min(41, 39 + (p - 1) // 2)
        if i == 19 and p >= 4:
            return 42
        if i == 29 and p:
            return 34
        if i == 32 and p:
            return (43, 44, 43, 44, 45, 46)[p - 1]
        return i

    @property
    def gate(self) -> int | None:
        """Return counter gate mode, ordered by privilege then disabled level."""
        if 35 <= self.op <= 38:
            return (self.phase - (3 if self.case == 9 else 2)) % 4
        return None

    @property
    def supervisor(self) -> bool:
        """Only the comparison reads of the counter shadows run in S."""
        return self.gate in (2, 3)

    @property
    def cause(self) -> int:
        """Determine the expected exit independently of the observed privilege."""
        i, p = self.case, self.phase
        if self.gate is not None:
            return 3 if self.gate == 3 else 2
        if (
            (i == 17 and 1 <= p <= 6)
            or (i == 19 and p >= 4)
            or (i == 29 and p)
            or (i == 32 and p in (3, 6))
        ):
            return 2
        if i == 33 and p in (1, 2):
            return 15 if p == 1 else 13
        return 8

    @property
    def operand(self) -> int:
        """Return the varying operand for the paired data and offset checks."""
        if self.case in (21, 25):
            return 0x1234 ^ (MASK if self.phase else 0)
        if self.case == 19 and self.phase < 4:
            return (0, 31, 32, 63)[self.phase]
        if self.case == 18:
            return 0x40003000
        if self.case == 10:
            return 0x40002000
        if self.case == 33 and self.phase < 4:
            return HIGH
        return 0

    @property
    def layout(self) -> Layout:
        """Include the trailing canary and all three blocks for memory trials."""
        words = META + len(results(self)) + 1 + (24 if self.case in MEMORY else 0)
        return Layout(self.case, self.phase, 8 * words)


TRIALS = tuple(Trial(i, p) for i in range(34) for p in range(PHASES.get(i, 1)))


def results(t: Trial) -> tuple[int, ...]:
    """Raw u64 payload. Zero placeholders for advancing counters are checked separately."""
    i, p = t.case, t.phase
    if t.gate is not None:
        return ((0xABC0, 0, 0xABC2, 0xABC3)[t.op - 35] if t.gate == 3 else POISON,)
    if i == 8:
        return (0xABC0, 0, 0xABC2) if p == 0 else (0, 0, 0)
    if i == 9:
        return (0xABC3, 0xABC3 + (3 if p == 0 else 0))
    if i == 17:
        return (int.from_bytes(INITIAL[64:72], "little"),) if not p else ()
    if i == 29:
        return tuple(range(1, 16, 2)) if not p else ()
    if i == 33:
        return (POISON if p in (1, 2) else 77,)
    if i in (22, 25):
        lanes = [
            n + 7 if i == 22 else (((n ^ t.operand) & 0x5678) + n) for n in range(8)
        ]
        return (
            ((32, 8) if i == 22 else ())
            + struct.unpack("<4Q", struct.pack("<8I", *lanes))
            + ((255,) if i == 25 else ())
        )
    operand = t.operand
    return {
        0: (MASK - 0x7FFFFFFF,),
        1: ((MASK * MASK) >> 64, HIGH, HIGH),
        2: (0, 7, 12),
        3: (BOX | 0x3FC00000, 0),
        4: (0x4008000000000000, 0),
        5: (8,),
        6: ((3 << 1) + 5, 64 - (1).bit_length(), HIGH),
        7: (0, 3, 7, 5, 0),
        10: (1, 2),
        11: (0, 0),
        12: (MASK - 1, HIGH),
        13: (int.from_bytes(INITIAL[125:133], "little"), 0x456789AB),
        14: (0, 0),
        15: (37, 5),
        16: (),
        18: (),
        19: (),
        20: (0xFFFFFFFFFFFF3C00, BOX | 0x3F800000),
        21: ((((operand ^ 0x5678) & 0x5678) + operand) & MASK,),
        23: (0xC00000003F800000, 0xC0003C00),
        24: ((0x018055AA << 33) | 0x8001AA55,),
        26: (0,) * 4,
        27: (0, 9, 9, 0, 9, 0),
        28: (0,) * 128,
        30: (63, 0xFFFFFFFF, 128, MASK),
        31: (BOX | 0x3F800000, BOX | 0x40000000, BOX | 0x40000000, 0, 1),
        32: (),
    }[i]


def memory(t: Trial) -> bytes:
    """Construct every final byte including untouched sectors and both guards."""
    i, p = t.case, t.phase
    m = bytearray(INITIAL)

    def put(at: int, value: int, size: int = 8) -> None:
        m[64 + at : 64 + at + size] = value.to_bytes(size, "little")

    if i == 0:
        put(0, 0xFFFFFFFF80000000)
    if i == 2:
        put(0, 12)
    if i == 11:
        put(0, 1)
        put(8, 1)
    if i == 12:
        put(0, 0xFFFFFFFE, 4)
        put(8, HIGH)
    if i == 13:
        put(61, 0x0123456789ABCDEF)
    if i == 14:
        for at in (0, 32):
            put(at, int.from_bytes(INITIAL[64 + at : 72 + at], "little") + 1)
    if i == 16 or (i == 19 and p < 4):
        put(0, 0, 64)
    # Every permitted cbo.inval executes as cbo.flush, including CBIE=11 (17/9).
    if i == 17 and p >= 7:
        put(0, 51)
        put(32, 52)
    if i == 20:
        put(0, 0x3C003C00, 4)
    if i == 23:
        put(0, 0xC0003C00, 4)
    if i == 30:
        put(0, 128, 1)
        put(2, 0xFFFF, 2)
    if i == 33 and p != 1:
        put(0, 77)
    return bytes(m)


@cache
def check_fp() -> None:
    """Cross-check exact FP anchors, conversions and flags with Berkeley SoftFloat."""
    lib = ctypes.CDLL("/usr/local/lib/libsoftfloat.so")
    flags = ctypes.c_uint8.in_dll(lib, "softfloat_exceptionFlags")
    rounding = ctypes.c_uint8.in_dll(lib, "softfloat_roundingMode")
    saved = flags.value, rounding.value
    h, s, d = ctypes.c_uint16, ctypes.c_uint32, ctypes.c_uint64
    try:
        rounding.value = 0
        for name, typ, args, expected, nx in (
            ("f32_add", s, (s(0x3F800000), s(0x3F000000)), 0x3FC00000, 0),
            (
                "f64_mul",
                d,
                (d(0x3FF8000000000000), d(0x4000000000000000)),
                0x4008000000000000,
                0,
            ),
            ("f16_to_f32", s, (h(0x3C00),), 0x3F800000, 0),
            ("f16_to_f32", s, (h(0xC000),), 0xC0000000, 0),
            ("f32_to_f16", h, (s(0x3F800000),), 0x3C00, 0),
            ("f32_to_f16", h, (s(0xC0000000),), 0xC000, 0),
            ("f32_roundToInt", s, (s(0x3FC00000), h(0), h(0)), 0x40000000, 0),
            ("f32_roundToInt", s, (s(0x3FC00000), h(0), h(1)), 0x40000000, 1),
        ):
            flags.value = 0
            fn = getattr(lib, name)
            fn.restype = typ
            assert (fn(*args), flags.value) == (expected, nx), name
    finally:
        flags.value, rounding.value = saved


# Fixed source/destination registers make these full masks. The operands and
# variant fields of the hint and may-be-operation families are expanded below.
SITES = (
    0x006283BB,
    0x0252B3B3,
    0x1005B32F,
    0x00100153,
    0x12100153,
    0x0285,
    0x2062AE33,
    0x00129373,
    0xC00022F3,
    0xC0302373,
    0x00562223,
    0x1005A32F,
    0x8055A3AF,
    0x03D5B283,
    0x1005B32F,
    0x0100000F,
    0x0042A00F,
    0x0015A00F,
    0x0005E013,
    0x0042A00F,
    0x00059007,
    0x00564333,
    0x0283B4D7,
    0x4A861557,
    0x4A8424D7,
    0x2C8644D7,
    0x00200033,
    0x00900293,
    0x81C2C3F3,
    0x6081,
    0x9E55,
    0xF01800D3,
    0x01D00073,
    0x0072B023,
    0x6201,
    0xC00022F3,
    0xC01022F3,
    0xC02022F3,
    0xC03022F3,
    0x0015A00F,
    0x0025A00F,
    0x0005A00F,
    0x0045A00F,
    0x00D00073,
    0x01D00073,
    0x01D00073,
    0x00D00073,
)


def variants() -> dict[str, int]:
    """Expand all MOP fields from their architectural bit positions."""
    words = {f"cmop_{n}": 0x6001 | (n << 7) for n in range(1, 16, 2)}
    words.update({f"ntl_{n}": 0x33 | (n << 20) for n in range(2, 6)})
    words.update({f"hint_{n}": 0x9002 | n << 2 for n in range(2, 6)})
    for k, count, dests in (("r", 32, (7, 0, 5)), ("rr", 8, (7, 0, 5, 6))):
        for n in range(count):
            if k == "rr":
                code = 0x82004073 | (n >> 2) << 30 | (n & 3) << 26 | 6 << 20
            else:
                code = (
                    0x81C04073 | (n >> 4) << 30 | ((n >> 2) & 3) << 26 | (n & 3) << 20
                )
            for rd in dests:
                words[f"{k}_{n}_{rd}"] = code | 5 << 15 | rd << 7
                words[f"use_{k}_{n}_{rd}"] = 0xE13 | rd << 15
    return words


def audit(image: Image) -> None:
    """Check forced instructions at symbol boundaries in each linked image."""
    for op, expected in enumerate(SITES):
        label = f"site_{op}"
        assert image.pc[f"op_{op}"] <= image.pc[label] < image.pc[f"end_{op}"], label
        assert image.instruction(label) == expected, (
            f"{label} parcel {image.instruction(label):08x} != {expected:08x}"
        )
    for key, value in variants().items():
        label = "site_" + key
        assert image.instruction(label) == value, f"{label} parcel"
        if key.startswith("ntl_"):
            n = int(key[-1])
            assert image.read(image.pc[label] + 4, 2) == (0x9002 | n << 2).to_bytes(
                2, "little"
            ), label
    assert image.pc["site_consumer"] == image.pc["site_5"] + 2, "5/0 successor"
    for name, value in {
        "consumer": 0x28313,
        "tagged_load": 0x33E03,
        "nto": 0x00D00073,
        "loop": 0xFE029EE3,
        "11d": 0x100E332F,
        "14d": 0x100E332F,
        "after_ld": 0x00553023,
        "split_sd": 0x0265BEA3,
        "after_sd": 0x03F58393,
        "split_vector": 0x0203E407,
        "flush": 0x0025A00F,
        "inval": 0x0005A00F,
        "and": 0x005373B3,
        "add": 0x00C38E33,
        "mask_init": 0x42006057,
        "mask": 0x7E002057,
        "vand": 0x2492C557,
        "vadd": 0x00A405D7,
    }.items():
        assert image.instruction("site_" + name) == value, f"{name} parcel"
    # The permitted time read immediately precedes the potentially denied cycle read.
    rdtime = (0xC0102373).to_bytes(4, "little")
    assert image.read(image.pc["site_8"] - 4, 4) == rdtime, "Zicntr time prefix"
    # Confirm the other mandatory operations inside the fixed-length sequences.
    for op, words in {
        1: (0x02534E33, 0x02036EB3),
        6: (0x60039E93, 0x29D01F33),
        7: (0x001263F3, 0x00117E73, 0x00102EF3, 0x001F9073),
        8: (0xC02023F3,),
        12: (0xE0533E2F,),
        18: (0x0215E013, 0x0435E013, 0x00066013, 0x00166013, 0x00366013),
        20: (0x402000D3, 0x44008153, 0x00259127),
        23: (0x4AAA1657,),
        24: (0x56834557,),
        30: (0x9F71, 0x899C, 0x819C, 0x8DB8, 0x85F4),
        31: (0x40400153, 0x00102373, 0x00101073, 0x405001D3),
    }.items():
        width = 2 if op == 30 else 4
        raw = b"".join(w.to_bytes(width, "little") for w in words)
        assert image.read(image.pc[f"site_{op}"] + width, len(raw)) == raw, (
            f"{op} sequence"
        )
    for name, bits in conditional_sites().items():
        assert image.instruction("site_" + name) == bits, f"27 CZERO {name}"


def conditional_sites() -> dict[str, int]:
    """Allow assembler-specific materialization of bit 63 before the condition."""
    return {
        f"{op}_{tag}": bits
        for tag in ("zero", "one", "high")
        for op, bits in (("eqz", 0x0E62D2B3), ("nez", 0x0E62F333))
    }


def gates(t: Trial) -> tuple[int, ...]:
    """Return M/S environment controls, shadow enables and inhibit mask."""
    i, p = t.case, t.phase
    env = [0xF0, 0xF0]
    counter = [15, 15]
    inhibit = 0
    if t.gate is not None:
        counter[t.gate % 2] ^= 1 << (t.op - 35)
    if i in (8, 9):
        inhibit = 0x7FD
        if i == 8 and p == 1:
            inhibit ^= 5
        if i == 9 and p < 2:
            inhibit ^= 8
    if i == 17 and 1 <= p <= 8:
        env[(p - 1) % 2] ^= (0x40, 0x40, 0x30, 0x20)[(p - 1) // 2]
    if i == 19 and p >= 4:
        env[p - 4] ^= 0x80
    if i == 33:
        env[1] |= (2, 0, 2, 3, 0)[p] << 32
    return (*env, *counter, inhibit)


def exception(t: Trial, pc: dict[str, int]) -> tuple[int, int, int]:
    """Predict the delegated exception PC and original parcel or effective address."""
    if t.cause == 8:
        return 8, pc["u_done"] + ALIAS, 0
    if t.cause == 3:
        return 3, pc["s_done"], pc["s_done"]
    label = "site_tagged_load" if t.cause == 13 else f"site_{t.op}"
    value = {13: BLOCK | (1 << 50), 15: BLOCK | HIGH}.get(t.cause, SITES[t.op])
    return t.cause, pc[label] + (0 if t.supervisor else ALIAS), value


def required(t: Trial) -> Counter[str]:
    """Retirement obligations. A faulting instruction cannot witness its own success."""
    labels = Counter[str]()
    if t.cause in (3, 8, 13):
        labels[("S" if t.supervisor else "") + str(t.op)] = 1
    if t.op == 13:
        del labels["13"]
        labels.update(("after_ld", "after_sd", "split_vector"))
    if t.op == 27:
        labels.update(conditional_sites().keys())
    if t.op in (26, 28, 29):
        del labels[str(t.op)]
        prefix = {26: ("ntl_", "hint_"), 28: ("r_", "rr_", "use_"), 29: ("cmop_",)}[
            t.op
        ]
        labels.update(k for k in variants() if k.startswith(prefix))
    labels.update(
        {
            5: {"consumer": 1},
            9: {"loop": 3},
            10: {"published": 2},
            11: {"11d": 1},
            14: {"14d": 1},
            17: {"flush": 1, "inval": 1},
            21: {"and": 1, "add": 1},
            25: {"mask_init": 1, "mask": 1, "vand": 1, "vadd": 1},
            32: {"nto": 1},
        }.get(t.op, {})
    )
    if t.op == 33 and t.cause == 8:
        labels["tagged_load"] = 1
    return labels


def destinations(t: Trial) -> dict[str, int]:
    """Architectural writes visible on the two commit ports."""
    op = t.op
    if op in (0, 1, 3, 4, 5, 6, 12, 20, 30, 31):
        dest = {str(op): results(t)[0]}
        if op == 5:
            dest["consumer"] = 8
        return dest
    if op == 2:
        return {"2": 6}
    if op == 13:
        return {"after_sd": BLOCK + 63}
    if op == 21:
        xor = t.operand ^ 0x5678
        return {"21": xor, "and": xor & 0x5678, "add": results(t)[0]}
    if op == 28:
        return {
            k: 0 for k in required(t) if k.startswith("use_") or not k.endswith("_0")
        }
    if op == 33 and t.cause == 8:
        return {"tagged_load": 77}
    return {}


@dataclass
class Observation:
    """One raw trap tuple, result, protected byte string and retirement trace."""

    meta: tuple[int, ...]
    values: tuple[int, ...]
    guard: int
    data: bytes
    events: Events


def decode(t: Trial, payload: bytes, event: Events) -> Observation:
    """Decode one size-checked record."""
    count = META + len(results(t)) + 1
    words = struct.unpack_from(f"<{count}Q", payload)
    return Observation(
        words[:META], words[META:-1], words[-1], payload[count * 8 :], event
    )


def check(t: Trial, obs: Observation, pc: dict[str, int]) -> None:
    """Compare the data and the actual execution path for one trial."""
    i, p, key = t.case, t.phase, t.key
    m = obs.meta
    trap = exception(t, pc)
    assert m[:3] == trap, f"{key} exception {m[:3]} != {trap}"
    assert m[3] & 0x100 == int(t.supervisor) << 8, f"{key} SPP"
    assert m[5:8] == (9, pc["return_m"], 0) and m[8] & 0x1800 == 0x800, (
        f"{key} M origin"
    )
    assert bool(m[8] & (1 << 21)) == (i == 32 and p >= 3), f"{key} TW"
    assert m[11:16] == gates(t), f"{key} gates {m[11:16]} != {gates(t)}"
    assert m[16] == 32, f"{key} vlenb"
    if t.gate is not None and t.cause == 2:
        assert m[4] == 85, f"{key} denied destination"
    e = obs.events
    # The two scalar split accesses dispatch the misaligned-access engine.
    # They bypass the ROB commit ports. Check their exact raw redirects,
    # successors, returned data and bytes independently of the S/M frames.
    redirects = (
        [(pc["site_13"] + ALIAS, 4), (pc["site_split_sd"] + ALIAS, 6)]
        if i == 13
        else []
    )
    assert e.traps == redirects + [(trap[1], trap[0]), (pc["return_m"], 9)], (
        f"{key} trap witness {e.traps}"
    )
    assert e.flush, f"{key} flush"
    counts = Counter({name: len(v) for name, v in e.retired.items()})
    need = required(t)
    for label in ("2", "11", "11d", "14", "14d"):
        if label in need:
            assert 1 <= counts[label] <= 64, f"{key} LR/SC retry"
            need[label] = counts[label]
    assert counts == need, (
        f"{key} retirement missing={need - counts} extra={counts - need}"
    )
    if i == 10:
        assert [v for _, v in e.retired["published"]] == [1, 2], f"{key} publication"
    # CSR shadow reads expose a placeholder on the debug commit bus. Compare
    # those through the raw destination saved by the software instead.
    for label, value in destinations(t).items():
        assert all(v == value for _, v in e.retired[label]), (
            f"{key} destination {label} expected {value:#x}, saw {e.retired[label]}"
        )
    expected = list(results(t))
    if t.op == 8 or (t.op == 36 and t.cause == 3):
        index = int(t.op == 8)
        stamp = obs.values[index]
        assert m[9] <= stamp <= m[10], f"{key} time bracket"
        expected[index] = stamp
        if t.op == 8 and p:
            assert obs.values[0] > 0xABC0 and obs.values[2] > 0xABC2, f"{key} advance"
            expected[0], expected[2] = obs.values[0], obs.values[2]
    if t.op == 9:
        assert obs.values[0] >= 0xABC3 and obs.values[1] - obs.values[0] == (
            3 if not p else 0
        ), f"{key} branch count"
        if not p:
            expected = list(obs.values)
    assert obs.values == tuple(expected), (
        f"{key} result {obs.values} != {tuple(expected)}"
    )
    assert obs.guard == POISON, f"{key} canary"
    want = memory(t) if i in MEMORY else b""
    if obs.data != want:
        byte = next(
            (j for j, (a, b) in enumerate(zip(obs.data, want)) if a != b),
            min(len(obs.data), len(want)),
        )
        raise AssertionError(
            f"{key} memory byte {byte} {obs.data[byte : byte + 1].hex()} != {want[byte : byte + 1].hex()}"
        )


# One-field changes to measured records. Cache writeback and reservation
# cancellation have separate mutations in the sparse DMA companion.
CONTROL_PHASE = {8: 2, 17: 7, 32: 3, 33: 2}
CONTROLS = {
    0: "zero-extended ADDW",
    1: "low product",
    2: "AMO returns new",
    3: "unboxed F",
    4: "D bit 0",
    5: "consumer at +4",
    6: "BSET bit 31",
    7: "lost x0 CSR write",
    8: "admitted gated read",
    9: "zero HPM",
    10: "stale instruction",
    11: "failed SC",
    12: "unsigned minimum",
    13: "lost second sector",
    14: "double increment",
    15: "missing PAUSE",
    16: "half clear",
    17: "lost dirty sector",
    18: "prefetch writes",
    19: "next block cleared",
    20: "unboxed H",
    21: "wrong XOR chain",
    22: "vl=4",
    23: "swapped lanes",
    24: "whole word reverse",
    25: "lost high lane",
    26: "NTL changed source",
    27: "32-bit condition",
    28: "old rd",
    29: "changed x1",
    30: "signed byte",
    31: "spurious NX",
    32: "missing NTO trap",
    33: "bit 50 ignored",
}


def mutation(t: Trial, obs: Observation) -> tuple[Observation, str]:
    """Corrupt one witness with the named fault model for this family."""
    bad = deepcopy(obs)
    i = t.case
    field = "result"
    if i in (5, 15):
        if i == 5:
            bad.events.retired["5+4"] = bad.events.retired.pop("consumer")
        else:
            del bad.events.retired["15"]
        field = "retirement"
    elif i in (8, 32, 33):
        bad.meta = (8, *bad.meta[1:])
        field = "exception"
    elif i in (13, 14, 16, 17, 18, 19):
        data = bytearray(bad.data)
        if i == 13:
            data[128:133] = INITIAL[128:133]
        if i == 14:
            data[96] += 1
        if i == 16:
            data[96:128] = INITIAL[96:128]
        if i == 17:
            data[96:104] = INITIAL[96:104]
        if i == 18:
            data[64] ^= 1
        if i == 19:
            data[128:192] = bytes(64)
        bad.data = bytes(data)
        field = "memory byte"
    else:
        index, value = {
            0: (0, 1 << 31),
            1: (0, 1),
            2: (1, 12),
            3: (0, 0x3FC00000),
            4: (0, 0x4008000000000001),
            6: (2, 1 << 31),
            7: (4, 5),
            9: (1, 0),
            10: (1, 1),
            11: (0, 1),
            12: (0, 1),
            20: (0, 0x3C00),
            21: (0, 0),
            22: (1, 4),
            23: (0, 0x3F800000C0000000),
            24: (0, (0x018055AA << 33) | 0x55AA0180),
            25: (3, 0x1236),
            26: (1, 1),
            27: (4, 0),
            28: (0, 13),
            29: (0, 0),
            30: (2, MASK - 127),
            31: (3, 1),
        }[i]
        bad.values = (*obs.values[:index], value, *obs.values[index + 1 :])
        field = "branch count" if i == 9 else field
    return bad, f"{t.key} {field}"


def challenge(t: Trial, obs: Observation, pc: dict[str, int]) -> str:
    """Accept the original twice and reject the injected error at its own oracle."""
    check(t, obs, pc)
    bad, reason = mutation(t, obs)
    try:
        check(t, bad, pc)
    except AssertionError as error:
        assert str(error).startswith(reason), f"{reason} failed elsewhere: {error}"
    else:
        raise AssertionError(f"{reason} accepted {CONTROLS[t.case]}")
    check(t, obs, pc)
    return reason


LAYOUT = tuple(t.layout for t in TRIALS)


def verify(raw: bytes, events: list[Events], pc: dict[str, int]) -> str:
    """Check one complete boot, including dual-slot and paired-PC evidence."""
    records = parse(raw, 0, 0, LAYOUT)
    assert len(events) == len(TRIALS), (
        f"{len(events)} observed traps vs {len(TRIALS)} trials"
    )
    controls = {}
    slots = Counter[int]()
    dual = 0
    for t, record, event in zip(TRIALS, records, events, strict=True):
        obs = decode(t, record, event)
        try:
            if t.phase == CONTROL_PHASE.get(t.case, 0):
                controls[t.case] = challenge(t, obs, pc)
            else:
                check(t, obs, pc)
        except AssertionError as error:
            raise AssertionError(
                f"{error} op={t.op} site={pc[f'site_{t.op}'] + (0 if t.supervisor else ALIAS):#x} "
                f"arg={t.operand:#x} CSRs={obs.meta} traps={event.traps}"
            ) from error
        for label, hits in event.retired.items():
            if label.startswith("use_") or label == "consumer":
                slots.update(slot for slot, _ in hits)
        dual += event.dual
    assert controls.keys() == CONTROLS.keys()
    assert slots[0] and slots[1] and dual, f"dependent retirement {slots} dual {dual}"
    return (
        f"{len(records)} records, {len(controls)} families and negative controls, "
        f"dependent slots {slots[0]}/{slots[1]}, dual {dual}, rejected "
        + ", ".join(controls.values())
    )
