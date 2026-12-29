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

# `frost_net10g`: the NIC's Linux driver

`frost_net10g` drives both the 10GBASE-R NIC and the VCU118's 1G RJ45 port.
Both use the `frost,net10g` device-tree binding. The driver is an out-of-tree
module for Debian. DKMS rebuilds it for each installed kernel with matching
headers, and `debian_kernel.py` builds it for the FROST test initramfs. The
[NIC hardware reference](../../hw/rtl/peripherals/nic/README.md) covers the
registers, descriptors, interrupts, and reset behavior.

On hardware advertising `ABI_CTRL.EXTENDED_SUPPORTED`, the driver requests a
64-bit coherent/streaming DMA mask and selects extended mode after each NIC
reset. It posts full 64-bit buffer addresses in the extended 16-byte
descriptor layout and programs each ring base with one aligned 64-bit MMIO
store. The completion word is then word 3 rather than legacy word 2. If the
hardware or the kernel DMA API does not support that mode, the driver keeps
the reset-default legacy descriptor layout and a 32-bit DMA mask. The
hardware still rejects descriptors outside its configured DDR aperture;
the kernel's memory map must describe only installed usable RAM.

Offloads, reported by `ethtool -k <interface>`:

| Feature | `ethtool -k` line | What the hardware does |
|---|---|---|
| Scatter-gather | `scatter-gather: on`, `tx-scatter-gather: on` | A frame is a chain of descriptors, one per skb segment, so the stack hands over fragments without copying them |
| TX checksum | `tx-checksum-ip-generic: on` (`NETIF_F_HW_CSUM`) | For a non-GSO `CHECKSUM_PARTIAL` packet, hardware needs an even start and an even, nonzero checksum offset, each at most 254 bytes. The driver encodes them in the first descriptor and uses `skb_checksum_help()` when hardware cannot handle the request. |
| RX checksum | `rx-checksumming: on` | The NIC reports the sum of the frame after the Ethernet header and the driver sets `CHECKSUM_COMPLETE` |
| RX copybreak | `ethtool --get-tunable <interface> rx-copybreak`, `ethtool --set-tunable <interface> rx-copybreak N` | Frames of at most N bytes, including the Ethernet header, are copied into a small skb so their RX fragment can return to the pool immediately. The default is 256, the range is 0 to 1024, and 0 disables copying. Changes take effect while the interface is up |
| TCP segmentation | `tcp-segmentation-offload: on`, `tx-tcp-segmentation: on`, `tx-tcp6-segmentation: on` | One parameter descriptor and one frame of up to 64 KB become MSS-sized segments with exact headers; the driver seeds the checksum with the pseudo-header sum without the length and sends skbs the stage cannot take (tunnels, headers over 160 bytes) to software GSO |
| Interrupt moderation | `ethtool -c`, `ethtool -C <interface> rx-usecs N rx-frames N tx-usecs N tx-frames N` | The NIC uses a delay and a completion count per direction. A delay of 0 interrupts on the first completion. A count of 0 disables the count threshold. `tx-frames` counts successful descriptor status writes, including `PARAM` and each scatter-gather descriptor. With `tx-frames 2`, one packet with two descriptors can reach the threshold. |
| 64-bit DMA | `highdma: on` | Extended descriptor layout (when the hardware offers it) |
| Ring sizes | `ethtool -g`, `ethtool -G <interface> rx N tx N` | Power-of-two RX and TX rings from 64 to 4096 entries (default RX 4096, TX 512); other sizes round up, and a running interface is closed and reopened with the new rings |
| Flow control | `ethtool -a`, `ethtool -A <interface> rx on tx on` | IEEE 802.3x PAUSE on both ports. With `rx on`, the transmitter stops for the pause time of a received frame. With `tx on`, the MAC sends PAUSE when RX occupancy reaches the high mark, schedules a refresh at half the advertised pause time and sends release at or below the low mark. Transmission waits for a frame boundary (see the [NIC refresh limits](../../hw/rtl/peripherals/nic/README.md#registers)). In 8-byte words, the default low mark is the limit divided by four and rounded down. The default high mark is the limit minus that quarter, capped at four words below the limit. The MAC consumes and counts incoming PAUSE frames (`rx_pause_frames`). Autoneg is off. Requires `ABI_CTRL` bit 5. |
| RX FIFO size | `devlink dev param set platform/<dev> name rx_fifo_bytes value N cmode runtime` | The NIC's RX ingress FIFO limit in bytes, in multiples of 8 from 64 to the built depth. The default is the built depth (64 KiB in the SoC). The FIFO writer reports full two 8-byte words below the limit. At a limit of 64 bytes, the writer stops at six words and automatic PAUSE requests start at four words with `tx on`. `devlink dev` lists the device name. A running interface is closed and reopened with the new limit, as for ring sizes. Absent on hardware without `RX_FIFO_LIMIT` |
| Hardware statistics | `ethtool -S` | The NIC's 64-bit counters (frames, bytes, filtered, truncated, descriptor errors, aborts, MAC overflow, bad frame, bad FCS, PCS bad blocks, TX drops, descriptor-starved overflows, GMII preamble and error diagnostics, PCS status events, and PHY management samples); see the hardware reference for names and offsets. Unsupported counters read zero. The RESET at each open clears them |
| Loopback | `loopback: off` | MAC or PMA loopback, changed only while the interface is down |

GMII error statistics describe the receiver state at each enabled byte cycle:

| Counter | Name | Meaning |
| --- | --- | --- |
| 16 | `rx_gmii_preamble_drop` | Frames rejected before the SFD, once when entering WAIT_END |
| 17 | `rx_gmii_rx_er` | RX_ER bursts with RX_DV high in DATA, after accepting the SFD |
| 21 | `rx_gmii_er_preamble` | RX_ER bursts with RX_DV high while seeking the SFD in IDLE or PREAMBLE |
| 22 | `rx_gmii_er_carrier_ext` | RX_ER bursts with RX_DV low, including carrier extension and false carrier |
| 23 | `rx_gmii_short_ifg` | RX_DV rises after fewer than 12 idle byte times; legitimate receive-path gap shrinkage also counts |
| 24 | `rx_gmii_preamble_er_accepted` | SFDs accepted after tolerating one errored 0x55; zero in production strict mode |

Counters 17 and 21 omit bursts while WAIT_END discards a frame already rejected
before its SFD. A burst is a rising edge of the qualified RX_ER condition, not
a count of errored bytes. All these GMII statistics are zero on the 10G port.

The DP83867 PHY exposes no FCS error count. The `phy_fcs_last` and
`phy_fcs_sum` statistics are reserved and read zero, preserving their names
and positions in `ethtool -S`. Use `rx_mac_bad_fcs`, the MAC's own received
FCS-error counter, to diagnose frame-check failures.

Scatter-gather is offered only when `ABI_CTRL` bit 6 identifies hardware that accepts descriptor
chains; older hardware receives linear packets. TX completion and reset release each mapping
at its final descriptor piece, using the matching single-buffer or page DMA unmap operation.
TCP segmentation also requires bits 3 and 4. Packets with IPv4 options or IPv6 extension
headers use software segmentation so source routes retain their final-destination
checksum seed. The driver
requires the full IP and TCP headers in the linear part of the skb and sends short,
malformed or split headers to software segmentation. It makes the fixed TCP header
writable before changing the checksum seed.

On each open the driver programs `TICK` from the NIC node's `clock-frequency` before
setting the interrupt moderation delays. It rounds to the nearest whole number of
cycles per microsecond, with a minimum of one. A missing or zero frequency produces
a warning and leaves the hardware default in place.

The checksum features appear when `ABI_CTRL` bit 3 (checksum offload supported) reads one,
and the driver sets bit 2 at each open so the NIC reports the RX checksum. `ethtool -K
<interface> rx off tx off sg off` turns each off for comparison; `rx` and `tx` take effect
on the next packet without reopening.

The driver has no module parameters. Use `ethtool -G` for ring sizes and the
devlink runtime parameter for FIFO bytes. Hardware without the FIFO-depth
register keeps its hardware limit; the driver omits that devlink parameter.

Accepted writes to the FIFO limit and PAUSE control are readable immediately.
A busy mailbox defers delivery of the latest settings to the MAC. The driver
may need to retry RX enable during open until the MAC has applied them.

The default RX descriptor ring occupies 64 KiB (4096 entries of 16 bytes), with
4095 descriptors available for posting. At MTU 1500 with 4 KiB pages, its
posted buffers occupy 8 MiB, plus descriptor and page-pool bookkeeping.
The TX descriptor ring occupies 8 KiB at its default 512 entries.
With the Debian kernel's 17-fragment limit, the driver stops TX below 28 free
descriptors and wakes it when completions bring the free count to 56. Even
the minimum 64-entry ring has 63 usable slots. On kernels with a larger
fragment limit the wake threshold is capped at the usable ring capacity.

The standard Linux interface statistics count all good RX descriptors,
including packets subsequently dropped because the host could not allocate
an skb. Those allocation failures increase `rx_dropped`. Successful TX
counts include each segmented frame's header and any MAC padding, excluding
the FCS. These software statistics differ from the NIC counters above.

RX buffers come from a DMA-mapped page pool. At MTU 1500, two buffers share
one page; smaller MTUs can fit more. Buffers too large to share use a whole
allocation of one or more pages. Each skb accounts for its allocated
fragment, including padding returned by the pool, and the page is recycled
after all its fragments return. MTU changes require the interface to be
down. Skbs held across a close return to their original pool.

The driver syncs received data before reading it when `dma_dev_need_sync()`
requires it. The pool syncs the whole allocation for the device after the
last fragment returns. The coherent NIC's direct DMA mappings need no cache
maintenance; descriptor ordering uses DMA barriers on every platform.

## Recovery after a MAC restart

Losing RX or TX READY clears that direction's enable and drops hardware
carrier. Linux may already report carrier down. The first NAPI poll
starts a periodic check of `CTRL` on each open interface. Delayed work
runs every 100 ms and a LINK event prompts an immediate check. Only
LINK determines carrier.

Each check makes at most one write to restore missing enables whose READY
bits are set. RX can still refuse its enable until the MAC acknowledges
the replayed FIFO and pause settings. The driver reads `CTRL` back and
counts a recovery only if at least one missing enable took effect. While
carrier is up, the rate-limited log names the directions restored by that
write. Any remaining disabled direction gets another chance at the next
check, even on an idle link.

The NIC resumes at the retained HEAD in each ring. Posted buffers and
their DMA mappings keep their owners. Closing, reconfiguring or removing
the interface stops the checks synchronously before resetting the rings.
A completing NAPI poll can unmask interrupts only while the interface
is running in the generation that started the poll.

### Diagnosing carrier loss

`ethtool -d <interface> raw on` reads seven native-endian 32-bit words in
register dump version 1. The order is `LINK`, `PHY_CTRL`, `STATUS`,
`PHY_STATUS`, `CTRL`, `IRQ_STATUS`, `IRQ_MASK`. These are successive reads.
They leave interrupt status and counters intact and omit DMA addresses.

Compare `LINK` bit 8 with Linux carrier. If the hardware reports carrier
while Linux does not, check the LINK interrupt (bit 3) and its mask.
With hardware carrier low, check the READY bits in `STATUS[5:4]` and the
clocks, block lock, BER, faults and TX readiness in `LINK`. A block lock
can persist through a fault. The transceiver retries on missing lock.
`PHY_CTRL` records the requested loopback mode. Read the counters before
closing the interface because RESET clears them.

## Driver files

| File | Contents |
|---|---|
| `frost_net10g.c` | The driver (GPL-2.0-only OR BSD-2-Clause; `MODULE_LICENSE("Dual BSD/GPL")`) |
| `Kconfig` | `NET_VENDOR_FROST` and `FROST_NET10G` for an in-tree build of this directory. `dkms.conf`'s `BUILD_EXCLUSIVE_CONFIG` repeats its dependencies. |
| `Makefile` | The kbuild file, both as `drivers/net/ethernet/frost/Makefile` in a kernel tree and for an external module build (`make -C <kernel build dir> M=$PWD`), which always builds a module |
| `dkms.conf` | The DKMS package `frost-net10g`. Its `PACKAGE_VERSION` is the driver's `MODULE_VERSION`. |

## In the FROST test initramfs

`../debian_kernel.py module` builds the driver against the pinned Debian
kernel's headers, and `../debian_kernel.py initramfs` adds the module and a
boot script that loads it. See [Driver modules](../README.md#driver-modules).

## As a DKMS module on Debian

Debian's kernel does not include this driver. Install it with DKMS so that
kernel updates rebuild the module whenever their headers are installed.

As root on the board, from a checkout of this repository:

```bash
kernel_release=$(uname -r)
apt install dkms "linux-headers-$kernel_release"
dkms add linux/frost-net10g
ver=$(sed -n 's/^PACKAGE_VERSION="\(.*\)"$/\1/p' linux/frost-net10g/dkms.conf)
dkms build "frost-net10g/$ver" -k "$kernel_release"
dkms install "frost-net10g/$ver" -k "$kernel_release"
```

For a riscv64 root tree on another machine, steps 1 and 3 of the
[NFS-root guide](../../docs/debian_nfsroot.md) run these commands through
`chroot`.

`ls /lib/modules` lists the installed kernel versions, and `uname -r` on the
board names the running one; without `-k`, DKMS builds for the running
kernel. `dkms add` copies the directory to `/usr/src/frost-net10g-<version>`.
DKMS installs `/lib/modules/<version>/updates/dkms/frost_net10g.ko.xz` and
runs `depmod`. To install the pinned Debian 13 `trixie-backports` kernel and
headers together, enable `trixie-backports` and pass `-t trixie-backports`
with the matching `linux-image-*`, `linux-headers-*`, and `linux-kbuild-*`
packages as in step 1 of the [NFS-root guide](../../docs/debian_nfsroot.md).

The module's `of:N*T*Cfrost,net10g` aliases let udev load it when the kernel
finds the NIC's device-tree node. Loading it taints the kernel as out-of-tree
and, unless the module is signed with a key the kernel trusts, unsigned
(`OE`). Its license adds no taint.

### An NFS root needs the module in the initramfs

Debian's kernel builds its NFS client as a module and has no `ip=`
autoconfiguration, so it mounts an NFS root from its initramfs
(initramfs-tools, `boot=nfs`), and that initramfs must carry this driver.
initramfs-tools' default `MODULES=most` picks network drivers by directory
(`drivers/net`), which leaves out DKMS's `updates/dkms`, so list the module:

```bash
echo frost_net10g >> /etc/initramfs-tools/modules
update-initramfs -u -k "$(uname -r)"
```

Kernel updates then carry the module into each new initramfs. apt unpacks a
new kernel and its headers before configuring either, so the kernel's hooks
build the module before the initramfs. Check with
`lsinitramfs /boot/initrd.img-<version> | grep frost_net10g`. If a kernel's
headers arrive in a later apt run than the kernel, DKMS builds the module only
then, after that kernel's initramfs was made; run
`update-initramfs -u -k <version>` again. The Linux preflight of
`hw_regression.py` unpacks the initramfs's early section and first compressed
archive with `unmkinitramfs`, reads every unpacked `frost_net10g` copy with
`modinfo -F version`, and requires every copy to match `MODULE_VERSION`; the
Linux stage then checks the loaded module's `/sys/module/frost_net10g/version`
after boot before the network test, so a driver change needs a matching version
bump.

### Upgrading the package

The loaded module version is available at `/sys/module/frost_net10g/version`;
`modinfo -F version frost_net10g` reports the installed module's version.

DKMS keeps each `PACKAGE_VERSION` as a separate package. To move to a new
version, remove the old one, add and install the new one as above, and
rebuild the initramfs images, which DKMS leaves alone:

```bash
dkms remove frost-net10g/<old version> --all
rm -r /usr/src/frost-net10g-<old version>
# dkms add, build and install the new version as above, then:
update-initramfs -u -k all
```

## Changing the driver

- Keep one source that builds for every Debian kernel you deploy. The driver
  selects the `get` and `validate` callbacks independently from their types in
  `struct devlink_param` so it also handles backports. Test against each target
  kernel's headers with `dkms build`. CI covers only the pinned kernel.
- Bump `MODULE_VERSION` in `frost_net10g.c` and `PACKAGE_VERSION` in
  `dkms.conf` together whenever the driver changes.
  `tests/test_frost_net10g_driver.py` checks that they match and that the
  driver, its DKMS packaging, and the module build agree.
- Update the `FROST_DRIVER_VERSION` result in the
  [Linux console fixture](../../tests/fixtures/x3_linux_boot_console.log) to
  match the driver. Preserve the terminal escapes and CRLF line endings.
- Follow the kernel's coding style: run the kernel's
  `scripts/checkpatch.pl --no-tree -f` on changed files. The repository's C
  formatter and license-header hooks skip this directory.
- If Debian moves to a newer kernel series, rebuild the module against its
  headers (`dkms build`) before relying on it. Within a series, kernel updates
  rebuild the same source.
