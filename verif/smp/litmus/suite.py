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

"""The canonical litmus tests and their RVWMO outcome tables.

Each test names the values it observes in its final condition.  An outcome is
written as one character per observed value: a digit, or the name of a location for
its address.  ``allowed`` lists every outcome that RVWMO admits and ``forbidden``
every other combination of the listed values.  The tables are written by hand, from
the ISA manual's own litmus tests where it has one, and
``tests/test_smp_order.py`` compares them with the solver.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from functools import cached_property

from .program import Program, parse


@dataclass(frozen=True)
class Litmus:
    """A test with its outcome table."""

    name: str
    area: str
    source: str
    allowed: tuple[tuple[int, ...], ...]
    forbidden: tuple[tuple[int, ...], ...]
    # The table or chapter of the ISA manual that states the expected result.
    manual: str = ""

    @cached_property
    def program(self) -> Program:
        """Return the parsed test."""
        return parse(self.source)

    @property
    def observed(self) -> tuple[str, ...]:
        """Return the names of the observed values."""
        return tuple(name for name, _ in self.program.condition)

    @property
    def target(self) -> tuple[int, ...]:
        """Return the outcome that the final condition asks about."""
        return tuple(value for _, value in self.program.condition)

    @property
    def verdict(self) -> str:
        """Return whether the final condition is allowed or forbidden."""
        return "allowed" if self.target in self.allowed else "forbidden"

    def show(self, outcome: tuple[int, ...]) -> str:
        """Return an outcome in the notation of the tables."""
        names = {address: n for n, (address, _) in self.program.locations.items()}
        return "".join(names.get(value, str(value)) for value in outcome)


SUITE: dict[str, Litmus] = {}


def layout(name: str, init: str, columns: list[str], condition: str) -> str:
    """Return the litmus text of a test whose columns are ``;``-separated."""
    cells = [
        [f"P{i}" if text[0] != "#" else f"D{i}"]
        + [part.strip() for part in text.lstrip("#").split(";") if part.strip()]
        for i, text in enumerate(columns)
    ]
    widths = [max(map(len, column)) for column in cells]
    rows = [
        " | ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True))
        for row in itertools.zip_longest(*cells, fillvalue="")
    ]
    body = "\n".join(f" {row} ;" for row in rows)
    return f"RISCV {name}\n{{ {init} }}\n{body}\nexists ({condition})\n"


def _add(
    area: str,
    name: str,
    init: str,
    columns: list[str],
    condition: str,
    allowed: str,
    forbidden: str = "",
    *,
    manual: str = "",
) -> None:
    source = layout(name, init, columns, condition)
    locations = parse(source).locations

    def table(text: str) -> tuple[tuple[int, ...], ...]:
        return tuple(
            tuple(locations[c][0] if c in locations else int(c) for c in outcome)
            for outcome in text.split()
        )

    if name in SUITE:
        raise ValueError(f"duplicate litmus test: {name}")
    SUITE[name] = Litmus(name, area, source, table(allowed), table(forbidden), manual)


ALL2 = "00 01 10 11"
ALL3 = "000 001 010 011 100 101 110 111"
ALL4 = " ".join(map("".join, itertools.product("01", repeat=4)))

# An address dependency: the register keeps the address and carries the load.
_ADDRESS = "xor x9,{0},{0}; add {1},{1},x9"
# A data dependency of a stored constant.
_DATA = "xor {1},{0},{0}; ori {1},{1},1"
# A control dependency: both directions of the branch continue at the label.
_CONTROL = "bne {0},x0,LC00; LC00: "


# -- Message passing ---------------------------------------------------------
# P0 writes data (x), then a flag (y).  P1 reads the flag, then the data.
_MP = "0:x6=x; 0:x8=y; 1:x6=y; 1:x8=x;"


def _mp(name: str, writer: str, reader: str, allowed: str, forbidden: str = "") -> None:
    _add(
        "Message passing",
        name,
        _MP,
        [
            f"ori x5,x0,1; sw x5,0(x6); {writer}; sw x5,0(x8)",
            f"lw x5,0(x6); {reader} lw x7,0(x8)",
        ],
        "1:x5=1 /\\ 1:x7=0",
        allowed,
        forbidden,
    )


_mp("MP", "", "", ALL2)
_mp("MP+fence.w.w+po", "fence w,w", "", ALL2)
_mp("MP+po+fence.r.r", "", "fence r,r;", ALL2)
_mp("MP+fence.w.w+fence.r.r", "fence w,w", "fence r,r;", "00 01 11", "10")
_mp(
    "MP+fence.w.w+addr",
    "fence w,w",
    _ADDRESS.format("x5", "x8") + ";",
    "00 01 11",
    "10",
)
_mp("MP+fence.w.w+ctrl", "fence w,w", _CONTROL.format("x5"), ALL2)


# -- Store buffering ---------------------------------------------------------
# Each hart writes its own location, then reads the other's.
def _sb(name: str, first: str, second: str, allowed: str, forbidden: str = "") -> None:
    _add(
        "Store buffering",
        name,
        "0:x6=x; 0:x8=y; 1:x6=y; 1:x8=x;",
        [
            f"ori x5,x0,1; sw x5,0(x6); {first}; lw x7,0(x8)",
            f"ori x5,x0,1; sw x5,0(x6); {second}; lw x7,0(x8)",
        ],
        "0:x7=0 /\\ 1:x7=0",
        allowed,
        forbidden,
    )


_sb("SB", "", "", ALL2)
_sb("SB+fence.rw.rw+po", "fence rw,rw", "", ALL2)
_sb("SB+fence.w.r+fence.rw.rw", "fence w,r", "fence rw,rw", "01 10 11", "00")
_add(
    "Store buffering",
    "SB+rfi-fence.r.rs",
    "0:x8=x; 0:x9=y; 1:x8=x; 1:x9=y;",
    [
        "ori x6,x0,1; sw x6,0(x8); lw x10,0(x8); fence r,r; lw x11,0(x9)",
        "ori x6,x0,1; sw x6,0(x9); lw x12,0(x9); fence r,r; lw x13,0(x8)",
    ],
    "0:x10=1 /\\ 0:x11=0 /\\ 1:x12=1 /\\ 1:x13=0",
    "1010 1011 1110 1111",
    "0000 0001 0010 0011 0100 0101 0110 0111 1000 1001 1100 1101",
    manual="Appendix A, table 3",
)


# -- Load buffering ----------------------------------------------------------
# Each hart reads its own location, then writes the other's.
def _lb(name: str, first: str, second: str, allowed: str, forbidden: str = "") -> None:
    _add(
        "Load buffering",
        name,
        "0:x6=x; 0:x8=y; 1:x6=y; 1:x8=x;",
        [f"lw x5,0(x6); {first}", f"lw x5,0(x6); {second}"],
        "0:x5=1 /\\ 1:x5=1",
        allowed,
        forbidden,
    )


_PLAIN = "ori x7,x0,1; sw x7,0(x8)"
_WITH_DATA = _DATA.format("x5", "x7") + "; sw x7,0(x8)"
_WITH_ADDRESS = "ori x7,x0,1; " + _ADDRESS.format("x5", "x8") + "; sw x7,0(x8)"
_WITH_CONTROL = "ori x7,x0,1; " + _CONTROL.format("x5") + "sw x7,0(x8)"
_lb("LB", _PLAIN, _PLAIN, ALL2)
_lb("LB+data+po", _WITH_DATA, _PLAIN, ALL2)
_lb("LB+datas", _WITH_DATA, _WITH_DATA, "00 01 10", "11")
_lb("LB+addrs", _WITH_ADDRESS, _WITH_ADDRESS, "00 01 10", "11")
_lb("LB+ctrls", _WITH_CONTROL, _WITH_CONTROL, "00 01 10", "11")
_lb("LB+data+ctrl", _WITH_DATA, _WITH_CONTROL, "00 01 10", "11")
# Each hart copies the value it read, so a one would come from nowhere.
_lb("LB+copies", "sw x5,0(x8)", "sw x5,0(x8)", "00", "01 10 11")
_add(
    "Load buffering",
    "LB+fence.rw.rw+addr-po",
    "int64_t y=w; 0:x8=x; 0:x9=y; 0:x18=t; 1:x8=x; 1:x9=y;",
    [
        "lw x10,0(x8); fence rw,rw; sd x18,0(x9)",
        "ori x6,x0,1; ld x11,0(x9); lw x12,0(x11); sw x6,0(x8)",
    ],
    "0:x10=1 /\\ 1:x11=t",
    "0w 0t 1w",
    "1t",
    manual="Appendix A, table 11",
)
_add(
    "Load buffering",
    "LB+data-sc-data+data",
    "int64_t x=1; int64_t y=0; int64_t z=1; 0:x8=x; 0:x9=y; 0:x18=z; 1:x8=x; 1:x18=z;",
    [
        "ld x10,0(x8); lr.d x11,(x9); sc.d x12,x10,(x9); sd x12,0(x18)",
        "ld x13,0(x18); sd x13,0(x8)",
    ],
    "0:x10=0 /\\ 1:x13=0",
    "10 11",
    "00 01",
    manual="Appendix A, table 8",
)


# -- One write seen by several harts -----------------------------------------
def _iriw(name: str, first: str, second: str, forbidden: str = "") -> None:
    _add(
        "Multi-copy atomicity",
        name,
        "0:x6=x; 1:x6=x; 1:x8=y; 2:x6=y; 3:x6=y; 3:x8=x;",
        [
            "ori x5,x0,1; sw x5,0(x6)",
            f"lw x5,0(x6); {first} lw x7,0(x8)",
            "ori x5,x0,1; sw x5,0(x6)",
            f"lw x5,0(x6); {second} lw x7,0(x8)",
        ],
        "1:x5=1 /\\ 1:x7=0 /\\ 3:x5=1 /\\ 3:x7=0",
        " ".join(o for o in ALL4.split() if o != forbidden),
        forbidden,
    )


_iriw("IRIW", "", "")
_iriw("IRIW+fence.r.r+po", "fence r,r;", "")
_iriw("IRIW+fence.r.rs", "fence r,r;", "fence r,r;", "1010")
_READER = _ADDRESS.format("x5", "x8") + ";"
_iriw("IRIW+addrs", _READER, _READER, "1010")


def _wrc(name: str, middle: str, reader: str, forbidden: str = "") -> None:
    _add(
        "Multi-copy atomicity",
        name,
        "0:x6=x; 1:x6=x; 1:x8=y; 2:x6=y; 2:x8=x;",
        [
            "ori x5,x0,1; sw x5,0(x6)",
            f"lw x5,0(x6); {middle}",
            f"lw x5,0(x6); {reader} lw x7,0(x8)",
        ],
        "1:x5=1 /\\ 2:x5=1 /\\ 2:x7=0",
        " ".join(o for o in ALL3.split() if o != forbidden),
        forbidden,
    )


_wrc("WRC", _PLAIN, "")
_wrc("WRC+data+po", _WITH_DATA, "")
_wrc("WRC+po+addr", _PLAIN, _READER)
_wrc("WRC+data+addr", _WITH_DATA, _READER, "110")
_wrc("WRC+fence.r.w+fence.r.r", f"fence r,w; {_PLAIN}", "fence r,r;", "110")


# -- Two writes to one location, and other shapes that end in coherence order ----
def _r(name: str, first: str, second: str, allowed: str, forbidden: str = "") -> None:
    _add(
        "Write serialization",
        name,
        "0:x6=x; 0:x8=y; 1:x6=y; 1:x8=x;",
        [
            f"ori x5,x0,1; sw x5,0(x6); {first}; sw x5,0(x8)",
            f"ori x5,x0,2; sw x5,0(x6); {second}; lw x7,0(x8)",
        ],
        "y=2 /\\ 1:x7=0",
        allowed,
        forbidden,
    )


_r("R", "", "", "10 11 20 21")
_r("R+fence.w.w+po", "fence w,w", "", "10 11 20 21")
_r("R+po+fence.w.r", "", "fence w,r", "10 11 20 21")
_r("R+fence.w.w+fence.w.r", "fence w,w", "fence w,r", "10 11 21", "20")
_r("R+fence.rw.rws", "fence rw,rw", "fence rw,rw", "10 11 21", "20")


def _s(name: str, first: str, second: str, allowed: str, forbidden: str = "") -> None:
    _add(
        "Write serialization",
        name,
        "0:x6=x; 0:x8=y; 1:x6=y; 1:x8=x;",
        [
            f"ori x5,x0,2; sw x5,0(x6); {first}; ori x7,x0,1; sw x7,0(x8)",
            f"lw x5,0(x6); {second}",
        ],
        "x=2 /\\ 1:x5=1",
        allowed,
        forbidden,
    )


_s("S", "", _PLAIN, "10 11 20 21")
_s("S+fence.w.w+po", "fence w,w", _PLAIN, "10 11 20 21")
_s("S+po+data", "", _WITH_DATA, "10 11 20 21")
_s("S+fence.w.w+data", "fence w,w", _WITH_DATA, "10 11 20", "21")
_s("S+fence.w.w+ctrl", "fence w,w", _WITH_CONTROL, "10 11 20", "21")
_s("S+fence.rw.rws", "fence rw,rw", f"fence rw,rw; {_PLAIN}", "10 11 20", "21")


def _2p2w(
    name: str, first: str, second: str, allowed: str, forbidden: str = ""
) -> None:
    _add(
        "Write serialization",
        name,
        "0:x6=x; 0:x8=y; 1:x6=y; 1:x8=x;",
        [
            f"ori x5,x0,2; sw x5,0(x6); {first}; ori x7,x0,1; sw x7,0(x8)",
            f"ori x5,x0,2; sw x5,0(x6); {second}; ori x7,x0,1; sw x7,0(x8)",
        ],
        "x=2 /\\ y=2",
        allowed,
        forbidden,
    )


_2p2w("2+2W", "", "", "11 12 21 22")
_2p2w("2+2W+fence.w.w+po", "fence w,w", "", "11 12 21 22")
_2p2w("2+2W+fence.w.ws", "fence w,w", "fence w,w", "11 12 21", "22")
_add(
    "Write serialization",
    "S+fence.w.w+data-coi",
    "0:x8=x; 0:x9=y; 1:x8=x; 1:x9=y;",
    [
        "ori x6,x0,3; ori x7,x0,1; sw x6,0(x8); fence w,w; sw x7,0(x9)",
        "ori x28,x0,2; lw x10,0(x9); sw x10,0(x8); sw x28,0(x8)",
    ],
    "1:x10=1 /\\ x=3",
    "02 03 12",
    "13",
    manual="Appendix A, table 18",
)


# -- Coherence: one location -------------------------------------------------
_add(
    "Coherence",
    "CoRR",
    "0:x6=x; 1:x6=x;",
    ["ori x5,x0,1; sw x5,0(x6)", "lw x5,0(x6); lw x7,0(x6)"],
    "1:x5=1 /\\ 1:x7=0",
    "00 01 11",
    "10",
)
_add(
    "Coherence",
    "CoWR",
    "0:x6=x; 1:x6=x;",
    ["ori x5,x0,1; sw x5,0(x6); lw x7,0(x6)", "ori x5,x0,2; sw x5,0(x6)"],
    "0:x7=2 /\\ x=1",
    "11 12 22",
    "21",
)
_add(
    "Coherence",
    "CoRW",
    "0:x6=x; 1:x6=x;",
    ["lw x5,0(x6); ori x7,x0,1; sw x7,0(x6)", "ori x5,x0,2; sw x5,0(x6)"],
    "0:x5=2 /\\ x=2",
    "01 02 21",
    "22",
)
_add(
    "Coherence",
    "CoRW1",
    "0:x6=x;",
    ["lw x5,0(x6); ori x7,x0,1; sw x7,0(x6)"],
    "0:x5=1",
    "0",
    "1",
)
_add(
    "Coherence",
    "CoWW",
    "0:x6=x;",
    ["ori x5,x0,1; sw x5,0(x6); ori x7,x0,2; sw x7,0(x6)"],
    "x=1",
    "2",
    "1",
)


# -- Forwarding and pipeline dependencies ------------------------------------
_PUBLISH = "ori x6,x0,1; sw x6,0(x8); fence w,w; sw x6,0(x9)"
_THREE = "0:x8=x; 0:x9=y; 1:x8=x; 1:x9=y; 1:x18=z;"
_LAST = "xor x28,{0},{0}; add x8,x8,x28; lw {1},0(x8)"
_add(
    "Forwarding",
    "MP+fence.w.w+ctrl-rfi-addr",
    _THREE,
    [
        _PUBLISH,
        "ori x6,x0,1; lw x10,0(x9); bne x10,x0,LC00; LC00: sw x6,0(x18);"
        " lw x11,0(x18); " + _LAST.format("x11", "x12"),
    ],
    "1:x10=1 /\\ 1:x11=1 /\\ 1:x12=0",
    "010 011 110 111",
    "000 001 100 101",
    manual="Appendix A, table 4 (PPOCA)",
)
_add(
    "Forwarding",
    "MP+fence.w.w+fre-rfi-addr",
    _THREE,
    [
        _PUBLISH,
        "ori x7,x0,2; lw x10,0(x9); sw x7,0(x9); lw x11,0(x9); "
        + _LAST.format("x11", "x12"),
    ],
    "1:x10=1 /\\ 1:x11=2 /\\ 1:x12=0",
    "011 020 021 120 121",
    "010 110 111",
    manual="Appendix A, table 6",
)
_add(
    "Forwarding",
    "MP+fence.w.w+addr-rsw-addr",
    _THREE,
    [
        _PUBLISH,
        "lw x10,0(x9); xor x7,x10,x10; add x20,x18,x7; lw x11,0(x20);"
        " lw x12,0(x18); " + _LAST.format("x12", "x13"),
    ],
    "1:x10=1 /\\ 1:x11=0 /\\ 1:x12=0 /\\ 1:x13=0",
    "0000 0001 1000 1001",
    manual="Appendix A, table 7 (RSW)",
)
_add(
    "Forwarding",
    "MP+fence.w.w+addr-rdw-addr",
    _THREE + " 2:x18=z;",
    [
        _PUBLISH,
        "lw x10,0(x9); xor x7,x10,x10; add x20,x18,x7; lw x11,0(x20);"
        " lw x12,0(x18); " + _LAST.format("x12", "x13"),
        "ori x6,x0,1; sw x6,0(x18)",
    ],
    "1:x10=1 /\\ 1:x11=0 /\\ 1:x12=1 /\\ 1:x13=0",
    "0000 0001 0010 0011 0110 0111 1000 1001 1011 1110 1111",
    "0100 0101 1010 1100 1101",
)
_add(
    "Forwarding",
    "MP+fence.w.w+data-rfi-addr",
    _THREE,
    [
        _PUBLISH,
        "lw x10,0(x9); sw x10,0(x18); lw x11,0(x18); " + _LAST.format("x11", "x13"),
    ],
    "1:x10=1 /\\ 1:x13=0",
    "00 01 11",
    "10",
    manual="Appendix A, table 9",
)
_add(
    "Forwarding",
    "MP+fence.w.w+data-coi-rfi-addr",
    _THREE,
    [
        _PUBLISH,
        "ori x6,x0,1; lw x10,0(x9); sw x10,0(x18); sw x6,0(x18); lw x11,0(x18); "
        + _LAST.format("x11", "x13"),
    ],
    "1:x10=1 /\\ 1:x13=0",
    ALL2,
    manual="Appendix A, table 10",
)


# -- Every kind of fence, in three shapes ------------------------------------
# The fences that forbid each shape's relaxed outcome when both harts use them:
# message passing needs W-W and R-R, store buffering W-R, load buffering R-W.
FENCES = ("r,r r,w r,rw w,r w,w w,rw rw,r rw,w rw,rw tso").split()
FORBIDDING_FENCES = {
    "MP": ("rw,rw", "tso"),
    "SB": ("w,r", "w,rw", "rw,r", "rw,rw"),
    "LB": ("r,w", "r,rw", "rw,w", "rw,rw", "tso"),
}
for _fence in FENCES:
    _text = "fence.tso" if _fence == "tso" else f"fence {_fence}"
    _tag = f"fence.{_fence.replace(',', '.')}s"
    for _shape, _forbids in FORBIDDING_FENCES.items():
        _init = "0:x6=x; 0:x8=y; 1:x6=y; 1:x8=x;"
        _hit = _fence in _forbids
        if _shape == "MP":
            _columns = [
                f"ori x5,x0,1; sw x5,0(x6); {_text}; sw x5,0(x8)",
                f"lw x5,0(x6); {_text}; lw x7,0(x8)",
            ]
            _condition, _bad = "1:x5=1 /\\ 1:x7=0", "10"
        elif _shape == "SB":
            _columns = [f"ori x5,x0,1; sw x5,0(x6); {_text}; lw x7,0(x8)"] * 2
            _condition, _bad = "0:x7=0 /\\ 1:x7=0", "00"
        else:
            _columns = [f"ori x7,x0,1; lw x5,0(x6); {_text}; sw x7,0(x8)"] * 2
            _condition, _bad = "0:x5=1 /\\ 1:x5=1", "11"
        _add(
            "Fence kinds",
            f"{_shape}+{_tag}",
            _init,
            _columns,
            _condition,
            " ".join(o for o in ALL2.split() if not (_hit and o == _bad)),
            _bad if _hit else "",
        )


# -- AMO annotations, word and doubleword ------------------------------------
# P0 publishes with an AMO and P1 consumes with one, or both harts write with an
# AMO and then read.  The verdict depends on which side of the AMO is ordered.
ANNOTATIONS = ("", ".aq", ".rl", ".aqrl")
FORBIDDING_ANNOTATIONS = {"MP": (".aqrl",), "SB": (".aq", ".aqrl")}
_WIDTH = {"w": ("int", "sw", "lw"), "d": ("int64_t", "sd", "ld")}
for _width, (_type, _store, _load) in _WIDTH.items():
    _init = f"{_type} x=0; {_type} y=0; 0:x6=x; 0:x8=y; 1:x6=y; 1:x8=x;"
    for _suffix in ANNOTATIONS:
        _swap, _or = f"amoswap.{_width}{_suffix}", f"amoor.{_width}{_suffix}"
        _hit = _suffix in FORBIDDING_ANNOTATIONS["MP"]
        _add(
            "AMO ordering",
            f"MP+{_swap}+{_or}",
            _init,
            [
                f"ori x5,x0,1; {_store} x5,0(x6); {_swap} x0,x5,(x8)",
                f"{_or} x5,x0,(x6); {_load} x7,0(x8)",
            ],
            "1:x5=1 /\\ 1:x7=0",
            "00 01 11" if _hit else ALL2,
            "10" if _hit else "",
        )
        _hit = _suffix in FORBIDDING_ANNOTATIONS["SB"]
        _add(
            "AMO ordering",
            f"SB+{_swap}s",
            _init,
            [f"ori x5,x0,1; {_swap} x0,x5,(x6); {_load} x7,0(x8)"] * 2,
            "0:x7=0 /\\ 1:x7=0",
            "01 10 11" if _hit else ALL2,
            "00" if _hit else "",
        )
    # A release before an acquire: only the RCsc rule orders them.
    _add(
        "AMO ordering",
        f"SB+amoswap.{_width}.rl-amoor.{_width}.aqs",
        _init,
        [f"ori x5,x0,1; amoswap.{_width}.rl x0,x5,(x6); amoor.{_width}.aq x7,x0,(x8)"]
        * 2,
        "0:x7=0 /\\ 1:x7=0",
        "01 10 11",
        "00",
    )
    _add(
        "AMO ordering",
        f"SB+amoswap.{_width}.rl-amoor.{_width}s",
        _init,
        [f"ori x5,x0,1; amoswap.{_width}.rl x0,x5,(x6); amoor.{_width} x7,x0,(x8)"] * 2,
        "0:x7=0 /\\ 1:x7=0",
        ALL2,
    )
    _add(
        "AMO ordering",
        f"MP+amoswap.{_width}.rl+amoor.{_width}.aq",
        _init,
        [
            f"ori x5,x0,1; {_store} x5,0(x6); amoswap.{_width}.rl x0,x5,(x8)",
            f"amoor.{_width}.aq x5,x0,(x6); {_load} x7,0(x8)",
        ],
        "1:x5=1 /\\ 1:x7=0",
        "00 01 11",
        "10",
    )
    # A load that returns an AMO's value follows it (rule 3).  The same program
    # with a plain store is SB+rfi-fence.r.rs, which allows the outcome.
    _add(
        "AMO ordering",
        f"SB+amoswap.{_width}-rfi-fence.r.rs",
        _init,
        [
            f"ori x5,x0,1; amoswap.{_width} x0,x5,(x6); {_load} x9,0(x6);"
            f" fence r,r; {_load} x7,0(x8)"
        ]
        * 2,
        "0:x9=1 /\\ 0:x7=0 /\\ 1:x9=1 /\\ 1:x7=0",
        "1011 1110 1111",
        "1010 0000 0001 0010 0011 0100 0101 0110 0111 1000 1001 1100 1101",
    )

# -- AMO atomicity -----------------------------------------------------------
for _width, (_type, _store, _load) in _WIDTH.items():
    _add(
        "AMO atomicity",
        f"AMO+AMO.{_width}",
        f"{_type} x=0; 0:x6=x; 1:x6=x;",
        [f"ori x7,x0,1; amoadd.{_width} x5,x7,(x6)"] * 2,
        "0:x5=0 /\\ 1:x5=0 /\\ x=1",
        "012 102",
        "001 002 011 101 111 112",
    )
    _add(
        "AMO atomicity",
        f"AMO+W.{_width}",
        f"{_type} x=0; 0:x6=x; 1:x6=x;",
        [
            f"ori x7,x0,1; amoadd.{_width} x5,x7,(x6)",
            f"ori x7,x0,2; {_store} x7,0(x6)",
        ],
        "0:x5=0 /\\ x=1",
        "02 23",
        "01 03 21 22",
    )


# -- LR/SC -------------------------------------------------------------------
for _width, (_type, _store, _load) in _WIDTH.items():
    # A peer writes before the LR's read (the LR returns 2) or after it.
    _add(
        "LR/SC",
        f"LRSC.{_width}+W",
        f"{_type} x=0; 0:x6=x; 1:x6=x;",
        [
            f"ori x8,x0,1; lr.{_width} x5,(x6); sc.{_width} x7,x8,(x6)",
            f"ori x9,x0,2; {_store} x9,0(x6)",
        ],
        "0:x5=0 /\\ 0:x7=0 /\\ x=1",
        "002 012 201 212",
        "001 011 202 211",
    )
    # A peer only reads, so the SC may always succeed.
    _add(
        "LR/SC",
        f"LRSC.{_width}+RR",
        f"{_type} x=0; 0:x6=x; 1:x6=x;",
        [
            f"ori x8,x0,1; lr.{_width} x5,(x6); sc.{_width} x7,x8,(x6)",
            f"{_load} x5,0(x6); {_load} x7,0(x6)",
        ],
        "0:x7=0 /\\ 1:x5=1 /\\ 1:x7=0",
        "000 001 011 100",
        "010 101 110 111",
    )
    # Two increments: when both succeed, neither is lost.
    _add(
        "LR/SC",
        f"LRSC.{_width}+LRSC.{_width}",
        f"{_type} x=0; 0:x6=x; 1:x6=x;",
        [f"lr.{_width} x5,(x6); addi x8,x5,1; sc.{_width} x7,x8,(x6)"] * 2,
        "0:x7=0 /\\ 1:x7=0 /\\ x=1",
        "002 011 101 110",
        "000 001 010 012 100 102 111 112",
    )
    _add(
        "LR/SC",
        f"MP+sc.{_width}.rl+lr.{_width}.aq",
        f"{_type} x=0; {_type} y=0; 0:x6=x; 0:x8=y; 1:x6=y; 1:x8=x;",
        [
            f"ori x5,x0,1; {_store} x5,0(x6);"
            f" lr.{_width} x9,(x8); sc.{_width}.rl x7,x5,(x8)",
            f"lr.{_width}.aq x5,(x6); {_load} x7,0(x8)",
        ],
        "0:x7=0 /\\ 1:x5=1 /\\ 1:x7=0",
        "000 001 011 100 101",
        "010 110 111",
    )
for _number, (_init, _between, _lr, _sc) in enumerate(
    (
        ("int64_t", "sd x6,0(x8)", "lr.d x10,(x8)", "sc.d x28,x7,(x8)"),
        ("int64_t", "sw x6,4(x8)", "lr.d x10,(x8)", "sc.d x28,x7,(x8)"),
        ("int64_t", "sw x6,4(x8)", "lr.w x10,(x8)", "sc.w x28,x7,(x8)"),
        ("int64_t", "sw x6,4(x8); addi x8,x8,8", "lr.w x10,(x8)", "sc.w x28,x7,(x8)"),
    ),
    start=1,
):
    _add(
        "LR/SC",
        f"LRSC+own-store.{_number}",
        f"{_init} x=0; 0:x8=x;",
        [f"ori x6,x0,1; ori x7,x0,2; {_lr}; {_between}; {_sc}"],
        "0:x28=0",
        "0 1",
        manual=f"Appendix A, table 5 (column {_number})",
    )
_add(
    "LR/SC",
    "SC+unpaired",
    "0:x6=x;",
    ["ori x8,x0,1; sc.w x7,x8,(x6)"],
    "0:x7=0",
    "1",
    "0",
)
_add(
    "LR/SC",
    "LRSC+SC",
    "0:x6=x;",
    ["ori x8,x0,1; lr.w x5,(x6); sc.w x7,x8,(x6); sc.w x9,x8,(x6)"],
    "0:x7=0 /\\ 0:x9=0",
    "01 11",
    "00 10",
)
_add(
    "LR/SC",
    "SB+lrsc-rfi-fence.r.rs",
    "0:x6=x; 0:x8=y; 1:x6=y; 1:x8=x;",
    ["ori x5,x0,1; lr.w x9,(x6); sc.w x9,x5,(x6); lw x10,0(x6); fence r,r; lw x7,0(x8)"]
    * 2,
    "0:x10=1 /\\ 0:x7=0 /\\ 1:x10=1 /\\ 1:x7=0",
    "0000 0010 0110 1000 1001 1011 1110 1111",
    "0001 0011 0100 0101 0111 1010 1100 1101",
)


# -- Cache-block operations --------------------------------------------------
_BLOCK = "x=1; x+32=1; 0:x6=x; 0:x8=y; 1:x6=y; 1:x8=x;"
_add(
    "Cache blocks",
    "CBO.ZERO+halves",
    "x=1; x+32=1; 0:x6=x; 1:x8=x;",
    ["cbo.zero (x6)", "lw x5,0(x8); fence r,r; lw x7,32(x8)"],
    "1:x5=0 /\\ 1:x7=1",
    ALL2,
)
_add(
    "Cache blocks",
    "MP+cbo.zero-fence.w.w+fence.r.r",
    _BLOCK,
    [
        "ori x5,x0,1; cbo.zero (x6); fence w,w; sw x5,0(x8)",
        "lw x5,0(x6); fence r,r; lw x7,0(x8); lw x9,32(x8)",
    ],
    "1:x5=1 /\\ 1:x7=0 /\\ 1:x9=1",
    "000 001 010 011 100",
    "101 110 111",
)
_add(
    "Cache blocks",
    "MP+cbo.zero-po+fence.r.r",
    _BLOCK,
    [
        "ori x5,x0,1; cbo.zero (x6); sw x5,0(x8)",
        "lw x5,0(x6); fence r,r; lw x7,0(x8); lw x9,32(x8)",
    ],
    "1:x5=1 /\\ 1:x7=0 /\\ 1:x9=1",
    ALL3,
)
_add(
    "Cache blocks",
    "CoWR+cbo.zero",
    "x=1; x+32=1; 0:x6=x;",
    ["cbo.zero (x6); lw x5,0(x6); lw x7,32(x6)"],
    "0:x5=0 /\\ 0:x7=1",
    "00",
    "01 10 11",
)
for _operation in ("clean", "flush"):
    # The device reads main memory, so the store must be written back before the
    # release that announces it.
    _add(
        "Cache blocks",
        f"MP+cbo.{_operation}-fence.w.w+ncread",
        _MP,
        [
            f"ori x5,x0,1; sw x5,0(x6); cbo.{_operation} (x6); fence w,w; sw x5,0(x8)",
            "#lw x5,0(x6); ncread x7,0(x8)",
        ],
        "1:x5=1 /\\ 1:x7=0",
        "00 01 11",
        "10",
    )
    _add(
        "Cache blocks",
        f"MP+cbo.{_operation}-po+ncread",
        _MP,
        [
            f"ori x5,x0,1; sw x5,0(x6); cbo.{_operation} (x6); sw x5,0(x8)",
            "#lw x5,0(x6); ncread x7,0(x8)",
        ],
        "1:x5=1 /\\ 1:x7=0",
        ALL2,
    )
    _add(
        "Cache blocks",
        f"MP+cbo.{_operation}-fence.w.w+fence.r.r",
        _MP,
        [
            f"ori x5,x0,1; sw x5,0(x6); cbo.{_operation} (x6); fence w,w; sw x5,0(x8)",
            "lw x5,0(x6); fence r,r; lw x7,0(x8)",
        ],
        "1:x5=1 /\\ 1:x7=0",
        "00 01 11",
        "10",
    )
    # The operation follows the store and precedes the load of the same block, so
    # the load cannot take the store's value early as in SB+rfi-fence.r.rs.
    _add(
        "Cache blocks",
        f"SB+cbo.{_operation}-fence.r.rs",
        "0:x6=x; 0:x8=y; 1:x6=y; 1:x8=x;",
        [
            f"ori x5,x0,1; sw x5,0(x6); cbo.{_operation} (x6); lw x9,0(x6);"
            " fence r,r; lw x7,0(x8)"
        ]
        * 2,
        "0:x9=1 /\\ 0:x7=0 /\\ 1:x9=1 /\\ 1:x7=0",
        "1011 1110 1111",
        " ".join(o for o in ALL4.split() if o not in ("1011", "1110", "1111")),
    )
_add(
    "Cache blocks",
    "MP+fence.w.w+ncread",
    _MP,
    [
        "ori x5,x0,1; sw x5,0(x6); fence w,w; sw x5,0(x8)",
        "#lw x5,0(x6); ncread x7,0(x8)",
    ],
    "1:x5=1 /\\ 1:x7=0",
    ALL2,
)
_add(
    "Cache blocks",
    "W+cbo.inval+R",
    "0:x6=x;",
    ["ori x5,x0,1; sw x5,0(x6); cbo.inval (x6); lw x7,0(x6)"],
    "0:x7=0",
    "0 1",
    manual="CMO chapter, load values",
)
_add(
    "Cache blocks",
    "W+cbo.clean-cbo.inval+R",
    "0:x6=x;",
    ["ori x5,x0,1; sw x5,0(x6); cbo.clean (x6); cbo.inval (x6); lw x7,0(x6)"],
    "0:x7=0",
    "1",
    "0",
    manual="CMO chapter, load values",
)


# -- Page tables -------------------------------------------------------------
# A page-table entry holds 0, and 1 once a peer has changed it.  P1 learns of the
# change from a flag.
def _shootdown(
    name: str, writer: str, reader: str, allowed: str, forbidden: str = ""
) -> None:
    _add(
        "Page tables",
        name,
        _MP,
        [
            f"ori x5,x0,1; sw x5,0(x6); {writer}; sw x5,0(x8)",
            f"lw x5,0(x6); {reader}; ptw x7,0(x8)",
        ],
        "1:x5=1 /\\ 1:x7=0",
        allowed,
        forbidden,
    )


_shootdown("PTE+fence.w.w+sfence.vma", "fence w,w", "sfence.vma", "00 01 11", "10")
_shootdown("PTE+fence.w.w+po", "fence w,w", "", ALL2)
_shootdown("PTE+fence.w.w+fence.rw.rw", "fence w,w", "fence rw,rw", ALL2)
_shootdown("PTE+po+sfence.vma", "", "sfence.vma", ALL2)
_add(
    "Page tables",
    "PTE.local+sfence.vma",
    "0:x6=x;",
    ["ori x5,x0,1; sw x5,0(x6); sfence.vma; ptw x7,0(x6)"],
    "0:x7=0",
    "1",
    "0",
)
_add(
    "Page tables",
    "PTE.local+po",
    "0:x6=x;",
    ["ori x5,x0,1; sw x5,0(x6); ptw x7,0(x6)"],
    "0:x7=0",
    "0 1",
)


# -- Instruction fetch -------------------------------------------------------
# A code word holds 0, and 1 once it has been rewritten.
def _patch(
    name: str,
    writer: str,
    reader: str,
    allowed: str,
    forbidden: str = "",
    manual: str = "",
) -> None:
    _add(
        "Instruction fetch",
        name,
        _MP,
        [
            f"ori x5,x0,1; sw x5,0(x6); {writer}; sw x5,0(x8)",
            f"lw x5,0(x6); {reader}; ifetch x7,0(x8)",
        ],
        "1:x5=1 /\\ 1:x7=0",
        allowed,
        forbidden,
        manual=manual,
    )


_patch(
    "CODE+fence.w.w+fence.i",
    "fence w,w",
    "fence.i",
    "00 01 11",
    "10",
    manual="Zifencei chapter",
)
_patch("CODE+fence.w.w+po", "fence w,w", "", ALL2)
_patch("CODE+fence.w.w+fence.rw.rw", "fence w,w", "fence rw,rw", ALL2)
_patch("CODE+po+fence.i", "", "fence.i", ALL2)
_add(
    "Instruction fetch",
    "CODE.local+fence.i",
    "0:x6=x;",
    ["ori x5,x0,1; sw x5,0(x6); fence.i; ifetch x7,0(x6)"],
    "0:x7=0",
    "1",
    "0",
)
_add(
    "Instruction fetch",
    "CODE.local+po",
    "0:x6=x;",
    ["ori x5,x0,1; sw x5,0(x6); ifetch x7,0(x6)"],
    "0:x7=0",
    "0 1",
)
# Later instructions are fetched after the FENCE.I, and an instruction's own
# accesses follow its fetch.
_add(
    "Instruction fetch",
    "MP+fence.w.w+fence.i",
    _MP,
    [
        "ori x5,x0,1; sw x5,0(x6); fence w,w; sw x5,0(x8)",
        "lw x5,0(x6); fence.i; lw x7,0(x8)",
    ],
    "1:x5=1 /\\ 1:x7=0",
    "00 01 11",
    "10",
    manual="Zifencei chapter",
)


# -- Vector accesses ---------------------------------------------------------
_VECTOR = "vsetivli x0,2,e32,m1,ta,ma"
_add(
    "Vector and DMA",
    "MP+vse32-fence.w.w+fence.r.r-vle32",
    _MP,
    [
        f"ori x5,x0,1; {_VECTOR}; vmv.v.i v1,1; vse32.v v1,(x6); fence w,w;"
        " sw x5,0(x8)",
        f"{_VECTOR}; lw x5,0(x6); fence r,r; vle32.v v2,(x8)",
    ],
    "1:x5=1 /\\ 1:v2[0]=1 /\\ 1:v2[1]=0",
    "000 001 010 011 111",
    "100 101 110",
)
_add(
    "Vector and DMA",
    "MP+vse32-po+po-vle32",
    _MP,
    [
        f"ori x5,x0,1; {_VECTOR}; vmv.v.i v1,1; vse32.v v1,(x6); sw x5,0(x8)",
        f"{_VECTOR}; lw x5,0(x6); vle32.v v2,(x8)",
    ],
    "1:x5=1 /\\ 1:v2[0]=1 /\\ 1:v2[1]=0",
    ALL3,
)
# A vector load depends on the register that gives its base address.
_add(
    "Vector and DMA",
    "MP+fence.w.w+addr-vle32",
    _MP,
    [
        "ori x5,x0,1; sw x5,0(x6); sw x5,4(x6); fence w,w; sw x5,0(x8)",
        f"{_VECTOR}; lw x5,0(x6); {_ADDRESS.format('x5', 'x8')}; vle32.v v2,(x8)",
    ],
    "1:x5=1 /\\ 1:v2[0]=1 /\\ 1:v2[1]=0",
    "000 001 010 011 111",
    "100 101 110",
)
# The elements of one instruction are not ordered.
_add(
    "Vector and DMA",
    "vse32+fence.r.r",
    "0:x6=x; 1:x8=x;",
    [
        f"{_VECTOR}; vmv.v.i v1,1; vse32.v v1,(x6)",
        "lw x5,0(x8); fence r,r; lw x7,4(x8)",
    ],
    "1:x5=1 /\\ 1:x7=0",
    ALL2,
)
_add(
    "Vector and DMA",
    "CoWR+vle32",
    "0:x6=x;",
    [f"{_VECTOR}; ori x5,x0,1; sw x5,4(x6); vle32.v v2,(x6)"],
    "0:v2[0]=0 /\\ 0:v2[1]=0",
    "01",
    "00 10 11",
)

# -- Device writes seen by both harts ----------------------------------------
_PAIRS = ("00", "01", "11")
_add(
    "Vector and DMA",
    "DMA+fence.r.rs",
    "0:x6=x; 0:x8=y; 1:x6=y; 1:x8=x; 2:x6=y; 2:x8=x;",
    ["#ori x5,x0,1; sw x5,0(x6); sw x5,0(x8)"]
    + ["lw x5,0(x6); fence r,r; lw x7,0(x8)"] * 2,
    "1:x5=1 /\\ 1:x7=0 /\\ 2:x5=1 /\\ 2:x7=1",
    " ".join(a + b for a in _PAIRS for b in _PAIRS),
    " ".join(o for o in ALL4.split() if "10" in (o[:2], o[2:])),
)
_add(
    "Vector and DMA",
    "DMA+po+fence.r.r",
    "0:x6=x; 0:x8=y; 1:x6=y; 1:x8=x; 2:x6=y; 2:x8=x;",
    [
        "#ori x5,x0,1; sw x5,0(x6); sw x5,0(x8)",
        "lw x5,0(x6); lw x7,0(x8)",
        "lw x5,0(x6); fence r,r; lw x7,0(x8)",
    ],
    "1:x5=1 /\\ 1:x7=0 /\\ 2:x5=1 /\\ 2:x7=1",
    " ".join(o for o in ALL4.split() if o[2:] != "10"),
    " ".join(o for o in ALL4.split() if o[2:] == "10"),
)
_add(
    "Vector and DMA",
    "DMA.read+fence.w.w",
    _MP,
    [
        "ori x5,x0,1; sw x5,0(x6); fence w,w; sw x5,0(x8)",
        "#lw x5,0(x6); lw x7,0(x8)",
    ],
    "1:x5=1 /\\ 1:x7=0",
    "00 01 11",
    "10",
)
_add(
    "Vector and DMA",
    "DMA.read+po",
    _MP,
    ["ori x5,x0,1; sw x5,0(x6); sw x5,0(x8)", "#lw x5,0(x6); lw x7,0(x8)"],
    "1:x5=1 /\\ 1:x7=0",
    ALL2,
)


# -- Mixed access sizes ------------------------------------------------------
# The manual notes that its axiomatic model permits these three outcomes.
_FIRST = "ori x6,x0,1; lw x10,0(x8); fence rw,rw; sw x6,0(x9)"
_add(
    "Mixed sizes",
    "LB+fence.rw.rw+popl-ld-lw-addr",
    "int64_t z=0; 0:x8=x; 0:x9=y; 1:x8=x; 1:x9=y; 1:x18=z;",
    [
        _FIRST,
        "ori x6,x0,1; lw x11,0(x9); amoswap.w.rl x12,x6,(x18); ld x13,0(x18);"
        " lw x14,4(x18); xor x15,x14,x14; add x8,x8,x15; sw x6,0(x8)",
    ],
    "0:x10=1 /\\ 1:x11=1 /\\ 1:x12=0 /\\ 1:x13=1 /\\ 1:x14=0",
    "00010 01010 10010 11010",
    manual="Appendix A, table 19",
)
_add(
    "Mixed sizes",
    "LB+fence.rw.rw+ld-lw-addr",
    "int64_t y=0; 0:x8=x; 0:x9=y; 1:x8=x; 1:x9=y;",
    [
        _FIRST,
        "ori x6,x0,1; ld x11,0(x9); lw x12,4(x9); xor x13,x12,x12; add x8,x8,x13;"
        " sw x6,0(x8)",
    ],
    "0:x10=1 /\\ 1:x11=1 /\\ 1:x12=0",
    "000 010 100 110",
    manual="Appendix A, table 20",
)
_add(
    "Mixed sizes",
    "LB+fence.rw.rw+sw-ld-lw-addr",
    "int64_t y=0; 0:x8=x; 0:x9=y; 1:x8=x; 1:x9=y;",
    [
        _FIRST,
        "ori x6,x0,1; sw x6,4(x9); ld x11,0(x9); lw x12,4(x9);"
        " andi x14,x11,1; xor x13,x12,x12; add x8,x8,x13; sw x6,0(x8)",
    ],
    "0:x10=1 /\\ 1:x14=1 /\\ 1:x12=1",
    "001 011 101 111",
    manual="Appendix A, table 21",
)
