# FROST SoC wrapper

`platform_top` composes [cpu_top](../cpu_top/README.md) and `soc_top`. `frost` supplies the UART, FIFOs, board-facing signals and clock/reset synchronization. `soc_top` owns low instruction/data BRAM, the programming port, Debug Module/transport, timers, APLIC, UART register faces, memory-error registers, NIC and DMA test engine.

`soc_axi_slave` receives the CPU's full physical-address AXI master. Cached DDR addresses go to the board DDR port after base subtraction. That private port is five ID bits wide and uses whole-line beats; requests that cannot be represented there are rejected instead of truncating an ID or address. Other requests pass through a local request/response interface. Each local access executes once, with response buffering independent of AXI backpressure. `soc_top` sets `LOCAL_USER_ENABLE=1` in both clock configurations to carry AWUSER with local writes. Reads return zero on the local user output. The standalone slave defaults to disabling this field. A request rejected by the decoder or an instruction fetch to device memory produces no peripheral side effect.

The CPU port accepts AW, W and AR independently. AWREADY reflects the
address slot. WREADY and ARREADY come from separate one-entry
[fall-through buffers](../lib/axi/README.md#axi_mux). A write beat can
arrive before its address. A local write can still issue on the edge that
accepts both, and DDR writes still use the registered AW. A ready DDR
port can take one read per cycle, including while two local reads wait in
their own queue. A stalled DDR address stays in the AR buffer.

The CPU and local interfaces share the fabric reset edge that discards
buffered requests and responses. CPU request READYs rise after the first
active edge following release. The bare common-clock platform requires
a synchronous fabric reset. The board-facing `frost` wrapper separately
isolates AWVALID, WVALID, ARVALID, BREADY and RREADY while stopped and
through the transport reset sampling edge.

Local instruction reads select the instruction BRAM copy using AxPROT[2].
Data reads select the data copy. In the code region, whole-word programming
writes update both copies through the div4 interface. Drive all four byte enables
or none. Any enable writes the whole instruction word. The data copy updates
only the enabled bytes, so a partial write can leave the copies different.
The JTAG loader, boot path and debug slice writer use whole-word writes.
Debug stores use the slice writer to mirror data into instruction memory.

With RVY the data BRAM window keeps one capability tag per 16 bytes.
The tag store samples both RAM ports together, then arbitrates the
registered requests. A same-granule programming write wins over a CPU
write or read. A capability load requests its tag with the second dword
and waits for the tag before presenting the response. RUSER carries it
on the addressed granule's lane. A CPU reset sweeps the tags clear.

The SoC instantiates the instruction memory in data-only mode.
The CPU performs fetch predecode after the AXI response. Normal CPU
stores do not silently rewrite the separate instruction copy.

The low data BRAM has two write ports. Port B takes stores from the
CPU's local AXI requests. Port A selects the image loader
or `debug_slice_writer`. The X3 and VCU118 wrappers hold the CPU in reset
from the loader's first write until its
[release command](../../../boards/README.md#jtag-based-software-loading).
Integrations that drive `platform_top` directly must hold the CPU in reset
while loading an image. The Debug Module writes
its reserved execution slice through port A. Its program buffer runs memory
commands on the halted hart, and mirroring a store only writes the
instruction copy. There is no independent debug system bus master.

On VCU118 (`ENABLE_1G_ETH=1`), the boot controller also uses
`debug_slice_writer`. A hart store to `0x40023010` selects a byte address. A
word store to `0x40023014` queues a write there and the address advances by
four on acceptance. The writer updates the data copy throughout low RAM and
the instruction copy in the code region. It runs on the divided clock while
the hart executes. Bit 1 of `0x40023004` stays high until the writer drains.
The boot ROM also stores each word through the CPU data path to keep L0
current. The platform enables `NORMAL_MEMORY_WRITER` so `FENCE I,R` holds
younger loads and clears L0. Present limitation: VCU118 boot SRAM writes
through port A do not invalidate CPU reservations. Keep the writer off every
byte of the target from `LR.W` or `LR.D` through its `SC`. After
programming, wait for bit 1 of `0x40023004` to clear and execute `FENCE I,R`
before reading the data. Begin any LR/SC update with a fresh `LR`.

The DMA test engine, both NICs, optional external DMA ports and the CPU's
Svpbmt DDR alias share the bridge to cached DDR through the coherent home and
L2. On systems with a coherent DDR cache, CPU and device accesses to DDR share
L2. Non-cacheable and I/O reads of DDR can still hit there, and NC/IO stores
or finished coherent device writes can sit dirty in L2 until written back,
which is why every permitted `cbo.inval` executes as `cbo.flush` at every
privilege. The DMA engine, NICs, external DMA ports and the Svpbmt DDR alias
cannot access either BRAM port. The `soc_ext_plugins` test
writes a DDR line through external DMA, then checks that the engine reports an
error for a low RAM destination, external DMA reads and writes return DECERR,
and CPU reads still see the original words.

The CPU drives AWUSER to zero. On the first cycle of AWVALID, `soc_top`
tags the address with `i_debug_mode` in AWUSER bit 0 before the optional
clock crossing. The tag stays stable under AW backpressure. The local slave
retains the tag until the local port accepts the write. If `ndmreset`
clears Debug Mode after AW acceptance, the tag survives whether W is
already buffered or arrives after reset.

A tagged BRAM store uses the registered local request path. It waits for an
idle slice writer before writing data memory on port B and requesting a
mirror. The writer reads a 64-bit row on port A and copies the addressed
32-bit word into instruction memory in the code region. A write to either
half during that read would make the row undefined. The local port stays
busy until all requested words are visible to fetch, then returns OKAY.
An external reset that cancels the mirror while AXI remains live returns
SLVERR. A core-only reset leaves the mirror running. `cdc_reset_sync`
carries the external reset to the writer's `i_clk_div4` side. It asserts
without a divided clock edge and releases on the second one, so a reset
shorter than the divided period restarts both sides of the writer. The
writer accepts no request and reports no completion until its `i_clk` side
has seen that release. A tagged store that reaches the local port after the
reset waits until then, and returns OKAY after its words are visible to
fetch. With `ASYNC_CPU_CLOCK=1` the local port sees the reset two `i_clk`
edges later, so the reset also cancels a store that arrives in between.

For a store that touches both words, `soc_top` requests the lower word
first and captures the upper word's address in a hold slot.
An occupied slot holds its address until the slice writer accepts it. The held
address is selected only while the slot is valid. The debug module
computes dirty-word updates for both debug-request acceptance outcomes. Request
readiness selects the result after reseeding, word clearing and command writes.
DMI writes to program-buffer words and command updates to abstract words
take priority over clearing. The Debug Module also merges Debug-Mode BRAM
stores into its program-buffer words using the aligned address, data and
byte enables. The store has already updated data BRAM, so this merge
does not request another slice write. With separate clocks the local bus
waits for both the instruction mirror and the store acknowledgement.
The slice writer counts accepted requests with per-bit carry predicates.
An accepted request toggles each bit whose lower bits are all ones.
Request readiness qualifies the carry predicates. Request validity selects
between the prepared count and the held count.

An accepted address can pass straight to the idle local port when its queue
is empty. One write address and two read addresses can wait behind the
active operation. Local reads start in AR order and a stalled R response
holds off the next local read. Each queued read retains its ID, address,
size, protection bits and decode error. The AXI slave checks whether each
candidate can use data BRAM before arbitration. The winning request can
access BRAM on the same edge that the local port accepts it.

The local port clears its response data when it accepts a request.
Each returning 64-bit word updates one lane. A narrow read fills the
lowest lane and an instruction line read fills consecutive lanes.
A capability read captures its low word when the second BRAM access
issues and its high word when that access returns. The controller
waits for the required words and holds the completed response until
the slave accepts it.

An uncached DDR alias access uses the local port until the coherent DMA
reply returns. Both BRAM fetch IDs can queue during that wait, leaving AXI AR
free for the cache fill that the alias may need. A valid DDR line read
at the buffer output uses DDR's ARREADY even when both local read slots
are full. The buffer can also hold one stalled local address.

Device requests are registered before address decoding and execution, separating AXI arbitration from peripheral side-effect controls. Completions wait until the memory access or peripheral write/read-consume pulse has executed. The boundary mirrors the addressed word for local registers and preserves byte enables so peripherals can identify the valid lanes. Device response data is captured before a destructive read consumes UART/FIFO/APLIC state, and holding RVALID does not consume a second item.

The NIC, [DMA test engine](../README.md#dma-test-engine) and optional external
peripheral window (`EXT_AXIL_WINDOW=1`, 16 KiB at `0x4002_4000`-`0x4002_7FFF`)
use 64-bit AXI4-Lite register ports.
The local device decoder launches registered AW/W or AR channels for their
windows and waits for B or R. The returned status reaches the CPU response,
and RDATA enters the MMIO read-data register once. Other device windows use
the local side-effect sequence. With the cached tier disabled, the NIC and
DMA windows read zero and writes have no effect, while `EXT_AXIL_WINDOW=1`
operates in both cached and BRAM-only builds behind an `axil_register_slice`.

The AXI4-Lite master, register bridges and external AXI4-Lite slice use `i_clk`
and `o_soc_rst` (the SoC-side core reset). With `ASYNC_CPU_CLOCK=1`, CPU
requests cross the memory AXI FIFOs before reaching this register path, and
completions return through the same boundary. The AXI4-Lite channels stay
within the SoC clock domain.

Each block's `axil_reg_bridge` forwards the selected word's write data and
four byte strobes (`o_wr_strb`). Reads return aligned register pairs.
Complete eight-byte stores at the NIC's RX_BASE64/TX_BASE64 offsets
and the engine's SRC64/DST64/STATUS_ADDR64 offsets use a separate 64-bit
write enable. Partial stores to those dwords have no effect. The NIC's
software RESET leaves the AXI4-Lite transaction intact. Subsystem reset
clears both register slaves and the master's pending channels; an access
waiting on a reset slave completes with OKAY and zero read data.

FROST enables `cpu_top.CACHE_NORMAL_MEMORY` for BRAM read caching and narrow write-through stores. The local slave also accepts aligned 32-byte instruction reads, assembled from four BRAM dwords before one AXI response. After the first synchronous RAM read, the serializer captures one dword per clock while requesting the next. Wide Device accesses and wide writes are rejected. Narrow BRAM data reads and ordinary stores access RAM on acceptance and complete after the RAM edge. Device requests and Debug-Mode BRAM stores use the registered side-effect sequence. A completed local response can pass directly to AXI when its response slot is empty. AXI backpressure or a previously selected DDR response instead captures it in that slot; neither case repeats the access. The private local read response is as wide as the outgoing AXI data bus, while local writes are a 64-bit value with eight byte strobes.

A core-only reset leaves the AXI decoder running so it can drain transactions from the old CPU epoch. Fabric reset clears the decoder and its response buffers and also asserts CPU reset, so the CPU cannot retain requests that the fabric has discarded. The behavioral DDR model also takes the fabric reset and keeps its memory contents. All clock crossings for programming, debug transport, NIC, board I/O and
the optional CPU clock are outside `cpu_top`.

`ASYNC_CPU_CLOCK=0` connects the CPU and SoC on `i_clk` with direct wires.
The core and NIC reset registers sample the core and fabric reset requests
on each rising edge. A one-edge request asserts CPU reset with
`rst_core` and holds CPU reset for one more edge after `rst_core` drops.
A stopped-clock DDR pulse in `frost` reaches the transport after two
clock-only samples and a distribution edge. See the [release sequence](../README.md#build-and-simulation).
`ASYNC_CPU_CLOCK=1` selects `i_cpu_clk` for the CPU, the coherent bridge,
IMSIC decoder, Debug Module and the core side of the JTAG transport. The
programming port and UART use `i_clk_div4`, derived from `i_clk`.

| Crossing | Transport |
| --- | --- |
| CPU memory master to SoC | One asynchronous FIFO for each of AW, W, B, AR and R, carrying all AXI attributes |
| DMA mux to coherent bridge | Five asynchronous FIFOs between the SoC and CPU clocks |
| Interrupt levels | Two-flop synchronizers for MEIP, SEIP, MTIP and MSIP |
| Writable machine timer | A held 64-bit snapshot with synchronized request and acknowledgement toggles |
| MSI stores | A FIFO of address/data pairs before the CPU-clocked IMSIC decoder; CPU stores reserve space before execution, and APLIC delivery waits for space |
| Debug slice programming | A held request handshake acknowledged after the slice writer completes its BRAM writes |
| Debug-Mode BRAM stores | A mailbox returns the store beat and byte enables to the CPU-clocked Debug Module for program-buffer readback |
| Retirement diagnostics | Coherent snapshots of the latest PCs, IRQ status and accumulated retirement activity |
| Device read overtaken by CPU reset | A two-flop synchronizer for the flag that suppresses the read's side effect |
| System and fabric reset | Asynchronous pair assertion into two-stage samplers and registered domain resets, releasing only after both domains clock their reset chains and overlap handshakes |

The CPU time CSR observes a delayed snapshot of the SoC timer. A snapshot
contains one complete timer value, including software writes. MTIP uses the
SoC comparator and crosses as a level. Diagnostic snapshots coalesce
retirement activity and do not provide an instruction trace. The boot
address is constant throughout reset and execution.

All core clocks run through reset. Keep `i_clk`, `i_clk_div4` and, with
`ASYNC_CPU_CLOCK=1`, `i_cpu_clk` running while external or power-on reset is
asserted. Most registers reset synchronously, so a clock that is stopped for
the whole reset leaves its domain uninitialized. Power-on reset with a stopped
CPU or divided clock is unsupported. The X3 and VCU118 wrappers release reset
only after a startup timer has counted `i_clk_div4` edges, so a stopped clock
extends their reset. The rule does not cover TCK or the MAC clocks. The
`i_nic_*_clk_ok` inputs report whether each MAC clock is present.

The memory FIFOs reset with the fabric. CPU-only reset leaves those FIFOs
and the SoC slave running while the CPU master drains its requests. The
DMA FIFOs, mux, coherent bridge, NIC and engine reset with the CPU epoch.
With independent clocks, four single-source five-stage `cdc_reset_pair`
instances (`fabric_reset`, `debug_reset`, `sysreset_reset`, and
`ndmreset_reset`) synchronize `fabric_reset_request`, `i_rst`, `sysreset_q`,
and `dbg_ndmreset` without combinational logic on any asynchronous preset
pin. Each pair output passes through a dedicated two-stage `ASYNC_REG`
synchronizer before combining into registered domain resets (`rst_core`,
`o_cpu_rst`, `soc_axi_rst`, `o_cpu_axi_rst`, and the NIC copies).
`platform_top` instantiates `cpu_top` with `RESET_ASYNC=0`, so its reset
copies and leaves load `o_cpu_rst_next` synchronously on `core_clk` and
release with `o_cpu_rst`.

The DMA mux, slices and SoC side of `dma_cdc` use `rst_core`, a registered
SoC-domain reset. The NIC takes the same request, preset and release hold.
When `POWER_ON_RESET_ENABLE` is nonzero, `gen_soc_power_on` (in both
common-clock and split-clock builds) and `gen_cpu_power_on` (in split-clock
builds) preset these reset registers and the pair samplers before the first
clock edge and clear the `cdc_reset_hold` stages asynchronously so four-state
simulation never propagates `X`. Runtime requests assert asynchronously in
the five-stage pairs and reach the registered domain resets after two-stage
synchronization (normally the third local clock edge). FPGA synthesis
initializes `rst_core` and the NIC reset copies to `1` even when
`POWER_ON_RESET_ENABLE` is zero.

Symmetric `cdc_reset_hold` instances (`core_hold_soc`/`core_hold_cpu` and
`fabric_hold_a`/`fabric_hold_b`) extend each registered reset until the peer
clock has sampled both resets asserted together, even if the clocks stop in
turn. Each instance uses a two-phase toggle handshake (`req_toggle_q` and
`ack_toggle_q`), advancing the acknowledgement only after the peer clock has
sampled both resets asserted, so neither an earlier peer release nor a
back-to-back reset can deadlock or falsely reassert the source reset.
`imsic_sel_q` clears while `soc_cpu_rst` is asserted in asynchronous mode so
an extension of `soc_cpu_rst` past `rst_core` cannot drive an IMSIC write
into a resetting `messages` FIFO.

An alias already waiting on the coherent bridge when the CPU resets can
complete with an aborted reply. A read in the AR FIFO or a write in the
AW and W FIFOs can reach the slave after the abort clears and start a
fresh coherent access. The [CPU fabric](../cpu_top/README.md) allows the
home to fetch the line during reset drain. A queued store can therefore
update the line after reset. The master discards the stale R or B reply
in either case.

MSI writes that execute while `soc_cpu_rst` is asserted complete without
posting an interrupt. Presented AXI transactions can execute after reset
release and have device side effects, as specified by the CPU's reset-drain
contract. Reads of the UART and MMIO FIFO input registers are the exception,
because those queues keep unread input through a core reset. The CPU has at
most one device read in flight. `soc_top` follows it from presentation to
response, and `device_read_stale` marks it when CPU reset arrives first. A
marked read that executes after the cutoff below, even after reset release,
returns its response without removing a UART byte or FIFO word or
acknowledging a BREAK. With `ASYNC_CPU_CLOCK=1`, the mark reaches the SoC
clock before `rst_core` releases.

The cutoff is the `i_clk` edge that raises `rst_core`. That edge clears the
input-read pulses, the registered write mask, the UART transmit strobe and,
with `ENABLE_HANG_TRIAGE=1`, the hang report, and they stay clear until
release. From the edge that raises `rst_core` until release, the SoC issues no
new FIFO pops or pushes, UART transmit writes or FIFO clears, whatever state
the registers powered up in. A previously registered strobe may complete on
that edge. The UART can still transmit queued bytes and receive input during a
core-only reset.

On a common clock the cutoff is the first `i_clk` edge that samples the
reset request. With `ASYNC_CPU_CLOCK=1` it is normally the third, and a fast
CPU clock can enter reset before it. The mark is set after the CPU enters
reset and then crosses to `i_clk`, so it does not bring the cutoff forward.
An access whose strobe registers before the cutoff takes effect even if the
CPU is already in reset. Such a read removes its byte or word although the
CPU discards the response.

The Debug Module survives `ndmreset` and SYSRESET and resets with the external reset.
The SYSRESET register at `0x4002_F000` raises the same core reset. A write
with both low byte strobes set and low 16 data bits `0x7777` holds a request
for 64 `i_clk` cycles; the upper data bits are ignored. Reads return zero.
Byte writes, other low-halfword values and neighbouring addresses do nothing.
The core reset clears the MMIO write strobes, so a second key store cannot
extend the pulse. External reset cancels the request;
the core reset it causes does not, so the pulse expires on its own.
The request crosses through the existing reset pairs in asynchronous mode.
BRAM and DDR storage survive, but dirty cache lines are discarded, just as
with `ndmreset`. The CPU restarts at its boot address; software must arrange
any writeback and image restoration needed to boot again. OpenSBI uses the
register through `syscon-reboot` for cold and warm SBI reset requests.
A transport hard reset cancels a pending DMI access even while the external
reset holds the module inactive. The separate power-on request clears debug
transport ownership and the pending DMI request. Its CPU side uses
`i_cpu_clk` in this configuration. Its TCK side asserts asynchronously
and can release independently. The
CPU clock runs while power-on reset is held. The [RTL guide](../README.md#build-and-simulation)
describes the power-on contract.

An unmapped debug write retains its DECERR response across an external
reset. CPU-generated USER values have no other platform meaning.
When `ASYNC_CPU_CLOCK=1`, `boards/x3/constr/cpu_clock_boundary.tcl` and
`asic/constraint.sdc` bound CPU/SoC crossing delays (Gray-pointer skew and
held payloads) at 0.8 of the faster clock's period. On the X3,
`boards/x3/constr/cpu_clock_boundary.tcl` always defines `cpu_dtm_tck` on the
debug-transport `BSCANE2` primitives and bounds CPU/TCK toggle synchronizer
inputs at 0.8 and held DMI payloads at 1.5 of the faster clock's period.
The ASIC flow bounds both at 0.8 in both clock modes. Its
[TAP reset contract](../../../asic/README.md#timing-constraints) also
requires external TRST_N release while TCK is low. Clock-group exceptions
must not override these bounds.

The NIC and the DMA test engine are AXI4 masters with 256-bit data. Each
moves a 32-byte line per beat, except in the engine's burst mode, which uses
four narrow beats per line ([AXI library](../lib/axi/README.md)).
Setting `EXT_DMA_PORTS` above zero appends external 256-bit AXI4 DMA slave
ports (with `EXT_DMA_ID_BITS`-wide IDs) to `axi_mux`, each behind an
`axi_register_slice` on `i_clk` and `o_soc_rst`. Setting `EXTERNAL_MAC=1`
omits the internal `nic_mac_10g` block and exports the primary `nic_engine`'s
SoC-clock 64-bit AXI4-Stream TX/RX and MAC sideband ports to the SoC
boundary.
`axi_mux` joins the masters, round-robin per burst, and
`axi_coherent_bridge` turns their bursts into line requests on `cpu_top`'s
coherent ingress ([lib/axi](../lib/axi/README.md)). A burst outside cached
DDR is answered DECERR and an illegal one SLVERR, without a line request.
With `ASYNC_CPU_CLOCK=0`, the NIC, engine, mux and bridge reset with
`rst_core`. The ingress samples the same core-reset assertion as the bridge
and discards its pending response before the bridge can reuse the line ID.
An external DDR interconnect reset eventually asserts both registered
resets. The interconnect must cancel old requests, accepted halves and
replies before opening for new traffic, including reuse of an old ID.
Any unfinished DMA transaction, including a request accepted on the
first transport reset edge, is discarded when the owners sample reset.
The SoC cannot undo a completed external write. The memory controller and
its initialization logic determine which bytes survive a board reset.
The alias and peripheral register masters hold presented requests until
acceptance or the reset edge shared with their receivers. With
`ASYNC_CPU_CLOCK=1`, the paired core reset includes the DDR interconnect
reset and resets both sides of the DMA path.

The [NIC](../peripherals/nic/README.md#dma-error-responses) reports coherent
DMA errors, retries descriptor reads and status writes, and drops a TX
frame on a failed buffer read.
The DMA test engine aborts a failed transfer, drains its accepted response,
sets ERROR instead of DONE, and does not write success status. Board DDR
errors show in the memory-error counters. A fatal buffered-store
error stops the CPU; `platform_top.cpu.o_fatal_error` and `o_fatal_addr` hold
the failure for platform diagnostics until CPU reset.

`FETCH_VALID_FUZZ=1` delays local instruction completion using the configured
LFSR seed; it never changes a presented AXI response or repeats a memory access.

The APLIC has five sources and `NUM_HARTS` hart targets (one by default),
with direct and MSI delivery. The SoC exposes hart 0's direct interrupt
lines to the CPU. Both domains reset to direct mode. The four MSI address
registers reset to locked machine and supervisor IMSIC page addresses derived from the decoder bases
and `NUM_HARTS`. Its machine
and supervisor domains occupy 32 KiB at `0x4400_0000` and `0x4400_8000`.
The APLIC accepts naturally aligned 32-bit reads and writes. A write's byte
strobes must select exactly the addressed word within the 64-bit register
pair. Other writes are ignored and other reads return zero without side
effects, including reads covering `claimi`.

The IMSIC store decoder covers `[0x4800_0000, 0x4820_0000)`. Hart h's
machine page is `0x4800_0000 + 0x1000*h` and its supervisor page is
`0x4810_0000 + 0x1000*h`. `NUM_HARTS` defaults to one and supports up to
256 pages at each level. Each CPU owns its two 63-identity files and their
CSR ports. The SoC outputs CPU-clocked per-hart valid and level signals and
a shared identity. The CPU registers the identity as a one-hot pending mask.

Only aligned 32-bit stores at offsets 0 and 4 generate MSIs. Byte, halfword
and doubleword stores are ignored. Loads throughout the window return zero
without consuming an interrupt. CPU stores have priority over APLIC MSI
offers on the decoder port. An APLIC address with any bit above bit 31 set
is consumed and dropped before narrowing. The PMA device window permits
translated stores and prohibits instruction fetch, AMO, LR and SC.
