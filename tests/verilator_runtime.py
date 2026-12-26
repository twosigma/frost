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


"""Qualify one image ABI before substituting Verilator's six global objects."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

IMAGE = Path("/opt/frost-verilator-rt/v2")
INCLUDE = Path("/usr/local/share/verilator/include")
DRIVER = Path("/opt/llvm/bin/clang++")
# Pin the complete qualification record independently of the objects. Changing
# even one header, dependency edge, flag or object requires requalification.
MANIFEST = "ff668b17db80fc1776b80876918638816451aaec6d8f53cb2bd02b9d6a5a9826"
OBJECTS = (
    "verilated.o",
    "verilated_dpi.o",
    "verilated_vpi.o",
    "verilated_cov.o",
    "verilated_covergroup.o",
    "verilated_threads.o",
)
FRAGMENT = ".frost-rt.mk"
INCLUDE_RULE = "include $(VERILATOR_ROOT)/include/verilated.mk"
SHELL_SETTINGS = (
    "$$(origin SHELL)|$$(value SHELL)|$$(origin .SHELLFLAGS)|$$(value .SHELLFLAGS)"
)
DEFAULT_SHELL = "default|/bin/sh|default|-c"
BUILD = [
    "CXX=clang++",
    "LINK=clang++",
    "CFG_CXXFLAGS_PCH_I=-include-pch",
    "CFG_GCH_IF_CLANG=.gch",
    "FROST_VERILATOR_PREBUILT_RT=1",
    "-f",
    "Vtop.mk",
]


def protected(path: Path) -> bool:
    """Require root ownership and exclude writable entries even on a read-only mount."""
    info = path.lstat()
    # Linux ignores symlink mode bits. Check both its parent and target.
    return info.st_uid == 0 and (
        stat.S_ISLNK(info.st_mode)
        or (not info.st_mode & 0o022 and not os.access(path, os.W_OK))
    )


def immutable(path: Path) -> bool:
    """Reject writable inputs and replaceable paths in the image."""
    return path.is_file() and all(
        protected(entry)
        for name in (path, path.resolve(strict=True))
        for entry in (name, *name.parents)
    )


def digest(path: Path) -> str:
    """Hash a regular file from the fixed image namespace."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def driver_settings(flags: list[str], directory: Path) -> dict[str, Any]:
    """Probe stock Clang from the build directory with its implicit configuration."""
    probe = subprocess.run(
        [
            DRIVER,
            flags[0],
            "-I.",
            *flags[1:],
            "-v",
            "-E",
            "-x",
            "c++",
            "/dev/null",
            "-o",
            "/dev/null",
        ],
        cwd=directory,
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    ).stderr
    (config,) = re.findall(r"^Configuration file: (.+)$", probe, re.M)
    (target,) = re.findall(r"^Target: (.+)$", probe, re.M)
    (gcc,) = re.findall(r"^Selected GCC installation: (.+)$", probe, re.M)
    (resource,) = re.findall(r" -resource-dir (\S+)", probe)
    start = probe.index("#include <...> search starts here:\n")
    search = probe[start : probe.index("End of search list.", start)].splitlines()[1:]
    # Only the checked model directory may precede the isolated search list.
    if config != "/opt/llvm/bin/clang++.cfg" or search[:1] != [" ."]:
        raise ValueError("unexpected Clang configuration or local include path")
    return {
        "target": target,
        "resource": resource,
        "gcc": gcc,
        "search": [name.strip() for name in search[1:]],
    }


def verified_image(directory: Path = Path(".")) -> dict[str, Any] | None:
    """Check the pinned recipe and its inputs before accepting any one object."""
    record = IMAGE / "manifest.json"
    if not immutable(record):
        return None
    data = record.read_bytes()
    if hashlib.sha256(data).hexdigest() != MANIFEST:
        return None
    manifest: dict[str, Any] = json.loads(data)
    # The record covers each ancestor and intermediate link, including those
    # outside the lexical path. Equal bytes cannot authorize a different target.
    for name, (real, link) in manifest["paths"].items():
        path = Path(name)
        if (
            not protected(path)
            or (os.readlink(path) if path.is_symlink() else None) != link
            or str(path.resolve(strict=True)) != real
        ):
            return None
    for name, expected in manifest["directories"].items():
        with os.scandir(name) as entries:
            names = sorted((e.name, e.is_symlink(), e.is_dir()) for e in entries)
        if hashlib.sha256(json.dumps(names).encode()).hexdigest() != expected:
            return None
    inputs = manifest["inputs"].copy()
    inputs.update(
        {str(IMAGE / obj): manifest["objects"][obj]["sha256"] for obj in OBJECTS}
    )
    for name, expected in inputs.items():
        path = Path(name)
        if not immutable(path) or digest(path) != expected:
            return None
    flags = manifest["flags"]
    actual = driver_settings(flags[flags.index("-Os") :], directory)
    if any(manifest[key] != value for key, value in actual.items()):
        return None
    return manifest


def supported_environment() -> bool:
    """Require the image tools and reject inherited options before invoking make."""
    # The direct architecture runners select exactly this top and test module.
    # Producers pass them through the environment instead.
    if os.environ.get("MAKEFLAGS", "") not in (
        "",
        " -- TOPLEVEL=frost COCOTB_TEST_MODULES=cocotb_tests.test_real_program",
    ):
        return False
    if os.environ.get("SHELL", "/bin/sh") != "/bin/sh":
        return False
    # The seeded frost runner repeats its three DDR plusargs here. The parent
    # Makefile filters those pins out of the Verilator command.
    extra = os.environ.get("FROST_VERILATOR_EXTRA_ARGS")
    if extra and not (
        os.environ.get("TOPLEVEL") == "frost"
        and extra == os.environ.get("FROST_DDR_TIMING_ARGS")
        and re.fullmatch(
            r"-GDDR_MODEL_LATENCY=[0-9]+ -GDDR_MODEL_LATENCY_JITTER=[0-9]+ "
            r"-GDDR_MODEL_REORDER=[01]",
            extra,
        )
    ):
        return False
    if any(not os.path.isabs(p) for p in os.get_exec_path()):
        return False
    if any(
        key.startswith(
            ("CLANG_", "CCC_", "LD_", "DYLD_", "GCC_", "CPLUS_", "CPATH", "SDKROOT")
        )
        or key
        in {
            "C_INCLUDE_PATH",
            "OBJC_INCLUDE_PATH",
            "COMPILER_PATH",
            "LIBRARY_PATH",
            "DEPENDENCIES_OUTPUT",
            "SUNPRO_DEPENDENCIES",
            "MAKEFILES",
            "GNUMAKEFLAGS",
            "MAKEOVERRIDES",
            ".SHELLFLAGS",
            "OBJCACHE",
            "CFLAGS",
            "CXXFLAGS",
            "CPPFLAGS",
            "LDFLAGS",
            "USER_CPPFLAGS",
            "OPT",
            "OPT_GLOBAL",
            "OPT_FAST",
            "OPT_SLOW",
            "USER_LDFLAGS",
            "LDLIBS",
            "VERILATOR_ROOT",
            "VERILATOR_BIN",
            "VERILATOR_BIN_DIR",
        }
        for key, value in os.environ.items()
        if value
    ):
        return False
    return image_tools()


def image_tools() -> bool:
    """Use only the image driver and build tools."""
    if any(
        shutil.which(name) != path
        for name, path in (
            ("clang++", str(DRIVER)),
            ("verilator_bin", "/usr/local/bin/verilator_bin"),
            ("verilator", "/usr/local/bin/verilator"),
            ("make", "/usr/bin/make"),
        )
    ):
        return False
    return DRIVER.resolve() == Path("/opt/llvm/bin/clang-23") and immutable(DRIVER)


def clean_namespace(directory: Path) -> bool:
    """Exclude local headers, optional include probes, VPATH sources and stale depfiles."""
    for path in directory.iterdir():
        if path.is_symlink() or not path.is_file():
            return False
        if path.name in {
            "command.json",
            "Vtop__verFiles.dat",
            "Vtop.mk",
            "Vtop_classes.mk",
        }:
            continue
        if path.name == "Vtop__ver.d":
            # Only Verilator's single, plain dependency rule may enter make.
            if not re.fullmatch(r"[\w./+ -]+: [\w./+ -]+\n?", path.read_text()):
                return False
        elif not re.fullmatch(r"Vtop[\w$]*\.(cpp|h)", path.name):
            return False
    return True


def probeable_rules(source: str, classes: str) -> bool:
    """Exclude extra makefile remakes, deferred prerequisites and recursive recipes."""
    rules = (source + "\n" + classes).replace("\\\n", " ")
    for line in rules.splitlines():
        if re.match(r"\s*(?:-?include|sinclude)\b", line) and line not in (
            INCLUDE_RULE,
            "include Vtop_classes.mk",
        ):
            return False
    # A dry run can also execute recipes marked with + or referencing MAKE.
    return not re.search(
        r"\.SECONDEXPANSION|\$[({](?:shell|file|eval)\s|\$[({]MAKE[)}]|(?:^\t|;)[\s@-]*\+",
        rules,
        re.MULTILINE,
    )


def stock_shells(make: list[str]) -> bool:
    """Inspect the generated goal, link and global targets with real make flags."""
    # -o and -f do not enter MAKEFLAGS. Exclude makefile remakes and select
    # each target after parsing, leaving MAKECMDGOALS empty. Stop at secondary
    # expansion, before make visits prerequisites or expands any recipe.
    for target in ("default", "Vtop", *OBJECTS):
        probe = subprocess.run(
            [*make, "-f", "-"],
            # Read raw values so recursive overrides cannot run shell functions.
            input=(
                f"override .DEFAULT_GOAL := {target}\n"
                ".SECONDEXPANSION:\n"
                f"{target}: $$(info shell|$$@|{SHELL_SETTINGS})$$(error end of shell probe)\n"
            ),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if (
            probe.returncode != 2
            or "end of shell probe" not in probe.stderr
            or f"shell|{target}|{DEFAULT_SHELL}" not in probe.stdout.splitlines()
        ):
            return False
    return True


def stock_commands(make: list[str], flags: list[str]) -> bool:
    """Compare the actual expanded global rules, including VPATH and flag order."""
    options = flags[flags.index("-Os") :]
    options[1:1] = ["-I.", "-MMD"]
    options[-3:-3] = [
        '-DVM_PREFIX_INCLUDE="<Vtop.h>"',
        '-DVM_PREFIX_INCLUDE_DPI="<Vtop__Dpi.h>"',
    ]
    expected = [
        [
            "clang++",
            *options,
            "-c",
            "-o",
            obj,
            str(INCLUDE / Path(obj).with_suffix(".cpp")),
        ]
        for obj in OBJECTS
    ]
    inputs = ("Vtop.mk", "Vtop_classes.mk", "Vtop__ver.d", INCLUDE / "verilated.mk")
    make = [*make, *(arg for path in inputs for arg in ("-o", str(path)))]
    if not stock_shells(make):
        return False
    # Use the default goal so that flags inherited from Vtop count. Treat
    # the model archive as up to date to avoid the archiver's $(shell ...)
    # expansion, which writes a member list even during a dry run.
    preview = subprocess.run(
        [*make, "-j1", "--no-print-directory", "-n", "-o", "Vtop__ALL.a", "-f", "-"],
        input="$(info $(VK_GLOBAL_OBJS))\n",
        capture_output=True,
        check=True,
        text=True,
        timeout=10,
    )
    lines = [line.split() for line in preview.stdout.splitlines()]
    if preview.stderr or len(lines) < len(OBJECTS) + 2 or lines[0] != list(OBJECTS):
        return False
    link = lines[-1]
    if (
        "Vtop__ALL.a" not in link
        or link[:1] != ["clang++"]
        or link[-2:] != ["-o", "Vtop"]
    ):
        return False
    index = link.index("Vtop__ALL.a")
    return (
        link[index - len(OBJECTS) : index] == list(OBJECTS)
        and lines[-len(OBJECTS) - 1 : -1] == expected
    )


def fragment(source: str, manifest: dict[str, Any]) -> str:
    """Suppress only the global static pattern while including verilated.mk.

    Restore the same ordered list before Verilator expands Vtop's link rule.
    Keep the generated Vtop.mk intact for unqualified and incremental builds.
    """
    rules = [
        "override VK_GLOBAL_OBJS :=",
        INCLUDE_RULE,
        "override VK_GLOBAL_OBJS := " + " ".join(OBJECTS),
        f"# manifest {MANIFEST}",
    ]
    for obj in OBJECTS:
        rules.extend(
            [
                f"# {manifest['objects'][obj]['sha256']}",
                f"{obj}: Vtop.mk {FRAGMENT} {IMAGE}/manifest.json {IMAGE}/{obj}",
                f"\t/usr/bin/install -m 644 {IMAGE}/{obj} $@",
            ]
        )
    # Check again in the actual dependency graph before any install.
    return source.replace(INCLUDE_RULE, "\n".join(rules)) + (
        "\n.SECONDEXPANSION:\n"
        "default Vtop $(VK_GLOBAL_OBJS): "
        f"$$(if $$(filter {DEFAULT_SHELL},{SHELL_SETTINGS}),,"
        "$$(error unexpected recipe shell for $$@))\n"
    )


def qualify(make: list[str], directory: Path) -> str | None:
    """Return a deterministic makefile only for a clean, exact CI invocation."""
    if (
        make[0] != "make"
        or not re.fullmatch(r"-j[1-9][0-9]*", make[3])
        or make[4:] != BUILD
        or not clean_namespace(directory)
        or not supported_environment()
    ):
        return None
    source = (directory / "Vtop.mk").read_text()
    classes = (directory / "Vtop_classes.mk").read_text()
    globals_ = re.findall(r"^  (verilated\w*) ", classes, re.MULTILINE)
    if (
        source.count(INCLUDE_RULE) != 1
        or "Vtop: $(VK_USER_OBJS) $(VK_GLOBAL_OBJS) $(VM_PREFIX)__ALL.a " not in source
        or [name + ".o" for name in globals_] != list(OBJECTS)
        or not probeable_rules(source, classes)
    ):
        return None
    manifest = verified_image(directory)
    if manifest is None or not stock_commands(make, manifest["flags"]):
        return None
    return fragment(source, manifest)


def prepare(make: list[str]) -> list[str]:
    """Leave the original submake unchanged on any miss or rollback."""
    # GNU make executes recursive recipes even when printing a dry run.
    if len(make) < 4 or make[1] != "-C":
        return make
    for key in ("MAKEFLAGS", "GNUMAKEFLAGS"):
        # GNU make exports grouped switches first, before options with arguments.
        flags = os.environ.get(key, "").split(" -- ", 1)[0].split()
        if any(
            token in {"--dry-run", "--just-print", "--recon", "--question", "--touch"}
            or re.fullmatch(r"-?[bBdeikLnpqrRsStw]*[nqt][bBdeikLnpqrRsStw]*", token)
            for token in flags
        ):
            return make
    directory = Path(make[2])
    path = directory / FRAGMENT
    if path.is_file() and not path.is_symlink():
        # These copies have no stock depfiles. Never let make reuse them after
        # a change of recipe, mode or inputs, even with preserved mtimes.
        for obj in OBJECTS:
            (directory / obj).unlink(missing_ok=True)
        path.unlink()
    try:
        text = qualify(make, directory)
    except (OSError, ValueError, subprocess.SubprocessError):
        return make
    if text is None:
        return make
    path.write_text(text)
    return [*make[:-1], FRAGMENT]


if __name__ == "__main__":
    command = prepare(sys.argv[1:])
    os.execvp(command[0], command)
