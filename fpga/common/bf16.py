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

"""Build settings shared by BF16 verification, bare metal and device trees."""

from collections.abc import Mapping
from dataclasses import dataclass

SWITCHES = (
    "FROST_ZFBFMIN",
    "FROST_VECTOR_ZVFBFMIN",
    "FROST_VECTOR_ZVFBFWMA",
    "FROST_VECTOR_BF16_ROLLING",
    "FROST_VECTOR_ZVFH",
)
EXTENSIONS = ("zfbfmin", "zvfbfmin", "zvfbfwma")
# Read-ahead requires the vector minimum and VLEN 256 or 512. Profile checks
# the width before a build can select one of these profiles.
QUALIFIED: frozenset[tuple[str, bool, bool]] = frozenset(
    (row, rolling, half)
    for rolling, rows in (
        (False, ("000", "100", "010", "110", "111")),
        (True, ("010", "110", "111")),
    )
    for row in rows
    for half in (False, True)
)


@dataclass(frozen=True)
class Profile:
    """Scalar minimum, vector minimum and MAC, in that order."""

    row: str = "111"
    vector: bool = True
    rolling: bool = False
    half: bool = True
    vlen: int = 256

    def __post_init__(self) -> None:
        """Check extension dependencies and the width required for read-ahead."""
        if self.rolling and self.vlen not in (256, 512):
            raise ValueError("FROST_VECTOR_BF16_ROLLING=1 requires VLEN 256 or 512")
        if self.row not in ("000", "100", "010", "110", "111"):
            raise ValueError("Zvfbfwma needs both BF16 minimum extensions")
        if self.row[1] == "1" and not self.vector:
            raise ValueError("Zvfbfmin needs VECTOR")
        if self.rolling and self.row[1] != "1":
            raise ValueError("rolling needs Zvfbfmin")
        if self.vector and self.vlen not in (128, 256, 512):
            raise ValueError("vector VLEN must be 128, 256 or 512")

    @classmethod
    def from_env(
        cls, env: Mapping[str, str], vector: bool, *, vlen: int = 256
    ) -> "Profile":
        """Resolve build defaults for the selected vector geometry."""
        defaults = "11111" if vector else "10001"
        bits = [env.get(k, d) for k, d in zip(SWITCHES, defaults, strict=True)]
        if any(b not in ("0", "1") for b in bits):
            raise ValueError("BF16 and Zvfh switches must be 0 or 1")
        if "FROST_VECTOR_BF16_ROLLING" not in env:
            bits[3] = bits[1] if vector and vlen in (256, 512) else "0"
        return cls("".join(bits[:3]), vector, bits[3] == "1", bits[4] == "1", vlen)

    @property
    def defines(self) -> tuple[str, ...]:
        """Emit common numeric definitions for RTL and firmware probes."""
        bits = f"{self.row}{int(self.rolling)}{int(self.half)}"
        return tuple(f"{k}={v}" for k, v in zip(SWITCHES, bits, strict=True))

    @property
    def enabled(self) -> tuple[str, ...]:
        """List the extensions to exercise in verification."""
        return tuple(k for k, v in zip(EXTENSIONS, self.row, strict=True) if v == "1")

    @property
    def published(self) -> tuple[str, ...]:
        """List the extensions released for software discovery."""
        if (self.row, self.rolling, self.half) not in QUALIFIED:
            return ()
        return self.enabled

    def device_tree(self, extensions: tuple[str, ...]) -> tuple[str, ...]:
        """Insert qualified tokens before half precision or AIA, else append."""
        if self.vector != ("v" in extensions):
            raise ValueError("BF16 profile disagrees with the selected vector target")
        tokens = [
            t for t in extensions if t not in EXTENSIONS and (self.half or t != "zvfh")
        ]
        if "zfbfmin" in self.published:
            scalar_at = len(tokens)
            for anchor in ("zfh", "zfhmin", "smaia"):
                if anchor in tokens:
                    scalar_at = tokens.index(anchor)
                    break
            tokens.insert(scalar_at, "zfbfmin")
        vec_published = [t for t in ("zvfbfmin", "zvfbfwma") if t in self.published]
        if vec_published:
            vec_at = len(tokens)
            for anchor in ("zvfh", "zvfhmin", "smaia"):
                if anchor in tokens:
                    vec_at = tokens.index(anchor)
                    break
            tokens[vec_at:vec_at] = vec_published
        return tuple(tokens)

    @property
    def spike(self) -> str:
        """Select the reference ISA for the profile's register length."""
        isa = "rv64gcv" if self.vector else "rv64gc"
        isa += "_zfa_zfhmin"
        if self.vector:
            isa += (
                "_zve64d_zvfhmin" + ("_zvfh" if self.half else "") + f"_zvl{self.vlen}b"
            )
        return "_".join((isa, *self.enabled))
