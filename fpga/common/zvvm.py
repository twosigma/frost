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
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass

_VERILOG_PARAM_LITERAL_RE = re.compile(
    r"--?G[A-Za-z_][A-Za-z0-9_]*=(?:\d+)?'[sS]?[bBoOdDhH][0-9a-fA-F_]+(?=$|\s)"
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
    "zvvbf16fp32mm",
    "zvvi16i32mm",
    "zvvi4i32mm",
    "zvvi8i32mm",
    "zvvmtls",
    "zvvmttls",
)
# Implemented datapath mask matching riscv_pkg::ZvvmLanded ({bf16, int, tile}).
LANDED_MASK = 0b111

TILE_FORMS = frozenset({"vmtl.v", "vmts.v", "vmttl.v", "vmtts.v"})
INT_FORMS = frozenset({"vwmmacc.vv", "vqmmacc.vv", "v8wmmacc.vv"})
BF16_FORMS = frozenset({"vfwmmacc.vv"})
VILL = 1 << 63


# Software tests whose C expectations adapt to FROST_VECTOR_ZVVM_*. The
# simulation runner and the board loader both pass the switches to these.
ZVVM_STATE_APPS = frozenset(
    {
        "vec_vsetvl_test",
        "vec_cfg_recovery_test",
        "vec_alloc_fault_test",
        "vec_bf16_test",
        "vec_crypto_irq_test",
        "vec_csr_order_test",
        "vec_smoke",
        "vec_state_test",
        "vec_vstart_reload_test",
        "vec_vtype_handoff_test",
        "vec_mem_reserved_forms_test",
        "vec_matrix_test",
        "vec_tile_lsu_test",
        "opensbi_smoke",
    }
)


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

    Preserves unquoted based Verilog literals in -G and --G parameters, including
    the base apostrophe. Other arguments use POSIX shell quoting and reject
    unclosed quotes.
    """
    if not isinstance(verilator_args, str):
        return list(verilator_args)
    return [token for token, _, _ in verilator_argument_spans(verilator_args)]


def verilator_argument_spans(verilator_args: str) -> Iterator[tuple[str, int, int]]:
    """Yield each decoded argument with its start and end in the original text."""
    idx = 0
    length = len(verilator_args)
    while idx < length:
        while idx < length and verilator_args[idx].isspace():
            idx += 1
        if idx >= length:
            break
        start = idx
        match = _VERILOG_PARAM_LITERAL_RE.match(verilator_args, idx)
        if match is not None:
            idx = match.end()
            yield match.group(0), start, idx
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
        yield "".join(buf), start, idx


def verilator_parameter(argument: str) -> tuple[str, str]:
    """Get a named parameter and its value from an attached -G or --G option."""
    if argument.startswith("--G"):
        argument = argument[1:]
    if not argument.startswith("-G"):
        return "", ""
    name, _, value = argument[2:].partition("=")
    return name, value


def uint32_parameter(value: str) -> int:
    """Read a known unsigned 32-bit decimal or based Verilog constant."""
    value = value.strip()
    literal = re.fullmatch(r"(?:(\d+))?'([sS]?)([bBoOdDhH])([0-9a-fA-F_]+)", value)
    if literal:
        width, signed, base, digits = literal.groups()
        bits = int(width) if width else 32
        if bits < 1:
            raise ValueError("Parameter literal width must be positive")
        number = int(
            digits.replace("_", ""),
            {"b": 2, "o": 8, "d": 10, "h": 16}[base.lower()],
        )
        if number.bit_length() > bits:
            raise ValueError("Parameter literal exceeds its declared width")
        if signed and number.bit_length() == bits:
            raise ValueError("DDR model parameters must be nonnegative")
    elif re.fullmatch(r"\+?[0-9][0-9_]*", value):
        number = int(value.replace("_", ""), 10)
    else:
        number = int(value, 0)
    if not 0 <= number <= 0xFFFFFFFF:
        raise ValueError("Parameters must be unsigned 32-bit values")
    return number


def simulator_parameters(
    arguments: str | Iterable[str], *, vector: bool = False, vlen: int | None = None
) -> tuple[bool, int, bool]:
    """Use frost.sv defaults unless the test or model selects another width."""
    parameters = {} if vlen is None else {"VLEN": vlen}
    for token in tokenize_verilator_args(arguments):
        name, text = verilator_parameter(token)
        if name not in {
            "VECTOR",
            "VLEN",
            "VECTOR_ADVERTISE",
        }:
            continue
        value = uint32_parameter(text)
        if name != "VLEN" and value not in (0, 1):
            raise ValueError(f"{name} must be 0 or 1")
        if name == "VLEN" and name in parameters and parameters[name] != value:
            raise ValueError(
                f"Conflicting VLEN settings: {sorted([parameters[name], value])}"
            )
        # Profiles precede command-line overrides of VECTOR and VECTOR_ADVERTISE.
        parameters[name] = value
    return (
        bool(parameters.get("VECTOR", int(vector))),
        parameters.get("VLEN", 256),
        bool(parameters.get("VECTOR_ADVERTISE", 0)),
    )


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
    definitions. Double-dash spellings follow the same rules.
    """
    tokens = tokenize_verilator_args(verilator_args)
    switch_set = frozenset(SWITCHES)
    seen: dict[str, list[str]] = {
        name: ([env[name]] if name in env else []) for name in SWITCHES
    }
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok.startswith(("--D", "--U")):
            tok = tok[1:]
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


def check_app_profile(app: str, profile: "Profile") -> None:
    """Reject matrix firmware programs when their required datapaths are off."""
    if app == "vec_matrix_test" and not (profile.integer or profile.bf16):
        raise ValueError(
            "vec_matrix_test requires FROST_VECTOR_ZVVM_INT=1 or FROST_VECTOR_ZVVM_BF16=1"
        )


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
    """Resolved Zvvm 0.9.0 bits and expected vtype formatting.

    Use from_env or from_runner for switch defaults. The constructor takes
    concrete feature bits for a reference model or an isolated configuration.
    """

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
        """Resolve omitted datapaths for this instance. STATE alone defaults off."""
        defaults = landed_mask if vector else 0
        bits = [env.get(SWITCHES[0], "0")]
        bits.extend(
            env.get(name, str((defaults >> index) & 1))
            for name, index, _ in DATAPATH_SWITCHES
        )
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

    def for_opensbi(self, advertise: bool) -> "Profile":
        """Build the scalar smoke payload and DT when misa.V is hidden."""
        if not self.vector or not advertise:
            return Profile.from_env({}, vector=False)
        if self.vlen != 256:
            raise ValueError("The X3 OpenSBI vector smoke image requires VLEN 256")
        return self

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
        """Publish exactly the groups implemented by this configuration."""
        return tuple(name for name in EXTENSIONS if name in self.enabled)

    @property
    def mask(self) -> int:
        """Report the datapath mask in RTL order, with tile at bit zero."""
        return int(self.tile) | (int(self.integer) << 1) | (int(self.bf16) << 2)

    def advertised(self, policy: bool | None) -> tuple[str, ...]:
        """Select automatic, forced or suppressed device-tree discovery."""
        if policy and self.mask != LANDED_MASK:
            raise ValueError("--zvvm requires all three matrix datapaths")
        return () if policy is False else self.published

    def check_isa(
        self,
        properties: Mapping[str, set[str]],
        source: str,
        policy: bool | None = None,
    ) -> None:
        """Reject unsupported claims and disagreement between hart ISA properties."""
        try:
            allowed = set(self.advertised(policy))
        except ValueError as exc:
            raise ValueError(f"{source}: {exc}") from exc
        previous = None
        for label, tokens in properties.items():
            names = tokens.intersection(EXTENSIONS)
            if policy is not None and names != allowed:
                flag = "--zvvm" if policy else "--no-zvvm"
                raise ValueError(f"{source}: DTB {label} does not match {flag}")
            if names - allowed:
                raise ValueError(
                    f"{source}: DTB {label} advertises disabled Zvvm extensions "
                    + ", ".join(sorted(names - allowed))
                )
            if previous is not None and previous != names:
                raise ValueError(
                    f"{source}: DTB ISA properties disagree on Zvvm extensions"
                )
            previous = names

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
    zvvm_tile: int | None = None,
    zvvm_int: int | None = None,
    zvvm_bf16: int | None = None,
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
    if not 0 <= landed_mask <= 7:
        return reject("landed_mask must be in 0..7")
    defaults = landed_mask if vector else 0
    if zvvm_tile is None:
        zvvm_tile = defaults & 1
    if zvvm_int is None:
        zvvm_int = (defaults >> 1) & 1
    if zvvm_bf16 is None:
        zvvm_bf16 = (defaults >> 2) & 1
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
    if vector and zvfbfwma and not (zfbfmin and zvfbfmin):
        return reject("FROST_VECTOR_ZVFBFWMA=1 requires Zfbfmin and Zvfbfmin")
    if bf16_rolling and not (zvfbfmin and vector and vlen in (256, 512)):
        return reject(
            "FROST_VECTOR_BF16_ROLLING=1 requires Zvfbfmin at VLEN 256 or 512"
        )
    if fp_rolling and not (vector and vlen in (256, 512)):
        return reject("FROST_VEC_FP_ROLLING=1 requires VECTOR=1 at VLEN 256 or 512")
    if dot_fp_pair and not (vector and vlen in (256, 512) and dot4):
        return reject(
            "FROST_DOT_FP_PAIR=1 requires packed dots and VECTOR=1 at VLEN 256 or 512"
        )
    # Zvvm rules (independent of packed-dot and existing BF16 options).
    has_state = bool(zvvm_state or zvvm_tile or zvvm_int or zvvm_bf16)
    if has_state and not vector:
        return reject("FROST_VECTOR_ZVVM_* requires VECTOR=1")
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


def publication_policy(
    env: Mapping[str, str], requested: bool | None = None
) -> bool | None:
    """Resolve the Make and command-line forms of the discovery policy."""
    if "FROST_LINUX_ZVVM" not in env:
        return requested
    value = env["FROST_LINUX_ZVVM"]
    if value not in ("0", "1"):
        raise ValueError("FROST_LINUX_ZVVM must be 0 or 1")
    enabled = value == "1"
    if requested is not None and enabled != requested:
        raise ValueError("Conflicting Zvvm option and FROST_LINUX_ZVVM")
    return enabled


def recorded_switches(record: Mapping[str, object]) -> dict[str, str]:
    """Read all four hardware switches together. Older images may omit the set."""
    switches = record.get("fp_switches", {})
    if not isinstance(switches, Mapping):
        raise ValueError("Invalid fp_switches in image metadata")
    if not any(key in switches for key in SWITCHES):
        return {}
    if any(
        type(switches.get(key)) is not int or switches[key] not in (0, 1)
        for key in SWITCHES
    ):
        raise ValueError("Expected four integer Zvvm switches in image metadata")
    result = {key: str(switches[key]) for key in SWITCHES}
    vector = bool(record["vector"])
    Profile.from_env(result, vector, int(str(record["vlen"])) if vector else 256)
    return result


def native_defines(env: Mapping[str, str]) -> list[str]:
    """Pass explicit environment settings to Verilator exactly once."""
    args = env.get("FROST_VERILATOR_EXTRA_ARGS", "")
    combined = parse_verilator_switches(env, args)
    supplied = parse_verilator_switches({}, args)
    return [f"-D{k}={v}" for k, v in combined.items() if k not in supplied]


def native_firmware(app: str, env: dict[str, str]) -> bool:
    """Match stage-app to the native model and return its advertised misa.V."""
    args = env.get("FROST_VERILATOR_EXTRA_ARGS", "")
    vector, vlen, advertise = simulator_parameters(args)
    profile = Profile.from_runner(env, args, vector=vector, vlen=vlen)
    check_app_profile(app, profile)
    if app == "opensbi_smoke":
        profile = profile.for_opensbi(advertise)
    flags = sync_cflags(profile, env.get("EXTRA_CFLAGS"), emit=app in ZVVM_STATE_APPS)
    if vector and app in ZVVM_STATE_APPS:
        flags = f"{flags or ''} -UVEC_VLEN -DVEC_VLEN={vlen}".strip()
    if flags is not None:
        env["EXTRA_CFLAGS"] = flags
    if app in {"opensbi_smoke", "linux_boot"}:
        for definition in profile.defines:
            name, value = definition.split("=")
            env[name] = value
    return vector and advertise


if __name__ == "__main__":
    import argparse
    import os

    parser = argparse.ArgumentParser(description="Resolve the matrix configuration")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--state", nargs=2, metavar=("VECTOR", "VLEN"))
    action.add_argument("--native-defines", action="store_true")
    args = parser.parse_args()
    try:
        if args.native_defines:
            print(*native_defines(os.environ))
        else:
            enabled, width = args.state
            if enabled not in ("0", "1"):
                parser.error("VECTOR must be 0 or 1")
            print(
                int(Profile.from_env(os.environ, enabled == "1", int(width)).has_state)
            )
    except ValueError as error:
        parser.error(str(error))
