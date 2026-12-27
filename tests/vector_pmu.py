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

"""Check the DDR utilization matrix independently of its C driver."""

from dataclasses import dataclass
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "sw" / "apps" / "vec_util_matrix"
REASONS = ("issue", "dependency", "port", "descriptor", "memory", "executor")


@dataclass(frozen=True)
class Case:
    """Expected instruction geometry and slot occupancy."""

    tier: str
    event: str
    width: int
    groups: int
    repeat: int
    beats: int
    divisor: int

    def sim_trips(self, vlen: int) -> int:
        """Include the control trip in the long window of each simulated row."""
        if self.tier != "A1":
            return 9
        if vlen == 512 and self.groups == 4 and self.event in ("MUL", "DOT"):
            return 65
        return 33


def cases(vlen: int = 256, *, fp_lanes: int = 4, mul_lanes: int = 8) -> dict[str, Case]:
    """Read only constant fields, leaving assembly and reference expressions alone."""
    assert vlen in (256, 512), f"unsupported matrix VLEN {vlen}"
    assert fp_lanes in (2, 4)
    assert mul_lanes in (4, 8)
    wide = int(vlen == 512)
    result = {}
    for line in (APP / "matrix.def").read_text().splitlines():
        if line.startswith("CASE("):
            name, tier, event, sew, groups, unroll, b256, b512, d256, d512, _ = (
                field.strip() for field in line[5:].split(",", 10)
            )
            if name == "vle32_m8_stream_2m":
                continue  # full-size bare-metal and Linux builds only
            assert name not in result, name
            beats = (b256, b512)[wide]
            if beats.startswith("FP_BEATS("):
                elements = int(beats.removeprefix("FP_BEATS(").removesuffix(")"))
                beats = str(elements // fp_lanes)
            if beats.startswith("MUL_BEATS("):
                registers = int(beats.removeprefix("MUL_BEATS(").removesuffix(")"))
                beats = str(registers * 8 // mul_lanes)
            if name == "frac_e16" and wide and mul_lanes == 8:
                event = "MUL"
            result[name] = Case(
                tier,
                event,
                int(sew),
                int(groups),
                int(unroll),
                int(beats),
                int((d256, d512)[wide]),
            )
    return result


def check_output(
    output: str,
    page: str = "",
    *,
    vlen: int = 256,
    fp_lanes: int = 4,
    mul_lanes: int = 8,
) -> int:
    """Require exact integer grades, full coverage and representative stall pulses."""
    expected = cases(vlen, fp_lanes=fp_lanes, mul_lanes=mul_lanes)
    if page:
        assert page in {"bare", "4k", "2m"}
        expected = {"vle32_m8_warm": expected["vle32_m8_warm"]}
    tags = ("VECUTIL_CSV", "VECUTIL_DELTA", "VECUTIL_B", "VECUTIL_C")
    rows: dict[tuple[str, str], list[str]] = {}
    pending: dict[str, list[str]] = {}
    for line in output.splitlines():
        if line.startswith(("DELTA,", "B,", "C,")):
            short, *values = line.strip().split(",")
            tag = f"VECUTIL_{short}"
            assert not page and tag not in pending, line
            pending[tag] = values
        elif line.startswith("VECUTIL_"):
            tag, name, *values = line.strip().split(",")
            assert tag in tags and name in expected, line
            assert (tag, name) not in rows, line
            if not page:
                assert tag == tags[0] and tuple(pending) == tags[1:], line
                for aux, payload in pending.items():
                    rows[aux, name] = payload
                pending.clear()
            rows[tag, name] = values
    assert not pending, pending
    assert len(output.encode()) < 16384 - 64, "console exceeded UART queue capacity"
    assert len(rows) == len(expected) * len(tags), [
        (tag, name) for tag in tags for name in expected if (tag, name) not in rows
    ]
    for name, case in expected.items():
        tier, env, trips, c, a, b, pct, bar, reason, status = rows["VECUTIL_CSV", name]
        cycles, active, beats = int(c), int(a), int(b)
        assert (tier, env, trips) == (
            case.tier,
            f"B1-{page}" if page else "B0",
            str(case.sim_trips(vlen)),
        ), name
        assert 0 < beats <= active <= cycles, name
        per_trip = case.repeat * case.beats
        assert beats == int(trips) * per_trip, name
        dc, da, db = map(int, rows["VECUTIL_DELTA", name])
        assert 0 < dc < cycles and 0 < da < active and db == beats - per_trip, name
        capacity = cycles * case.divisor
        bp = (10000 * beats + capacity // 2) // capacity
        assert pct == f"{bp // 100}.{bp % 100:02d}", name
        if tier == "A1":
            assert bar == "80" and status == "PASS" and 5 * beats >= 4 * capacity, name
        else:
            assert bar == "0" and status == "INFO", name
        elapsed, busy, *stalls = map(int, rows["VECUTIL_B", name])
        assert len(stalls) == 6 and 0 < busy <= elapsed, name
        assert all(0 <= s <= elapsed for s in stalls) and sum(stalls[1:4]) <= elapsed, (
            name
        )
        assert reason == (
            REASONS[stalls.index(max(stalls))] if any(stalls) else "none"
        ), name
        elapsed, retired, *memory = map(int, rows["VECUTIL_C", name])
        assert len(memory) == 6 and retired > 0 and elapsed > 0, name
        assert all(0 <= m <= elapsed for m in memory) and memory[-1] >= 3, name
    assert int(rows["VECUTIL_B", "vle32_m8_warm"][6]) > 0
    if page:
        return len(expected)
    for name, index in (("int_chain_e32_m1", 1), ("vdiv_e32", 5)):
        assert int(rows["VECUTIL_B", name][2 + index]) > 0, name
    assert int(rows["VECUTIL_C", "dot4_ld_m2"][-2]) > 0
    return len(expected)
