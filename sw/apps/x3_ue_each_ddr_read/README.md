# X3 DDR read responses under ECC

This BRAM application reads three cold DDR lines. It checks a precise machine
load access fault at each of two labelled loads, skips each fault with `MRET`,
and checks the corrected word returned to a third load. It saves the
memory-error unit's `AXI_RD_ERRS` and `AXI_ERR` after each fault. It prints the
saved results and the ECC reader's UE report after the third read so the
console can drain after the capture interval.

## Injection path

The X3 block design routes the `jtag_axi_ddr` master through SmartConnect to
`C0_DDR4_S_AXI_CTRL` at `0x40000000` and to DDR data at offset zero. The CPU's
DDR port reaches the data segment. The ECC reader uses the control segment
for its polls and CE acknowledgments. `FI_D0` is write-only at control offset
`0x300`, so the DDR master's address for it is `0x40000300`. A write of `3`
flips data bits 0 and 1 in the first codeword of the next full DDR write. A
write of `1` flips bit 0. The register supplies a one-shot mask after ECC
encoding. The following write selects the destination line.
[X3 block design](../../../fpga/build/x3_ddr_bd.tcl) · [AMD PG150 register map](https://docs.amd.com/r/en-US/pg150-ultrascale-memory-ip/AXI4-Lite-Slave-Control/Status-Register-Map) · [AMD PG150 injection](https://docs.amd.com/r/en-US/pg150-ultrascale-memory-ip/Fault-Injection)

Check the generated controller for the exact diagnostic image before testing.
PG150 describes `FI_D0` as conditional on fault injection support.
The inspected X3 DDR4 v2.2 configuration has ECC enabled and `ECC_TEST=OFF`.
Its AXI control block decodes `FI_D0` with write access, the register bank
qualifies that write with ECC checking enabled, and the controller XORs the
mask into the encoded write data. Retain the normal ECC encoding and correction
mode. Verify the one-shot path with a corrected-read pilot.
[AMD PG150 control interface](https://docs.amd.com/r/en-US/pg150-ultrascale-memory-ip/AXI4-Lite-Slave-Control/Status-Register-Interface-Block)

## X3 procedure

1. Use a diagnostic image whose `frost` instance elaborates with
   `L2_PREFETCH=0`. The binding point for the fixture's parameter override is
   the `frost` instance in `boards/xilinx_frost_subsystem.sv`. Capture accepted
   AR and R transfers on the controller's AXI data port and on the CPU-facing
   `S00_AXI` port in their respective clock domains. Capture address, ID,
   `ARLEN`, `ARSIZE`, `RRESP`, `RLAST` and control status bit `ECC_STATUS.UE`.
   The response IDs at each interface must match that interface's requests.
   The CPU-facing response ID must also match the firmware's `AXI_ERR` ID.
2. Wait for calibration, the ECC initialization sweep and a clean poll. Load
   the BRAM image with `fpga/load_software/load_software.py x3 x3_ue_each_ddr_read`
   using the selected hardware target. The app parks at
   `READY a`. Allow up to 60 seconds for fixture readiness. Check
   `ECC_ON_OFF=1`, `ECC_STATUS=0` and `CE_CNT=0` at DDR master addresses
   `0x40000008`, `0x40000000` and `0x4000000c`. Keep the DMA and other DDR writers
   idle while arming a mask and issuing its data write.
3. On a fresh fixture, use a separate pilot line `0x81030000`. Write mask `1`
   and then write a full aligned line of `a55aa55a` words to DDR master offset
   `0x01030000`. Read back the pilot via the DDR master and require the original
   word, `OKAY` and a corrected-error report for that line. Reinitialize the
   fixture and repeat step 2 before preparing the three trial lines.
4. With the CPU parked at `READY a`, prepare the lines below using the shared
   ECC capture-order fixture's `x3_ecc_inject.tcl` helper, one `x3_inject` call
   per line. In each call, write `FI_D0` as one 32-bit register transfer. The
   next DDR write is an aligned INCR burst of 16 32-bit `a55aa55a` words to the
   given offset. Wait for completion before arming the next mask. Keep
   `FI_D1` and `FI_ECC` zero. The first reads of these lines are the CPU's
   trial loads.

   | Line | CPU physical address | DDR master offset | `FI_D0` |
   | --- | --- | --- | --- |
   | A | `0x81000000` | `0x01000000` | `3` |
   | B | `0x81010000` | `0x01010000` | `3` |
   | C | `0x81020000` | `0x01020000` | `1` |

5. Arm the capture and send the UART bytes `abc` in order. The firmware reads
   each command after the preceding phase and prints `READY a`, `READY b`
   and `READY c`. Leave the controller's UE status set between A and B and
   verify its value in the capture. Require one 64-byte request and final beat
   per demand, with `SLVERR` for A and B and `OKAY` for C. Bound each response
   by 65,536 controller clocks. Allow three poll periods plus 4,096 CPU
   clocks for a report. Bound the active trial, from release at `READY a`
   through the C read and its CE evidence, by ten poll periods plus
   1,000,000 CPU clocks. Collect the result lines after the capture.
6. Compare the UART output to the image's `x3_ue_load_a` and `x3_ue_load_b`
   symbols and the CPU-facing AXI IDs. Require `AXI_RD_ERRS` to advance from 0
   to 1 to 2 and stay at 2 after C. The controller's sticky UE status permits
   one polled UE report for the two faults. Record the CE evidence for C from
   the controller's `CE_CNT` or ECC capture. Reinitialize DDR after the trial
   to restore valid ECC on the three lines.

The console replaces the angle-bracketed fields with the linked load PCs and
captured IDs. The firmware's `<<PASS>>` covers its own observations. An X3 pass
also requires the captured controller responses.

```text
READY a
READY b
READY c
A mcause=5 mepc=<x3_ue_load_a> mtval=0x81000000 AXI_RD_ERRS=1 ID=<A> RRESP=2
B mcause=5 mepc=<x3_ue_load_b> mtval=0x81010000 AXI_RD_ERRS=2 ID=<B> RRESP=2
UE reports=1 first=0x81000000
C data=0xa55aa55aa55aa55a AXI_RD_ERRS=2
<<PASS>>
```

The `test_x3_ue_each_ddr_read` simulation is a firmware harness check. Its
external DDR responder supplies the expected two `SLVERR` responses, one
`OKAY` response and a synthetic UE report. The on-target capture establishes
which responses the controller actually produces.
