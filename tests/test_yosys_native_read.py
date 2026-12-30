#!/usr/bin/env python3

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

"""Read selected RTL eagerly with the project image's native Yosys frontend."""

from importlib import import_module
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
RTL = Path("hw/rtl")
CPU = RTL / "cpu_and_mem/cpu"
VECTOR = CPU / "vector"
_IDENT = r"[A-Za-z_]\w*"
_TYPEDEF = re.compile(
    rf"\btypedef\s+(?P<body>(?:[^{{}};]|\{{(?:[^{{}}]|\{{[^{{}}]*\}})*\}})*?)"
    rf"\s+(?P<name>{_IDENT})\s*;"
)
_PACKAGE = re.compile(rf"\bpackage\s+({_IDENT})\s*;(.*?)\bendpackage\b", re.S)
_ATOM = rf"(?:{_IDENT}(?:::{_IDENT})*|\d[\d_]*)"
_PAREN_EXPR = rf"(?:\${_IDENT})?\((?:[^()]|\([^()]*\))*\)"
_OPERATED_CAST = re.compile(
    rf"(?P<operator>~[&|^]|\^~|[~!\-&|^])\s*(?P<size>{_ATOM}|{_PAREN_EXPR})\s*'\s*\("
)
_OPERAND_START = re.compile(r"(?:\A|[=(:,?&|^+*/%{\[<>!-]|\breturn)\s*\Z")
_INDEX = r"\[(?:[^\[\]]|\[[^\[\]]*\])*\]"
_FUNCTION_NAME = re.compile(
    rf"(?:{_INDEX}|\{{[^}}]*\}}|[^\[{{(;])*?"
    r"(?<![\w$])(?P<name>[A-Za-z_][\w$]*)\s*(?=[(;])"
)
_BUILTIN_TYPES = frozenset(
    "bit logic reg byte shortint int longint integer time signed unsigned "
    "real shortreal realtime string".split()
)


def test_native_yosys_reads_default_modules(tmp_path: Path) -> None:
    """Read the executors, their direct units and selected SoC modules."""
    sources = (
        CPU / "riscv_pkg.sv",
        VECTOR / "vec_pkg.sv",
        VECTOR / "vec_int_exec.sv",
        VECTOR / "vec_crypto_exec.sv",
        VECTOR / "vec_mul_lane.sv",
        VECTOR / "vec_mask_unit.sv",
        VECTOR / "vec_red_unit.sv",
        VECTOR / "vec_fixed_lane.sv",
        VECTOR / "vec_div_lane.sv",
        VECTOR / "vec_aes_group.sv",
        VECTOR / "vec_sha2_group.sv",
        VECTOR / "vec_ghash_shared.sv",
        # These modules also fall outside the default platform hierarchy.
        CPU / "misaligned/ma_pkg.sv",
        RTL / "lib/cache/cache_perf_pkg.sv",
        RTL / "lib/cdc/cdc_reset_hold.sv",
        RTL / "ddr_axi_isolation.sv",
        RTL / "lib/cache/coherence_read_owners.sv",
        RTL / "lib/cache/coherence_c_payload.sv",
        RTL / "peripherals/uart_rx.sv",
        RTL / "peripherals/uart_tx.sv",
        CPU / "if_stage/c_extension/rvc_decompressor.sv",
        CPU / "misaligned/ma_engine.sv",
        CPU / "cpu_ooo/perf/perf_counter_aggregator.sv",
    )
    command = "read_verilog -sv -DSYNTHESIS " + " ".join(map(str, sources))
    log_path = tmp_path / "read_verilog.log"
    with log_path.open("w") as log:
        result = subprocess.run(
            ["yosys", "-Q", "-q", "-p", command],
            cwd=ROOT,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=60,
            check=False,
        )
    assert result.returncode == 0, log_path.read_text()


def _strip(text: str) -> str:
    return re.sub(r'//[^\n]*|/\*.*?\*/|"(?:[^"\\]|\\.)*"', " ", text, flags=re.S)


def _package_types(sources: list[str]) -> dict[str, set[str]]:
    return {
        package: {item["name"] for item in _TYPEDEF.finditer(body)}
        for text in sources
        for package, body in _PACKAGE.findall(_strip(text))
    }


def _unary_operator(text: str, match: re.Match[str]) -> bool:
    operator = match["operator"]
    start = match.start()
    if operator in ("&", "|") and start and text[start - 1] == operator:
        return False  # The second character of && or ||.
    return operator in ("~", "!", "~&", "~|") or bool(
        _OPERAND_START.search(text[:start])
    )


def _unary_size_casts(
    text: str, package_types: dict[str, set[str]] | None = None
) -> list[str]:
    """Find unary operators before a width, leaving type conversions alone."""
    text = _strip(text)
    packages = package_types or {}
    types = {item["name"] for item in _TYPEDEF.finditer(text)} | _BUILTIN_TYPES
    types.update(
        f"{package}::{name}" for package, names in packages.items() for name in names
    )
    imports = re.findall(r"\bimport\s+([^;]+);", text)
    for clause in imports:
        for item in clause.split(","):
            package, _, name = item.strip().partition("::")
            names = packages.get(package, set())
            types.update(names if name == "*" else names & {name})
    # Binary subtraction, AND, OR, XOR and XNOR use the cast as an operand.
    return [
        match["size"]
        for match in _OPERATED_CAST.finditer(text)
        if match["size"] not in types and _unary_operator(text, match)
    ]


def test_group_unary_size_casts() -> None:
    """The native reader can parse a unary operator as part of a cast width."""
    assert _unary_size_casts("x & ~Bits'(1)") == ["Bits"]
    assert _unary_size_casts("a = -N'(x); b = !8'(y);") == ["N", "8"]
    assert _unary_size_casts(
        "a = ~&(N+0)'(x); b = &$clog2(N)'(x); c = x < -cfg::N'(y); d = ~$bits(x)'(y);"
    ) == ["(N+0)", "$clog2(N)", "cfg::N", "$bits(x)"]
    assert _unary_size_casts("m & ~Bits '(1)") == ["Bits"]
    assert not _unary_size_casts(
        "x - Bits'(y) | ~(Bits'(1)); b = x && 8'(y); c = x ~^ N'(y); d = x ^~ N'(y);"
    )
    packages = _package_types(
        ["package cfg; typedef struct packed { logic valid; } entry_t; endpackage"]
    )
    assert not _unary_size_casts(
        "import cfg::*; a = ~entry_t'(x); b = ~cfg::entry_t'(x); c = ~int'(x);",
        packages,
    )
    sources = {
        path: path.read_text()
        for path in (ROOT / RTL).rglob("*.sv*")
        if path.suffix in {".sv", ".svh"}
    }
    packages = _package_types(list(sources.values()))
    for path, text in sources.items():
        # This module is converted before the native reader sees it.
        if path == ROOT / RTL / "peripherals/nic/nic_completion.sv":
            text = text.replace("~ADDR_WIDTH'(LINE_BYTES - 1)", "0", 1)
        widths = _unary_size_casts(text, packages)
        assert not widths, (path.relative_to(ROOT), widths)


def _packed_entry_arrays(text: str) -> list[str]:
    """Find packed-struct and packed-union arrays in the default source view."""
    # The native FPGA tools are loaded at runtime by the test suite.
    manifest = import_module("fpga.ooc.manifest")
    code = _strip(manifest.synthesis_view(text, ()))
    types = [
        item["name"]
        for item in _TYPEDEF.finditer(code)
        if re.match(r"(?:struct|union)\s+packed\b", item["body"])
    ]
    return [
        match[0]
        for name in types
        for match in re.finditer(
            rf"\b{name}\s+(?:\[|(?:{_IDENT}\s*,\s*)*{_IDENT}\s*\[)", code
        )
    ]


def test_native_yosys_preserves_indexed_vector_storage() -> None:
    """Guard the three vector modules that use plain packed array entries."""
    types = (
        "typedef struct packed { logic valid; } entry_t;\n"
        "typedef union packed { logic a; logic b; } choice_t;\n"
    )
    assert _packed_entry_arrays(types + "entry_t value, indexed[4];") == [
        "entry_t value, indexed["
    ]
    assert _packed_entry_arrays(types + "choice_t [3:0] packed_rows;") == ["choice_t ["]
    assert not _packed_entry_arrays(
        types + "entry_t scalar;\n`ifndef SYNTHESIS\nentry_t probe[4];\n`endif\n"
    )
    for module in ("vec_fp_exec", "vec_fp_sum", "vec_unit"):
        path = VECTOR / f"{module}.sv"
        arrays = _packed_entry_arrays((ROOT / path).read_text())
        assert not arrays, (path, arrays)


def _function_result_members(text: str) -> list[str]:
    """Find member selects on the implicit result inside a function body."""
    members = []
    for before_end in re.split(r"\bendfunction\b", _strip(text))[:-1]:
        # The last function declaration belongs to this endfunction, even
        # if the preceding region contains a prototype.
        definitions = re.split(r"\bfunction\b", before_end)
        if len(definitions) < 2:
            continue
        definition = definitions[-1]
        header = _FUNCTION_NAME.match(definition)
        if header is None:
            continue
        name = header["name"]
        body = definition[header.end() :].partition(";")[2]
        for match in re.finditer(
            rf"(?<![\w$]){re.escape(name)}(?:\s*{_INDEX})*\s*\.\s*({_IDENT})", body
        ):
            if not body[: match.start()].rstrip().endswith((".", "::")):
                members.append(f"{name}.{match[1]}")
    return members


def test_native_yosys_function_result_has_no_member_selects() -> None:
    """Reject implicit return member accesses and allow packed index selects."""
    source = """
        typedef struct packed { logic valid; } entry_t;
        function automatic entry_t pack_value(input logic valid);
            entry_t result;
            result.valid = valid;
            pack_value = result;
        endfunction
        function automatic logic [3:0] flags(input logic valid);
            flags[3:1] = '0;
            flags[0] = valid;
        endfunction
    """
    assert not _function_result_members(source)
    planted = source.replace("result.valid", "pack_value /* implicit result */ .valid")
    assert _function_result_members(planted) == ["pack_value.valid"]
    for path in (ROOT / RTL).rglob("*"):
        if path.suffix in {".sv", ".svh", ".v", ".vh"}:
            members = _function_result_members(path.read_text(encoding="utf-8"))
            assert not members, (path.relative_to(ROOT), members)
