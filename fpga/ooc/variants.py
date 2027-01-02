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

"""Coupled OOC cases and the small set of permitted external source edits."""

import re
from dataclasses import asdict, dataclass, replace
from itertools import product

TOPS = (
    "",
    "h1_fetch",
    "h2_dispatch",
    "h3_memory",
    "h4_cache",
    "h5_vector_memory",
    "h6_vector_execute",
    "h7_bus",
    "h8_fetch_pc",
    "h9_l1d",
)
PERIOD = {1: "3.103030303", 2: "6.206060606"}
# The focused cuts: the fetch tier with its PC, and the L1D with its request
# router. They sit outside the paired comparison matrix.
FOCUSED = (8, 9)
# The h6 floating-point options. Each lists the RTL macros it defines, with the
# option values that define the macro as 1. Every other value defines it as 0.
OPTIONS = {
    "rolling": {"FROST_VEC_FP_ROLLING": (1,)},
    "dot_pair": {"FROST_DOT_FP_PAIR": (1,)},
    # 1 is the vector conversions. 2 adds the multiply-accumulate, which needs
    # all three extensions.
    "bf16": {
        "FROST_ZFBFMIN": (2,),
        "FROST_VECTOR_ZVFBFMIN": (1, 2),
        "FROST_VECTOR_ZVFBFWMA": (2,),
    },
    "bf16_rolling": {"FROST_VECTOR_BF16_ROLLING": (1,)},
}


MATRIX_OPTIONS = {
    f"zvvm_{field}": {f"FROST_VECTOR_ZVVM_{field.upper()}": (1,)}
    for field in ("state", "tile", "int", "bf16")
}
ALL_OPTIONS = OPTIONS | MATRIX_OPTIONS


def require(condition, detail):
    """Reject a malformed or incomplete record even under python -O."""
    if not condition:
        raise ValueError(detail)


@dataclass(frozen=True)
class Features:
    """Capabilities are properties of the source, independent of the selected cut."""

    has_keys: bool = False
    has_vector: bool = False
    has_pairing: bool = False
    has_deep_ras: bool = False  # 16 return-stack entries, not 8
    has_filter: bool = False
    has_overlap: bool = False
    has_reset_hold: bool = False
    has_exclusion: bool = False
    has_vector_events: bool = False
    has_uncached_pbmt: bool = False
    has_rolling: bool = False
    has_dot_pair: bool = False
    has_bf16: bool = False
    has_ddr31_alias: bool = False
    has_zvvm: bool = False
    has_rvy: bool = False
    has_rvy_hybrid: bool = False
    has_reply_keys: bool = False


@dataclass(frozen=True)
class Case:
    """None requests the source default, distinct from every explicit setting."""

    h: int
    div: int = 1
    split: bool = False
    dual: bool = False
    por: bool = False
    ddr: int = 30
    trap: bool = False
    strict: bool = False
    misses: int = 8
    beat: int = 64
    width: int = 256
    cached_tier: int = 1
    prefetch: int = 3
    keys: int | None = None
    fill: int | None = None
    cross: int | None = None
    any_free: int | None = None
    pairing: int | None = None
    probe: int | None = None
    overlap: int | None = None
    rolling: int | None = None
    dot_pair: int | None = None
    bf16: int | None = None
    bf16_rolling: int | None = None
    zvvm_state: int | None = None
    zvvm_tile: int | None = None
    zvvm_int: int | None = None
    zvvm_bf16: int | None = None
    rvy: int | None = None

    @property
    def top(self):
        """Return the unique shell for this cut."""
        return TOPS[self.h]

    @property
    def frequency(self):
        """Match the board's integer parameter independently of the XDC period."""
        return 322265625 // self.div

    def validate(self, f: Features):
        """Fail before producing any files for an illegal or inactive override."""
        for name, value in asdict(self).items():
            expected = (
                bool if name in ("split", "dual", "por", "trap", "strict") else int
            )
            if value is None and name in (
                "keys",
                "fill",
                "cross",
                "any_free",
                "pairing",
                "probe",
                "overlap",
                "rvy",
                *ALL_OPTIONS,
            ):
                continue
            require(type(value) is expected, name)
        require(all(type(v) is bool for v in asdict(f).values()), "capability")
        h = self.h
        require(
            h in range(1, len(TOPS)) and self.div in PERIOD and self.ddr in (30, 31),
            "header",
        )
        require(h == 7 or not (self.split or self.dual or self.por), "bus branch")
        require((h == 1 or not self.trap) and (h == 3 or not self.strict), "fetch cut")
        require(
            self.width in (128, 256, 512) and (h not in (1, 8, 9) or self.width == 256),
            "width",
        )
        require(
            self.misses in (1, 2, 3, 4, 8)
            and self.beat in (32, 64)
            and (h == 4 or (self.misses, self.beat) == (8, 64)),
            "cache geometry",
        )
        require(
            self.cached_tier in (0, 1) and (h == 6 or self.cached_tier == 1),
            "cached tier",
        )
        require(self.prefetch == 3, "three data identities")
        require((self.fill is None) == (self.cross is None), "fill and crossing")
        for key, supported, choices in (
            ("keys", f.has_keys and h not in (6, 9), (1, 2)),
            ("fill", f.has_vector and h in (4, 5, 7), (0, 3, 6)),
            ("cross", f.has_vector and h in (4, 5, 7), (0, 1)),
            ("any_free", f.has_vector and h not in (1, 8, 9), (0, 1)),
            ("pairing", f.has_pairing and h != 9, (0, 1)),
            ("probe", f.has_filter and h in (3, 4, 7, 9), (0, 1, 2)),
            ("overlap", f.has_overlap and h in (3, 4, 7, 9), (0,)),
            # Read-ahead and sharing require a supported execution width.
            ("rolling", f.has_rolling and h == 6 and self.width in (256, 512), (0, 1)),
            (
                "dot_pair",
                f.has_dot_pair and h == 6 and self.width in (256, 512),
                (0, 1),
            ),
            ("bf16", f.has_bf16 and h == 6, (0, 1, 2)),
            ("bf16_rolling", self.bf16 in (1, 2) and self.width in (256, 512), (0, 1)),
            ("rvy", f.has_rvy, (0, 2) if f.has_rvy_hybrid else (0,)),
            *(
                (
                    name,
                    f.has_zvvm and 2 <= h <= 7,
                    (0, 1),
                )
                for name in MATRIX_OPTIONS
            ),
        ):
            value = getattr(self, key)
            require(
                value is None or (supported and value in choices),
                f"unsupported {key}={value}",
            )

    def effective(self, f):
        """Describe the expected active owners, separate from requested overrides."""
        self.validate(f)

        def option(name, exists, active, default):
            if not active:
                return "na"
            if not exists:
                return "absent"
            value = getattr(self, name)
            return default if value is None else value

        h = self.h
        cache = h in (3, 4, 7, 9)
        agent = h in (4, 5, 7)
        matrix = {}
        if f.has_zvvm and 2 <= h <= 7:
            for name in MATRIX_OPTIONS:
                matrix[name] = option(name, True, True, int(name != "zvvm_state"))
            matrix["zvvm_state"] = int(any(matrix.values()))
        return dict(
            keys="na" if h in (6, 9) else (self.keys or (2 if f.has_keys else 1)),
            fill=option("fill", f.has_vector, agent, 6),
            cross=option("cross", f.has_vector, agent, 1),
            any_free=option("any_free", f.has_vector, h not in (1, 8, 9), 1),
            sideband=86 if f.has_pairing else 80,
            pairing=option("pairing", f.has_pairing, h not in (1, 6, 9), 1),
            probe=option("probe", f.has_filter, cache, 2),
            overlap=option("overlap", f.has_overlap, cache, 1),
            reset_hold=int(self.split and f.has_reset_hold) if h == 7 else "na",
            exclusion=int(f.has_exclusion) if h not in (1, 6, 8, 9) else "na",
            frequency=self.frequency if h == 7 else "na",
            **matrix,
        )

    def flags(self, f):
        """Resolve native flags once for both frontends."""
        eff = self.effective(f)
        defines = [
            "FROST_XILINX_PRIMS",
            "FROST_VIVADO_SYNTH",
            f"FROST_DDR_CAPACITY_LOG2_BYTES={self.ddr}",
        ]
        if self.h == 1:
            params = {"KEYS": eff["keys"]}
        else:
            params = {} if self.h in FOCUSED else {"V_BITS": self.width}
        for enabled, flag in (
            (self.split, "SPLIT_CPU"),
            (self.dual, "DUAL_NIC"),
            (self.por, "POR"),
            (self.trap, "TRAP"),
            (self.h == 1 and f.has_pairing, "R2"),
            (self.h in (1, 2, 5) and f.has_keys, "HAS_FETCH_PAGE_KEYS"),
            (self.h == 6 and f.has_vector_events, "HAS_VECTOR_EVENTS"),
            (self.h in (3, 5, 9) and f.has_reply_keys, "HAS_REPLY_KEYS"),
            (self.h == 9 and self.overlap == 0, "SERIAL_WRITE"),
            (self.h in (2, 5, 6, 9) and f.has_uncached_pbmt, "HAS_UNCACHED_PBMT"),
            (self.h in (1, 2, 3, 4, 5, 7, 8, 9) and self.rvy == 2, "RVY"),
            (self.h in (6, 8) and self.rvy == 2, "RVY_HYBRID"),
        ):
            if enabled:
                defines.append("OOC_" + flag)
        if self.h == 3:
            params["STRICT_NORMAL"] = int(self.strict)
        if self.h == 4:
            params.update(N_MISS=self.misses, BEAT=self.beat)
        if self.h == 6:
            params["CACHED_TIER"] = self.cached_tier
        if self.h in (4, 5, 7):
            params["N_PREFETCH"] = 3
            if f.has_vector:
                defines.append("OOC_HAS_VECTOR_PREFETCH")
                if self.fill is not None:
                    params.update(V_FILL=self.fill, V_CROSS=self.cross)
        if self.probe is not None:
            defines.append(f"FROST_L1D_PROBE_FILTER={self.probe}")
        for option, macros in ALL_OPTIONS.items():
            value = getattr(self, option)
            if value is not None:
                defines.extend(f"{m}={int(value in on)}" for m, on in macros.items())
        if self.rvy == 2:
            defines.extend(("FROST_RVY=1", "FROST_RVY_HYBRID=1"))
        return defines, params

    def edit(self, name, text):
        """Require a unique instance-specific anchor and never edit the checkout."""
        if name == "riscv_pkg.sv" and self.pairing == 0:
            anchor = "localparam bit PairBranchFallthrough = 1'b1;"
            require(text.count(anchor) == 1, "pairing anchor")
            return text.replace(anchor, anchor.replace("1'b1", "1'b0"))
        for file, anchor, instance, key, value in (
            (
                "if_stage.sv",
                ".PA_COPY_HOLD(1'b1)",
                "u_immu",
                "FETCH_PAGE_KEYS",
                self.keys,
            ),
            (
                "vec_unit.sv",
                ".PREDECODED_MASK(1'b1)",
                "u_vmu",
                "ANY_FREE",
                self.any_free,
            ),
            (
                "coherent_hart_cache.sv",
                ".SIM_FAST_MAINT(SIM_FAST_MAINT)",
                "l1d",
                "WRITE_OVERLAP",
                # h9 instantiates the L1D in its own template.
                None if self.h == 9 else self.overlap,
            ),
        ):
            if file == name and value is not None:
                pattern = re.escape(anchor) + r"(?=\s*\)\s*" + instance + r"\s*\()"
                require(not re.search(r"\." + key + r"\s*\(", text), key)
                text, n = re.subn(pattern, anchor + f",\n      .{key}({value})", text)
                require(n == 1, f"{name} {key} edit count {n}")
        return text


def matrix():
    """Enumerate the matched shapes, functional rate first, then preview."""
    for div in (2, 1):
        primary = [Case(h, div) for h in range(1, 8)] + [Case(7, div, split=True)]
        yield from primary
        yield Case(1, div, ddr=31)
        yield Case(3, div, ddr=31)
        for ddr in (30, 31):
            yield Case(1, div, ddr=ddr, trap=True)
        for misses, beat in product((1, 2, 3, 4, 8), (32, 64)):
            if (misses, beat) != (8, 64):
                yield Case(4, div, misses=misses, beat=beat)
        for h, width in product((5, 6), (128, 512)):
            yield Case(h, div, width=width)
        for ddr in (30, 31):
            yield Case(3, div, ddr=ddr, strict=True)
        for split, dual, por in product((False, True), repeat=3):
            if dual or por:
                yield Case(7, div, split=split, dual=dual, por=por)


def focused():
    """Return the focused cuts, preview rate first like the matrix."""
    return [Case(h, div) for div in (2, 1) for h in FOCUSED]


def controls(case, features):
    """Cross independent controls only where that consumer exists."""
    axes = {}
    h = case.h
    if features.has_keys and h not in (6, 9):
        axes["keys"] = (None, 1, 2)
    if features.has_vector and h not in (1, 8, 9):
        axes["any_free"] = (None, 0, 1)
    if features.has_pairing and h != 9:
        axes["pairing"] = (0, 1)
    if features.has_filter and h in (3, 4, 7, 9):
        axes["probe"] = (None, 0, 1, 2)
    if features.has_overlap and h in (3, 4, 7, 9):
        axes["overlap"] = (None, 0)
    if h == 6:
        axes["cached_tier"] = (0, 1)
    budgets = [(None, None)]
    if features.has_vector and h in (4, 5, 7):
        budgets.extend(product((0, 3, 6), (0, 1)))
    for fill, cross in budgets:
        for values in product(*axes.values()):
            yield replace(
                case, fill=fill, cross=cross, **dict(zip(axes, values, strict=True))
            )


def comparisons(case):
    """Enumerate integration and control edges before experiment-specific trials.

    Roles are externally resolved source identities. Settings describe caller
    requests, so the implicit mode and its explicit equivalent remain distinct.
    The focused cuts have no paired roles.
    """
    if case.h in FOCUSED:
        return
    cache = case.h in (3, 4, 7)
    agent = case.h in (4, 5, 7)
    chain = (
        "main",
        "observer",
        "lookahead",
        "reset",
        "exclusion",
        "translation",
        "branch",
    )

    def edge(name, left, right, a=None, b=None):
        return dict(
            comparison=name,
            parent=left,
            candidate=right,
            parent_shape=asdict(a or case),
            shape=asdict(b or case),
        )

    for left, right in zip(chain, chain[1:], strict=False):
        yield edge(right, left, right)
    yield edge("prefix", "observer", "translation")
    if case.h != 6:
        one, two = replace(case, keys=1), replace(case, keys=2)
        yield edge("fixed-one", "exclusion", "translation", case, one)
        yield edge("fixed-two", "exclusion", "translation", case, two)
        yield edge("one-two", "translation", "translation", one, two)
        yield edge("two-default", "translation", "translation", two, case)
    if case.h != 1:
        for mode in (0, 1):
            yield edge(
                f"allocator-{mode}",
                "lookahead",
                "lookahead",
                case,
                replace(case, any_free=mode),
            )
    if agent:
        for cross in (0, 1):
            for fill in (0, 3, 6):
                selected = replace(case, fill=fill, cross=cross)
                yield edge(
                    f"budget-{fill}-{cross}", "observer", "lookahead", case, selected
                )
            yield edge(
                f"room-{cross}",
                "lookahead",
                "lookahead",
                replace(case, fill=3, cross=cross),
                replace(case, fill=6, cross=cross),
            )
    if cache:
        yield edge("serial", "observer", "observer", case, replace(case, overlap=0))
    if case.h == 6:
        yield edge("tier", "recovered", "recovered", case, replace(case, cached_tier=0))
    yield edge("width", "translation", "branch", case, replace(case, pairing=0))
    yield edge(
        "enable", "branch", "branch", replace(case, pairing=0), replace(case, pairing=1)
    )
    # Cross both supported package states with every numeric setting and
    # the untouched default. The plain family has no pairing capability.
    for prefix, base, states in (
        ("plain-", "translation", (None,)),
        ("", "branch", (0, 1)),
    ):
        port = prefix + "port"
        recovered = prefix + "recovered"
        for pairing in states:
            start = replace(case, pairing=pairing)
            tag = prefix + ("" if pairing is None else f"pair{pairing}-")
            for mode in (0, 1, 2, None) if cache else (None,):
                trial = replace(start, probe=mode)
                suffix = "default" if mode is None else str(mode)
                for label, left, right, a in (
                    ("port", base, port, start),
                    ("cost", base, recovered, start),
                    ("recovery", port, recovered, trial),
                ):
                    yield edge(f"{tag}{label}-{suffix}", left, right, a, trial)
                if pairing == 1:
                    yield edge(
                        f"interaction-{suffix}",
                        "plain-recovered",
                        "recovered",
                        replace(case, probe=mode),
                        trial,
                    )
                    yield edge(
                        f"combined-{suffix}", "translation", "recovered", case, trial
                    )
            if cache:
                for role in (port, recovered):
                    for a, b in ((0, 1), (0, 2), (1, 2), (2, None)):
                        yield edge(
                            f"{tag}{role}-{a}-{b if b is not None else 'default'}",
                            role,
                            role,
                            replace(start, probe=a),
                            replace(start, probe=b),
                        )
