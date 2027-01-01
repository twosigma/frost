<!--
   Copyright 2026 John Goodacre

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

# VCU118 Evaluation Board Target

The VCU118 target uses `xcvu9p-flga2104-2L-e`, the shared FROST subsystem,
a USB-UART console, status LEDs, one DDR4 controller, and two Ethernet
interfaces: RJ-45 and QSFP1 lane 0. It has 256 KiB of
BRAM, a 32 KiB instruction cache, a 128 KiB data cache, and a 4 MiB L2 cache.
The L1I uses four ways, 256 sets and 32-byte lines; it is indexed by the
translated line address, so its 8 KiB ways create no virtual aliases, and its
256-deep banks occupy the same block RAMs as the 16 KiB default's 128-deep
ones. The L2 uses four ways, 16,384 sets and 64-byte lines. The board top
passes `L1I_CACHE_BYTES` and `L2_CACHE_BYTES` through the shared subsystem.
The subsystem defaults are 16 KiB and 2 MiB. The software loader
defaults to `L1I_TEST_BYTES=32768` and `FROST_L2_CACHE_BYTES=4194304` for
VCU118 applications. Exported values take precedence. Unset both variables
to use the board's cache geometry for the tests.

## Board integration

`vcu118_clock.sv` generates the CPU and CPU/4 clocks with an MMCM driven by
`SYSCLK1_300`, in a configuration selected at synthesis. The default build, the
RVY hybrid design with the vector unit, runs at 125 MHz, and with `--no-vector`
at 100 MHz. `--no-rvy` builds the design without RVY: scalar at 200 MHz, or with
`--vector` at 100 MHz. `--cpu-clock-hz` selects another MMCM setting: 100 or
200 MHz for a scalar build, and 100, 125, 150 or 162.5 MHz for an RVY build with
the vector unit; without RVY the vector build's clock is fixed. The loader takes
the clock from the image's metadata. For an image without metadata, pass its
vector and hybrid settings explicitly. Set `FROST_CPU_CLK_HZ` if the scalar or
RVY vector image uses a nondefault CPU clock. The purecap firmware is built with
`FPGA_CPU_CLK_FREQ`, which defaults to `build.py`'s clock for the design and also
sets the device tree's clocks (`dts/gen_device_tree.py --cpu-clock-hz`).
The DDR controller uses its independent reference input. The optional GTY
CPU clock wrapper is outside the active board file list.
The networking build generates the GTY and SGMII PCS/PMA cores.

The board's clock-source jumpers must select the SYSCLK1_300 source. The
Rev 2.0 board defaults to 0.85 V VCCINT; earlier revisions use 0.72 V.

| Signal | Pins | Bank | SLR |
|---|---|---|---|
| SYSCLK1_300 | G31/F31 | 47 | 1 |
| CPU reset, SW5 | L19 | 73 | 2 |
| FPGA UART TX/RX | BB21/AW25 | 64 | 1 |
| Status LEDs | AT32, AV34, AY30, BB32 | 40 | 0 |
| DDR reference | E12/D12 | 71 | 2 |

The console uses the CP2105 standard port, interface 1, at 115200 baud.
`hw_regression.py` prefers the interface 1 entry in `/dev/serial/by-id/`,
then another CP2105 entry, then `/dev/ttyUSB0`. Select a different console with
`--serial`. The loader transfers the application over JTAG. The LED bits
report clock lock, DDR initialization completion, heartbeat and the reset button.

`pblock_slr2` contains movable logic from the FROST subsystem, DDR subsystem
and DDR initializer. The XDC creates the region directly and assigns that
logic to SLR2. The clock generator's dedicated primitives are excluded from the
region. Configuration primitives remain at their fixed device sites. Peripheral
pins span multiple SLRs; top-level reset and status logic is outside that
hierarchy selection.

The vector unit defaults to two floating-point lanes at all three register
lengths. With `--vector --vlen 256` or `--vector --vlen 512`, add
`--vector-fp-lanes 4` to issue up to four independent arithmetic elements
together. VLEN 128 requires two. See the [area comparison](../../docs/vector_fp_lanes.md).

The vector build (the default RVY hybrid build at 125 MHz, or
`./fpga/build/build.py vcu118 --no-rvy --vector`) includes the
256-bit vector unit (`VECTOR=1`, `VLEN=256`, `VECTOR_ADVERTISE=1`, advertising
`misa.V`). Without RVY, the expanded vector configuration uses a 100 MHz CPU
clock in synthesis, the DDR block design, and the embedded boot ROM; the scalar
CPU clock is 200 MHz. The vector build tools read
`fpga/common/vcu118_vector_cpu_clock_hz.txt`, and the checked-in vector device
tree carries the same setting. The build applies `constr/vcu118_vector.xdc`
after `constr/vcu118.xdc` through synthesis, optimization, and placement to
move the vector-unit hierarchy (`gen_vector_unit.u_vec_unit`, including its register
file) out of `pblock_slr2` into `pblock_vec_slr1` in SLR1. The XDC reuses the
region when a checkpoint already contains it. The first routing pass uses
`AggressiveExplore`, followed by up to three improving `AggressiveExplore`
physical-optimization passes after routing. With RVY as well,
`constr/vcu118_rvy_vector.xdc` follows it and lets the SoC peripherals leave
SLR2, which the capability logic would otherwise fill; the 10G MAC stays there,
beside its transceiver. `--no-rvy` alone omits the vector unit and leaves
`constr/vcu118.xdc`, the rated scalar clock configuration, and the default
implementation directives
unchanged.

The scalar VCU118 device tree advertises Zfbfmin by default. The checked-in
vector tree (`dts/frost_vcu118_vector.dts`) and the default VLEN 256 trees
generated with `--vector` on `frost_boot_image.py` or `load_software.py`
advertise V, Zvbb, Zvbc, Zvdot4a8i, Zve32f, Zve32x, Zve64d, Zve64f, Zve64x,
Zvfbfmin, Zvfbfwma, Zvfh, Zvfhmin, Zvkb, Zvkg, Zvkn, Zvknc, Zvkned, Zvkng,
Zvknha, Zvknhb, Zvkt, `zvqdotq`, Zvl32b, Zvl64b, Zvl128b and Zvl256b. Both
`riscv,isa` and `riscv,isa-extensions` list the packed dot products
under the current name `Zvdot4a8i` and the former name `Zvqdotq`. Generated
trees list length guarantees up to the selected VLEN and omit both dot-product
names when advertisement is disabled. The scalar and vector trees both list
`svpbmt` and Zfbfmin.
The default vector tree lists all three BF16
extensions at VLEN 128, 256 and 512. At VLEN 256 and 512, the two-lane default
uses dedicated BF16 read-ahead. Four lanes use general FP read-ahead for
eligible streams. Both settings advertise the same extensions, even if
read-ahead is disabled.

At every vector width the generated trees also list the enabled
[Zvvm 0.9.0 groups](../../linux/README.md#integrated-matrix-extension)
for tile transfers (Zvvmtls and Zvvmttls), integer products (Zvvi4i32mm,
Zvvi8i32mm and Zvvi16i32mm) and BF16 products (Zvvbf16fp32mm).
The BF16 matrix extension is independent of rolling.

### Cluster memory in SLR1

`--memory-link-stages N` (0 to 3, default 0) puts N register stages on the
[links around the cluster memory](../../hw/rtl/cpu_top/README.md#hart-and-cluster-memory-links).
`--split-cluster-slr1` also moves the cluster memory to SLR1 and needs two or
more stages:

```bash
./fpga/build/build.py vcu118 --memory-link-stages 2 --split-cluster-slr1
```

The split has been checked on netlist models only. Vivado has not yet run on
this layout.

The optimization and placement steps then apply
`constr/vcu118_cluster_slr1.xdc` after the other constraint files. The hard
region `pblock_cluster_slr1` in SLR1 holds the coherent home, L2, arbiters,
prefetcher and DMA ingress. The hart, the memory fabric, the SoC and the DDR
controller stay in SLR2. The fabric serves the hart's uncached ports, which
have no register stages. Each link has its sending registers in the sender's
SLR and its receiving registers in the receiver's SLR, in
`pblock_cluster_slr1` and `pblock_links_slr2`. The vector unit keeps its own
region, so with `--vector` SLR1 holds both the vector unit and the cluster
memory.

The optimization and placement steps stop if a link register has no region or
was merged into a shift register, or if a link does not have registers in both
SLRs. The line client's four links are needed only with the misaligned-access
engine or the vector unit. The event link's valid input is tied high, so
synthesis can remove its valid registers. In that case the steps also stop
unless a bit of the event payload passes from its first stage in the sending
SLR's region directly into its second stage in the receiving one. A stage of
that payload is 45 bits, the L2's cache and write events, whichever of them
synthesis keeps. So the steps also stop if the highest payload register is not
a base or recognized replica at bit 44 of the last stage, or if a payload
register has a generate scope or loop that does not match its stage and link
kind.

After placement, the build reads every net that crosses an SLR boundary and
prints `FROST_SLR_CROSSING` lines in the log. It stops if a net of the cluster
memory or its links does not run from a register to registers, or if a link's
net enters anything but a register's data input. The one exception is a valid
or credit-return bit (on links that have a return channel; `KIND 0` links do
not), which may pass through one LUT on the receiving side that adds the reset
or holds a waiting probe, when driven by a base or recognized `_rep` or
`_replica` sending register and driving only the data inputs of the next
stage's register and of its `_rep` or `_replica` copies (the suffix check
parses at the same boundary used for grouping, so trailing `_q_reg[n]` tokens in
a suffix are rejected). Copies of the sending register (including for accepted
return LUTs) must take data from the same net. The build also stops unless each
link's valid bit crosses in the link's direction from its first stage into its
second, into that register and every copy of it. Any register whose name adds a
suffix to a stage register's name is checked as a copy, while each stage group
used as crossing evidence must contain a base register name or recognized `_rep`
or `_replica` replica. Only a link's own stage registers count: not a register
of the same name in another block, nor a `return` register on a `KIND 0` link,
nor a register in a generate scope or loop that does not exist for that link's
kind, credit mode and configured stage count (flattened names remain accepted),
and two differently named registers for one stage stop the build. Where the event
link has no base or recognized replica valid registers, a bit of its payload
must cross in the same way instead, from its first stage into the second stage
of the same bit. Nets that leave a reset leaf register, carry the look-ahead
reset into reset leaf registers or come from a clock buffer are counted and do
not stop the build. So are the vector unit's own crossings and those of logic
outside the cluster memory and its links. The log also counts the crossing
registers in SLR boundary sites. The check runs once, on the placed design.
After a failure the placed checkpoint and its reports remain in `work_place_*`.

The default build has direct links and keeps the cluster memory in
`pblock_slr2`.

### Clock and reset constraints

The PCS/PMA IP supplies the SGMII reference clock constraint. The reset
button and UART receive input are asynchronous inputs; the UART receiver
uses a two-register synchronizer. MDC clocks the bidirectional MDIO
interface. The sequencer drives MDIO during the startup writes and releases
it during read turnaround. After startup it polls the PHY's receive-error
counter and clears it after each acknowledged read.

For both the 10G (`nic_mac`) and 1G (`nic_1g_mac`) MACs, `constr/vcu118.xdc`
bounds the two TX reset assertion branches independently (`core_clk` to
`sync_*/chain_q_reg*/PRE` with `3.0 ns -datapath_only`, then `1.0 ns`
non-datapath-only bounds on `sync_req -> req_sample_q_reg[0]/D`,
`sync_core -> core_hold_q_reg*/PRE`, and `core_hold_q_reg[2] ->
core_sample_q_reg[0]/D` so TX-domain hold and removal checks stay active) and
confines `set_false_path` to `u_rx_reset` presets. On the 1G interface,
`vcu118_eth1g.sv` registers `clk_ok_q` on `i_clk_div4` (driving `o_tx_clk_ok`,
`o_rx_clk_ok`, and `o_phy_status[PhyStatusBitGtResetDone]`), and
`constr/vcu118_cdc.tcl` verifies `div4` launches and rejects PCS launches into
those synchronizer pins; legacy `-from $pcs_clk` selectors over `u_clk_ok_sync`
and `u_phy_status_sync[0][1]` in `constr/vcu118.xdc` remain preserved until
post-implementation endpoint review confirms safe narrowing.

The final timing check reads each MAC's Gray event and FIFO pointer buses
from the bus-skew report and resolves its cell selectors against the linked
design, including literal lists and nested pin and net queries. It warns
when a required bus lacks a constraint that includes all first-stage cells
and their drivers together.

## Memory and reset

The board has two physical 80-bit DDR4 interfaces. This target uses one
interface in banks 71–73 with 64 data bits and eight ECC bits, exposing
2 GiB at CPU address `0x80000000`. The CPU bridge uses 512-bit AXI data,
31-bit region offsets and five-bit IDs. The CPU and JTAG loader share the
controller through SmartConnect. The `ddr_ecc` stage reads the controller's
ECC registers through a JTAG control window at region offset `0x80000000`.
The CPU's memory error unit reports DDR AXI errors.

Physical addresses are 33 bits, and the 2 GiB of DDR has two views:

| Physical address | View |
|------------------|------|
| `0x0_8000_0000` to `0x0_FFFF_FFFF` | DDR, cached |
| `0x1_8000_0000` to `0x1_FFFF_FFFF` | The same DDR, uncached: the Svpbmt alias, at the DDR address plus 4 GiB |

For an Svpbmt NC or IO page over DDR, the page-table walker returns the alias
address, with bit 32 set. The SoC sends each access to the alias through the
coherent DMA port into the coherent home and L2 at the DDR address, so both
views use the same 31-bit region offsets and the DDR interface never sees an
alias address. On systems with a coherent DDR cache, CPU and device accesses
to DDR share L2. Non-cacheable and I/O reads of DDR can still hit there;
accordingly, every permitted `cbo.inval` executes as `cbo.flush` so
invalidation never discards an NC/IO store or coherent device write held in
L2. The alias is not in
the PMA map. An untranslated access to it raises an access fault, and so does an
access through a page-table leaf whose own frame is in the alias or in the
unused range `0x1_0000_0000` to `0x1_7FFF_FFFF`. The VCU118 device trees and
boot image list `svpbmt`, so OpenSBI sets `menvcfg.PBMTE` and Linux can use
PBMT page attributes. Pair a DTB that lists `svpbmt` with an FPGA image built
with this alias; an older 2 GiB image faults NC and IO mappings over DDR.

The CPU performs plain misaligned loads and stores to cached DDR in hardware
by default. Misaligned accesses to low BRAM or mapped device registers raise
the address-misaligned exception (cause 4 or 6). To use firmware emulation,
build with `fpga/build/build.py vcu118 --no-misaligned-hw`. This sets the
top-level `MISALIGNED_HW` parameter to 0. Disabling the cached tier also
leaves the engine out.

Power-up, a press of SW5 or loss of CPU clock lock resets the DDR
controller and discards the contents of the mapped 2 GiB. The wrapper asserts
the reset inputs for the subsystem, initializer, JTAG DDR loader, SmartConnect
and DDR transport even if both clocks stop. The core samples reset on CPU
clock edges.
Loss of lock also clears the calibration-ready synchronizer. Without RVY the
transport releases when the clock is locked and SW5 is released. With RVY
the controller's UI reset also resets the transport, SmartConnect, both
masters, initializer and calibration synchronizer. It leaves the controller's
own reset input independent. After all reset sources clear, the transport
waits for 16 CPU/4 edges and three CPU edges. The initializer leaves reset
three CPU clock edges after the transport. Once synchronized calibration
is ready, it starts at offset zero and writes a full 64-byte word of zeros
to every address in the region to establish its ECC bits.

The address and data channels hold their payloads until accepted and insert
an idle cycle after each transfer. The CPU and JTAG loader wait for the
entire sweep, including the last OKAY write response. A write error holds
them in reset until the next controller reset starts another sweep. The
wrapper releases the subsystem reset input after 20 consecutive CPU clocks
with initialization complete and synchronized calibration high. Each bad
sample restarts the full interval and cancels a pending DDR JTAG release.
The loader leaves reset two CPU/4 edges after the subsystem input rises.
It then stays live until SmartConnect resets.
Core release also waits for the subsystem synchronizer, the 65,536-cycle
CPU/4 startup delay and any BRAM load to finish.

Loss of calibration alone holds the core in reset. It preserves the
completed sweep and leaves the transport, write mux and any released
DDR JTAG loader running so accepted requests can drain. Recalibration
then releases the core without clearing memory again. The DDR port must
retain accepted work while SmartConnect is live. With RVY a UI reset
restarts the full sweep, including the tag table. Without RVY a lost scrub
response during a controller-only reset can stall initialization until
SW5 is pressed or clock lock is lost.
The controller provides ECC, but this wrapper does not forward its error
telemetry to the CPU memory error unit.

## Ethernet and boot controller

The RJ-45 port uses the DP83867 PHY and an SGMII PCS/PMA connected to a
pluggable 1G GMII MAC block (`nic_mac_1g`) paired with its own `nic_engine`
in full-duplex mode. Its registers occupy `0x40022000`
and use APLIC source 2. The PHY reports the negotiated copper link through
SGMII. QSFP1 lane 0 uses a GTY channel and a 10GBASE-R MAC block (`nic_mac_10g`)
paired with its own `nic_engine`. Its NIC
registers occupy `0x40030000` and use APLIC source 4. Both NIC engines use coherent
DMA through the shared memory hierarchy and talk to their MAC blocks across the
same core-clock 64-bit AXI4-Stream and sideband boundary.

With the 100 MHz vector CPU clock, that boundary carries up to 6.4 Gb/s of
frame data per direction before DMA stalls and frame overhead. The QSFP
link still operates at 10 Gb/s. Its core stream requires at least 156.25 MHz
to carry 10 Gb/s of data at one beat per cycle. The RX FIFO absorbs bursts.
Its high-water mark can generate IEEE 802.3x PAUSE frames for a peer that
honors them. Sending PAUSE is opt-in. Sustained ingress that exhausts the receive
buffers causes frame drops and increments the RX overflow counter.

SW5 or loss of CPU clock lock sets a reset catcher even with CPU/4
stopped. The first two returning CPU/4 edges reset PHY management.
The PHY must supply a stable 625 MHz reference by the end of the
programmed settling interval. The PCS configuration and link decoder
use the same synchronized 125 MHz loopback selection.

The PCS reset and both PLL locks are each synchronized to CPU/4 before
they form the 1G NIC's clock-ready level, so a lost lock is seen even with
the 125 MHz clock stopped. After synthesis, `constr/vcu118_cdc.tcl` bounds
the PCS reset crossing. It stops the build if a PCS launch reaches the
NIC's clock-ready samples or an exception hides their hold check.

The PHY management sequencer completes the existing bootstrap before polling
DP83867 RECR. Each acknowledged read is followed by a dummy write to clear the
saturating counter; polling does not rewrite link configuration. Samples remain
stable until the NIC acknowledges them. Missing PHY responses leave the last
sample unchanged. The FCS diagnostic slots are reserved and read zero because
this PHY exposes no FCS error count; use the MAC's `rx_mac_bad_fcs` instead. See the [NIC counter map](../../hw/rtl/peripherals/nic/README.md).

The boot controller at `0x40023000` provides SPI transfers through
STARTUPE3, DDR status and a programming port that writes low data SRAM and
the instruction copy in the code region. SPI control and the SRAM address
register honor byte strobes. The byte-transfer command uses the low byte,
and the word-transfer and SRAM-data commands require a full word payload.
Write the byte address to `0x40023010` and each data word to `0x40023014`.
Present limitation: VCU118 boot SRAM writes through port A do not invalidate
CPU reservations. Keep the writer off every byte of the target from `LR.W`
or `LR.D` through its `SC`. After programming, wait for bit 1 of
`0x40023004` to clear and execute `FENCE I,R` before reading the data. Begin
any LR/SC update with a fresh `LR`. Executing new code also requires
`FENCE.I`. The initial BRAM application loads an FSBL from flash into
executable SRAM. The FSBL waits for DDR calibration and ECC scrub, then
checks for aliasing by flushing and rereading address probes. For each of
OpenSBI, the device tree and U-Boot, the FSBL validates the flash header,
copies the payload into DDR and checks the CRC-32 over the loaded bytes. A
CRC mismatch halts the FSBL before handoff and leaves the payload in DDR.
With this flash boot path, Linux `reboot` requests SYSRESET. The surviving
BRAM ROM reloads these stages and U-Boot returns to the `frost=>` prompt.
`poweroff` halts with power still applied.

## Build and load

Run from the repository root with Vivado and the RISC-V toolchain available.
The Vivado license must cover the target device.

```bash
./fpga/build/build.py vcu118
python3 fpga/program_bitstream/program_bitstream.py vcu118
python3 fpga/load_software/load_software.py vcu118 hello_world
```

For the design without RVY, pass `--no-rvy` to the build and
`--no-rvy-hybrid` to the loader and regression commands, with `--vector` on each
for its vector configuration.

```bash
./fpga/build/build.py vcu118 --no-rvy --vector
```

Repeat the programming command above before loading applications. The
default list includes `vec_dot4_q4_bench`, which uses VLEN 256 or 512. On a
128-bit build, select the stages explicitly. See
[stage selection](../../fpga/README.md#hardware-regression) for the standalone
CoreMark-PRO sweep.

```bash
python3 fpga/load_software/load_software.py vcu118 vec_state_test --no-rvy-hybrid --vector
python3 fpga/load_software/load_software.py vcu118 linux_boot --no-rvy-hybrid --vector
./fpga/hw_regression.py --board vcu118 --no-rvy-hybrid --vector vec_state_test
```

`build.py vcu118 --vector --vlen 128` (or `512`) builds the vector unit at
another register length. Synthesis records the built width alongside the
checkpoint and bitstream; `load_software.py` and `hw_regression.py` read that
metadata when present, reject mismatched `--vlen` or device-tree settings, and
otherwise expect the matching `--vlen` on vector-width applications and
`linux_boot` (whose device tree names `Zvl32b` up to `Zvl<VLEN>b`).

`--build-dir` selects an external build directory. Pass its generated
`.bit` file with the programmer's `--bitstream` option. Target selection and
hardware-server options are described in the [FPGA guide](../../fpga/README.md).

Software loading uses separate JTAG AXI masters for BRAM and DDR.
With RVY the [DDR interlock](../README.md) permits image access only
during the reset hold and only below offset `0x7F000000`. The loader
puts the CPU in reset, transfers the DDR image and then the BRAM image, and
releases the CPU with its last write. A load interrupted between those two
writes leaves the CPU in reset, even after a press of SW5, until another load
completes or the FPGA is configured again. See
[software loading](../README.md#jtag-based-software-loading).

The Linux application packages OpenSBI, the kernel, device tree and initramfs
for the same JTAG loading path. Linux uses the board's DDR capacity unless
`FROST_LINUX_MEM_SIZE` selects a smaller supported allocation.

```bash
python3 fpga/load_software/load_software.py vcu118 opensbi_smoke
python3 fpga/load_software/load_software.py vcu118 linux_boot
```

The default RVY hybrid bitstream runs the same kernel and firmware as the design
without RVY. For it the loader names that build's extensions in the device tree
and clips Linux's memory below the capability tag table. Programs and their
heaps must stay below the table too, as the repository's links keep them.

The purecap OpenSBI and U-Boot run on that bitstream as well when they are built
with `make -C sw/uboot firmware FROST_PURECAP=1 FROST_PURECAP_HYBRID=1`. U-Boot
then starts an ordinary riscv64 kernel with `booti`, in integer pointer mode.
The packer's `--extra FILE@ADDRESS` preloads a kernel and an initramfs beside
U-Boot, and `sw/uboot/configs/frost_purecap_linux.config` builds a U-Boot that
starts them.
For a bitstream with the vector unit add `VECTOR=1`, which makes the device tree
name V as `linux_boot --vector` does; `FPGA_CPU_CLK_FREQ` names a clock other
than the one `build.py` takes for that design (125 MHz, or 100 MHz without
`VECTOR=1`).

Use the serial console to interact with Linux. U-Boot provides an interactive
console, SPI flash commands and network loading through the Ethernet NICs.

## Flash boot and U-Boot

Flash boot requires a Rev 2.0 board with QSPI configuration memory; earlier
revisions have BPI flash. The configuration flash holds the FPGA image at
offset zero, in the first 64 MiB of the 128 MiB part, and the four
software stages from `0x04000000`. Each software stage has a
32-byte header with its load address, length, entry address and CRC-32.
The boot stages reject invalid bounds and
checksums. The ROM loads the FSBL at reset; the FSBL enters OpenSBI, which
starts U-Boot in supervisor mode. No JTAG software load is needed for this
path. The FSBL is a flash stage, not a standalone JTAG application.

Build the ROM, FSBL and device tree for the selected clock. U-Boot reads
the SPI clock frequency from the device tree. The
STARTUPE3 clock and MISO routes cross between SLR2 and SLR1. To allow
28.6 ns for that round trip and two CPU cycles for synchronization, the
boot stages limit SCK to 12.5 MHz at 200 MHz (divider 8) or about
8.33 MHz at 100 MHz (divider 6). A divider counts CPU cycles per
half SCK period.

| Stage | Flash offset | Load address | Maximum payload |
|---|---|---|---|
| FSBL | `0x04000000` | `0x00004000` | 79 KiB |
| OpenSBI | `0x04100000` | `0x80000000` | 1 MiB minus 32 bytes |
| Device tree | `0x04200000` | `0x82200000` | 128 KiB |
| U-Boot | `0x04300000` | `0x80200000` | 1 MiB minus 32 bytes |

Build the firmware and pack the software image from the repository root:

```bash
./scripts/frost.py run make -C sw/uboot firmware
python3 fpga/flash/make_flash_image.py --output /path/to/boot.bin
python3 fpga/flash/program_flash.py --boot-image /path/to/boot.bin \
  --fpga-image /path/to/vcu118_frost.bit --output-dir /path/to/flash-output \
  --prepare-only
```

The U-Boot build fetches its pinned v2026.10 source revision into
`sw/uboot/build/source`. OpenSBI uses the repository's FROST configuration.
By default the firmware is for the default bitstream: `bootrom` and `fsbl` are
built for its 125 MHz clock and `dts/gen_device_tree.py` writes the hybrid
design's device tree (scalar, or vector at `VLEN` 128, 256 or 512). `VECTOR=0`
is for the scalar hybrid design, and `FPGA_CPU_CLK_FREQ` for another clock.

For the design without RVY, pass `RVY_HYBRID=0` (and `--no-rvy-hybrid` to the
packer). The scalar device tree is compiled from `dts/frost_vcu118.dts`. For
non-RVY vector firmware, set `RVY_HYBRID=0 VECTOR=1` and choose `VLEN=128`,
`256` or `512` (default 256), and pass the same length to the packer:

```bash
./scripts/frost.py run make -C sw/uboot firmware RVY_HYBRID=0 VECTOR=1 VLEN=512
python3 fpga/flash/make_flash_image.py --no-rvy-hybrid --vector --vlen 512 --output /path/to/boot_vector.bin
```

The non-RVY vector build uses `dts/frost_vcu118_vector.dts` and sets both ISA
properties for the selected length. It writes `frost_vector.dtb` at 256,
`frost_vector_v128.dtb` at 128 and `frost_vector_v512.dtb` at 512 in
`boards/vcu118/`. The RVY hybrid flash build (`RVY_HYBRID=1`) writes
`frost_hybrid.dtb` for the scalar design and `frost_hybrid_vector.dtb`
(`_v128` and `_v512` at those lengths) for the vector design; the packer picks
the tree by `--vlen`.

Component overrides on the packer are `--fsbl`, `--opensbi`, `--dtb`, and
`--uboot`.

Use the FPGA configuration's ISA switches when building the vector DTB.
The vector tree lists the six implemented matrix extensions by default.
Use `FROST_LINUX_ZVVM=0` to omit them.
Setting `FROST_VECTOR_DOT4=0` omits both `zvdot4a8i` and `zvqdotq` from
`riscv,isa` and `riscv,isa-extensions`. The programmer checks vector presence
and length in the packed device tree against the configuration record
adjacent to the `.bit` file. That record is required at VLEN 128 and 512.
At VLEN 256 and for scalar images, the programmer also accepts configuration
files without a record.

`dts/frost_vcu118.dts` is also the description every other build's tree is
generated from. `dts/gen_device_tree.py` holds what differs for each build
(the extensions advertised, the memory size, the model string) and writes
`dts/frost_vcu118_purecap.dts` for the RVY purecap build; after changing
either, run `python3 boards/vcu118/dts/gen_device_tree.py --write`.

Remove `--prepare-only` to program the selected VCU118 configuration flash.
Use `--target-exact` and `--hw-server-url` to select a cable and server.
`--boot-only` replaces `--fpga-image` when updating the four software
partitions. Supply `--vlen 128` or `--vlen 512` for those vector configurations.
Select SPI configuration boot mode for startup from flash. The programmer
erases and verifies the ranges in its generated configuration-memory file.

The mode switch is SW16. Positions 2, 3 and 4 are M2, M1 and M0 (ON = 1);
position 1 is not a mode bit. Set **ON / OFF / OFF / ON** for Master SPI
(M[2:0] = 001). With M[2:0] = 101 (JTAG) the FPGA ignores the flash, the user
LEDs stay dark, and `boot_hw_device` fails. Read the pins from an unconfigured
device with `list_property` on `REGISTER.CONFIG_STATUS.SLR0.*` after
`refresh_hw_device`. The pins update as the switch moves. LED 0 lights when
the CPU clock locks and LED 1 lights once DDR initialization finishes. LED 2
blinks and LED 3 follows SW5.

U-Boot stops at `frost=>`. Its environment is volatile; `saveenv` is not
supported. It provides `sf` commands for flash access and DHCP, ping and TFTP
through either NIC. For RJ-45 network loading, set the server address and use
that interface. This example loads a kernel, a DTB and an initramfs; the
command chain stops on a failed transfer:

```text
setenv ethact ethernet@40022000
setenv autoload no
setenv serverip 192.0.2.1
dhcp && tftpboot 0x84000000 Image && tftpboot 0x88000000 frost.dtb && tftpboot 0x88100000 rootfs.cpio && booti 0x84000000 0x88100000:${filesize} 0x88000000
```

The kernel and initramfs must support the FROST NIC and the selected root
filesystem. The software flash image contains firmware and a DTB, without a
kernel or root filesystem.

OpenSBI configures the hart from the flash DTB, and Linux reads the DTB that
`booti` passes. Use the same device tree profile for both and replace them
together. OpenSBI sets `menvcfg.CBZE` when the flash DTB lists `zicboz`. Linux
then zeroes pages with `cbo.zero`, sets `senvcfg.CBZE` for user space and
reports the extension and its 64-byte block through `riscv_hwprobe`, all from
the `zicboz` entry and `riscv,cboz-block-size` in its own DTB. A kernel DTB that
lists `zicboz` needs a flash DTB that lists it too: `cbo.zero` in supervisor
mode requires `menvcfg.CBZE`. In the same way, OpenSBI sets `menvcfg.CBCFE`
and sets `menvcfg.CBIE` to 11 when the flash DTB lists `zicbom`; without them
`cbo.clean`, `cbo.flush` and `cbo.inval` are illegal in supervisor mode.
`CBIE` keeps reading back 11, and every permitted `cbo.inval` executes as
`cbo.flush`.

The Linux build can compose the test initramfs with the driver modules and
startup scripts for its pinned Debian kernel, then wrap it as `rootfs.uimg`:

```bash
./scripts/frost.py run make -C sw/apps/linux_boot rootfs.uimg
```

The target uses `mkimage` from `PATH` or the built U-Boot host tools;
`MKIMAGE` selects another executable. Serve the matching kernel `Image`,
the VCU118 DTB and `rootfs.uimg` over TFTP. Use this command chain after
selecting the interface and server as above:

```text
dhcp && tftpboot 0x84000000 Image && tftpboot 0x88000000 frost.dtb && tftpboot 0x88100000 rootfs.uimg && booti 0x84000000 0x88100000 0x88000000
```

The wrapped image supplies its length to U-Boot. The composed test
initramfs includes the NIC loader; RJ-45 DHCP and SSH key setup are
described below.

The initramfs runs a key-only SSH server (password logins are disabled). Add
your public key by appending a second newc cpio archive that holds
`root/.ssh/authorized_keys` (mode 600, directory mode 700) to
`sw/apps/linux_boot/rootfs.cpio`, then wrap it again with `mkimage -A riscv -O
linux -T ramdisk -C none` and copy it to the TFTP directory. Keep the keys
outside the repository.

### 10G throughput benchmark

`nic_bench` measures what the 10G NIC and its DMA engine move with the port's
TX looped back to its RX, for example by a QSFP28 loopback module in QSFP1. It
uses both 256-entry rings with one unused slot each from bare metal (polled,
no Linux), checks every frame's length and outcome, compares one frame in 32 byte for byte, and prints
frame-byte and wire-byte rates for frame sizes from 64 to 9000 bytes, with the
NIC's error counters. The 10GBASE-R MAC rate is 10 Gb/s on the wire.

```bash
export RISCV_PREFIX=riscv64-unknown-elf-
python3 fpga/load_software/load_software.py vcu118 nic_bench
```

The full benchmark requires an external loopback and is excluded from unattended
test sequences. The `NIC_BENCH_QUICK` build uses raw MAC loopback
and a short frame plan for functional simulation.

## Linux over NFS

Both Ethernet interfaces support the shared Linux NIC driver and NFS boot.
Follow the [NFS setup guide](../../docs/ubuntu_nfsroot.md) to prepare the server.
A scalar image uses [Debian](../../docs/debian_nfsroot.md).
For the Debian example below, prepare the kernel, NIC module and initramfs.
Use `vcu118` for the JTAG loader's board
argument. The supplied device trees enumerate QSFP1 as `eth0` and RJ-45 as
`eth1`; use `eth1` in the kernel `ip=` parameter for RJ-45 and preserve that
interface's configuration in Debian.

```bash
FROST_LINUX_KERNEL=/path/to/Image \
FROST_LINUX_INITRD=/path/to/initrd.img \
FROST_LINUX_NFSROOT=192.0.2.1:/srv/nfs/debian \
FROST_LINUX_IP=192.0.2.2::192.0.2.1:255.255.255.0:frost:eth1:off \
python3 fpga/load_software/load_software.py vcu118 linux_boot
```

The default MAC addresses are `02:11:22:33:44:55` for QSFP1 and
`02:11:22:33:44:56` for RJ-45. The JTAG packer's `FROST_LINUX_MAC` sets the
first address; RJ-45 uses the next last octet. Each interface needs a unique
address on its network. The Buildroot test initramfs starts DHCP on RJ-45
when it has no IPv4 address. Its SSH server accepts keys; include a
`root/.ssh/authorized_keys` file in the rootfs overlay to enable access.
