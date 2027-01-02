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

"""Check and select the concrete non-H RVA23 development target.

The production Sail PMAs and the instruction-injection harness PMAs are
separate contracts. Known coverage limitations are always printed, and
--strict rejects them. A clean consistency check is not a conformance pass.
"""

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
from copy import deepcopy
from functools import cache
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = Path("verif/targets/rva23_non_h.json")
TEST_CONFIG = Path("verif/targets/rva23_non_h_tests.json")
# Inventory from the pinned profile source, independent of the target's claims.
PROFILE_INVENTORY = {
    "u-mandatory": "M A F D C B Zicsr Zicntr Zihpm Ziccif Ziccrse Ziccamoa Zicclsm "
    "Za64rs Zihintpause Zic64b Zicbom Zicbop Zicboz Zfhmin Zkt V Zvfhmin Zvbb Zvkt "
    "Zihintntl Zicond Zimop Zcmop Zcb Zfa Zawrs Supm",
    "s-mandatory": "Zifencei Ss1p13 Svbare Sv39 Svade Ssccptr Sstvecd Sstvala "
    "Sscounterenw Svpbmt Svinval Svnapot Sstc Sscofpmf Ssnpm Ssu64xl Sha",
    "sha-component": "H Ssstateen Shcounterenw Shvstvala Shtvala Shvstvecd Shvsatpa Shgatpa",
    "u-localized": "Zvkng Zvksg",
    "u-development": "Zabha Zacas Ziccamoc Zvbc Zama16b",
    "u-expansion": "Zfh Zbc Zicfilp Zicfiss Zvfh Zfbfmin Zvfbfmin Zvfbfwma",
    "s-expansion": "Sv48 Sv57 Zkr Svadu Sdtrig Ssstrict Svvptc Sspm",
}
# Ordered programs that run supervisor probes. They share the userspace trial
# log but are registered under system_companions, with the checker module name.
SYSTEM_PROGRAMS = {
    "parcel_publish_16_32": "rva23_publish",
    "rva23_dma_progress": "rva23_dma_progress",
    "operand_retirement": "rva23_retirement",
}
# Primary owner of each mandatory supervisor requirement. Together the rows
# partition the 16 names left after the excluded hypervisor row Sha.
S_ITEM_OWNERS = {
    "parcel_publish_16_32": "Zifencei Svpbmt",
    "rva23_dma_progress": "Sstc",
    "walk_epoch_cross": "Ss1p13 Svbare Sv39 Svade Ssccptr Sstvecd Sstvala Svinval "
    "Svnapot Ssnpm Ssu64xl",
    "operand_retirement": "Sscounterenw Sscofpmf",
}
# The nested-return and Sv39 epoch program, registered after the table above.
SYSTEM_PROGRAMS["walk_epoch_cross"] = "rva23_walk_epoch"


def load_json(path: Path) -> dict[str, Any]:
    """Read a JSON object, accepting the Sail files' full-line comments."""
    return json.loads(
        "\n".join(
            line
            for line in path.read_text().splitlines()
            if not line.lstrip().startswith("//")
        )
    )


def merge(base: dict[str, Any], overlay: dict[str, Any]) -> None:
    """Apply a Sail overlay, replacing arrays and merging objects."""
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            merge(base[key], value)
        else:
            base[key] = deepcopy(value)


def sail_config(root: Path = ROOT, *, production: bool = True) -> dict[str, Any]:
    """Compose the target's scalar, vector and optional production PMAs."""
    selection = load_json(root / TEST_CONFIG)["sail"]
    result = load_json(root / selection["base"])
    merge(result, load_json(root / selection["vector_overlay"]))
    if production:
        merge(result, load_json(root / selection["production_overlay"]))
    return result


def at_path(value: dict[str, Any], path: str) -> Any:
    """Look up a dotted configuration path, returning None if absent."""
    for key in path.split("."):
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


def sv_integer(text: str) -> int:
    """Decode an unsigned literal used in an RTL parameter or define."""
    value = int(sv_parsers(ROOT)._parse_sv_int(text))
    if value < 0:
        raise ValueError(f"not an unsigned SystemVerilog literal: {text!r}")
    return value


@cache
def sv_parsers(root: Path) -> Any:
    """Load load_software, whose SystemVerilog parameter parsers are reused here."""
    return load_module(root / "fpga/load_software/load_software.py", "rva23_loader")


def sv_value(root: Path, expression: str, defaults: dict[str, str]) -> int:
    """Resolve a literal, or a chain of parameter names that ends in one."""
    followed: set[str] = set()
    while expression in defaults:
        if expression in followed:
            raise ValueError(f"parameter defaults form a cycle at {expression!r}")
        followed.add(expression)
        expression = defaults[expression]
    unresolved = f"cannot resolve {expression!r} to a number"
    # A name without a header default stays unresolved, even one such as _256.
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", expression):
        raise ValueError(unresolved)
    try:
        return int(sv_parsers(root)._parse_sv_int(expression))
    except ValueError:
        raise ValueError(unresolved) from None


def wrapper_value(source: str, parameter: str, root: Path = ROOT) -> int | None:
    """Return the number a board top passes its subsystem as ``.parameter(...)``.

    None means the ``xilinx_frost_subsystem`` instance does not bind the
    parameter. A binding must be a literal, or the name of a parameter in the
    top's header whose default resolves to one; anything else raises ValueError.
    Comments are ignored.
    """
    parsers = sv_parsers(root)
    text = parsers._strip_sv_comments(source)
    instances = list(re.finditer(r"\bxilinx_frost_subsystem\s*#\s*\(", text))
    if len(instances) != 1:
        raise ValueError(
            f"expected one xilinx_frost_subsystem instance, found {len(instances)}"
        )
    block, _ = parsers._extract_balanced_parens(text, instances[0].end() - 1)
    bindings = parsers._parse_sv_named_params(block)
    if parameter not in bindings:
        return None
    modules = re.findall(r"\bmodule\s+(\w+)\s*#", text[: instances[0].start()])
    defaults = (
        parsers._parse_sv_module_param_defaults(text, modules[-1]) if modules else {}
    )
    return sv_value(root, bindings[parameter], defaults)


def subsystem_default(root: Path, parameter: str) -> int | None:
    """Return the value a board top gets for a parameter it does not bind."""
    parsers = sv_parsers(root)
    text = (root / "boards/xilinx_frost_subsystem.sv").read_text()
    defaults = parsers._parse_sv_module_param_defaults(
        parsers._strip_sv_comments(text), "xilinx_frost_subsystem"
    )
    if parameter not in defaults:
        return None
    return sv_value(root, defaults[parameter], defaults)


def load_module(path: Path, name: str) -> Any:
    """Load a repository configuration without invoking its command line."""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ValueError(f"Cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    # dataclass reads a string annotation through sys.modules[cls.__module__],
    # so the module is registered while its body runs.
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(name, None)
    return module


def csr_existence_addresses(root: Path = ROOT) -> set[int]:
    """Read the unconditional CSR existence map, resolving package constants."""

    def uncomment(text: str) -> str:
        return re.sub(r"/\*.*?\*/|//[^\n]*", "", text, flags=re.DOTALL)

    package = uncomment((root / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv").read_text())
    source = uncomment(
        (
            root / "hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/reorder_buffer.sv"
        ).read_text()
    )
    function = re.search(
        r"function\s+automatic\s+logic\s+csr_addr_exists\b(.*?)endfunction",
        source,
        re.DOTALL,
    )
    labels = re.search(
        r"case\s*\(addr\)(.*?)csr_addr_exists\s*=\s*1'b1",
        function[1] if function else "",
        re.DOTALL,
    )
    if labels is None:
        raise ValueError("Cannot read the CSR existence map")
    constants = dict(
        re.findall(r"\b(Csr\w+)\s*=\s*(\d+'[bdh][0-9a-fA-F_]+)\s*;", package)
    )
    names = re.findall(r"riscv_pkg::(Csr\w+)", labels[1])
    if any(name not in constants for name in names):
        raise ValueError("Cannot resolve a CSR existence map constant")
    literals = re.findall(r"\b12'[bdh][0-9a-fA-F_]+", labels[1])
    return {sv_integer(value) for value in literals + [constants[n] for n in names]}


def simulator_args(manifest: dict[str, Any]) -> list[str]:
    """Select the architectural parameters for either development runner."""
    simulation = load_json(ROOT / TEST_CONFIG)["simulator"]
    return [
        *(f"-G{k}={v}" for k, v in manifest["build"]["parameters"].items()),
        *(f"-D{k}={v}" for k, v in manifest["build"]["defines"].items()),
        *(f"-G{k}={v}" for k, v in simulation["backing_parameters"].items()),
        *(f"-D{name}" for name in simulation["backing_defines"]),
    ]


def check(root: Path = ROOT) -> list[str]:
    """Return every configuration disagreement; known coverage gaps are separate."""
    errors: list[str] = []

    def equal(label: str, actual: Any, expected: Any) -> None:
        if actual != expected:
            errors.append(f"{label}: found {actual!r}; expected {expected!r}")

    manifest = load_json(root / MANIFEST)
    selection = load_json(root / TEST_CONFIG)
    equal("manifest schema", manifest["schema_version"], 1)
    equal("test target", selection["target"], manifest["id"])
    equal("test schema", selection["schema_version"], 1)
    equal(
        "harness PMA exceptions",
        selection["sail"]["harness_disabled_profile_flags"],
        ["Ziccamoa", "Ziccrse", "Ssccptr"],
    )
    equal(
        "tracked qualification gaps",
        sorted(g["id"] for g in manifest["limitations"]),
        sorted(
            [
                "hypervisor-state",
                "harness-pma",
                "bram-copies",
                "pbmt-overrides",
                "cbo-zero-record",
                "store-fault-progress",
                "fetch-straddle-tval",
                "wrs-tw",
                "events-and-latency",
                "act-coverage",
                "legal-nondeterminism",
            ]
        ),
    )
    for field in ("parameters", "defines"):
        equal(
            f"simulator {field}",
            selection["simulator"][field],
            manifest["build"][field],
        )
    equal(
        "simulator DDR backing",
        selection["simulator"]["backing_parameters"],
        {"DDR_MODEL_BYTES": manifest["memory"]["cached_ddr"]["size"]},
    )
    equal(
        "simulator sparse address keys",
        selection["simulator"]["backing_defines"],
        ["FROST_WIDE_DDR_TEST"],
    )
    companion = selection["userspace_companions"]["rva23_u_exec"]
    equal(
        "userspace inventory",
        sorted(companion["requirements"]),
        sorted(["RV64I", *PROFILE_INVENTORY["u-mandatory"].split()]),
    )
    equal("userspace tiers", companion["memory_configs"], ["bram", "ddr"])
    equal("userspace backing", companion["selection"]["backing_bytes"], 1 << 26)
    equal(
        "userspace routes",
        companion["routes"],
        [f"T{i}" for i in (1, 2, 3, 4, 5, 6, 8, 9, 10)],
    )
    for key in ("source", "assembly", "checker"):
        if not (root / companion[key]).is_file():
            errors.append(f"missing userspace {key}")
    from cocotb_tests.rva23_plan import PLANS, selection as user_selection

    users = selection["userspace_companions"]
    systems = selection["system_companions"]
    equal("system programs", sorted(systems), sorted(SYSTEM_PROGRAMS))
    equal(
        "ordered system programs",
        sorted(name for name in PLANS if name in SYSTEM_PROGRAMS),
        sorted(SYSTEM_PROGRAMS),
    )
    equal(
        "userspace programs",
        sorted(users),
        sorted(["rva23_u_exec", *(n for n in PLANS if n not in SYSTEM_PROGRAMS)]),
    )
    for name, (_, routes, requirements, *_) in PLANS.items():
        system = name in SYSTEM_PROGRAMS
        user = (systems if system else users).get(name, {})
        stem = SYSTEM_PROGRAMS.get(name, name)
        equal(f"{name} routes", user.get("routes"), ["T" + i for i in routes])
        equal(f"{name} requirements", user.get("requirements"), requirements.split())
        equal(f"{name} tiers", user.get("memory_configs"), ["bram", "ddr"])
        equal(f"{name} inputs", user.get("selection"), user_selection(name))
        for key, path in (
            ("source", f"sw/apps/{name}/main.c"),
            ("assembly", f"sw/apps/{name}/probes.S"),
            ("checker", f"verif/cocotb_tests/{stem}.py"),
            *((("fast_test", f"tests/test_{stem}.py"),) if system else ()),
        ):
            if user.get(key) != path or not (root / path).is_file():
                errors.append(f"{name} missing {key}")
        for key in ("negative_controls", "expected_outcomes", "remaining_gaps"):
            if not user.get(key):
                errors.append(f"{name} missing {key}")
        for entry in manifest["extensions"]:
            if (
                entry["name"] in requirements.split()
                and user.get("checker") not in entry["tests"]["existing"]
            ):
                errors.append(f"{name} missing binding {entry['name']}")
    s_items = set(PROFILE_INVENTORY["s-mandatory"].split()) - {"Sha"}
    base = {"RV64I", *PROFILE_INVENTORY["u-mandatory"].split()}
    for name, system in systems.items():
        roles = system.get("roles", {})
        primary, inherited = roles.get("primary", []), roles.get("inherited", [])
        equal(f"{name} primary roles", primary, S_ITEM_OWNERS.get(name, "").split())
        if not set(primary) <= s_items:
            errors.append(f"{name} primary role outside the supervisor inventory")
        if not inherited or not set(inherited) <= base:
            errors.append(f"{name} inherited role outside the user inventory")
        equal(f"{name} role union", primary + inherited, system.get("requirements"))
        if set(roles.get("support", [])) & set(system.get("requirements", [])):
            errors.append(f"{name} support row used as a requirement")
        bound = {
            path
            for entry in manifest["extensions"]
            if entry["name"] in system.get("requirements", [])
            for path in entry["tests"]["existing"]
        }
        for key, local in system.get("local_only", {}).items():
            if (
                local.get("test") != key
                or local.get("required_cases") != [key]
                or not (root / local.get("source", "")).is_file()
                or local["source"] not in bound
            ):
                errors.append(f"{name} incomplete local-only key {key}")
        for key in (
            "negative_controls",
            "expected_outcomes",
            "remaining_gaps",
            "slices",
        ):
            if not system.get(key):
                errors.append(f"{name} missing {key}")
    bindings = users.get("rva23_u_edge", {}).get("bindings", {})
    components = {word for name in bindings for word in name.split()}
    expected_bindings = set(PROFILE_INVENTORY["u-mandatory"].split()) - {"B", "C"}
    expected_bindings.update(
        "RV64I Zba Zbb Zbs Zca Zcd Zvkb Zvbc Zvkn Zvknc Zvkng Zvksg".split()
    )
    equal(
        "userspace bindings",
        sorted(word for word in components if word[0].isupper()),
        sorted(expected_bindings),
    )
    equal(
        "vector bindings",
        sorted(name[2:] for name in bindings if name.startswith("V ")),
        ["arithmetic", "configuration", "legality", "memory", "restart"],
    )
    # riscv-tests is a separate checkout. Validate its selected cases against
    # the pinned inventory even when the ISA sources are absent.
    isa = load_json(root / "tests/architecture_manifest.json")["riscv-tests"]
    isa_sources = {
        source
        for group in isa["groups"]
        if group["outcome"] == "PASS"
        for source in group["sources"]
    }
    isa_families = {source.split("/")[0] for source in isa_sources}
    for family, binding in bindings.items():
        names = binding.get("companions", [])
        if (
            not names
            or len(names) != len(set(names))
            or not all(binding.get(k) for k in ("sites", "required"))
        ):
            errors.append(f"{family} incomplete companion binding")
        for extra in binding.get("additional", []):
            if extra.startswith("rv64"):
                if extra not in (isa_sources if "/" in extra else isa_families):
                    errors.append(f"{family} missing riscv-tests companion {extra}")
                continue
            if extra.endswith(".S"):
                folder = (
                    "verif/testrig"
                    if extra.startswith("vector_")
                    else "verif/testrig/traces"
                )
            elif extra.endswith(".py"):
                folder = "tests"
            else:
                if extra not in selection["arch_test"]["suites"]:
                    errors.append(f"{family} missing ACT group {extra}")
                continue
            if not (root / folder / extra).is_file():
                errors.append(f"{family} missing companion {extra}")
    equal("SM status", bindings.get("Zvksg", {}).get("sites"), "partial, unadvertised")
    entries = {entry["name"]: entry for entry in manifest["extensions"]}
    equal(
        "B subset tokens",
        entries.get("B", {}).get("advertisement", {}).get("isa_tokens"),
        ["zba", "zbb", "zbs"],
    )
    equal("unique extension names", len(entries), len(manifest["extensions"]))
    for category, names in PROFILE_INVENTORY.items():
        equal(
            f"profile inventory {category}",
            sorted(e["name"] for e in entries.values() if e["category"] == category),
            sorted(names.split()),
        )
    equal(
        "acceptance routes",
        sorted(manifest["routes"]),
        sorted(f"T{i}" for i in range(1, 11)),
    )
    try:
        csr_addresses = csr_existence_addresses(root)
        # RVA23S64 requires both privilege levels for Ssnpm and the
        # state-enable part of Sha. Only the S controls exist on this target.
        equal("Ssnpm senvcfg", 0x10A in csr_addresses, True)
        equal(
            "non-H henvcfg and hstateen CSRs",
            sorted(csr_addresses & {0x60A, *range(0x60C, 0x610)}),
            [],
        )
        stateen_csrs = csr_addresses & set(range(0x10C, 0x110))
        stateen_status = {0: "pending", 4: "implemented"}.get(
            len(stateen_csrs), "partial"
        )
        equal("Ssstateen status", entries["Ssstateen"]["status"], stateen_status)
        equal(
            "Ssstateen CSR advertisement",
            entries["Ssstateen"]["advertisement"]["isa_tokens"],
            ["ssstateen"] if stateen_status == "implemented" else [],
        )
        equal(
            "Ssstateen CSR model",
            entries["Ssstateen"]["sail"]["value"],
            stateen_status == "implemented",
        )
    except ValueError as error:
        errors.append(str(error))
    for name in (
        "H Sha Shcounterenw Shvstvala Shtvala Shvstvecd Shvsatpa Shgatpa"
    ).split():
        equal(f"{name} scope", entries[name]["status"], "excluded")
    production = sail_config(root)
    harness = sail_config(root, production=False)
    tokens: set[str] = set()
    for name, entry in entries.items():
        if entry["status"] not in {"implemented", "partial", "pending", "excluded"}:
            errors.append(f"{name}: invalid implementation status")
        if entry["status"] in {"pending", "excluded", "partial"}:
            equal(
                f"{name} unclaimed advertisement",
                entry["advertisement"]["isa_tokens"],
                [],
            )
        tokens.update(entry["advertisement"]["isa_tokens"])
        for parameter, value in entry["enable"]["parameters"].items():
            equal(
                f"{name} enable {parameter}",
                manifest["build"]["parameters"].get(parameter),
                value,
            )
        if not entry["enable"]["condition"] or not entry["tests"]["gap"]:
            errors.append(f"{name}: missing configuration or coverage explanation")
        for source in entry["enable"]["sources"] + entry["tests"]["existing"]:
            if not (root / source).is_file():
                errors.append(f"{name}: missing evidence {source}")
        if entry["status"] == "implemented" and not entry["tests"]["existing"]:
            errors.append(f"{name}: implemented without existing test evidence")
        if (
            not entry["tests"]["routes"]
            or not set(entry["tests"]["routes"]) <= manifest["routes"].keys()
        ):
            errors.append(f"{name}: missing or unknown acceptance route")
        if "path" in entry["sail"]:
            equal(
                f"Sail {name}",
                at_path(production, entry["sail"]["path"]),
                entry["sail"]["value"],
            )

    build = manifest["build"]
    for field, expected in {
        "xlen": 64,
        "elen": 64,
        "endianness": "little",
        "harts": 1,
        "satp_modes": [0, 8],
        "pmlen": [0, 7, 16],
    }.items():
        equal(f"target {field}", build[field], expected)
    source = (root / build["source"]).read_text()
    for parameter, value in build["parameters"].items():
        try:
            actual = wrapper_value(source, parameter, root)
            if actual is None and parameter == "ENABLE_CACHED_TIER":
                actual = subsystem_default(root, parameter)
        except ValueError as error:
            errors.append(f"default X3 {parameter}: {error}")
            continue
        equal(f"default X3 {parameter}", actual, value)
    package = (root / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv").read_text()
    address_map = (root / "fpga/build/x3_ddr_bd.tcl").read_text()
    aperture = re.search(
        r"-range\s+(0x[0-9A-Fa-f]+)[\s\\]+-target_address_space\s+\[get_bd_addr_spaces\s+S00_AXI\]",
        address_map,
    )
    equal(
        "X3 DDR address map",
        int(aperture[1], 16) if aperture else None,
        manifest["memory"]["cached_ddr"]["size"],
    )
    for key, value in build["defines"].items():
        match = re.search(rf"`define\s+{key}\s+(\d+)", package)
        equal(f"default {key}", int(match[1]) if match else None, value)
    memory = manifest["memory"]
    map_defines = {
        "FROST_PMA_CACHED_BASE": memory["cached_ddr"]["base"],
        "FROST_PMA_UNCACHED_BASE": 0,
        "FROST_PMA_UNCACHED_BYTES": memory["bram"]["data_bytes"],
        "FROST_PMA_UNCACHED_EXEC_BYTES": memory["bram"]["instruction_bytes"],
    }
    for index, device in enumerate(memory["devices"]):
        map_defines[f"FROST_PMA_DEVICE{index}_BASE"] = device["base"]
        map_defines[f"FROST_PMA_DEVICE{index}_BYTES"] = device["size"]
    for key, value in map_defines.items():
        match = re.search(rf"`define\s+{key}\s+(\S+)", package)
        equal(f"production map {key}", sv_integer(match[1]) if match else None, value)
    equal(
        "DDR capacity",
        memory["cached_ddr"]["size"],
        1 << build["defines"]["FROST_DDR_CAPACITY_LOG2_BYTES"],
    )
    equal(
        "PBMT alias aperture",
        memory["pbmt_alias"]["size"],
        memory["cached_ddr"]["size"],
    )
    equal(
        "PBMT alias base",
        memory["pbmt_alias"]["base"],
        memory["cached_ddr"]["base"] | memory["cached_ddr"]["size"],
    )
    for restriction in ("bare_access", "fetch", "atomics", "cbo_zero", "misaligned"):
        equal(f"PBMT alias {restriction}", memory["pbmt_alias"][restriction], False)
    equal("private BRAM coherence", memory["bram"]["coherent"], False)
    equal(
        "BRAM instruction/data copies",
        memory["bram"]["separate_instruction_data"],
        True,
    )
    equal("BRAM page tables", memory["bram"]["page_tables"], False)
    for constant, value in {
        "LowBramAddrBits": manifest["memory"]["bram"]["data_bytes"].bit_length() - 1,
        "LowBramCodeAddrBits": manifest["memory"]["bram"][
            "instruction_bytes"
        ].bit_length()
        - 1,
        "CboZeroBlockBytes": build["cache_block_bytes"],
    }.items():
        match = re.search(rf"\b{constant}\s*=\s*(\d+)\s*;", package)
        equal(f"RTL {constant}", int(match[1]) if match else None, value)

    equal(
        "RTL management block size",
        bool(re.search(r"CboMgmtBlockBytes\s*=\s*CboZeroBlockBytes\s*;", package)),
        True,
    )

    dt = manifest["device_tree"]
    boot = load_module(root / dt["source"], "rva23_boot_image")
    extensions = boot.rvy_hybrid_extensions(boot.X3_ISA_EXTENSIONS)
    letters = "".join(name for name in extensions if len(name) == 1)
    isa = "_".join(["rv64" + letters, *(name for name in extensions if len(name) > 1)])
    equal("DT ISA string", isa, dt["isa"])
    equal("DT extension list", list(extensions), dt["isa_extensions"])
    equal(
        "extension advertisement inventory",
        sorted(tokens),
        sorted(dt["isa_extensions"]),
    )
    equal(
        "DT DDR bytes below the tag table",
        dt["memory_size"],
        boot.ddr_data_bytes(memory["cached_ddr"]["size"]),
    )
    dts = boot.gen_dts(
        clk_hz=1,
        initrd_range=None,
        bootargs="",
        model="FROST",
        mem_size=dt["memory_size"],
        rvy_hybrid=True,
    )
    off_dts = boot.gen_dts(
        clk_hz=1,
        initrd_range=None,
        bootargs="",
        model="FROST",
        mem_size=memory["cached_ddr"]["size"],
        rvy_hybrid=False,
    )
    equal(
        "off DT ISA",
        re.findall(r'riscv,isa = "([^"]+)"', off_dts),
        [boot.X3_ISA_STRING],
    )
    equal("generated DT ISA", re.findall(r'riscv,isa = "([^"]+)"', dts), [dt["isa"]])
    equal(
        "generated DT MMU", re.findall(r'mmu-type = "([^"]+)"', dts), [dt["mmu_type"]]
    )
    for property_name, value in (
        ("cbom", boot.CBOM_BLOCK_BYTES),
        ("cboz", boot.CBOZ_BLOCK_BYTES),
        ("cbop", boot.CBOP_BLOCK_BYTES),
    ):
        equal(f"DT {property_name} bytes", value, build["cache_block_bytes"])
    equal(
        "Sail VLEN",
        1 << production["extensions"]["V"]["vlen_exp"],
        build["parameters"]["VLEN"],
    )
    harness_base = root / selection["sail"]["base"]
    harness_configs = {"scalar": load_json(harness_base)}
    for overlay in ("vlen128", "vlen256", "vlen512", "wfi"):
        config = deepcopy(harness_configs["scalar"])
        merge(config, load_json(harness_base.with_name(f"sail_frost_{overlay}.json")))
        harness_configs[overlay] = config
    for label, config in {"production": production, **harness_configs}.items():
        equal(f"Sail {label} XLEN", at_path(config, "base.xlen"), build["xlen"])
        equal(
            f"Sail {label} ELEN",
            at_path(config, "extensions.V.elen_exp"),
            build["elen"].bit_length() - 1,
        )
        equal(
            f"Sail {label} privileged version",
            at_path(config, "base.privileged_isa_version"),
            "Privileged_ISA_1_13",
        )
    equal(
        "Sail block size",
        1 << production["platform"]["cache_block_size_exp"],
        build["cache_block_bytes"],
    )
    equal(
        "Sail reservation",
        1 << production["platform"]["reservation"]["reservation_set_size_exp"],
        build["reservation_bytes"],
    )
    for flag in selection["sail"]["harness_disabled_profile_flags"]:
        equal(
            f"production PMA {flag}", production["extensions"][flag]["supported"], True
        )
        equal(
            f"documented harness PMA {flag}",
            harness["extensions"][flag]["supported"],
            False,
        )
    for label, config in (("production", production), ("harness", harness)):
        ddr = [
            r
            for r in config["memory"]["regions"]
            if int(r["base"]["value"], 16) == manifest["memory"]["cached_ddr"]["base"]
        ]
        equal(f"{label} DDR count", len(ddr), 1)
        if len(ddr) != 1:
            continue
        equal(
            f"{label} DDR size",
            int(ddr[0]["size"]["value"], 16),
            manifest["memory"]["cached_ddr"]["size"],
        )
        attrs = ddr[0]["attributes"]
        for kind, field in (
            ("load_store", "scalar_misaligned"),
            ("vector", "vector_misaligned"),
            ("amo", "misaligned_amo"),
            ("lrsc", "misaligned_lrsc"),
        ):
            equal(
                f"manifest DDR {field}",
                memory["cached_ddr"][field],
                attrs["misaligned_exceptions"][kind] == {"None": None},
            )
        equal(
            "manifest DDR atomicity granule",
            memory["cached_ddr"]["atomicity_granule_bytes"],
            0,
        )
        for kind in ("load_store", "vector"):
            equal(
                f"{label} DDR {kind} misalignment",
                attrs["misaligned_exceptions"][kind],
                {"None": None},
            )
        for kind in ("amo", "lrsc"):
            equal(
                f"{label} DDR {kind} alignment",
                attrs["misaligned_exceptions"][kind],
                "AlignmentException",
            )
    for region in production["memory"]["regions"]:
        attrs = region["attributes"]
        address = int(region["base"]["value"], 16)
        if (
            attrs["mem_type"] == "MainMemory"
            and attrs["cacheable"]
            and attrs["coherent"]
        ):
            equal(
                f"qualifying PMA {address:#x}",
                address,
                manifest["memory"]["cached_ddr"]["base"],
            )
            for key, value in {
                "executable": True,
                "atomic_support": "AMOArithmetic",
                "reservability": "RsrvEventual",
                "supports_pte_read": True,
                "supports_pte_write": False,
            }.items():
                equal(f"PMA {address:#x} {key}", attrs[key], value)
        else:
            bram = address < memory["bram"]["data_bytes"]
            for key, value in {
                "mem_type": "MainMemory" if bram else "IOMemory",
                "cacheable": bram,
                "coherent": not bram,
                "executable": bram and address < memory["bram"]["instruction_bytes"],
                "atomic_support": "AMOArithmetic" if bram else "AMONone",
                "reservability": "RsrvEventual" if bram else "RsrvNone",
                "supports_pte_read": False,
                "supports_pte_write": False,
                "read_idempotent": bram,
                "write_idempotent": bram,
                "supports_cbo_zero": bram,
            }.items():
                equal(f"PMA {address:#x} {key}", attrs[key], value)
            for kind in ("load_store", "vector"):
                equal(
                    f"PMA {address:#x} {kind}",
                    attrs["misaligned_exceptions"][kind],
                    {"Some": "AlignmentException"},
                )
        for key in (
            "misaligned_atomicity_granule_size_exp",
            "vector_misaligned_atomicity_granule_size_exp",
        ):
            equal(f"PMA {address:#x} {key}", attrs[key], 0)
    ranges = sorted(
        (int(r["base"]["value"], 16), int(r["size"]["value"], 16))
        for r in production["memory"]["regions"]
    )
    combined: list[tuple[int, int]] = []
    for address, size in ranges:
        if combined and combined[-1][0] + combined[-1][1] == address:
            start, previous_size = combined.pop()
            combined.append((start, previous_size + size))
        else:
            combined.append((address, size))
    equal(
        "production address ranges",
        combined,
        [
            (0, memory["bram"]["data_bytes"]),
            *((d["base"], d["size"]) for d in memory["devices"]),
            (memory["cached_ddr"]["base"], memory["cached_ddr"]["size"]),
        ],
    )
    equal(
        "production CLINT",
        production["platform"]["clint"],
        {"supported": True, **memory["clint"]},
    )

    # Import the same configuration objects that the real runners consume.
    sys.path.insert(0, str(root / "tests"))
    try:
        arch = load_module(root / "tests/test_arch_compliance.py", "rva23_arch")
        testrig = load_module(root / "tests/test_testrig.py", "rva23_testrig")
        equal(
            "TestRIG base configuration",
            testrig.SAIL_CONFIG.relative_to(root).as_posix(),
            selection["sail"]["base"],
        )
        for vlen in (128, 256, 512):
            equal(
                f"TestRIG VLEN {vlen} configuration",
                testrig.sail_vector_overlay(vlen),
                harness_base.with_name(f"sail_frost_vlen{vlen}.json"),
            )
        equal(
            "ACT selected suites",
            arch.SUPPORTED_EXTENSIONS,
            selection["arch_test"]["suites"],
        )
        equal(
            "ACT default memory",
            arch.DEFAULT_MEM_CONFIG,
            selection["arch_test"]["memory_config"],
        )
        equal(
            "TestRIG vector overlay",
            testrig.sail_vector_overlay(build["parameters"]["VLEN"])
            .relative_to(root)
            .as_posix(),
            selection["sail"]["vector_overlay"],
        )
        equal(
            "TestRIG DDR",
            testrig.DEFAULT_DDR_CAPACITY_LOG2_BYTES,
            build["defines"]["FROST_DDR_CAPACITY_LOG2_BYTES"],
        )
        for token in arch.VECTOR_ARCH.split("_")[1:]:
            if token not in tokens:
                errors.append(f"ACT assembler advertises unimplemented {token}")
        generator = load_module(
            root / "sw/apps/arch_test/generate_references.py", "rva23_references"
        )
        equal("ACT reference ISA", arch.VECTOR_ARCH, generator.FROST_VECTOR_MARCH)
        for label, actual in (
            ("filters", arch.EXTENSION_TEST_FILTERS),
            ("excludes", arch.EXTENSION_TEST_EXCLUDES),
        ):
            equal(
                f"ACT target {label}",
                {k: sorted(v) for k, v in actual.items()},
                selection["arch_test"][label],
            )
        for token in generator.FROST_MARCH.split("_")[1:]:
            if token not in tokens:
                errors.append(f"ACT scalar assembler advertises unimplemented {token}")
        equal(
            "ACT reference exclusions",
            arch.EXTENSION_TEST_EXCLUDES,
            generator.EXTENSION_TEST_EXCLUDES,
        )
        equal(
            "ACT vector reference length",
            generator.SPIKE_VECTOR_ISA.rsplit("_", 1)[-1],
            f"zvl{selection['arch_test']['vector_reference_vlen']}b",
        )
        equal(
            "ACT vector reference target usability",
            selection["arch_test"]["vector_target_usable"],
            selection["arch_test"]["vector_reference_vlen"]
            == build["parameters"]["VLEN"],
        )
        try:
            target_args = testrig.parse_arguments(selection["commands"]["testrig"][2:])
            equal("TestRIG production PMA selection", target_args.production_pma, True)
            equal(
                "TestRIG production PMA source",
                testrig.PRODUCTION_PMA_CONFIG.relative_to(root).as_posix(),
                selection["sail"]["production_overlay"],
            )
            equal("TestRIG command VLEN", target_args.vlen, build["parameters"]["VLEN"])
            equal(
                "TestRIG command DDR",
                target_args.ddr_capacity_log2_bytes,
                build["defines"]["FROST_DDR_CAPACITY_LOG2_BYTES"],
            )
        except SystemExit:
            errors.append("TestRIG command: invalid target arguments")
        equal(
            "ACT command",
            selection["commands"]["arch"],
            [
                "python3",
                "tests/test_arch_compliance.py",
                "--all",
                "--no-sim-filter",
                "--mem-config",
                "ddr",
            ],
        )
    finally:
        sys.path.pop(0)
    gitlink = subprocess.run(
        ["git", "ls-files", "--stage", "sw/apps/arch_test/riscv-arch-test"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    equal(
        "ACT gitlink",
        gitlink[1] if gitlink else None,
        selection["arch_test"]["gitlink"],
    )
    dockerfile = (root / "Dockerfile").read_text()
    for key, field in (
        ("SAIL_RISCV_VERSION", "version"),
        ("QCVENGINE_COMMIT", "engine_commit"),
    ):
        match = re.search(rf"^ARG {key}=(\S+)$", dockerfile, re.MULTILINE)
        equal(f"pinned {key}", match[1] if match else None, selection["sail"][field])
    return errors


def main(argv: list[str] | None = None) -> int:
    """Check the contract, emit a Sail configuration, or run a development subset."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--strict", action="store_true", help="also fail on known qualification gaps"
    )
    parser.add_argument(
        "--write-sail",
        type=Path,
        help="write the composed production Sail configuration",
    )
    parser.add_argument(
        "--run",
        choices=("arch", "testrig"),
        help="run the configured development subset in the pinned image",
    )
    args, extra = parser.parse_known_args(argv)
    if extra and not args.run:
        parser.error(f"unexpected arguments: {' '.join(extra)}")
    errors = check()
    manifest = load_json(ROOT / MANIFEST)
    for error in errors:
        print(f"ERROR: {error}")
    for gap in manifest["limitations"]:
        print(f"GAP {gap['id']}: {gap['reason']}")
    if errors or args.strict:
        return 1
    print("Target configuration consistent; qualification remains incomplete.")
    if args.write_sail:
        args.write_sail.write_text(json.dumps(sail_config(), indent=2) + "\n")
    if args.run:
        forbidden = {"--vlen", "--ddr-capacity-log2-bytes", "--mem-config", "--arch"}
        if any(arg.split("=", 1)[0] in forbidden for arg in extra):
            parser.error("target architectural settings cannot be overridden")
        if os.environ.get("FROST_VERILATOR_EXTRA_ARGS"):
            parser.error("unset FROST_VERILATOR_EXTRA_ARGS before selecting the target")
        selection = load_json(ROOT / TEST_CONFIG)
        env = dict(os.environ)
        env["FROST_COCOTB_MEM_CONFIG"] = "ddr"
        env["FROST_ARCH_MEM_CONFIG"] = "ddr"
        env["FROST_VERILATOR_EXTRA_ARGS"] = " ".join(simulator_args(manifest))
        for key, value in manifest["build"]["parameters"].items():
            env[key] = str(value)
        subprocess.run(["make", "-C", "tests", "clean"], cwd=ROOT, env=env, check=True)
        command = selection["commands"][args.run] + extra
        return subprocess.run(command, cwd=ROOT, env=env, check=False).returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
