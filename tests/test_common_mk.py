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

"""Host checks for application build flags and atomic publication."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import time

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
COMMON_MK = REPO_ROOT / "sw/common/common.mk"
TEST_PROCESS_TIMEOUT_S = 60.0

WRITER_HANDSHAKE = """\
import signal

def wait_for_release(sync_dir, tag, contents):
    ready = sync_dir / f'ready_{tag}'
    staged = ready.with_suffix('.tmp')
    staged.write_text(contents, encoding='utf-8')
    staged.replace(ready)
    signal.alarm(90)
    release = sync_dir / 'release'
    while not release.exists():
        time.sleep(0.01)
    signal.alarm(0)
"""


def _make_fixture_app(tmp_path: Path) -> Path:
    """Create a minimal fixture app directory that includes sw/common/common.mk."""
    sw = tmp_path / "sw"
    app = sw / "apps" / "fixture"
    app.mkdir(parents=True)
    (sw / "common").symlink_to(REPO_ROOT / "sw/common", target_is_directory=True)
    (app / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
    (app / "Makefile").write_text(
        "SRC_C := main.c\ninclude ../../common/common.mk\n",
        encoding="utf-8",
    )
    return app


def _clean_make_env(extra_bin: Path | None = None, **overrides: str) -> dict[str, str]:
    """Return an isolated environment for running sw/common/common.mk rules."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("FROST_") and key != "MEM_CONFIG"
    }
    if extra_bin is not None:
        env["PATH"] = f"{extra_bin}:{env.get('PATH', '')}"
    env.update(overrides)
    return env


@pytest.mark.parametrize("app", ["itlb_test", "l1i_set_test"])
def test_l1i_size_survives_command_line_extra_flags(app: str) -> None:
    """Compile the selected geometry alongside caller-supplied options."""
    result = subprocess.run(
        [
            "make",
            "--no-print-directory",
            "--dry-run",
            "--always-make",
            "sw.elf",
            "L1I_TEST_BYTES=65536",
            "EXTRA_CFLAGS=-DL1I_FLAGS_CONTROL=1",
        ],
        cwd=REPO_ROOT / "sw/apps" / app,
        env=_clean_make_env(),
        capture_output=True,
        text=True,
        check=True,
        timeout=TEST_PROCESS_TIMEOUT_S,
    )
    [compile_command] = [
        line
        for line in result.stdout.splitlines()
        if line.strip().endswith(" -o sw.elf")
    ]
    flags = compile_command.split()
    assert "-DL1I_FLAGS_CONTROL=1" in flags
    assert "-DL1I_TEST_BYTES=65536" in flags, compile_command


def _write_executable(path: Path, body: str) -> Path:
    """Write an executable script and return its path."""
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _wait_for(
    predicate: object,
    *,
    procs: list[subprocess.Popen[str]] | None = None,
    timeout_s: float = TEST_PROCESS_TIMEOUT_S,
) -> None:
    """Poll a zero-arg callable until truthy, failing fast if a subprocess exits."""
    assert callable(predicate)
    deadline = time.monotonic() + timeout_s
    while True:
        if predicate():
            return
        for proc in procs or ():
            if proc.poll() is not None:
                stdout, stderr = proc.communicate(timeout=TEST_PROCESS_TIMEOUT_S)
                raise AssertionError(
                    f"subprocess exited early (rc={proc.returncode}): {stdout}{stderr}"
                )
        if time.monotonic() >= deadline:
            raise TimeoutError("timed out waiting for synchronized test condition")
        time.sleep(0.01)


def _orphan_temps(app: Path, target_name: str) -> list[str]:
    """Return any remaining temporary files derived from target_name."""
    return sorted(
        p.name
        for p in app.iterdir()
        if p.name.startswith(f"{target_name}.") and p.name != target_name
    )


def _run_make(
    app: Path,
    *args: str,
    env: dict[str, str],
    umask: int = 0o022,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    """Run make inside app with an explicit umask."""
    return subprocess.run(
        [
            "make",
            "--no-print-directory",
            "COMPILER_VERSION=stub-cc",
            *args,
        ],
        cwd=app,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        umask=umask,
    )


def _spawn_make(
    app: Path,
    *args: str,
    env: dict[str, str],
    umask: int = 0o022,
) -> subprocess.Popen[str]:
    """Launch make in its own session so signals and cleanup are bounded."""
    return subprocess.Popen(
        [
            "make",
            "--no-print-directory",
            "COMPILER_VERSION=stub-cc",
            *args,
        ],
        cwd=app,
        env={**env, "LC_ALL": "C"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        umask=umask,
    )


def _terminate_make(proc: subprocess.Popen[str]) -> None:
    """Require SIGTERM at make or a recipe termination reported by make."""
    os.killpg(proc.pid, signal.SIGTERM)
    stdout, stderr = proc.communicate(timeout=TEST_PROCESS_TIMEOUT_S)
    assert proc.returncode == -signal.SIGTERM or (
        proc.returncode == 2 and ("Terminated" in stderr or "Error 143" in stderr)
    ), (proc.returncode, stdout, stderr)


def _cleanup_procs(procs: list[subprocess.Popen[str]]) -> None:
    """Terminate and reap any still-running test subprocesses."""
    for proc in procs:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


def test_common_mk_build_config_concurrent_writers_mtime_and_signal(
    tmp_path: Path,
) -> None:
    """BUILD_CONFIG_FILE uses distinct temps, preserves mtime, mode, and cleans up."""
    if shutil.which("make") is None or shutil.which("mktemp") is None:
        pytest.skip("requires make and mktemp")
    real_cmp = shutil.which("cmp")
    assert real_cmp is not None

    app = _make_fixture_app(tmp_path)
    target = app / ".frost-build-config.bin"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sync_dir = tmp_path / "sync"
    sync_dir.mkdir()

    # Wrap cmp so two concurrent writers pause while BOTH temporary files exist.
    _write_executable(
        bin_dir / "cmp",
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        "from pathlib import Path\n"
        f"{WRITER_HANDSHAKE}\n"
        f"real_cmp = {real_cmp!r}\n"
        "sync_dir = Path(os.environ['TEST_SYNC_DIR'])\n"
        "tag = os.environ.get('TEST_WRITER_TAG', '')\n"
        "tmp_arg = next((a for a in sys.argv[1:] if '.frost-build-config.bin.' in a), '')\n"
        "if tag and tmp_arg:\n"
        "    tmp_path = Path(tmp_arg).resolve()\n"
        "    assert tmp_path.is_file(), f'missing temp {tmp_path}'\n"
        "    wait_for_release(sync_dir, tag, str(tmp_path))\n"
        "os.execv(real_cmp, [real_cmp, *sys.argv[1:]])\n",
    )

    alpha_flag = "-DPAYLOAD_ALPHA_11111111"
    beta_flag = "-DPAYLOAD_BETA_22222222"
    procs: list[subprocess.Popen[str]] = []
    try:
        procs.append(
            _spawn_make(
                app,
                f"EXTRA_CFLAGS={alpha_flag}",
                ".frost-build-config.bin",
                env=_clean_make_env(
                    bin_dir, TEST_SYNC_DIR=str(sync_dir), TEST_WRITER_TAG="alpha"
                ),
                umask=0o022,
            )
        )
        procs.append(
            _spawn_make(
                app,
                f"EXTRA_CFLAGS={beta_flag}",
                ".frost-build-config.bin",
                env=_clean_make_env(
                    bin_dir, TEST_SYNC_DIR=str(sync_dir), TEST_WRITER_TAG="beta"
                ),
                umask=0o022,
            )
        )
        ready_alpha = sync_dir / "ready_alpha"
        ready_beta = sync_dir / "ready_beta"
        _wait_for(lambda: ready_alpha.is_file() and ready_beta.is_file(), procs=procs)
        tmp_alpha = Path(ready_alpha.read_text(encoding="utf-8"))
        tmp_beta = Path(ready_beta.read_text(encoding="utf-8"))
        assert tmp_alpha != tmp_beta
        assert tmp_alpha.parent == app and tmp_beta.parent == app
        assert "$$" not in tmp_alpha.name and "$$" not in tmp_beta.name
        assert tmp_alpha.is_file() and tmp_beta.is_file()
        alpha_payload = tmp_alpha.read_text(encoding="utf-8")
        beta_payload = tmp_beta.read_text(encoding="utf-8")
        assert alpha_flag in alpha_payload and beta_flag not in alpha_payload
        assert beta_flag in beta_payload and alpha_flag not in beta_payload

        (sync_dir / "release").touch()
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=TEST_PROCESS_TIMEOUT_S)
            assert proc.returncode == 0, stdout + stderr
    finally:
        (sync_dir / "release").touch()
        _cleanup_procs(procs)

    assert _orphan_temps(app, ".frost-build-config.bin") == []
    final_text = target.read_text(encoding="utf-8")
    assert final_text in (alpha_payload, beta_payload)
    assert stat.S_IMODE(target.stat().st_mode) == 0o644

    # Serial equal-content repeat must preserve mtime; changed content replaces it.
    winner_flag = alpha_flag if final_text == alpha_payload else beta_flag
    other_flag = beta_flag if winner_flag == alpha_flag else alpha_flag
    other_payload = beta_payload if winner_flag == alpha_flag else alpha_payload
    pinned_ns = 1_700_000_000_000_000_000
    os.utime(target, ns=(pinned_ns, pinned_ns))

    plain_env = _clean_make_env()
    repeat = _run_make(
        app,
        f"EXTRA_CFLAGS={winner_flag}",
        ".frost-build-config.bin",
        env=plain_env,
        umask=0o022,
    )
    assert repeat.returncode == 0, repeat.stdout + repeat.stderr
    assert target.read_text(encoding="utf-8") == final_text
    assert target.stat().st_mtime_ns == pinned_ns
    assert _orphan_temps(app, ".frost-build-config.bin") == []

    # Respects a stricter umask when rewriting target.
    changed = _run_make(
        app,
        f"EXTRA_CFLAGS={other_flag}",
        ".frost-build-config.bin",
        env=plain_env,
        umask=0o027,
    )
    assert changed.returncode == 0, changed.stdout + changed.stderr
    assert target.read_text(encoding="utf-8") == other_payload
    assert target.stat().st_mtime_ns > pinned_ns
    assert stat.S_IMODE(target.stat().st_mode) == 0o640

    # Signal mid-recipe cleans up its temporary file and preserves existing output.
    sig_sync = tmp_path / "sig_sync"
    sig_sync.mkdir()
    sentinel = "old-config-sentinel\n"
    target.write_text(sentinel, encoding="utf-8")
    sig_procs: list[subprocess.Popen[str]] = []
    try:
        proc = _spawn_make(
            app,
            "EXTRA_CFLAGS=-DPAYLOAD_SIGNAL_33333333",
            ".frost-build-config.bin",
            env=_clean_make_env(
                bin_dir, TEST_SYNC_DIR=str(sig_sync), TEST_WRITER_TAG="sig"
            ),
        )
        sig_procs.append(proc)
        ready_sig = sig_sync / "ready_sig"
        _wait_for(ready_sig.is_file, procs=sig_procs)
        live_tmp = Path(ready_sig.read_text(encoding="utf-8"))
        assert live_tmp.is_file()
        _terminate_make(proc)
    finally:
        _cleanup_procs(sig_procs)

    assert not live_tmp.exists()
    assert _orphan_temps(app, ".frost-build-config.bin") == []
    assert target.read_text(encoding="utf-8") == sentinel

    readonly = _run_make(
        app,
        f"EXTRA_CFLAGS={winner_flag}",
        target.name,
        env=plain_env,
        umask=0o200,
    )
    assert readonly.returncode == 0, readonly.stdout + readonly.stderr
    assert target.read_text(encoding="utf-8") == final_text
    assert stat.S_IMODE(target.stat().st_mode) == 0o466
    assert _orphan_temps(app, target.name) == []


def test_common_mk_dependency_file_atomic_overlap_mtime_and_failure(
    tmp_path: Path,
) -> None:
    """Dependency generation uses unique temps, preserves target/mtime, and cleans up."""
    if shutil.which("make") is None or shutil.which("mktemp") is None:
        pytest.skip("requires make and mktemp")

    app = _make_fixture_app(tmp_path)
    deps_file = app / ".frost-deps.o"
    elf_file = app / "sw.elf"
    sync_dir = tmp_path / "sync_deps"
    sync_dir.mkdir()
    link_log = tmp_path / "link.log"

    stub_cc = _write_executable(
        tmp_path / "stub_cc.py",
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        "from pathlib import Path\n"
        f"{WRITER_HANDSHAKE}\n"
        "args = sys.argv[1:]\n"
        "if '--version' in args:\n"
        "    print('stub-cc 1.0')\n"
        "    sys.exit(0)\n"
        "if '-MM' in args:\n"
        "    mt = args[args.index('-MT') + 1]\n"
        "    mode = os.environ.get('TEST_CC_MODE', 'ok')\n"
        "    tag = os.environ.get('TEST_WRITER_TAG', '')\n"
        "    payload = os.environ.get('TEST_DEPS_PAYLOAD', f'{mt}: main.c\\n')\n"
        "    sys.stdout.write(payload)\n"
        "    sys.stdout.flush()\n"
        "    if tag:\n"
        "        sync_dir = Path(os.environ['TEST_SYNC_DIR'])\n"
        "        tmps = sorted(p for p in Path.cwd().iterdir() if p.name.startswith('.frost-deps.o.'))\n"
        "        assert tmps, 'expected live temp file for .frost-deps.o'\n"
        "        wait_for_release(sync_dir, tag, '\\n'.join(str(p) for p in tmps))\n"
        "    if mode == 'fail':\n"
        "        sys.exit(2)\n"
        "    sys.exit(0)\n"
        "out = Path(args[args.index('-o') + 1])\n"
        f"with open({str(link_log)!r}, 'a', encoding='utf-8') as log:\n"
        "    log.write(f'link:{out.name}\\n')\n"
        "out.write_text('elf-image\\n', encoding='utf-8')\n",
    )

    # Pre-create .frost-build-config.bin so concurrent sw.elf builds enter the dep rule.
    pre = _run_make(
        app,
        f"CC={stub_cc}",
        ".frost-build-config.bin",
        env=_clean_make_env(),
    )
    assert pre.returncode == 0, pre.stdout + pre.stderr

    payload_alpha = "sw.elf: main.c alpha.h\nalpha.h:\n"
    payload_beta = "sw.elf: main.c beta.h\nbeta.h:\n"
    procs: list[subprocess.Popen[str]] = []
    try:
        procs.append(
            _spawn_make(
                app,
                f"CC={stub_cc}",
                "sw.elf",
                env=_clean_make_env(
                    TEST_SYNC_DIR=str(sync_dir),
                    TEST_WRITER_TAG="alpha",
                    TEST_DEPS_PAYLOAD=payload_alpha,
                ),
            )
        )
        procs.append(
            _spawn_make(
                app,
                f"CC={stub_cc}",
                "sw.elf",
                env=_clean_make_env(
                    TEST_SYNC_DIR=str(sync_dir),
                    TEST_WRITER_TAG="beta",
                    TEST_DEPS_PAYLOAD=payload_beta,
                ),
            )
        )
        ready_alpha = sync_dir / "ready_alpha"
        ready_beta = sync_dir / "ready_beta"
        _wait_for(lambda: ready_alpha.is_file() and ready_beta.is_file(), procs=procs)
        live_temps = _orphan_temps(app, ".frost-deps.o")
        assert len(live_temps) == 2
        assert all("$$" not in name for name in live_temps)

        (sync_dir / "release").touch()
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=TEST_PROCESS_TIMEOUT_S)
            assert proc.returncode == 0, stdout + stderr
    finally:
        (sync_dir / "release").touch()
        _cleanup_procs(procs)

    assert _orphan_temps(app, ".frost-deps.o") == []
    final_deps = deps_file.read_text(encoding="utf-8")
    assert final_deps in (payload_alpha, payload_beta)
    assert stat.S_IMODE(deps_file.stat().st_mode) == 0o644
    assert elf_file.is_file()

    # Serial repeat with identical dependency output preserves .frost-deps.o mtime.
    pinned_ns = 1_700_000_000_000_000_000
    os.utime(deps_file, ns=(pinned_ns, pinned_ns))
    elf_file.unlink()
    repeat = _run_make(
        app,
        f"CC={stub_cc}",
        "sw.elf",
        env=_clean_make_env(TEST_DEPS_PAYLOAD=final_deps),
    )
    assert repeat.returncode == 0, repeat.stdout + repeat.stderr
    assert deps_file.read_text(encoding="utf-8") == final_deps
    assert deps_file.stat().st_mtime_ns == pinned_ns
    assert _orphan_temps(app, ".frost-deps.o") == []

    # Failing -MM must skip linking, preserve old .frost-deps.o, and leave no temp.
    sentinel = "sw.elf: main.c sentinel.h\nsentinel.h:\n"
    deps_file.write_text(sentinel, encoding="utf-8")
    elf_file.unlink()
    link_log.write_text("", encoding="utf-8")
    failed = _run_make(
        app,
        f"CC={stub_cc}",
        "sw.elf",
        env=_clean_make_env(TEST_CC_MODE="fail", TEST_DEPS_PAYLOAD="corrupt-partial"),
    )
    assert failed.returncode != 0
    assert link_log.read_text(encoding="utf-8") == ""
    assert not elf_file.exists()
    assert deps_file.read_text(encoding="utf-8") == sentinel
    assert _orphan_temps(app, ".frost-deps.o") == []

    # Signal during -MM must clean up temp file and preserve old .frost-deps.o.
    sig_sync = tmp_path / "sig_deps"
    sig_sync.mkdir()
    sig_procs: list[subprocess.Popen[str]] = []
    try:
        proc = _spawn_make(
            app,
            f"CC={stub_cc}",
            "sw.elf",
            env=_clean_make_env(
                TEST_SYNC_DIR=str(sig_sync),
                TEST_WRITER_TAG="sig",
                TEST_DEPS_PAYLOAD="partial-before-signal\n",
            ),
        )
        sig_procs.append(proc)
        _wait_for((sig_sync / "ready_sig").is_file, procs=sig_procs)
        assert len(_orphan_temps(app, ".frost-deps.o")) == 1
        _terminate_make(proc)
    finally:
        _cleanup_procs(sig_procs)

    assert _orphan_temps(app, ".frost-deps.o") == []
    assert deps_file.read_text(encoding="utf-8") == sentinel

    stable_deps = "sw.elf: main.c\n"
    readonly = _run_make(
        app,
        "-o",
        ".frost-build-config.bin",
        f"CC={stub_cc}",
        "sw.elf",
        env=_clean_make_env(TEST_DEPS_PAYLOAD=stable_deps),
        umask=0o200,
    )
    assert readonly.returncode == 0, readonly.stdout + readonly.stderr
    assert deps_file.read_text(encoding="utf-8") == stable_deps
    assert stat.S_IMODE(deps_file.stat().st_mode) == 0o466
    assert _orphan_temps(app, deps_file.name) == []


def _ddr_image_fixture(tmp_path: Path) -> tuple[Path, Path]:
    """Create a minimal ELF and an objcopy stub for image-rule tests."""
    app = _make_fixture_app(tmp_path)
    (app / "sw.elf").write_text("dummy-elf\n", encoding="utf-8")

    stub_objcopy = _write_executable(
        tmp_path / "stub_objcopy.py",
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        "from pathlib import Path\n"
        f"{WRITER_HANDSHAKE}\n"
        "out_path = Path(sys.argv[-1])\n"
        "mode = os.environ.get('TEST_OBJCOPY_MODE', 'ok')\n"
        "payload_hex = os.environ.get('TEST_PAYLOAD_HEX', '')\n"
        "payload_text = os.environ.get('TEST_PAYLOAD_TEXT', '')\n"
        "if payload_hex:\n"
        "    out_path.write_bytes(bytes.fromhex(payload_hex))\n"
        "elif payload_text:\n"
        "    out_path.write_text(payload_text, encoding='utf-8')\n"
        "else:\n"
        "    out_path.write_bytes(b'')\n"
        "tag = os.environ.get('TEST_WRITER_TAG', '')\n"
        "if tag:\n"
        "    sync_dir = Path(os.environ['TEST_SYNC_DIR'])\n"
        "    wait_for_release(sync_dir, tag, str(out_path.resolve()))\n"
        "if mode == 'fail':\n"
        "    sys.exit(3)\n",
    )

    return app, stub_objcopy


def test_common_mk_ddr_mem_atomic_overlap_failure_and_signal(
    tmp_path: Path,
) -> None:
    """DDR image rules publish atomically with unique temps and clean up on errors."""
    if shutil.which("make") is None or shutil.which("mktemp") is None:
        pytest.skip("requires make and mktemp")

    app, stub_objcopy = _ddr_image_fixture(tmp_path)
    ddr_mem = app / "sw_ddr.mem"

    # 1. Two synchronized writers on sw_ddr.mem with disjoint payloads.
    sync_mem = tmp_path / "sync_mem"
    sync_mem.mkdir()
    mem_alpha = "@00000000\nAAAAAAAA 11111111\n"
    mem_beta = "@00000000\nBBBBBBBB 22222222\n"
    procs: list[subprocess.Popen[str]] = []
    try:
        procs.append(
            _spawn_make(
                app,
                "-o",
                "sw.elf",
                f"OBJCOPY={stub_objcopy}",
                "sw_ddr.mem",
                env=_clean_make_env(
                    TEST_SYNC_DIR=str(sync_mem),
                    TEST_WRITER_TAG="alpha",
                    TEST_PAYLOAD_TEXT=mem_alpha,
                ),
            )
        )
        procs.append(
            _spawn_make(
                app,
                "-o",
                "sw.elf",
                f"OBJCOPY={stub_objcopy}",
                "sw_ddr.mem",
                env=_clean_make_env(
                    TEST_SYNC_DIR=str(sync_mem),
                    TEST_WRITER_TAG="beta",
                    TEST_PAYLOAD_TEXT=mem_beta,
                ),
            )
        )
        ready_alpha = sync_mem / "ready_alpha"
        ready_beta = sync_mem / "ready_beta"
        _wait_for(lambda: ready_alpha.is_file() and ready_beta.is_file(), procs=procs)
        tmp_a = Path(ready_alpha.read_text(encoding="utf-8"))
        tmp_b = Path(ready_beta.read_text(encoding="utf-8"))
        assert tmp_a != tmp_b
        assert tmp_a.parent == app and tmp_b.parent == app
        assert "$$" not in tmp_a.name and "$$" not in tmp_b.name
        assert tmp_a.is_file() and tmp_b.is_file()

        (sync_mem / "release").touch()
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=TEST_PROCESS_TIMEOUT_S)
            assert proc.returncode == 0, stdout + stderr
    finally:
        (sync_mem / "release").touch()
        _cleanup_procs(procs)

    assert _orphan_temps(app, "sw_ddr.mem") == []
    assert ddr_mem.read_text(encoding="utf-8") in (mem_alpha, mem_beta)
    assert stat.S_IMODE(ddr_mem.stat().st_mode) == 0o644

    # 2. Empty section fallback on sw_ddr.mem emits one zero word.
    ddr_mem.unlink()
    empty_mem = _run_make(
        app,
        "-o",
        "sw.elf",
        f"OBJCOPY={stub_objcopy}",
        "sw_ddr.mem",
        env=_clean_make_env(),
    )
    assert empty_mem.returncode == 0, empty_mem.stdout + empty_mem.stderr
    assert ddr_mem.read_text(encoding="utf-8") == "00000000\n"

    # 3. Failing objcopy and SIGTERM preserve old sw_ddr.mem and leave zero orphans.
    sentinel_mem = "@00000000\nCAFEBABE\n"
    ddr_mem.write_text(sentinel_mem, encoding="utf-8")
    os.utime(ddr_mem, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    failed_mem = _run_make(
        app,
        "-B",
        "-o",
        "sw.elf",
        f"OBJCOPY={stub_objcopy}",
        "sw_ddr.mem",
        env=_clean_make_env(
            TEST_OBJCOPY_MODE="fail", TEST_PAYLOAD_TEXT="corrupt-partial\n"
        ),
    )
    assert failed_mem.returncode != 0
    assert ddr_mem.read_text(encoding="utf-8") == sentinel_mem
    assert _orphan_temps(app, "sw_ddr.mem") == []

    sig_mem = tmp_path / "sig_mem"
    sig_mem.mkdir()
    sig_procs: list[subprocess.Popen[str]] = []
    try:
        proc = _spawn_make(
            app,
            "-B",
            "-o",
            "sw.elf",
            f"OBJCOPY={stub_objcopy}",
            "sw_ddr.mem",
            env=_clean_make_env(
                TEST_SYNC_DIR=str(sig_mem),
                TEST_WRITER_TAG="sig",
                TEST_PAYLOAD_TEXT="before-signal\n",
            ),
        )
        sig_procs.append(proc)
        _wait_for((sig_mem / "ready_sig").is_file, procs=sig_procs)
        live_tmp = Path((sig_mem / "ready_sig").read_text(encoding="utf-8"))
        assert live_tmp.is_file()
        _terminate_make(proc)
    finally:
        _cleanup_procs(sig_procs)

    assert not live_tmp.exists()
    assert ddr_mem.read_text(encoding="utf-8") == sentinel_mem
    assert _orphan_temps(app, "sw_ddr.mem") == []

    readonly = _run_make(
        app,
        "-B",
        "-o",
        "sw.elf",
        f"OBJCOPY={stub_objcopy}",
        ddr_mem.name,
        env=_clean_make_env(),
        umask=0o200,
    )
    assert readonly.returncode == 0, readonly.stdout + readonly.stderr
    assert ddr_mem.read_text(encoding="utf-8") == "00000000\n"
    assert stat.S_IMODE(ddr_mem.stat().st_mode) == 0o466


def test_common_mk_ddr_text_atomic_overlap_failure_and_signal(tmp_path: Path) -> None:
    """DDR text and binary products preserve their contents on failure."""
    if any(shutil.which(tool) is None for tool in ("make", "mktemp", "xxd", "awk")):
        pytest.skip("requires make, mktemp, xxd and awk")

    app, stub_objcopy = _ddr_image_fixture(tmp_path)
    ddr_txt = app / "sw_ddr.txt"
    ddr_bin = app / "sw_ddr.bin"
    sync_txt = tmp_path / "sync_txt"
    sync_txt.mkdir()
    # Two disjoint 8-byte little-endian binary payloads.
    hex_alpha = "78563412f0debc9a"
    hex_beta = "1122334455667788"
    txt_alpha = "12345678\n9abcdef0\n"
    txt_beta = "44332211\n88776655\n"
    txt_procs: list[subprocess.Popen[str]] = []
    try:
        txt_procs.append(
            _spawn_make(
                app,
                "-o",
                "sw.elf",
                f"OBJCOPY={stub_objcopy}",
                "sw_ddr.txt",
                env=_clean_make_env(
                    TEST_SYNC_DIR=str(sync_txt),
                    TEST_WRITER_TAG="alpha",
                    TEST_PAYLOAD_HEX=hex_alpha,
                ),
                umask=0o027,
            )
        )
        txt_procs.append(
            _spawn_make(
                app,
                "-o",
                "sw.elf",
                f"OBJCOPY={stub_objcopy}",
                "sw_ddr.txt",
                env=_clean_make_env(
                    TEST_SYNC_DIR=str(sync_txt),
                    TEST_WRITER_TAG="beta",
                    TEST_PAYLOAD_HEX=hex_beta,
                ),
                umask=0o027,
            )
        )
        _wait_for(
            lambda: (
                (sync_txt / "ready_alpha").is_file()
                and (sync_txt / "ready_beta").is_file()
            ),
            procs=txt_procs,
        )
        bin_a = Path((sync_txt / "ready_alpha").read_text(encoding="utf-8"))
        bin_b = Path((sync_txt / "ready_beta").read_text(encoding="utf-8"))
        assert bin_a != bin_b
        assert "$$" not in bin_a.name and "$$" not in bin_b.name
        assert len(_orphan_temps(app, "sw_ddr.txt")) == 2

        (sync_txt / "release").touch()
        for proc in txt_procs:
            stdout, stderr = proc.communicate(timeout=TEST_PROCESS_TIMEOUT_S)
            assert proc.returncode == 0, stdout + stderr
    finally:
        (sync_txt / "release").touch()
        _cleanup_procs(txt_procs)

    assert _orphan_temps(app, "sw_ddr.bin") == []
    assert _orphan_temps(app, "sw_ddr.txt") == []
    assert ddr_txt.read_text(encoding="utf-8") in (txt_alpha, txt_beta)
    assert ddr_bin.read_bytes() in (bytes.fromhex(hex_alpha), bytes.fromhex(hex_beta))
    assert stat.S_IMODE(ddr_txt.stat().st_mode) == 0o640
    assert stat.S_IMODE(ddr_bin.stat().st_mode) == 0o640

    # Failing xxd must fail the rule, leave old sw_ddr.txt/sw_ddr.bin intact, and clean up.
    bad_bin_dir = tmp_path / "bad_xxd"
    bad_bin_dir.mkdir()
    _write_executable(bad_bin_dir / "xxd", "#!/bin/sh\nexit 7\n")
    sentinel_txt = "deadbeef\n"
    sentinel_bin = b"\xef\xbe\xad\xde"
    ddr_txt.write_text(sentinel_txt, encoding="utf-8")
    ddr_bin.write_bytes(sentinel_bin)
    os.utime(ddr_txt, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    failed_xxd = _run_make(
        app,
        "-B",
        "-o",
        "sw.elf",
        f"OBJCOPY={stub_objcopy}",
        "sw_ddr.txt",
        env=_clean_make_env(bad_bin_dir, TEST_PAYLOAD_HEX=hex_alpha),
    )
    assert failed_xxd.returncode != 0
    assert ddr_txt.read_text(encoding="utf-8") == sentinel_txt
    assert ddr_bin.read_bytes() == sentinel_bin
    assert _orphan_temps(app, "sw_ddr.bin") == []
    assert _orphan_temps(app, "sw_ddr.txt") == []

    # Empty section fallback on sw_ddr.txt emits an empty file.
    ddr_txt.unlink()
    empty_txt = _run_make(
        app,
        "-o",
        "sw.elf",
        f"OBJCOPY={stub_objcopy}",
        "sw_ddr.txt",
        env=_clean_make_env(),
    )
    assert empty_txt.returncode == 0, empty_txt.stdout + empty_txt.stderr
    assert ddr_txt.read_bytes() == b""
    assert ddr_bin.read_bytes() == b""
    assert _orphan_temps(app, "sw_ddr.bin") == []
    assert _orphan_temps(app, "sw_ddr.txt") == []

    # SIGTERM mid-recipe on sw_ddr.txt cleans up all temps and preserves old files.
    sig_txt = tmp_path / "sig_txt"
    sig_txt.mkdir()
    ddr_txt.write_text(sentinel_txt, encoding="utf-8")
    ddr_bin.write_bytes(sentinel_bin)
    os.utime(ddr_txt, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    sig_txt_procs: list[subprocess.Popen[str]] = []
    try:
        proc = _spawn_make(
            app,
            "-B",
            "-o",
            "sw.elf",
            f"OBJCOPY={stub_objcopy}",
            "sw_ddr.txt",
            env=_clean_make_env(
                TEST_SYNC_DIR=str(sig_txt),
                TEST_WRITER_TAG="sig",
                TEST_PAYLOAD_HEX=hex_alpha,
            ),
        )
        sig_txt_procs.append(proc)
        _wait_for((sig_txt / "ready_sig").is_file, procs=sig_txt_procs)
        assert len(_orphan_temps(app, "sw_ddr.bin")) == 1
        assert len(_orphan_temps(app, "sw_ddr.txt")) == 1
        _terminate_make(proc)
    finally:
        _cleanup_procs(sig_txt_procs)

    assert ddr_txt.read_text(encoding="utf-8") == sentinel_txt
    assert ddr_bin.read_bytes() == sentinel_bin
    assert _orphan_temps(app, "sw_ddr.bin") == []
    assert _orphan_temps(app, "sw_ddr.txt") == []

    readonly = _run_make(
        app,
        "-B",
        "-o",
        "sw.elf",
        f"OBJCOPY={stub_objcopy}",
        ddr_txt.name,
        env=_clean_make_env(TEST_PAYLOAD_HEX=hex_alpha),
        umask=0o200,
    )
    assert readonly.returncode == 0, readonly.stdout + readonly.stderr
    assert ddr_txt.read_text(encoding="utf-8") == txt_alpha
    assert ddr_bin.read_bytes() == bytes.fromhex(hex_alpha)
    assert stat.S_IMODE(ddr_txt.stat().st_mode) == 0o466
    assert stat.S_IMODE(ddr_bin.stat().st_mode) == 0o466
    assert _orphan_temps(app, ddr_bin.name) == []
    assert _orphan_temps(app, ddr_txt.name) == []

    # Ensure sw/common/common.mk itself contains no single-quoted literal $$$$ temps.
    common_text = COMMON_MK.read_text(encoding="utf-8")
    assert ".$$$$.tmp" not in common_text


def test_common_mk_bram_text_preserves_previous_image_on_converter_error(
    tmp_path: Path,
) -> None:
    """Publish BRAM hex only when both conversion commands succeed."""
    if any(shutil.which(tool) is None for tool in ("make", "mktemp", "xxd", "awk")):
        pytest.skip("requires make, mktemp, xxd and awk")

    app = _make_fixture_app(tmp_path)
    (app / "sw.bin").write_bytes(bytes.fromhex("78563412f0debc9a"))
    target = app / "sw.txt"
    old_image = "deadbeef\n"
    target.write_text(old_image, encoding="utf-8")
    pinned_ns = 1_700_000_000_000_000_000
    os.utime(target, ns=(pinned_ns, pinned_ns))
    bad_bin = tmp_path / "bad_xxd"
    bad_bin.mkdir()
    _write_executable(bad_bin / "xxd", "#!/bin/sh\nprintf 'partial\\n'\nexit 7\n")

    failed = _run_make(
        app, "-B", "-o", "sw.bin", target.name, env=_clean_make_env(bad_bin)
    )
    assert failed.returncode != 0, failed.stdout + failed.stderr
    assert target.read_text(encoding="utf-8") == old_image
    assert target.stat().st_mtime_ns == pinned_ns
    assert _orphan_temps(app, target.name) == []

    good = _run_make(
        app, "-B", "-o", "sw.bin", target.name, env=_clean_make_env(), umask=0o027
    )
    assert good.returncode == 0, good.stdout + good.stderr
    assert target.read_text(encoding="utf-8") == "12345678\n9abcdef0\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert _orphan_temps(app, target.name) == []

    target.unlink()
    target.mkdir()
    failed = _run_make(app, "-B", "-o", "sw.bin", target.name, env=_clean_make_env())
    assert failed.returncode != 0, failed.stdout + failed.stderr
    assert not list(target.iterdir())
    assert _orphan_temps(app, target.name) == []


def _link_bounds(app: str, *args: str) -> list[str]:
    """Return the __frost_ddr_usable_bytes values an app's link would get."""
    result = subprocess.run(
        [
            "make",
            "--no-print-directory",
            "--eval",
            'print-flags: ; @echo "$(LDFLAGS) $(LINK_FLAGS)"',
            "print-flags",
            *args,
        ],
        cwd=REPO_ROOT / "sw/apps" / app,
        env=_clean_make_env(),
        capture_output=True,
        text=True,
        check=True,
        timeout=TEST_PROCESS_TIMEOUT_S,
    )
    return re.findall(r"__frost_ddr_usable_bytes=(\w+)", result.stdout)


# One program of each build: common.mk, standalone_asm.mk and coremark_pro.
RVY_ARGS = ("FROST_RVY=1", "FROST_RVY_HYBRID=1")


@pytest.mark.parametrize(
    ("args", "common", "other"),
    [
        ((), ["0x40000000"], []),
        (RVY_ARGS, ["0x3f800000"], ["0x3f800000"]),
        (("FROST_RVY=1", "FROST_PURECAP=1", "FROST_RVY_LLVM=/none"),)
        + (["0x3f800000"], ["0x3f800000"]),
        ((*RVY_ARGS, "FROST_RVY_EXTERNAL_TAGS=1"), ["0x40000000"], []),
        # A 2 GiB bank's default 1 GiB window lies below its table; the whole
        # bank does not.
        ((*RVY_ARGS, "FROST_DDR_CAPACITY_LOG2_BYTES=31"),)
        + (["0x40000000"], ["0x40000000"]),
        (
            (
                *RVY_ARGS,
                "FROST_DDR_CAPACITY_LOG2_BYTES=31",
                "FROST_SIM_DDR_BYTES=2147483648",
            ),
            ["0x40000000"],
            ["0x7f000000"],
        ),
        ((*RVY_ARGS, "FROST_SIM_DDR_BYTES=67108864"),) + (["0x4000000"], ["67108864"]),
        (("FROST_SIM_DDR_BYTES=67108864",), ["0x4000000"], ["67108864"]),
    ],
    ids=[
        "off",
        "hybrid",
        "purecap",
        "external-tags",
        "2g",
        "2g-model",
        "short-model",
        "off-model",
    ],
)
def test_rvy_links_end_below_the_tag_table(
    args: tuple[str, ...], common: list[str], other: list[str]
) -> None:
    """Every bare-metal link window ends below an RVY design's tag table."""
    assert _link_bounds("hello_world", *args) == common
    if "FROST_PURECAP=1" not in args:
        # The assembly and CoreMark-PRO builds keep a simulation's size as it
        # was given, and without one the linker script's own window.
        bounds = _link_bounds("c_ext_test", *args)
        assert [int(v, 0) for v in bounds] == [int(v, 0) for v in other]
        bounds = _link_bounds("coremark_pro", *args)
        assert [int(v, 0) for v in bounds] == [int(v, 0) for v in other]


@pytest.mark.parametrize("hybrid", ("", "0", "1", "2"))
def test_purecap_assembly_names_the_hybrid_design(hybrid: str) -> None:
    """Enable YMODESWY and its reset path together in a hybrid build."""
    command = ["make", "--no-print-directory"]
    command += ["--eval", 'print-as: ; @echo "$(AS) $(ARCH)"', "print-as"]
    command += ["FROST_PURECAP=1", "FROST_RVY_LLVM=/none"]
    if hybrid:
        command.append(f"FROST_PURECAP_HYBRID={hybrid}")
    result = subprocess.run(
        command,
        cwd=REPO_ROOT / "sw/apps/rv64_amo_test",
        env=_clean_make_env(),
        capture_output=True,
        text=True,
        timeout=TEST_PROCESS_TIMEOUT_S,
    )
    if hybrid == "2":
        assert result.returncode != 0
        assert "FROST_PURECAP_HYBRID must be 0 or 1" in result.stderr
        return
    assert result.returncode == 0, result.stdout + result.stderr
    flags = result.stdout.split()
    assert "-Wa,--defsym,FROST_PURECAP=1" in flags
    assert ("-Wa,--defsym,FROST_PURECAP_HYBRID=1" in flags) == (hybrid == "1")
    assert flags[-1].endswith("_zyhybrid") == (hybrid == "1")


def test_rvy_link_bound_on_the_whole_2g_bank() -> None:
    """Linking all 2 GiB of an RVY board stops at the table's 16 MiB."""
    assert _link_bounds(
        "hello_world",
        *RVY_ARGS,
        "FROST_DDR_CAPACITY_LOG2_BYTES=31",
        "FROST_DDR_USABLE_LOG2_BYTES=31",
    ) == ["0x7f000000"]


@pytest.mark.parametrize("app", ("hello_world", "c_ext_test", "coremark_pro"))
@pytest.mark.parametrize("rvy_args", ((), RVY_ARGS), ids=("off", "hybrid"))
def test_unsupported_512m_ddr_capacity_is_refused(
    app: str, rvy_args: tuple[str, ...]
) -> None:
    """common.mk and frost_default_window_bytes refuse 512 MiB with one message."""
    result = subprocess.run(
        [
            "make",
            "--no-print-directory",
            "--eval",
            'print-flags: ; @echo "$(LDFLAGS) $(LINK_FLAGS)"',
            "print-flags",
            *rvy_args,
            "FROST_DDR_CAPACITY_LOG2_BYTES=29",
        ],
        cwd=REPO_ROOT / "sw/apps" / app,
        env=_clean_make_env(),
        capture_output=True,
        text=True,
        timeout=TEST_PROCESS_TIMEOUT_S,
    )
    assert result.returncode != 0
    assert (
        "FROST_DDR_CAPACITY_LOG2_BYTES must be 30..37 (1..128 GiB; 512 MiB is unsupported)"
        in result.stderr
    )


@pytest.mark.skipif(
    shutil.which("riscv64-linux-gcc") is None, reason="needs the RISC-V toolchain"
)
def test_rvy_program_past_the_tag_table_does_not_link(tmp_path: Path) -> None:
    """A DDR object that reaches the table fails the link; below it, it fits."""
    app = _make_fixture_app(tmp_path)
    source = (
        'char big[SIZE] __attribute__((section(".ddr_bss")));\n'
        "int main(void) { return big[0]; }\n"
    )
    (app / "main.c").write_text(source, encoding="utf-8")
    for size, args, fits in (
        ("0x3F900000", (), True),
        ("0x3F900000", RVY_ARGS, False),
        ("0x3F700000", RVY_ARGS, True),
    ):
        # The program runs from DDR: low-BRAM code cannot address this far.
        result = _run_make(
            app,
            "sw.elf",
            "MEM_CONFIG=ddr",
            f"EXTRA_CFLAGS=-DSIZE={size}",
            *args,
            env=_clean_make_env(),
        )
        assert (result.returncode == 0) is fits, result.stdout + result.stderr
        if not fits:
            assert "DDR" in result.stderr and "overflow" in result.stderr
            continue
        symbols = subprocess.run(
            ["riscv64-linux-nm", "sw.elf"],
            cwd=app,
            capture_output=True,
            text=True,
            check=True,
            timeout=TEST_PROCESS_TIMEOUT_S,
        ).stdout
        [heap_end] = re.findall(r"^(\w+) . _heap_end$", symbols, re.MULTILINE)
        assert int(heap_end, 16) == (0xBF800000 if args else 0xC0000000)


TAG_TABLE_FLAGS = ("-DFROST_RVY_TAG_TABLE=1", "-DFROST_TAG_GRANULE_BYTES=16")


@pytest.mark.parametrize(
    ("bits", "tag_table", "data_end"),
    [
        (30, False, 0xC0000000),
        (30, True, 0xBF800000),
        (31, False, 0x100000000),
        (31, True, 0xFF000000),
        (37, True, 0x2040000000),
    ],
)
def test_ddr_layout_header(bits: int, tag_table: bool, data_end: int) -> None:
    """ddr_layout.h ends data below the tag table and keeps the bank's raw end."""
    unit = f"""
#define FROST_DDR_CAPACITY_LOG2_BYTES {bits}
#include "sw/common/ddr_layout.h"
_Static_assert(FROST_DDR_DATA_END == {data_end:#x}ul, "data end");
_Static_assert(FROST_DDR_RAW_END == {0x80000000 + (1 << bits):#x}ul, "raw end");
"""
    flags = TAG_TABLE_FLAGS if tag_table else ()
    result = subprocess.run(
        ["cc", "-fsyntax-only", "-xc", *flags, "-"],
        cwd=REPO_ROOT,
        input=unit,
        capture_output=True,
        text=True,
        timeout=TEST_PROCESS_TIMEOUT_S,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("app", "source", "bits", "probes"),
    [
        (
            "pa_dma_test",
            "main.c",
            31,
            ("- 0x3000ul", "- 0x2000ul", "- 0x1000ul", "- 8u * sizeof(uint64_t)"),
        ),
        ("pa_nic_mmio_test", "main.c", 31, ("- 0x3000ul", "- 0x2000ul")),
        (
            "pa_nic_packet_test",
            "main.c",
            31,
            ("- 0x20000ul", "- 0x1f000ul", "- 0x10000ul", "- 0x8000ul"),
        ),
        ("pa_vm_fetch_test", "main.c", 31, ("- 4096ul",)),
        ("pa_width_test", "pa_width_test.c", 31, ("- 64ul", "- 128ul")),
        ("vm_test", "main.c", 32, ("- 4096ul", "- 8ul")),
        ("svpbmt_test", "main.c", 31, ("- 0x2000ul", "- 0x200000ul", "- 8ul")),
        ("pm_test", "main.c", 31, (";",)),
        ("vec_ldst", "main.c", 31, (";", "- 3 * 8 - 4")),
        ("vec_tile_lsu_test", "main.c", 30, ("- (unsigned long) (3u * m_e32 * 4u)",)),
    ],
)
def test_memory_end_probes_use_the_data_end(
    app: str, source: str, bits: int, probes: tuple[str, ...]
) -> None:
    """Each program that reaches for the end of memory takes it from the header."""
    # Mark the data end after the header is included; the program's own include
    # of the header then adds nothing.
    unit = f"""
#define FROST_DDR_CAPACITY_LOG2_BYTES {bits}
#include "../../common/ddr_layout.h"
#undef FROST_DDR_DATA_END
#define FROST_DDR_DATA_END usable_end
#include "{source}"
"""
    include = ("-I../../lib/include", "-I../vec_common", "-I.")
    result = subprocess.run(
        ["cc", "-E", "-P", "-xc", *include, *TAG_TABLE_FLAGS, "-"],
        cwd=REPO_ROOT / "sw/apps" / app,
        input=unit,
        capture_output=True,
        text=True,
        timeout=TEST_PROCESS_TIMEOUT_S,
    )
    assert result.returncode == 0, result.stderr
    body = " ".join(result.stdout.split())
    for probe in probes:
        assert re.search(rf"usable_end\)? ?{re.escape(probe)}", body), probe


@pytest.mark.parametrize(("bits", "refused"), [(30, True), (31, True), (32, False)])
def test_physical_limit_carry_needs_its_page_outside_the_tag_table(
    bits: int, refused: bool
) -> None:
    """The carry probe builds only where its page of DDR is not the tag table."""
    app = REPO_ROOT / "sw/apps/fetch_prefetch_physical_limit_carry"
    for flags in ((), TAG_TABLE_FLAGS):
        result = subprocess.run(
            [
                "cc",
                "-E",
                "-I../../lib/include",
                *flags,
                f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}",
                "main.c",
            ],
            cwd=app,
            capture_output=True,
            text=True,
            timeout=TEST_PROCESS_TIMEOUT_S,
        )
        if flags and refused:
            assert result.returncode != 0
            assert "capability tag table" in result.stderr
        else:
            assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("app", "defines", "refused"),
    [
        ("ddr_walk", (), False),
        ("ddr_walk", TAG_TABLE_FLAGS, True),
        ("ddr_walk", (*TAG_TABLE_FLAGS, "-DDDR_WALK_SIM"), False),
        ("x3_ecc_capture_order", (), False),
        ("x3_ecc_capture_order", TAG_TABLE_FLAGS, True),
    ],
)
def test_whole_ddr_diagnostics_refuse_a_tag_table(
    app: str, defines: tuple[str, ...], refused: bool
) -> None:
    """Diagnostics that reach the last line of DDR do not build over a tag table."""
    result = subprocess.run(
        ["cc", "-E", "-I../../lib/include", *defines, "main.c"],
        cwd=REPO_ROOT / "sw/apps" / app,
        capture_output=True,
        text=True,
        timeout=TEST_PROCESS_TIMEOUT_S,
    )
    if refused:
        assert result.returncode != 0
        assert "without RVY" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
