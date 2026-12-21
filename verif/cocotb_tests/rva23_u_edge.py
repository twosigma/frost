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

"""Check original parcels, trap origin, partial progress and same-PC retry."""

import struct
import sys
from dataclasses import replace

from .rva23_common import Image, Layout, POISON
from .rva23_order import IRQ, Trial, equal, flip, pack, reject, sites

NUMBER = 3
WATCHDOG = 1000000
LAYOUT = [
    Layout(g, p, 416)
    for g, count in enumerate((10, 4, 6, 11), 300)
    for p in range(count)
]
EXCLUSIONS = {
    300: "privilege or split translation",
    301: "unmapped address",
    302: "page repair, FOF or timer",
    303: "reserved form or FROST restart policy",
}
F = 0x40005000
P = 0x40001000
X8 = 0x8877665544332208
X9 = 0x9988776655443309
BOX = 0xFFFFFFFF3E800000
SUM = 0xFFFFFFFF3F800000
WORDS = dict(
    u_done=0x73,
    site_breakpoint=0x9002,
    site_illegal=0,
    site_reserved=4,
    site_csr=0x100022F3,
    site_read=0x5B283,
    site_write=0x55B023,
    site_jump=0x580E7,
    op_supervisor=0x100073,
    site_load=0x5E407,
    site_store=0x5E627,
    site_retry_load=0x5E407,
    site_retry_store=0x5E627,
    site_prefix=0x5E407,
    site_fof=0x305E407,
    site_stride=0x8C5E407,
    success=0x73,
    site_mop=0x6081,
    site_addi=0x285,
    site_rm5=0x20D053,
    site_rm6=0x20E053,
    site_dyn=0x20F053,
    site_type=0x80C372D7,
    site_dependent=0x205E407,
    site_good=0x02320157,
    site_bad=0x02320157,
)
SETUP = struct.pack("<3I", 0xC1047057, 0x42006057, 0x7E002057)
SOURCE = [0x3C000000 + 17 * i for i in range(8)]
DEST = [0xA5000000 + i for i in range(8)]
STALE = [0x9D000000 + i for i in range(8)]


def audit(image: Image) -> None:
    """Bind halfwords, adjacent continuations, exact twins and split template."""
    sites(image, WORDS)
    for name in ("breakpoint", "illegal", "reserved", "csr", "mop", "addi"):
        assert image.pc["recover_" + name] - image.pc["site_" + name] == (
            4 if name == "csr" else 2
        )
    assert image.read(image.pc["split_code"], 8) == struct.pack("<II", 0x100293, 0x8067)
    for name in ("load", "store"):
        assert image.read(image.pc["site_retry_" + name] - 12, 12) == SETUP
    if "arm_marker" in image.pc:
        assert image.read(image.pc["config_stride"], 12) == SETUP
        assert image.instruction("calibration_load") == WORDS["site_stride"]


def lanes(values: list[int]) -> bytes:
    """Pack e32 lanes in physical order."""
    return struct.pack("<" + "I" * len(values), *values)


def snapshot(g: int, p: int, final: bool, k: int = 0) -> bytes:
    """Predict a complete checkpoint including nonadjacent frames and guards."""
    store = g in (301, 302) and p == 1
    v = (SOURCE if store else DEST).copy()
    data = (DEST if store else SOURCE).copy()
    if g == 302 and p == 5:
        n = 8 if final else k
        v[:n] = SOURCE[:n]
        if final:
            data[:k] = STALE[:k]
        return lanes(v) + lanes(
            [n for i, value in enumerate(data) for n in (value, 0x77000000 + i)]
        )
    if g == 302:
        n = 8 if final and p < 2 else 0 if p == 4 or (p >= 2 and not final) else 3
        (data if store else v)[:n] = SOURCE[:n]
        if final and p < 2:
            data[:3] = STALE[:3]
        return lanes(v) + b"g" * 4 + lanes(data) + b"g" * 4 + b"E" * 24
    if g == 300 and p == 8:
        return lanes(v) + b"g" * 30 + struct.pack("<II", 0x100293, 0x8067) + b"g" * 26
    if final and g == 301:
        for i in range((3, 3, 7, 0)[p], (7, 7, 7, 0)[p]):
            if 0xB5 >> i & 1:
                (data if store else v)[i] = SOURCE[i]
    if final and g == 303 and p == 9:
        v = SOURCE
    return lanes(v) + b"g" * 16 + lanes(data) + b"g" * 16


EXPECTED = {
    "300/2": pack(2, 4, 6, X8),
    "300/3": pack(2, 4, 6, X9),
    **{f"301/{i}": pack(0xB5, 7, 0) + snapshot(301, i, True) for i in range(3)},
    "303/0": pack(0x1234),
    "303/1": pack(8),
    "303/7": pack(SUM, 9),
    "303/9": pack(16, 8, 0) + snapshot(303, 9, True),
}


def project(t: Trial) -> bytes:
    """Remove target address bias only after checking the exact continuation."""
    g, p, w = t.row.case, t.row.phase, t.words
    if g == 300:
        name = "illegal" if p == 2 else "reserved"
        base = t.addr("op_" + name)
        return pack(w[0], w[1] - base, t.addr("recover_" + name) - base, w[25])
    if g == 301:
        return pack(w[23], w[26], w[27]) + t.data[320:]
    if p == 9:
        return pack(w[7], w[26], w[27]) + t.data[320:]
    return pack(w[25], w[4]) if p == 7 else pack(w[25])


def schedule(empty: int, full: int) -> list[int]:
    """Deduplicate timer offsets in first occurrence order."""
    assert 0 <= empty < full, "302/5 calibration"
    return list(
        dict.fromkeys(empty + max(1, i * (full - empty) // 16) for i in range(1, 17))
    )


def timer(t: Trial) -> int:
    """Attribute each raw IRQ to one armed attempt and require one partial retry."""
    w = t.words
    n = w[20]
    v = t.observed()
    key = t.key
    assert 1 <= n <= 16 and len(v) == 4 + 29 * n, key + " attempts"
    delays = schedule(v[1] - v[0], v[3] - v[2])
    assert n <= len(delays), key + " exhaustion"
    addr = t.addr("site_stride")
    arms = [i for i, e in enumerate(t.events) if e.pc == t.pc["arm_marker"]]
    equal(key + " arms", len(arms), n)
    equal(key + " raw timer", [e.cause for e in t.traps], [IRQ] * n + [8, 9])
    equal(key + " mask setup", len(t.values("config_stride")), n + 2)
    assert len(t.values("calibration_load")) == 2, key + " calibration"
    path: list[tuple[int, str | int, int | None]] = []
    k = 0
    for i, first in enumerate(arms):
        end = arms[i + 1] if i + 1 < n else len(t.events)
        events = t.events[first:end]
        irqs = [e for e in events if e.cause == IRQ]
        assert len(irqs) == 1, key + " IRQ ownership"
        irq = irqs[0]
        data = v[4 + 29 * i : 4 + 29 * (i + 1)]
        attempt, delay, arm, due, entry = data[:5]
        frame = data[5:15]
        cause, pc, tval, status, fc, k, vl, vtype, vcsr, vlenb = frame
        equal(
            key + " attempt",
            (attempt, delay, due, events[0].value),
            (i + 1, delays[i], arm + delays[i], delay ^ 90),
        )
        equal(
            key + " scause",
            (cause, pc, tval, vl, vtype, vlenb),
            (IRQ, irq.pc, 0, 8, 16, 32),
        )
        assert entry >= due and status & 0x700 == 0x600 and (fc, vcsr) == (0, 0), (
            key + " delivery"
        )
        retired = [e.cycle for e in events if e.pc == addr and e.cause is None]
        if t.addr("after_stride") <= pc < t.addr("wait_end"):
            assert not k and len(retired) == 1 and retired[0] <= irq.cycle, (
                key + " completed miss"
            )
            kind, progress = 1, 8
        elif pc == addr and 0 < k < 8:
            assert i == n - 1 and len(retired) == 1 and retired[0] > irq.cycle, (
                key + " retry"
            )
            kind, progress = 2, k
            equal(key + " accepted", w[:10], tuple(frame))
            equal(key + " deadline", w[21:23], (due, entry))
        else:
            assert t.addr("op_stride") <= pc <= addr and not k and not retired, (
                key + " early miss"
            )
            kind, progress = 0, 0
        assert (kind == 2) == (i == n - 1), key + " no partial hit"
        equal(key + " decision", data[15:17], [kind, 255])
        equal(key + " partial", pack(*data[17:]), snapshot(302, 5, False, progress))
        path.append((IRQ, pc, 0))
    t.ledger([*path, (8, "success", 0)], primary=n - 1)
    return k


def check(t: Trial) -> None:
    """Keep precise trap, retry and neighbor controls separate per invocation."""
    g, p, w = t.row.case, t.row.phase, t.words
    key = t.key
    a, b = POISON, POISON
    mask = POISON
    vl, start, k = 8, 0, 0
    path: list[tuple[int, str | int, int | None]] = [(8, "u_done", 0)]
    if g == 300:
        if p in (1, 2, 3, 4, 7):
            name = {
                1: "breakpoint",
                2: "illegal",
                3: "reserved",
                4: "csr",
                7: "illegal",
            }[p]
            site = "site_" + name
            path.insert(
                0, (3 if p == 1 else 2, site, t.addr(site) if p == 1 else WORDS[site])
            )
            a = b = {2: X8, 7: X8, 3: X9}.get(p, POISON)
            equal(key + " recovery", t.values("recover_" + name), [a])
            if p == 7:
                equal(key + " machine", t.observed(), [X8])
        elif p == 5:
            path = [(13, "site_read", 0x4000A040)]
        elif p == 6:
            path = [(15, "site_write", P)]
        elif p == 8:
            path.insert(0, (12, F - 2, F))
            t.chain("site_jump", F - 2, F + 2, "recover_jump")
            equal(key + " split", t.values(F - 2), [1])
            equal(
                key + " repair",
                t.observed(),
                [(0x81114 << 10) | 0x5B, 0, (0x81115 << 10) | 0x5B],
            )
            b = 1
        elif p == 9:
            path = [(3, "S:op_supervisor", t.pc["op_supervisor"])]
    elif g == 301:
        mask = 0xB5
        vl = 0 if p == 3 else 7
        t.chain("site_store" if p == 1 else "site_load")
    elif g == 302:
        if p < 2:
            name = "retry_store" if p else "retry_load"
            site = "site_" + name
            path.insert(0, (15 if p else 13, site, P))
            equal(key + " restart", w[5:8], (3, 8, 16))
            equal(key + " repair", t.observed(), [255, (0x81112 << 10) | 0xD7])
            t.chain("config_" + name, "seed_" + name, "mask_" + name, site)
            assert (
                next(
                    e.cycle
                    for e in t.events
                    if e.pc == t.addr(site) and e.cause is None
                )
                > t.traps[0].cycle
            ), key + " retry order"
            mask = 255
        elif p == 2:
            t.chain("site_prefix")
            mask = 7
        elif p == 3:
            t.chain("site_fof")
            vl = 3
        elif p == 4:
            path = [(13, "site_fof", P)]
        else:
            k = timer(t)
            mask = 255
    elif p < 2:
        name = "addi" if p else "mop"
        a, b = (7, 8) if p else (0x1234, 0x1234)
        t.chain("site_" + name, "recover_" + name)
        equal(key + " consumer", t.values("recover_" + name), [b])
    elif p <= 7:
        a, b = BOX, SUM if p == 7 else BOX
        site = {2: "site_rm5", 3: "site_rm6"}.get(p, "site_dyn")
        if p == 7:
            t.chain(site)
        else:
            path = [(2, site, WORDS[site])]
        equal(
            key + " flags", w[4], 9 if p == 7 else 8 + ((p + 1) << 5 if p >= 4 else 0)
        )
    elif p <= 9:
        equal(key + " vtype", w[7], 1 << 63 if p == 8 else 16)
        if p == 8:
            t.chain("site_type")
            vl = 0
            path = [(2, "site_dependent", WORDS["site_dependent"])]
        else:
            t.chain("site_type", "site_dependent")
    else:
        path = [(2, "site_bad", WORDS["site_bad"])]
        start = 1
        t.chain("site_good", *(f"site_lane{i}" for i in range(8)))
        for i in range(8):
            equal(key + " ALU", t.values(f"site_lane{i}"), [0x101 + 2 * i])
    if key != "302/5":
        t.ledger(path, supervisor=key == "300/9", m_first=key == "300/7")
        equal(key + " unused", w[20:23], (POISON,) * 3)
    if key not in ("302/0", "302/1", "302/5"):
        equal(key + " config", w[5:8], (start, vl, 1 << 63 if key == "303/8" else 16))
    equal(key + " final", w[23:28], (mask, a, b, vl, start))
    equal(key + " checkpoint", t.data[224:320], snapshot(g, p, False, k))
    equal(key + " final image", t.data[320:], snapshot(g, p, True, k))


def challenge(t: Trial) -> None:
    """Reject wrong sites, parcel bits, poison replay and fabricated IRQ hits."""
    module = sys.modules[__name__]
    for offset in (16, 216, 328, 352):
        reject(module, t, flip(t, offset))
    if t.key in ("300/2", "300/3", "300/7"):
        reject(
            module,
            t,
            replace(
                t,
                events=[
                    replace(e, pc=e.pc + 2) if e.pc == t.traps[0].pc + 2 else e
                    for e in t.events
                ],
            ),
        )
    if t.key == "300/7":
        reject(module, t, flip(t, 25, 8))
    if t.key == "302/3":
        # FROST preserves the seeded tail of v8 when vle32ff.v trims vl to 3.
        for lane in range(3, 8):
            reject(module, t, flip(t, 320 + 4 * lane), "final image")
    if t.key == "302/5":
        reject(module, t, flip(t, 7, 128))
        reject(
            module,
            t,
            replace(
                t,
                events=[replace(e, cause=5) if e.cause == IRQ else e for e in t.events],
            ),
        )
    if t.row.case == 302 and t.row.phase in (0, 1, 5):
        reject(module, t, flip(t, 40))
        reject(module, t, flip(t, 356))
    if t.key == "303/7":
        reject(module, t, flip(t, 32))
    if t.key == "303/10":
        reject(
            module,
            t,
            replace(t, events=[e for e in t.events if e.pc != t.addr("site_good")]),
        )


def takes(trials: list[Trial]) -> int:
    """Count all attempts and both closers in addition to the fixed cases."""
    return 70 + next(t.words[20] for t in trials if t.key == "302/5")
