# FPGA Board Support

The supported boards are the Alveo X3522PV (X3, UltraScale+ `xcux35`) and
the VCU118 Evaluation Board (Virtex UltraScale+ `xcvu9p`). Both have 256 KiB
BRAM and 128 KiB L1D. X3 has a 64 KiB L1I and a 2 MiB URAM L2 and exposes
1 GiB of DDR4; VCU118 has a 32 KiB L1I and a 4 MiB URAM L2 and exposes 2 GiB
of DDR4. Both L2s are
four-way with 64-byte lines. X3 has 10GBASE-R Ethernet; VCU118 has a 1 Gb/s
RJ-45 interface and 10GBASE-R on QSFP1 lane 0. Both NIC interfaces use
coherent DMA. Both builds perform plain misaligned loads and stores to cached
DDR in hardware by default (`MISALIGNED_HW`). VCU118 also has SPI flash boot
into OpenSBI and U-Boot. See the
[FPGA guide](../fpga/README.md) for X3 usage
and the [VCU118 guide](vcu118/README.md) for its board integration and usage.
For an NFS root, use the [Ubuntu guide](../docs/ubuntu_nfsroot.md) or the
[Debian guide](../docs/debian_nfsroot.md). Scalar images use Debian.

The X3 instruction cache has four ways, 512 sets and 32-byte lines.
It selects the set with bits 13 through 5 of the translated address, so
two virtual addresses for one physical line use the same set. The deeper
banks fit in the same block RAMs as the 16 KiB default. The loader sets
`L1I_TEST_BYTES=65536` for X3 unless the environment overrides it.

The X3 has eight L1D read slots and eight L1D request endpoints, so up to
seven load misses and one store or LR acquisition are in flight to the L2 at
once, and eight load queue entries. Its L2 coherence home has eight fills
with three demand seats each. A demand fill uses one seat for its initiating
request. A prefetch fill starts with all three seats free. The home has four
writeback slots and a stream prefetcher that reads ahead of the hart's
data and instruction miss streams.

## Architecture Overview

[![X3 clocks, memory, loading, and debug connections](../docs/diagrams/x3-board-integration.svg)](../docs/diagrams/x3-board-integration.svg)

| Module | Role |
|--------|------|
| `xilinx_frost_subsystem.sv` | CPU and BRAM, BSCAN debug, combined CPU reset |
| `xilinx_bram_loader.sv` | JTAG writes to low BRAM, startup timer and image-load reset |
| `xilinx_ddr_guard.v` | RVY admission and error responses for the DDR JTAG master |
| `x3/x3_frost.sv` | Board clocks, DDR and NIC integration, reset sequencing |
| `x3/x3_ddr_init.sv` | Initializes the exposed DDR region with valid ECC |
| `x3/x3_ecc_reader.sv` | Polls the DDR4 controller's ECC registers for FROST's memory error unit |
| `x3/x3_nic_gty.sv` | Ethernet transceiver, MAC clocks, transceiver reset supervisor |
| `x3/x3_cpu_clock_gty.sv` | CPU clock from a dedicated GTY transmitter |
| `x3/constr/x3.xdc` | Pin and timing constraints |
| `x3/constr/x3_cdc.tcl` | Linked NIC clock checks, DDR reset checks and JTAG FIFO bounds |
| `../fpga/build/nic_recovery.tcl` | Per-launch checks for both boards and reset recovery constraints for out-of-context MACs |
| `../fpga/build/ddr_isolation.tcl` | Common hardware DDR mask, sampler and reset distribution checks on both boards |
| `../fpga/build/vector_register_ram.tcl` | After synthesis, vector builds check that each hart's register file maps to the expected number of simple dual-port block RAMs with port B in `READ_FIRST` mode, common clock domains and the same non-inverted clock net on both ports. |
| `x3/constr/cpu_clock_boundary.tcl` | Debug transport clock/CDC and optional CPU clock-boundary constraints, applied after synthesis. The Tcl tests reject missing or duplicate sources and destinations in both cancellation directions. |

`x3/x3_frost.f` lists the board RTL. The Vivado flow generates the loader,
DDR, and transceiver IP from `fpga/build/build_step.tcl`, `x3_ddr_bd.tcl`, and
`x3_gty_ip.tcl`.

The cache hierarchy's bridge issues 512-bit AXI transactions, one 64-byte L2
line each, with region-relative addresses. A SmartConnect merges them with
the DDR JTAG master and the ECC reader and crosses the CPU, CPU/4, and DDR
clocks. The CPU port
is as wide as the controller's 512-bit interface; only the JTAG master's
transfers are widened. CPU address `0x80000000` maps the first 1 GiB.
ECC management sits at region offset `0x40000000`, reachable from the DDR
JTAG master and the ECC reader.

On both X3 and VCU118 the CPU port requests 16 outstanding reads and eight
outstanding writes, with 16 read threads and eight write threads. After
validation the block design scripts check these settings on both `S00_AXI`
and `ddr_smc/S00_AXI` before saving. The number of transactions reaching
the controller concurrently also depends on the generated interconnect.

After calibration, `x3_ddr_init` zeroes the region so every word has valid ECC
(about 0.1 seconds). It writes whole 512-bit controller words, one per beat:
a partial-word write would make the controller read the uninitialized rest of
the word to recompute ECC. Loss of CPU clock lock asserts reset even when
the clocks stop. It clears the calibration samples and holds the transport,
initializer, ECC reader and both requesters in reset across clock restart.

The DDR controller leaves system reset after 16 CPU/4 edges with clock
lock. Its independent UI reset also asserts the controller's AXI reset and
can discard accepted requests. Either reset immediately clears the
initializer, ECC reader and DDR loader and holds the CPU and SmartConnect
in reset. SmartConnect and its CPU-side masters leave reset together on
the CPU clock after both sources have been clear for 16 CPU/4 edges.
The UI reset never feeds back to the controller's system reset.
Only the UI reset path to the 16 asynchronous clears is exempt from timing.
The CPU/4 controller reset path to those pins and the shifts that release
the hold remain timed.

After fresh calibration the initializer starts over at offset zero. The DDR
loader leaves reset two CPU/4 edges after initialization completes. The CPU
requires 20 consecutive clocks with initialization complete and synchronized
calibration high, spanning at least five CPU/4 edges. Even one low sample
restarts that hold. Calibration loss alone after initialization leaves
the DDR loader released. It preserves the completed sweep and outstanding
AXI transactions, including any ECC read awaiting its response. A controller
AXI reset restarts polling at ECC_ON_OFF after the new sweep. Check for
ECC errors with
`fpga/ddr_ecc/ddr_ecc_status.py`.

Once initialization is done, `x3_ecc_reader` checks ECC_ON_OFF even while
the memory error unit is in reset. STATUS polling starts on release even
if checking is off. A consumer reset lets an in-flight poll finish, holds
the result through reset and requests an immediate follow-up. Each boot
can see a persistent UE once. The CE baseline survives consumer reset,
including the sentinel after a successful count write. An AXI-Lite error
drops active, delivers the fields already acquired without a poll pulse
and stops the reader until fabric reset. A missing response can stall it.
The normal wait is 262,144 CPU clocks between polls, so it follows the
CPU divider. It reports corrected and uncorrectable errors to FROST's
memory error unit (`hw/rtl/cpu_and_mem/memory_error_unit.sv`), with the CPU
physical address of the 64-byte line the controller captured. It translates
the controller's row, column and bank back to an address with the
controller's mapping for this board; the controller's ECC words interleave
across the line's 8-byte words, so the line is as precise as a capture gets.
It clears only the controller's CE status bit, so the controller captures
the next address, and writes CE_CNT back to 1 once it reaches 128, before the
count saturates at 255. It never writes CE_CNT to 0 and never clears the UE
bit, so `ddr_ecc_status.py` still fails a run that had an error. The
controller gives a register write priority over its own update in that
cycle, so an uncorrectable error in the cycle of the reader's CE clear is
lost to the controller's status, though the run's CE_CNT still fails the
check and a CPU read of the word still reports an error response.

## Clock Generation

| Domain | Clock |
|--------|-------|
| CPU | 161.1328125 MHz Ethernet reference × 2 = 322.265625 MHz (GTY X0Y29 TXOUTCLK) |
| Loader, UART, startup timer | CPU/4 = 80.56640625 MHz |
| DDR reference | Independent 300 MHz |
| Ethernet TX / recovered RX | GTY user clocks, about 161.13 MHz |
| GTY reset controllers | 300 MHz input / 2 = 150 MHz, independent of both transceivers and the link |

The CPU clock comes from its own GTY channel, X0Y29 in the NIC's quad: a
CPLL at 3.22265625 GHz from the Ethernet reference clock, a 6.4453125 Gb/s
transmitter that carries no data (held in electrical idle), and TXOUTCLK from
the transmitter's programmable divider (the CPLL clock ÷ 10). Two BUFG_GTs
make the CPU and CPU/4 clocks. The XDC roots them at X2Y7 (Vivado would
otherwise root them at the transceiver, on the device's right edge), and the
guided placement candidate moves the root to X1Y9. The
channel shares only the reference clock buffer with the NIC, so a NIC PHY
reset, which resets the NIC's QPLL0 and channel, leaves the CPU clock
running. A small supervisor on the 150 MHz clock restarts the channel's reset
sequence if it has not finished 100 ms after power good or if the CPLL loses
lock, and holds the CPU in reset until the clock is back.

`build.py --cpu-clock-div N` sets the board top's `CPU_CLK_DIV` generic,
which divides the CPU and CPU/4 clocks by N; the DDR and Ethernet clocks do
not change. N = 2 divides in the BUFG_GTs. N = 3 and 4 need CPU/4 dividers of
12 and 16, beyond a BUFG_GT's 8, so those builds take the CPU clock from an
MMCM on the 300 MHz input instead (300 MHz / 8 × 34.375 / 4N); the CPU clock
channel still runs. Load software with the matching clock. The
`PERF_COUNTERS` generic includes the profiling counters (`--perf-counters`).
The X3 build includes the vector unit (`VECTOR`, at a `VLEN` of 256 bits) by
default, and `./fpga/build/build.py x3 --no-vector` leaves it out (see the
[FPGA guide](../fpga/README.md#vector-unit)). So does the VCU118 build, while
with `--no-rvy` VCU118 leaves it off by default and offers an opt-in 256-bit
vector build (`./fpga/build/build.py vcu118 --no-rvy --vector`, see the
[VCU118 guide](vcu118/README.md)) with matching `--vector` options in the
loader and regression runner. `vec_state_test` runs on both boards. The
loader uses the recorded VCU118 vector width when available. If you pass
`--vlen`, it must match that width. Use `--vec-advertise` or
`--no-vec-advertise` to set whether `vec_state_test` expects `misa.V` to be
set.

On X3, Linux `reboot` returns to the BRAM boot shim. Reload BRAM and DDR when
the shim requests both images. The [Linux guide](../linux/README.md#memory-map)
describes the reset behavior.

## JTAG-based software loading

The loader writes images through two JTAG-to-AXI masters, one for low BRAM
(AXI4-Lite) and one for DDR (`jtag_axi_ddr`, full AXI4). It tells them apart by
debug-core cell name or else by the protocol each reports, never by writing to
memory. If a master it needs is missing or unidentified, or two look alike, it
stops before writing anything. Otherwise:

1. It writes a hold command to the last word of its BRAM window, which puts
   the CPU in reset, and then parks the reset entry at address zero with
   `jal x0, 0`.
2. If `sw_ddr.txt` is nonempty, even with a single word, it writes the DDR
   image.
3. It writes the BRAM image (`sw.txt`) except for its first word.
4. It prints `FROST_LOAD_COMPLETE` and waits two seconds so that a host can
   start its UART capture.
5. It repeats the hold command, writes the first word of the BRAM image, and
   writes the release key to the command word.

With RVY, the DDR JTAG port accepts data reads and writes only after the
BRAM loader has held the CPU in reset and drained the CPU AXI port.
The release command closes admission and holds the CPU until accepted
DDR reads and writes have returned their last response. Reset clears the
caches and logical capability tags. Image data uses aligned 32-bit INCR
bursts of 1 to 256 words within a single 4 KiB page. The exclusive offset
limit is `0x3F800000` on X3 and `0x7F000000` on VCU118. The top 1/128 of
DDR holds the tags. The power-up initializer zeros this area through S00.
JTAG cannot read or write it, even during an image load.

The separate 32 KiB ECC window starts at offset `0x40000000` on X3 and
`0x80000000` on VCU118. With RVY it permits reads and single-word writes
to ECC_STATUS and CE_CNT even while the CPU runs. Fault injection writes
are refused. A refused write consumes all its data and returns DECERR.
A refused read returns DECERR and zero data for each requested beat.

The BRAM window is 512 KiB, and the low BRAM is its lower half. A write to the
upper half, or to any higher address that the 32-bit BRAM master can send, never
reaches memory. Any write puts the CPU in reset, whatever its address and byte
enables. Only the release key, written to `0x7FFFC` with all four byte enables,
ends that reset once the loader accepts the key's OKAY response and two
following CPU/4 edges complete with no new write offered and, with RVY,
no DDR image response outstanding. An error response
keeps the hold active. Any later write keeps the CPU in reset or puts it back
there until the key is written again. The reset has no
timeout, and a board reset does not end it. A board reset that reaches the
release logic before the second following CPU/4 edge also clears the pending
release, so the CPU remains in reset until a fresh release key is sent. If the
reset arrives together with that edge, the release can still complete, and the
loaded image starts after the board reset.

A load that stalls, fails or is interrupted after the first command but before
release completes leaves the CPU and its debug module in reset until a
successful release or a new FPGA configuration. Restart the entire load if
reset interrupted an image write. A load that fails before the first write
leaves the running program alone. A session-close error after release leaves
the CPU running. Configuration starts without this reset, so the image
built into the FPGA runs without a loader.

The loader and the FPGA image must agree on this protocol. An FPGA image without
the command word releases the CPU 2^27 CPU/4 cycles after the last BRAM write,
about 1.67 s on the X3 at its full CPU clock. This loader works with such an
image too. Its commands land in the last BRAM word, which holds stack, and the
parked reset entry keeps the CPU out of a partial image if the timer expires
during a load. The timer can also expire in the two-second pause, so the loader
repeats the hold command before it replaces the parked word. The release key
follows directly, because a timer that expired before it would start the program
and the key would then restart it.

A host that stalls for longer than the timer still shows on such an image in two
places. Between the first hold command and the parked word, the previous program
starts again. Between the first word and the release key, the new program starts,
and the key then resets it once. A failed load is not held there either: when
the timer expires, the CPU starts from address zero, which holds the parked jump
unless the load failed before parking it or after writing the first word.

With a loader that sends no release key, an FPGA image that has the command word
keeps the CPU in reset.

The CPU and the BRAM loader share the BRAM. The first write offered over JTAG
puts the CPU in reset, then waits for the CPU clock domain to hand the BRAM
over. A CPU store already on the bus can be stuck behind a DDR write, so the
handover needs the CPU in reset and no DDR write address or data waiting, both
for 1,024 CPU clocks in a row. With RVY, the CPU AXI master must also
be idle throughout that interval, including the drain of all reads and
write responses. While the DDR accepts nothing, the load waits.
Each image load needs a new handover. After it, one write passes at a time.

The synchronized board reset clears a 16-bit startup timer and holds the
BRAM programming port in reset. It also blocks unsampled write strobes from
the programming port without a clock edge, so an unsampled write interrupted
by a clock stop cannot reach the BRAM when the clocks return. If the
programming port already sampled a strobe on a CPU/4 edge before the stop
(for example, an early-strobe write interrupted before AXI acceptance), the
data copy has already been written and the instruction stage's latched write
still completes on the first returning CPU/4 edge while the image-load hold
remains asserted. After a board reset during a load, start the load again.
The CPU waits for the startup timer and the image load, and `frost`
synchronizes reset into both clock domains. The timer counts CPU/4 edges, so
reset cannot end while the clocks are stopped. The
[SoC](../hw/rtl/soc_top/README.md) needs its clocks to run through reset.

The DDR master writes memory directly, past the caches. In an RVY build it
also bypasses the capability tags: a write leaves the tags of the bytes it
changes as they were. The loader is safe because the reset that ends each load
clears the caches and every tag. Do not write DDR through this master by hand
while the CPU runs. Old tags would then make the new bytes valid capabilities,
and cached copies would be stale. Write from the CPU, or reset it afterwards.

## RISC-V debug over BSCAN (OpenOCD)

Debug shares the FPGA's own TAP. BSCANE2 USER3 carries `dtmcs`, USER4 carries
`dmi`, and the Vivado debug hub keeps USER1. The subsystem sets
`DEBUG_JTAG_TAP=0`. The six-bit IR uses IDCODE `0x09`, DTMCS `0x22`, and DMI
`0x23`; the OpenOCD configurations are in `fpga/debug/`. Only one process can
own the cable, so stop Vivado's hardware server before starting OpenOCD, and
the reverse.

## I/O Connections

| Signal       | Direction | Pin  | Description                            |
|--------------|-----------|------|----------------------------------------|
| `i_sysclk_p` | Input     | AK23 | 300 MHz differential clock (positive) |
| `i_sysclk_n` | Input     | AL23 | 300 MHz differential clock (negative) |
| `o_uart_tx`  | Output    | AP24 | UART transmit for debug console        |
| `i_uart_rx`  | Input     | AR24 | UART receive for debug console input   |
| `i_nic_refclk_p` / `i_nic_refclk_n` | Input | P9 / P8 | 161.1328125 MHz Ethernet reference clock (MGTREFCLK0, quad 231) |
| `o_nic_txp` / `o_nic_txn` | Output | J7 / J6 | NIC transceiver TX (GTY X0Y28, DSFP28 cage labelled 2, lane 1) |
| `i_nic_rxp` / `i_nic_rxn` | Input | K4 / K3 | NIC transceiver RX (GTY X0Y28) |
| `o_cpu_clock_txp` / `o_cpu_clock_txn` | Output | H5 / H4 | CPU clock transceiver TX (GTY X0Y29), electrical idle |
| `i_cpu_clock_rxp` / `i_cpu_clock_rxn` | Input | J2 / J1 | CPU clock transceiver RX (GTY X0Y29), unused |

The UART console uses 115200 baud, 8N1.

## Adding Support for New Boards

To support another Xilinx FPGA board:

1. Create a subdirectory named after the board.
2. Start from the `x3_frost.sv` wrapper.
3. Adapt the clock generation: set the MMCM parameters for the board's input
   clock, drive the CPU clock from CLKOUT0, and derive the /4 clock with a
   global clock divider suitable for the FPGA family.
4. Instantiate `xilinx_frost_subsystem`. For a board with DDR, also
   instantiate its `ddr_subsys` block design, wire the cache bridge's AXI
   port to it, and pass `ENABLE_CACHED_TIER=1` and `USE_BEHAVIORAL_DDR=0`.
   Hold the CPU in reset until DDR calibration (`mem_ok`) and, if the memory
   has ECC, until the region has been written. The cached tier includes a
   configurable instruction cache (`L1I_CACHE_BYTES`, 16 KiB by default)
   and a configurable UltraRAM L2 (`L2_CACHE_BYTES`, 2 MiB by default), so the FPGA
   needs enough UltraRAM for its selected capacity. A BRAM-only board
   leaves the cached tier off and needs no DDR block design.
5. Write a constraint file with the board's pin assignments, including the
   DDR pins unless a MIG `.prj` or board interface supplies them.
6. Add the subsystem to the board's `.f` file list.
7. Add the board's FPGA part and its `has_ddr` and `has_gty` capabilities to
   `board_build_configs` in `fpga/build/build_step.tcl`. The Tcl flow derives
   the board's wrapper, file-list, constraint, and IP-creation procedure names
   from its name. A board with DDR also needs `fpga/build/<board>_ddr_bd.tcl`
   for its `ddr_subsys` block design. Add the board to the DDR capacity check
   in `fpga/build/build.py`. It reads the CPU port's `S00_AXI` range and
   sets `FROST_DDR_CAPACITY_LOG2_BYTES` for synthesis. Use a power-of-two
   range from 1 to 128 GiB. A board with a NIC transceiver needs
   `fpga/build/<board>_gty_ip.tcl` for its transceiver wizard core.
8. Register the board in the FPGA tools:
   - `BOARD_CONFIG` in `fpga/build/build.py`: clock, family, and synthesis
     directive.
   - `BOARD_INFO` in `fpga/build/extract_timing_and_util_summary.py`.
   - Set `clock_freq`, `coremark_iterations`, `has_ddr`, `l1i_cache_bytes`
     and `l2_cache_bytes` in `BOARD_CONFIG` in
     `fpga/load_software/load_software.py`.
   - `BOARD_VENDOR_INFO` in `fpga/common/hw_target.py`, and
     `DEFAULT_TARGETS`, `DEFAULT_SERIALS`, and `DEFAULT_TIMEOUTS` in
     `fpga/common/hw_defaults.py`.
   - `supported_boards` in `fpga/program_bitstream/program_bitstream.tcl`,
     for direct Tcl use. The Python programmer, regression, soak, and sweep
     tools take their board lists from the registries above.
   - For Linux, register the board in the `--board` argument in
     `linux/buildroot-external/board/frost/frost_boot_image.py` and select its
     ISA and devices there. The loader takes the default memory size from
     the board's `S00_AXI` range.
9. Calibrate the board's CoreMark-PRO `hardware_iterations` in
   `sw/apps/software_registry.py`, and set `hardware_timeout_minimums` if
   setup takes longer than the board's default timeout. Optionally record
   the total score for the board and CPU clock in `BASELINE_SCORES`
   in `fpga/hw_regression.py`.
10. Add the board to this README.

Before the first build, check that:

- the MMCM VCO frequency and dividers produce the target CPU clock;
- the timing constraints match the input clock period;
- the I/O standards match the board's bank voltages;
- the DDR controller IP matches the board's soldered or SODIMM memory.

A non-Xilinx FPGA would need a different subsystem, because
`xilinx_frost_subsystem` uses Xilinx IP and `BSCANE2` primitives.

## Board-level AXI and MAC plug-in ports

`frost` exposes three compile-time integration parameters (all zero by default,
which `xilinx_frost_subsystem` keeps for X3 and VCU118) together with the
SoC-domain synchronous reset output `o_soc_rst`:

- `EXT_DMA_PORTS` (with `EXT_DMA_ID_BITS`) appends coherent 256-bit AXI4 DMA
  slave ports to `dma_interconnect`, each isolated by an `axi_register_slice`.
- `EXTERNAL_MAC=1` omits the internal `nic_mac_10g` block and exports the
  primary `nic_engine`'s SoC-clock 64-bit AXI4-Stream TX/RX and MAC sideband
  ports so a board wrapper can attach a different MAC.
- `EXT_AXIL_WINDOW=1` exposes a 16 KiB 64-bit AXI4-Lite master window at
  `0x4002_4000`-`0x4002_7FFF` behind an `axil_register_slice` in both cached
  and BRAM-only builds.

See [hw/rtl/lib/axi/README.md](../hw/rtl/lib/axi/README.md#integrating-board-level-blocks)
for port widths, coherence aperture rules, and reset contracts.
