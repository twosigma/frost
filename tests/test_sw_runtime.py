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

"""Exercise software layout and RV64 library boundaries with the CI toolchain."""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import itertools
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from sw.apps import build_all_apps

SW = Path(__file__).resolve().parents[1] / "sw"
CC = "riscv64-linux-gcc"
pytestmark = pytest.mark.skipif(not shutil.which(CC), reason="needs the RV64 toolchain")


@pytest.mark.parametrize(("llvm", "built"), (("/opt/rvy-llvm", True), (" ", False)))
def test_app_builder_builds_cap_test_with_a_compiler(
    llvm: str,
    built: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """cap_test requires a configured RVY LLVM compiler."""
    monkeypatch.setenv("FROST_RVY_LLVM", llvm)

    assert build_all_apps.main(["--list"]) == 0

    selected = capsys.readouterr().out.split("Applications skipped:")[0]
    assert ("  cap_test\n" in selected) is built


def _link(
    directory: Path, script: str, body: str, *flags: str
) -> subprocess.CompletedProcess[str]:
    source = directory / "test.S"
    source.write_text(
        ".global _start, begin_signature\n.text\n_start: nop\nbegin_signature:\n" + body
    )
    return subprocess.run(
        [
            CC,
            "-nostdlib",
            "-static",
            "-no-pie",
            "-Wl,--build-id=none",
            *flags,
            "-T",
            SW / script,
            source,
            "-o",
            directory / "app",
        ],
        text=True,
        capture_output=True,
    )


@pytest.mark.parametrize(
    "script",
    [
        "common/link.ld",
        "apps/bootrom/link.ld",
        "apps/fsbl/link.ld",
        "apps/freertos_demo/link_freertos.ld",
        "apps/riscv_tests/link_riscv_tests.ld",
        "apps/riscv_torture/link_riscv_torture.ld",
        "apps/arch_test/link_arch_test_bram.ld",
    ],
)
def test_bram_data_padding(tmp_path: Path, script: str) -> None:
    """The raw ROM span must include the RAM padding before aligned small data."""
    result = _link(
        tmp_path,
        script,
        '.data\n.word 1,2,3\n.section .sdata,"aw"\n.balign 16\n.dword 0x7766554433221100\n',
    )
    assert result.returncode == 0, result.stderr
    data = tmp_path / "data"
    subprocess.run(
        [
            "riscv64-linux-objcopy",
            "-O",
            "binary",
            "-j",
            ".data",
            "-j",
            ".sdata",
            tmp_path / "app",
            data,
        ],
        check=True,
    )
    assert data.read_bytes() == bytes.fromhex(
        "01000000 02000000 03000000 00000000 00112233 44556677"
    )


@pytest.mark.parametrize(
    ("script", "body", "error"),
    [
        ("freertos_demo/link_freertos.ld", ".data\n.space 97280", "ROM overflow"),
        ("riscv_tests/link_riscv_tests.ld", ".data\n.space 97280", "ROM overflow"),
        ("riscv_torture/link_riscv_torture.ld", ".data\n.space 97280", "ROM overflow"),
        ("freertos_demo/link_freertos.ld", ".bss\n.space 160000", "8 KiB of stack"),
        ("riscv_tests/link_riscv_tests.ld", ".bss\n.space 96000", "8 KiB of stack"),
        ("opensbi_smoke/link.ld", ".bss\n.space 2097152", "overflowed"),
    ],
)
def test_reject_oversize_image(
    tmp_path: Path, script: str, body: str, error: str
) -> None:
    """Reject a source in debug BRAM, a crowded stack or an unmapped smoke page."""
    result = _link(tmp_path, "apps/" + script, body + "\n")
    assert result.returncode and error in result.stderr, result.stderr


@pytest.mark.parametrize("size", [0, 8, 1 << 26])
def test_reject_bad_vector_stack(tmp_path: Path, size: int) -> None:
    """Reject zero, misaligned and out-of-range reservations at link time."""
    result = _link(
        tmp_path,
        "common/link_ddr.ld",
        "",
        "-Wl,--defsym=__frost_ddr_usable_bytes=67108864",
        f"-Wl,--defsym=__frost_ddr_stack_bytes={size}",
    )
    assert result.returncode and "DDR stack" in result.stderr, result.stderr


@pytest.mark.parametrize("app", ["bootrom", "fsbl", "ddr_test", "ecc_scrub_test"])
def test_bram_only_apps(app: str) -> None:
    """An explicit DDR tier cannot relocate boot stages or fixed-address DDR tests."""
    result = subprocess.run(
        ["make", "-n", "MEM_CONFIG=ddr"],
        cwd=SW / "apps" / app,
        text=True,
        capture_output=True,
    )
    assert result.returncode and "requires MEM_CONFIG=bram" in result.stderr


def test_nic_dma_stress_orders_both_completions(tmp_path: Path) -> None:
    """Order both the descriptor read and the DMA status input before data."""
    obj = tmp_path / "stress.o"
    subprocess.run(
        [
            CC,
            "-O2",
            "-fno-inline",
            "-fno-ipa-cp",
            "-ffreestanding",
            "-march=rv64ima_zicsr",
            "-mabi=lp64",
            "-I",
            SW / "lib/include",
            "-c",
            SW / "apps/nic_dma_stress/main.c",
            "-o",
            obj,
        ],
        check=True,
        timeout=20,
    )
    body = subprocess.check_output(
        ["riscv64-linux-objdump", "-dr", "--disassemble=test_stress", obj],
        text=True,
        timeout=10,
    )
    # FENCE pred/succ encode I/O input and normal memory read as 8 and 2.
    # A stronger fence is fine as long as it orders both observations.
    for match in re.finditer(r"(?m)^\s*\w+:\s+([0-9a-f]{8})\s+fence\b", body):
        insn = int(match[1], 16)
        if (insn >> 24) & 10 != 10 or not (insn >> 20) & 2:
            continue
        before, after = body[: match.start()], body[match.end() :]
        if "wait_dd" in before and "dma_engine_status" in before:
            assert re.search(r"\bld\s+", after)
            return
    pytest.fail("no fence orders descriptor and MMIO reads before data checks")


def test_fsbl_ddr_probe_emits_writeback_and_invalidate(tmp_path: Path) -> None:
    """Check the cross-compiled probe forces writes out of cache before reloading."""
    obj = tmp_path / "fsbl.o"
    subprocess.run(
        [
            CC,
            "-O2",
            "-fno-inline",
            "-march=rv64imafdc_zicsr_zicbom_zifencei",
            "-DFPGA_CPU_CLK_FREQ=200000000",
            "-I",
            SW / "lib/include",
            "-c",
            SW / "apps/fsbl/fsbl.c",
            "-o",
            obj,
        ],
        check=True,
    )

    def disassemble(function: str) -> str:
        return subprocess.check_output(
            ["riscv64-linux-objdump", "-dr", f"--disassemble={function}", obj],
            text=True,
        )

    # The flush routine brackets the cache operation with fences. Its first
    # call precedes the load/comparison, and the second writes the zeros back.
    assert re.search(
        r"fence\s+rw,rw.*cbo\.flush.*fence\s+rw,rw",
        disassemble("dram_flush_probes"),
        re.S,
    )
    verify = disassemble("dram_init_and_verify")
    before, found, after = verify.partition("R_RISCV_CALL_PLT\tdram_flush_probes")
    assert found and re.search(r"\bsd\s+", before)
    verify_loads, found, _ = after.partition("R_RISCV_CALL_PLT\tdram_flush_probes")
    assert found and re.search(r"\bld\s+", verify_loads)


@pytest.mark.skipif(not shutil.which("spike"), reason="needs Spike")
def test_rv64_library_boundaries(tmp_path: Path) -> None:
    """Sparse Spike RAM lets the test exercise real high addresses without a large preload."""
    harness = SW / "apps/strings_test"
    exe = tmp_path / "test"
    subprocess.run(
        [
            CC,
            "-march=rv64imafdc_zicsr",
            "-mabi=lp64d",
            "-mcmodel=medany",
            "-O3",
            "-nostdlib",
            "-static",
            "-ffreestanding",
            "-fno-stack-protector",
            "-ffunction-sections",
            "-Wl,--gc-sections,--no-relax,--build-id=none",
            "-Wl,--defsym=_heap_start=0x100000000,--defsym=_heap_end=0x200000000",
            "-T",
            harness / "memcpy_host.ld",
            "-I",
            SW / "lib/include",
            SW / "lib/src/memory.c",
            SW / "lib/src/string.c",
            harness / "memcpy_host_start.S",
            Path(__file__).with_name("sw_runtime.c"),
            "-o",
            exe,
        ],
        check=True,
    )
    subprocess.run(["spike", "-m8192", exe], check=True, timeout=30)


@pytest.mark.parametrize(
    ("script", "symbol", "alignment"),
    [
        ("riscv_tests/link_riscv_tests_v.ld", "_end", 16),
        ("coremark/iss/link_spike.ld", "__bss_start", 4),
        ("coremark/iss/link_spike_pgo.ld", "__bss_start", 4),
    ],
)
def test_startup_alignment(
    tmp_path: Path, script: str, symbol: str, alignment: int
) -> None:
    """Use inputs that would misalign the initial stack or word-clear loop."""
    result = _link(
        tmp_path,
        "apps/" + script,
        '.section .sdata,"aw"\n.byte 1\n.section .sbss,"aw",@nobits\n.byte 0\n.bss\n.space 8\n',
    )
    assert result.returncode == 0, result.stderr
    symbols = subprocess.check_output(["riscv64-linux-nm", tmp_path / "app"], text=True)
    address = next(
        line.split()[0] for line in symbols.splitlines() if line.endswith(" " + symbol)
    )
    assert int(address, 16) % alignment == 0


@pytest.mark.skipif(not shutil.which("spike"), reason="needs Spike")
def test_freertos_fractional_deadlines(tmp_path: Path) -> None:
    """Run the X3 timebase with a different CPU frequency and cross a low-word wrap."""
    if not (SW / "FreeRTOS-Kernel/include/FreeRTOS.h").is_file():
        pytest.skip("FreeRTOS-Kernel submodule is not checked out")
    harness = SW / "apps/strings_test"
    exe = tmp_path / "tick"
    source = tmp_path / "tick.c"
    source.write_text(
        """
#include "port_frost.c"

volatile uint32_t MTIMECMP_LO_ADDR, MTIMECMP_HI_ADDR;

int main(void)
{
    const uint64_t start = UINT32_MAX - 1;
    ullNextTime = start;
    for (uint64_t i = 1; i <= 1000; i++) {
        prvScheduleTick();
        uint64_t compare = ((uint64_t) MTIMECMP_HI << 32) | MTIMECMP_LO;
        if (compare != start + (i * 322265625) / 1000)
            return 1;
    }
    return ullTickRemainder != 0;
}
"""
    )
    subprocess.run(
        [
            CC,
            "-march=rv64imac_zicsr_zicntr",
            "-mabi=lp64",
            "-mcmodel=medany",
            "-O2",
            "-nostdlib",
            "-static",
            "-ffreestanding",
            "-fno-stack-protector",
            "-ffunction-sections",
            "-Wl,--gc-sections,--no-relax,--build-id=none",
            "-T",
            harness / "memcpy_host.ld",
            "-I",
            SW / "lib/include",
            "-I",
            SW / "FreeRTOS-Kernel/include",
            "-I",
            SW / "apps/freertos_demo",
            "-DFPGA_CPU_CLK_FREQ=10000000",
            "-DFROST_MTIME_HZ=322265625",
            harness / "memcpy_host_start.S",
            source,
            "-o",
            exe,
        ],
        check=True,
    )
    subprocess.run(["spike", exe], check=True, timeout=30)


@pytest.mark.parametrize(
    ("app", "tier", "key", "value", "error"),
    [
        ("hello_world", "bram", "SIM_MEM_SIZE_BYTES", "131072", "low BRAM"),
        ("hello_world", "ddr", "DDR_MODEL_BYTES", "100663296", "power of two"),
        ("hello_world", "ddr", "ENABLE_CACHED_TIER", "0", "ENABLE_CACHED_TIER=1"),
        ("ddr_heap_test", "bram", "ENABLE_CACHED_TIER", "0", "ENABLE_CACHED_TIER=1"),
    ],
)
def test_simulation_requires_matching_memory(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    app: str,
    tier: str,
    key: str,
    value: str,
    error: str,
) -> None:
    """Reject unbacked images before make can write any application outputs."""
    monkeypatch.syspath_prepend(str(SW / "apps"))
    import compile_app

    monkeypatch.setenv(key, value)
    assert not compile_app.compile_app(app, mem_config=tier)
    assert error in capsys.readouterr().err


def _simulation_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, app: str
) -> list[dict[str, str]]:
    """Capture both Make environments without touching the real application."""
    monkeypatch.syspath_prepend(str(SW.parent))
    monkeypatch.syspath_prepend(str(SW / "common"))
    monkeypatch.syspath_prepend(str(SW / "apps"))
    import compile_app

    directory = tmp_path / "sw/apps" / app
    directory.mkdir(parents=True)
    for name in ("Makefile", "sw.mem", "sw_ddr.mem"):
        (directory / name).touch()
    for name in ("FROST_RVY", "FROST_PURECAP", "FROST_VERILATOR_EXTRA_ARGS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(compile_app, "get_apps_directory", lambda: directory.parent)
    monkeypatch.setattr(compile_app, "rvy_llvm_prefix", lambda: "/fixture/llvm")
    environments: list[dict[str, str]] = []

    def run(
        command: list[str], *, env: dict[str, str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        environments.append(env.copy())
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(compile_app.subprocess, "run", run)
    return environments


@pytest.mark.parametrize(
    ("app", "arguments", "enabled", "purecap"),
    [
        ("hello_world", [], True, False),
        ("hello_world", ["--native"], True, False),
        ("hello_world", ["--native"], False, False),
        ("hello_world", ["--purecap"], True, True),
        ("cap_test", [], True, True),
    ],
)
def test_simulation_program_abi(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    app: str,
    arguments: list[str],
    enabled: bool,
    purecap: bool,
) -> None:
    """The same hybrid model runs ordinary and capability programs."""
    environments = _simulation_build(tmp_path, monkeypatch, app)
    import compile_app

    if not enabled:
        monkeypatch.setenv("FROST_RVY", "0")
    assert compile_app.main([app, *arguments]) == 0
    assert len(environments) == 2
    for env in environments:
        assert env["FROST_RVY"] == env["FROST_RVY_HYBRID"] == str(int(enabled))
        assert (env.get("FROST_PURECAP") == "1") == purecap
        assert (env.get("FROST_PURECAP_HYBRID") == "1") == purecap


def test_tile_lsu_integer_program_uses_tagged_ddr(tmp_path: Path) -> None:
    """Case 5 must fault at the end of usable DDR for the VLEN 128 program."""
    app = "vec_tile_lsu_test"
    with pytest.MonkeyPatch.context() as build:
        environments = _simulation_build(tmp_path, build, app)
        import compile_app

        build.setenv("EXTRA_CFLAGS", "-DVEC_VLEN=128")
        assert compile_app.main([app, "--mem-config", "ddr"]) == 0
    flags = subprocess.check_output(
        [
            "make",
            "--no-print-directory",
            "--eval",
            "print-flags: ; @$(info $(CFLAGS)) :",
            "print-flags",
            "MEM_CONFIG=ddr",
        ],
        cwd=SW / "apps" / app,
        env=environments[-1],
        text=True,
        timeout=20,
    ).split()
    assert "-DVEC_VLEN=128" in flags
    assert "-DFROST_RVY_DESIGN=1" in flags
    assert "-DFROST_RVY_TAG_TABLE=1" in flags
    assert "-DFROST_TAG_GRANULE_BYTES=16" in flags


@pytest.mark.parametrize("external", [0, 1])
def test_simulation_tag_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, external: int
) -> None:
    """Only internal tags shorten the memory in the simulated device tree."""
    environments = _simulation_build(tmp_path, monkeypatch, "opensbi_smoke")
    import compile_app

    memory = {
        "FROST_RVY": 1,
        "FROST_RVY_HYBRID": 1,
        "FROST_RVY_EXTERNAL_TAGS": external,
        "sparse_capacity_bits": 31,
    }
    monkeypatch.setenv("FROST_RVY_EXTERNAL_TAGS", str(1 - external))
    assert compile_app.compile_app(
        "opensbi_smoke", clean_first=True, simulation_memory=memory
    )
    assert len(environments) == 2
    for env in environments:
        assert env["FROST_RVY_EXTERNAL_TAGS"] == str(external)
        assert env["FROST_LINUX_RVY_HYBRID"] == "1"
        assert env["FROST_DDR_CAPACITY_LOG2_BYTES"] == "31"
        assert int(env["FROST_SIM_DDR_BYTES"]) == 1 << 31
        assert int(env["FROST_LINUX_MEM_SIZE"]) == (1 << 31 if external else 0x7F000000)


@pytest.mark.skipif(not shutil.which("spike"), reason="needs Spike")
@pytest.mark.parametrize(
    "march",
    ["rv64imafdcv", "rv64imafdc_zve32x"],
)
def test_vector_crt0_enables_vs(tmp_path: Path, march: str) -> None:
    """Vector-targeted builds enable mstatus.VS before calling main."""
    linker = tmp_path / "link.ld"
    linker.write_text(
        """ENTRY(_start)
MEMORY { RAM (rwx) : ORIGIN = 0x80000000, LENGTH = 4M }
SECTIONS {
  .text : { KEEP(*(.init)) *(.text*) } > RAM
  .data : ALIGN(16) { __data_load_start = .; __data_start = .; *(.data*) __data_end = .; } > RAM
  .tohost : ALIGN(0x1000) { *(.tohost) } > RAM
  .sbss : ALIGN(16) { __sbss_start = .; *(.sbss*) __sbss_end = .; } > RAM
  .bss : ALIGN(16) { __bss_start = .; *(.bss*) __bss_end = .; } > RAM
  __ddr_bss_start = 0; __ddr_bss_end = 0;
  PROVIDE(__global_pointer$ = ADDR(.data) + 0x800);
  _stack_top = ORIGIN(RAM) + LENGTH(RAM) - 0x10000;
  /DISCARD/ : { *(.comment) *(.eh_frame) *(.riscv.attributes) }
}
"""
    )
    main_c = tmp_path / "main.c"
    main_c.write_text(
        """#include <stdint.h>
__attribute__((section(".tohost"))) volatile uint64_t tohost = 0;
__attribute__((section(".tohost"))) volatile uint64_t fromhost = 0;
int main(void) {
    unsigned long mstatus, vl;
    __asm__ volatile("csrr %0, mstatus" : "=r"(mstatus));
    if (((mstatus >> 9) & 3ul) != 1ul) {
        tohost = 3ul;
        for (;;) {}
    }
    __asm__ volatile("vsetivli %0, 1, e8, m1, ta, ma" : "=r"(vl));
    tohost = (vl == 1) ? 1ul : 3ul;
    for (;;) {}
}
"""
    )
    exe = tmp_path / "vec.elf"
    subprocess.run(
        [
            CC,
            f"-march={march}",
            "-mabi=lp64d",
            "-mcmodel=medany",
            "-O2",
            "-nostdlib",
            "-nostartfiles",
            "-ffreestanding",
            "-static",
            "-fno-pie",
            "-no-pie",
            "-fno-stack-protector",
            "-Wl,--no-warn-rwx-segments",
            "-T",
            linker,
            SW / "common/crt0.S",
            main_c,
            "-o",
            exe,
        ],
        check=True,
    )
    subprocess.run(
        ["spike", "--isa=rv64imafdcv", "-m0x80000000:0x400000", exe],
        check=True,
        timeout=15,
    )
    scalar_obj = tmp_path / "crt0_scalar.o"
    subprocess.run(
        [
            CC,
            "-march=rv64imafdc",
            "-mabi=lp64d",
            "-c",
            SW / "common/crt0.S",
            "-o",
            scalar_obj,
        ],
        check=True,
    )
    disasm = subprocess.check_output(
        ["riscv64-linux-objdump", "-d", scalar_obj], text=True
    )
    assert "csrs" not in disasm and "mstatus" not in disasm


@pytest.mark.skipif(not shutil.which("gcc"), reason="needs a host C compiler")
def test_guarded_free_rejects_heap_end_and_undersized(tmp_path: Path) -> None:
    """Guarded free must ignore exclusive heap end and sub-block sizes."""
    drv = tmp_path / "drv.c"
    drv.write_text(
        r"""#include <assert.h>
#include <stdint.h>
#include "memory.h"
__asm__(".bss\n.balign 16\n.globl _heap_start\n_heap_start:\n.space 1024\n.globl _heap_end\n_heap_end:\n");
int main(void) {
    void *a = malloc(16);
    assert(a != NULL);
    arena_t ar = arena_alloc(16);
    free(a);
    uintptr_t ar_start = (uintptr_t) ar.start;
    uintptr_t end = ar_start + 16;
    *(uint32_t *) (end - 4) = 16;
    free((void *) end);
    void *b = malloc(16);
    assert((uintptr_t) b >= ar_start + 16 || (uintptr_t) b + 16 <= ar_start);

    uint32_t *c = malloc(16);
    assert(c != NULL);
    c[0] = 0xa5a5a5a5u;
    arena_t ar2 = arena_alloc(16);
    *(uint32_t *) ((uintptr_t) ar2.start - 4) = 16;
    free(ar2.start);
    assert(c[0] == 0xa5a5a5a5u);
    void *d = malloc(16);
    assert((uintptr_t) d >= (uintptr_t) ar2.start + 16 || (uintptr_t) d + 16 <= (uintptr_t) ar2.start);
    return 0;
}
"""
    )
    exe = tmp_path / "guard_free"
    subprocess.run(
        [
            "gcc",
            "-O2",
            "-fno-builtin-malloc",
            "-fno-builtin-free",
            "-DFROST_MALLOC_GUARD_FREE=1",
            "-I",
            SW / "lib/include",
            drv,
            SW / "lib/src/memory.c",
            SW / "lib/src/string.c",
            "-o",
            exe,
        ],
        check=True,
    )
    subprocess.run([exe], check=True, timeout=5)


@pytest.mark.skipif(not shutil.which("gcc"), reason="needs a host C compiler")
def test_nic_select_wide_preserves_rx_sum(tmp_path: Path) -> None:
    """Selecting wide mode must preserve the independent RX checksum bit."""
    drv = tmp_path / "nic_abi.c"
    drv.write_text(
        """#include <assert.h>
#include <stdint.h>
#define MMIO_H
typedef uint32_t mmio_u32_t;
static uint32_t fake_regs[64];
#define NIC_BASE ((uintptr_t) fake_regs)
#include "nic.h"
int main(void) {
    volatile uint32_t *abi = (volatile uint32_t *) (NIC_BASE + NIC_ABI_CTRL);
    *abi = NIC_ABI_WIDE_SUPPORTED | NIC_ABI_RX_SUM_SUPPORTED;
    nic_select_wide();
    assert((*abi & (NIC_ABI_WIDE | NIC_ABI_RX_SUM)) == NIC_ABI_WIDE);

    *abi = NIC_ABI_WIDE_SUPPORTED | NIC_ABI_RX_SUM_SUPPORTED | NIC_ABI_RX_SUM;
    nic_select_wide();
    assert((*abi & (NIC_ABI_WIDE | NIC_ABI_RX_SUM)) == (NIC_ABI_WIDE | NIC_ABI_RX_SUM));

    *abi = NIC_ABI_WIDE_SUPPORTED | NIC_ABI_RX_SUM_SUPPORTED | NIC_ABI_WIDE | NIC_ABI_RX_SUM;
    nic_select_wide();
    assert((*abi & (NIC_ABI_WIDE | NIC_ABI_RX_SUM)) == (NIC_ABI_WIDE | NIC_ABI_RX_SUM));
    return 0;
}
"""
    )
    exe = tmp_path / "nic_abi"
    subprocess.run(["gcc", "-O2", "-I", SW / "lib/include", drv, "-o", exe], check=True)
    subprocess.run([exe], check=True, timeout=5)


@pytest.mark.parametrize("flags", [(), ("-DVSTR_STABLE_LAYOUT",)])
def test_vector_memcpy_symbols_cover_shared_code(
    tmp_path: Path, flags: tuple[str, ...]
) -> None:
    """Both shared copy paths have their own local function ranges."""
    obj = tmp_path / "string_rvv.o"
    subprocess.run(
        [
            CC,
            "-march=rv64imafdcv_zbb",
            "-c",
            *flags,
            SW / "apps/vec_string/string_rvv.S",
            "-o",
            obj,
        ],
        check=True,
        timeout=30,
    )
    table = subprocess.check_output(
        ["riscv64-linux-nm", "--format=posix", "--print-size", "--defined-only", obj],
        text=True,
        timeout=30,
    )
    symbols = {}
    for line in table.splitlines():
        name, *fields = line.split()
        symbols[name] = fields
    entry_kind, entry_address, entry_size = symbols["memcpy_m8_rvv"]
    bulk_kind, bulk_address, bulk_size = symbols["memcpy_rvv_bulk"]
    tail_kind, tail_address, tail_size = symbols["memcpy_rvv_remainder"]
    assert (entry_kind, bulk_kind, tail_kind) == ("T", "t", "t")
    assert int(entry_address, 16) + int(entry_size, 16) == int(bulk_address, 16)
    assert int(bulk_address, 16) + int(bulk_size, 16) == int(tail_address, 16)
    assert int(tail_size, 16) > 0


def test_freestanding_limits_header(tmp_path: Path) -> None:
    """Include paths must resolve <limits.h> to the toolchain header."""
    src = tmp_path / "limits_check.c"
    src.write_text(
        """#include <limits.h>
_Static_assert(CHAR_BIT == 8, "CHAR_BIT");
_Static_assert(SCHAR_MIN < 0 && UCHAR_MAX == 255, "char");
_Static_assert(SHRT_MIN < 0 && USHRT_MAX == 65535, "short");
_Static_assert(INT_MAX == 2147483647 && UINT_MAX == 4294967295U, "int");
_Static_assert(LONG_MAX == 9223372036854775807L, "long");
_Static_assert(LLONG_MAX == 9223372036854775807LL, "llong");
_Static_assert(ULLONG_MAX == 18446744073709551615ULL, "ullong");
"""
    )
    subprocess.run(
        [
            CC,
            "-march=rv64imafdc",
            "-mabi=lp64d",
            "-ffreestanding",
            "-nostdlib",
            "-I",
            SW / "lib/include",
            "-c",
            src,
            "-o",
            tmp_path / "limits_check.o",
        ],
        check=True,
    )


def test_torture_adapter_verdicts(tmp_path: Path) -> None:
    """Adapt raw torture programs with assembler macros and live ecall checks."""
    app = SW / "apps/riscv_torture"
    adapter = app / "adapt_test.py"
    env = SW / "apps/riscv_tests/riscv-tests/env"
    if not (env / "encoding.h").is_file():
        env = tmp_path / "env"
        env.mkdir()
        (env / "encoding.h").write_text("#define MSTATUS_FS 0x00006000\n")

    spike = shutil.which("spike")
    nm = shutil.which("riscv64-linux-nm")
    assert spike and nm, "needs spike and riscv64-linux-nm"

    cases = [
        (
            "fail-tohost-comment",
            "  beq zero,zero,1f\n  RVTEST_PASS\n1:\n  RVTEST_FAIL # report tohost\n  RVTEST_PASS",
            "fail",
        ),
        (
            "pass-tohost-comment",
            "  beq zero,zero,1f\n  RVTEST_FAIL\n1:\n  RVTEST_PASS # report tohost\n  RVTEST_FAIL",
            "pass",
        ),
        (
            "htif-decl-stripped",
            "  RVTEST_PASS\nRVTEST_CODE_END\n.data\n.globl tohost\n"
            "tohost:\n  .dword 0\nfromhost: .dword 0",
            "pass",
        ),
        (
            "htif-section-tohost",
            '  RVTEST_PASS\n.section .tohost,"aw",@progbits\n.align 3\n'
            ".globl tohost\ntohost: .dword 0\n.globl fromhost\nfromhost: .8byte 0",
            "pass",
        ),
        ("fallthrough-code-end", "  nop", "fail"),
        (
            "stray-ecall",
            "  li a7,64\n  li a0,1\n  j inside\npass:\n  RVTEST_PASS\ninside:\n  ecall",
            "fail",
        ),
        ("footer-marker-pass", "  li a7,64\n  li a0,1\n  j _torture_test_end", "pass"),
        ("status-store", "  li a7,93\n  sd a7,-8(sp)\n  li a0,3\n  ecall", "fail"),
        (
            "legacy-join",
            "  li a7,0\n  li a0,7\n  j done\n  li a7,93\ndone: ecall",
            "fail",
        ),
        ("status-expression", "  li a7,93 + 1\n  li a0,7\n  ecall", "fail"),
        ("numeric-label", "1: RVTEST_FAIL", "fail"),
        ("block-comment", "/* leading comment\n*/ RVTEST_FAIL", "fail"),
        ("pass-label-comment", "ok: RVTEST_PASS /* ok */", "pass"),
        ("fail-label-comment", "verdict: RVTEST_FAIL # deliberate fail", "fail"),
        ("pass-bare-a7-93", "  li a7,93\n  li a0,7\n  RVTEST_PASS", "pass"),
        ("fail-bare", "  RVTEST_FAIL", "fail"),
        ("pass-semicolon", "  nop; RVTEST_PASS", "pass"),
        ("fail-semicolon", "  nop; RVTEST_FAIL", "fail"),
        ("status-pass", "  addi x17,x0,0x5d\n  li a0,0\n  ecall", "pass"),
        ("status-fail", "  li gp,3\n  li a7,93\n  mv a0,gp\n  ecall", "fail"),
        ("computed-pass", "  li t1,90\n  addi a7,t1,3\n  li a0,0\n  ecall", "pass"),
        ("computed-fail", "  li t1,90\n  addi a7,t1,3\n  li a0,5\n  ecall", "fail"),
        ("non-exit-a7", "  li a7,1\n  li a0,7\n  ecall", "fail"),
        (
            "comment-ecall",
            "  /* ecall */ nop\n  // RVTEST_FAIL\n  RVTEST_PASS",
            "pass",
        ),
        ("upper-ecall-fail", "  li a7,93\n  li a0,1\n  ECALL", "fail"),
        ("lower-fail", "  rvtest_fail", "fail"),
        (
            "a7-upper-bits-fail",
            "  li a7,0x000000010000005d\n  li a0,0\n  ecall",
            "fail",
        ),
        (
            "sig-regs",
            "  li t0,0x0123456789abcdef\n  li a0,0\n  li a7,93\n  ecall",
            "pass",
        ),
        (
            "sig-regs-pass-macro",
            "  li t0,0x0123456789abcdef\n"
            "  li a0,0x1122334455667788\n"
            "  li a7,0x000000010000005d\n"
            "  RVTEST_PASS",
            "pass",
        ),
        ("hang", "1: j 1b", "timeout"),
    ]

    for label, body, expected in cases:
        case_dir = tmp_path / label
        case_dir.mkdir()
        raw = case_dir / "raw.S"
        adapted = case_dir / "adapted.S"
        elf = case_dir / "test.elf"
        trace = case_dir / "spike.trace"
        trailer = (
            ""
            if label in {"htif-decl-stripped", "htif-section-tohost"}
            else "RVTEST_CODE_END\n"
        )
        raw.write_text(
            '#include "riscv_test.h"\n'
            "RVTEST_RV64UF\n"
            "RVTEST_CODE_BEGIN\n"
            f"{body}\n"
            f"{trailer}"
        )
        subprocess.run(
            ["python3", "-B", adapter, raw, adapted],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [
                CC,
                "-march=rv64imafdc",
                "-mabi=lp64d",
                "-mcmodel=medany",
                "-nostdlib",
                "-nostartfiles",
                "-static",
                "-fno-pie",
                "-no-pie",
                f"-I{app}",
                f"-I{env}",
                "-T",
                app / "link_spike.ld",
                adapted,
                "-o",
                elf,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        if expected == "timeout":
            with pytest.raises(subprocess.TimeoutExpired):
                subprocess.run(
                    [
                        spike,
                        "--isa=rv64imafdc",
                        "-m0x80000000:0x400000,0x40000000:0x1000",
                        elf,
                    ],
                    capture_output=True,
                    timeout=1,
                    check=False,
                )
            continue

        symbols = subprocess.check_output([nm, elf], text=True)
        match = re.search(r"^([0-9a-f]+)\s+\w\s+tohost$", symbols, re.M)
        assert match, label
        tohost_addr = int(match.group(1), 16)
        proc = subprocess.run(
            [
                spike,
                "--isa=rv64imafdc",
                "-m0x80000000:0x400000,0x40000000:0x1000",
                "--instructions=100000",
                "--log-commits",
                f"--log={trace}",
                elf,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        uart = bytearray()
        tohost: list[int] = []
        for line in trace.read_text().splitlines():
            mem = re.search(r"\bmem\s+0x([0-9a-f]+)\s+0x([0-9a-f]+)", line)
            if not mem:
                continue
            addr, value = (int(raw_hex, 16) for raw_hex in mem.groups())
            if addr == 0x40000000:
                uart.append(value & 0xFF)
            elif addr == tohost_addr:
                tohost.append(value)

        if expected == "pass":
            assert proc.returncode == 0, (label, proc.returncode, uart[-40:])
            assert tohost == [1], (label, tohost)
            lines = uart.decode().splitlines()
            assert len(lines) == 388 and lines[-1] == "<<PASS>>", (label, lines[-3:])
            if label == "sig-regs":
                words = lines[:-1]
                assert words[10:12] == ["89abcdef", "01234567"], words[10:12]
                assert words[20:22] == ["00000000", "00000000"], words[20:22]
                assert words[34:36] == ["0000005d", "00000000"], words[34:36]
            elif label == "sig-regs-pass-macro":
                words = lines[:-1]
                assert words[10:12] == ["89abcdef", "01234567"], words[10:12]
                assert words[20:22] == ["55667788", "11223344"], words[20:22]
                assert words[34:36] == ["0000005d", "00000001"], words[34:36]
        else:
            assert proc.returncode == 1, (label, proc.returncode, uart[-40:])
            assert tohost == [3], (label, tohost)
            assert uart == b"<<FAIL>>\n", (label, uart)

    reject_cases = [
        (
            "reject-htif-compound-word",
            "  la t1, next\n  lw a0, -4(t1)\n  xori a0, a0, 1\n  li a7, 93\n  ecall\n"
            ".data\n.word 0,1\ntohost:\n.word 0,0\n.word 2\nnext: .word 0",
            "expected single .dword/.quad/.8byte 0 after tohost label: .word 0,0",
        ),
        (
            "reject-htif-word-storage",
            "  RVTEST_PASS\n.data\ntohost: .word 0",
            "unsupported HTIF line",
        ),
        (
            "reject-htif-dword-multi",
            "  RVTEST_PASS\n.data\ntohost:\n  .dword 0,0",
            "expected single .dword/.quad/.8byte 0 after tohost label: .dword 0,0",
        ),
        (
            "reject-htif-nonzero",
            "  RVTEST_PASS\n.data\ntohost: .dword 1",
            "unsupported HTIF line",
        ),
        (
            "reject-htif-align-semicolon",
            "  RVTEST_PASS\n.data\n.align 3; tohost: .8byte 0",
            "unsupported HTIF line",
        ),
        (
            "reject-htif-align-neighbour",
            "  RVTEST_PASS\n.data\n.align 3; tohost: .8byte 0; nb: .dword 0x55",
            "unsupported HTIF line",
        ),
        (
            "reject-htif-semicolon-neighbours",
            "  RVTEST_PASS\n.data\npre: .word 1; tohost: .8byte 0; post: .word 2",
            "unsupported HTIF line",
        ),
        (
            "reject-htif-split-storage",
            "  RVTEST_PASS\n.data\ntohost:\n  .word 0\n  .word 0",
            "expected single .dword/.quad/.8byte 0 after tohost label: .word 0",
        ),
        (
            "reject-htif-globl-mixed",
            "  RVTEST_PASS\n.data\n.globl tohost, keep_sym\ntohost: .dword 0",
            "unsupported HTIF line",
        ),
        (
            "reject-htif-string-literal",
            '  RVTEST_PASS\n.data\nmsg: .ascii "tohost;bar"; tohost: .8byte 0',
            "unsupported HTIF line",
        ),
        (
            "reject-htif-word-neighbour",
            "  RVTEST_PASS\n.data\ntohost: .8byte 0; .word 2",
            "unsupported HTIF line",
        ),
        (
            "reject-htif-space-colon",
            "  RVTEST_PASS\n.data\ntohost : .dword 0",
            "unsupported HTIF line",
        ),
        (
            "reject-htif-quoted-label",
            '  RVTEST_PASS\n.data\n"tohost": .dword 0',
            "unsupported HTIF line",
        ),
        (
            "reject-htif-open-block-comment",
            "  RVTEST_PASS\n.data\ntohost: .8byte 0 /* start\nend */",
            "unsupported HTIF line",
        ),
        (
            "reject-htif-trailing-comment",
            "  RVTEST_PASS\n.data\ntohost: .dword 0 # host",
            "unsupported HTIF line",
        ),
        (
            "reject-htif-dangling-label",
            "  RVTEST_PASS\n.data\ntohost:",
            "missing .dword/.quad/.8byte 0 after tohost label",
        ),
        (
            "reject-htif-in-text",
            "  tohost: .dword 0\n  RVTEST_PASS",
            "unsupported HTIF line",
        ),
        (
            "reject-htif-tohost-extra",
            '  RVTEST_PASS\n.section .tohost,"aw",@progbits\nfoo: .word 1',
            "unsupported line in .tohost section",
        ),
        (
            "reject-text-sub",
            '.text\n  j sub\n.section .text.sub,"ax",@progbits\nsub: nop',
            "unsupported directive",
        ),
        (
            "reject-push-pop-text",
            '.text\n  j sub\n.pushsection .text.push,"ax",@progbits\n'
            "sub: nop\n.popsection",
            "unsupported directive",
        ),
        (
            "reject-previous",
            ".data\n  .word 0\n.text\n  nop\n.section .rodata\n"
            "  .word 0\n.previous\n  nop",
            "unsupported directive",
        ),
        (
            "reject-previous-init",
            '.text\n  j init_fn\n.section .text.init,"ax",@progbits\n'
            "init_fn: nop\n.data\n  .word 0\n.previous\n  nop",
            "unsupported directive",
        ),
        (
            "reject-exec-custom",
            '.text\n  j sub\n.section .mycode,"ax",@progbits\nsub: nop',
            "unsupported directive",
        ),
        (
            "reject-semicolon-section",
            '  nop; .section .text.sub,"ax",@progbits',
            "unsupported directive",
        ),
        (
            "reject-macro-redef",
            "  .purgem RVTEST_FAIL\n  RVTEST_FAIL",
            "unsupported directive",
        ),
        (
            "reject-define-tohost",
            "#define tohost 0x1000\n  RVTEST_PASS",
            "unsupported preprocessor line",
        ),
        (
            "reject-define-section",
            "#define BODY .section .text.init\n  BODY\n  RVTEST_PASS",
            "unsupported preprocessor line",
        ),
        (
            "reject-define-behind-comment",
            "/* x */ #define BODY nop\n  BODY\n  RVTEST_PASS",
            "unsupported preprocessor line",
        ),
        (
            "reject-line-continuation",
            "#def\\\nine BODY nop\n  RVTEST_PASS",
            "unsupported line continuation",
        ),
        ("reject-conditional", ".if 0\n  RVTEST_PASS\n.endif", "unsupported directive"),
        ("reject-include", '  nop; .include "x.S"', "unsupported directive"),
        ("reject-data-pass", ".data\n  RVTEST_PASS", "must be in .text"),
        (
            "reject-rodata-exec",
            '.section .rodata,"ax",@progbits\n  nop',
            "unsupported directive",
        ),
        ("reject-subsection", ".text\n  .subsection 1\n  nop", "unsupported directive"),
        ("reject-text-arg", ".text 1\n  nop", "unsupported directive"),
        ("reject-unclosed-comment", "/* unclosed", "unterminated block comment"),
        ("reject-htif-equ", ".equiv tohost, 0x1000\n  RVTEST_PASS", "unsupported HTIF"),
        ("reject-htif-code-label", "tohost: nop\n  RVTEST_PASS", "unsupported HTIF"),
        (
            "reject-section-group",
            '.section .text.grp,"axG",@progbits,grp,comdat\n  nop',
            "unsupported directive",
        ),
        (
            "reject-numbered-section",
            "  j b\n.pushsection .text,1\nb: nop\n.popsection\n"
            ".pushsection .text,2\nRVTEST_PASS\n.popsection",
            "unsupported directive",
        ),
        (
            "reject-unbalanced-popsection",
            ".text\n  nop\n.popsection",
            "unsupported directive",
        ),
        ("reject-altmacro", ".altmacro\n  RVTEST_PASS", "unsupported directive"),
        (
            "reject-symbol-assignment",
            "  _torture_test_fail = _torture_test_end\n  RVTEST_FAIL",
            "unsupported statement",
        ),
        (
            "reject-spaced-label",
            "  j target\na : .subsection 1\ntarget: nop\nb : .subsection 2\n"
            "  RVTEST_PASS",
            "unsupported statement",
        ),
        (
            "reject-quoted-label",
            '  j target\n"a": .subsection 1\ntarget: nop\n"b": .subsection 2\n'
            "  RVTEST_PASS",
            "unsupported statement",
        ),
        (
            "reject-comment-behind-hash",
            "  beq zero,zero,1f\n  RVTEST_PASS\n1:\n  nop # /*\n  RVTEST_FAIL\n*/\n"
            "  RVTEST_PASS",
            "unsupported preprocessor line",
        ),
    ]
    for label, body, needle in reject_cases:
        case_dir = tmp_path / label
        case_dir.mkdir()
        raw = case_dir / "raw.S"
        adapted = case_dir / "adapted.S"
        raw.write_text(f"RVTEST_CODE_BEGIN\n{body}\n")
        res = subprocess.run(
            ["python3", "-B", adapter, raw, adapted],
            capture_output=True,
            text=True,
        )
        assert (
            res.returncode == 1
            and re.search(rf"{re.escape(str(raw))}:\d+:", res.stderr)
            and needle in res.stderr
        ), (label, res.returncode, res.stderr)


def test_torture_adapter_table(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Check all first-section x verdict x last-section x result-word combinations."""
    app = SW / "apps/riscv_torture"
    env = SW / "apps/riscv_tests/riscv-tests/env"
    if not (env / "encoding.h").is_file():
        env = tmp_path / "env"
        env.mkdir()
        (env / "encoding.h").write_text("#define MSTATUS_FS 0x00006000\n")

    spike = shutil.which("spike")
    nm = shutil.which("riscv64-linux-nm")
    assert spike and nm, "needs spike and riscv64-linux-nm"

    spec = importlib.util.spec_from_file_location("adapt_test", app / "adapt_test.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    first_sections = [
        ("none", ""),
        ("text", ".text\n"),
        ("text_init", '.section .text.init,"ax",@progbits\n'),
        ("data_then_text", ".data\n  .word 0\n.text\n"),
        ("rodata_then_text", ".section .rodata\n  .word 0\n.text\n"),
    ]
    verdicts = [
        ("pass", "  RVTEST_PASS\n", "pass"),
        ("fail", "  RVTEST_FAIL\n", "fail"),
        ("none", "  nop\n", "fail"),
    ]
    last_sections = [
        ("text", ".text\n  nop\n", False),
        ("text_init", '.section .text.init,"ax",@progbits\n  nop\n', False),
        ("data", ".data\n  .word 0\n", True),
        ("rodata", ".section .rodata\n  .word 0\n", True),
        ("push_return", ".pushsection .rodata\n  .word 0\n.popsection\n", False),
        ("push_noreturn", ".pushsection .rodata\n  .word 0\n", True),
    ]
    result_words = [
        ("absent", ""),
        ("two_lines", "tohost:\n  .8byte 0\nfromhost:\n  .8byte 0\n"),
        ("one_line", "tohost: .8byte 0; fromhost: .8byte 0\n"),
    ]

    combos = list(
        itertools.product(first_sections, verdicts, last_sections, result_words)
    )
    assert len(combos) == 270

    runnable = []
    for (fname, fcode), (vname, vcode, vexp), (lname, lcode, ldata), (
        rname,
        rcode,
    ) in combos:
        combo = f"{fname}__{vname}__{lname}__{rname}"
        case_dir = tmp_path / combo
        case_dir.mkdir()
        raw = case_dir / "raw.S"
        adapted = case_dir / "adapted.S"
        res_block = "" if not rcode else (rcode if ldata else f".data\n{rcode}")
        raw.write_text(
            '#include "riscv_test.h"\n'
            "RVTEST_RV64UF\n"
            "RVTEST_CODE_BEGIN\n"
            f"{fcode}{vcode}{lcode}{res_block}"
        )
        ok = mod.adapt_test(raw, adapted)
        should_reject = (
            fname == "text_init"
            or lname in {"text_init", "push_return", "push_noreturn"}
            or rname == "one_line"
        )
        if should_reject:
            err = capsys.readouterr().err
            assert not ok and re.search(rf"{re.escape(str(raw))}:\d+:", err), (
                combo,
                ok,
                err,
            )
        else:
            assert ok, combo
            runnable.append((combo, case_dir, adapted, vexp))

    assert len(runnable) == 72

    def build_and_run(item: tuple[str, Path, Path, str]) -> tuple[str, str]:
        combo, case_dir, adapted, expected = item
        elf = case_dir / "test.elf"
        trace = case_dir / "spike.trace"
        cc = subprocess.run(
            [
                CC,
                "-march=rv64imafdc",
                "-mabi=lp64d",
                "-mcmodel=medany",
                "-nostdlib",
                "-nostartfiles",
                "-static",
                "-fno-pie",
                "-no-pie",
                f"-I{app}",
                f"-I{env}",
                "-T",
                app / "link_spike.ld",
                adapted,
                "-o",
                elf,
            ],
            capture_output=True,
            text=True,
        )
        if cc.returncode != 0:
            return combo, f"compile failed: {cc.stderr.strip()}"
        symbols = subprocess.check_output([nm, elf], text=True)
        match = re.search(r"^([0-9a-f]+)\s+\w\s+tohost$", symbols, re.M)
        if not match:
            return combo, "missing tohost symbol"
        tohost_addr = int(match.group(1), 16)
        proc = subprocess.run(
            [
                spike,
                "--isa=rv64imafdc",
                "-m0x80000000:0x400000,0x40000000:0x1000",
                "--instructions=100000",
                "--log-commits",
                f"--log={trace}",
                elf,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        uart = bytearray()
        tohost: list[int] = []
        for line in trace.read_text().splitlines():
            mem = re.search(r"\bmem\s+0x([0-9a-f]+)\s+0x([0-9a-f]+)", line)
            if not mem:
                continue
            addr, value = (int(raw_hex, 16) for raw_hex in mem.groups())
            if addr == 0x40000000:
                uart.append(value & 0xFF)
            elif addr == tohost_addr:
                tohost.append(value)
        if expected == "pass":
            lines = uart.decode().splitlines()
            if (
                proc.returncode != 0
                or tohost != [1]
                or len(lines) != 388
                or lines[-1] != "<<PASS>>"
            ):
                return (
                    combo,
                    f"expected pass, got rc={proc.returncode} tohost={tohost} tail={uart[-32:]!r}",
                )
        else:
            if proc.returncode != 1 or tohost != [3] or uart != b"<<FAIL>>\n":
                return (
                    combo,
                    f"expected fail, got rc={proc.returncode} tohost={tohost} uart={uart!r}",
                )
        return combo, ""

    with ThreadPoolExecutor(max_workers=4) as pool:
        failures = [(c, err) for c, err in pool.map(build_and_run, runnable) if err]
    assert not failures, failures[:10]
