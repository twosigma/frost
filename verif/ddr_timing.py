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


"""Resolve the simulation-only DDR service profile before starting the app."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
import random
import re

DEFAULTS = {
    "DDR_MODEL_LATENCY": 80,
    "DDR_MODEL_LATENCY_JITTER": 0,
    "DDR_MODEL_REORDER": 0,
}
# The cache and arbiter harnesses have their own compile-time timing pins.
HARNESSES = {"frost_cache_test_harness", "line_port_arbiter_test_harness"}
TOPS = HARNESSES | {"frost", "axi_behavioral_memory"}
CHANNELS = ("rd", "wr", "ar", "aw", "w")


def integer(value: str) -> int:
    """Read a known unsigned 32-bit decimal or based Verilog constant."""
    value = value.strip()
    literal = re.fullmatch(r"(?:(\d+))?'([sS]?)([bBoOdDhH])([0-9a-fA-F_]+)", value)
    if literal:
        width, signed, base, digits = literal.groups()
        bits = int(width) if width else 32
        if bits < 1:
            raise ValueError("DDR parameter literal width must be positive")
        number = int(
            digits.replace("_", ""),
            {"b": 2, "o": 8, "d": 10, "h": 16}[base.lower()],
        )
        if number.bit_length() > bits:
            raise ValueError("DDR parameter literal exceeds its declared width")
        if signed and number.bit_length() == bits:
            raise ValueError("DDR model parameters must be nonnegative")
    elif re.fullmatch(r"\+?[0-9][0-9_]*", value):
        number = int(value.replace("_", ""), 10)
    else:
        number = int(value, 0)
    if not 0 <= number <= 0xFFFFFFFF:
        raise ValueError("DDR model parameters must be unsigned 32-bit values")
    return number


def _pins(env: Mapping[str, str]) -> dict[str, str]:
    pins = {}
    for arg in env.get("FROST_VERILATOR_EXTRA_ARGS", "").split():
        if arg.startswith("-G") and "=" in arg:
            name, value = arg[2:].split("=", 1)
            pins[name] = value
    return pins


def settings(env: Mapping[str, str], top: str = "frost") -> dict[str, int]:
    """Resolve only winning pins. A present but empty latency pins the default."""
    for source in (
        "COCOTB_PLUSARGS",
        "PLUSARGS",
        "SIM_ARGS",
        "EXTRA_ARGS",
        "FROST_VERILATOR_EXTRA_ARGS",
    ):
        if re.search(
            r"\+(?:DDR_MODEL_(?:LATENCY(?:_JITTER)?|REORDER)|"
            r"ddr_(?:stress|max_stall|watchdog|expect|(?:rd|wr|ar|aw|w)_seed))=",
            env.get(source, ""),
        ):
            raise ValueError(
                f"Raw DDR timing plusarg in {source}, use FROST_VERILATOR_EXTRA_ARGS -G pins"
            )
    pins = _pins(env)
    if top in HARNESSES:
        if pins.keys() & DEFAULTS.keys():
            raise ValueError("Cache harnesses use -GMEM_LATENCY and -GMEM_REORDER")
        prefix, base = "MEM_", 12
    elif top == "axi_behavioral_memory":
        prefix, base = "", 30
    else:
        prefix, base = "DDR_MODEL_", 80
    values = {}
    for key, default in DEFAULTS.items():
        local = prefix + key.removeprefix("DDR_MODEL_")
        fallback = pins.get(local, str(base if key == "DDR_MODEL_LATENCY" else default))
        if key == "DDR_MODEL_LATENCY" and top not in HARNESSES and key in env:
            fallback = env[key].strip() or str(base)
        values[key] = integer(pins.get(key, fallback))
    if values["DDR_MODEL_REORDER"] not in (0, 1):
        raise ValueError("DDR_MODEL_REORDER must be 0 or 1")
    if max_delay(values) > 65535:
        raise ValueError("Maximum DDR delay exceeds 65535 cycles")
    return values


def max_delay(timing: Mapping[str, int]) -> int:
    """Return the maximum draw before scheduling, contention and backpressure."""
    return (
        timing["DDR_MODEL_LATENCY"]
        + timing["DDR_MODEL_LATENCY_JITTER"]
        + 7 * timing["DDR_MODEL_REORDER"]
    )


@dataclass(frozen=True)
class Profile:
    """A single source for runtime arguments, IRQ budgets and trace metadata."""

    timing: dict[str, int]
    stress: int
    max_stall: int
    seeds: dict[str, int]
    watchdog: int

    @classmethod
    def resolve(cls, env: Mapping[str, str], top: str) -> Profile:
        """Derive named, nonzero free-running phases independently of the timing draw."""
        timing = settings(env, top)
        seed = env.get("FROST_DDR_MODEL_SEED", "").strip()
        stress = integer(env.get("FROST_DDR_STRESS", str(int(bool(seed)))))
        stall = integer(env.get("FROST_DDR_MAX_STALL", "3" if stress else "0"))
        if stress > 1 or stall > 65535:
            raise ValueError("DDR stress must be 0 or 1 and max stall must fit 16 bits")
        legacy_phase = 0xACE1
        if top == "axi_behavioral_memory" and not stress:
            legacy_phase = integer(_pins(env).get("JITTER_SEED", "0")) or legacy_phase
        seeds = {}
        for channel, legacy in zip(
            CHANNELS, (legacy_phase, legacy_phase, 1, 2, 3), strict=True
        ):
            phase = (
                random.Random(f"ddr/{channel}/{seed}").randint(1, 65535)
                if stress
                else legacy
            )
            phase = integer(env.get(f"FROST_DDR_{channel.upper()}_SEED", str(phase)))
            if not 1 <= phase <= 65535:
                raise ValueError(f"DDR {channel} seed must be 1..65535")
            seeds[channel] = phase
        return cls(
            timing, stress, stall, seeds, integer(env.get("FROST_DDR_WATCHDOG", "1024"))
        )

    def plusargs(self) -> str:
        """Supply phases and an independent startup check on the effective HDL values."""
        expected = "".join(
            f"{v:04x}"
            for v in (
                *self.timing.values(),
                self.stress,
                self.max_stall,
                *self.seeds.values(),
            )
        )
        return " ".join(
            [
                f"+ddr_stress={self.stress}",
                f"+ddr_max_stall={self.max_stall}",
                f"+ddr_watchdog={self.watchdog}",
                *(f"+ddr_{name}_seed={phase}" for name, phase in self.seeds.items()),
                f"+ddr_expect={expected}",
            ]
        )

    def metadata(self) -> str:
        """Preserve the resolved configuration without reparsing simulator arguments."""
        return json.dumps(vars(self))
