# AXI library

AXI4 interconnect, coherent ingress and clock crossings for the CPU, NIC
and DMA test engine in `soc_top`. `axi_mux` joins the masters and
`axi_coherent_bridge` turns their bursts
into requests on `cpu_top`'s coherent ingress, so their reads see data still
dirty in the L1D and their writes update or invalidate the CPU's cached
copies.

| File | Role |
|------|------|
| `axi_cdc.sv` | Five independent asynchronous FIFOs carrying all AXI4 channel fields between unrelated clocks |
| `axi_coherent_bridge.sv` | AXI4 slave into the coherent ingress: classifies each burst, splits it into line requests, and returns B and R in AXI order |
| `axi_channel_skid.sv` | One-entry fall-through buffer with registered READY for one AXI channel |
| `axi_channel_register.sv` | Two-entry buffer with registered READY, VALID and payload for one AXI channel |
| `axi_mux.sv` | N AXI4 slave ports onto one AXI4 master port, round-robin per burst, with the port index prefixed to ids |
| `axi_register_slice.sv` | Five-channel AXI4 two-entry skid register slice isolating VALID, payload and READY outputs |
| `axil_register_slice.sv` | Five-channel AXI4-Lite two-entry skid register slice isolating VALID, payload and READY outputs |
| `axil_reg_bridge.sv` | 64-bit AXI4-Lite register-file adapter with byte-strobed 32-bit writes (`o_wr_strb`), aligned 64-bit reads and optional full-dword writes |
| `axi_checker.sv` | Simulation-only protocol monitor for one AXI4 interface |
| `axi_mux_checker.sv` | Observes both sides of the mux to check ownership, routing and available offers |
| `axi_bridge_checker.sv` | Matches bridge bursts to line operations, replies, data and status |
| `axi_source_checker.sv` | Checks DMA master progress from an accepted engine command |
| `axil_checker.sv` | Simulation-only protocol monitor for one AXI4-Lite interface |
| `axi_mux_test_harness.sv` | cocotb top: `axi_mux` with three ports, each named separately |
| `coherent_axi_test_harness.sv` | cocotb top: `axi_coherent_bridge` connected to `coherence_dma_ingress` |

In `soc_top` and the TestRIG platform:

```
nic_engine (line_port_axi_bridge inside) --+
                                        +-- axi_mux -- axi_coherent_bridge -- coherent ingress
dma_test_engine_axi ---------------------+
hart non-cacheable alias ----------------+
```

The bus is 256 bits. The NIC moves one 32-byte beat per line. The engine
does the same or, with `MODE.BURST` set, moves each line as four 8-byte
beats: a WRAP read starting at dword (line index mod 4) and an INCR write.
The bridge makes each narrow beat a line request of its own, skipping write
beats with no strobes, so a CPU store can land between two beats of one
line. A line copied in burst mode can then mix older and newer source data,
and its destination changes a beat at a time. Without concurrent stores to
either region both modes produce the same data, and in both the data writes
complete before the optional status write and interrupt.

The primary NIC is port 0 and the engine port 1. The TestRIG platform
(`frost_rvfi_platform.sv`) includes the hart alias at port 2, so 3-bit
ids reach the bridge as 5-bit ids. In `soc_top`, the optional secondary
1G NIC precedes the alias when `ENABLE_1G_ETH != 0`. Default builds
(`BaseDmaPorts` = 3 or 4, `EXT_DMA_PORTS = 0`) present 5-bit ids to
the bridge, widening to `max(3, EXT_DMA_ID_BITS) + clog2(BaseDmaPorts +
EXT_DMA_PORTS)` when external DMA ports are enabled. An `axi_checker`
watches each upstream port and `axi_mux`'s downstream output (which connects
directly to the bridge's slave port when `ASYNC_CPU_CLOCK = 0`, or to `dma_cdc`
when `ASYNC_CPU_CLOCK = 1`) in simulation.

## axi_cdc

The AW, W and AR channels cross from the source clock to the destination
clock; B and R cross in the reverse direction. Each FIFO uses registered
Gray pointers, two-flop synchronizers and dual-clock RAM with a registered
output skid buffer. A channel preserves its full payload and holds VALID
and payload through backpressure. Address and data channels are independent.
`DEPTH` defaults to four RAM entries per channel, plus the output skid.

Each clock must take a rising edge with both FIFO reset pins high in
the same reset window before either pin falls. Both ends start in reset
and traffic may begin only after both clocks have observed it. Reset
discards queued beats, including any accepted on the last active edge
before a local reset takes effect. Reset the connected owners together.
CPU-only reset leaves the memory crossing active to drain outstanding
requests.

`cdc_reset_pair` waits for both release chains. In split-clock mode,
`soc_top` synchronizes four single-source five-stage pairs into registered
domain resets, and symmetric `cdc_reset_hold` handshakes wait for each clock
to sample both resets asserted together even if the clocks stop in turn.
Power-on reset presets the reset copies and clears the hold stages before the
first edge. See the [SoC reset sequence](../../soc_top/README.md).

In the optional FROST CPU clock configuration, the memory master crosses
before `soc_axi_slave`. DMA crosses after `axi_mux`, and
`axi_coherent_bridge` runs on the CPU clock. The common-clock configuration
uses direct wires. The constraints bound Gray-pointer and payload paths
below a period of the faster clock, without an asynchronous clock-group
exception between these two clocks.

## axi_coherent_bridge

Each AW and AR waits one cycle in an input register and is classified there.
A burst with AxSIZE wider than the bus, the reserved burst type, a FIXED
burst over 16 beats, a WRAP burst that is not 2, 4, 8 or 16 beats from an
AxSIZE-aligned address, or an INCR burst that crosses a 4 KiB boundary is
answered SLVERR. One whose start address lies outside
`[REGION_BASE, REGION_BASE + REGION_BYTES)` is answered DECERR. Neither sends
a line request: the bridge takes the burst's W beats and answers its B, or
every R beat with zero data, with the code. The region's boundaries are 4 KiB
aligned, so a legal burst that starts inside it ends inside it. The bridge
captures AWCACHE[3] for writes and ARCACHE[2] for reads with each burst. A
clear allocation bit marks its line requests as streaming. The coherent
home steers streaming misses to way 0 and services hits in any way.
If a hit pins way 0 in that set after the first lookup, subsequent retries
can allocate in any eligible way. AxLOCK, AxPROT and AxQOS are ignored, and an exclusive access is
performed as a normal one and answered OKAY, as AXI4 specifies for a slave without
exclusive support.

Beat addresses and byte lanes follow AXI4 for FIXED, INCR and WRAP bursts,
and W strobes are masked to each beat's lanes. A segment is the set of beats
one line request serves. When the bus is as wide as a line each beat is a
segment of its own. On a narrower bus a segment is a run of consecutive beats
in one line, merged in an assembly register, later beats overwriting earlier
ones byte by byte. A segment with no strobe set sends no request.

Line writes leave in AW and beat order, line reads in AR and beat order, and
the two directions are independent, as in AXI. A burst's B waits until all of
its W beats are in and every line it wrote has been answered, so a B means
the burst's bytes are ordered at the L2. R returns in AR order, one burst at
a time. An error from the ingress makes the burst's B SLVERR, or the R beats
of that line SLVERR. The tables hold `WRITE_BURSTS` and `READ_BURSTS` bursts,
four each by default, counting the input registers.

Writes use line ids `{0, n}` and reads `{1, n}`, n below
`2^(LINE_ID_BITS - 1)`. A write id is held from the segment's seal to its
line response; a read id until its segment's last R beat, so every line
response has a place in the read buffer. A write takes the lowest free id. A
read takes the first free id after the last read's, so a retired read id is
reused last. The coherent ingress registers read responses after accepting
their grants and holds each ID until both response and release. Writes take the line port first,
and a read waits for at most `STARVATION_LIMIT` write grants. The request
valid bit and line ID each use a copy of the registered read/write choice.
All copies hold that choice while the presented request waits, as the
ingress requires.

The cluster ingress admits eight line requests and preserves every bit of
the bridge's line ID. In soc_top the bridge's line IDs are four bits wide,
the full coherent request ID, so it has eight read and eight write IDs, and
its tables hold eight bursts per direction. A write's line response follows the
matching home Release, after its data operation and completion acknowledgement;
a read's follows its grant, which carries its final data. The ingress holds an
ID until both the response and the Release.

Every AXI READY and every B and R output comes from registered state, and
the line request is presented from registers. A one-beat read takes five
cycles from its AR handshake to its R beat when the ingress answers in the
next cycle; each segment occupies the line port for one cycle.

`i_rst` is synchronous and applies at the flops, so an output can stay live in
a first reset cycle, when the masters and the ingress on that reset ignore it.
The bridge resets with its AXI masters, and each reset of the ingress, which
drops the requests it holds, must overlap one of the bridge. In the
common-clock `soc_top` configuration, the masters, mux and bridge
reset with `rst_core`. A one-cycle core or DDR transport reset reaches the bridge and ingress
on the same edge. The bridge discards any reply already presented on that
edge, and the ingress clears its response valid before the bridge can accept
another reply. The optional
asynchronous configuration pairs the resets of the DMA owners across both
clocks.

## axi_mux

The downstream id is `{port index, upstream id}`. B and R return to the
port named by the high bits. Each port has separate AW, W and AR skids.
The downstream interface has one B skid and one R skid. Each skid drives
READY from a register and passes VALID and payload through when empty.
If the consumer stalls, the skid holds the accepted beat until the consumer
takes it. The next beat can pass through on the following cycle. With a
ready consumer each channel sustains one beat per cycle.

AW and AR arbitrate round-robin per burst. Several ports can hand requests
to their skids on the same edge. A grant holds until the downstream
handshake. An AW competes once that port also has a W beat available.
The **first downstream AW presentation** reserves `{port, AWLEN}` in the
`W_DEPTH`-entry FIFO. The oldest reservation owns W for `AWLEN + 1`
transfers. With no older reservation, the first W beat can transfer on
that same edge, even if AWREADY is low. A stalled AW retains its grant
through FIFO full and even after all its data transfers. It never reserves
a second entry.

The mux and its neighbors discard transfers on their shared reset edge.
AW, W and AR can still be presented on that edge. Reset clears the grants,
W queue and skids. READY rises after the first active edge following
release. External DMA ports also have full register slices to isolate
the forward paths.

## Register slices

`axi_register_slice` (AXI4) and `axil_register_slice` (AXI4-Lite) put a
two-entry `axi_channel_register` on each of the five channels. AW, W and AR
travel toward the slave. B and R return toward the master. Every VALID,
payload and READY output comes directly from a
register, with zero combinational paths between slave and master ports. Each
channel sustains one beat per cycle and holds VALID and payload steady
across stalls. If both entries fill, upstream READY rises after the first
buffered beat is accepted downstream.

`i_rst` is synchronous active-high at the flip-flops only. During reset every
VALID and READY output clears on the clock edge and buffered beats are
discarded, so the upstream and downstream endpoints must share the same reset
epoch (`o_soc_rst` in `soc_top`). Each slice adds one cycle of latency per
direction on the external port it guards: `axi_register_slice` sits off every
CPU path, and `axil_register_slice` sits off every CPU instruction, cache,
BRAM, DDR and internal-MMIO path (traversed only by CPU loads and stores
targeting the optional external AXI4-Lite window).

## axi_checker

The monitor samples its inputs on rising edges. It ignores history before
the first synchronous reset, discards live offers and queues on that edge,
and requires all five VALIDs low on further reset edges and the release
edge. Violations report `$error` with the interface number. With
`FROST_SIM_ASSERTIONS` these errors are immediate assertion actions under
the system bench's runtime control. Synthesis and formal omit the checks.

* VALID and the full payload hold through backpressure, including the
  accepting edge. This includes AxCACHE, AxPROT and AxQOS. Four-state
  simulators also check defined handshakes, valid controls, strobed WDATA
  and active bytes of successful RDATA.
* Every offered address must have legal burst geometry and an assigned
  AxCACHE encoding. Exclusive bursts must be aligned to their power-of-two
  span, at most 128 bytes and 16 beats. An exclusive AW offered while
  an exclusive read of the same ID is still in flight is an error, even
  on the final R handshake. See [Arm IHI 0022H A7.2.2 and A7.2.4](https://developer.arm.com/-/media/Arm%20Developer%20Community/PDF/IHI0022H_amba_axi_protocol_spec.pdf#page=96).
  A missing pair or mismatched attributes produce a warning, following
  [AMD PG101](https://docs.amd.com/r/en-US/pg101-axi-protocol-checker/AXI-Protocol-Checks-and-Descriptions)
  (`AXI_RECM_EXCL_PAIR` and `AXI_RECM_EXCL_MATCH`). AxQOS may differ.
  FROST warns on every accepted exclusive and rejects EXOKAY. A standalone
  checker with `SUPPORT_EXCLUSIVE=1` permits EXOKAY on exclusive reads and
  their paired writes with matching attributes, only if the read returned EXOKAY.
  A younger exclusive read with the same ID replaces the pending pair,
  even if the younger read then fails. An ordinary read or an exclusive
  read with a different ID preserves it. The checker also rejects mixed
  OKAY and EXOKAY responses in one read burst.
* W follows AW order. A first AW offer suffices to check WLAST and WSTRB,
  including a stalled W. Earlier W transfers retain their LAST and strobes
  until their addresses arrive. Empty and partial strobes are legal.
  `MAX_PENDING_AW` counts accepted addresses awaiting data after simultaneous
  transfers. Zero selects unbounded storage. The mux output allows
  `W_DEPTH` (4), each input adds one AW skid (5), and each raw external
  port adds its two AW slice slots (7).
* BVALID requires an earlier AW and final W handshake. RVALID requires an
  earlier AR handshake and RLAST on exactly the last beat, including on
  errors. Responses match the oldest eligible request of the same full ID
  and direction. Only handshakes advance the queues.
* Set `+axi_check_drain=1` when the bench stops issuing and supplies all
  remaining beats, replies and READYs before finishing. It checks for
  unfinished transfers at simulation end. AXI specifies no fixed timeout.

Some checks need a second observation point. The mux monitor reconstructs
skid contents from transfers and reserves the W owner on each first AW
offer. It checks W data and response routing even for equally shaped bursts.
The DMA source monitor checks that an accepted line command produces its
address and all W beats independently of READY and accepts returned R beats
without another command. These progress checks use FROST's known source
availability. Silence on an arbitrary external port cannot establish intent.
The AXI4 register-slice monitor compares wrapper pins with channel outputs
on both clock edges.

The bridge monitor checks the stronger local order across IDs in each
direction, line addresses, strobed bytes, error mapping, B after all written
line replies and R data against the matching reply. It observes the
bridge clock after any CDC. From accepted beats and line replies it
predicts when the head write is complete and when the head read's line
has returned. The bridge must then present BVALID or RVALID regardless
of READY. Rejected reads have no line reply to establish their timing.
The isolated `axi_coherent_bridge` bench also sets
`+axi_check_memory=1` to check readback of written bytes at line issue
order. This requires a single writer and the bench's line memory semantics.
In a shared system the hart can change memory independently.

## Verification

| Target | Coverage |
| --- | --- |
| `axi_coherent_bridge`, `axi_coherent_bridge_64`, `axi_coherent_bridge_32` | Random bursts of every type and size against a byte reference at 256, 64 and 32 bits, exact ordered line segments, separate malformed-strobe cases, error bursts, ingress errors, out-of-order line responses with stalls, exhausted ids and tables, read starvation under writes, and reset with bursts in flight |
| `coherent_axi_ingress`, `coherent_axi_ingress_64`, `coherent_axi_ingress_8` | The bridge connected to the ingress (four entries; eight, with soc_top's eight line IDs and bursts per direction, in `_8`), delayed coherent channels, full credits, B after every line release, and shared reset at each coherent stage |
| `axi_cdc`, `axi_cdc_256` | All channel fields at 512 and 256 bits, six outstanding beats per stalled channel, independent backpressure, gapless pushes through wraparound, and ordered reset cancellation at the RAM read, skid arrival, and stalled head |
| `axi_cdc_reset_pair` | Queued traffic in both directions with either clock stopped across a paired reset, including a second pulse during staggered release |
| `platform_ext_dma_b_visibility` | At the real L2, B after the last Release for a four-beat write, immediate strobe-merged readback, and propagation of a final-line error |
| `axi_mux` | Three masters sharing id values against a slave interleaving read beats, exact downstream addresses, prefixed IDs, granted W beats and byte maps, early and late write data, and reset with simultaneous AW, W and AR offers followed by a fresh W owner. Directed tests check W before AW with a competing writer, sustained full rate and READY isolation on all five channels. |
| `axi_register_slice`, `axil_register_slice` | Full-rate streaming, random upstream/downstream stalls, full-skid backpressure, synchronous reset cancellation and individual input perturbations with all five channels empty and full |
| `soc_ext_plugins` | `soc_top` cached build with `EXT_DMA_PORTS=2` (`EXT_DMA_ID_BITS=4`), `EXTERNAL_MAC=1`, `EXT_AXIL_WINDOW=1` and `ENABLE_1G_ETH=1`: packed two-port external DMA bursts (matching IDs across ports) contending with the internal DMA engine, write and read DECERR out-of-aperture responses, DMA copies and NIC rings crossing the upper limit, external MAC AXI4-Stream TX/RX loopback, independent one-hot TX-ready and RX-ready isolation, APLIC source 2 wired-OR sharing with the 1G NIC, and external AXI4-Lite reads/writes/SLVERR and reset cancellation of a stalled external read with one zero doubleword response |
| `soc_ext_axil_bram` | `soc_top` BRAM-only build (`ENABLE_CACHED_TIER=0`, `EXT_AXIL_WINDOW=1`), filtered to `ext_axil_window`: external 16 KiB AXI4-Lite reads and writes across all four pages, SLVERR propagation, and core reset after external read acceptance with one zero doubleword response |
| `axil_reg_bridge` | 32-bit and wide 64-bit register mapping across all strobes, AW/W skew, aligned 64-bit reads, concurrent read/write serialization, uninterrupted response offers through stalls, reset abandonment on each channel and bounded read service under sustained writes |
| `axi_checker` | Cold-start history, causal stalls on all five channels, leading W bursts, narrow lanes, 256 beats, queue turnover, interleaved IDs and exclusive pairing |
| `pytest -v -rs tests/test_axi_checker_negative.py` | Fast Python Tests runs the Verilator cases in the frost image. Each trace checks the first error or the expected warning and exit status. The four-state cases skip in that image and run when Icarus Verilog supplies both `iverilog` and `vvp` on PATH. |

Unbounded formal safety tasks check the bridge (`axi_coherent_bridge`: AXI4 slave
rules, B and R order and codes, each line write carrying exactly the bytes
of its segment, R data for an arbitrary byte, and the ingress's request
rules, with 8-byte lines on a 16-bit and a 64-bit bus, and with `soc_top`'s
256-bit bus and 32-byte lines at four and eight bursts and line IDs per
direction; addresses are reduced to 16 bits), the mux (`axi_mux`: AXI4
skid conservation, W in AW presentation order and B and R reaching the port their
id names), the register slices (`axi_register_slice`: per-channel AXI4 and
AXI4-Lite hold rules, two-entry occupancy bounds, ordered payload transfer
and reset clearing), and the clock-domain crossing (`axi_cdc`: per-channel AXI4 hold
rules, in-flight bounds, FIFO ordering across RAM-entry reuse, and reset
gating and overlap for both the paired and registered DMA resets at
reduced widths). See the [formal guide](../../../../formal/README.md).
The assertions cover response
ordering, no duplicate responses and conservation of outstanding requests;
they do not establish eventual completion or starvation freedom. The three
bridge cocotb benches and the mux bench check completion with timeouts,
including reads under sustained writes in the bridge. The whole-system programs
`dma_torture`, `nic_loopback`, `nic_dma_stress`, `nic_echo` and the `pa_dma_test` and
`pa_nic_packet_test` families run the NIC and the engine through the bridge
in both memory configurations.

## AXI4-Lite registers

`axil_reg_bridge` connects a 64-bit AXI4-Lite slave to a register file with
byte-strobed 32-bit writes, separate complete 64-bit writes, and an aligned 64-bit read
pair. `ADDR_BITS` selects the window offset width. `WIDE_OFFSETS` packs
`WIDE_COUNT` aligned offsets, least-significant entry first.

The bridge accepts AW and W in either order, buffers their payloads, and
executes one transaction at a time through response acceptance. B and R are
registered and return OKAY. AxPROT is accepted and ignored. Reset abandons
transactions and clears control state at the flops; in a first reset cycle
the handshakes and register writes can stay live, and the register file and
the requester take the same reset. A write with every strobe set at a
listed wide offset asserts `o_wr64_en`. Other writes to those dwords have no
effect. For other offsets, any upper-half strobe selects the upper word;
otherwise the lower word is selected. Any set strobe asserts `o_wr_en`.
`o_wr_strb` carries the selected word's four byte strobes alongside
`o_wr_data`. Reads align the offset down to eight bytes and capture
`i_rd_pair` once.

Either AWVALID or WVALID wins the first tie with ARVALID. If ARVALID is
high when the master accepts B, the bridge selects that read at the next
idle decision and raises ARREADY two cycles after the B handshake. Thus a
pending read waits through at most one write response. This assumes the
master supplies both write channels and accepts the response.

`axil_checker`, instantiated by the bridge, checks held-channel stability,
responses against accepted requests, and the AXI4-Lite response encoding in
simulation. It accepts independent AW and W ordering. Its body is empty in
synthesis and formal builds. `axil_reg_bridge` has formal properties for
transaction conservation, read priority after B, and the complete address,
strobe and data mapping.

## Integrating board-level blocks

`frost`, `platform_top` and `soc_top` expose three compile-time integration
hooks (all zero by default, so standard builds instantiate zero extra logic)
along with `o_soc_rst`, the SoC-domain synchronous active-high reset on
`i_clk`. Board-level blocks that attach to any of these ports run on `i_clk`
and reset with `o_soc_rst` (or cross from their own clock through `axi_cdc`
or a dual-clock FIFO before reaching these ports).
An external master or slave samples `o_soc_rst` directly at its flops on
`i_clk`. An extra reset pipeline register would reset it one edge after the
port slices.

### 1. External coherent AXI4 DMA masters (`EXT_DMA_PORTS`)

Set `EXT_DMA_PORTS = N` (requires `ENABLE_CACHED_TIER = 1`) and
`EXT_DMA_ID_BITS = W` (default 3, must be nonzero) on `frost` or `soc_top`
to attach `N` external AXI4 DMA masters, such as a PCIe root complex or an
accelerator, to `dma_interconnect`.

- Port layout: each signal on `i_ext_dma_*` and `o_ext_dma_*` is a flat
  vector packed across ports `0 .. N-1`, where port `p` occupies
  `[p*WIDTH +: WIDTH]`. Data is 256 bits (`wstrb` 32 bits), addresses are
  64-bit full physical addresses, and IDs are `EXT_DMA_ID_BITS` bits wide.
  `soc_top` zero-extends every upstream ID to `max(3, EXT_DMA_ID_BITS)`, and
  `axi_mux` prefixes `clog2(BaseDmaPorts + N)` port bits.
- Register-slice isolation: `soc_top` places an `axi_register_slice` on every
  external port between the top-level pins and `axi_mux`, so external logic
  never creates a combinational loop through `axi_mux`. Simulation also
  attaches an `axi_checker` to each external port.
- Burst and coherence rules: FIXED, INCR and WRAP bursts follow AXI4 rules
  (see `axi_coherent_bridge` above). Legal bursts starting inside
  `[CACHED_BASE, CACHED_BASE + DmaApertureBytes)` execute coherently through
  the L2 home, probing L1D without software cache maintenance. The aperture
  covers DDR up to the internal RVY tag table, or all DDR when there is
  no table. Both NICs and the test engine check the entire transfer
  against that limit before issuing a request. Out-of-range
  bursts return DECERR; illegal bursts (over-wide AxSIZE, invalid WRAP length
  or alignment, INCR crossing a 4 KiB boundary) return SLVERR.
- Cache allocation hints: `AWCACHE[3] = 0` or `ARCACHE[2] = 0` marks a burst
  as streaming. Misses prefer L2 way 0 with the retry rule above, and hits
  use any way. Setting the allocation bit allows normal L2 allocation.
- Reset contract: `o_soc_rst` asserts whenever `soc_top` resets the DMA mux,
  slices and coherent bridge (including core reset, SYSRESET and `ndmreset`,
  plus DDR interconnect reset with either common or independent CPU clocks).
  External masters must drop pending transactions on `o_soc_rst` and wait for
  `o_soc_rst == 0` before issuing requests.

### 2. External Ethernet MAC (`EXTERNAL_MAC`)

Set `EXTERNAL_MAC = 1` (requires `ENABLE_CACHED_TIER = 1`) to omit the
internal `nic_mac_10g` block and export the primary `nic_engine`'s SoC-clock
MAC boundary on `o_ext_mac_*` and `i_ext_mac_*`. The engine keeps its MMIO
register window at `0x4003_0000`, descriptor rings, coherent DMA master and
APLIC source 4 interrupt unchanged.

- Data streams (on `i_clk` / `o_ext_mac_rst`): 64-bit AXI4-Stream TX
  (`o_ext_mac_tx_tvalid`, `i_ext_mac_tx_tready`, `tdata`, `tkeep`, `tlast`,
  `tuser`) and RX (`i_ext_mac_rx_tvalid`, `o_ext_mac_rx_tready`, `tdata`,
  `tkeep`, `tlast`). `tkeep` uses contiguous low-byte masks (`8'hFF` on
  non-final beats, `(8'h01 << n) - 1` for `n` in `1..8` on final beats).
  `o_ext_mac_tx_tuser = 1` on a final TX beat marks an aborted frame that the
  MAC must discard without sending on the wire. `o_ext_mac_tx_csum[14:0]`
  carries the per-frame checksum request (`{offset_div2[6:0], start_div2[6:0],
  enable}`) valid on the first beat of each TX frame.
- `o_ext_mac_rst` is the NIC's SoC-domain reset. After DMA drain for
  `CTRL.RESET` or subsystem reset, `o_ext_mac_soft_rst` pulses for four
  SoC clock cycles. `o_ext_mac_restart` is a one-cycle pulse requesting a
  MAC-domain reset generation. The external MAC returns `i_ext_mac_ready[1:0]` (`{rx_ready,
  tx_ready}`: bit 0 is TX ready, bit 1 is RX ready), `i_ext_mac_link[7:0]`
  (mapped to `LINK[7:0]`; bit 0 also drives `o_nic_rx_block_lock`), and
  `i_ext_mac_raw_loopback_en`.
- Flow control, RX FIFO limit and counters: `o_ext_mac_loopback`,
  `o_ext_mac_station_addr[47:0]`, `o_ext_mac_pause_ctrl[1:0]`,
  `o_ext_mac_pause_high_water[13:0]`, `o_ext_mac_pause_low_water[13:0]`,
  `o_ext_mac_pause_interval[15:0]`, `o_ext_mac_rx_fifo_limit[13:0]`,
  `o_ext_mac_rx_fifo_limit_wr`, `i_ext_mac_rx_fifo_limit_busy`,
  `o_ext_mac_rx_desc_starved` and `i_ext_mac_totals[21*64-1:0]` (the 21
  MAC-domain 64-bit counters, `nic_pkg` indices 10 through 30,
  `CntRxMacOverflow` through `CntPcsRxnotintable`, packed in order; unused
  counters may be tied to zero).
- Reference implementations: `hw/rtl/peripherals/nic/nic_mac_10g.sv`,
  `nic_mac_1g.sv` and `nic_mac_cdc.sv` implement this boundary.

### 3. External AXI4-Lite peripheral window (`EXT_AXIL_WINDOW`)

Set `EXT_AXIL_WINDOW = 1` (works with both `ENABLE_CACHED_TIER = 1` and
`ENABLE_CACHED_TIER = 0`) to expose a 16 KiB AXI4-Lite master port
(`o_ext_axil_*` / `i_ext_axil_*`) mapped at physical addresses
`0x4002_4000` through `0x4002_7FFF`.

Use [vector segment accesses](../../cpu_and_mem/cpu/vector/README.md#segment-accesses-to-devices)
only if every addressed register accepts the transfer, since a later error
response can cause a retry to repeat earlier side effects.

- Addressing and isolation: `o_ext_axil_awaddr` and `o_ext_axil_araddr` are
  14-bit byte offsets within the 16 KiB window. `soc_top` places an
  `axil_register_slice` on the boundary (plus `axil_checker` in simulation),
  breaking combinational paths between the local device decoder and the
  external slave.
- Data lanes and helper bridge: the port is 64 bits wide (`wdata`/`rdata`
  64 bits, `wstrb` 8 bits) matching the NIC and DMA register ports. For a
  32-bit or mixed 32/64-bit register bank, instantiate `axil_reg_bridge` with
  `ADDR_BITS = 14` and override `WIDE_COUNT` and `WIDE_OFFSETS` (by default
  `WIDE_COUNT = 2` reserves dwords `0x070` and `0x078` for full 64-bit writes
  and drops 32-bit writes to them; for a 32-bit-only bank, set `WIDE_COUNT = 1`
  and `WIDE_OFFSETS` to an unused dword-aligned offset). Responses (`bresp`/`rresp`) propagate back to the CPU AXI
  response, so returning `SLVERR` (`2'b10`) raises a load or store access
  fault.
- Interrupts and reset: wire a peripheral's level-high interrupt to
  `i_external_interrupt` (APLIC source 2, wired-OR with the secondary 1G NIC
  interrupt when `ENABLE_1G_ETH != 0` in a cached build, and dedicated to the
  pin when `ENABLE_1G_ETH = 0` or `ENABLE_CACHED_TIER = 0`).
  Reset the slave with `o_soc_rst`; if `o_soc_rst` asserts mid-transaction,
  `soc_top` cancels the pending local access and clears the slice.
