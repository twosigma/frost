# NIC (net10g on the coherent DMA port)

FROST's NIC puts the [10GBASE-R MAC/PCS](../../net10g/README.md) on the SoC.
Software sees a 4 KiB register window at `0x4003_0000` and one interrupt
(APLIC source 4). Frames move through RX and TX descriptor rings in cached
DDR, which the NIC reads and writes through its AXI4 master and the
cache hierarchy's coherent DMA port, so the driver needs no cache
maintenance. Packet FIFOs cross between the SoC clock (`i_clk`) and the
MAC's TX and RX user clocks. This file
is the hardware reference the Linux
driver ([`frost_net10g`](../../../../linux/frost-net10g/README.md)) follows.

| Module | Domain | Responsibility |
| --- | --- | --- |
| `nic_pkg.sv` | - | Register map, interrupt bits, beat codes, request kinds, and descriptor bits, shared with the benches and `sw/lib/include/nic.h` |
| `nic_top.sv` | all | Structural wrapper composing `nic_engine` with either `nic_mac_10g` (`GMII_MODE=0`) or `nic_mac_1g` (`GMII_MODE=1`) for single-block benches |
| `nic_engine.sv` | core | MAC-agnostic NIC core: AXI4-Lite register slave (`axil_reg_bridge`), CSRs, interrupt controller, RX/TX descriptor engines, DMA front end, AXI4 DMA master (`line_port_axi_bridge`), and `nic_core_reset_ctrl`, facing the attached MAC block over core-clock 64-bit AXI4-Stream TX/RX and sideband ports |
| `nic_csr.sv` | core | Register file: control, status, station address, rings, link and PHY registers, 64-bit counters |
| `nic_irq.sv` | core | Interrupt status, mask, and per-direction completion moderation |
| `nic_pause_rx.sv`, `nic_pause_tx.sv` | MAC | 802.3x flow control around the MACs (see Registers) |
| `nic_pause_rx_wire.sv` | RX MAC | Validates PAUSE on decoded XGMII before packet storage, independently of host backpressure |
| `nic_mac_cdc.sv` | MAC + core | Shared core-to-MAC crossing shell: core-clock 64-bit AXI4-Stream TX/RX to 68-bit packet FIFOs and TX checksum side FIFO, `nic_mac_reset_ctrl` and `nic_domain_reset`, 802.3x pause control, status synchronizers, and event counters |
| `nic_pause_recovery.sv`, `nic_pause_endpoint.sv` | MAC + core | Clock probes, held TX trip, applied PAUSE commands and grant |
| `nic_mac_10g.sv` | MAC + core | Pluggable 10GBASE-R MAC/PCS block (`eth10g_mac_pcs` behind `nic_mac_cdc`) with raw 64-bit PMA ports and optional raw loopback (`RAW_LOOPBACK`) |
| `nic_mac_1g.sv` | MAC + core | Pluggable 1 Gb/s GMII MAC block behind `nic_mac_cdc` with native GMII TX/RX ports, 1G PCS status-vector diagnostics, and optional preamble error tolerance (`RX_PREAMBLE_ER_TOLERANT`) |
| `nic_dma_front.sv` | core | Both engines' requests onto the one DMA line port: eight entries with at most six per side, an order guard for a read and a write of one line, RX priority with grant-counted TX aging, response steering, aperture refusal, and the RESET drain |
| `nic_desc_fetch.sv` | core | One ring's descriptor supply: prefetch cursor, two-line cache, eligibility fixed when the read is requested |
| `nic_completion.sv` | core | One ring's status writes, retries, completion pulses and descriptor error events |
| `nic_rx_engine.sv` | core | Frames from the RX FIFO into ring buffers: filter, `nic_byte_pack`, truncation, status writes |
| `nic_tx_engine.sv` | core | Ring buffers into the TX FIFO: validation, reads through a reorder buffer, `nic_byte_unpack`, status writes |
| `nic_tx_beat_merge.sv` | core | Joins discontiguous segments into a continuous stream of 8-byte beats |
| `nic_tx_segment.sv` | core | Frame stream segmentation stage: cuts large frames at segment limits with header updates |
| `nic_byte_pack.sv` | core | 8-byte beats to strobed 32-byte line writes at any byte address |
| `nic_byte_unpack.sv` | core | 32-byte lines to 8-byte beats from any byte offset |
| `nic_core_reset_ctrl.sv` | core | Core-domain RESET drain and reset pulse sequencer, emitting a single-cycle `o_mac_restart` pulse |
| `nic_mac_reset_ctrl.sv` | core | Per-domain reset generation handshake for a MAC block's TX and RX clock domains |
| `nic_reset_ctrl.sv` | core | Structural composition of `nic_core_reset_ctrl` and `nic_mac_reset_ctrl` |
| `nic_domain_reset.sv` | MAC (one per domain) | Isolates the domain, applies its registered reset and acknowledges the generation |
| `nic_reset_test_harness.sv` | bench | Controller, two domains, two `async_fifo`s, and a `cdc_gray_count` across three clocks |

The crossing primitives live in `hw/rtl/lib/cdc` (`cdc_sync`,
`cdc_reset_sync`, `cdc_gray_count`, `cdc_mailbox`) and
`hw/rtl/lib/fifo/async_fifo.sv`.

## Integration

`soc_top.sv` instantiates `nic_engine` beside `nic_mac_10g` for the 10GBASE-R
port (or omits `nic_mac_10g` and exports `nic_engine`'s SoC-clock AXI4-Stream
and sideband ports up to `frost.sv` when `EXTERNAL_MAC != 0`), and when
`ENABLE_1G_ETH != 0` instantiates a second `nic_engine` beside
`nic_mac_1g` for the 1 Gb/s GMII port. Each pair connects in the SoC clock
domain (`i_clk`) over 64-bit AXI4-Stream TX/RX ports plus reset, flow-control,
link-status, and counter-total sideband signals. A different MAC block that
implements this boundary attaches to `nic_engine` without changing the engine.
Beat-code/TKEEP conversion at the boundary (`nic_pkg::beat_code_to_tkeep` and
`nic_pkg::tkeep_to_beat_code`) is purely combinational and adds zero registers.

| Interface | Connection |
| --- | --- |
| Registers | A 4 KiB window at `0x4003_0000` (and `0x4002_2000` for the optional 1G port), inside the strongly ordered MMIO range |
| Interrupt | APLIC source 4 (and source 2, wired-OR with `i_external_interrupt`, for the optional 1G port) |
| DMA | An AXI4 master with 256-bit data, 3-bit ids and 64-bit addresses. Each line request is one 32-byte beat (AxLEN 0, AxSIZE 5, INCR) at its full physical address, and an SLVERR or DECERR response fails it. `soc_top` connects it to `axi_mux` alongside the DMA test engine, the hart's non-cacheable alias port, and any optional 1G NIC or external DMA ports, round-robin per burst, and `axi_coherent_bridge` (after `axi_cdc` when `ASYNC_CPU_CLOCK != 0`) takes the bursts to the cache hierarchy's coherent DMA port ([AXI library](../../lib/axi/README.md)) |
| MAC clocks | `frost.sv` brings in the TX and RX clocks separately, each with a presence level (`i_nic_tx_clk`, `i_nic_rx_clk`, `i_nic_tx_clk_ok`, `i_nic_rx_clk_ok`), and gives the PHY inputs defaults |
| Block lock | `o_nic_rx_block_lock` exports the PCS block lock (LINK's RX_LOCKED, already synchronized to the core clock) for a board's transceiver supervisor |

`RAW_LOOPBACK` (a `frost.sv` parameter, default 1, passed down to
`nic_mac_10g`) builds the raw loopback behind PHY_CTRL's MAC_LOOPBACK. That
path feeds the raw TX word into the RX PCS with no crossing logic, so it
needs one clock on both MAC clock ports, as simulation provides. With
`RAW_LOOPBACK=0`, for a transceiver's independent TX and RX clocks, the
loopback is not built: raw RX comes only from the PHY inputs, and PHY_CTRL
stores MAC_LOOPBACK but it selects nothing. Software chooses MAC_LOOPBACK
from PHY_STATUS's CLK_SHARED, so that build reads CLK_SHARED as 0 whatever
the board drives; the other PHY_STATUS bits follow the board.

The ASIC sets `MAC_CLOCKS_SHARED=0` and `RAW_LOOPBACK=0` at
`platform_top`. The first parameter declares the clock wiring independently
of the loopback option. `nic_mac_10g` rejects raw loopback when the clocks
are declared separate, even when their nominal periods match.

Constrain the clock crossings one by one, as the
[X3 constraints](../../../../boards/x3/constr/x3.xdc) do for Gray-bus delay and
skew, held mailbox payloads, single-bit synchronizers and reset assertion. Cutting the whole clock
pair would hide an unconstrained crossing. The constraints find each
synchronizer by its first-stage register, `stage_q` in `cdc_sync`.

Inside the [10G MAC/PCS](../../net10g/README.md#link-status-and-errors),
`fault_sync` carries registered RX faults to TX. After a TX reset,
`startup_request` crosses to RX and `startup_reply` returns to TX.
TX stays in local fault until RX has answered and needs healthy status
and an enabled full idle before accepting a packet. STATUS.TX_READY and
LINK.TX_LINK_READY are separate indications. X3 and the
[VCU118 constraints](../../../../boards/vcu118/constr/vcu118.xdc) bound the
paths to the first synchronizer stage of all three crossings. The
[ASIC constraints](../../../../asic/constraint.sdc) apply minimum and
maximum delays to the crossings in both directions.

On the X3 the link carries Debian's NFS root over fiber. The bare-metal
examples `sw/apps/nic_loopback` (internal loopback),
`sw/apps/nic_dma_stress` (loopback during coherent DMA copies) and `sw/apps/nic_echo`
(echoes frames from a link partner) have full-system simulation tests.
The Linux driver is a DKMS module for Debian's kernel; see the
[driver guide](../../../../linux/frost-net10g/README.md). The hardware
regression's Linux stage tests it with `frost_nettest` (from the
`frost-stress` package) through the driver's loopback feature: the raw
loopback when both MAC directions share a clock, the transceiver's PMA
loopback otherwise.

### The X3 transceiver

The X3 (`boards/x3/x3_frost.sv`, `RAW_LOOPBACK = 0`) runs the MAC over a GTY
transceiver, wrapped by `boards/x3/x3_nic_gty.sv`:

| Part | X3 setting |
| --- | --- |
| Channel | Channel 0 of quad 231 (GTYE4_CHANNEL_X0Y28), lane 1 of the DSFP28 cage labelled 2 |
| Line | Raw 64-bit PMA at 10.3125 Gb/s; the soft PCS does the 64b/66b coding |
| Clocks | QPLL0 from the card's Ethernet reference clock. The TX USRCLK2 and the recovered RX USRCLK2 are the MAC clocks |
| Supervisor | Runs on a free-running supervisor clock and controls the transceiver's resets |

The supervisor's clock-OK means its user clock is running and no reset that
stops that clock is pending (an RX PCS reset leaves it up); every low
interval lasts at least 1 ms, so the NIC's synchronizers see it whenever the
core clock runs during that stretched low (a subsystem reset on clock return
resets the core side directly instead). Any drop of the RX reset done takes
RX clock-OK down without waiting for a clock edge, even one too short for
the supervisor to sample. When a stopped receive clock returns, the MAC can
still finish a frame it held before the loss. With a running core clock
during that stretched low (or a subsystem reset on return), the core side of
the receive FIFO is in reset by the time such a word could arrive, and READY
returns only after a new reset handshake. The X3 and VCU118 constraints
bound that path so that the core samples the loss within two core clocks,
and both wrappers assert subsystem reset on monitored CPU clock lock loss; a
reusable integration that parks the core clock without reset across the
entire 1 ms stretched low can miss a short RX loss once the supervisor
finishes stretching it.
RX_SIGNAL_OK reports RX reset completion and permission to receive.
The supervisor withdraws permission before a commanded reset that can stop
the RX clock. An unexpected loss of RX reset completion is captured even
while the clock is stopped, and RX_SIGNAL_OK falls after the clock samples
that loss.

If block lock stays absent for 100 ms, the supervisor resets the RX PCS,
which keeps both clocks and READY, and retries after each further 100 ms
without lock. Every tenth retry in a row is a full RX reset (GTRXRESET)
instead. UG578 asks for that after the receive inputs are connected or the
far end powers up, so a fiber plugged in later can still lock. Block lock, or any
reset other than the PCS reset, restarts the count. A synchronized lock
sample on the deadline cancels even the tenth retry. On a full restart
the supervisor waits for TX done low, TX recovery and a subsequent RX
done low. RUN requires synchronized PLL lock and both done levels. PHY
reset or collateral loss preempts RX or PCS completion, even if sampled
only during the drain, loopback settle or reset pulse. A pulse already on
the pins finishes before the new full drain begins. A healthy
completion wins on the last timeout sample. RX signal permission follows
the decision through its own synchronizer.

These events take clock-OK down:

| Event | Directions |
| --- | --- |
| A PLL lock loss, a TX or RX reset done that drops unasked, or a reset that does not complete in time (each restarts the whole transceiver) | TX and RX |
| PHY_RESET | TX and RX |
| A PMA_LOOPBACK change or a full RX reset | RX |

The NIC then starts a new reset generation in those domains and disables
those directions, as for any lost MAC clock. So while no link partner is
present, RX READY drops about once a second and the NIC disables receive.
The Linux driver [checks for disabled directions](../../../../linux/frost-net10g/README.md#recovery-after-a-mac-restart)
periodically and on LINK events, so RX can resume once READY and configuration
replay allow it, even without a carrier change.

PHY registers on the X3:

| Bit | Behavior |
| --- | --- |
| PHY_CTRL.PHY_RESET | While set, the NIC sees both MAC clocks absent and no receive signal (the transceiver keeps running, with its reset controller's reset-all held). Clearing it runs the full reset sequence |
| PHY_CTRL.PMA_LOOPBACK | Near-end PMA loopback, the NIC's self-test path on this build, applied through an RX reset. The line TX still transmits |
| PHY_CTRL.TX_DISABLE | No effect: the module's transmit disable is not an FPGA pin on this card |
| PHY_STATUS.CLK_SHARED | 0 |
| PHY_STATUS.GT_RESET_DONE | The transceiver's TX and RX reset done |
| PHY_STATUS.CDR_LOCK | The transceiver's RX reset done (its own CDR lock output is reserved) |
| PHY_STATUS.MODULE_PRESENT, LOS | 1 and 0, because no module status reaches the FPGA |

### PHY registers on the VCU118

The VCU118 10G port uses QSFP1 with `RAW_LOOPBACK=0`. Bits above the listed
fields read zero.

| Bit | Behavior |
| --- | --- |
| PHY_CTRL.MAC_LOOPBACK | Stored only |
| PHY_CTRL.PHY_RESET | Requests a full GTY reset, with both MAC clock-OK signals and RX_SIGNAL_OK held low. Clearing the bit lets the reset sequence finish |
| PHY_CTRL.PMA_LOOPBACK | Selects near-end PMA loopback. A change resets the RX datapath and line TX continues |
| PHY_CTRL.TX_DISABLE | Stored only |
| PHY_STATUS.CLK_SHARED | 0 (separate TX and RX MAC clocks) |
| PHY_STATUS.GT_RESET_DONE | Both GTY TX and RX reset done signals are high |
| PHY_STATUS.CDR_LOCK | The GTY RX reset done signal (the GTY's CDR-stable output is unused) |
| PHY_STATUS.MODULE_PRESENT | 1 regardless of whether a module is present. The QSFP1 MODPRSL input is unused |
| PHY_STATUS.LOS | 0 regardless of the QSFP1 receive signal |

## Reset and clock domains

The NIC has three clock domains: the core clock and the MAC's TX and RX
clocks (one shared clock in simulation, the transceiver's two clocks on the
X3). Each MAC domain's reset comes from a handshake:

- `nic_core_reset_ctrl` runs the core drain and reset pulse and emits a
  one-cycle `o_mac_restart` pulse; `nic_mac_reset_ctrl` inside `nic_mac_cdc`
  raises a request with a generation bit per MAC domain.
- `nic_domain_reset` captures the request and the subsystem reset through
  `cdc_reset_sync` without waiting for a clock edge. It samples both levels
  on its own clock and drives the domain's reset from a register, so the MAC
  logic sees an ordinary synchronous reset. `o_isolate` rises one clock
  earlier and blocks TX transfers until the reset ends. It also comes from
  registers on that clock, so the TX FIFO and the MAC's frame buffer always
  agree on whether a beat was taken. The X3 and VCU118 constraints bound the
  TX domain's assertion paths below one TX clock, so a reset reaches its
  samplers long before the TX FIFO could deliver a stale word.
  Once its own clock has held the reset for at least `HOLD_CYCLES` (8)
  cycles, it answers with the generation it applied; an `applied_valid` bit
  distinguishes the generation's reset value from an answer. Subsystem reset
  asynchronously clears the acknowledgement's valid bit, even if the MAC
  clock is stopped, and keeps it clear until that clock has sampled the
  reset. Reusing a generation therefore requires a fresh acknowledgement
  even when clock-OK arrives before the first edge.
- After the controller drops the request, the reset stays asserted for at
  least another `HOLD_CYCLES` domain clocks, with no gap in between. A gap
  would let the core side see the domain out of reset and report it READY
  while the reset came back.

The core probes both raw MAC clocks separately with held, alternating
challenges. Each clock-OK bit in LINK requires both its synchronized pin
and measured progress. A TX-clocked probe of RX also holds a trip until
the core has seen it and revoked PAUSE. This drops RX clock-OK even if
RX recovered while the core was stopped, once the RX gap is long enough to
expire that TX-clocked watch; a shorter RX loss captured only by the
supervisor's stretched clock-OK low still requires a running core sampling
clock during that low or a subsystem reset on clock return. The registered
block-lock diagnostic still goes to the PHY supervisor independently.

After priming, two alternating replies qualify each clock. Expiry takes
128 unmatched reference edges. Choose periods so that 128 reference
periods exceed three observed periods plus four reference periods,
both crossing delays and uncertainty. At 6 ns core and 140 ns TX the
budget is 768 ns against 444 ns before paths and uncertainty. For a
silent RX stop allow five TX edges for a final echo, 128 for expiry,
one for registered down and one for timer clear. A registered core
revocation takes up to five advancing destination edges for notification
and one more TX edge for timer clear, assuming each path fits within
one destination period and each first sample can slip one edge.

A domain is READY when its current generation has been applied, it is out of
reset, and its clock is qualified. READY can precede PAUSE grant and PCS
startup completion. Until then the domain's core-side
FIFO half and the engines' MAC-facing state are held in reset, the register
block refuses an enable, and the domain's event counters rebase. A clock loss
in operation starts a new generation by itself, so nothing resumes on stale
state when the clock returns.

Losing either clock drops CARRIER and generates a LINK event if carrier was up.
The MAC status bits in LINK[5:0] can retain their last samples while a clock is
stopped. Neither a reset nor the return of clock-OK alone restores carrier.
Both domains must be READY and report a healthy link before CARRIER rises again.

From reset with both MAC clocks absent and their clock-OK levels low, as on
a board with no link clock, the core sides of both domains stay in reset with
their requests pending and neither direction becomes READY. While a MAC clock
is stopped, a subsystem reset still clears `o_applied_valid` in
`nic_domain_reset` without a clock edge (a clock loss or a software RESET
alone does not). `o_domain_rst` (a register) and `o_isolate` (the OR of its
local synchronous reset and sample registers) retain their prior values (or
uninitialized cold state) until that MAC clock returns; the first two returning
MAC edges sample the reset or request, raising `o_isolate` on the second
returning edge, and the third raises `o_domain_rst`. A word already staged
at the TX output before the stop may still be presented before isolation
takes effect. The register block works: STATUS shows both directions idle
and not READY, LINK shows neither clock and no carrier, an enable is refused
with CONFIG_ERR and DESC_ERR, and RESET completes. The engines and the DMA
front end stay idle, the interrupt rises only for an event that software
unmasks, such as that DESC_ERR, and nothing else in the SoC waits for the
NIC. Full-system simulations of applications that never use the NIC run it
this way ([tests/README.md](../../../../tests/README.md#test_run_cocotbpy)).

RESET (the CTRL bit) stops the engines, waits until the DMA front end owes no
response, pulses the core-domain reset, and starts a new generation in both
MAC domains. RESET_BUSY covers exactly that and never waits for a MAC clock,
so RESET completes even while the transceiver is in reset. The core's own
reset clears all NIC state, including the station address, PROMISC, and
PHY_CTRL, and then runs the same sequence.

Packets cross in `async_fifo`: Gray-coded pointers through `cdc_sync`,
dual-clock block RAM, and a two-entry output skid over the RAM's registered
read, so no word is presented twice or skipped. Each side resets in its own
domain and clears everything on that side, so no old word can reappear; the
two sides must be in reset together for one window with no traffic, which the
reset controller arranges. MAC event counts cross in `cdc_gray_count`, which
keeps a Gray-coded count in the source domain and accumulates 64-bit totals
in the core domain. Its rebase input, driven while the domain is not READY,
keeps a source reset from reading as a counter wrap.

The MAC's frame and packet buffers use `sdp_block_ram_dc_init` from
`hw/rtl/lib/ram`. Both ports of the TX frame buffer run on the TX clock;
both ports of each RX packet byte lane run on the RX clock. These buffers
have no initial image or reset of their contents. The MAC's full flags and
published packet descriptors qualify the use of read data. The wrappers
infer block RAM on the FPGA and use SRAM macros in the ASIC flow.

## Descriptor rings and the DMA path

Descriptors are 16 bytes, two per 32-byte line:

| Word | Contents |
| --- | --- |
| 0 | Buffer address, any byte alignment |
| 1 | Length in `[15:0]`: the buffer length for RX, the segment length for TX. TX also sets FIRST (bit 16) and LAST (bit 17) |
| 2 | Status, written by hardware: `[15:0]` received length (RX), 16 DONE, 17 TRUNC, 18 ERR, 19 ABORT |
| 3 | Reserved (ignored even if nonzero in legacy mode) |

The reset-default layout above is ABI version 1. Writing ABI_CTRL bit 0
while both directions are disabled and idle selects the extended layout:
words 0–1 are one little-endian 64-bit buffer address, word 2 holds the
length/flags, and word 3 is the hardware-written status. The descriptor is
still 16 bytes and two descriptors still share a line. A mode change clears
both ring bases/sizes/tails and restarts both descriptor caches; software
must fully reprogram the rings before enabling. A RESET returns to legacy
mode. The old reserved word is **not** an implicit address high half.

A ring has 2^SIZE entries at a 32-byte-aligned BASE in cached DDR. Every ring
and data buffer must fit entirely inside both the cached DDR window and the
port address space. Software posts descriptors below TAIL, zeroing the status
word: word 2 in the legacy layout or word 3 in the extended layout. Hardware
consumes them in order from
HEAD (one frame per descriptor on RX; one or more chained descriptors per frame
on TX, optionally preceded by a segmentation parameter descriptor) and writes
that status word when it is done. Software polls DONE in the same word; extended word 2 retains the
length and flags.

`nic_desc_fetch` runs a prefetch cursor ahead of HEAD. When the cursor is
below TAIL, it reads the line holding the cursor's descriptor into a two-line
cache. Which descriptors of that line may be used is fixed when the read is
handed to the DMA front end, never when it returns: the cursor's, and the
next one if it is in the same line and below TAIL at that moment. A
descriptor posted later is therefore always read again after its doorbell,
so descriptor stores ordered before the MMIO TAIL write are visible to that
read through the coherent DMA port. Disabling the direction or RESET drops
the cache; a BASE or SIZE write also zeroes HEAD and TAIL.

`nic_rx_engine` admits a frame only when an eligible descriptor is cached; an
empty ring holds the frame in the FIFO. It applies the filter to the first
beat: PROMISC, a group address, or the station address. A rejected frame is
consumed without a descriptor. An accepted frame goes through
`nic_byte_pack`. The packer's two-beat queue keeps the oldest beat in
a dedicated register. With one beat queued, a new beat can replace it
as it leaves. With two queued, the second moves to the head when the
first leaves. The packer rotates the head beat by the buffer address
modulo eight. It writes a completed line if at least one strobe is set.
Bytes beyond the buffer length are dropped, and the status carries TRUNC
with the full received length. A buffer of length 0 or not wholly inside
cached DDR consumes the frame and completes with DONE|ERR.

The status write is issued only after every data write of the frame has been
acknowledged, and each direction has one status write in flight at a time.
DONE becomes visible in ring order, including across status retries. After
a clean DONE, a reader that then reads the buffer sees the received data.

`nic_tx_engine` checks the descriptor length, FIRST flag and cached DDR
aperture. It reads each valid buffer in address order, with up to four lines
in flight or in the reorder buffer. `nic_byte_unpack` turns the lines into
beats. On a successful read the engine issues status once the last beat
enters the merge stage. DONE tells software it can reuse the buffer.
An invalid descriptor received with no frame open completes with
DONE|ERR and sends nothing.

**Segments and abandoned frames.** A frame may span several descriptors (FIRST on the first,
LAST on the last). The first takes at most 9216 bytes unless a parameter descriptor precedes
it; every later segment takes the full 16-bit length, up to 65535 bytes, and the frame total
is bounded by the MAC's maximum frame (an oversize frame is dropped and counted) or by the
segmentation stage. ABI_CTRL bit 6 reads one when the hardware has these limits and the abort below; the
Linux driver then stops splitting segments at 9216 bytes. If a descriptor inside an open
frame is rejected (length 0 or out of range, buffer outside DDR, duplicate FIRST), the engine
honors any outstanding FIFO offer and discards the remaining buffered bytes. If the FIFO
then holds an unfinished frame, the engine sends a separate one-byte final beat with the
abort flag (`tuser` at the MAC). The MAC drops that frame and counts it in TX_MAC_DROP.
The rejected descriptor completes with DONE|ERR|ABORT (counted in TX_ABORTED).
The segments before it keep their clean DONE; the remaining segments of the frame arrive with
no frame open and complete with DONE|ERR.

**TX stream handshake.** The MAC wrapper accepts a beat on a core clock edge with both
VALID and READY high. After an edge with VALID high and READY low, the engine holds
VALID, all 64 data bits, the last/byte-count code, checksum request and abort flag
unchanged through the accepting edge. This includes stalled first, middle, final,
and abort beats. Descriptor rejection, data read errors and the software reset
drain preserve an outstanding offer. Core reset or loss of TX-domain readiness
cancels the offer.

The TX FIFO stores 68 bits per beat: data and the four-bit beat code. A 32-entry
side FIFO holds one checksum request per frame. A first beat is accepted only
when both FIFOs have room, and leaves only with its checksum entry. Ordinary
non-final beats contain eight bytes (code `0111`); final codes are `1000` through
`1111`. The reserved code `0000` carries an abort and decodes as a one-byte final
beat with the abort flag set. The checksum request is consumed at frame start.

Packet data requests carry AxCACHE `0011`. Descriptor and status requests
carry `1111`. The coherent home steers packet data misses to way 0. A new
hit pinning way 0 in the same set lets a retry use normal replacement.
Descriptor and status misses may use any unpinned way. All requests
probe private caches and can hit in any L2 way.

`nic_dma_front` puts both engines on the one DMA port. It owes one response
for every request it accepts from an engine. Each empty request slot
samples its engine's fields. Only acceptance makes that sample valid.
It stays in the slot until issue or withdrawal. Free entries likewise
sample the selected line and direction. Only an allocated entry can
block a later request to that line.

- It has eight entries, and the port id is the entry index, so every
  accepted request has a place for its response. Each engine may hold at most
  six, so the other always finds one.
- It presents a request only while no entry of the other kind (a read
  against a write, or a write against a read) holds its line. The AXI4
  master carries reads and writes on separate channels, which AXI does not
  order against each other, so a read and a write of one line keep the order
  in which the front end issued them. Once a request has been held this
  way for `HOLD_LIMIT` (64) cycles in all, the other engine hands over no
  new requests until it has gone, so a stream of requests to its line
  cannot hold it forever.
- It presents RX before TX, but a TX request that has watched
  `STARVATION_LIMIT` (8) RX grants goes first.
- After a refusal, an eligible peer normally gets the next turn. Each
  group of eight grants to that peer while both engines are eligible
  gives the priority request a run of consecutive offers. The first run
  suppresses seven handoffs. If all those offers are refused, the next
  run grows by half, rounded up. The runs suppress 7, 11, 17, 26, 39, 59
  and then 64 handoffs. Only a priority grant, an uncontested grant,
  stop or reset clears this history. `HOLD_LIMIT` also caps retry growth
  and must be at least 8 so the first run can grow with the default
  `STARVATION_LIMIT`.
- With these defaults, the bound requires the port to accept whatever
  request is offered on at least one cycle in every `G` consecutive
  cycles, `1 <= G <= 64`. A request that stays eligible
  (buffered, free entry, no same-line veto, no stop or reset) fires
  within `57G` cycles of having priority. At most seven groups of eight
  peer grants precede a run that covers the next ready opportunity.
  From first eligibility, TX may wait for eight RX grants to gain
  priority, giving a bound of `65G` cycles. RX may wait for one grant
  to an already aged TX, giving a bound of `58G` cycles.
- If the priority line stays locked, its peer has no service bound.
  The peer still gets turns, but every ready cycle can coincide with
  an offer of the locked line. With ready every second or fourth cycle,
  the peer received zero or one grant in 2,000 cycles. With the port
  accepting unlocked requests every cycle, the peer received about
  8–12 grants per 100 cycles once retries reached the cap. Under the
  same lock, fixing each run at seven suppressed handoffs allowed
  24–27 grants per 100 cycles.
- It refuses an address outside cached DDR with an error response instead of
  a port request.
- During the RESET drain it answers its registered requests with error
  responses instead of issuing them, and waits for the fired ones.
- It relies on the port answering only ids it was given; simulation asserts
  this rather than the hardware filtering responses.

### DMA error responses

Outside the RESET drain, SLVERR and DECERR set IRQ_STATUS.DESC_ERR and
increment RX_DESC_ERR or TX_DESC_ERR (`ethtool -S` names `rx_desc_err` and
`tx_desc_err`). Each failed descriptor fetch or status write counts once
per attempt. Buffer errors count once per descriptor, on the first failed
data response. A failed buffer read followed by a failed status write thus
counts twice, even before the status retry succeeds. A malformed descriptor
that completes with ERR and no ABORT also counts once. ABORT completions
have separate counters.

- **Descriptor read.** The engine discards the response data and keeps the
  prefetch cursor at the first descriptor of the failed request. It retries
  while enabled, sampling eligibility again on each request. Software need
  not repost the slot. A disable invalidates the cache as usual.
- **Status write.** HEAD advances when the engine takes a descriptor. It
  may already point past the next descriptor when the write fails.
  Retrying leaves HEAD unchanged. The engine repeats only the saved write with
  its original flags, byte strobes and any RX checksum. It never repeats
  the frame transfer. Later status writes wait until this one succeeds,
  including at ring wrap. Only success generates a completion and counts
  toward the moderated RX or TX interrupt. Software reclaims slots by DONE.
  This assumes a rejected status write leaves the descriptor unchanged.
  If a memory target published DONE and then reported failure, a retry
  could overwrite a slot that software had already reused.
- **TX buffer read.** Failed data never enters the reorder buffer. TX stops
  issuing reads for the descriptor, drains outstanding reads and completes
  with DONE|ERR. It discards unsent data and closes any partial FIFO frame
  with the abort beat described above, so the MAC drops that frame. The
  descriptor's ABORT bit stays clear for a read error. Already transmitted
  segments of a segmented frame cannot be recalled.
- **RX buffer write.** RX waits for outstanding writes and reports DONE|ERR
  with SUM_VALID clear. Software must discard the buffer.

A status retry keeps the direction busy even if software clears its enable.
If a ring access keeps failing, CTRL.RESET stops retries, drains accepted
requests and clears the rings, interrupts and counters. Read diagnostics
before resetting and reprogram the rings afterward. Withdrawals during the
drain produce neither retries nor error events.

### MAC reset during a frame

A MAC-domain reset outside a NIC RESET (a lost clock or a transceiver reset)
abandons the frame in progress; the engines see it as the `i_abort` level.
RX writes no more bytes and completes the descriptor with DONE|ERR|ABORT once
its outstanding writes are acknowledged; a frame whose last beat has already
arrived completes normally, since it needs nothing more from the MAC.

If the TX domain loses READY while the engine is still feeding the merge
stage, the engine stops sending beats, drains outstanding reads and reports
DONE|ERR|ABORT. After the last transfer into the merge stage, losing domain
readiness can discard a stalled final MAC beat while the pending status
still reports a clean DONE. Both directions resume at a frame boundary when
the reset ends. The RESET drain (`i_stop`) abandons the frame without a
completion. The reset controller waits for DMA responses, then core reset
cancels any remaining stalled TX offer.

## Buffer chaining and integrity offload

These are the NIC's hardware offloads for Linux (`ethtool -k`: `tx-scatter-gather`,
`tx-checksum-ip-generic`, `rx-checksumming`, `tcp-segmentation-offload`).

**Transmit buffer chaining.** A frame is a chain of descriptors, the first with FIRST and the
last with LAST, each pointing at a byte range of any alignment. `nic_byte_unpack` turns each
range into beats and `nic_tx_beat_merge` joins the segments so a beat carries 8 bytes
across a segment boundary. Each descriptor gets its own status write.

**Transmit frame check / checksum.** The first descriptor's length word carries a request in the bits
above LAST: `[24:18]` is the checksum start / 2 and `[31:25]` is the offset / 2 (zero offset
means no request). This is Linux `CHECKSUM_PARTIAL`: the MAC sums the frame from start to
its end and stores the result at start + offset, where the field holds the pseudo-header sum
and is part of the sum (an all-zero result is stored as `0xFFFF`). The MAC's transmit
frame RAMs hold the whole frame before sending (store and forward), so the sum is written
ahead of the first byte on the wire, the frame CRC covers it, and nothing needs
the frame's length in advance. A request is ignored when the start or offset is odd or the
field lies beyond the frame.

**Hardware frame segmentation.** A parameter descriptor ahead of a frame's chain makes the frame
a segmented frame. The parameter descriptor has length 0, neither FIRST nor LAST, and bit 18 (PARAM) set; it
carries no buffer. Word 0 `[13:0]` is the max segment size and `[31:16]` the payload length (the frame
minus its headers, at most 65535). Its length word holds, above bit 18, `[25:19]` the L4
offset / 2, `[29:26]` the transport header length / 4, `[30]` set for IPv6 and `[31]` set when a
VLAN tag precedes the IP header (in the extended layout these are word 2 and word 0 is the
low half of the address field). The parameter descriptor completes like any descriptor, with DONE and no
error. The next FIRST consumes the parameters even if the engine rejects that
descriptor. If TX loses READY between PARAM and FIRST, HEAD already points
past PARAM, so the engine retains the parameters for that FIRST when software
re-enables TX. A later frame needs its own PARAM to request segmentation.

`nic_tx_segment` cuts that frame, which arrives as one stream of headers then payload, into
segments of at most MSS payload bytes. Each gets a copy of the headers with Linux's
per-segment changes: IPv4 total length, identification (+1 a segment) and header checksum,
or IPv6 payload length; the TCP sequence number (plus the payload sent so far), FIN and PSH
only on the last segment, CWR only on the first, and the checksum field set to the
pseudo-header sum plus the segment's TCP length. The software must write that field as
the pseudo-header sum without the length. The MAC's checksum
insertion, requested for every segment, then completes the TCP checksum over the segment.

Eight byte banks store the header. Capturing one beat writes all eight
banks at the same row. A patch uses the byte offset and data prepared
on the preceding step to write one bank. The initial field reads and
transmission share the read port in each bank. Two registers hold the byte
that gives the IPv4 version and header length at each possible offset,
14 without a VLAN tag and 18 with one.

The stage requires nonzero MSS and declared payload, at most 160 bytes of headers
and at least 20 bytes of TCP header. The IP header begins at byte 14, or 18 with
VLAN. For IPv4 the version must be 4 and the L4 offset must match the end of the
header given by IHL (20 to 60 bytes in four-byte steps). For IPv6 the L4 offset
must allow at least 40 bytes for the IP header. Software must supply the correct
VLAN and IP type, TCP header length and any IPv6 extension header lengths.

The stage drops frames that fail these checks or end before the declared headers.
If the payload differs from the declared length, the stage pads it with zeros or discards the excess.
Either raises DESC_ERR. A clean DONE releases the descriptor's buffer and
can precede transmission of the last segment. The segments leave in order.

**Receive integrity assist / checksum.** With ABI_CTRL bit 2 set, each RX
status write carries descriptor words 2 and 3 together, including the
ones-complement sum from byte offset 14 to the end of the frame. It sets
status bit 20 (`SUM_VALID`) for a frame of at least 14 bytes without an
error, bad descriptor, abort or truncation. A 14-byte frame has a valid sum
of zero. For Linux `CHECKSUM_COMPLETE` the kernel adds the pseudo-header
and checks for zero, so it works for
IPv4, IPv6 and any L4 protocol, VLAN tags and short-frame padding included. The checksum is
the bytes in the order they sit in memory, so a little-endian CPU reads the kernel's folded
sum: in word 3 `[15:0]` in the legacy layout, in word 2 `[31:16]` (the buffer length stays in
`[15:0]`) in the extended layout. With bit 2 clear, RX writes only the status word for the active
layout, word 2 in legacy mode or word 3 in extended mode.

## Registers

`nic_csr` implements the map in `nic_pkg.sv`, which `sw/lib/include/nic.h`
mirrors. Offsets are bytes within the 4 KiB window, and registers are 32
bits:

| Offset | Register | Contents |
| --- | --- | --- |
| `0x000` | ID | `0x4E49_4301`: "NIC", ABI version 1 |
| `0x004` | CTRL | 0 RX_EN, 1 TX_EN, 2 PROMISC, 8 RESET (reads back as RESET_BUSY) |
| `0x008` | STATUS | 0 RX_IDLE, 1 TX_IDLE, 2 RESET_BUSY, 3 RX_FIFO_EMPTY, 4 RX_READY, 5 TX_READY, 6 RX_CONFIG_ERR, 7 TX_CONFIG_ERR |
| `0x00C`, `0x010` | MAC_LO, MAC_HI | Station address: bytes 0 to 3 in MAC_LO (byte 0 in `[7:0]`), bytes 4 and 5 in MAC_HI `[15:0]` |
| `0x014` | RX_FIFO_LIMIT | RX ingress FIFO cap in 8-byte words. The writer stops two words below the cap. Resets to 512 (or the built depth, if smaller). A write is clamped to 8 through the built depth and a CSR read confirms the clamped programmed value immediately. The FIFO applies the cap one RX clock edge after mailbox delivery. Writable only while RX is disabled and idle, like RX_SIZE. A busy mailbox defers delivery of the latest configuration to the MAC, and an RX enable is refused until the crossings complete |
| `0x018` | RX_FIFO_DEPTH | Read-only: the built depth of the RX ingress FIFO in words (8192 in the SoC) |
| `0x01C` | PAUSE_CTRL | 0 honour received PAUSE frames (the transmitter stops for the pause time), 1 send pause and release frames from the RX FIFO occupancy. Writable only while RX is disabled and idle, like RX_FIFO_LIMIT (the same mailbox carries them); reset 0. ABI_CTRL bit 5 reads one when the register exists |
| `0x020`–`0x02C` | RX_BASE, RX_SIZE, RX_TAIL, RX_HEAD | RX ring: base address, log2 of the entry count, producer index, consumer index (read-only) |
| `0x030`–`0x03C` | TX_BASE, TX_SIZE, TX_TAIL, TX_HEAD | TX ring, same layout |
| `0x040`–`0x058` | IRQ_STATUS, IRQ_MASK, RX_COALESCE, TX_COALESCE, TICK, IRQ_MASK_SET, IRQ_MASK_CLR | See [Interrupts](#interrupts) |
| `0x060` | LINK | 0 RX_LOCKED, 1 RX_HIGH_BER, 2 RX_LOCAL_FAULT, 3 RX_REMOTE_FAULT, 4 TX_LINK_READY, 5 RX_SIGNAL_OK, 6 TX_CLK_OK, 7 RX_CLK_OK, 8 CARRIER (both clocks OK, both domains READY, RX locked with no high BER or fault, and TX link ready) |
| `0x064` | PHY_CTRL | 0 MAC_LOOPBACK, 1 PHY_RESET, 2 PMA_LOOPBACK, 3 TX_DISABLE |
| `0x068` | PHY_STATUS | 0 CLK_SHARED, 1 GT_RESET_DONE, 2 CDR_LOCK, 3 MODULE_PRESENT, 4 LOS |
| `0x06C` | ABI_CTRL | R: bit 0 extended mode, bit 1 extended mode supported, bit 2 RX checksum enabled, bit 3 checksum offload supported, bit 4 packet segmentation supported, bit 5 pause supported, bit 6 long TX segments with descriptor chaining and frame abort supported; W: bits 0 and 2 change only while both directions are disabled and idle (bit 0 also clears the rings) |
| `0x070`, `0x078` | RX_BASE64, TX_BASE64 | Aligned 64-bit ring bases; accept only one complete eight-byte store in extended mode while disabled and idle. Partial writes, unaligned values (nonzero bits `[4:0]`), and values with any bit set at or above `ADDR_WIDTH` are ignored as a whole |
| `0x130`, `0x134`, `0x138` | PAUSE_HIGH_WATER, PAUSE_LOW_WATER, PAUSE_INTERVAL | Flow control high and low water thresholds in RX FIFO words (0 selects default relative to RX_FIFO_LIMIT) and pause duration. Same write rule as PAUSE_CTRL |
| `0x080`–`0x127` | Counters | 64-bit counters in `nic_pkg` order: RX frames, bytes, filtered, truncated, descriptor errors, and aborts; TX descriptor completions (`tx_frames`), bytes, descriptor errors, and aborts; the MAC's RX overflow, bad frame, bad FCS, and PCS bad block, and TX drop and PCS bad block; GMII preamble discards and `rx_er` bursts (zero on 10GBASE-R); then PAUSE frames received, PAUSE frames counted at the stage before the transmit MAC, and TX MAC clock cycles spent paused |
| `0x140`–`0x1B7` | Receive diagnostics | Counters 21 through 35, in the order below |

| Index | Offset | `ethtool -S` name | Meaning |
| --- | --- | --- | --- |
| 16 | `0x100` | `rx_gmii_preamble_drop` | Frames rejected while seeking the SFD, counted once on entering WAIT_END |
| 17 | `0x108` | `rx_gmii_rx_er` | RX_ER bursts with RX_DV high while in DATA, after accepting the SFD |
| 18 | `0x110` | `rx_pause_frames` | Received PAUSE frames |
| 19 | `0x118` | `tx_pause_frames` | PAUSE requests, refreshes and releases, counted when the last beat enters the stage in front of the transmit MAC. A TX reset can discard a counted frame before the MAC accepts it |
| 20 | `0x120` | `tx_paused_cycles` | TX MAC clock cycles spent paused |
| 21 | `0x140` | `rx_gmii_er_preamble` | RX_ER bursts with RX_DV high while seeking the SFD in IDLE or PREAMBLE |
| 22 | `0x148` | `rx_gmii_er_carrier_ext` | RX_ER bursts with RX_DV low, including carrier extension and false carrier |
| 23 | `0x150` | `rx_gmii_short_ifg` | RX_DV rising edges after fewer than 12 idle byte times since its preceding fall; includes gaps shortened legitimately by the receive path |
| 24 | `0x158` | `rx_gmii_preamble_er_accepted` | Delimiters accepted after tolerating one errored 0x55 preamble byte; zero in production strict mode |
| 25 | `0x160` | `rx_mac_overflow_no_desc` | MAC overflows while the synchronized RX descriptor-starved indication is high |
| 26 | `0x168` | `pcs_sync_loss` | Falling edges of PCS status bit 1 |
| 27 | `0x170` | `pcs_rudi_c` | Rising edges of PCS status bit 2 |
| 28 | `0x178` | `pcs_rudi_invalid` | Rising edges of PCS status bit 4 |
| 29 | `0x180` | `pcs_rxdisperr` | RX clock cycles with PCS status bit 5 high |
| 30 | `0x188` | `pcs_rxnotintable` | RX clock cycles with PCS status bit 6 high |
| 31 | `0x190` | `phy_rx_err_last` | Most recent receive-error sample from PHY management |
| 32 | `0x198` | `phy_rx_err_sum` | Sum of receive-error samples |
| 33 | `0x1A0` | `phy_fcs_last` | Reserved, reads zero; DP83867 exposes no FCS error count |
| 34 | `0x1A8` | `phy_fcs_sum` | Reserved, reads zero; DP83867 exposes no FCS error count |
| 35 | `0x1B0` | `phy_polls` | Completed PHY management samples accepted by the NIC |

Counters 17 and 21 do not count RX_ER bursts while WAIT_END discards the rest of a
frame rejected before its SFD. Counter 22 still counts RX_ER bursts with RX_DV low,
including carrier extension and false carrier. A burst means a rising edge of the
qualified RX_ER condition, sampled on enabled GMII byte cycles. These diagnostics
describe received symbols; a short observed gap alone does not prove a sender fault.

Counters are unsigned 64-bit values and wrap modulo 2^64. Reads do not clear them.
MAC events cross as eight-bit Gray counts; fewer than 256 events must occur
between core samples. A stopped core can lose complete wraps of those transport
counts. This bound is separate from the acknowledged PHY sample transfer below.
Core reset and CTRL.RESET clear the totals and last-sample registers. Absent registers
read zero, so software can read the extended range on hardware that does not implement it.
GMII receive and 1G PCS status-vector counters are built with the GMII MAC.
PHY sample capture and counters are selected by `nic_engine.ENABLE_PHY_DIAG`.
The VCU118 RJ-45 engine enables that option. The 10G ports read zero at all
these diagnostic offsets. Counter 25 tracks descriptor-starved overflow on
both ports. Its qualification is delayed by a core register and two RX
synchronizer stages, so it describes the observed starvation interval.

The PHY management payload is `{toggle, FCS[15:0], RECR[15:0]}`. The source holds
all fields until the NIC returns the toggle as an acknowledgement. The NIC synchronizes
the toggle, captures the payload, and accumulates it on the following core clock.
Source reset preserves the published payload and toggle and discards unfinished reads.
Destination reset acknowledges observed transfers while discarding their data; a transfer
first observed after reset is counted once. A stopped destination delays subsequent polls.
The payload route must settle before the synchronized toggle permits capture.

DP83867 management polls RECR (`0x0015`) and clears it with a dummy write after
an acknowledged read. RECR saturates at 65535. Errors arriving between the read
and clear, or while saturated, can be lost; `phy_rx_err_sum` is a sum of sampled
intervals. An unanswered read preserves the last sample and does not increment
`phy_polls`. The DP83867 exposes no FCS error count: `phy_fcs_last` and
`phy_fcs_sum` retain their names and indices as reserved slots and read zero.
Use the MAC's `rx_mac_bad_fcs` (counter 12, `0x0E0`) for received FCS errors.
The 33-bit management bus keeps its layout and drives its FCS field to zero;
`0x0139` is the SecureOn password low word and is not polled. See the
[DP83867IS register map](https://www.ti.com/lit/ds/symlink/dp83867is.pdf).

Each successful TX status write response increments `tx_frames` and adds the
descriptor's declared length to `tx_bytes`, even for DONE|ERR and DONE|ERR|ABORT.
PARAM contributes one completion and zero bytes. A failed status write
contributes neither. `tx_aborted` counts successful status responses with
ABORT. While running, `tx_desc_err` counts failed ring accesses, the first
failed buffer response per descriptor, and malformed descriptors whose
status write succeeds.
A scatter-gather frame uses several descriptors, and a segmented frame
can produce several wire frames from one descriptor chain. These counters therefore differ from
the Linux driver's packet counters. The GMII preamble counter counts a first byte other than
`0x55` or a clean SFD, a later preamble byte other than `0x55` or a clean SFD,
or `rx_er` in the preamble. With `RX_PREAMBLE_ER_TOLERANT=1`, one errored
`0x55` is accepted before a clean SFD; a second error or an errored SFD discards
the frame. Clean shortened preambles, including an SFD as the first byte, are
accepted in either mode. The production instances use strict mode (the parameter
default, zero). The error counter counts each burst of consecutive `rx_er` symbols
after the SFD. Recognizing a delimiter after a tolerated error increments
`rx_gmii_preamble_er_accepted` even if a later frame error prevents delivery.

**RX ingress FIFO and its limit.** Received frames cross to the SoC clock through an
asynchronous FIFO of 68-bit words (up to 8 frame bytes each) that the SoC builds 8192 words
deep (about 64 KiB, 16 BRAM36 per NIC). The receive MAC stores whole frames in its own buffer
(4096 words) and presents them to the FIFO; when the FIFO is full the MAC holds them, and a
frame that fits in neither is dropped and counted in the MAC overflow counter. RX_FIFO_LIMIT
makes the write side report full when occupancy reaches the limit (less the FIFO's two-entry
margin), so the limit selects several effective depths; 512 is the original FIFO. The
limit crosses to the RX clock through a request/acknowledge mailbox (`cdc_mailbox`) that takes the
same two resets as the FIFO: the new value reaches the RX domain as one word, never as a mix
of old and new bits, and the register block refuses an RX enable until the acknowledge returns
(a second write meanwhile is sent after it). Gating the write on RX being disabled and idle also keeps the
cap from moving while the engine drains the FIFO. RX idle does not require an empty
FIFO. The MAC can still present frames. Lowering the cap preserves queued words and
blocks new writes until the synchronized occupancy drops below the new cap less two.
A software RESET returns the limit to 512 on both
sides together. An RX-only restart retains the core registers and replays the FIFO and pause
configuration after READY returns; RX enable waits for that replay.

The station address crosses to each MAC domain through a held-payload mailbox.
The TX mailbox also carries PAUSE_INTERVAL. An accepted value stays stable until
acknowledgement; if the source changes during that transfer, the latest value is
sent after it completes. A domain restart resets both halves of its mailbox.
The core always sends the surviving TX configuration after TX restarts, even
when it equals the defaults. PAUSE generation waits for TX to capture that
message, including when RX demand stayed high throughout the restart.

**802.3x flow control.** Both ports (10GBASE-R and GMII/SGMII) share the logic:
`nic_pause_rx_wire` observes decoded XGMII, `nic_pause_rx` filters the receive MAC's host-facing
stream before the ingress FIFO, and `nic_pause_tx` sits between the TX FIFO and transmit MAC.

- *Receive.* The wire observer validates preamble, length, control symbols and FCS, then counts
  a frame to 01-80-C2-00-00-01 or the station address with EtherType 0x8808 and opcode 0x0001.
  It progresses while the ingress FIFO is full or ordinary MAC packet storage overflows. The
  station in effect immediately before the RX edge that commits the validated
  frame determines the match. An address update captured on that edge applies
  to later frames. The RX MAC saves the PAUSE header match and final decision
  with each stored frame. The host filter holds a matching first beat until
  the second arrives and consumes PAUSE even when disabled. Other frames pass
  unchanged. A station write while a frame is queued cannot change its decision. With
  PAUSE_CTRL bit 0 set, a received nonzero pause_time holds new FIFO frames as soon as
  the event reaches TX. The timer counts from the end of the frame in flight, or immediately
  on an idle link (IEEE 802.3 Annex 31B, Figure 31B–2). Each quantum is 64 enabled GMII
  bytes at any speed or eight enabled XGMII words. A partial final word belongs to the
  frame. Gearbox gaps consume no time. A new interval replaces the previous one and
  PAUSE(0) releases even during a transmission. Counter 20 includes TX clocks spent
  waiting for that transmission to finish.

  The MAC can store two data frames. Only a transmission already committed to the wire
  when the hold takes effect may finish. The MAC checks the hold before each new
  data start, including buffered frames and frames still arriving from the FIFO.
  Locally generated PAUSE requests, refreshes and releases can pass both
  held data frames. With both banks occupied, a reserved eight-word slot
  in the TX RAM carries the tagged control frame. The MAC warns the FIFO
  stage against prefetching another data packet when neither bank can
  drain, including during the interframe gap. A packet already being
  collected can finish before a local PAUSE enters the MAC.
  The receive FCS to last-start tests use 64 byte times at 10/100 Mb/s, 128 at
  1 Gb/s and 3840 at 10 Gb/s at the GMII and XGMII boundaries. The 10/100 test
  uses the tighter exposed-MII limit (72 byte times at the MDI). Verifying the
  MDI limits also requires the PHY delays in both directions.

  The interval is published with the completed frame's event and
  held until the next event. A mailbox transfers the interval to TX while holding its payload
  until acknowledgement. While that transfer is busy, the newest pending interval replaces
  earlier pending intervals. Restart, loss of READY or TX's RX-clock trip
  closes both users. A stopped peer can extend this blackout indefinitely.
  RX still counts and tags PAUSE frames. Only a frame authorized continuously
  from its start can supply a new interval.

  With both domains ready, the core waits for 12 fresh probe completions
  per domain, refills the applied-command synchronizers and waits for
  quiet (10), clear (11), release (10) and arm (00) at both ends. Only
  the synchronized clear bit resets each half of the mailbox. The core
  grants use separately after both arms. A second interruption restarts
  the whole exchange. TX drains canceled events while quiet and retains
  a new event arriving ahead of grant until the level synchronizer refills.
  Inhibition clears the timer even without word ticks or MAC service.
  A selected frame can finish under backpressure, followed by at most
  one zero-quanta release for an outstanding advertisement. A true TX
  reset discards the output and requires station and interval replay.
- *Transmit.* PAUSE_CTRL bit 1 takes effect in the RX occupancy comparison
  together with the effective thresholds from the same mailbox message. When
  enabled, reaching PAUSE_HIGH_WATER requests a PAUSE between data frames.
  Each request or refresh samples the TX station address and PAUSE_INTERVAL
  together when the generator starts the frame, before offering its first beat.
  The DA is 01-80-C2-00-00-01 and the SA is that entire station address, even
  across a live update. At or below PAUSE_LOW_WATER, or on disable after a
  request, one release follows with its own station snapshot and pause_time 0.
  After each generated control frame, a waiting data frame gets the next
  admission turn ahead of another request or release. Received PAUSE takes
  precedence and cancels that turn. The MAC still controls prefetch.
- *Thresholds.* A register value of zero selects RX_FIFO_LIMIT minus its
  quarter rounded down for high-water and that quarter for low-water.
  High-water is capped at RX_FIFO_LIMIT minus four words. A low-water
  threshold at or above the effective high-water threshold becomes half
  of that high-water threshold, rounded down. With a limit of 8 and both
  registers at zero, the effective thresholds are 4 and 2.
- *Refresh timing.* While demand remains high, staging the last beat of a
  request or refresh starts a timer for half its advertised interval. For
  N quanta the next request becomes due after 32N MAC byte times. It still
  waits for a data frame boundary, MAC admission and transmission. Coverage
  requires at most 64N byte times between successive PAUSE FCS ends. Even on
  an idle transmitter one quantum is too short (88 byte times between minimum
  PAUSE frames). Two quanta suffice with no competing traffic or stalls.
- *Continuous coverage under load.* With frames up to 9,216 bytes before FCS,
  use at least **880 quanta on GMII** at any speed or **1,024 on 10GBASE-R**.
  These conservative minima assume a working link and no starvation of the
  FIFO during a data frame. When a refresh comes due, two frames can occupy
  the MAC banks and a third can have its first beat staged. After the first
  bank drains, filling the third frame overlaps sending the second. Budget
  two 9,216-byte transmissions plus the slower of another transmission and a
  full bank fill (9,216 byte times on GMII, at most 13,824 at 10G with two
  FIFO reads per three clocks). Allow 512 more byte times for preambles,
  FCS, gaps, word alignment, pipeline delays and the refresh itself. This fits
  the remaining 32N byte times. Smaller intervals still go out as programmed
  but may expire under load. An unbounded wait for a data frame's tail can
  exhaust any interval.
- *Headroom.* The FIFO occupancy counts RAM words, and the writer stops two words below
  RX_FIFO_LIMIT. The receive MAC's 4096-word store-and-forward buffer absorbs frames while the
  FIFO is full. At a 1500-byte MTU, allow two
  data frames in the MAC (2 × 1538 bytes with preamble and gap) and a third
  already staged. Budget the slower of filling and transmitting the third
  frame (1538 byte times on GMII or up to 2304 at 10G), plus 512 byte times
  for the control frame, pipeline delays and alignment. A received PAUSE
  adds no wait for its timer. This assumes a working link and continuous
  FIFO service once a packet starts. Add a 2 µs PHY and cable round trip
  (2500 bytes at 10G or 250 at 1G), one 1538-byte peer frame and an assumed
  peer response of 3840 byte times. Rounding up gives about 14 KB (1750
  words) at 10G and 11 KB (1375 words) at 1G. Above the default high-water
  threshold, the FIFO takes 126 more words at a limit of 512 or 2046 at 8192.
  With the MAC buffer, headroom at the default limit is 4222 words, over
  twice the 10G estimate. Raise PAUSE_HIGH_WATER toward the limit
  for more buffering; do not set it so low that
  the link pauses at idle.

Use 32-bit loads for individual registers. Byte and halfword stores
select which bytes to update or act on. A byte store of 1 to CTRL + 1
sets RESET. Writes to RX_FIFO_LIMIT, PAUSE_HIGH_WATER and PAUSE_LOW_WATER
require a strobe in a byte that contains implemented bits. The FIFO depth
sets the width of those fields, and their range checks use the merged value.
A 64-bit store writes only the upper register of its dword.
A 64-bit load returns an
aligned register pair; read each counter
whole with one 64-bit load. The two extended ring-base registers are the
exception: `axil_reg_bridge` admits only one aligned, full-strobe `sd`, passed
unmodified to the register file. Partial writes to these dwords have no
effect and return OKAY. The AXI4-Lite slave buffers AW and W independently
and holds each B or R response until accepted. The 32-bit base registers read
the low 32 bits of the active base in extended mode. Writes to them do not
change the extended base.

- An enable is accepted only while the direction is READY and its ring is
  valid: SIZE in 2..16 and the whole ring inside cached DDR. Legacy 32-bit
  `RX_BASE` and `TX_BASE` ignore the low five bits of a write so they are
  always 32-byte aligned; extended `RX_BASE64` and `TX_BASE64` ignore the
  entire write if any bit in `[4:0]` or at or above `ADDR_WIDTH` is set. A refused enable
  sets the direction's CONFIG_ERR and raises DESC_ERR.
- Clearing an enable stops descriptor fetches and admissions. RX finishes
  the admitted frame. TX finishes the admitted descriptor and retains any
  incomplete chain for the next enable at the same HEAD.
- IDLE waits for the direction's DMA operations to finish. TX_IDLE also
  waits for complete frames to drain through the merge and segmentation
  stages and for the MAC interface to accept any offered beat. An unused
  PARAM or a chain awaiting another descriptor can be idle without a LAST.
- BASE and SIZE are writable only while the direction is disabled and idle.
  Writing either starts a new ring generation. TAIL and HEAD return to 0 and
  the descriptor cache is dropped. A TX ring restart discards any unused
  PARAM and buffered bytes of an incomplete chain. TX closes any unfinished
  FIFO frame with an abort beat before admitting another descriptor. This
  can make TX busy again, so check TX_IDLE before each TX BASE or SIZE write.
- A CTRL write with RESET set requests the reset, and nothing else in that
  write takes effect.
- RESET is the unconditional abort-and-drain described under
  [Reset and clock domains](#reset-and-clock-domains). It reads back as
  RESET_BUSY, and configuration writes are ignored until it completes. It
  returns every ring register, enable, and counter, and the interrupt block,
  to their defaults; the station address, PROMISC, and PHY_CTRL survive.
- A direction whose MAC domain loses READY is disabled. Its ring registers
  and HEAD are kept.

## Interrupts

`nic_irq` implements the interrupt rules the driver relies on.

- IRQ_STATUS (`0x040`) is sticky and write-1-to-clear; a set wins over a
  clear in the same cycle.
- IRQ_MASK (`0x044`) gates the level interrupt line. IRQ_MASK_SET (`0x054`)
  and IRQ_MASK_CLR (`0x058`) change it atomically, so two contexts never
  read-modify-write it. Masking loses nothing: counting, timing, and latching
  continue while masked.

| Bit | Name | Raised by |
| --- | --- | --- |
| 0 | RX | Moderated RX completions |
| 1 | TX | Moderated TX completions |
| 2 | RX_DROP | A received frame filtered out, completed with ERR or ABORT, or lost to MAC overflow |
| 3 | LINK | A change of LINK's CARRIER |
| 4 | DESC_ERR | A [DMA error](#dma-error-responses), a malformed descriptor, an ABORT completion, a TX segmentation error, or a refused enable |

RX_DROP, LINK, and DESC_ERR are plain event latches. RX and TX are moderated
notifications, not "descriptors are waiting". For each direction:

- Acknowledging the bit (writing 1 to it in IRQ_STATUS, even when it reads 0)
  starts a new interval: it clears the notification, the completion count,
  and the timer.
- Every completion (one per successful DONE write response) in an interval counts,
  saturating. The first one snapshots RX_COALESCE or TX_COALESCE (`0x048` / `0x04C`:
  `[15:0]` delay in ticks, `[23:16]` max count) and TICK (`0x050`: core cycles
  per tick, 0 counting as 1; it resets to `CLK_FREQ_HZ / 1_000_000`, about
  one microsecond), and starts the deadline, which later completions do not
  restart.
- The bit is raised when the count reaches max (max 0 disables this) or the
  deadline passes. Delay 0 raises on the first completion whatever max says.
- A raise stops the timer. Completions while the bit is set belong to the
  same interval; a completion in the cycle of the acknowledgement belongs to
  the new one. Configuration changes apply from the next interval.

The driver's rule, which makes this lossless: acknowledge before scanning the
rings (flushing the acknowledgement with a register read), never after the
final scan.

## Verification

| Cocotb target | Coverage |
| --- | --- |
| `async_fifo`, `cdc_gray_count` | Clock crossings, ordering, reset, and event counts |
| `nic_irq`, `nic_reset` | Interrupt moderation, reset and drain, absent or lost clocks, and isolation that leads the registered domain reset by one clock and moves only on clock edges |
| `nic_mac_cdc` | Fresh reset acknowledgement on TX and RX clock return around the core sample of clock-OK, FIFO flushing, event totals, silent RX expiry with core parked, interrupted PAUSE recovery, tagged traffic after reset, and link fault switches that never read as healthy |
| `nic_dma_front` | Tagged responses, aperture errors, drain, same-line ordering and lock bypass. Checks that either continuously eligible engine fires within 57G cycles after gaining priority when the port accepts whatever is offered at least once every G cycles (1 ≤ G ≤ 64) |
| `nic_byte_pack`, `nic_byte_unpack` | Byte placement, alignment, truncation, and backpressure |
| `nic_desc_fetch` | Two-slot prefetch, posting during a read, both descriptor layouts, wrap, retries and invalidation with a stale return |
| `nic_pause_rx` | Committed destination decisions, interval byte order and FIFO backpressure |
| `nic_pause_tx`, `nic_pause_tx_gmii` | Enabled-tick countdown, data admission, stalled refresh and release with station and interval changes |
| `nic_rx_engine`, `nic_tx_engine` | Filtering, RX buffer and status masks, ring order through wrap, preservation of posted fields and RX checksum retries in both layouts, payload and completion checks for RX and TX rates, malformed descriptors, aborts, disables, PARAM across ring restart and READY loss, TX_IDLE under backpressure and TX offers stalled across rejection and the reset drain |
| `nic_tx_segment` | IPv4/IPv6 and VLAN segmentation, IPv4 version and IHL checks, header and checksum updates, short or excess input, and stalled frame boundaries |
| `nic_pause_rx_wire` | Both XGMII starts, all termination lanes, enable gaps, CRC, length, header validation and partial-frame reset |
| `nic_pause_gmii`, `nic_pause_10g` | RX lock and TX link, PAUSE reception through blocked RX and MAC overflow, TX restart replay, station snapshots, threshold updates, timer duration, wire start deadlines, refresh coverage with a staged jumbo, release, and TX READY through a partial-frame restart |
| `nic_rx_fifo_limit`, `nic_top_rx_fifo` | Runtime FIFO limits and the 8192-word configuration, including GMII receive diagnostic counters, a live MAC_LO write and coalesced PAUSE register writes |
| `nic_rx_preamble_er`, `nic_mac_gmii` | Strict and tolerant preamble symbol classes, shortened preambles, errored delimiters and recovery from mid-frame signal loss at all GMII rates |
| `nic_top_gmii_diag` | Diagnostic register offsets, event counts, PHY payload transfer and reset |
| `vcu118_eth1g` | PHY pad bootstrap, PCS reset order, lock and clock-enable combinations, GMII symbols and link interruption at all three rates |
| `x3_nic_gty_mac`, `vcu118_nic_gty_mac` | Each board's supervisor with the 10G MAC: a brief receive loss with the clock stopped at every point of a frame or with a full receive FIFO, for gaps shorter and longer than the clock watch, and TX handoffs across resets |
| `x3_nic_gty`, `vcu118_nic_gty` | Raw register and bit order, bit slip, loopback control, reset pulses, clock permission and first block on recovery |
| `vcu118_phy_mdio` | Management framing, receive-counter clearing, missing-PHY rejection and held transfers |
| `nic_engine` | Core-clock AXI4-Stream MAC model, every TKEEP termination lane, sideband controls, CLK_SHARED masking, MAC counter totals, CTRL.RESET restart pulses, TX ring restart and resume with an open chain, PARAM lifetime, IPv4 header consistency, TX descriptor error accounting, external-MAC carrier, TX abort and READY loss at the last merge transfer, descriptor retries, status retries across ring wrap, separate error counts and a stalled TX prefix on read failure |
| `nic_top` | Whole 10G NIC with raw loopback, register accesses with channel skew and response stalls, zeroed GMII and PHY diagnostic slots, descriptor-starved overflow, PAUSE counting and DMA across station updates, reordering AXI4 responses, DMA errors and wire checks that a failed TX read drops the frame |
| `nic_top_unrelated_clocks` | Wire traffic and descriptor-starved overflow with independent TX and RX clocks and `RAW_LOOPBACK=0`, plus LINK and its interrupt across clock loss, resets and recovery from either acknowledgement generation |
| `nic_cmo_loopback` | Eight loopback frames while CPU cleans overlap packet DMA reads |
| `nic_loopback`, `nic_echo` | Full-system software tests in both memory tiers |
| `nic_sg_loopback`, `nic_rate` | Full-system scatter-gather, checksum, segmentation and TX rate applications |
| `nic_dma_stress` | Two rounds of 15 queued 1518- and 64-byte loopback frames per mode, each overlapping a 4 KiB DMA copy, in plain and burst modes, in both memory tiers; DMA must be busy at the first RX completion, every frame byte and copied word is checked, and MAC RX overflow must stay zero |

The rate applications measure CPU cycles with `rdcycle`. Their bytes/cycle values use those
counts; displayed Gb/s values use the fixed reference frequency printed in the output.

Run with `./scripts/frost.py cocotb <target>`. The
[NIC benches](../../../../verif/cocotb_tests/nic/) contain the detailed cases.
The `x3_nic_gty_supervisor` and `vcu118_nic_gty_supervisor` formal
targets check [retry, reset and recovery](../../../../formal/README.md#gty-supervisors).
The `async_fifo` formal target checks bounded ordering and occupancy under
unrelated clocks; `nic_dma_front` and `nic_irq` check the DMA front end and
interrupt moderation and mask non-interference; `nic_reset_split_equiv` proves
that `nic_core_reset_ctrl` and `nic_mac_reset_ctrl` match a monolithic reset
controller. It also checks the four-clock reset window after DMA drain and
each MAC domain's clock and generation requirements for READY.
For descriptor streams with full nonfinal beats, nic_tx_beat_merge proves byte
order and end markers across segments, stalled tails and flushes. `nic_axis_boundary` proves the core-clock AXI4-Stream beat-code
bijection and a model of TX checksum framing. `nic_tx_hold` proves the hold
rule at the engine's FIFO boundary and covers rejection and the reset drain.
`cdc_mailbox` checks the two-phase CDC mailbox primitive under `cdc_reset_pair`.
For the proof scope and the reset model's treatment of `nic_mac_cdc`'s
`nic_domain_reset` coupling, see the [formal guide](../../../../formal/README.md).
Linux driver testing uses `frost_nettest`. See the
[driver guide](../../../../linux/frost-net10g/README.md).

The `nic_rx_progress` and `eth10g_stop_fault` targets check local PAUSE
inhibition and fresh PCS startup. The `nic_diag` proof checks the counter-to-register map and each live event
counter's CDC boundary. It also checks the disabled diagnostic slots,
the GMII PHY sample and acknowledgement sequence, and both MACs'
TX data and checksum FIFO handshakes against the packet boundaries.
