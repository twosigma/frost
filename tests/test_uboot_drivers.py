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

"""Compile the U-Boot drivers against a small device-model and MMIO fixture."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest
from test_fpga_managed_flows import ROOT, load_module

STUB = r"""
#ifndef FROST_UBOOT_TEST_H
#define FROST_UBOOT_TEST_H
#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
typedef uint8_t u8;
typedef uint32_t u32;
typedef uint64_t u64;
typedef unsigned int uint;
typedef unsigned char uchar;
typedef uintptr_t fdt_addr_t;
#define __iomem
#define BIT(n) (1u << (n))
#define FDT_ADDR_T_NONE ((uintptr_t)-1)
#define UCLASS_ETH 1
#define UCLASS_SPI 2
#define SPI_XFER_BEGIN 1
#define SPI_XFER_END 2
#define max_t(type,a,b) ((type)(a) > (type)(b) ? (type)(a) : (type)(b))
#define mb() __atomic_thread_fence(__ATOMIC_SEQ_CST)
struct udevice { void *priv; void *plat; struct udevice *parent; const char *name; uintptr_t addr; };
struct eth_pdata { u8 enetaddr[6]; };
struct eth_ops {
 int (*start)(struct udevice *);
 int (*send)(struct udevice *,void *,int);
 int (*recv)(struct udevice *,int,uchar **);
 int (*free_pkt)(struct udevice *,uchar *,int);
 void (*stop)(struct udevice *);
 int (*write_hwaddr)(struct udevice *);
};
struct dm_spi_ops {
 int (*claim_bus)(struct udevice *);
 int (*release_bus)(struct udevice *);
 int (*xfer)(struct udevice *,unsigned,const void *,void *,unsigned long);
 int (*set_speed)(struct udevice *,uint);
 int (*set_mode)(struct udevice *,uint);
};
struct udevice_id { const char *compatible; };
struct driver { const char *name; int id; const struct udevice_id *of_match;
 int (*probe)(struct udevice *); int (*remove)(struct udevice *);
 int (*of_to_plat)(struct udevice *); const void *ops; size_t priv_auto,plat_auto; };
#define U_BOOT_DRIVER(name) struct driver name
static inline void *dev_get_priv(struct udevice *d) {return d->priv;}
static inline void *dev_get_plat(struct udevice *d) {return d->plat;}
static inline uintptr_t dev_read_addr(struct udevice *d) {return d->addr;}
static u32 clock_hz=200000000;
static inline u32 dev_read_u32_default(struct udevice *d,const char *n,u32 v) {return clock_hz;}
static unsigned allocations, frees, fail_allocation;
static void *test_memalign(size_t alignment,size_t size) {
 return ++allocations == fail_allocation ? NULL : aligned_alloc(alignment,size);
}
static void test_free(void *p) {if (p) {frees++; free(p);}}
#define memalign test_memalign
#define free test_free
static unsigned writes;
static u32 written[100];
static inline u32 readl(const void *p) {return *(const volatile u32 *)p;}
static inline void writel(u32 v,void *p) {written[writes++ % 100]=v; *(volatile u32 *)p=v;}
#define readl_poll_timeout(addr,val,condition,timeout) ({val=readl(addr); (condition)?0:-ETIMEDOUT;})
#endif
"""


def compile_and_run(tmp_path: Path, driver: str, body: str) -> None:
    """Execute the production driver with controlled MMIO and allocation results."""
    for header in (
        "dm.h",
        "net.h",
        "malloc.h",
        "spi.h",
        "asm/io.h",
        "asm/barrier.h",
        "linux/delay.h",
        "linux/iopoll.h",
        "linux/kernel.h",
    ):
        path = tmp_path / header
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#include "fixture.h"\n')
    (tmp_path / "fixture.h").write_text(STUB)
    source = tmp_path / "test.c"
    source.write_text(f'#include "{ROOT / "sw/uboot" / driver}"\n' + body)
    binary = tmp_path / "test"
    subprocess.run(
        [
            "cc",
            "-std=gnu11",
            "-I",
            str(tmp_path),
            "-Werror=implicit-function-declaration",
            str(source),
            "-o",
            str(binary),
        ],
        check=True,
    )
    subprocess.run([str(binary)], check=True)


def test_rx_error_recycles_and_allocation_failure_cleans_up(tmp_path: Path) -> None:
    """A bad completion must not strand the receive ring; failed probes free memory."""
    compile_and_run(
        tmp_path,
        "frost_net10g_uboot.c",
        r"""
int main(void) {
 u32 regs[128]={0}; struct frost_desc ring[16]={0};
 struct frost_net10g_priv priv={.base=regs,.rx_ring=ring,.rx_tail=15,.running=1};
 regs[NET10G_STATUS/4]=NET10G_READY;
 struct udevice dev={.priv=&priv,.addr=(uintptr_t)regs}; uchar *packet;
 u32 errors[]={NET10G_DESC_ERR,NET10G_DESC_ABORT,NET10G_DESC_TRUNC};
 for (unsigned i=0;i<3;i++) {
  ring[i].word0=0x81000000+i*2048;
  ring[i].word2=NET10G_DESC_DD|errors[i]|64;
  assert(frost_net10g_recv(&dev,0,&packet)==-EAGAIN);
  assert(priv.rx_clean==i+1);
  assert(ring[(i+15)&15].word0==0x81000000+i*2048);
  assert(regs[NET10G_RX_TAIL/4]==((i+16)&15));
 }
 ring[3].word0=0x82000000; ring[3].word2=NET10G_DESC_DD|64;
 assert(frost_net10g_recv(&dev,0,&packet)==64);
 assert((uintptr_t)packet==0x82000000);
 assert(priv.rx_clean==3);
 for (unsigned i=1;i<=4;i++) {
  allocations=frees=0; fail_allocation=i; regs[0]=NET10G_ID_VALUE;
  assert(frost_net10g_probe(&dev)==-ENOMEM);
  assert(frees==3);
 }
 return 0;
}
""",
    )


def test_mac_recovery_and_dma_ownership(tmp_path: Path) -> None:
    """A lost enable needs repair and a failed drain must retain all DMA storage."""
    compile_and_run(
        tmp_path,
        "frost_net10g_uboot.c",
        r"""
int main(void) {
 u32 regs[128]={NET10G_ID_VALUE};
 struct frost_net10g_priv priv={0};
 struct eth_pdata pdata={0};
 struct udevice dev={.priv=&priv,.plat=&pdata,.addr=(uintptr_t)regs,.name="test"};
 uchar data[64]={0}, *packet;
 assert(!frost_net10g_probe(&dev));
 regs[NET10G_STATUS/4]=NET10G_READY;
 assert(frost_net10g_start(&dev)==-ENETDOWN);
 assert(regs[NET10G_CTRL/4]==NET10G_CTRL_RESET && !priv.running);
 regs[NET10G_LINK/4]=NET10G_LINK_CARRIER;
 regs[NET10G_STATUS/4]|=NET10G_STATUS_CFG_ERR;
 assert(frost_net10g_start(&dev)==-EIO && !priv.running);
 regs[NET10G_STATUS/4]=NET10G_READY;
 assert(!frost_net10g_start(&dev));
 regs[NET10G_STATUS/4]=NET10G_STATUS_TX_READY;
 regs[NET10G_CTRL/4]=NET10G_CTRL_TX_EN;
 assert(frost_net10g_recv(&dev,0,&packet)==-EAGAIN);
 assert(regs[NET10G_CTRL/4]==NET10G_CTRL_TX_EN);
 regs[NET10G_STATUS/4]=NET10G_READY;
 assert(frost_net10g_recv(&dev,0,&packet)==-EAGAIN);
 assert((regs[NET10G_CTRL/4]&NET10G_ENABLE)==NET10G_ENABLE);
 assert(frost_net10g_send(&dev,data,sizeof(data))==-ETIMEDOUT);
 for (int i=0;i<32;i++)
  assert(frost_net10g_send(&dev,data,sizeof(data))==-ENETDOWN);
 assert(priv.tx_head==1 && !priv.running);
 regs[NET10G_STATUS/4]=NET10G_STATUS_RESET_BUSY;
 assert(frost_net10g_start(&dev)==-ETIMEDOUT);
 assert(frost_net10g_remove(&dev)==-ETIMEDOUT && !frees);
 regs[NET10G_STATUS/4]=NET10G_READY;
 assert(!frost_net10g_start(&dev) && priv.tx_head==0);
 assert(!frost_net10g_remove(&dev) && frees==4);
 return 0;
}
""",
    )


def test_spi_select_speed_mode_and_timeout(tmp_path: Path) -> None:
    """Match the ROM and FSBL dividers and check bus selection and timeout handling."""
    compile_and_run(
        tmp_path,
        "frost_spi.c",
        f'#include "{ROOT / "sw/lib/include/flash_boot.h"}"\n'
        r"""
int main(void) {
 const u32 hz[]={100000000,125000000,150000000,162500000,200000000,240000000,250000000,280000000};
 const u32 min_div[]={6,6,7,7,8,9,10,11};
 for (unsigned i=0; i<sizeof(hz)/sizeof(hz[0]); ++i) {
  assert(flash_spi_min_div(hz[i])==min_div[i]);
  assert(frost_spi_min_div(hz[i])==min_div[i]);
 }
 u32 regs[8]={0}; struct frost_spi_priv priv={0}; struct frost_spi_plat plat={.regs=regs};
 struct udevice bus={.priv=&priv,.plat=&plat}; struct udevice dev={.parent=&bus}; u8 tx=0x9f;
 assert(frost_spi_probe(&bus)==0 && priv.clk_div==8 && regs[0]==0x801);
 assert(frost_spi_claim_bus(&dev)==0 && (regs[0]&1));
 assert(frost_spi_set_mode(&bus,0)==0);
 assert(frost_spi_set_mode(&bus,1)==-EINVAL);
 assert(frost_spi_set_speed(&bus,0)==-EINVAL);
 assert(frost_spi_set_speed(&bus,1000)==-EINVAL);
 assert(frost_spi_set_speed(&bus,10000000)==0 && priv.clk_div==10);
 assert(frost_spi_set_speed(&bus,20000000)==0 && priv.clk_div==8 && regs[0]==0x801);
 clock_hz=162500000;
 assert(frost_spi_probe(&bus)==0 && priv.clk_div==7 && regs[0]==0x701);
 assert(frost_spi_set_speed(&bus,10000000)==0 && priv.clk_div==9);
 assert(frost_spi_set_speed(&bus,20000000)==0 && priv.clk_div==7 && regs[0]==0x701);
 assert(frost_spi_xfer(&dev,8,&tx,NULL,SPI_XFER_BEGIN)==0 && !(regs[0]&1));
 assert(regs[0]==0x700);
 assert(frost_spi_xfer(&dev,0,NULL,NULL,SPI_XFER_END)==0 && (regs[0]&1));
 regs[1]=SYS_STATUS_SPI_BUSY;
 assert(frost_spi_xfer(&dev,8,&tx,NULL,SPI_XFER_BEGIN)==-ETIMEDOUT && (regs[0]&1));
 assert(frost_spi_xfer(&dev,7,&tx,NULL,0)==-EINVAL);
 return 0;
}
""",
    )


def test_documented_boot_chain_has_required_support() -> None:
    """The shell and both documented initramfs formats require U-Boot options."""
    guide = (ROOT / "boards/vcu118/README.md").read_text()
    config = (ROOT / "sw/uboot/configs/frost_vcu118_defconfig").read_text()
    assert "dhcp && tftpboot" in guide
    assert "rootfs.cpio && booti" in guide
    assert "rootfs.uimg && booti" in guide
    assert "CONFIG_HUSH_PARSER=y" in config.splitlines()
    assert "CONFIG_SUPPORT_RAW_INITRD=y" in config.splitlines()
    assert "CONFIG_LEGACY_IMAGE_FORMAT=y" in config.splitlines()


def test_unknown_or_changed_kconfig_is_rejected(tmp_path: Path) -> None:
    """Obsolete and dependency-disabled selections fail before compilation."""
    from test_fpga_managed_flows import load_module

    import pytest

    checker = load_module("uboot_config_check", "sw/uboot/check_config.py")
    requested = tmp_path / "requested"
    generated = tmp_path / "generated"
    requested.write_text("CONFIG_FLASH=y\nCONFIG_VALUE=42\n# CONFIG_BAR is not set\n")
    for actual in (
        "CONFIG_VALUE=42\n",
        "CONFIG_FLASH=y\nCONFIG_VALUE=43\n",
        "CONFIG_FLASH=y\nCONFIG_VALUE=42\nCONFIG_BAR=y\n",
    ):
        generated.write_text(actual)
        with pytest.raises(ValueError, match="did not apply"):
            checker.validate_config(requested, generated)
    generated.write_text(requested.read_text())
    checker.validate_config(requested, generated)
    generated.write_text("CONFIG_FLASH=y\nCONFIG_VALUE=42\n")
    checker.validate_config(requested, generated)


def test_firmware_forwards_the_compiler(tmp_path: Path) -> None:
    """The aggregate build uses one prefix for U-Boot, ROM, FSBL and OpenSBI."""
    import os

    work = tmp_path / "sw/uboot"
    work.mkdir(parents=True)
    log = tmp_path / "calls"
    capture = tmp_path / "capture"
    capture.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\n')
    capture.chmod(0o755)
    (tmp_path / "python3").symlink_to(capture)
    subprocess.run(
        [
            "make",
            "-f",
            str(ROOT / "sw/uboot/Makefile"),
            "firmware",
            "-o",
            "all",
            "-o",
            "dtb",
            "RVY_HYBRID=0",
            "CROSS_COMPILE=selected-",
            "MAKE=" + str(capture),
        ],
        cwd=work,
        check=True,
        env={**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]},
    )
    calls = log.read_text().splitlines()
    assert calls[0] == "-C ../apps/bootrom RISCV_PREFIX=selected-"
    assert calls[1] == "-C ../apps/fsbl RISCV_PREFIX=selected-"
    assert "--cross selected-" in calls[2]


def _fake_tool(path: Path, log: Path) -> None:
    """Log a tool's arguments; pass the Makefiles' clock queries to Python."""
    path.write_text(
        "#!/bin/sh\n"
        f'[ "$1" = -B ] && exec "{sys.executable}" "$@"\n'
        f'printf "%s\\n" "$*" >> "{log}"\n'
    )
    path.chmod(0o755)


def _uboot_environment(tools: Path) -> dict[str, str]:
    """Return the environment without settings that choose a firmware build."""
    chosen = (
        "BUILD_DIR FPGA_CPU_CLK_FREQ FROST_CPU_CLK_HZ FROST_PURECAP "
        "FROST_PURECAP_HYBRID FROST_RVY_LLVM MAKEFLAGS MAKEOVERRIDES "
        "RVY_HYBRID UBOOT_CONFIG_FRAGMENT VECTOR VLEN"
    ).split()
    clean = {k: v for k, v in os.environ.items() if k not in chosen}
    return {**clean, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}


@pytest.mark.parametrize("hybrid", ["0", "1"])
def test_firmware_gives_the_hybrid_design_its_opensbi(
    hybrid: str, tmp_path: Path
) -> None:
    """Only a RVY_HYBRID=1 build takes the hybrid OpenSBI."""
    work = tmp_path / "sw/uboot"
    work.mkdir(parents=True)
    log = tmp_path / "calls"
    capture = tmp_path / "capture"
    _fake_tool(capture, log)
    (tmp_path / "python3").symlink_to(capture)
    subprocess.run(
        [
            "make",
            "-f",
            str(ROOT / "sw/uboot/Makefile"),
            "firmware",
            "-o",
            "all",
            "-o",
            "dtb",
            f"RVY_HYBRID={hybrid}",
            "CROSS_COMPILE=selected-",
            "MAKE=" + str(capture),
        ],
        cwd=work,
        check=True,
        env=_uboot_environment(tmp_path),
    )
    (opensbi,) = [c for c in log.read_text().splitlines() if "opensbi_build.py" in c]
    assert ("--rvy-hybrid" in opensbi.split()) == (hybrid == "1")


def _rvy_clock(vector: bool) -> int:
    """Return build.py's default clock of a VCU118 RVY design."""
    metadata: Any = load_module("uboot_vcu118", "fpga/common/vcu118_metadata.py")
    if vector:
        return int(metadata.VCU118_RVY_VECTOR_DEFAULT_CLOCK_FREQ)
    return int(metadata.VCU118_RVY_SCALAR_DEFAULT_CLOCK_FREQ)


@pytest.mark.parametrize(
    "options,vector,flags",
    [
        ((), True, "FROST_RVY=1 FROST_RVY_HYBRID=1"),
        (("VECTOR=0",), False, "FROST_RVY=1 FROST_RVY_HYBRID=1"),
        (("FROST_PURECAP=1",), True, ""),
    ],
)
def test_rvy_boot_programs_get_the_design_and_its_clock(
    options: tuple[str, ...], vector: bool, flags: str, tmp_path: Path
) -> None:
    """Boot ROM and FSBL of an RVY design take its flags and build.py's clock."""
    log = tmp_path / "calls"
    capture = tmp_path / "capture"
    _fake_tool(capture, log)
    subprocess.run(
        [
            "make",
            "-n",
            "-C",
            str(ROOT / "sw/uboot"),
            "firmware",
            "-o",
            "all",
            "-o",
            "opensbi",
            "-o",
            "dtb",
            f"BUILD_DIR={tmp_path / 'build'}",
            "FROST_RVY_LLVM=/no-such-llvm",
            f"MAKE={capture}",
            *options,
        ],
        check=True,
        env=_uboot_environment(tmp_path),
        timeout=30,
    )
    if "FROST_PURECAP=1" in options:
        # Capability firmware uses the same integer ROM and FSBL.
        assert not log.exists()
        return
    calls = [c.split() for c in log.read_text().splitlines() if "../apps/" in c]
    assert [c[1] for c in calls] == ["../apps/bootrom", "../apps/fsbl"]
    for call in calls:
        given = [a for a in call if a.startswith("FROST_RVY") and "LLVM" not in a]
        assert given == flags.split()
        assert f"FPGA_CPU_CLK_FREQ={_rvy_clock(vector)}" in call


@pytest.mark.skipif(shutil.which("dtc") is None, reason="dtc is not installed")
@pytest.mark.parametrize(
    "options,variant,vector",
    [
        (("FROST_PURECAP_HYBRID=1", "VECTOR=1"), "hybrid-linux-vector", True),
        (("FROST_PURECAP_HYBRID=1",), "hybrid-linux", False),
        ((), "hybrid-linux", False),
    ],
)
def test_purecap_tree_takes_the_design_clock(
    options: tuple[str, ...], variant: str, vector: bool, tmp_path: Path
) -> None:
    """The purecap firmware's tree defaults to build.py's clock for its design."""
    made = subprocess.run(
        [
            "make",
            "-C",
            str(ROOT / "sw/uboot"),
            "dtb",
            "FROST_PURECAP=1",
            "FROST_RVY_LLVM=/no-such-llvm",
            f"BUILD_DIR={tmp_path / 'build'}",
            *options,
        ],
        check=True,
        capture_output=True,
        text=True,
        env=_uboot_environment(tmp_path),
        timeout=30,
    )
    assert f"--variant {variant}" in made.stdout
    tree = (tmp_path / "build/frost_vcu118_clocked.dts").read_text()
    assert f"timebase-frequency = <{_rvy_clock(vector)}>;" in tree
    assert (tmp_path / "build/frost.dtb").stat().st_size > 0


@pytest.mark.skipif(shutil.which("dtc") is None, reason="dtc is not installed")
@pytest.mark.parametrize(
    "options,vlen",
    [((), 128), ((), 512), (("FROST_PURECAP=1", "FROST_PURECAP_HYBRID=1"), 128)],
)
def test_hybrid_vector_flash_tree_describes_the_build(
    options: tuple[str, ...], vlen: int, tmp_path: Path
) -> None:
    """The hybrid vector tree takes the build's VLEN and vector settings.

    make_flash_image.py checks a flash image's tree with the same function.
    """
    settings = {"FROST_VECTOR_ZVVM_BF16": "0"}
    command = ["make", "-C", str(ROOT / "sw/uboot"), "dtb", "VECTOR=1", f"VLEN={vlen}"]
    command += [f"BUILD_DIR={tmp_path / 'build'}", *options]
    if options:
        blob = tmp_path / "build/frost.dtb"
        command.append("FROST_RVY_LLVM=/no-such-llvm")
    else:
        # The default names follow the non-RVY vector trees'.
        dry = subprocess.run(
            [*command, "-n", "-B"],
            check=True,
            capture_output=True,
            text=True,
            env=_uboot_environment(tmp_path),
            timeout=30,
        )
        assert f"boards/vcu118/frost_hybrid_vector_v{vlen}.dtb" in dry.stdout
        blob = tmp_path / "vector.dtb"
        command.append(f"VCU118_DTB={blob}")
    subprocess.run(
        command,
        check=True,
        capture_output=True,
        env=_uboot_environment(tmp_path) | settings,
        timeout=30,
    )
    metadata: Any = load_module("uboot_vcu118", "fpga/common/vcu118_metadata.py")
    extensions = metadata.verify_dtb_vector_config(
        blob.read_bytes(),
        expected_vector=True,
        expected_vlen=vlen,
        source=str(blob),
        matrix=metadata.zvvm.Profile.from_env(settings, True, vlen),
        zvvm_policy=None,
    )
    metadata.verify_dtb_rvy_hybrid(extensions, True, str(blob))
    assert "zvvbf16fp32mm" not in extensions and "zvvmtls" in extensions


def test_purecap_uboot_rebuilds_without_a_dropped_fragment(tmp_path: Path) -> None:
    """Dropping UBOOT_CONFIG_FRAGMENT rebuilds u-boot.bin with the defconfig."""
    build = tmp_path / "build"
    source = build / "u-boot-source"
    for name in ("drivers/net", "drivers/spi", "configs"):
        (source / name).mkdir(parents=True)
    for name in ("drivers/net/Makefile", "drivers/spi/Makefile"):
        (source / name).write_text("")
    output = build / "u-boot-out"
    output.mkdir()
    (output / "u-boot").write_text("elf")
    (output / "u-boot.bin").write_text("bin")
    llvm = tmp_path / "llvm/bin"
    llvm.mkdir(parents=True)
    (llvm / "llvm-objdump").write_text("#!/bin/sh\n")
    (llvm / "llvm-objdump").chmod(0o755)
    log = tmp_path / "calls"
    capture = tmp_path / "capture"
    _fake_tool(capture, log)
    (tmp_path / "python3").symlink_to(capture)
    (source / ".frost-source").touch()
    fragment = tmp_path / "go.config"
    fragment.write_text("CONFIG_AUTOBOOT=y\n")

    def make_uboot(*options: str) -> str:
        log.write_text("")
        subprocess.run(
            [
                "make",
                "-C",
                str(ROOT / "sw/uboot"),
                str(build / "u-boot.bin"),
                "FROST_PURECAP=1",
                f"FROST_RVY_LLVM={tmp_path / 'llvm'}",
                f"BUILD_DIR={build}",
                f"MAKE={capture}",
                *options,
            ],
            check=True,
            env=_uboot_environment(tmp_path),
            timeout=30,
        )
        return log.read_text()

    assert "check_config.py" in make_uboot(f"UBOOT_CONFIG_FRAGMENT={fragment}")
    assert make_uboot(f"UBOOT_CONFIG_FRAGMENT={fragment}") == ""
    assert "check_config.py" in make_uboot()
    defconfig = (build / "frost_defconfig").read_text()
    assert "CONFIG_RISCV_ISA_ZYHYBRID=y" in defconfig
    assert "# CONFIG_RISCV_ISA_ZYHYBRID is not set" not in defconfig
    assert fragment.read_text().strip() not in defconfig


def test_firmware_vector_selects_vector_clock_and_dtb(tmp_path: Path) -> None:
    """VECTOR=1 builds bootrom/fsbl at 100 MHz and compiles frost_vector.dtb."""
    import os

    work = tmp_path / "sw/uboot"
    work.mkdir(parents=True)
    log = tmp_path / "calls"
    capture = tmp_path / "capture"
    capture.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\n')
    capture.chmod(0o755)
    (tmp_path / "python3").symlink_to(capture)
    subprocess.run(
        [
            "make",
            "-f",
            str(ROOT / "sw/uboot/Makefile"),
            "firmware",
            "-o",
            "all",
            "-o",
            "dtb",
            "VECTOR=1",
            "RVY_HYBRID=0",
            "CROSS_COMPILE=selected-",
            "MAKE=" + str(capture),
        ],
        cwd=work,
        check=True,
        env={**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]},
    )
    calls = log.read_text().splitlines()
    assert (
        calls[0]
        == "-C ../apps/bootrom RISCV_PREFIX=selected- FPGA_CPU_CLK_FREQ=100000000"
    )
    assert (
        calls[1] == "-C ../apps/fsbl RISCV_PREFIX=selected- FPGA_CPU_CLK_FREQ=100000000"
    )
    assert "--cross selected-" in calls[2]

    for flags, expected_src, expected_out in (
        (("VECTOR=0",), "frost_vcu118.dts", "frost.dtb"),
        (("VECTOR=1",), "frost_vcu118_vector.dts", "frost_vector.dtb"),
        (("VECTOR=1", "VLEN=128"), "frost_vcu118_vector.dts", "frost_vector_v128.dtb"),
        (("VECTOR=1", "VLEN=256"), "frost_vcu118_vector.dts", "frost_vector.dtb"),
        (("VECTOR=1", "VLEN=512"), "frost_vcu118_vector.dts", "frost_vector_v512.dtb"),
    ):
        dry = subprocess.run(
            [
                "make",
                "-n",
                "-B",
                "-f",
                str(ROOT / "sw/uboot/Makefile"),
                "dtb",
                "RVY_HYBRID=0",
                *flags,
            ],
            cwd=ROOT / "sw/uboot",
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        assert f"dts/{expected_src}" in dry.stdout
        assert f"boards/vcu118/{expected_out}" in dry.stdout

    bad = subprocess.run(
        ["make", "-n", "-f", str(ROOT / "sw/uboot/Makefile"), "dtb", "VECTOR=2"],
        cwd=ROOT / "sw/uboot",
        capture_output=True,
        text=True,
    )
    assert bad.returncode != 0
    assert "VECTOR must be 0 or 1" in bad.stderr
