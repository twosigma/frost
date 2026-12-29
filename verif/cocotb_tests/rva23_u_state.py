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

"""Check all owner bytes, pre-dump status pairs and effective Supm fault addresses."""

import struct
from dataclasses import replace

from .rva23_common import POISON, Image, Layout
from .rva23_order import IRQ, MASK, Trial, equal, flip, pack, reject, sites

NUMBER = 1
EXCLUSIONS = {101: "unit gates and privilege state", 102: "tag or permission fault"}
WATCHDOG = 600000
LAYOUT = [
    Layout(group, p, n - 16)
    for group, count, n in ((100, 3, 6832), (101, 8, 272), (102, 8, 240))
    for p in range(count)
]
D = 0x40000040
K = 0x4000A040
TAG = 1 << 63
HIGH = 1 << 50
POINTERS = (
    D,
    TAG + D,
    TAG + D,
    TAG + HIGH + D,
    TAG + HIGH + D,
    (1 << 47) + D,
    TAG + K,
    TAG + K,
)
FAULTS = (0, TAG + D, 0, HIGH + D, 0, 0xFFFF800040000040, K, TAG + K)
PRIVATE = 0x1122334400000050
GATES = (
    "site_gate0",
    "site_gate1",
    "site_gate2",
    "site_add",
    "site_vfp",
    "site_fp",
    "site_fp",
    "site_vfp",
)
DENIED = {0, 1, 2, 4, 5}
WORDS = dict(
    site_signed=0x06052283,
    site_signed_result=0x00028393,
    site_gate0=0xC10472D7,
    site_gate1=0xC22022F3,
    site_gate2=0x0205E407,
    site_vl=0xC10472D7,
    site_len=0xC22022F3,
    site_vload=0x0205E407,
    site_vfp=0x02C71857,
    site_fp=0x00208053,
    site_load=0x5B283,
    site_config=0xC1047057,
    site_seed=0x42006057,
    site_mask=0x7E002057,
    site_add=0x008344D7,
    site_extract=0x420022D7,
    site_byte=0x0FF2F293,
    site_dirty=0x73,
    site_yield=0x73,
    site_exit=0x73,
    u_done=0x73,
)
ORDER = (
    "site_config",
    "site_seed",
    "site_mask",
    "site_add",
    "site_extract",
    "site_byte",
)


def audit(image: Image) -> None:
    """Bind both denied and enabled words to original bytes."""
    sites(image, WORDS)
    assert image.read(image.pc[ORDER[0]], 24) == struct.pack(
        "<6I", *(WORDS[k] for k in ORDER)
    )
    assert image.pc["site_vfp"] == image.pc["site_dirty"] + 4


def owner_bytes(j: int, vlenb: int = 32, *, matrix_state: bool = False) -> bytes:
    """Predict six control fields, raw FPRs and the entire vector file."""
    return pack(
        (1, 72, 144)[j],
        (1, 3, 2)[j],
        min((5, 9, 7)[j], vlenb // 4 * (2 if j == 1 else 1)),
        (int(matrix_state) << 60) | (16 + int(j == 1)),
        (0, 3, 6)[j],
        vlenb,
        *(0x3FF0000000000015 | (j << 20) | (i << 8) for i in range(32)),
    ) + bytes(
        (81 * j + 17 * i + 5 * b + 11) & 255 for i in range(32) for b in range(vlenb)
    )


def lanes(base: int, step: int = 0) -> bytes:
    """Pack eight little-endian elements."""
    return struct.pack("<8I", *(base + step * i for i in range(8)))


EXPECTED = {
    **{
        f"100/{p}": b"".join(owner_bytes((p + i) % 3) for i in range(4))
        for p in range(3)
    },
    "101/3": pack(255) + lanes(0x12340000, 1),
    "101/6": pack(0xFFFFFFFF3FC00000, 0),
    **{f"102/{p}": pack(PRIVATE) for p in (0, 2, 4)},
}


def project(t: Trial) -> bytes:
    """Omit scheduling, address translation and status policy from portable rows."""
    w = t.words
    if t.row.case == 100:
        return b"".join(
            pack(*w[i + 9 : i + 15], *w[i + 48 : i + 208]) for i in range(20, 852, 208)
        )
    if t.row.case == 102:
        return pack(w[22])
    return pack(w[21], w[4]) if t.row.phase == 6 else pack(w[20]) + t.data[208:240]


def status(t: Trial, word: int, bits: int) -> None:
    """Check SD independently in each view."""
    equal(
        t.key + " status",
        word & (TAG | 0x6600),
        bits | (TAG if bits & 0x6000 == 0x6000 or bits & 0x600 == 0x600 else 0),
    )


def check(t: Trial) -> None:
    """Check the primary and both closers before crediting state."""
    p, w = t.row.phase, t.words
    q = w[20:]
    if t.row.case == 100:
        path: list[tuple[int, str | int, int | None]] = []
        for i in range(4):
            j = (p + i) % 3
            f = q[208 * i : 208 * (i + 1)]
            equal(
                t.key + " root",
                f[:4],
                (
                    j,
                    TAG + ((j + 1) << 44) + 0x81000 + 16 * j,
                    0xF0 + ((0, 2, 3)[j] << 32),
                    PRIVATE + j,
                ),
            )
            if p and i < 3:
                assert (
                    t.addr("spin_begin") <= f[6] < t.addr("spin_end")
                    and 0 < f[4] <= f[15]
                ), t.key + " timer"
                path.append((IRQ, f[6], 0))
            else:
                equal(t.key + " disarm", f[4], POISON)
                path.append((8, t.addr("site_exit" if i == 3 else "site_yield"), 0))
            equal(t.key + " context trap", f[5:8], path[-1])
            assert not f[8] & 256, t.key + " SPP"
            status(t, f[8], 0x6600)
            g = list(f[16:48])
            assert 1 <= g[6] <= 8192 and g[7] in (0, 0x40000000, 1), t.key + " spin"
            if not p:
                equal(t.key + " flags", g[6:8], [8192, 0])
            elif i == 3:
                equal(t.key + " completion", g[7], 1)
            regs = [0x9E37000000000000 | (j << 16) | r for r in range(32)]
            regs[0], regs[2], regs[5:8] = 0, 0x40004000, [PRIVATE + j, *g[6:8]]
            equal(t.key + " GPR", g, regs)
            equal(t.key + " context", pack(*f[9:15], *f[48:]), owner_bytes(j))
        equal(t.key + " primary", w[:10], q[5:15])
        equal(t.key + " terminal", w[10:14], q[629:633])
        equal(t.key + " clobber", t.values("site_clobber"), [MASK] * 3)
        t.ledger(path)
    elif t.row.case == 101:
        site = GATES[p]
        if p in DENIED:
            t.ledger([(2, site, WORDS[site])])
        else:
            t.ledger(([(8, "site_dirty", 0)] if p == 7 else []) + [(8, "u_done", 0)])
            t.chain(site)
        before = (0, 0, 0, 0x400, 0x600, 0, 0x4000, 0x4400)[p]
        after = (0, 0, 0, 0x600, 0x600, 0, 0x6000, 0x4600)[p]
        for s in (q[2], q[4]):
            status(t, s, before)
        assert q[4] & 0x1800 == 0x800 and not q[2] & 256, t.key + " pre privilege"
        for s in (w[3], q[3], q[5]):
            status(t, s, after)
        equal(t.key + " views", (q[3], q[5]), (w[13], w[17]))
        equal(
            t.key + " destination",
            q[:2],
            (
                255 if p == 3 else POISON,
                0xFFFFFFFF3FC00000 if p == 6 else 0xFFFFFFFF3E800000,
            ),
        )
        equal(t.key + " fcsr", t.observed(), [0])
        if p in (4, 7):
            equal(t.key + " vcsr", w[5:9], (0, 8, 16, 3))
        if p in (6, 7):
            equal(t.key + " flags", w[4], 0)
        vector = {
            3: lanes(0x12340000, 1),
            4: lanes(0x9D000000, 1),
            7: lanes(0x3FC00000),
        }.get(p, lanes(0xA5000000, 1))
        equal(t.key + " lanes", t.data[208:], vector + pack(POISON, POISON))
        if p == 3:
            t.chain(
                "site_signed",
                "site_signed_result",
                "site_vl",
                "site_vl_value",
                "site_len",
                "site_len_value",
                "site_vload",
                *(f"site_lane{i}" for i in range(8)),
                *ORDER,
            )
            for label, v in [
                ("site_signed_result", 0xFFFFFFFF9BFEE1C4),
                ("site_vl_value", 8),
                ("site_len_value", 32),
                ("site_byte", 255),
            ] + [(f"site_lane{i}", 0x3C000000 + 17 * i) for i in range(8)]:
                equal(t.key + " " + label, t.values(label), [v])
    else:
        label = "S:site_load" if p == 7 else "site_load"
        fault = FAULTS[p]
        t.ledger(
            [(13, label, fault)] if fault else [(8, "u_done", 0)], supervisor=p == 7
        )
        if not fault:
            equal(t.key + " LD", t.values(label), [PRIVATE])
        equal(
            t.key + " pointer",
            q,
            (
                POINTERS[p],
                0xF0 + ((0, 0, 2, 2, 3, 3, 3, 3)[p] << 32),
                POISON if fault else PRIVATE,
                *([POISON] * 5),
            ),
        )


def challenge(t: Trial) -> None:
    """Reject residual clobbers, zero restart, wrong owner, mask, gates and tags."""
    import sys

    module = sys.modules[__name__]
    if t.row.case == 100:
        for offset in (1663, 48 * 8 + 17 * 8, 10 * 8, 8):
            reject(module, t, flip(t, 160 + 3 * 1664 + offset))
        if t.row.phase:
            reject(module, t, flip(t, 160 + 6 * 8 + 3))
            event = t.traps[0]
            reject(
                module,
                t,
                replace(
                    t,
                    events=[replace(e, cause=5) if e is event else e for e in t.events],
                ),
            )
            reject(module, t, flip(t, 160 + 5 * 8 + 7, 128))
    elif t.row.case == 101:
        reject(module, t, flip(t, 160, 0xC1 if t.row.phase == 3 else 1))
        if t.row.phase == 3:
            reject(
                module,
                t,
                replace(
                    t,
                    events=[
                        replace(e, value=0x9BFEE1C4)
                        if e.pc == t.addr("site_signed_result")
                        else e
                        for e in t.events
                    ],
                ),
                "site_signed_result",
            )
        reject(module, t, flip(t, 168))
        reject(module, t, flip(t, 183, 128))
    else:
        reject(module, t, flip(t, 166, 4))


def takes(trials: list[Trial]) -> int:
    """Three four-frame rotations and one additional isolated dirty transition."""
    return 48
