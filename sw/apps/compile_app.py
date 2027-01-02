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

"""Compile a FROST app for cocotb or Yosys.

FPGA flows compile independently through their board-specific paths.
"""

from importlib import import_module
import os
import subprocess
import sys
from pathlib import Path

from riscv_toolchain import default_riscv_prefix
from software_registry import app_build_directory_name, coremark_pro_make_vars

# Simulation-only Make overrides.
APP_SIM_SETTINGS: dict[str, dict[str, str]] = {
    "coremark": {
        # Keep simulation short.
        "ITERATIONS": "1",
        # At 10 kHz, 100k cycles meet CoreMark's ten-second check, allowing
        # validation and score output. Board runs use the real clock.
        "FPGA_CPU_CLK_FREQ": "10000",
    },
    "freertos_demo": {
        # A 10 MHz clock makes the 1 ms timer tick 10,000 cycles for simulation.
        # Board runs use the real clock.
        "FPGA_CPU_CLK_FREQ": "10000000",
    },
}

# Linux and OpenSBI device-tree memory size. The FPGA loader sets it to the
# board capacity. Simulation follows the backing model instead.
LINUX_MEM_SIZE_VAR = "FROST_LINUX_MEM_SIZE"

# linux_boot's first build downloads a cross toolchain and Debian's kernel and
# builds the userspace and firmware; the timeout stays generous for a slow link.
DEFAULT_CLEAN_TIMEOUT_SECONDS = 30
DEFAULT_BUILD_TIMEOUT_SECONDS = 120
APP_TIMEOUTS_SECONDS: dict[str, tuple[int, int]] = {
    "linux_boot": (300, 5400),
    # The first build compiles OpenSBI (cached under build/ afterwards).
    "opensbi_smoke": (60, 900),
}


# RVY purecap builds (FROST_PURECAP=1, sw/common/purecap.mk) need the RVY LLVM.
# FROST_RVY_LLVM names its install prefix.
RVY_LLVM_VARIABLE = "FROST_RVY_LLVM"


def rvy_llvm_prefix() -> str | None:
    """Return the RVY LLVM install prefix, or None when there is no compiler."""
    candidate = os.environ.get(RVY_LLVM_VARIABLE, "/opt/rvy-llvm")
    if candidate and os.access(Path(candidate) / "bin" / "clang", os.X_OK):
        return candidate
    return None


def get_apps_directory() -> Path:
    """Return the sw/apps path."""
    return Path(__file__).parent


def _app_timeouts(app_name: str) -> tuple[int, int]:
    """Return the clean and build timeouts for an application."""
    return APP_TIMEOUTS_SECONDS.get(
        app_name,
        (DEFAULT_CLEAN_TIMEOUT_SECONDS, DEFAULT_BUILD_TIMEOUT_SECONDS),
    )


def _report_command_failure(
    app_name: str,
    action: str,
    result: subprocess.CompletedProcess[str],
) -> None:
    """Report a failed make action, including captured output when available."""
    print(
        f"Error: {action} failed for {app_name} (exit code {result.returncode})",
        file=sys.stderr,
    )
    for output in (result.stdout, result.stderr):
        if output:
            print(output.rstrip(), file=sys.stderr)


def compile_app(
    app_name: str,
    verbose: bool = False,
    mem_config: str = "bram",
    clean_first: bool = False,
    simulation_memory: dict[str, int] | None = None,
    opensbi_vector: bool = False,
    matrix_switches: dict[str, str] | None = None,
    native: bool = False,
    purecap: bool = False,
    hybrid: bool = False,
) -> bool:
    """Compile an application for simulation.

    Args:
        app_name: Application name, such as ``hello_world``.
        verbose: Print compiler output.
        mem_config: ``bram`` (default) or ``ddr`` for a program behind the ROM stub.
        clean_first: Run ``make clean`` first. Cocotb and the CLI enable this.
            Direct incremental builds rely instead on the build-config stamp
            that common.mk keeps.
        simulation_memory: Resolved RVY and tag settings, memory overrides
            and the PMA width when using full-width sparse DDR.
        opensbi_vector: Build the smoke payload and DT for the simulator's misa.V.
        matrix_switches: Resolved hardware options for the image and device tree.
        native: Take vector parameters and matrix switches from the native model.
        purecap: Build RVY purecap code with the RVY LLVM (FROST_PURECAP=1)
            instead of the default integer build.
        hybrid: Select the Zyhybrid design for a caller without a resolved
            simulation profile. Purecap startup enters Capability Pointer Mode.

    Returns:
        Whether compilation succeeded.
    """
    apps_dir = get_apps_directory()
    app_dir_name = app_build_directory_name(app_name)
    app_dir = apps_dir / app_dir_name
    # When set (for example COCOTB_COREMARK_PRO_HW_ARGS="-v0 -i1"), build with
    # the official EEMBC datasets instead of the small simulation inputs and
    # pass the given run arguments.
    coremark_pro_hw_args = os.environ.get("COCOTB_COREMARK_PRO_HW_ARGS", "")
    if coremark_pro_hw_args:
        make_vars = coremark_pro_make_vars(
            app_name, hardware=True, hardware_mode="validation"
        )
        if make_vars:
            make_vars["COREMARK_PRO_RUN_ARGS"] = coremark_pro_hw_args
    else:
        make_vars = coremark_pro_make_vars(app_name, hardware=False)
    clean_timeout, build_timeout = _app_timeouts(app_name)

    if not app_dir.exists():
        print(f"Error: Application directory not found: {app_dir}", file=sys.stderr)
        return False

    makefile = app_dir / "Makefile"
    if not makefile.exists():
        print(f"Error: Makefile not found: {makefile}", file=sys.stderr)
        return False

    env = os.environ.copy()
    if native:
        sys.path.insert(0, str(apps_dir.parents[1]))
        try:
            from fpga.common.zvvm import native_firmware

            opensbi_vector = native_firmware(app_name, env)
        except ValueError as error:
            print(f"Native application configuration: {error}", file=sys.stderr)
            return False
        finally:
            sys.path.pop(0)
    if "RISCV_PREFIX" not in env:
        env["RISCV_PREFIX"] = default_riscv_prefix(apps_dir.parents[1])

    # The simulated hardware determines predecode, CSR features and tag
    # storage for either ABI. Registry settings take priority over the shell.
    memory = simulation_memory or {}
    if hybrid:
        env.update(FROST_RVY="1", FROST_RVY_HYBRID="1")
    for key in (
        "FROST_RVY",
        "FROST_RVY_HYBRID",
        "FROST_RVY_EXTERNAL_TAGS",
        "DDR_MODEL_BYTES",
        "SIM_MEM_SIZE_BYTES",
        "ENABLE_CACHED_TIER",
    ):
        if key in memory:
            env[key] = str(memory[key])
    env.setdefault("FROST_RVY", "1")
    env.setdefault("FROST_RVY_HYBRID", env["FROST_RVY"])
    if (
        env["FROST_RVY"] not in ("0", "1")
        or env["FROST_RVY"] != env["FROST_RVY_HYBRID"]
    ):
        print("Error: FROST_RVY and FROST_RVY_HYBRID must match", file=sys.stderr)
        return False
    rvy_hybrid = env["FROST_RVY"] == "1"

    # Directed programs select the compiler in their own Makefiles. Its
    # presence alone leaves ordinary programs on the integer ABI.
    llvm_prefix = rvy_llvm_prefix()
    if llvm_prefix:
        env[RVY_LLVM_VARIABLE] = llvm_prefix
    if purecap or env.get("FROST_PURECAP") == "1" or app_name == "cap_test":
        if env.get("FROST_RVY") == "0":
            print(f"Error: {app_name} needs RVY for the purecap ABI", file=sys.stderr)
            return False
        if llvm_prefix is None:
            print(
                f"Error: the purecap build of {app_name} needs the RVY LLVM: set "
                f"{RVY_LLVM_VARIABLE} to its install prefix",
                file=sys.stderr,
            )
            return False
        env["FROST_PURECAP"] = "1"
        # The image is still converted by GNU objcopy (purecap.mk); use the
        # integer toolchain's.
        env.setdefault("FROST_PURECAP_OBJCOPY", f"{env['RISCV_PREFIX']}objcopy")
        env["FROST_PURECAP_HYBRID"] = "1"

    if app_name in APP_SIM_SETTINGS:
        for key, value in APP_SIM_SETTINGS[app_name].items():
            env[key] = value
            if verbose:
                print(f"  Setting {key}={value} for simulation")

    # The dense DDR model masks addresses by size - 1. Bound common
    # linkers (including heap and stack) to the memory actually present.
    try:
        model_bytes = int(env.get("DDR_MODEL_BYTES", "67108864"), 0)
        bram_bytes = int(env.get("SIM_MEM_SIZE_BYTES", "262144"), 0)
        if "sparse_capacity_bits" in memory:
            bits = memory["sparse_capacity_bits"]
            if not 30 <= bits <= 37:
                raise ValueError("sparse DDR capacity must use 30..37 address bits")
            env["FROST_DDR_CAPACITY_LOG2_BYTES"] = str(bits)
            model_bytes = 1 << bits
        elif (
            model_bytes <= 0
            or model_bytes > 0xFFFFFFFF
            or model_bytes & (model_bytes - 1)
        ):
            raise ValueError("DDR_MODEL_BYTES must be a positive 32-bit power of two")
        if bram_bytes < 262144 and app_name != "bootrom":
            raise ValueError("FROST application images require 256 KiB of low BRAM")
        if env.get("ENABLE_CACHED_TIER") == "0" and (
            mem_config == "ddr"
            or app_name
            in {
                "linux_boot",
                "opensbi_smoke",
                "ddr_heap_test",
                "ddr_test",
                "ecc_scrub_test",
            }
        ):
            raise ValueError("this image requires ENABLE_CACHED_TIER=1")
    except ValueError as error:
        print(f"Error: {error}", file=sys.stderr)
        return False
    env["FROST_SIM_DDR_BYTES"] = str(model_bytes)

    if app_name in {"linux_boot", "opensbi_smoke"}:
        # The device tree must not advertise more memory than the simulated
        # DDR model holds: never a board's size exported for load_software.py;
        # DDR_MODEL_BYTES when it is set, else the packer's default, which is
        # the model's default size.
        env.update(matrix_switches or {})
        env.pop(LINUX_MEM_SIZE_VAR, None)
        env.pop("FROST_LINUX_VECTOR", None)
        env["FROST_LINUX_BOARD"] = "x3"
        if app_name == "opensbi_smoke":
            env.pop("FROST_LINUX_VLEN", None)
            if opensbi_vector:
                env["FROST_LINUX_VECTOR"] = "1"
                env["FROST_LINUX_VLEN"] = "256"  # Fixed by the X3 device tree.
        # The ISA follows the hardware. Only internal tags reserve DDR.
        env.pop("FROST_LINUX_RVY_HYBRID", None)
        if rvy_hybrid:
            env["FROST_LINUX_RVY_HYBRID"] = "1"
        if rvy_hybrid and env.get("FROST_RVY_EXTERNAL_TAGS") != "1":
            sys.path.insert(0, str(apps_dir.parent / "common"))
            try:
                ddr_layout = import_module("ddr_layout")
            finally:
                sys.path.pop(0)
            capacity_bits = memory.get("sparse_capacity_bits", 30)
            model_bytes = min(
                model_bytes, ddr_layout.ddr_data_bytes(1 << capacity_bits)
            )
        if env.get("DDR_MODEL_BYTES") or "sparse_capacity_bits" in memory:
            env[LINUX_MEM_SIZE_VAR] = str(model_bytes)

    if app_name == "linux_boot" and env.get("FROST_LINUX_PREBUILT") == "1":
        root = apps_dir.parents[1]
        sys.path[:0] = [
            str(root / "fpga/common"),
            str(root / "linux/buildroot-external/board/frost"),
        ]
        try:
            packer = import_module("frost_boot_image")
            dtb = packer.read_prebuilt_dtb(app_dir / "sw_ddr.mem", model_bytes)
            isa = packer.verify_dtb_vector_properties(
                dtb,
                expected_vector=True,
                expected_vlen=256,
                source="prebuilt linux_boot",
                matrix=packer.MatrixProfile.from_env(env),
                zvvm_policy=packer.publication_policy(env),
            )
            rvy_hybrid = env.get("FROST_LINUX_RVY_HYBRID") == "1"
            for tokens in isa.values():
                packer.verify_dtb_rvy_hybrid(
                    tokens, rvy_hybrid, "prebuilt linux_boot", rvy=rvy_hybrid
                )
        except (OSError, ValueError) as error:
            print(f"Error: {error}", file=sys.stderr)
            return False
        finally:
            del sys.path[:2]

    action = "Build"
    action_timeout = build_timeout
    try:
        if verbose:
            print(f"Compiling {app_name}...")
            for key, value in make_vars.items():
                print(f"  Setting {key}={value}")

        # Clean when the caller asks (the cocotb and CLI paths always do) and
        # whenever this build differs from a plain one: app-specific simulation
        # settings, CoreMark-PRO variables, or a non-bram tier. Direct
        # incremental builds rely on common.mk's build-config stamp instead.
        if (
            clean_first
            or app_name in APP_SIM_SETTINGS
            or make_vars
            or mem_config != "bram"
        ):
            action = "Clean"
            action_timeout = clean_timeout
            clean_result = subprocess.run(
                ["make", "clean"],
                cwd=app_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=clean_timeout,
            )
            if clean_result.returncode != 0:
                _report_command_failure(app_name, action, clean_result)
                return False

        action = "Build"
        action_timeout = build_timeout
        make_command = ["make", f"MEM_CONFIG={mem_config}"]
        make_command.extend(f"{key}={value}" for key, value in make_vars.items())
        result = subprocess.run(
            make_command,
            cwd=app_dir,
            env=env,
            capture_output=not verbose,
            text=True,
            timeout=build_timeout,
        )

        if result.returncode != 0:
            _report_command_failure(app_name, action, result)
            return False

        # Both images are required: the runner symlinks both, and a missing
        # DDR image can silently leave zeroed memory. Apps without DDR data
        # emit a single zero word.
        for mem_name in ("sw.mem", "sw_ddr.mem"):
            if not (app_dir / mem_name).exists():
                print(f"Error: {mem_name} not created for {app_name}", file=sys.stderr)
                return False

        if verbose:
            print(f"Successfully compiled {app_name}")

        return True

    except subprocess.TimeoutExpired:
        print(
            f"Error: {action} timed out for {app_name} after {action_timeout} seconds",
            file=sys.stderr,
        )
        return False
    except Exception as e:
        print(f"Error compiling {app_name}: {e}", file=sys.stderr)
        return False


def main(argv: list[str] | None = None) -> int:
    """Parse the command line and compile one application."""
    import argparse

    parser = argparse.ArgumentParser(description="Compile a FROST software application")
    parser.add_argument(
        "app_name",
        help="Name of the application to compile (e.g., hello_world)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show compilation output",
    )
    parser.add_argument(
        "--mem-config",
        choices=("bram", "ddr"),
        default="bram",
        help="Memory tier: bram (low BRAM, default) or ddr (cached DDR region)",
    )
    parser.add_argument(
        "--native", action="store_true", help="Match the native Verilator model"
    )
    parser.add_argument(
        "--purecap",
        action="store_true",
        help="Build RVY purecap code with the RVY LLVM (FROST_PURECAP=1)",
    )
    args = parser.parse_args(argv)

    # Native stage-app exports the same arguments it passes to Verilator.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
    try:
        from sim_rvy import simulation_rvy_settings

        memory = simulation_rvy_settings(
            os.environ.get("FROST_VERILATOR_EXTRA_ARGS", ""), os.environ
        )
    except ValueError as error:
        parser.error(str(error))
    finally:
        sys.path.pop(0)

    success = compile_app(
        args.app_name,
        verbose=args.verbose,
        mem_config=args.mem_config,
        clean_first=True,
        simulation_memory=memory,
        native=args.native,
        purecap=args.purecap,
    )
    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
