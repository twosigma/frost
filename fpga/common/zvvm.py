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

"""Build settings shared by Integrated Matrix Extension (Zvvm 0.9.0) checks."""

import re
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

_VERILOG_PARAM_LITERAL_RE = re.compile(
    r"-G[A-Za-z_][A-Za-z0-9_]*=(?:\d+)?'[sS]?[bBoOdDhH][0-9a-fA-F_]+(?=$|\s)"
)

SWITCHES = (
    "FROST_VECTOR_ZVVM_STATE",
    "FROST_VECTOR_ZVVM_TILE",
    "FROST_VECTOR_ZVVM_INT",
    "FROST_VECTOR_ZVVM_BF16",
)
DATAPATH_SWITCHES = (
    ("FROST_VECTOR_ZVVM_TILE", 0, "tile load/store datapath"),
    ("FROST_VECTOR_ZVVM_INT", 1, "integer matrix multiply datapath"),
    ("FROST_VECTOR_ZVVM_BF16", 2, "BF16 matrix multiply datapath"),
)
EXTENSIONS = (
    "zvvmtls",
    "zvvmttls",
    "zvvi16i32mm",
    "zvvi8i32mm",
    "zvvi4i32mm",
    "zvvbf16fp32mm",
)
# Implemented datapath mask matching riscv_pkg::ZvvmLanded ({bf16, int, tile}).
LANDED_MASK = 0b000
# No Zvvm extension is published for software discovery before qualification.
QUALIFIED: frozenset[tuple[bool, bool, bool, bool]] = frozenset()

TILE_FORMS = frozenset({"vmtl.v", "vmts.v", "vmttl.v", "vmtts.v"})
INT_FORMS = frozenset({"vwmmacc.vv", "vqmmacc.vv", "v8wmmacc.vv"})
BF16_FORMS = frozenset({"vfwmmacc.vv"})
VILL = 1 << 63


def frost_lambda(sew: int) -> int:
    """Return the supported Zvvm lambda for a legal SEW (4, 2, 1, 1)."""
    if sew not in (8, 16, 32, 64):
        raise ValueError(f"unsupported SEW {sew}")
    return max(1, 32 // sew)


def lambda_code(sew: int) -> int:
    """Return the vtype[62:60] encoding for a legal SEW (3, 2, 1, 1)."""
    if sew not in (8, 16, 32, 64):
        return 0
    return {8: 3, 16: 2, 32: 1, 64: 1}[sew]


def tokenize_verilator_args(verilator_args: str | Iterable[str]) -> list[str]:
    """Tokenize Verilator arguments using POSIX shell quoting rules.

    Preserves unquoted ``-G<PARAM>=<width>'[sS]?[bBoOdDhH]<digits>`` Verilog
    based literals (which contain an unquoted base apostrophe before the
    runner normalizes them for Make) while applying POSIX shell quoting to all
    other arguments and rejecting unclosed quotes.
    """
    if not isinstance(verilator_args, str):
        return list(verilator_args)
    tokens: list[str] = []
    idx = 0
    length = len(verilator_args)
    while idx < length:
        while idx < length and verilator_args[idx].isspace():
            idx += 1
        if idx >= length:
            break
        match = _VERILOG_PARAM_LITERAL_RE.match(verilator_args, idx)
        if match is not None:
            tokens.append(match.group(0))
            idx = match.end()
            continue
        buf: list[str] = []
        while idx < length and not verilator_args[idx].isspace():
            ch = verilator_args[idx]
            if ch == "'":
                end = verilator_args.find("'", idx + 1)
                if end == -1:
                    raise ValueError("No closing quotation")
                buf.append(verilator_args[idx + 1 : end])
                idx = end + 1
            elif ch == '"':
                idx += 1
                while idx < length and verilator_args[idx] != '"':
                    if (
                        verilator_args[idx] == "\\"
                        and idx + 1 < length
                        and verilator_args[idx + 1] in ('"', "\\", "$", "`", "\n")
                    ):
                        idx += 1
                    buf.append(verilator_args[idx])
                    idx += 1
                if idx >= length:
                    raise ValueError("No closing quotation")
                idx += 1
            elif ch == "\\":
                if idx + 1 >= length:
                    raise ValueError("No escaped character")
                buf.append(verilator_args[idx + 1])
                idx += 2
            else:
                buf.append(ch)
                idx += 1
        tokens.append("".join(buf))
    return tokens


def parse_verilator_switches(
    env: Mapping[str, str], verilator_args: str | Iterable[str] = ""
) -> dict[str, str]:
    """Parse and validate explicit Zvvm switch definitions across env and Verilator args.

    Tokenizes string arguments using POSIX shell quoting rules (matching Make's
    shell invocation of Verilator) and returns a mapping containing only
    switches explicitly named in ``env`` or ``verilator_args``
    (``-D<NAME>=<0|1>`` or ``+define+...+<NAME>=<0|1>``). Raises ValueError on
    malformed quoting, ``-U<NAME>`` / ``-U <NAME>`` undefines, separated
    ``-D <NAME>...`` spellings, bare defines, non-binary values, or conflicting
    definitions.
    """
    tokens = tokenize_verilator_args(verilator_args)
    switch_set = frozenset(SWITCHES)
    seen: dict[str, list[str]] = {
        name: ([env[name]] if name in env else []) for name in SWITCHES
    }
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "-U":
            nxt = tokens[idx + 1] if idx + 1 < len(tokens) else ""
            undef_name = nxt.partition("=")[0]
            if undef_name in switch_set:
                raise ValueError(
                    f"{undef_name} cannot be undefined in Verilator arguments (-U {nxt})"
                )
            idx += 2
        elif tok.startswith("-U"):
            undef_name = tok[2:].partition("=")[0]
            if undef_name in switch_set:
                raise ValueError(
                    f"{undef_name} cannot be undefined in Verilator arguments ({tok})"
                )
            idx += 1
        elif tok == "-D":
            nxt = tokens[idx + 1] if idx + 1 < len(tokens) else ""
            key = nxt.partition("=")[0]
            if key in switch_set:
                raise ValueError(
                    f"{key} requires attached Verilator syntax "
                    f"(-D{key}=0 or -D{key}=1), not separated '-D {nxt}'"
                )
            idx += 2
        elif tok.startswith("-D"):
            key, sep, value = tok[2:].partition("=")
            if key in switch_set:
                seen[key].append(value if sep else "")
            idx += 1
        elif tok.startswith("+define+"):
            for define in tok[8:].split("+"):
                key, sep, value = define.partition("=")
                if key in switch_set:
                    seen[key].append(value if sep else "")
            idx += 1
        else:
            idx += 1

    resolved: dict[str, str] = {}
    for name in SWITCHES:
        values = seen[name]
        if values:
            if len(set(values)) != 1 or values[0] not in ("0", "1"):
                raise ValueError(
                    f"{name} requires one consistent explicit 0 or 1, got {values}"
                )
            resolved[name] = values[0]
    return resolved


def sync_cflags(
    profile: "Profile", cflags: str | None, *, emit: bool = False
) -> str | None:
    """Validate explicit Zvvm C defines against ``profile`` and optionally append active flags.

    Rejects malformed quoting, bare ``-D<SWITCH>``, ``-U<SWITCH>``, non-binary
    values, conflicting duplicates, and any C macro setting that disagrees with
    ``profile``. When ``emit`` is True, appends ``-D<SWITCH>=1`` for every
    active switch (and ``FROST_VECTOR_ZVVM_STATE=1`` whenever
    ``profile.has_state`` is True) if not already present, preserving unrelated
    caller flags and shell quoting verbatim.
    """
    expected = {
        "FROST_VECTOR_ZVVM_STATE": "1" if profile.has_state else "0",
        "FROST_VECTOR_ZVVM_TILE": "1" if profile.tile else "0",
        "FROST_VECTOR_ZVVM_INT": "1" if profile.integer else "0",
        "FROST_VECTOR_ZVVM_BF16": "1" if profile.bf16 else "0",
    }
    tokens = shlex.split(cflags, posix=True) if cflags else []
    seen: dict[str, list[str]] = {name: [] for name in SWITCHES}
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "-D":
            definition = tokens[idx + 1] if idx + 1 < len(tokens) else ""
            idx += 2
            key, sep, value = definition.partition("=")
            if key in seen:
                seen[key].append(value if sep else "")
        elif tok.startswith("-D"):
            key, sep, value = tok[2:].partition("=")
            idx += 1
            if key in seen:
                seen[key].append(value if sep else "")
        elif tok == "-U":
            name = tokens[idx + 1] if idx + 1 < len(tokens) else ""
            idx += 2
            if name in seen:
                raise ValueError(
                    f"{name} cannot be undefined in EXTRA_CFLAGS (-U{name})"
                )
        elif tok.startswith("-U") and tok[2:] in seen:
            raise ValueError(f"{tok[2:]} cannot be undefined in EXTRA_CFLAGS ({tok})")
        else:
            idx += 1

    for name, values in seen.items():
        if not values:
            continue
        if len(set(values)) != 1 or values[0] not in ("0", "1"):
            raise ValueError(
                f"{name} in EXTRA_CFLAGS requires one consistent explicit 0 or 1, got {values}"
            )
        if values[0] != expected[name]:
            raise ValueError(
                f"{name}={values[0]} in EXTRA_CFLAGS conflicts with effective RTL "
                f"setting {name}={expected[name]}"
            )

    if not emit:
        return cflags

    added = [
        f"-D{name}=1" for name in SWITCHES if expected[name] == "1" and not seen[name]
    ]
    if not added:
        return cflags
    suffix = " ".join(added)
    if not cflags or not cflags.strip():
        return suffix
    return f"{cflags} {suffix}"


def base_vtype_illegal(low8: int) -> bool:
    """Check ELEN=64 base vtype[7:0] legality (SEW <= 64, valid LMUL)."""
    sew = (low8 >> 3) & 7
    lmul = low8 & 7
    if sew > 3 or lmul == 4:
        return True
    return lmul > 4 and (8 << sew) > (64 >> (8 - lmul))


@dataclass(frozen=True)
class Profile:
    """Zvvm 0.9.0 build settings and expected vtype formatting."""

    state: bool = False
    tile: bool = False
    integer: bool = False
    bf16: bool = False
    vector: bool = True
    vlen: int = 256
    landed_mask: int = LANDED_MASK

    def __post_init__(self) -> None:
        """Reject unsupported VLEN, missing VECTOR, or unimplemented datapaths."""
        if self.vlen not in (128, 256, 512):
            raise ValueError(f"VLEN must be 128, 256 or 512, got {self.vlen}")
        if not 0 <= self.landed_mask <= 0b111:
            raise ValueError(f"landed_mask must be in 0..7, got {self.landed_mask}")
        if self.has_state and not self.vector:
            raise ValueError("FROST_VECTOR_ZVVM_* requires VECTOR=1")
        if self.has_state and self.vlen not in (128, 256):
            raise ValueError("FROST_VECTOR_ZVVM_* requires VLEN 128 or 256")
        if self.tile and not (self.landed_mask & 1):
            raise ValueError(
                "FROST_VECTOR_ZVVM_TILE=1 requires the tile load/store datapath"
            )
        if self.integer and not (self.landed_mask & 2):
            raise ValueError(
                "FROST_VECTOR_ZVVM_INT=1 requires the integer matrix multiply datapath"
            )
        if self.bf16 and not (self.landed_mask & 4):
            raise ValueError(
                "FROST_VECTOR_ZVVM_BF16=1 requires the BF16 matrix multiply datapath"
            )

    @property
    def has_state(self) -> bool:
        """Return True when the common Zvvm vtype fields are present."""
        return self.state or self.tile or self.integer or self.bf16

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str],
        vector: bool = True,
        vlen: int = 256,
        landed_mask: int = LANDED_MASK,
    ) -> "Profile":
        """Parse the four numeric Zvvm switches with default 0."""
        bits = [env.get(name, "0") for name in SWITCHES]
        if any(bit not in ("0", "1") for bit in bits):
            raise ValueError("Zvvm switches must be 0 or 1")
        return cls(
            state=bits[0] == "1",
            tile=bits[1] == "1",
            integer=bits[2] == "1",
            bf16=bits[3] == "1",
            vector=vector,
            vlen=vlen,
            landed_mask=landed_mask,
        )

    @classmethod
    def from_runner(
        cls,
        env: Mapping[str, str],
        verilator_args: str | Iterable[str] = "",
        *,
        vector: bool = True,
        vlen: int = 256,
        landed_mask: int = LANDED_MASK,
    ) -> "Profile":
        """Resolve Zvvm switches across env and Verilator -D/+define+ arguments."""
        explicit = parse_verilator_switches(env, verilator_args)
        return cls.from_env(
            explicit,
            vector=vector,
            vlen=vlen,
            landed_mask=landed_mask,
        )

    @property
    def defines(self) -> tuple[str, ...]:
        """Emit numeric macro definitions for RTL and firmware builds."""
        values = (self.state, self.tile, self.integer, self.bf16)
        return tuple(
            f"{name}={int(value)}" for name, value in zip(SWITCHES, values, strict=True)
        )

    @property
    def enabled(self) -> tuple[str, ...]:
        """List extension names enabled for verification in this profile."""
        names: list[str] = []
        if self.tile:
            names.extend(("zvvmtls", "zvvmttls"))
        if self.integer:
            names.extend(("zvvi16i32mm", "zvvi8i32mm", "zvvi4i32mm"))
        if self.bf16:
            names.append("zvvbf16fp32mm")
        return tuple(names)

    @property
    def decoded_forms(self) -> frozenset[str]:
        """List instruction mnemonics decoded by this profile."""
        forms: set[str] = set()
        if self.tile:
            forms |= TILE_FORMS
        if self.integer:
            forms |= INT_FORMS
        if self.bf16:
            forms |= BF16_FORMS
        return frozenset(forms)

    @property
    def published(self) -> tuple[str, ...]:
        """List extensions approved for software discovery."""
        key = (self.state, self.tile, self.integer, self.bf16)
        if key not in QUALIFIED:
            return ()
        return self.enabled

    def expected_vtype(
        self,
        low8: int,
        *,
        vill: bool = False,
        bs: int = 0,
        altfmt_a: int = 0,
        altfmt_b: int = 0,
    ) -> int:
        """Compute the architectural vtype CSR read value for this profile."""
        if vill:
            return VILL
        low = low8 & 0xFF
        if not self.has_state:
            return low
        sew = 8 << ((low >> 3) & 7)
        lam = lambda_code(sew)
        return (
            (lam << 60)
            | ((bs & 1) << 59)
            | ((altfmt_a & 1) << 58)
            | ((altfmt_b & 1) << 57)
            | low
        )

    def convert_base_vtype(
        self,
        base_vtype: int,
        *,
        bs: int = 0,
        altfmt_a: int = 0,
        altfmt_b: int = 0,
    ) -> int:
        """Convert an ordinary legal base vtype (or vill) to this profile's read value."""
        if base_vtype == VILL:
            return VILL
        if base_vtype & ~0xFF or base_vtype_illegal(base_vtype):
            raise ValueError(f"not an ordinary legal base vtype: {base_vtype:#x}")
        return self.expected_vtype(
            base_vtype, vill=False, bs=bs, altfmt_a=altfmt_a, altfmt_b=altfmt_b
        )


@dataclass(frozen=True)
class ElaborationResult:
    """Complete accept/reject verdict for a single build configuration."""

    accepted: bool
    has_zvvm_state: bool
    decoded_forms: frozenset[str]
    reason: str | None = None


def elaboration_oracle(
    *,
    vlen: int,
    vector: int,
    landed_mask: int = LANDED_MASK,
    zvvm_state: int = 0,
    zvvm_tile: int = 0,
    zvvm_int: int = 0,
    zvvm_bf16: int = 0,
    zfbfmin: int = 0,
    zvfbfmin: int = 0,
    zvfbfwma: int = 0,
    bf16_rolling: int = 0,
    zvfh: int = 1,
    dot4: int = 1,
    fp_rolling: int = 0,
    dot_fp_pair: int = 0,
) -> ElaborationResult:
    """Evaluate complete elaboration rules for base and Zvvm build options."""
    reject = lambda reason: ElaborationResult(False, False, frozenset(), reason)  # noqa: E731
    if vlen not in (128, 256, 512):
        return reject("unsupported VLEN")
    binary_switches = {
        "VECTOR": vector,
        "FROST_VECTOR_ZVVM_STATE": zvvm_state,
        "FROST_VECTOR_ZVVM_TILE": zvvm_tile,
        "FROST_VECTOR_ZVVM_INT": zvvm_int,
        "FROST_VECTOR_ZVVM_BF16": zvvm_bf16,
        "FROST_ZFBFMIN": zfbfmin,
        "FROST_VECTOR_ZVFBFMIN": zvfbfmin,
        "FROST_VECTOR_ZVFBFWMA": zvfbfwma,
        "FROST_VECTOR_BF16_ROLLING": bf16_rolling,
        "FROST_VECTOR_ZVFH": zvfh,
        "FROST_VECTOR_DOT4": dot4,
        "FROST_VEC_FP_ROLLING": fp_rolling,
        "FROST_DOT_FP_PAIR": dot_fp_pair,
    }
    for name, value in binary_switches.items():
        if type(value) is not int or value not in (0, 1):
            return reject(f"{name} must be 0 or 1")
    # Existing base rules from riscv_pkg.sv and cpu_ooo.sv.
    if zvfbfmin and not vector:
        return reject("FROST_VECTOR_ZVFBFMIN=1 requires VECTOR=1")
    if zvfbfwma and not (zfbfmin and zvfbfmin):
        return reject("FROST_VECTOR_ZVFBFWMA=1 requires Zfbfmin and Zvfbfmin")
    if bf16_rolling and not (zvfbfmin and vector and vlen == 256):
        return reject("FROST_VECTOR_BF16_ROLLING=1 requires Zvfbfmin at VLEN 256")
    if fp_rolling and not (vector and vlen == 256):
        return reject("FROST_VEC_FP_ROLLING=1 requires VECTOR=1 at VLEN 256")
    if dot_fp_pair and not (vector and vlen == 256 and dot4):
        return reject(
            "FROST_DOT_FP_PAIR=1 requires packed dots and VECTOR=1 at VLEN 256"
        )
    # Zvvm rules (independent of packed-dot and existing BF16 options).
    has_state = bool(zvvm_state or zvvm_tile or zvvm_int or zvvm_bf16)
    if has_state and not vector:
        return reject("FROST_VECTOR_ZVVM_* requires VECTOR=1")
    if has_state and vlen not in (128, 256):
        return reject("FROST_VECTOR_ZVVM_* requires VLEN 128 or 256")
    if zvvm_tile and not (landed_mask & 1):
        return reject("FROST_VECTOR_ZVVM_TILE=1 requires the tile load/store datapath")
    if zvvm_int and not (landed_mask & 2):
        return reject(
            "FROST_VECTOR_ZVVM_INT=1 requires the integer matrix multiply datapath"
        )
    if zvvm_bf16 and not (landed_mask & 4):
        return reject(
            "FROST_VECTOR_ZVVM_BF16=1 requires the BF16 matrix multiply datapath"
        )
    forms: set[str] = set()
    if zvvm_tile:
        forms |= TILE_FORMS
    if zvvm_int:
        forms |= INT_FORMS
    if zvvm_bf16:
        forms |= BF16_FORMS
    return ElaborationResult(True, has_state, frozenset(forms), None)
