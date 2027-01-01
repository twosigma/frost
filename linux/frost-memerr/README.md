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

# `frost_memerr`: the memory error unit's Linux driver

`frost_memerr` is the Linux driver for FROST's memory error unit, the
`frost,memory-error` device-tree node. The unit
([`memory_error_unit.sv`](../../hw/rtl/cpu_and_mem/memory_error_unit.sv))
counts the DDR controller's corrected and uncorrectable ECC errors, which the
X3's reader polls from the controller, and the error responses DDR returns to
the cache hierarchy. The pinned Debian kernel has no EDAC core (`CONFIG_EDAC`
is not set), so the driver reports through the kernel log and sysfs. It is packaged like the
[NIC driver](../frost-net10g/README.md): an out-of-tree module that DKMS
rebuilds for each installed kernel and `debian_kernel.py` builds for the FROST
test initramfs.

| File | Contents |
|---|---|
| `frost_memerr.c` | The driver (GPL-2.0-only OR BSD-2-Clause; `MODULE_LICENSE("Dual BSD/GPL")`) |
| `Kconfig` | `FROST_MEMERR` for an in-tree build. `dkms.conf`'s `BUILD_EXCLUSIVE_CONFIG` repeats its dependencies. |
| `Makefile` | The kbuild file, for a kernel tree and for an external module build (`make -C <kernel build dir> M=$PWD`), which always builds a module |
| `dkms.conf` | The DKMS package `frost-memerr`. Its `PACKAGE_VERSION` is the driver's `MODULE_VERSION`. |

## What it does

X3 delivers a pending ECC report after consumer reset and immediately
polls again. A sticky UE can therefore be reported once in each boot.
Already reported CE counts stay out of the new total. A failed poll may
still deliver fields it obtained before stopping.

At probe the driver reports counts since reset and handles pending errors
before enabling the Linux IRQ and the device's interrupt sources. Probe and
each interrupt read the CE and UE addresses flagged by `STATUS`, clear only
the sampled bits by writing ones (W1C), reread those addresses, then recheck
`STATUS`. If an address changed and its bit is clear, the driver reports both
samples. A capture on or after W1C leaves its bit set for the next interrupt,
even if the address repeated. Each invocation makes at most one clear.

When the CE address changes across W1C and its address bit is pending, the
driver saves the second address. The next interrupt that samples a CE address
reports the saved line first if another line has replaced it. If the addresses
match, the interrupt reports that line once. For example, if the driver reads
A then B and the next interrupt reads C, it queues A in the first invocation
and B then C in the second. If B remains pending, the second invocation queues
only B.

The driver samples counts after the clear and finishes all register reads
before logging. It logs uncorrectable errors at `KERN_CRIT`, corrected errors
as warnings and DDR error responses as errors. Messages are rate-limited.
Count increases can include events already pending for the next interrupt.
The unit provides no atomic snapshot across registers. Addresses and the
latest AXI direction, response code and ID are separate observations, so an
ID can already describe a later transaction than the counts in the log.

Each observed corrected line gets a scrub request even when warnings are
rate-limited. The worker maps its page with `vmap(..., PAGE_KERNEL)` and
performs an `amoadd.d` of zero on each of the line's eight words. FROST
writes even an unchanged AMO result.
On Zicbom systems the driver then issues `cbo.clean` for each cache block
covering the line and an `mb()` before removing the mapping. This writes
the correction back to DDR for fresh ECC. Without kernel or CPU Zicbom
support or a reported block size, the AMOs still run and writeback depends
on cache eviction. Coherent DMA and NIC writes wait for each AMO's atomic window, so
the scrub cannot overwrite a concurrent device write with an older value.
The temporary mapping is writable even when the linear-map alias is not.
Only lines wholly within System RAM with an online `struct page` are touched.
Other addresses, including reserved firmware outside System RAM, are skipped.

An OKAY fill can deliver corrected data. A SLVERR or DECERR read fill leaves
the line out of the cache and raises a precise load access fault (cause 5)
for a CPU load or a store/AMO access fault for the scrub. When Linux receives the synchronous
fault, RISC-V exception table entries on the AMO and `cbo.clean` allow
either instruction to return `-EFAULT`.
The driver stops at the first fault, unmaps the page, logs the physical line
address subject to rate limiting, and counts the request once in
`scrub_skipped`. The worker continues with the next queued line.

An error response interrupts the hart before the load that caused it takes its
fault. The load starts again after the interrupt and is refused again. If that
raised another interrupt, the load would never reach its fault. The handler
therefore masks the uncorrectable and AXI error kinds in `IRQ_EN` before it
clears `STATUS`. The repeated load then faults: a user program gets `SIGSEGV`,
and the patrol skips the line. Such a load usually counts two error responses.

Delayed work enables the masked kinds 10 ms after the handler ends. This gives
the load time to run again, and it limits repeated failures to about 100
interrupts per second. A program that does not run within the delay can be
interrupted once more. While the kinds are masked, the unit goes on counting
and keeps their `STATUS` bits. The driver logs those errors when it enables
the kinds, but only the latest uncorrectable address is available then.
Corrected errors stay enabled, so their messages and scrubs are not delayed.

Only a line that completes all eight AMOs and any required cache cleans
counts in `scrubbed_lines`. A failed dirty writeback can stop the hart
without a recoverable exception. The driver cannot recover from that stop.

The unit retains only the latest address of each kind. An address overwritten
before the driver samples it is lost. Same-address repeats before
W1C or between a saved readback and the next sample can coalesce. The X3
reader captures at most one corrected-error address per poll interval, and
some reports have no address. Preserving every capture would require hardware
buffering or backpressure. The driver queues up to 64 observed addresses.
A full queue, an unsafe address, a failed temporary mapping, or a faulted
scrub increments `scrub_skipped`. Unobserved captures cannot be counted as
skipped scrubs.

A delayed work item patrols System RAM with one 8-byte
`copy_from_kernel_nofault` read per 64-byte line through the linear map.
An L2 miss fetches the whole line and lets the DDR controller check its ECC.
An L2 hit does not check DDR again. Unmapped pages are tolerated, and pages
without an online `struct page` are not read. A batch attempts at most 4096
lines, yields between pages, and stops at a time limit checked after each
page. Corrected errors found by patrol use the same interrupt and scrub path.

The read-only module parameter `patrol_seconds` sets the target time for a
full pass. Its default is `86400` (one day); `0` disables patrol. Work is
spread over the pass, with smaller batches at low rates. Scheduling and the
batch limits can make a fast requested pass take longer. Set the parameter
when loading the module, for example `modprobe frost_memerr patrol_seconds=3600`.
Reload the module to change it. Removal masks the unit and disables its
Linux IRQ before cancelling work, so a pending interrupt cannot queue a
scrub after cancellation. It masks the unit again after cancelling the work
that enables the kinds. Removal counts a saved CE awaiting the next
interrupt as a skipped request and leaves the hardware status pending for
the next probe.
The device's sysfs attributes have already been removed when this count
is updated.

The device's sysfs directory,
`/sys/bus/platform/drivers/frost_memerr/40021000.memory-controller/`, holds
read-only attributes:

| Attribute | Contents |
|---|---|
| `ecc_active` | 1 if a board's ECC reader is active (on the X3: polling, with checking on) |
| `ecc_polls` | Successful ECC polls. The X3 reader normally waits 262,144 CPU clocks between polls. |
| `ce_count`, `ue_count` | Corrected errors, and uncorrectable errors the reader reported |
| `axi_read_errors`, `axi_write_errors` | DDR error responses to the cache hierarchy's reads and writes |
| `ce_addr`, `ue_addr` | The physical address of the 64-byte line of the latest error of each kind with a captured address |
| `scrubbed_lines` | Line scrubs completed, including debugfs requests |
| `scrub_skipped` | Skipped or faulted scrub requests, including the self-test's deliberate MMIO request |
| `patrol_lines` | Successful patrol reads, one per line |
| `patrol_passes` | Completed traversals of System RAM, including lines whose read was skipped or faulted |

The five hardware counters start at the unit's reset and saturate at
`4294967295` until reset. On reaching the limit, a count increase gives
only a lower bound. Further sticky error indications still produce
rate-limited notices without an exact delta. A saturated `ecc_polls` leaves
reader liveness unknown even if `ecc_active` is 1. Neither W1C nor reloading
the driver resets hardware counts. The four software counters start at
driver probe and reset on reload.
The X3's controller captures one corrected-error address per poll interval,
and one uncorrectable-error address until its UE status is cleared over JTAG.
Each uncorrectable read the CPU makes also returns an error response, which
`axi_read_errors` counts.

## debugfs

With debugfs mounted at `/sys/kernel/debug`, the driver provides two files in
`frost_memerr/`. Root can write a physical address to `scrub`. The driver
rounds it down to a 64-byte line and scrubs it synchronously. A skipped request
returns `ENXIO` for an address outside eligible RAM, `ENOMEM` for a failed
mapping, or `EFAULT` for a synchronous AMO or cache-clean fault. Scrubbing requires an RV64
kernel with an MMU. Other builds return `EOPNOTSUPP` for the atomic operation.

```bash
echo 0x80200000 > /sys/kernel/debug/frost_memerr/scrub
cat /sys/kernel/debug/frost_memerr/selftest
```

Reading `selftest` allocates a page, fills a pattern, scrubs all its lines
through the physical-address path, and checks that the pattern survived.
It also requires the unit's own MMIO address to be rejected. It prints exactly
`FROST_MEMERR_SELFTEST_PASS` or `FROST_MEMERR_SELFTEST_FAIL`. On the pinned
kernel's 4 KiB pages, a successful run adds 64 scrubbed lines and one skipped
request. This tests the software path without injecting an ECC error.

In the FROST image, run
`pytest -m slow tests/test_frost_memerr_driver.py` to boot the pinned Debian
kernel on QEMU with each of two test modules. The first maps a valid RAM
request to an unbacked physical page to fault the actual AMO, checks the
worker's next request and the debugfs error, and races successful scrubs with
a writer. It also issues `cbo.clean` on an unmapped virtual address to exercise
its exception table entry. QEMU checks translation for this instruction
without requiring a bus transaction. The second module binds the driver to a
software model of the unit. It checks that a refused read reaches its fault
after one interrupt. Reads refused on another CPU must also reach it while the
driver is removed and bound again.

The simulation program `sw/apps/memerr_test` checks the same order in the
hardware. The DDR model refuses a load while the unit's interrupt is enabled.
The program's handler makes the driver's register accesses. With the mask the
load faults after one interrupt, and without it each interrupt restarts the
load. Run it with `./scripts/frost.py cocotb memerr_test`.

The simulation program `sw/apps/ecc_scrub_test` runs from BRAM and tests the
writeback mechanism. The DDR model returns SLVERR on writes of its test line,
`AXI_WR_ERRS` counts those writes, and a failed writeback stops the CPU. A
clean read followed by eviction produces no write. Eight AMO no-ops preserve
the data and leave the line dirty. The following `cbo.clean` forces exactly
one write without eviction, which the bench checks at the fatal stop. Run it with
`./scripts/frost.py cocotb ecc_scrub_test`.

## In the FROST test initramfs and the hardware regression

`../debian_kernel.py module` builds the driver against the pinned Debian
kernel's headers, and `../debian_kernel.py initramfs` adds the module and a
boot script that loads it and prints `FROST_MEMERR_MODULE_PASS <release>`. See
[Driver modules](../README.md#driver-modules). The hardware regression's
`linux_boot` stage builds the module, installs it in the NFS root's
`/usr/local/bin`, loads it after login with `patrol_seconds=10`, and runs the
debugfs self-test. It requires its pass line, the expected scrub counters,
advancing patrol reads, and a full patrol pass within 150 one-second waits.
On X3 the ECC reader must be active with an advancing, unsaturated poll
count. A saturated final sample fails the liveness check as unknown. On
VCU118 the stage requires no CPU-visible ECC reader activity. All four
hardware error counts must be zero on both boards. The stage reloads the
module at the default daily rate and checks that the device's
`patrol_lines` attribute is readable again before continuing.

## As a DKMS module

As root on the board, from a checkout of this repository:

```bash
kernel_release=$(uname -r)
apt install dkms "linux-headers-$kernel_release"
dkms add linux/frost-memerr
ver=$(sed -n 's/^PACKAGE_VERSION="\(.*\)"$/\1/p' linux/frost-memerr/dkms.conf)
dkms build "frost-memerr/$ver" -k "$kernel_release"
dkms install "frost-memerr/$ver" -k "$kernel_release"
```

udev can load the module at boot from the device tree's node. The module
is optional in the initramfs. The [NFS root setup](../../docs/ubuntu_nfsroot.md#build-drivers-and-initramfs)
uses the same DKMS workflow for Ubuntu and Debian.

## Changing the driver

- Bump `MODULE_VERSION` in `frost_memerr.c` and `PACKAGE_VERSION` in
  `dkms.conf` together whenever the driver changes.
  `tests/test_frost_memerr_driver.py` checks that they match, compares the
  register map with the unit and `sw/lib/include/memory_error.h`, and replays
  captures and counter saturation against the driver's probe and IRQ paths.
  The fixture also covers failure to register probe cleanup, a corrected
  error after the previous interrupt cleared all pending bits, and a
  pending interrupt during removal. A refused load is followed by a corrected
  error, removal or reload while its kinds are masked. The handler runs on
  another CPU than removal or the delayed work, in every order of their
  register accesses.
- Follow the kernel's coding style: run the kernel's
  `scripts/checkpatch.pl --no-tree -f` on changed files. The repository's C
  formatter and license-header hooks skip this directory.
