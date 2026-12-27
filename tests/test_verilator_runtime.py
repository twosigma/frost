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


"""Qualification and rejection controls for the fixed image runtime."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
from typing import Any

import pytest

import verilator_runtime as rt


def invocation(directory: Path) -> list[str]:
    """Use exactly the generated cocotb submake arguments."""
    return ["make", "-C", str(directory), "-j4", *rt.BUILD]


@pytest.mark.parametrize(
    "name",
    [
        "verilated.cpp",
        "verilated.h",
        "verilated.d",
        "verilated.o",
        "stdint.h",
        "tbb",
        "linux",
        "vector",
        "Vtop__Dpi.d",
        "Vtop__ver.d",
        "Vtop.gch",
    ],
)
def test_local_inputs_are_never_qualified(tmp_path: Path, name: str) -> None:
    """Include shadows, optional headers and make dependencies force stock rules."""
    assert rt.clean_namespace(tmp_path)
    if name in {"tbb", "linux"}:
        (tmp_path / name).mkdir()
    else:
        (tmp_path / name).write_text("verilated.o: CXXFLAGS += -include local.h\n")
    assert not rt.clean_namespace(tmp_path)
    command = invocation(tmp_path)
    assert rt.prepare(command) == command


@pytest.mark.parametrize(
    "flag",
    [
        "CXX=g++",
        "CXX=/tmp/clang++",
        "OPT_GLOBAL=-O3",
        "VM_SC=1",
        "VM_TRACE_FST=1",
        "VM_TIMING=1",
        "CPPFLAGS=-march=native",
        "CXXFLAGS=-std=gnu++20",
        "USER_CPPFLAGS=-D_GLIBCXX_USE_CXX11_ABI=0",
        "CXXFLAGS=-include user.h",
        "OBJCACHE=ccache",
        "CXXFLAGS=-fplugin=other.so",
        "unknown=1",
    ],
)
def test_extra_make_options_are_rejected(tmp_path: Path, flag: str) -> None:
    """Never filter out an unexpected assignment and use the image anyway."""
    command = invocation(tmp_path)
    command.insert(-2, flag)
    assert rt.qualify(command, tmp_path) is None


@pytest.mark.parametrize(
    "key",
    [
        "CPATH",
        "CPLUS_INCLUDE_PATH",
        "CLANG_CONFIG_FILE_USER_DIR",
        "CCC_OVERRIDE_OPTIONS",
        "CXXFLAGS",
        "CFLAGS",
        "CPPFLAGS",
        "LD_PRELOAD",
        "MAKEFILES",
        "MAKEFLAGS",
        "GNUMAKEFLAGS",
        "SHELL",
        ".SHELLFLAGS",
        "FROST_VERILATOR_EXTRA_ARGS",
    ],
)
def test_extra_environment(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    """Reject implicit flags, plugins and header search paths."""
    monkeypatch.setenv(key, "extra")
    assert not rt.supported_environment()


def test_shadowed_compiler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A driver earlier on PATH is outside the image contract."""
    (tmp_path / "clang++").symlink_to(shutil.which("python3") or "/bin/true")
    monkeypatch.setenv("PATH", str(tmp_path) + ":" + os.environ["PATH"])
    assert not rt.supported_environment()


@pytest.fixture
def model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Small stock rules with the real make preview and a scratch image."""
    directory = tmp_path / "model"
    directory.mkdir()
    (directory / "Vtop_classes.mk").write_text(
        "".join(f"  {Path(obj).stem} \n" for obj in rt.OBJECTS)
    )
    (directory / "Vtop.mk").write_text(
        f"# {rt.INCLUDE_RULE}\n"
        f"VK_GLOBAL_OBJS := {' '.join(rt.OBJECTS)}\n"
        "VM_PREFIX := Vtop\n"
        "Vtop: $(VK_USER_OBJS) $(VK_GLOBAL_OBJS) $(VM_PREFIX)__ALL.a $(VM_USER_LDLIBS_FILES)\n"
        "\tclang++ $^ -o Vtop\n"
        "$(VK_GLOBAL_OBJS):\n"
        '\tclang++ -Os -I. -MMD -DVM_PREFIX_INCLUDE="<Vtop.h>" '
        '-DVM_PREFIX_INCLUDE_DPI="<Vtop__Dpi.h>" -Wall -Wextra -std=gnu++17 '
        f"-c -o $@ {rt.INCLUDE}/$(@:.o=.cpp)\n"
    )
    monkeypatch.setattr(rt, "image_tools", lambda: True)
    monkeypatch.setattr(rt, "IMAGE", tmp_path)
    monkeypatch.setattr(rt, "immutable", Path.is_file)
    monkeypatch.setattr(rt, "protected", lambda path: True)
    for key in (
        "MAKEFLAGS",
        "GNUMAKEFLAGS",
        "SHELL",
        ".SHELLFLAGS",
        "FROST_VERILATOR_EXTRA_ARGS",
    ):
        monkeypatch.delenv(key, raising=False)
    for obj in rt.OBJECTS:
        (tmp_path / obj).touch()
    return directory


def pin_fixture(monkeypatch: pytest.MonkeyPatch, **changes: Any) -> None:
    """Pin a minimal record with just the inputs under test."""
    record = rt.IMAGE / "manifest.json"
    manifest = {
        "paths": {},
        "directories": {},
        "inputs": {},
        "flags": ["-Os", "-Wall", "-Wextra", "-std=gnu++17"],
        "objects": {
            name: {"sha256": rt.digest(rt.IMAGE / name)} for name in rt.OBJECTS
        },
        **changes,
    }
    record.write_text(json.dumps(manifest))
    monkeypatch.setattr(rt, "MANIFEST", rt.digest(record))


DDR_PINS = "-GDDR_MODEL_LATENCY=77 -GDDR_MODEL_LATENCY_JITTER=31 -GDDR_MODEL_REORDER=0"


def test_seeded_direct_consumer(model: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow only the runner's runtime pins with its exact inherited selectors."""
    pin_fixture(monkeypatch)
    monkeypatch.setattr(rt, "driver_settings", lambda flags, directory: {})
    monkeypatch.setenv("TOPLEVEL", "frost")
    monkeypatch.setenv(
        "MAKEFLAGS",
        " -- TOPLEVEL=frost COCOTB_TEST_MODULES=cocotb_tests.test_real_program",
    )
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", DDR_PINS)
    monkeypatch.delenv("FROST_DDR_TIMING_ARGS", raising=False)
    args = invocation(model)
    assert rt.prepare(args) == args
    monkeypatch.setenv("FROST_DDR_TIMING_ARGS", DDR_PINS)
    assert rt.prepare(args)[-1] == rt.FRAGMENT
    for extra in (DDR_PINS + " --trace", DDR_PINS + " -CFLAGS -O2", "-GOTHER=1"):
        monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", extra)
        monkeypatch.setenv("FROST_DDR_TIMING_ARGS", extra)
        assert rt.prepare(args) == args


@pytest.mark.parametrize("key", ["MAKEFLAGS", "GNUMAKEFLAGS"])
@pytest.mark.parametrize(
    "flags",
    [
        "-- SHELL={shell}",
        "-- .SHELLFLAGS=-ec",
        "-- OPT_GLOBAL=-Os",
        "-- unknown=1",
        "-e",
        "-f other.mk",
        "-I/tmp",
        "--warn-undefined-variables",
    ],
)
def test_inherited_make_flags(
    model: Path, monkeypatch: pytest.MonkeyPatch, key: str, flags: str
) -> None:
    """Reject inherited options before preview and preserve shell diagnostics."""
    pin_fixture(monkeypatch)
    monkeypatch.setattr(rt, "driver_settings", lambda flags, directory: {})
    args = invocation(model)
    assert rt.qualify(args, model)
    shell = model.parent / "diagnostic-shell"
    shell.write_text("#!/bin/sh\necho compiler-diagnostic >&2\nexit 42\n")
    shell.chmod(0o755)
    monkeypatch.setenv(key, flags.format(shell=shell))
    monkeypatch.setattr(rt, "stock_commands", lambda *args: pytest.fail("preview ran"))
    assert rt.prepare(args) == args
    assert not (model / rt.FRAGMENT).exists()
    if flags.startswith("-- SHELL="):
        failure = subprocess.run(
            [*args, "verilated.o"], capture_output=True, timeout=10
        )
        assert failure.returncode and b"compiler-diagnostic" in failure.stderr


@pytest.mark.parametrize(
    "assignment",
    [
        "SHELL := /bin/sh",
        ".SHELLFLAGS := -c",
        "Vtop: SHELL := /bin/bash",
        "Vtop: private .SHELLFLAGS := -ec",
        "verilated_dpi.o: .SHELLFLAGS := -ec",
    ],
)
def test_effective_recipe_shell(
    model: Path, monkeypatch: pytest.MonkeyPatch, assignment: str
) -> None:
    """Make must report default values and origins at every global recipe."""
    pin_fixture(monkeypatch)
    monkeypatch.setattr(rt, "driver_settings", lambda flags, directory: {})
    args = invocation(model)
    assert rt.qualify(args, model)
    with (model / "Vtop.mk").open("a") as rules:
        rules.write(assignment + "\n")
    assert rt.prepare(args) == args


@pytest.mark.parametrize(
    "scope",
    ["", "default: ", "Vtop: ", "%.o: ", "verilated.o: ", "verilated.o: private "],
)
@pytest.mark.parametrize("variable", ["SHELL", ".SHELLFLAGS"])
def test_real_make_shell_diagnostic(
    model: Path, monkeypatch: pytest.MonkeyPatch, scope: str, variable: str
) -> None:
    """A shell hidden from make -n must see the original compile command."""
    pin_fixture(monkeypatch)
    monkeypatch.setattr(rt, "driver_settings", lambda flags, directory: {})
    shell = model.parent / "diagnostic-shell"
    shell.write_text(
        "#!/bin/sh\n"
        'case "$*" in *" -c -o "*) echo compiler-diagnostic >&2; exit 42;; esac\n'
        'exec /bin/sh "$@"\n'
    )
    shell.chmod(0o755)
    value = (
        str(shell)
        if variable == "SHELL"
        else "-c 'echo compiler-diagnostic >&2; exit 42'"
    )
    args = invocation(model)
    generated = model / "Vtop.mk"
    # Stop at the first global without starting any sibling compilations.
    generated.write_text("default: Vtop\n.NOTPARALLEL:\n" + generated.read_text())
    assert rt.qualify(args, model)
    with generated.open("a") as rules:
        rules.write(
            "ifeq (,$(findstring n,$(firstword $(MAKEFLAGS))))\n"
            f"{scope}{variable} := {value}\n"
            "endif\n"
        )
    selected = rt.prepare(args)
    assert selected == args
    assert not (model / rt.FRAGMENT).exists()
    assert rt.clean_namespace(model)
    failure = subprocess.run(selected, capture_output=True, timeout=10)
    assert failure.returncode == 2
    assert b" -c -o verilated.o " in failure.stdout
    assert b"compiler-diagnostic" in failure.stderr


def test_shell_probe_matches_build(
    model: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Match the real parse flags and empty goals without executing any recipes."""
    pin_fixture(monkeypatch)
    monkeypatch.setattr(rt, "driver_settings", lambda flags, directory: {})
    args = invocation(model)
    generated = model / "Vtop.mk"
    source = generated.read_text()
    settings = "flags|$(MAKEFLAGS)|$(MAKECMDGOALS)"
    generated.write_text(f"$(info {settings})\ndefault: ;\n")
    control = subprocess.run(
        args, check=True, capture_output=True, text=True, timeout=10
    )
    (flags,) = [s for s in control.stdout.splitlines() if s.startswith("flags|")]
    generated.write_text(
        f"ifneq ({settings},{flags})\nverilated.o: private SHELL := /bin/false\nendif\n"
        "default: Vtop\n"
        "VK_USER_OBJS := sentinel\n"
        "Vtop.mk: force\n\ttouch remade\nforce:\n"
        "sentinel:\n\ttouch compiled\n"
        "Vtop__ALL.a:\n\ttouch archived\n" + source
    )
    before = {entry.name: entry.read_bytes() for entry in model.iterdir()}
    assert rt.qualify(args, model)
    assert {entry.name: entry.read_bytes() for entry in model.iterdir()} == before


@pytest.mark.parametrize(
    "rule",
    [
        "-include extra.mk\nextra.mk:\n\ttouch unexpected",
        ".SECONDEXPANSION:\nverilated.o: $$(shell touch unexpected)",
        "verilated.o: extra\nextra:\n\t+touch unexpected",
        "verilated.o: private SHELL = $(shell touch unexpected)",
    ],
)
def test_probe_side_effects(
    model: Path, monkeypatch: pytest.MonkeyPatch, rule: str
) -> None:
    """Decline makefile extensions that can write during qualification."""
    pin_fixture(monkeypatch)
    monkeypatch.setattr(rt, "driver_settings", lambda flags, directory: {})
    with (model / "Vtop.mk").open("a") as rules:
        rules.write(rule + "\n")
    args = invocation(model)
    before = {entry.name: entry.read_bytes() for entry in model.iterdir()}
    assert rt.prepare(args) == args
    assert {entry.name: entry.read_bytes() for entry in model.iterdir()} == before


@pytest.mark.skipif(not rt.DRIVER.exists(), reason="image compiler test")
def test_side_by_side_gcc(model: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Adding a GCC candidate changes discovery with every old input intact."""
    gcc = model.parent / "gcc"
    flags = ["-Os", f"--gcc-toolchain={gcc}"]

    def install(version: str, token: str) -> None:
        install_dir = gcc / "lib/gcc/x86_64-pc-linux-gnu" / version
        install_dir.mkdir(parents=True)
        (install_dir / "crtbegin.o").touch()
        headers = gcc / "include/c++" / version
        headers.mkdir(parents=True)
        (headers / "sample").write_text(token + "\n")

    def selected_header() -> str:
        return subprocess.run(
            [rt.DRIVER, *flags, "-E", "-P", "-x", "c++", "-"],
            input="#include <sample>\n",
            cwd=model,
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        ).stdout.strip()

    install("16.2.0", "older")
    before = rt.driver_settings(flags, model)
    assert before["gcc"].endswith("/16.2.0") and selected_header() == "older"
    pin_fixture(monkeypatch, flags=flags, **before)
    monkeypatch.setattr(rt, "stock_commands", lambda *args: True)
    args = invocation(model)
    assert rt.qualify(args, model)
    install("17.2.0", "newer")
    after = rt.driver_settings(flags, model)
    assert after["gcc"].endswith("/17.2.0") and selected_header() == "newer"
    assert after["search"] != before["search"]
    assert rt.prepare(args) == args
    for field in ("target", "resource", "gcc", "search"):
        changed = {
            **after,
            field: list(reversed(after[field])) if field == "search" else "other",
        }
        pin_fixture(monkeypatch, flags=flags, **changed)
        assert rt.prepare(args) == args


@pytest.mark.parametrize("ancestor", [False, True])
def test_retargeted_link(
    model: Path, monkeypatch: pytest.MonkeyPatch, ancestor: bool
) -> None:
    """Retargeting a dependency or parent must fail even with the same bytes."""
    for name in ("a", "b"):
        (model.parent / name).mkdir()
        (model.parent / name / "header").write_text("identical")
    link = model.parent / "alias"
    suffix = "" if ancestor else "/header"
    link.symlink_to("a" + suffix)
    header = link / "header" if ancestor else link
    paths = {str(link): [str(link.resolve()), os.readlink(link)]}
    pin_fixture(monkeypatch, paths=paths, inputs={str(header): rt.digest(header)})
    monkeypatch.setattr(rt, "driver_settings", lambda flags, directory: {})
    args = invocation(model)
    assert rt.qualify(args, model)
    for target in ("b", "./a"):
        link.unlink()
        link.symlink_to(target + suffix)
        assert rt.prepare(args) == args


@pytest.mark.parametrize("ancestor", [False, True])
@pytest.mark.parametrize("uid,mode", [(1001, 0o555), (0, 0o775), (0, 0o757)])
def test_untrusted_image_path(
    monkeypatch: pytest.MonkeyPatch, ancestor: bool, uid: int, mode: int
) -> None:
    """Reject unsafe metadata even if the caller cannot write the mount."""
    path = Path("/usr/bin/make")
    changed = path.parent if ancestor else path
    original = Path.lstat

    def metadata(entry: Path) -> os.stat_result:
        info = original(entry)
        fields = list(info)
        if entry == changed:
            fields[0] = stat.S_IFMT(info.st_mode) | mode
            fields[4] = uid
        return os.stat_result(fields)

    monkeypatch.setattr(os, "access", lambda *args: False)
    assert rt.immutable(path)
    monkeypatch.setattr(Path, "lstat", metadata)
    assert not rt.immutable(path)


def test_manifest_and_each_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A matching manifest cannot authorize changed bytes, even with old mtimes."""
    monkeypatch.setattr(rt, "IMAGE", tmp_path)
    record = tmp_path / "manifest.json"
    assert rt.verified_image() is None
    monkeypatch.setattr(rt, "immutable", Path.is_file)
    monkeypatch.setattr(rt, "driver_settings", lambda flags, directory: {})
    header = tmp_path / "header"
    files = [header, *(tmp_path / name for name in rt.OBJECTS)]
    for path in files:
        path.write_bytes(path.name.encode())
    manifest = {
        "paths": {},
        "directories": {},
        "flags": ["-Os"],
        "inputs": {str(header): rt.digest(header)},
        "objects": {p.name: {"sha256": rt.digest(p)} for p in files[1:]},
    }
    data = json.dumps(manifest).encode()
    record.write_bytes(data)
    monkeypatch.setattr(rt, "MANIFEST", rt.digest(record))
    assert rt.verified_image() == manifest
    for path in [*files, record]:
        original = path.read_bytes()
        stamp = path.stat().st_mtime_ns
        path.write_bytes(b"x" * len(original))
        os.utime(path, ns=(stamp, stamp))
        assert rt.verified_image() is None
        path.unlink()
        assert rt.verified_image() is None
        path.write_bytes(original)
    assert rt.verified_image() == manifest


@pytest.mark.parametrize("key", ["MAKEFLAGS", "GNUMAKEFLAGS"])
@pytest.mark.parametrize("flags", ["n --", "--dry-run", "wq", "-t"])
def test_dry_run_preserves_prior_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str, flags: str
) -> None:
    """GNU make runs recursive recipes under -n."""
    monkeypatch.setenv(key, flags)
    before = {rt.FRAGMENT: b"generated rules\n", rt.OBJECTS[0]: b"object bytes"}
    for name, data in before.items():
        (tmp_path / name).write_bytes(data)
    args = invocation(tmp_path)
    assert rt.prepare(args) == args
    assert {entry.name: entry.read_bytes() for entry in tmp_path.iterdir()} == before


def test_rollback_removes_only_runtime(tmp_path: Path) -> None:
    """A stock submake must rebuild copied globals even when Vtop.mk is older."""
    for name in (*rt.OBJECTS, rt.FRAGMENT, "verilator.o", "Vtop.mk", "Vtop__ALL.a"):
        (tmp_path / name).touch()
    args = invocation(tmp_path)
    del args[-3]
    assert rt.prepare(args) == args
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "Vtop.mk",
        "Vtop__ALL.a",
        "verilator.o",
    ]


@pytest.mark.skipif(not rt.DRIVER.exists(), reason="image compiler test")
def test_source_positions_probes_and_diagnostics(tmp_path: Path) -> None:
    """Equal tokens can differ in expansion position or fallthrough diagnostics."""

    def check(
        driver: str, source: str, *flags: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [driver, "-x", "c++", "-c", "-o", os.devnull, *flags, "-"],
            input=source,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
        )

    for column in (13, 15):
        for token in ("__builtin_COLUMN()", "HERE"):
            source = (
                "#define HERE __builtin_COLUMN()\nstatic_assert(\n"
                + " " * (column - 1)
                + token
            )
            assert check("clang++", source + f" == {column});").returncode == 0
            assert check("clang++", source + f" != {column});").returncode != 0
    source = "int f(int x){switch(x){case 0: ++x; /* fall through */\ncase 1: return x;}return 0;}"
    assert check("g++", source, "-Werror=implicit-fallthrough").returncode == 0
    diagnostic = check(
        "g++", source.replace("fall through", "other"), "-Werror=implicit-fallthrough"
    )
    assert diagnostic.returncode and "fallthrough" in diagnostic.stderr
    probe = '#if __has_include("local.d")\n#error changed\n#endif\n'
    assert check("clang++", probe).returncode == 0
    (tmp_path / "local.d").touch()
    assert not rt.clean_namespace(tmp_path)
    assert "changed" in check("clang++", probe).stderr


def reference(directory: Path, manifest: dict[str, Any]) -> None:
    """Cold isolated CI reference. Redirect only outputs into the empty build."""
    for obj in rt.OBJECTS:
        unit = manifest["objects"][obj]
        args = unit["args"].copy()
        dep = (directory / obj).with_suffix(".d")
        args[args.index("-MF") + 1] = str(dep)
        args[args.index("-o") + 1] = str(directory / obj)
        subprocess.run(
            [manifest["driver"], *manifest["flags"], *args],
            env=manifest["env"],
            cwd=manifest["cwd"],
            check=True,
            timeout=90,
        )
        assert (
            sorted(set(dep.read_text().replace("\\\n", " ").split()[1:]))
            == unit["files"]
        )
        assert rt.digest(directory / obj) == unit["sha256"]
        dep.unlink()


@pytest.mark.slow
@pytest.mark.skipif(not rt.IMAGE.exists(), reason="requires the opt-in image")
def test_live_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise generated make, direct linkage, DPI, VPI, coverage and assertion failures."""
    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
    manifest = rt.verified_image()
    assert manifest is not None
    source = tmp_path / "top.sv"
    source.write_text("""
module top(input int value, output int result);
  import "DPI-C" function int twice(input int v);
  always_comb begin
    result = twice(value);
    assert (value >= 0) else $error("negative input");
    cover (result == 42);
  end
endmodule
""")
    harness = tmp_path / "main.cpp"
    harness.write_text("""
#include "Vtop.h"
#include "verilated_cov.h"
#include "verilated_vpi.h"
#include <cstdio>
extern "C" int twice(int v) { return v * 2; }
int main(int argc, char**) {
    Vtop top;
    top.value = argc == 1 ? 21 : -1;
    top.eval();
    auto handle = vpi_handle_by_name(const_cast<char*>("TOP.top.result"), nullptr);
    if (!handle) return 2;
    s_vpi_value value{};
    value.format = vpiIntVal;
    vpi_get_value(handle, &value);
    std::printf("result=%d", value.value.integer);
    top.final();
    VerilatedCov::write("coverage.dat");
    return value.value.integer == 42 ? 0 : 3;
}
""")
    directory = tmp_path / "model"
    observations = []
    for mode in ("stock", "reference", "image"):
        subprocess.run(
            [
                "verilator",
                "-cc",
                "--exe",
                "-Mdir",
                directory,
                "--prefix",
                "Vtop",
                "-o",
                "Vtop",
                "--vpi",
                "--public-flat-rw",
                "--assert",
                "--coverage-line",
                "--coverage-user",
                "-CFLAGS",
                "-Wno-unknown-warning-option",
                "-CFLAGS",
                "-Wno-parentheses-equality",
                "-LDFLAGS",
                "-Wl,-Map,link.map",
                source,
                harness,
            ],
            check=True,
            cwd=tmp_path,
            timeout=30,
        )
        args = invocation(directory)
        if mode == "reference":
            reference(directory, manifest)
        if mode == "image":
            for extra in (
                "VM_TIMING=1",
                "VM_TRACE_FST=1",
                "VM_SC=1",
                "VM_COVERAGE=0",
                "CXXFLAGS=-fno-exceptions",
                "CPPFLAGS=-march=native",
                "OPT_GLOBAL=-O2",
                "CXXFLAGS=-include missing.h",
            ):
                assert not rt.stock_commands([*args, extra], manifest["flags"])
            generated = directory / "Vtop.mk"
            original = generated.read_text()
            generated.write_text(original + "\nVtop: CXXFLAGS += -march=native\n")
            assert not rt.stock_commands(args, manifest["flags"])
            generated.write_text(original)
            # A real shadow of a standard header must reach Clang.
            shadow = directory / "vector"
            shadow.write_text('#error "model shadow"\n')
            assert rt.prepare(args) == args
            failed = subprocess.run(
                [*args, "verilated.o"], capture_output=True, timeout=30
            )
            assert failed.returncode and b"model shadow" in failed.stderr
            shadow.unlink()
            (directory / "verilated.d").unlink(missing_ok=True)
            # A failed stock compile must remain visible on an opt-in build.
            with monkeypatch.context() as env:
                env.setenv("CXXFLAGS", "-include missing.h")
                assert rt.prepare(args) == args
                failed = subprocess.run(
                    [*args, "verilated.o"], capture_output=True, timeout=30
                )
                assert failed.returncode and b"missing.h" in failed.stderr
            (directory / "verilated.d").unlink(missing_ok=True)
            # The direct ISA and architecture jobs run under the checkout UID.
            assert os.geteuid() != 0
            monkeypatch.setenv("TOPLEVEL", "frost")
            monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", DDR_PINS)
            monkeypatch.setenv("FROST_DDR_TIMING_ARGS", DDR_PINS)
            monkeypatch.setenv(
                "MAKEFLAGS",
                " -- TOPLEVEL=frost COCOTB_TEST_MODULES=cocotb_tests.test_real_program",
            )
            args = rt.prepare(args)
            assert args[-1] == rt.FRAGMENT
            # A late private override in the selected makefile must stop the install.
            failed = subprocess.run(
                [*args, "-f", "-", "verilated.o"],
                input=b"verilated.o: private .SHELLFLAGS := -c\n",
                capture_output=True,
                timeout=10,
            )
            assert failed.returncode == 2
            assert b"unexpected recipe shell for verilated.o" in failed.stderr
            assert not (directory / "verilated.o").exists()
        subprocess.run(args, check=True, timeout=120)
        for obj in rt.OBJECTS:
            assert rt.digest(directory / obj) == manifest["objects"][obj]["sha256"]
        binary = directory / "Vtop"
        with (directory / "symbols").open("wb") as out:
            subprocess.run(["nm", "-a", binary], stdout=out, check=True, timeout=15)
        with (directory / "success").open("wb") as out:
            subprocess.run([binary], cwd=directory, stdout=out, check=True, timeout=15)
        assert b"result=42" in (directory / "success").read_bytes()
        assert (directory / "coverage.dat").stat().st_size > 0
        with (directory / "failure").open("wb") as out:
            failure = subprocess.run(
                [binary, "fail"],
                cwd=directory,
                stdout=out,
                stderr=subprocess.STDOUT,
                timeout=15,
            )
        assert (
            failure.returncode
            and b"negative input" in (directory / "failure").read_bytes()
        )
        observations.append(
            (
                failure.returncode,
                [
                    rt.digest(directory / name)
                    for name in (
                        "Vtop",
                        "symbols",
                        "link.map",
                        "success",
                        "failure",
                        "coverage.dat",
                    )
                ],
            )
        )
        shutil.rmtree(directory)
    assert observations[0] == observations[1] == observations[2]
