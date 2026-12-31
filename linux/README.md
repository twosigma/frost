<!--
   Copyright 2026 Two Sigma Open Source, LLC

   Licensed under the Apache License, Version 2.0 (the "License");
   you may not use this file except in compliance with the License.
   You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
   See the License for the specific language governing permissions and
   limitations under the License.
-->

# FROST Linux

Ubuntu 26.04 LTS is the main Linux on the Alveo X3. Debian 13 is the
second option and supports scalar images. OpenSBI starts the distribution
kernel in S-mode with Sv39 paging. The initramfs loads the FROST NIC driver
and mounts the root filesystem over NFS. Without an NFS root the image boots
the small Buildroot test initramfs, which CI also boots under QEMU.

Follow the [Ubuntu setup guide](../docs/ubuntu_nfsroot.md) or the
[Debian setup guide](../docs/debian_nfsroot.md).
To build the test image, see the [Buildroot tree](buildroot-external/README.md).

## Boot chain and entry state

```mermaid
flowchart LR
    BRAM[BRAM boot shim] --> SBI[OpenSBI in DDR]
    SBI --> Kernel[Linux kernel]
    Kernel --> Init[Initramfs loads NIC]
    Init --> Root[Distribution NFS root]
    Init --> Test[Buildroot test userspace]
```

The shim at address zero enters OpenSBI at `0x8000_0000` in M-mode, with
`a0 = 0` (the hart ID) and `a1` pointing to the DTB. The packer places the DTB
after the payload, as described under [Memory map](#memory-map).

The firmware is OpenSBI v1.9's generic platform from the `linux/opensbi`
submodule, built by [`opensbi_build.py`](opensbi_build.py) with:

- `FW_TEXT_START=0x80000000` and `FW_JUMP_OFFSET=0x200000`.
- An empty `FW_JUMP_FDT_OFFSET`, so the DTB address in `a1` passes through
  unchanged.
- The drivers in [`opensbi_frost_defconfig`](opensbi_frost_defconfig) (the
  ns16550 UART, the APLIC, the IMSIC, and the CLINT) and `FDT_ASSUME_MASK=7`, which lets
  libfdt trust the packer's DTB.

It builds with the Bootlin `riscv64-linux-` toolchain by default, found on PATH
or else in Buildroot's output, `linux/build-mmu/host/bin`. Another toolchain,
selected with `FROST_LINUX_CROSS_COMPILE` or `--cross`, must be Linux-targeted
with a PIE-capable linker: OpenSBI links position-independent.

Every invocation checks a content stamp for the configuration, OpenSBI revision
and local source edits, [firmware patch](opensbi_frost.patch), build options,
and toolchain prefix and versions. The build applies the patch to a temporary
copy of the OpenSBI sources using `patch`. Raw PMU event queries and counter
configuration share the same event-map match. A
missing or different stamp causes a build in an empty output directory; matching
firmware is reused without running make.
If Git cannot identify the source directory, every invocation builds from scratch
without recording a reusable stamp. Only empty directories, directories with a
helper stamp, and recognised OpenSBI output directories can be replaced. The last
component of `--out` must not be a symlink; links in its parent path are resolved.

OpenSBI enters the payload in S-mode with `satp` Bare and `sstatus.SIE=0`. It
delegates the SSI, STI, SEI, and local counter-overflow (LCOFI) interrupts and
the misaligned-fetch, breakpoint, U-mode ecall, and page-fault exceptions. It
sets `mcounteren` to all ones (0x7FF after WARL), `scounteren=0x2`, and
`menvcfg.STCE=1`, so S-mode can read every counter and U-mode starts with
access to `time` only.
The X3, VCU118 and simulation builds enable `MISALIGNED_HW` by default, so
plain misaligned loads and stores to cached DDR complete in hardware. With
the engine disabled those accesses trap. Misaligned accesses to low BRAM
and misaligned LR, SC and AMOs also trap. OpenSBI handles address-misaligned
exceptions in M-mode until the kernel requests their delegation through FWFT.
The firmware emulates misaligned `FLH` and `FSH` alongside the wider scalar
floating-point loads and stores. For masked vector accesses it copies at
most 128 bytes of `v0` at a time (32 bytes at VLEN=256). Whole-register
transfers use their own element count and preserve the caller's `vl`
and `vtype`, including on a redirected fault. OpenSBI does not emulate
misaligned tile elements in low BRAM or device space and can report an
illegal instruction for these accesses.

The hart does misaligned vector accesses to cached DDR itself, with the
engine disabled as well. A vector element or segment field reaches the
firmware's emulation only if it is misaligned in uncached memory: low BRAM,
a device window, or a page that maps one of them. The firmware of the
Zyhybrid design (`opensbi_build.py --rvy-hybrid`, which
[`sw/uboot`](../sw/uboot/Makefile) passes unless `RVY_HYBRID=0`, and the
`linux_boot` and `opensbi_smoke` builds with `FROST_LINUX_RVY_HYBRID=1`) also
applies
[opensbi_frost_rvy_hybrid.patch](opensbi_frost_rvy_hybrid.patch): with
`menvcfg.Y` set, such a trap from S-mode or U-mode goes to S-mode instead of
being emulated, because the program's capabilities limit the access and the
emulator runs with the authority of the firmware. Without `menvcfg.Y` the
firmware emulates the access as before, and the integer boot chain never sets
it. The capability firmware of [`sw/uboot`](../sw/uboot/purecap.mk) sets it
and leaves these traps to S-mode too.

## Memory map

The boards and simulation share the main address ranges. VCU118 also has
a 1G NIC and flash boot registers.

| Range | Contents |
|---|---|
| `[0x0000_0000, 256 KiB)` | Boot BRAM outside Linux's memory node. FROST caches instruction fetches and ordinary loads. Stores write through to BRAM. Code runs only from the first 128 KiB. The debug module uses `[0x17C00, 0x18000)`, within the page that bypasses the data read cache. |
| `[0x4000_0000, 0x4003_1000)` | Native MMIO for UART, FIFOs, the timer, DMA test engine, memory error unit, SYSRESET, and networking. See the [software memory map](../sw/README.md#memory-map). |
| `[0x4000_1000, +0x100)` | ns16550a UART alias, APLIC source 1, with `reg-shift=2`, `reg-io-width=4`, and a fixed console rate of 115200 baud |
| `[0x4001_0000, +0xC000)` | SiFive CLINT alias: `msip` at `+0`, `mtimecmp` at `+0x4000`, `mtime` at `+0xBFF8` |
| `[0x4002_1000, +0x100)` | Memory error unit, APLIC source 5, bound by the `frost_memerr` driver ([device-tree binding](buildroot-external/board/frost/frost,memory-error.yaml)) |
| `[0x4002_2000, +4 KiB)` | VCU118 RJ-45 1G NIC, APLIC source 2 |
| `0x4002_3000` through `0x4002_3014` | VCU118 SPI flash, boot status and boot SRAM registers |
| `[0x4002_F000, +4 KiB)` | SYSRESET: OpenSBI uses the DT's `syscon-reboot` node to implement cold and warm SBI SRST requests. A word store of `0x7777` resets the core domain and returns to the boot address. |
| `[0x4003_0000, +4 KiB)` | DMA-coherent NIC, bound by the `frost_net10g` driver ([device-tree binding](buildroot-external/board/frost/frost,net10g.yaml)) |
| `[0x4400_0000, +4 MiB)` | AIA APLIC with direct and MSI delivery, with M and S domains at `0x4400_0000` and `0x4400_8000`, each 32 KiB and each with one IDC for hart 0. Sources 1 to 5 are the UART, external pin ORed with the optional RJ-45 NIC, DMA test engine, QSFP NIC, and memory error unit. OpenSBI delegates all sources to S mode and disables the M-domain node in Linux's DT. |
| `[0x4800_0000, +2 MiB)` | IMSIC device window. Machine files start at `0x4800_0000` and supervisor files at `0x4810_0000`, with 4 KiB per hart and 63 identities per file. |
| `[0x8000_0000, +DDR size)` | Cached DDR. The DTB advertises the board's DDR size: 1 GiB on X3, 2 GiB on VCU118. |

FROST has no physical memory protection (PMP) entries. OpenSBI detects
`pmp_count = 0`, marks its M-mode RAM as `no-map` in
`/reserved-memory/mmode_resv*` and disables the machine APLIC and IMSIC
nodes in the DTB it passes to Linux. Linux honors these reservations, but
S-mode code can still access firmware memory and write SYSRESET directly.
Only run trusted kernels and modules.

The [kernel check](#kernel) requires `CONFIG_STRICT_DEVMEM=y` and
`CONFIG_IO_STRICT_DEVMEM=y`. These settings block access to system RAM
and busy MMIO ranges through `/dev/mem` even for root. Unclaimed MMIO can
remain accessible. The filters do not isolate M-mode from the kernel.

SYSRESET and debug `ndmreset` preserve BRAM and DDR but discard dirty L1D
and L2 lines. Linux requests cold and warm reboots through SBI SRST when
available. SBI SRST does not guarantee a cache flush. To preserve a DDR buffer
across reset, reserve it against reuse, stop writes to it, use Zicbom
`cbo.clean` on every overlapping 64-byte block and issue `fence iorw, iorw`
before requesting reset. A fence alone does not write dirty data back to DDR.
There is no shutdown device. SBI shutdown returns unsupported, so Linux
halts on `poweroff`.

Before an SBI reboot on a Zicbom hart, OpenSBI cleans the first
`reg` range of up to eight enabled `/reserved-memory` children marked
`frost,persist-on-reset` or compatible with `ramoops`. The firmware saves
the ranges at boot, checks that they fit in DDR, and uses the CPU's
`riscv,cbom-block-size` to clean every overlapping block. Direct SYSRESET
stores and debug resets bypass this step.

The optional `frost,flush-l2-bytes` cell on `syscon-reboot` specifies the
four-way L2 capacity in bytes. It requests an additional eviction pass over
twice that capacity, starting 1 MiB above the DDR base. OpenSBI skips the
pass if the firmware exceeds that first MiB or the sweep would exceed DDR.
The default trees omit this pass. Use explicit reserved ranges for data
that must reach DDR.

The JTAG and simulation shim consumes a word in data BRAM before
entering OpenSBI. A reset without a fresh preload returns to that shim,
which prints `Reload BRAM and DDR` on the native UART and stops. This protects
against reusing OpenSBI boot state in `.data`. Always reload both images
together, including when using `opensbi_smoke`. For VCU118 flash boot the
surviving BRAM ROM reloads the FSBL. The FSBL writes distinct tags to the DDR
address probes, flushes the tagged blocks through to DRAM, and reloads them
to check for address aliasing. It reloads OpenSBI, the DTB and U-Boot and
checks each payload's CRC. The supplied U-Boot configuration reaches the
interactive prompt. A custom configuration can supply a boot command.

The PMA map has five regions: the BRAM, the MMIO register window
`[0x4000_0000, 0x4003_1000)`, the APLIC window `[0x4400_0000, 0x4440_0000)`,
the IMSIC window `[0x4800_0000, 0x4820_0000)`, and the configured cached
DDR aperture. An access outside these regions, including the gaps in the
device quadrant `[0x4000_0000, 0x8000_0000)`, raises a precise access
fault (cause 1, 5, or 7 for a fetch, load, or store) with the faulting
address in the trap value register. Under Sv39, scalar loads, stores and
atomics check translation and page permissions first, then physical access
permissions, then alignment. Bare mode skips translation. Access faults take
priority over misalignment in both modes, including with `MISALIGNED_HW=0`.
Device windows permit loads and stores. Fetch, AMO, LR and SC to those
windows raise causes 1, 7, 5 and 7, respectively. Addresses outside the map never alias
onto it.

The image packer lays out DDR as follows, with offsets from `0x8000_0000`:

| Component | Offset | Size and alignment |
|-----------|--------|--------------------|
| OpenSBI `fw_jump.bin` | `+0` | At most 1 MiB. OpenSBI reserves its runtime regions in the DTB. |
| Kernel `Image` or other S-mode payload | `+2 MiB` | 2 MiB aligned |
| DTB | The first 2 MiB boundary at or above both `+16 MiB` and the payload's end | 64 KiB slot, with room for OpenSBI's in-place fixups |
| Initramfs, if any | Right after the DTB slot | Must fit in the advertised memory |

A Linux `Image` ends at its header's `image_size`, which includes BSS; a raw
payload ends with its file. Linux reserves its image up to the next 2 MiB
boundary and drops an initramfs that overlaps a reservation, so the DTB
starts on that boundary and the initramfs follows it. Payloads up to 14 MiB
put the DTB at `+16 MiB` and the initramfs at `+16 MiB + 64 KiB`. The Ubuntu
and Debian kernels are larger, so their DTBs land on later boundaries.

By default the DTB advertises 64 MiB, the size of the simulation DDR model,
which leaves limited room for an initramfs behind a full Linux kernel. Board
loading advertises the board's full DDR instead, and simulation uses
`DDR_MODEL_BYTES` when it is set. The packer rejects an image that does not
fit.

## Interrupts and time

The DT connects the CLINT to the hart's `cpu-intc` for machine software
(cause 3) and machine timer (cause 7) interrupts. Machine and supervisor
IMSIC files connect to causes 11 and 9, with 63 identities per file. Each
APLIC domain uses an `msi-parent` link to its IMSIC node, with two interrupt
cells per source: identity and level-high type (4). OpenSBI selects its
`aia-imsic` IPI device and disables the machine APLIC and IMSIC nodes in the
tree passed to Linux. Linux uses the supervisor IMSIC for IPIs and APLIC
MSIs for wired sources. FROST locks the APLIC's machine and supervisor MSI
base addresses at reset. Each domain can program the target registers of its
sources to select a direct-delivery priority or an MSI identity. Programs
that leave `eidelivery` at its reset value `0x40000000`
continue to receive direct APLIC lines. The CLINT registers are
dword-aligned and support 64-bit access: an `ld` reads `mtime` atomically, with no rv32-style
hi/lo/hi loop, and an 8-byte store to `mtimecmp` lands atomically.

The free-running `mtime` counter advances by one per SoC `i_clk` tick at the
default `SIM_TIMER_SPEEDUP=1`. Simulation builds can increase the increment
with that parameter. In the supplied Linux configurations the CPU and SoC
run at the same rate. The packer derives the DTB timer and peripheral clocks
from the selected board, design and scalar or vector build: by default the
clock `build.py` takes for it. Use `--clk` or `FPGA_CPU_CLK_FREQ` for an
explicit clock. VCU118 accepts only a clock `build.py` can give that build. The
loader accepts `FROST_CPU_CLK_HZ` for X3 builds with a different CPU
frequency. The UART's `clock-frequency` supplies the 8250
driver's divisor calculation. DLL and DLM store and return the programmed
divisor bytes. The transmitter and receiver operate at 115200 baud regardless
of those values.
Because OpenSBI leaves `menvcfg.STCE=1`, the kernel programs its timer
directly through Sstc (`stimecmp`) instead of an SBI call.

## Advertised ISA

All configurations advertise `smstateen` and `ssstateen` in both
`riscv,isa` and `riscv,isa-extensions`, including the default X3 build.
Smstateen describes the machine controls implemented by FROST; Ssstateen
is the supervisor component of RVA23S64's Sha aggregate. H and
Sha are not advertised. See the [state-enable CSR masks](../hw/rtl/cpu_and_mem/cpu/README.md#state-enable-csrs).

Default scalar configurations advertise `Zfbfmin` in both `riscv,isa` and
`riscv,isa-extensions`. The X3 device tree and the VCU118 vector device tree
(the loader's default, selected by `--vector` on `frost_boot_image.py` and
`load_software.py`; `boards/vcu118/dts/frost_vcu118_vector.dts` is the one of
the design without RVY, 100 MHz CPU and timebase) advertise V with Zvbb, Zvbc,
Zvdot4a8i, Zve32f, Zve32x, Zve64d, Zve64f, Zve64x, Zvfbfmin, Zvfbfwma, Zvfh,
Zvfhmin, Zvkb, Zvkg, Zvkn, Zvknc, Zvkned, Zvkng, Zvknha, Zvknhb, Zvkt, `zvqdotq`,
and the `Zvl*b` length guarantees up to the build's `VLEN`. The vector trees
list `Zvl32b`, `Zvl64b` and `Zvl128b`, plus `Zvl256b` and `Zvl512b` at the
corresponding widths. X3 and the default VCU118 vector tree advertise
through `Zvl256b`. For VCU118,
`frost_boot_image.py --vlen` and the U-Boot `VLEN` build variable select the
length for Linux and flash device trees. The generated tree omits Zvfh when
`FROST_VECTOR_ZVFH=0`, omits both dot-product names when `FROST_VECTOR_DOT4=0`,
omits each BF16 token when its RTL switch is set to `0` (`FROST_ZFBFMIN=0`,
`FROST_VECTOR_ZVFBFMIN=0`, `FROST_VECTOR_ZVFBFWMA=0`). Disabling either
minimum also requires `FROST_VECTOR_ZVFBFWMA=0` on vector builds.
The default vector trees list Zfbfmin, Zvfbfmin and Zvfbfwma in both
properties with two or four FP lanes. At VLEN 256 or 512 with Zvfbfmin the
two-lane unit uses dedicated BF16 read-ahead by default. Four lanes use
general FP read-ahead for eligible operations. Setting
`FROST_VECTOR_BF16_ROLLING=0` keeps the same ISA.
Use matching RTL switches when packaging.

All three vector widths also support Zvvmtls, Zvvmttls, Zvvi4i32mm,
Zvvi8i32mm, Zvvi16i32mm and Zvvbf16fp32mm. The
[matrix switches](#integrated-matrix-extension) select those names
independently of the vector BF16 pipeline.

Those builds set `misa.V` and have `ELEN=64` (with `VLEN=256` on X3 and
default VCU118 `--vector`, or `VLEN` 128/256/512 with VCU118 `--vlen`). These entries describe the vector capabilities for Linux ISA
discovery. In the pinned Debian 7.3 kernel, the RISC-V vector-crypto (`Zvkned`,
`Zvknha`/`Zvknhb`, `Zvkg`, `Zvkb`, `Zvbb`) and carry-less CRC32 (`Zbc`)
implementations reside in `lib/crypto` and `lib/crc`: `aes-lib`,
`ecb-aes-lib`, `cbc-aes-lib`, `cts-cbc-aes-lib`, `ctr-aes-lib`, `xts-aes-lib`,
and `sha224/256/384/512-lib` are built in, while `chacha`, `gcm` (instantiated
as `gcm_base(ctr-aes-lib,ghash-lib)` through `tcrypt mode=35`),
`crc32-cryptoapi`, and `crc32c-cryptoapi` are loadable modules.
[`crypto_selftest.py`](crypto_selftest.py) checks the expected `/proc/crypto`
self-test set for the running kernel release (supporting both Linux 6.12's
`arch/riscv/crypto` modules and Linux 7.3's `lib/crypto` drivers). Without
`--vector` the packer's VCU118 device tree describes the scalar configuration.
For the RVY hybrid design, `--rvy-hybrid` adds its extensions, and the memory
must end below the capability tag table. `load_software.py` takes the design
from the programmed image's record; without one it takes the hybrid design with
the vector unit, at 125 MHz, and `--no-rvy-hybrid --vector` selects the vector
build without RVY, at 100 MHz.

With `--dtb`, `--rvy-hybrid` requires a tree that names `y` and `zyhybrid`, and
`--rvy-purecap` (the purecap-only design, for which the packer writes no tree)
one that names `y` without `zyhybrid`; both hold the memory below the table.
Without either the tree may name neither.

The `Zvdot4a8i` extension (formerly `Zvqdotq`) defines the packed byte dot
products. Its `vdot4a*` mnemonics share the earlier `vqdot*` encodings.
By default, FROST vector device trees list both `zvdot4a8i` and `zvqdotq` in
`riscv,isa` and `riscv,isa-extensions` so software can look up either
spelling.

In `frost_boot_image.py`, use `--zvdot4a8i` (alias `--zvqdotq`) to advertise
both names in a generated vector tree. This requires V and conflicts with
`FROST_VECTOR_DOT4=0`. X3 selects V by default. On VCU118, use `--vector`. To
omit both names from a generated tree, use `--no-zvdot4a8i` (alias
`--no-zvqdotq`) or set `FROST_VECTOR_DOT4=0`.

With `--dtb`, the packer checks each ISA property present on hart 0. For a
vector tree, `--zvdot4a8i` requires at least one of the two names in each
property and `--no-zvdot4a8i` requires neither. With neither option, a
supplied vector tree may list either name, both or neither unless
`FROST_VECTOR_DOT4=0`, which forbids both. A scalar tree must omit both names.
In `riscv,isa`, the packer ignores versions and accepts a first multi-letter
name immediately after the single letters. In `riscv,isa-extensions`, only a
bare name counts.

The [pinned Debian kernel](#kernel) recognizes neither name, so
`/proc/cpuinfo` does not list the dot products and `riscv_hwprobe` has no bit
for them. llama.cpp at commit `08c00f2becc85024ef5cb4d705e402bf9a65b0a0` also
recognizes neither name; its RISC-V feature probe checks only the standard V
bit.

`frost_isa_probe dot4` runs `vdot4a.vv` in a child and checks for
a signed result of 40 and a zero `vstart`. Use `--expect present` to require
that result or `--expect absent` to require `SIGILL` at the dot product
instruction (at the initial `vsetivli` on a scalar hart). The default
`--expect auto` accepts either outcome. Execution can succeed without a
device tree advertisement. The probe reports `dt_zvdot4a8i` for the claim in
hart 0's `riscv,isa-extensions` and `hw_zvdot4a8i` for successful
execution. A trap with either advertised name fails in every mode with
`dt_claims_zvdot4a8i_but_sigill`.

### Integrated Matrix Extension

Vector trees at VLEN 128, 256 and 512 advertise the enabled groups of Zvvm
0.9.0 in both `riscv,isa` and `riscv,isa-extensions`. All three groups
are enabled by default. Scalar trees omit them.

| Group | Device tree names | Probe mask |
| --- | --- | --- |
| Tile transfers | `zvvmtls`, `zvvmttls` | 1 |
| Integer products | `zvvi4i32mm`, `zvvi8i32mm`, `zvvi16i32mm` | 2 |
| BF16 products | `zvvbf16fp32mm` | 4 |

`frost_boot_image.py --no-zvvm` omits the names. Use
`FROST_LINUX_ZVVM=0` for the same effect with Make. The
[hardware switches](../fpga/README.md#vector-and-floating-point-switches)
select the instructions firmware can use.
`--zvvm` requires all three groups. A supplied DTB may omit supported
extensions. Each ISA property present must agree on the matrix names,
must omit unsupported groups and must match an explicit request to list
all or none. The vector BF16 read-ahead setting does not affect the
BF16 matrix product.

Run `frost_isa_probe zvvm` to check all four transfers and all four
compute forms in separate children. It checks results, `fflags`, `vstart`
and exact fault PCs, and rejects advertisements for absent instructions.
In automatic mode a supported group may execute even when hidden. Use
`--expect present` for all eight instructions, `--expect absent` for none,
or `--zvvm-mask N` with the sum of the group values for a partial build.
The suite includes the check. For ptrace the probe records the kernel
response to a full-width write, writes the standard eight bits, then
checks the canonical value after restore. All other vector context cases
compare the complete `vtype`, including the upper fields. After first use,
fork and exec with vectors enabled, the probe checks that the initial
`vsetvli` for e16, m1 reports the expected lambda code with `bs` and both
alternate formats clear.

On the pinned Debian kernel a debugger can read a process's vector
registers but can write them only with the upper `vtype` bits cleared.
The kernel rejects values above 255 on both base-vector and Zvvm builds.

### Other device tree properties

The generated DTB declares the
[implemented extensions and profile properties](../hw/rtl/README.md#supported-risc-v-extensions),
including Sstc, Smaia, Ssaia, Smstateen, Ssstateen, Sscofpmf, Sstvala, Svade,
Svinval, Svpbmt and Svvptc, 64-byte
`riscv,cbom-block-size`, `riscv,cboz-block-size` and `riscv,cbop-block-size`,
and `mmu-type = "riscv,sv39"`. Userspace uses RV64 ELF and the LP64D
ABI. The ISA list includes Zihintntl, Zimop, Zcb and Zcmop. Svvptc tells Linux that a PTE changed from invalid to valid becomes
visible to the walker within a bounded time without `sfence.vma`, so the
kernel can omit that synchronization for those mapping updates. An access
right after the store can still take a page fault, which a retry resolves
([Ordering page-table stores](../hw/rtl/cpu_and_mem/cpu/README.md#ordering-page-table-stores)).
Other PTE changes retain their existing address-translation synchronization
requirements. No FROST translation structure retains an invalid PTE
indefinitely: the TLBs never install a PTE with V clear, the walker reads page
tables coherently through the L1D probe, and the instruction MMU expires both
its fault memo and completed registered refusals every 64 clocks. Even a refusal copied from the memo on its expiry
edge is dropped within 128 clocks. Trap, xRET and FENCE-class full flushes
also drop memo entries and verdicts, including a response on the flush edge.

Svpbmt: OpenSBI sets `menvcfg.PBMTE` when the DTB lists `svpbmt`, and Linux
then maps `ioremap` regions with PBMT = IO and write-combining or
non-coherent-DMA remaps with PBMT = NC (`_PAGE_IO_SVPBMT`,
`_PAGE_NOCACHE_SVPBMT`, patched in by the kernel's alternatives). Device pages
are uncached by their PMA already, so every MMIO driver behaves as before; an
NC or IO page over DDR uses the configured uncached alias through the coherent
DMA port into the coherent home and L2. On systems with a coherent DDR cache,
CPU and device accesses to DDR share L2. Non-cacheable and I/O reads of DDR
can still hit there, and an NC/IO store or coherent device write can remain
dirty in L2 until written back. Every permitted `cbo.inval` therefore executes
as `cbo.flush` at every privilege (`CBIE` reads back `11` when written with `11`), so
invalidation never discards an NC/IO store or finished coherent device write. Loads issue at the
ROB head, and alias stores retire after their bus response. Interrupts and
debug halts wait for an accepted IO load to retire. An interrupted NC memory
load can replay on return.
The [CPU memory-type description](../hw/rtl/cpu_and_mem/cpu/README.md)
details the ordering for each physical address range.
The VCU118's alias lies above 4 GiB
([VCU118 memory map](../boards/vcu118/README.md#memory-and-reset)). For
apertures of 4 GiB and larger, the top 2 GiB has no alias. Switching between
cacheable and uncached views requires
`fence iorw, iorw; cbo.flush; fence iorw, iorw` for the location. The NIC's
`dma-coherent` property keeps its normal DMA buffers cacheable; its IO
register mappings exercise PBMT without using the DDR alias. On the X3 and
VCU118, `/proc/cpuinfo` lists `svpbmt` in its `isa` line.

Ssnpm: the DTB lists `ssnpm`, and the pinned Debian `trixie-backports` 7.3
kernel enables `CONFIG_RISCV_ISA_SUPM`, offering user pointer masking (Supm):
`prctl(PR_SET_TAGGED_ADDR_CTRL, PR_TAGGED_ADDR_ENABLE | PMLEN << 24)` sets
`senvcfg.PMM` for the process, and the kernel grants the smallest of FROST's
PMLEN 7 and 16 that covers the request (HWASAN's 8 tag bits get 16). With
MXR clear, U-mode scalar and vector data accesses, AMOs, LR/SC and CBOs
ignore the top PMLEN address bits. Masking does not affect instruction
fetch or effective S-mode data accesses.
`riscv_hwprobe` reports `RISCV_HWPROBE_EXT_SUPM` and `/proc/cpuinfo` lists
`ssnpm`. `frost_supm_probe` verifies discovery, tagged loads and stores,
syscall untagging, and `SIGSEGV` faults on tagged accesses after disabling
tagging. It logs the granted length and accepts at least 7 for a request
of 7. Requests of 8 and 16 must both return 16.

Svnapot: the DTB lists `svnapot`. With `CONFIG_RISCV_ISA_SVNAPOT` and
hugetlb enabled, Linux offers 64 KiB hugetlb pages (`hugepages-64kB`). A
workload must allocate and map such pages to use NAPOT PTEs; ordinary boot
and the supplied Linux stress workload do not exercise them. The walker
translates the requested 4 KiB page, so a resident 64 KiB range occupies
sixteen TLB entries. Linux invalidates a changed range with an address fence
for each 4 KiB page or a fence covering the address space. A single address
fence removes that page's entry; ASID filters spare global entries.

## Counters and mcounteren

FROST implements `cycle`, `time`, and `instret` as 64-bit Zicntr CSRs; `time`
reads the CLINT's `mtime`. The rv32-only `*h` aliases are illegal
instructions at every privilege level.

Two WARL registers gate counter access below M-mode. S-mode needs the
counter's bit set in `mcounteren` (0x306); U-mode needs it set in both
`mcounteren` and `scounteren` (0x106). M-mode is never gated. A blocked access
is an illegal instruction (`mcause` 2, `mtval` the instruction's bits).

| CSR | Behavior |
|---|---|
| `mcounteren`, `scounteren` | CY, TM, IR and HPM3..10 occupy bits 10:0; bits 31:11 read zero and ignore writes. Both reset to `0x7ff`. |
| `mcountinhibit` (0x320) | CY (bit 0), IR (bit 2), and HPM3..10 (bits 10:3) inhibit their counters. TM and bits 31:11 read zero. |
| `mcycle` (0xB00), `minstret` (0xB02) | Accept full 64-bit M-mode writes |
| `mhpmcounter3`-`10` (0xB03-0xB0A), `mhpmevent3`-`10` (0x323-0x32A) | Writable 64-bit machine counters. An event field (bits 55:0) of N selects counter N's fixed event; counters 8, 7 and 4 also accept the translation selectors 16, 17 and 18, and counters 3, 6 and 5 the cache refill selectors 19, 20 and 21 (see below). Vector builds accept `0x020..0x02f` on all eight counters. With the profiling counters, every counter also accepts `0x100 + index` for indices in `PerfHpmEventSelectable` (see [Profiling events through perf](#profiling-events-through-perf)); any other value selects zero and disables counting. Bits 63:60 are the Sscofpmf OF, MINH, SINH and UINH bits; VSINH, VUINH and bits 57:56 read zero. |
| `mhpmcounter11`-`31`, `mhpmevent11`-`31` | Machine-mode reads return zero and writes are ignored. |
| `hpmcounter3`-`10` (0xC03-0xC0A) | Read-only aliases, gated by counter enables in S/U modes. |
| `hpmcounter11`-`31` (0xC0B-0xC1F) | Read-only zero in M-mode; accesses raise illegal instruction on writes or below M-mode (`mcounteren` bits 11..31 are hardwired zero). |
| `scountovf` (0xDA0) | Sscofpmf: read-only OF bits 3..10. M reads all of them; S reads those set in `mcounteren`; U access is illegal. |

Counters 9 and 10 count cycles and retired instructions like `mcycle` and
`minstret`, with Sscofpmf overflow and privilege filtering. OpenSBI v1.9 with
Sscofpmf but without Smcntrpmf does not fall back to the fixed counters for
these events, so the DTB maps `cycles` to counter 9 and `instructions` to
counter 10.

### Sscofpmf

A counter whose 64-bit count wraps sets its `mhpmevent` OF bit. If OF was
clear, the wrap also sets `mip.LCOFIP` (interrupt 13), which `mideleg` bit 13
routes to S-mode, where it appears in `sip`/`sie` and `stopi`. LCOFI has the
lowest default priority, below STI. OpenSBI detects Sscofpmf by reading
`scountovf`, delegates LCOFI, and programs MINH and the requested SINH/UINH
filters; the kernel's `riscv-pmu-sbi` driver takes the overflow interrupt
through the AIA `stopi` path, reads `scountovf`, and clears `sip.LCOFIP`.
This is the mechanism `perf record` and `perf top` sample with. Retirement
events (branches, mispredictions, instructions) count in the privilege the
instruction retired in; the other events count in the privilege of the cycle
they occur in. Debug Mode counts as M. Smcntrpmf is not implemented, so the
fixed counters `mcycle` and `minstret` count in every privilege.

OpenSBI's SBI PMU uses `mcountinhibit`, `mcycle`, and `minstret` to stop,
start, and preload the fixed counters, and its privileged-version probe
requires `mcountinhibit` before it sets `menvcfg.STCE`. OpenSBI hands the
kernel `scounteren=0x2`, so userspace starts with only `rdtime`; the kernel
decides whether to allow direct `rdcycle` and `rdinstret`.

Userspace counts cycles and instructions through `perf_event_open`
(`PERF_COUNT_HW_CPU_CYCLES`, `PERF_COUNT_HW_INSTRUCTIONS`), which Linux serves
through the SBI PMU. The DTB's `riscv,pmu` node maps both events to
counters 9 and 10. Standard events map retired branches, branch mispredictions,
ITLB read misses, and L1D permission misses. Permission misses include
atomic requests that require cache permission. Raw selectors 3 through 10
select branches, mispredictions, L1 ITLB misses, DMMU walk requests, L1D
permission misses, store-queue capacity stalls, cycles, and retired
instructions, respectively. Both translation-miss events include requests
answered by the second-level TLB. Selector 6 counts accepted scalar data
requests from the DMMU after misses in both the 16-entry L1 DTLB and its
256-entry S1 4 KiB cache, including requests from LR, SC, AMOs and cache-block
operations. SQ stalls cover one source of backend stalls. The DMMU walk and
SQ stall events are exposed only through `riscv,raw-event-to-mhpmcounters`.
Three raw translation selectors share those counters: 16 counts page-walker busy
cycles on counter 8, 17 counts SFENCE.VMA and SINVAL.VMA TLB invalidates on counter 7, and
18 counts CSR-requested translation-state flushes (any `satp` access, or an `mstatus`
write that changes MPRV, or MPP while MPRV is set) on counter 4. The sum of
L1 ITLB misses and DMMU walk requests (selectors 5 and 6) counts instruction
and scalar data requests to the second-level TLB and walker, including
second-level TLB hits and excluding DTLB misses answered by the S1 cache.
Dividing walker busy cycles (selector 16) by that sum gives busy cycles per
request when only those requesters use the walker. Vector and
misaligned-access assist walks also add busy cycles, so the numerator can
be positive with a zero denominator. CSR-requested flushes can preserve
ASID-tagged TLB entries. Three raw
cache refill selectors follow: 19 counts L1I refills (lines the L1I requests
from the L2, including the fetch provider's next-line prefetches) on counter
3, 20 counts L2 demand misses (lines the coherence home reads from memory for
CPU and DMA requests) on counter 6, and 21 counts L2 prefetch misses (lines
the L2 prefetcher reads from memory) on counter 5. The generic
`L1-icache-load-misses`, `LLC-load-misses` and `LLC-prefetch-misses` events
map to them; `perf stat -e r13,r14,r15` names them as raw events. A counter
counts either its fixed event or its alternate selector, so selector 19
replaces branches on counter 3, and 20 and 21 replace DMMU walk requests and
L1 ITLB misses.
The L1I event counts allocations that fetch a line, including speculative
fetches that are later discarded. L2 events count accepted memory line reads,
including reads that return an error. A prefetch fill stays a prefetch event
when a demand joins it. A zero fill sends no read and contributes no event.
`LLC-load-misses` includes instruction reads, page-table walks, data ownership
fills and coherent DMA or NIC traffic. Multiple requests sharing a fill
contribute one memory read. The coherent L1D leaves its refill taps zero;
its permission-miss event remains separate from these L2 line reads.

The cache observer and `cpu_ooo` each register the refill pulse before the
CSR logic samples it. Privilege filtering uses the hart's mode at that
sample, including for DMA traffic. A refill caused before a privilege
transition can therefore count in the mode after the transition.

### Vector events through perf

Vector device trees map raw events `r20` through `r2f` to any of counters
3–10, including builds with `PERF_COUNTERS=0`. Use
`perf stat -e '{r9:u,r20:u,r21:u,r22:u,r23:u,r24:u,r25:u,r26:u}' -- ./workload`
for elapsed user cycles, vector activity and six useful beat counts.
The PMU samples privilege at the observed pipeline stage. Drain outstanding
work before leaving the region. The [event table](../docs/vector-pmu.md)
explains overlapping events and how partial beats affect utilization.

### Profiling events through perf

A build with the profiling counters (`build.py --perf-counters`,
`PERF_COUNTERS=1`) counts the events in `PerfHpmEventSelectable` on any of
`mhpmcounter3` through `mhpmcounter10`. Use raw selector `0x100 + index`,
with the index from the
[counter reference](../hw/rtl/cpu_and_mem/cpu/cpu_ooo/perf/README.md#profiling-events-on-the-hpm-counters).
The L2 writeback, prefetch and DMA group at indices 134 through 140 is available only
in the profiling bank. Unsupported indices select zero. The HPM counters
apply the usual overflow and privilege filtering. The DTB's
`riscv,raw-event-to-mhpmcounters` maps the whole range with one masked entry
(`<0x0 0x100 0xffffffff 0xffffff00 0x7f8>`), and the
generic events map onto them:

| perf event | SBI event | mhpmevent | Counts |
|---|---|---|---|
| `stalled-cycles-frontend` | `0x8` | `0x102` | Front-end bubble cycles (profiling index 2) |
| `stalled-cycles-backend` | `0x9` | `0x101` | Dispatch stall cycles (index 1) |
| `L1-icache-loads` | `0x10008` | `0x16a` | L1I accesses (index 106) |
| `LLC-loads` | `0x10010` | `0x172` | L2 accesses (index 114) |
| `L1-dcache-load-misses` | `0x10001` | `7` | L1D permission misses (counter 7; includes stores) |

FROST's `mvendorid` and `marchid` read zero, so the kernel's perf JSON event
tables cannot key on them; the events have no names in `perf list`, and
`perf stat -e r1NN` counts them by code, for example:

```sh
perf stat -e cycles,instructions,stalled-cycles-frontend,stalled-cycles-backend -- ./app
perf stat -e r102,r101,r112,r12a,r12e,r16c,r174 -- ./app
perf stat -a -e r100,r120,r117,r118 -- sleep 5
```

Named events need a registered `marchid` and a `tools/perf/pmu-events/arch/riscv`
entry. Without the profiling counters (`PERF_COUNTERS=0`), the `0x100 + index`
codes and the four generic events mapped to them (`stalled-cycles-frontend`,
`stalled-cycles-backend`, `L1-icache-loads`, and `LLC-loads`) count zero;
`L1-dcache-load-misses` uses counter 7's fixed event and counts in every build.

HPM storage and event counting are independent of the optional profiling
counters. `frost_stress --counters` counts a child process
running a fixed workload, from its exec to its exit, and the boot stress
payload reports cycle, instruction, time, and IPC deltas for its own workload.

## Kernel

[`debian_kernel.py`](debian_kernel.py) downloads Debian's riscv64 kernel and
headers from snapshot.debian.org and checks their sizes and SHA-256 sums.
Transient transfer errors, including a response that ends before all bytes
arrive, allow two retries after 20 and 110 seconds.
On both fresh extraction and cache reuse, it checks that all 20 options in
`REQUIRED_KERNEL_CONFIG` are built in (`=y`). They cover APLIC and IMSIC
interrupts, RISC-V ISA and SBI PMU support, the 8250 driver and its console,
device-tree serial port discovery, syscon reset,
networking, debugfs and the [`/dev/mem` restrictions](#memory-map). A failure
lists every missing, disabled or modular option.
The pinned release is `7.3.4+deb13-riscv64`
(`7.3.4-1~bpo13+1` from Debian 13 `trixie-backports`); the snapshot, package
versions, and checksums are in the script. FROST runs this kernel unmodified,
with its NIC and memory error drivers built as separate modules.

Its subcommands, `fetch`, `release`, `image`, `module`, and `initramfs`,
print their result on stdout and progress on stderr. `module` and `initramfs`
are described under [Driver modules](#driver-modules). `FROST_DEBIAN_KERNEL_CACHE`
overrides the default `linux/debian-kernel` cache. Native and container
builds can use the cache concurrently, and an incomplete entry is rebuilt.

To move to a new Debian kernel, change the pinned values in `debian_kernel.py`,
rebuild the test images, and install the same release on each Debian NFS root as
the [Debian guide](../docs/debian_nfsroot.md#operation) describes. Then rerun
the Linux boot checks.

A replacement kernel selected with `FROST_LINUX_KERNEL` must provide:

| Option | Why |
|---|---|
| `CONFIG_MMU`, `CONFIG_ARCH_RV64I`, `CONFIG_64BIT` | Sv39 RV64 kernel in S-mode. Leave `CONFIG_RISCV_M_MODE` unset. |
| `CONFIG_RISCV_SBI` | Runs under OpenSBI and calls the SBI interface |
| `CONFIG_RISCV_APLIC`, `CONFIG_RISCV_APLIC_MSI`, `CONFIG_RISCV_IMSIC` | Built-in APLIC MSI delivery and IMSIC interrupt files for wired interrupts and IPIs. All three are enabled in the pinned kernel. |
| `CONFIG_RISCV_ISA_SUPM` | User pointer masking (Supm) through `senvcfg.PMM` and `prctl(PR_SET_TAGGED_ADDR_CTRL)`. Enabled in the pinned kernel and verified by `frost_supm_probe`. |
| `CONFIG_RISCV_PMU`, `CONFIG_RISCV_PMU_SBI` | Cycle and instruction counters through the SBI PMU |
| `CONFIG_RISCV_MISALIGNED` | Handles misaligned accesses once the kernel takes FWFT delegation. The pin selects it through `CONFIG_RISCV_PROBE_UNALIGNED_ACCESS`; `CONFIG_RISCV_EMULATED_UNALIGNED_ACCESS` also works. |
| `CONFIG_BINFMT_ELF`, `CONFIG_FPU` | ELF userspace with LP64D hard float |
| `CONFIG_BLK_DEV_INITRD` | External initramfs through `linux,initrd-*`. A compressed initramfs also needs its `CONFIG_RD_*` decompressor; the test initramfs is uncompressed. |
| `CONFIG_DEVTMPFS`, `CONFIG_TMPFS`, `CONFIG_PROC_FS`, `CONFIG_SYSFS` | Mounted by the test initramfs's inittab. It mounts devtmpfs itself, so `CONFIG_DEVTMPFS_MOUNT` is not needed (the pin leaves it unset). |
| `CONFIG_SERIAL_8250`, `CONFIG_SERIAL_8250_CONSOLE`, `CONFIG_SERIAL_OF_PLATFORM` | Console on the ns16550a alias, found through the DT. Build these in: the test initramfs has no serial modules. |
| `CONFIG_OF`, `CONFIG_OF_EARLY_FLATTREE` | Device-tree probing and the early console (`earlycon=uart8250,mmio32,0x40001000`) |
| `CONFIG_NET`, `CONFIG_INET`, `CONFIG_PACKET` | Packet sockets for `frost_nettest`, and IPv4 for an NFS root |
| `CONFIG_MODULES`, or the drivers built in (`CONFIG_NETDEVICES`, `CONFIG_ETHERNET`, `CONFIG_NET_VENDOR_FROST`, `CONFIG_FROST_NET10G`, `CONFIG_FROST_MEMERR`) | The `frost_net10g` driver for the `frost,net10g` node and `frost_memerr` for `frost,memory-error`. The pin loads both as modules ([Driver modules](#driver-modules)). |
| `CONFIG_DEBUG_FS` | The memory error driver's manual scrub and self-test files. The hardware regression requires the self-test. |
| `CONFIG_NFS_FS`, `CONFIG_NFS_V3` | The kernel's NFS client, needed for either kind of [NFS root](#nfs-root): the kernel performs the mount even when an initramfs requests it. The pin builds both as modules, which its initramfs carries. |
| `CONFIG_ROOT_NFS`, `CONFIG_IP_PNP` (`CONFIG_IP_PNP_DHCP` for `ip=dhcp`) | Only for a kernel that mounts the NFS root itself from `ip=` and `nfsroot=`. That kernel also needs the NFS client and the NIC driver built in. The pin has neither option. |
| `CONFIG_CGROUPS`, `CONFIG_UNIX` | Required by systemd on the NFS root, which needs the cgroup v2 hierarchy but no particular controller (the pin enables the usual ones). `CONFIG_AUTOFS_FS`, `CONFIG_TMPFS_POSIX_ACL`, and `CONFIG_TMPFS_XATTR` are recommended. systemd's other requirements, and the seccomp support it recommends, are kernel defaults. |

The test image boots with `ipv6.disable=1`: Debian's kernel builds IPv6 in,
and its autoconfiguration frames would loop back through the NIC and fail
`frost_nettest`'s idle checks. IPv4 cannot be turned off on an NFS root, and
the kernel may send ARP requests for the server while the interface is
looped back. `frost_nettest` captures every frame of the interface and
accepts such a frame only when the packet counters, the frames the kernel sent
and their looped copies all agree; see
[the package README](buildroot-external/README.md) for the rules.

## Driver modules

`debian_kernel.py module` builds the [NIC driver](frost-net10g/README.md) and
the [memory error driver](frost-memerr/README.md) against the pinned kernel's
headers and checks each module's name and `vermagic` release against that
kernel (and symbol CRCs when `CONFIG_MODVERSIONS` is enabled; the pinned
7.3.4 kernel leaves `CONFIG_MODVERSIONS` unset, so `vermagic` release matching
is exact). The image build compiles the modules with Buildroot's cross
toolchain; a standalone build uses `FROST_LINUX_CROSS_COMPILE` or `--cross`.

`debian_kernel.py initramfs` appends the modules and a startup script for
each to Buildroot's `rootfs.cpio` as a second cpio archive, which the kernel
unpacks after the first, so Buildroot does not rebuild. Each script checks
`uname -r` before it loads its module, then prints
`FROST_NET10G_MODULE_PASS <release>` or `FROST_NET10G_MODULE_FAIL <reason>`,
and `FROST_MEMERR_MODULE_PASS <release>` or
`FROST_MEMERR_MODULE_FAIL <reason>`, before login. `FROST_NET10G_MODULE`
and `FROST_MEMERR_MODULE` name prebuilt modules to use instead of building
them.

For NFS boots, install the NIC driver through DKMS and include it in
the distribution's initramfs, as the
[driver guide](frost-net10g/README.md#an-nfs-root-needs-the-module-in-the-initramfs)
describes. The memory error driver is not needed to mount the root: the
Linux regression uses each named root's DKMS build for the patrol
and scrub checks. [Memory error driver guide](frost-memerr/README.md)

The memory error driver queues scrubs for reported corrected-error addresses.
Its background patrol attempts one 8-byte read per 64-byte line on online
System RAM pages and skips unreadable lines. See the
[driver guide](frost-memerr/README.md) for the patrol settings and checks.

## NFS root

The [Ubuntu setup guide](../docs/ubuntu_nfsroot.md) describes how to build
and export each riscv64 root. The distribution's initramfs carries the NFS
client and the
[NIC driver](frost-net10g/README.md#an-nfs-root-needs-the-module-in-the-initramfs).
The export must allow read-write access from the board without root squashing.

`sw/apps/linux_boot` reads these environment variables, which the loader
passes through:

| Variable | Purpose |
|----------|---------|
| `FROST_LINUX_NFSROOT` | Export as `<server-ip>:/<path>`. Leave unset for an initramfs-only boot with the generated DTB. |
| `FROST_LINUX_IP` | Kernel `ip=` value; defaults to `dhcp` and requires `FROST_LINUX_NFSROOT` |
| `FROST_LINUX_KERNEL` | Absolute path to a replacement kernel `Image` |
| `FROST_LINUX_INITRD` | Absolute path to a replacement initramfs |
| `FROST_LINUX_DTB` | Absolute path to a compiled device tree blob (`.dtb`) packed instead of generating one |
| `FROST_LINUX_EXTRA_BOOTARGS` | Extra kernel command-line words appended to generated bootargs (`--extra-bootargs`). Refused with `FROST_LINUX_DTB`, rejects DTS-unsafe/control characters and lines reaching `COMMAND_LINE_SIZE` (1024 bytes), and leaves bootargs unchanged when empty. Prebuilt images use the boot arguments in their embedded DTB. |
| `FROST_LINUX_MAC` | Primary 10G port's MAC address in a generated DTB, default `02:11:22:33:44:55` |

The packer copies a supplied DTB unchanged. Set bootargs, MAC addresses,
clocks and the memory node in that tree. When packing an initramfs, set
`linux,initrd-start` and `linux,initrd-end` in `/chosen` to its packed range.

A supplied DTB must describe a single enabled memory bank starting at
`0x80000000`, within the selected board or simulator capacity. Its usable
size bounds the packed images. The packer checks the board compatible
(`frost,x3` or `frost,vcu118`), enabled hart 0's vector ISA, and the timer and
peripheral clocks. A tree without a board compatible identifies VCU118 through
its RJ45 or boot SPI node, and X3 through Svpbmt without those nodes. When
Svpbmt identifies X3, both ISA properties must agree if both are present. The
chosen initrd range must match the packed initrd exactly and be absent for a
boot without one. The loader uses the DTB address passed by the staged BRAM
shim to validate prebuilt images. A sparse DDR image must supply the entry
words for both firmware and payload, at offsets 0 and 2 MiB. The initramfs
must begin immediately after the 64 KiB DTB slot and include every word
through the final padded word. Regenerate prebuilt images after changing the
board, memory size or payload. The packer rejects OpenSBI heap-size overrides.

Each binary supplied to `frost_boot_image.py` must be nonempty, even when
a footprint is specified. Omit `--initrd` and leave `FROST_INITRD` unset for
a boot without an initramfs. For custom raw inputs, supply
`--payload-footprint` and `--firmware-footprint` in bytes if the live spans
exceed their binary files. Include BSS, stacks, scratch space and heap.
Linux Image headers provide the kernel span. A raw binary carries no such
metadata, so its author must check any undeclared space, including for flash
images. Firmware must fit below the payload at DDR + 2 MiB. The smoke linker
also bounds the complete payload to its one mapped 2 MiB page.

Pack the raw kernel Image with the matching `/boot/initrd.img-<version>`.
On Ubuntu use [the extracted EFI payload](../docs/ubuntu_nfsroot.md#extract-the-ubuntu-kernel-image).
On Debian the raw file is `/boot/vmlinux-<version>`. The Linux regression
selects the pinned pair for each configured system.
[Regression setup](../docs/ubuntu_nfsroot.md#linux-regression)

A static IP uses `<client>::<gateway>:<netmask>:<hostname>:<device>:off`, for
example `192.0.2.2::192.0.2.1:255.255.255.0:frost:eth0:off`. Each interface on
a shared network needs its own locally administered MAC. The packer rejects
malformed, multicast, and all-zero addresses. For a generated VCU118 tree it
derives the RJ-45 MAC by incrementing the primary address's last octet modulo
256. If that produces an all-zero address it uses `00:00:00:00:00:01`.
The default RJ-45 address is `02:11:22:33:44:56`.

With a generated DTB and both `FROST_LINUX_NFSROOT` and
`FROST_LINUX_INITRD` set, the packer writes bootargs for initramfs-tools'
NFS boot (`boot=nfs`) and an NFSv3 mount over TCP.

```
earlycon console=ttyS0 boot=nfs root=/dev/nfs nfsroot=<server-ip>:/<path>,vers=3,tcp,hard rw ip=<FROST_LINUX_IP>
```

With `FROST_LINUX_NFSROOT` alone, the packer packs no initramfs. With the
generated DTB, the kernel mounts the root itself. That needs a replacement
kernel with `CONFIG_IP_PNP`, `CONFIG_ROOT_NFS`, the NFS client and the NIC
driver built in. The pinned Debian kernel uses the NIC driver as a module
and needs the initramfs for NFS boot. Both paths mount with `nolock`, so
file locks are local to the board.

With a generated DTB and `FROST_LINUX_NFSROOT` unset, the kernel runs
`/sbin/init` from the initramfs. A replacement initramfs must provide that
entry point. Debian's initramfs-tools image starts at `/init` and uses the
NFS boot above.

## Images and testing

`sw/apps/linux_boot` builds the images the FPGA loader writes: `sw.{mem,txt}`
is the boot shim for low BRAM, `sw_ddr.{mem,txt}` is the DDR image, and
`sw64.mem` is the shim in dword rows for the 64-bit data BRAM. By default the
DDR image holds OpenSBI, the pinned Debian kernel, and the test initramfs from
the [Buildroot flow](buildroot-external/README.md).

Linux boots are supported on X3 and VCU118 hardware and tested under QEMU.
RTL simulation covers
OpenSBI and directed bare-metal tests, but not a full Linux boot. On the
board, the [hardware regression](../fpga/README.md#hardware-regression) boots
each configured system from its NFS root. With the NFS and image overrides unset,
`fpga/linux_boot_soak.py` repeatedly boots the test image on X3 and scalar
VCU118.

The NFS-root stage accepts systemd `running`, or `degraded` when all failed
units are `session-N.scope` units with `Result=resources`, and logs the
tolerated scopes. It runs the static NIC loopback test from `/dev/shm` after
dropping dentry and inode caches. The test opens counter and carrier files
while the link is up, then holds the interface down for 65 seconds to expire
NFS's default directory attribute cache. It reads through those descriptors
during loopback. The shell restores the link through files opened before
the test, then checks NFS writes and sync.

CI boots the packaged kernel and initramfs on QEMU's `virt` machine (with
`ssnpm=true`) with 256 MiB using both bundled OpenSBI and FROST's firmware. A
third boot uses FROST's firmware and 3 GiB of RAM starting at `0x8000_0000`.
Each boot must report successful module loads, one lowercase `ok` for each
`frost_sigprobe` variant in order from `v0` through `v10`, signal-probe
completion, userspace stress and `frost_supm_probe` passes, and a login prompt.
The probe reports every selected result and exits unsuccessfully if any
variant fails. The 3 GiB boot also requires Linux's `NODE_DATA` allocation
above 4 GiB. CI accepts a clean exit or the expected timeout at login.
Other exits, failure tokens and kernel panics fail the check even if the
prompt appeared. The producer checks the extracted Debian banner and all
six firmware, kernel, device-tree and initramfs files before upload.
This checks firmware and Linux use of high physical memory on
QEMU. It does not exercise FROST's RTL, DDR controller, or NIC traffic above
4 GiB.


### Opt-in RVA23 user state

The separate state bundle uses a scalar launcher with a version 2 manifest.
Use `python3 tests/rva23_linux.py build --suite rva23_u_state --libc musl --out DIR`
inside the pinned environment. For glibc supply `--libc glibc --prefix PREFIX
--sysroot ROOT` and a matching private root archive. Run
`python3 tests/rva23_qemu.py --manifest DIR/build.json --root BASE.cpio
--image SHA256_ID --out PAIR`. The musl archive is
`linux/build-mmu/images/rootfs-frost.cpio`. The firmware comes from the same
image directory. The host retains both child statuses, signals and independent
deadline flags before checking either leg. Replay with
`python3 tests/rva23_linux.py verify --suite rva23_u_state --manifest DIR/build.json
--records PAIR/on/run.jsonl`. The other leg must remain alongside it.

Each V-enabled cell runs policy, first use, runnable process handoffs and
native signal checks. Each vector image contains all 32 registers at the
length read after the first vector instruction. For a deployed root, the
checker uses the largest `Zvl*b` guarantee in the device tree to set the
expected image size. The paired QEMU profile uses VLEN 256.
The observer arms PID-filtered tracing before waking
the worker on a private shared futex. The disposable V-enabled QEMU boot
also temporarily disables the tagged syscall ABI to check rejection, then
restores it before the matrix. The V-disabled boot uses the same binaries and requires
an exact first-word illegal instruction. The guest needs tracefs and a matching
loader and library set. A paired emulator receipt covers only that staged root.
Deployed roots require independent discovery and execution evidence. The
default build and the version 1 execution bundle keep their original interface.

Hardware has no `v=false` switch, so a hardware root is checked one boot at a
time. The bundle directory needs a file named `pair` holding exactly 32
lower-case hexadecimal digits with no trailing newline; the launcher exits with
status 2 on anything else. Run
`./frost_rva23_launch --suite rva23_u_state --manifest ./build.json` there and
check the saved output with `python3 tests/rva23_linux.py verify
--suite rva23_u_state --single-boot --nonce DIGITS --manifest DIR/build.json
--records RECORDS.jsonl`. The checker requires all five stages of each of the eight
compiler cells, the loader trials and the timebase from the guest's device
tree. Its V-off control is the policy stage, whose child has V clear in its
`AT_HWCAP` and traps on its first vector word while `hwprobe` and the
launcher's own `AT_HWCAP` keep V. The disabled-tagging check runs only under
the emulator. The guest's C library and loader must be the build sysroot's
files, since the checker compares their hashes.

In each loader trial, the launcher runs the child in a minimal C-locale
environment (`LC_ALL=C`, `LANG=C`, `PATH=/bin:/usr/bin`) with close-on-exec
capture descriptors and a close-on-exec error pipe so no extra descriptors
cross `execle`. Pre-exec setup failures emit an 8-byte tagged packet
(`0x50524501`, `errno`) with exit status 126 and silent stderr.
Missing-interpreter failures emit a 4-byte `ENOENT` packet, zero
`sched_process_exec` events, exit status 127, and silent stderr.
Missing-`DT_NEEDED` fixture failures require EOF (0 bytes) on the error pipe,
one matching same-PID `sched_process_exec` event, normal exit status 127, empty
payload stdout, no stop at `main()`, and the exact C-locale primary
missing-file diagnostic naming `libstatefixture.so` (musl may emit secondary
`Error relocating` lines for the fixture symbol `state_ready` only). Each
loader record also binds the private-root staged file digests (`root_files`)
and, for every working control (`checks[i].obs`), the child's live
`/proc/<pid>/maps`, `/proc/<pid>/exe`, and private-root resolved library
hashes to the audited bundle.

To check a multi-boot campaign tying `rva23_u_exec` and `rva23_u_state`
together, run `python3 tests/rva23_linux.py verify-campaign --campaign
CAMPAIGN.json` (add `--require-full` to require both `musl` and `glibc`).
Version 1 campaign files contain exactly `version` (`1`), `target`, `libcs`,
`state_mode`, and `boots`. `target` must match `state_mode`:
`x3-rva23-non-h` admits only `single-boot` (requiring two slots, `<libc>-1`
and `<libc>-2`, for each libc listed in `libcs`; pass `--require-full` to
require both `musl` and `glibc`), while `qemu-virt` admits only `paired`
(requiring `<libc>-N` slots backed by `verify_pair()`). Each boot entry has
exact keys `slot`, `libc`, lowercase UUID `boot_id`, 32-hex `nonce`,
`exec` (`manifest`, `manifest_sha256`, `records`, `records_sha256`), and
`state` (`manifest`, `manifest_sha256`, `audit_sha256`, `records`,
`records_sha256`), where `audit_sha256` pins the sibling `audit.json` beside
the state manifest. In `paired` mode, `state.records` pins `on/run.jsonl` and
`verify_pair()` validates both legs' receipts, locks, logs, and console
replays while the campaign checks that `exec`, `on`, and `off` agree on
non-empty `kernel`, `root`, and `firmware` (note that the default
`rva23_qemu.py` emulator profile sets `zicbom=false`, so a `qemu-virt`
campaign requires an `exec` transcript satisfying the X3-derived
`rva23_u_exec` discovery contract). The campaign and underlying verifiers
reject duplicate JSON keys in manifests, audits, transcripts, and paired
metadata, malformed non-object shapes, reused boot labels, nonces, paths, raw
digests, or canonical parsed-record digests, digest drift, and empty
transcripts, always printing a JSON summary with exit status 0 on pass or 1 on
failure. Version 1 `rva23_u_exec` transcripts do not embed a kernel `boot_id`
or run nonce, so binding `exec` evidence to the same physical boot as `state`
remains a capture-protocol responsibility outside the standalone v1 format.
