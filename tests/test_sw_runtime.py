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

from pathlib import Path
import re
import shutil
import subprocess

import pytest

SW = Path(__file__).resolve().parents[1] / "sw"
CC = "riscv64-linux-gcc"
pytestmark = pytest.mark.skipif(not shutil.which(CC), reason="needs the RV64 toolchain")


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
