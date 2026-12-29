# Standalone 10GBASE-R MAC/PCS

A portable, single-port, full-duplex Ethernet MAC and 10GBASE-R PCS for
normal operation. Packets enter and leave as 64-bit AXI-Stream. The line side
is a raw 64-bit word interface for a transceiver, with 64b/66b coding,
scrambling, the gearboxes, and block lock all in soft logic. The
[FROST NIC](../peripherals/nic/README.md) connects it to the CPU, coherent
DMA, and Linux; it also builds and tests on its own.

The top is `eth10g_mac_pcs`, and `net10g.f` lists its modules with paths
relative to the repository root. Their library dependencies are the
level synchronizer `cdc_sync` from `hw/rtl/lib/cdc` and the RAM wrapper
`sdp_block_ram_dc_init` from `hw/rtl/lib/ram`, which the including file list
supplies through `cdc.f` and `ram.f`. All datapaths are native 64-bit,
with separate transmit and receive clock domains and a raw parallel interface
for a board's GTY wrapper (the X3's is `boards/x3/x3_nic_gty.sv`). There are
no vendor primitive instances.

```mermaid
flowchart LR
    A[64-bit AXIS TX] --> B[Buffered TX MAC / CRC]
    B --> R[TX fault reconciliation]
    R --> C[64b/66b encoder]
    C --> D[Scrambler]
    D --> E[66-to-64 gearbox]
    E --> P[Raw PMA interface]
    P --> F[64-to-66 gearbox / block lock]
    F --> G[Descrambler]
    G --> H[64b/66b decoder / sequence validation]
    H --> I[Buffered RX MAC / CRC]
    I --> J[64-bit AXIS RX]
```

## Module boundaries

| Module | Responsibility |
| --- | --- |
| `eth10g_mac_tx` | Two complete-frame buffers, optional TX checksum insertion, padding, preamble/SFD, CRC/FCS, termination, conservative IFG |
| `eth10g_mac_rx` | Preamble validation, FCS/length checking, speculative circular packet storage, AXIS publication through a two-entry output register |
| `eth10g_crc_pkg`, `eth10g_crc32_64` | Ethernet reflected CRC-32, byte and parallel-word operations |
| `eth10g_encode`, `eth10g_decode`, `eth10g_pcs_pkg` | All 15 control-block formats, data blocks, nine C codes and both ordered-set codes |
| `eth10g_scrambler`, `eth10g_descrambler` | Independent registered implementations of `1 + x^39 + x^58` |
| `eth10g_tx_gearbox`, `eth10g_rx_gearbox` | Continuous bit packing, candidate block unpacking, atomic one-bit receive slips |
| `eth10g_block_lock` | Acquire after 64 consecutive valid headers; lose lock on 16 invalid headers within a 64-block observation window |
| `eth10g_ber_monitor` | Physical-clock-based 125 us observation window, 16-invalid-header threshold, reset on loss of block lock |
| `eth10g_rx_sequence` | PCS receive sequencing and one-block lookahead before accepting termination |
| `eth10g_fault_monitor` | Qualify four identical fault sequences, clear after 128 fault-free XGMII columns |
| `eth10g_clock_watch`, `eth10g_rx_recovery` | Challenge and echo progress, RX restart fence and startup handshake |
| `eth10g_tx_reconcile` | Respond to local/remote faults and suppress interrupted frame tails through recovery |
| `eth10g_pcs_tx`, `eth10g_pcs_rx` | Compose the coding, synchronization, monitoring and sequencing stages |
| `eth10g_mac_pcs` | Compose the independent MAC/PCS directions, synchronize registered RX faults into TX and qualify startup with a round trip through RX |

The codec performs block-format conversion independently of frame sequencing.
TX frame sequencing is supplied by the MAC, reconciliation logic and the
interruption check at the PCS input in `eth10g_mac_pcs`. RX
sequencing checks both the current state and the block following `/T/`, so a
correct FCS alone cannot publish a frame with an invalid termination sequence.

## Raw interface and clocks

`i_tx_clk` and `i_rx_clk` are independent transceiver word clocks. Each
raw word carries 64 consecutive bits of the 10.3125 Gb/s encoded line. The
receive clock comes from the transceiver's receive clocking path (on the X3,
the recovered clock). There is no clock crossing of packet data inside this
top.

| Interface | Clock | Behavior |
| --- | --- | --- |
| `s_axis_*` | `i_tx_clk` | Ordinary valid/ready packet input; ready includes link readiness and gearbox cadence |
| `i_paused`, `i_tx_pause` | `i_tx_clk` | Hold new data starts and tag every beat of a locally generated PAUSE packet. Tie both low without an external flow controller. |
| `o_tx_no_prefetch` | `i_tx_clk` | Keep the next data packet out of the upstream staging register while both banks could remain occupied. The current AXIS offer and locally generated PAUSE packets still use the usual handshake. |
| `i_csum_en`, `i_csum_start`, `i_csum_offset` | `i_tx_clk` | Optional per-frame TX ones-complement checksum insertion sampled on the first accepted beat; tie `i_csum_en` low to disable |
| `m_axis_*` | `i_rx_clk` | Ordinary valid/ready packet output; can drain on every clock, including PCS block pauses |
| `o_tx_raw_data`, `o_tx_raw_valid` | `i_tx_clk` | Startup qualification followed by one raw word every clock; no backpressure |
| `o_tx_word_tick` | `i_tx_clk` | One enabled XGMII word time, including gearbox cadence; protocol timers use this for decoded wire time |
| `o_tx_busy` | `i_tx_clk` | The current reconciled word contains a start or frame bytes. Sample on `o_tx_word_tick` to locate the end of transmission. |
| `o_rx_xgmii_data`, `o_rx_xgmii_ctrl`, `o_rx_xgmii_valid` | `i_rx_clk` | Decoded words before packet storage; control observers validate framing and FCS independently of packet-output backpressure |
| `i_rx_commit_tag`, `o_rx_packet_tag` | `i_rx_clk` | Two observer bits sampled on frame publication, one clock after the terminating XGMII word. The RX MAC returns them with every AXIS beat of that frame. Tie the input low when unused. |
| `i_rx_raw_data`, `i_rx_raw_valid` | `i_rx_clk` | One raw word every clock during normal operation; valid permits startup/test gaps |
| `i_rx_signal_ok` | `i_rx_clk` | Synchronized PMA/CDR readiness; deassert on signal or transceiver readiness loss |

`i_tx_rst` and `i_rx_rst` are active-high synchronous resets in their own
domains. Each MAC or PCS ignores its internal handshake on a reset edge.
The TX word tick can be high during TX reset, and RX XGMII valid can
indicate local fault during RX reset. Their consumers take the corresponding
domain reset. TX raw valid and TX link ready are low throughout TX reset.
The board wrapper must synchronize external resets/status, manage
GTY initialization, and handle raw TX startup. `i_rx_raw_valid` gaps alone
do not declare link loss; the wrapper must report loss through
`i_rx_signal_ok`.

The MAC/PCS XGMII side transfers eight bytes per enabled clock. At the raw
clock rate it advances on average 32 of every 33 clocks. Pipeline latency
and enable gaps are intentional; no clock is gated. A fixed-rate continuous
XGMII interface would require a separate clock/rate adapter.
The scrambler state advances only with accepted blocks, including idles
and faults, and is never reset at frame boundaries.

Bit order is explicit: lane zero is bits `[7:0]`; bit zero is transmitted
first. A block is `{payload[63:0], header[1:0]}`. IEEE prints sync bits in
transmission order, so in these packed vectors:

| Block | Bits on the wire, first to last | Numeric `header[1:0]` |
| --- | --- | --- |
| Data | `0`, `1` | `2'b10` |
| Control | `1`, `0` | `2'b01` |

Headers bypass scrambling. A board wrapper must honor this bit order; the
interface is not an implicit mapping to GTY `TXHEADER`/`RXHEADER` ports.
With a raw bypass configuration, the soft gearboxes do block packing and
alignment. Using a GTY hard gearbox instead would require a separate adapter.

## Packets

Packets begin with the destination MAC address. TX excludes preamble and FCS;
RX strips them. VLAN tags and other Ethernet payload bytes are transported
without interpretation, except when TX checksum insertion is requested. `MAX_FRAME_BYTES` defaults to 9216 and counts
destination address through payload/padding, excluding FCS; it must be at
least 60.

- `tkeep` is contiguous from lane zero and nonempty; every nonfinal TX beat
  has `tkeep=8'hff`. `tlast` terminates the packet.
- TX `tuser=1`, malformed keeps, and oversized packets discard the entire
  packet through its accepted `tlast`, then pulse `o_tx_drop`.
- TX buffers the complete packet before transmission. When `i_csum_en` is
  asserted on a frame's first accepted beat with even `i_csum_start`, even
  nonzero `i_csum_offset`, and `i_csum_start + i_csum_offset + 2` within the
  frame, TX replaces those two bytes with the complemented 16-bit
  ones-complement sum from `i_csum_start` to the end of the frame (`0xFFFF`
  for an all-zero result) ahead of CRC calculation; otherwise the payload is
  unchanged. Short packets pad to 60 bytes; CRC starts at all ones and the
  complemented result is sent least-significant byte first. TX starts on lane
  zero and terminates on any lane.
- TX samples `i_paused` at the decision to emit `/S/`. A hold leaves an
  active frame intact and keeps queued data in the two buffers. A packet
  tagged with `i_tx_pause` can start during the hold. The NIC supplies the
  tag and owns the PAUSE timer. If one bank holds data, the tagged packet
  can pass it in the other bank. If both hold data, the MAC takes the
  tagged packet in a reserved slot, leaving both data pointers and
  checksum records intact. Keep the tag stable through stalls and supply
  the 18-byte PAUSE without checksum offload. Optional padding may bring
  it to 60 bytes. Complete any packet already offered to AXIS.
- TX emits 12 to 19 idle characters between termination and the next
  start when another packet is queued and eligible. It does not implement deficit-idle
  counting. The encoded stream runs continuously, but this conservative
  spacing reduces maximum small-packet throughput relative to an optimized
  DIC transmitter.
- RX accepts starts on lanes zero and four, all eight termination positions,
  exact preamble/SFD, and frames of at least 64 bytes including FCS. It
  preserves received padding and does not enforce a minimum receive IFG.
  An /S/ in the same word as a /T/ that ends a frame is ignored; no Clause 49
  block carries both.
- RX publishes only complete frames with valid CRC and length. `tuser` is
  therefore always zero. Data, keep, last and the packet tag remain stable while stalled.
- RX storage exhaustion discards a whole frame; speculative writes are
  rolled back. Subsequent valid frames recover without external reset.
  Space that an AXIS handshake frees is available to XGMII words sampled on
  later clocks, not to a word sampled on the handshake's own clock.

By default TX holds two complete frames of up to 9216 bytes each, in the two
16 KiB halves of one RAM. The last eight words of the second half form
the PAUSE slot. Each half is sized to the next power of two covering
the frame limit and eight additional words. RX has a 32 KiB circular data buffer and 512
descriptors. Both data stores use `sdp_block_ram_dc_init` with no initial
image: one 64-bit TX memory with an enabled read and eight independently
addressed RX byte memories that read every clock. Each memory's two ports
share its MAC direction's clock. The wrappers infer block RAM on the FPGA
and use SRAM macros in the [ASIC flow](../../../asic/README.md#sram-macros).
RX frame starts are word-aligned, and FCS bytes consume storage until the
frame drains. A two-entry output register decouples the
RX storage from AXIS backpressure.

RX publishes a completed packet on the clock after its final XGMII word is
sampled; its first AXIS beat appears at least one clock after publication.

## Link status and errors

`o_rx_locked`, `o_rx_high_ber`, `o_rx_local_fault`, and `o_rx_remote_fault`
belong to the receive clock domain. `o_tx_link_ready` belongs to TX and
includes synchronized fault status plus recovery to a complete idle boundary.
TX ingress is backpressured until it is ready, including during startup.

After TX reset or an RX clock stop, TX reports Local Fault and sends
Remote Fault ordered sets. The standalone MAC uses a TX-clocked
`eth10g_clock_watch`. Tie `i_rx_down_tx` and `i_rx_progress_tx` low.
The integrated 10G MAC selects `EXTERNAL_RX_WATCH=1` and uses the shared
NIC's registered down level and progress pulses. Neither detector depends
on PCS word enables, link status or ingress service.

The watcher holds one challenge bit until RX has sampled it through two
registers and the echo has passed two more on TX. After priming, two
opposite replies qualify the clock. A timeout of 128 unmatched raw TX
edges drops qualification. The outstanding challenge survives expiry.
If TX stops there is no elapsed-time or wire response guarantee.

| Crossing in `eth10g_rx_recovery` | Direction | Behavior |
| --- | --- | --- |
| `fault_sync` | RX to TX, two stages | RX reset captures Local Fault. Only one fault bit changes per RX clock. A switch between Local Fault and Remote Fault sets both for a clock, so TX never sees a healthy status in between. TX restart fills both stages with Local Fault. |
| `startup_request` | TX to RX, two stages | Hold low through 12 new completion pulses, then wait for a low reply before requesting high. RX reset clears the reply. |
| `startup_reply` | RX to TX, three stages | Refill with ones on every restart. Require a returned low followed by a fresh high. |

One stray edge cannot qualify a parked RX. The low interval flushes a high
from an interrupted startup. The additional reply stage gives a fault
launched on the same RX edge a one-TX-period lead. Its route must trail
the reply by less than that period including uncertainty. Both board XDCs
bound the two paths to 3 ns and the ASIC SDC bounds both directions between
MAC clocks. Check this margin for each routed implementation. TX can
accept data only after healthy status and an enabled, complete idle word.

For out-of-context timing, source `fpga/build/nic_recovery.tcl` after
link and call `frost_nic::constrain_ooc mode prefix core tx rx` with clock
objects and the path to each MAC. Use `standalone` for `eth10g_mac_pcs`
(empty prefix for a top-level MAC), `integrated` for the 10G wrapper or
`gmii` for the shared-clock 1G wrapper. Use the SoC clock for core on
split builds. The optional last argument tightens the 3 ns bound.

A TX reset edge discards the reconciliation word in the PCS and suppresses
the interrupted frame until the MAC supplies an enabled full idle word.
A local receive fault causes remote-fault ordered sets on TX; a received
remote fault causes idles. A fault interrupts any packet already on the
wire. On a fault after start or data, replace the first enabled control word
with eight /E/ characters before scrambling, keeping `o_tx_bad_block` low.
Subsequent fault or idle words pass through. Frames accepted
before a later link failure can be lost. There is no
per-packet delivery acknowledgment. The MAC continues its internal frame
progress so recovery cannot expose an old packet tail or deadlock a partially
received AXIS packet. Packet-level CDC, DMA completion semantics, and retry
policy belong to the surrounding NIC.

Error outputs are event indications, not accumulated counters:

| Output | Clock | Meaning |
| --- | --- | --- |
| `o_tx_drop` | TX | Invalid/aborted/oversized AXIS packet discarded |
| `o_tx_bad_block` | TX | Unrepresentable XGMII word encountered by encoder |
| `o_rx_bad_block` | RX | Invalid decoded block or PCS receive sequence |
| `o_rx_bad_frame` | RX | MAC malformed/runt/oversized/CRC/buffer-full discard |
| `o_rx_bad_fcs` | RX | CRC failure, also reported as bad frame |
| `o_rx_overflow` | RX | Packet dropped for insufficient buffer/descriptor space |

Events may remain asserted on consecutive cycles for consecutive errors.
The BER timer advances independently of block-valid pauses; its default
`BER_WINDOW_CYCLES=20142` corresponds to approximately 125 us at the raw clock.

## Verification and scope

From the repository root:

```bash
./scripts/frost.py doctor
./scripts/frost.py run python3 tests/net10g/run.py all
./scripts/frost.py run python3 tests/net10g/synthesize.py
```

The runner cleans each isolated target before compiling with FROST's
Verilator and cocotb. It requires at least one XML test case and rejects
failure or error records. The printed case count includes skipped cases.
See the [verification README](../../../tests/net10g/README.md) for targets,
coverage, artifact paths, and the extra pinned synthesis frontend.

On X3, the MAC/PCS runs at the transceiver word rate alongside the
CPU clock and carries Debian's NFS root over fiber. Board transceiver control,
packet CDC, DMA, registers, interrupts, and the Linux driver are provided by
the surrounding NIC and board integration.

MAC address filtering, PAUSE parsing and generation, PFC, PTP, EEE state machines, MDIO and
PCS compliance test-pattern modes are not implemented. Recognizing a control
code does not implement its optional protocol. The target is normal
full-duplex 10GBASE-R operation, without BASE-T PHY functions or backplane
autonegotiation/link training.

## Design references

- [IEEE Clause 49 block formats and state diagrams](https://www.ieee802.org/3/ap/public/sep05/szczepanek_02_0905.pdf).
  This proposal reproduces the base Clause 49 text; its proposed KR CRC8
  extension is not implemented.
- [IEEE control-code table, including LPI](https://www.ieee802.org/3/ca/public/meeting_archive/2018/01/remein_3ca_1_0118.pdf).
- [Published encoding and scrambling vectors with explicit bit order](https://www.ieee802.org/3/10G_study/email/msg03521.html).
- [IEEE reconciliation fault-signaling clarification](https://www.ieee802.org/3/ae/comments/d2.1/D2_1_comments.pdf).
- [AMD UltraScale GTY architecture guide](https://docs.amd.com/v/u/en-US/ug578-ultrascale-gty-transceivers).
- [X3522PV Ethernet reference clock](https://docs.amd.com/r/en-US/Alveo-X3522PV-Adaptable-Accelerator-Card-User-Guide-UG1607/Ethernet-Reference-Clocks).
