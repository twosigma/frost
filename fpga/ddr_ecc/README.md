# X3 ECC capture order

Use an image built with `build.py --no-rvy`. The diagnostic writes the last
line of DDR and injects errors through the ECC controller, and a design with a
capability tag table keeps the table there, refuses the injection register's
writes and refuses JTAG DDR accesses while the processor runs. The scripts
check every response and stop at a refusal.

Use this destructive diagnostic by itself. It requires an X3 with the
ordinary ECC reader, a local JTAG server and exclusive use of its UART.
The BRAM program waits for commands. Only its commanded loads should read
the injected lines. Keep DMA, other loaders and debuggers idle. Start from
a freshly programmed image with Hello World in BRAM. **Reprogram the FPGA
afterward, even on failure.** A CPU reset leaves injected words and the
controller's error state in place.

## Injection through the DDR master

Check the controller for the selected image first. The [PG150 register
map](https://docs.amd.com/r/en-US/pg150-ultrascale-memory-ip/AXI4-Lite-Slave-Control/Status-Register-Map)
and [fault injection](https://docs.amd.com/r/en-US/pg150-ultrascale-memory-ip/Fault-Injection)
describe a conditional injection feature. In generated DDR4 2.2 sources
check the FI_D0 write decode in `axi_ctrl_top`, the enable gated by
ECC_ON_OFF in `axi_ctrl_reg_bank` and the path through `mc_ecc_fi_xor`
after encoding in `mc_ecc`. The X3 block design enables ECC. It does
not explicitly select an injection option. Check the generated connections
even when ECC_TEST is off. Raw-data test mode can bypass the encoder.
If the path is absent or the first CE fails, stop. A successful control
write alone cannot demonstrate injection.

Use [x3_ecc_inject.tcl](x3_ecc_inject.tcl) in an open X3 session with
the CPU waiting in BRAM and the DDR AXI master selected by
`find_ddr_hw_axi`. The following example prepares two UE lines and a
corrected-data control for a separate three-read program.

```tcl
source fpga/common/ddr_axi.tcl
source fpga/ddr_ecc/x3_ecc_inject.tcl
set axi [find_ddr_hw_axi]
if {$axi eq ""} {error "Missing DDR master"}
x3_inject $axi 0x81000000 ue a55aa55a
x3_inject $axi 0x81010000 ue a55aa55a
x3_inject $axi 0x81020000 ce a55aa55a
```

The helper checks ECC_ON_OFF at `0x40000008`. It writes the write-only
[FI_D0](https://docs.amd.com/r/en-US/mig/FI_D0?contentId=nQxhK9evu2HdfszB_hMzQQ)
at `0x40000300` with mask 1 for CE, 3 for UE or 0 for clean. Leave FI_D1
and FI_ECC zero. The XOR applies to the **next DDR write** and clears
automatically. There is no address match. Use one aligned burst of sixteen
32-bit beats at the CPU line address minus `0x80000000`, repeating the
given word. This supplies a whole 512-bit controller word. Both changed
bits for UE belong to the first ECC word. Do not read the lines through
JTAG. For the example, release the waiting CPU after the three writes and
keep UE latched between the first two loads. Expect two SLVERR responses,
one UE capture and a final corrected read.

## Run the capture checks

Run from the repository root with the native FPGA tools on PATH. Close
serial monitors and [program the FPGA](../README.md#programming-the-fpga).
Use the exact X3 target from the listing and the UART for that device.
The default X3 image must use the same CPU frequency as the software build.

```bash
./fpga/load_software/load_software.py x3 --list-targets
export X3='<exact X3 target>'
export UART=/dev/ttyUSB3
./fpga/load_software/load_software.py x3 x3_ecc_capture_order --no-rvy-hybrid \
    --target-exact "$X3"
set -o pipefail
vivado -mode batch -nojournal -nolog -source fpga/ddr_ecc/x3_ecc_capture_order.tcl \
    -tclargs "$X3" "$UART" 2>&1 | tee x3-ecc.log
```

Save the log, including any errors. Reprogram with the same programming
command before using DDR again. Budget several minutes for 294 phased
pairs plus JTAG and serial traffic. Each UART reply has a five-second
timeout. The script opens the UART at 115200 8N1 after target discovery.

The first query requires zero counts and empty captures. A clean read must
return `a55aa55aa55aa55a` without an error. The CE pilot at `0x80000040`
must return the same data, show live ECC_STATUS 2, raw CE_FFA
`0100000000000004`, advance both counts, publish the line and leave CE
status clear. The program flushes each line before a demand load. In paced
streams the probe address depends on an ECC_POLLS MMIO read issued after
the flush drains. This prevents a speculative cold read from adding an extra
correction. The CE stream uses one DDR load per poll so the host can sample
the first-error latch before the reader clears it. The host retries samples
interrupted by a clear and requires a complete match. The reader must publish
the right line on every stable poll.

Each UE must give a precise cause-5 fault on the labelled load with the
requested address in mtval. The memory error unit must record one read
SLVERR (AXI_ERR bits 2 through 0 equal 4) and retain the five-bit response ID in
bits 12 through 8 with all higher bits zero. Successful reads leave the AXI
error record unchanged. The CPU checks their data. The script records the UE
latch and both capture halves before clearing UE through JTAG. It allows
at least three polls for the reader to observe UE low. See
[PG150 error reporting](https://docs.amd.com/r/en-US/pg150-ultrascale-memory-ip/AXI4-Lite-Slave-Control/Status-Register-Interface-Block).

The [reference pairs](x3_ecc_checks.tcl) cover both groups, both bank
bits, column and row carries, a high-half row bit and the final line.
For the X3 x16 components the byte offset has group at bit 6, bank at
8 through 7, column at 15 through 9 and row above. Expect FFA word flag
0 in bit 56, row starting at 24, column starting at 8 with three low zeros,
group at 2 and bank at 0. A UE at `0xbfffffc0` must produce raw
`0100003fff03f807` and CPU address `0xbfffffc0`. A mismatched half, a
missing word flag or a fabricated address fails a stable check.

## Interpret the log

`X3ECC` replies give command, argument, reads, traps, mtval, software
STATUS, cumulative CE_COUNT, UE_COUNT, AXI_RD_ERRS, AXI_WR_ERRS, AXI_ERR,
CE_ADDR, UE_ADDR, ECC_POLLS and measured CPU delay, in hex. STATUS is the
union over the command. `CTRL` reports the controller status, decimal CE
count and raw first-failure addresses. Expect lines like these.

```text
CHECKED clean 0x80000040
CHECKED ce 0x80000040
CHECKED ue 0xbfffffc0
CHECKED CE_CNT 0 -> 127 -> 1 -> 2, CE_COUNT +129
CHECKED split reads, JTAG placement inside reader quartet unconfirmed
X3ECC CHECKS PASS (cycle placement unconfirmed)
```

The threshold check uses 129 real corrected reads. For each separate
timing trial the host primes CE_CNT to 127 for CE/CE or 0 for CE/UE,
lets the reader observe it, and takes a fresh software baseline. The CPU
reads A (`0x80000040`, CE) just after a poll and B (`0xbfffffc0`, CE or
UE) around the end of the next 262144-clock wait. Requested offsets span
−384 through +768 CPU clocks in steps of eight, with guards at ±4096.
The early and late CE guards must straddle the rewrite. Both UE guards
must give complete captures.

| Pair outcome | Controller after settling | Software deltas and STATUS |
|---|---|---|
| CE/CE before count read | CE_CNT 1 | +2 CE, 0x11, A |
| CE/CE after rewrite | CE_CNT 2 | +2 CE, 0x11, B |
| CE/CE during rewrite window | CE_CNT 1 | +1 CE, 0x11, only A or B |
| CE/UE ordinary | UE set, B captured | +1 CE, +1 UE, +1 read error, 0x37, A and B |
| UE on CE clear | UE clear, empty UE_FFA | +1 CE, +0 UE, +1 read error, 0x15 |
| UE one controller clock later | UE set, empty UE_FFA | +1 CE, +1 UE, +1 read error, 0x17 |

The last two rows require the **previous** UE_ADDR unchanged and
UE_ADDR_NEW clear. A lost count is allowed only in the separate CE/CE
sweep. A UE without its read error always fails. The split test alternates
A and B, reads CE_FFA high, clears CE over JTAG, then reads low, 32 times.
Those host halves can disagree. The CPU independently checks every
publication and requires address retention on polls without NEW.

The host cannot schedule a particular controller clock or observe the
reader's four internal transactions through the stock JTAG master.
`PHASE` and `SWEEP` classify observations. `UNOBSERVED` means the named
case remains open. A `*_candidate` is consistent with the specified
window. To confirm placement on an instrumented image, correlate controller
clock edges of the ECC update with the accepted CE status write (same
edge or +1), or with the interval from CE_CNT sampling through its rewrite.
For the split case require an accepted JTAG clear between the reader's
first high and second low reads. Check the corresponding row against
the log. Without such evidence keep cycle placement unconfirmed, even
when every functional check passes.
