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

"""Check OpenSBI firmware dependencies and grouped image packing."""

from pathlib import Path
import os
import shutil
import subprocess

import pytest


def test_payload_stamp_tracks_counter_extensions(tmp_path: Path) -> None:
    """The payload reads cycle, time, instret and HPM counters 9 and 10."""
    root = Path(__file__).resolve().parents[1]
    makefile = root / "sw/apps/opensbi_smoke/Makefile"
    subprocess.run(
        ["make", "-f", str(makefile), ".config.stamp"],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"]},
        check=True,
        timeout=30,
    )
    stamp = (tmp_path / ".config.stamp").read_text()
    flags = stamp.split("cflags=", 1)[1].split()
    [arch] = [flag for flag in flags if flag.startswith("-march=")]
    assert {"zicntr", "zihpm"} <= set(arch.split("_"))


@pytest.mark.parametrize("board,vlen", [("x3", None), ("vcu118", 128)])
def test_parallel_image_targets_share_one_packer(
    tmp_path: Path, board: str, vlen: int | None
) -> None:
    """Build and regenerate sibling images with exactly one packer invocation."""
    root = Path(__file__).resolve().parents[1]
    shutil.copy2(root / "sw/apps/opensbi_smoke/Makefile", tmp_path / "Makefile")
    for name in ("payload.bin", "firmware.bin"):
        (tmp_path / name).touch()
    outputs = ("sw.mem", "sw.txt", "sw_ddr.mem", "sw_ddr.txt")
    vector_check = (
        "assert '--no-vector' in sys.argv and '--vlen' not in sys.argv\n"
        if vlen is None
        else "assert '--vector' in sys.argv\n"
        f"assert sys.argv[sys.argv.index('--vlen') + 1] == {str(vlen)!r}\n"
    )
    packer = tmp_path / "frost_boot_image.py"
    packer.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        f"assert sys.argv[sys.argv.index('--board') + 1] == {board!r}\n"
        + vector_check
        + "with Path('invocations').open('a') as log:\n"
        "    log.write('pack\\n')\n"
        f"for name in {outputs!r}:\n"
        "    Path(name).write_text('packed image\\n')\n"
    )
    command = [
        "make",
        "--no-print-directory",
        "-j2",
        "-o",
        "payload.bin",
        "-o",
        str(tmp_path / "firmware.bin"),
        f"FROST_ROOT={root}",
        f"FROST_LINUX_BOARD={board}",
        f"FROST_LINUX_VECTOR={int(vlen is not None)}",
        f"FROST_LINUX_VLEN={vlen or ''}",
        f"FW_BIN={tmp_path / 'firmware.bin'}",
        f"BOARD_DIR={tmp_path}",
        *outputs,
    ]
    for expected_calls in (1, 2):
        result = subprocess.run(
            command, cwd=tmp_path, capture_output=True, text=True, timeout=30
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "invocations").read_text().splitlines() == [
            "pack"
        ] * expected_calls
        assert all(
            (tmp_path / name).read_text() == "packed image\n" for name in outputs
        )
        # A missing sibling must regenerate the group, also with one invocation.
        (tmp_path / "sw.txt").unlink()


def test_firmware_checks_inputs_on_every_make(
    tmp_path: Path,
) -> None:
    """Run the helper even when changed inputs have an older timestamp."""
    root = Path(__file__).resolve().parents[1]
    linux = tmp_path / "linux"
    linux.mkdir()
    config = linux / "opensbi_frost_defconfig"
    config.write_text("CONFIG_FDT_IRQCHIP_APLIC=y\n")
    builder = linux / "opensbi_build.py"
    builder.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "out = Path(sys.argv[sys.argv.index('--out') + 1])\n"
        "out.mkdir(parents=True, exist_ok=True)\n"
        "config = Path(__file__).with_name('opensbi_frost_defconfig')\n"
        "firmware = out / 'firmware.bin'\n"
        "if not firmware.exists() or firmware.read_text() != config.read_text():\n"
        "    firmware.write_text(config.read_text())\n"
        "with (out / 'checks').open('a') as log: log.write('check\\n')\n"
    )
    output = tmp_path / "out"
    firmware = output / "firmware.bin"
    command = [
        "make",
        "--no-print-directory",
        "-f",
        str(root / "sw/apps/opensbi_smoke/Makefile"),
        f"FROST_ROOT={tmp_path}",
        f"OPENSBI_OUT={output}",
        f"FW_BIN={firmware}",
        str(firmware),
    ]
    previous_mtime = None
    for check_count, changed in enumerate((None, None, config, builder), start=1):
        if changed is not None:
            for dependency in (config, builder):
                os.utime(dependency, ns=(1, 1))
            if changed == config:
                config.write_text(config.read_text() + "CONFIG_FDT_IRQCHIP=y\n")
            else:
                builder.write_text(builder.read_text() + "# helper changed\n")
            os.utime(changed, ns=(1, 1))
        result = subprocess.run(
            command, cwd=tmp_path, capture_output=True, text=True, timeout=30
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert (output / "checks").read_text().splitlines() == ["check"] * check_count
        assert firmware.read_text() == config.read_text()
        if check_count == 2:
            assert firmware.stat().st_mtime_ns == previous_mtime
        previous_mtime = firmware.stat().st_mtime_ns


@pytest.mark.parametrize("hybrid", ("", "0", "1"))
def test_firmware_is_built_for_the_design_the_image_names(
    tmp_path: Path, hybrid: str
) -> None:
    """FROST_LINUX_RVY_HYBRID=1 reaches the OpenSBI build as well as the packer."""
    root = Path(__file__).resolve().parents[1]
    firmware = tmp_path / "out" / "firmware.bin"
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("FROST_", "MAKE", "MFLAGS"))
    }
    result = subprocess.run(
        [
            "make",
            "--no-print-directory",
            "-n",
            "-f",
            str(root / "sw/apps/opensbi_smoke/Makefile"),
            f"FROST_ROOT={tmp_path}",
            f"OPENSBI_OUT={tmp_path / 'out'}",
            f"FW_BIN={firmware}",
            f"FROST_LINUX_RVY_HYBRID={hybrid}",
            str(firmware),
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "opensbi_build.py" in result.stdout
    assert ("--rvy-hybrid" in result.stdout.split()) == (hybrid == "1")


def test_image_repacks_when_the_dot4_switch_changes(tmp_path: Path) -> None:
    """A changed FROST_VECTOR_DOT4 repacks the device tree; the same one reuses it."""
    root = Path(__file__).resolve().parents[1]
    shutil.copy2(root / "sw/apps/opensbi_smoke/Makefile", tmp_path / "Makefile")
    (tmp_path / "payload.bin").write_bytes(b"data")
    (tmp_path / "firmware.bin").write_bytes(b"firm")
    # The real packer assembles its boot shim with these cross tools. The shim's
    # bytes do not matter here, so stand-ins write placeholders.
    for name, script in (
        (
            "shim-gcc",
            "#!/bin/sh\n"
            'while [ "$#" -gt 1 ]; do\n'
            '    if [ "$1" = -o ]; then echo shim > "$2"; exit 0; fi\n'
            "    shift\n"
            "done\n"
            "exit 1\n",
        ),
        ("shim-objcopy", '#!/bin/sh\ncp "$3" "$4"\n'),
    ):
        (tmp_path / name).write_text(script)
        (tmp_path / name).chmod(0o755)
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("FROST_", "MAKE", "MFLAGS"))
        and key not in {"FPGA_CPU_CLK_FREQ", "RISCV_PREFIX"}
    }
    command = [
        "make",
        "--no-print-directory",
        "-o",
        "payload.bin",
        "-o",
        str(tmp_path / "firmware.bin"),
        f"FROST_ROOT={root}",
        "FROST_LINUX_VECTOR=1",
        f"FW_BIN={tmp_path / 'firmware.bin'}",
        f"RISCV_PREFIX={tmp_path / 'shim-'}",
        "sw_ddr.mem",
    ]
    dot_names = {"zvqdotq", "zvdot4a8i"}

    def build(switch: str | None) -> tuple[int, bytes]:
        """Run make with the switch and check both ISA properties of the tree."""
        setting = {} if switch is None else {"FROST_VECTOR_DOT4": switch}
        result = subprocess.run(
            command,
            cwd=tmp_path,
            env={**environment, **setting},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        for name, separator in (("riscv,isa", "_"), ("riscv,isa-extensions", None)):
            value = subprocess.run(
                ["fdtget", "-t", "s", "frost.dtb", "/cpus/cpu@0", name],
                cwd=tmp_path,
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            ).stdout.strip()
            claimed = dot_names & set(value.split(separator))
            assert claimed == (set() if switch == "0" else dot_names), name
        image = tmp_path / "sw_ddr.mem"
        return image.stat().st_mtime_ns, image.read_bytes()

    default = build(None)
    assert build(None) == default
    off = build("0")  # unset to 0
    assert off[0] != default[0] and off[1] != default[1]
    assert build("0") == off
    on = build("1")  # 0 to 1
    assert on[0] != off[0] and on[1] == default[1]
    assert build("1") == on
    off_again = build("0")  # 1 to 0
    assert off_again[0] != on[0] and off_again[1] == off[1]


def test_image_repacks_when_shim_flags_change_and_rejects_empty_dot4(
    tmp_path: Path,
) -> None:
    """Stamp tracks FROST_SHIM_MARCH/MABI and distinguishes unset vs empty DOT4."""
    root = Path(__file__).resolve().parents[1]
    shutil.copy2(root / "sw/apps/opensbi_smoke/Makefile", tmp_path / "Makefile")
    (tmp_path / "payload.bin").write_bytes(b"data")
    (tmp_path / "firmware.bin").write_bytes(b"firm")
    shim_log = tmp_path / "shim_gcc.log"
    for name, script in (
        (
            "shim-gcc",
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> "{shim_log}"\n'
            'while [ "$#" -gt 1 ]; do\n'
            '    if [ "$1" = -o ]; then echo shim > "$2"; exit 0; fi\n'
            "    shift\n"
            "done\n"
            "exit 1\n",
        ),
        ("shim-objcopy", '#!/bin/sh\ncp "$3" "$4"\n'),
    ):
        (tmp_path / name).write_text(script)
        (tmp_path / name).chmod(0o755)
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("FROST_", "MAKE", "MFLAGS"))
        and key not in {"FPGA_CPU_CLK_FREQ", "RISCV_PREFIX"}
    }
    command = [
        "make",
        "--no-print-directory",
        "-o",
        "payload.bin",
        "-o",
        str(tmp_path / "firmware.bin"),
        f"FROST_ROOT={root}",
        "FROST_LINUX_VECTOR=1",
        f"FW_BIN={tmp_path / 'firmware.bin'}",
        f"RISCV_PREFIX={tmp_path / 'shim-'}",
        "sw_ddr.mem",
    ]

    def run_make(**extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command,
            cwd=tmp_path,
            env={**environment, **extra},
            capture_output=True,
            text=True,
            timeout=60,
        )

    # Initial build with unset switches uses default shim march/mabi.
    res = run_make()
    assert res.returncode == 0, res.stdout + res.stderr
    calls = shim_log.read_text().splitlines()
    assert len(calls) == 1
    assert "-march=rv64i_zicsr" in calls[-1] and "-mabi=lp64" in calls[-1]
    mtime = (tmp_path / "sw_ddr.mem").stat().st_mtime_ns

    # Identical invocation reuses the packed image.
    res = run_make()
    assert res.returncode == 0, res.stdout + res.stderr
    assert len(shim_log.read_text().splitlines()) == 1
    assert (tmp_path / "sw_ddr.mem").stat().st_mtime_ns == mtime

    # Explicit empty FROST_VECTOR_DOT4 must NOT reuse the unset-DOT4 build.
    for _ in range(2):
        bad = run_make(FROST_VECTOR_DOT4="")
        assert bad.returncode != 0
        assert "FROST_VECTOR_DOT4 must be 0 or 1" in bad.stderr

    # Restoring unset FROST_VECTOR_DOT4 repacks cleanly.
    res = run_make()
    assert res.returncode == 0, res.stdout + res.stderr
    assert len(shim_log.read_text().splitlines()) == 2

    # Direct unset -> empty -> unset round trips plus non-empty overrides for
    # FROST_SHIM_MARCH and FROST_SHIM_MABI must repack and pass/omit flags.
    for extra, expect_in, expect_out in (
        ({"FROST_SHIM_MARCH": ""}, ["-mabi=lp64"], ["-march="]),
        ({}, ["-march=rv64i_zicsr", "-mabi=lp64"], []),
        ({"FROST_SHIM_MABI": ""}, ["-march=rv64i_zicsr"], ["-mabi="]),
        ({}, ["-march=rv64i_zicsr", "-mabi=lp64"], []),
        ({"FROST_SHIM_MARCH": "rv64imac"}, ["-march=rv64imac", "-mabi=lp64"], []),
        ({"FROST_SHIM_MARCH": ""}, ["-mabi=lp64"], ["-march="]),
        ({"FROST_SHIM_MABI": "lp64d"}, ["-march=rv64i_zicsr", "-mabi=lp64d"], []),
        ({"FROST_SHIM_MABI": ""}, ["-march=rv64i_zicsr"], ["-mabi="]),
    ):
        before_calls = len(shim_log.read_text().splitlines())
        res = run_make(**extra)
        assert res.returncode == 0, res.stdout + res.stderr
        calls = shim_log.read_text().splitlines()
        assert len(calls) == before_calls + 1
        for tok in expect_in:
            assert tok in calls[-1], (extra, calls[-1])
        for tok in expect_out:
            assert tok not in calls[-1], (extra, calls[-1])
        # Repeating the same override reuses the image.
        res_again = run_make(**extra)
        assert res_again.returncode == 0, res_again.stdout + res_again.stderr
        assert len(shim_log.read_text().splitlines()) == before_calls + 1
