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

"""Validate the complete mmu_reach UART transcript from the registered run."""

import re

PAGES = (1, 4, 16, 20, 32, 64)


def check_reach(output: str) -> None:
    """Check row identity, work, plausible cycle counts and capacity controls.

    On the default models in BRAM and DDR, dependent hot loads cost 4 cycles.
    The 64-page working set costs about 5 for 4 KiB leaves (S1 refill), 24
    for superpages (past the 32-entry second level), and 17 at fixed offsets.
    The bands allow variation in placement and memory response timing.
    """
    lines = output.splitlines()
    assert len(lines) == 39 and lines[0] == "MMUREACH begin", lines
    assert lines[-1] == "MMUREACH <<PASS>>"
    rows = iter(lines[1:-1])

    def read(pattern: str) -> tuple[int, ...]:
        line = next(rows)
        match = re.fullmatch("MMUREACH " + pattern, line)
        assert match, f"Expected {pattern}, got {line!r}"
        return tuple(map(int, match.groups()))

    def loads(name: str, cold: tuple[int, int]) -> None:
        cost = {}
        for n in PAGES:
            count = 256 if n < 16 else n * 8
            (cycles,) = read(rf"{name} pages={n} loads={count} cycles=([0-9]+)")
            c = cost[n] = cycles / count
            lo, hi = (3, 6) if n <= 4 else cold if n == 64 else (3, 16)
            assert lo <= c <= hi, (name, n, c)
        assert cost[64] > 1.1 * cost[4], (name, cost)

    loads("D level=0", (4, 9))
    loads("D level=1", (14, 50))
    loads("D level=2", (14, 50))
    visits = {}
    for n in PAGES:
        short, long, delta = read(
            rf"I pages={n} visits={8 * n} short=([0-9]+) long=([0-9]+) delta=([0-9]+)"
        )
        assert 3 <= short / (4 * n) <= 30 and 3 <= long / (12 * n) <= 30, (
            n,
            short,
            long,
        )
        visits[n] = delta / (8 * n)
        assert long - short == delta and 2 <= visits[n] <= 30, (n, delta)
    # About 4 cycles per visit on one page and 14 on 64.
    assert visits[64] > 2 * visits[1], visits
    loads("F", (9, 40))
    switch = {}
    for n in (*PAGES, 0):
        (switch[n],) = read(
            rf"C pages={n} switches=16 cycles=([0-9]+) signature={6144 if n else 0}"
        )
    # Sixteen empty switches take about 1250 cycles. The first page adds
    # about 800, and each extra dependent page about 450 over all switches.
    assert 800 <= switch[0] <= 2000, switch
    assert 400 <= switch[1] - switch[0] <= 1600, switch
    for a, b in zip(PAGES, PAGES[1:]):
        assert 250 <= (switch[b] - switch[a]) / (b - a) <= 900, switch
