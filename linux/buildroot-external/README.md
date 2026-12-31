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

# FROST Buildroot external tree (`BR2_EXTERNAL`)

This external tree uses Buildroot 2026.08.1 to build FROST's OpenSBI firmware
and a small BusyBox/musl test userspace. It packs them with Debian's pinned
kernel and the FROST NIC and memory error modules. Buildroot compiles no
kernel here. At boot, the test initramfs loads both modules and runs FROST's
userspace stress tests before the login prompt.

For the boot interface, memory map, and kernel requirements, see the
[Linux reference](../README.md). For a full system, see the
[Ubuntu guide](../../docs/ubuntu_nfsroot.md) or the
[Debian guide](../../docs/debian_nfsroot.md).

## Layout

| Path | Purpose |
| --- | --- |
| `external.desc`, `external.mk`, `Config.in` | Buildroot external-tree registration |
| `configs/frost_rv64_defconfig` | OpenSBI and the musl test userspace, built with the Bootlin riscv64 `lp64d` toolchain |
| `package/frost-stress/` | Boot stress, signal-return, ISA-discovery, Supm pointer-masking, and NIC loopback programs |
| `board/frost/busybox-mmu.fragment` | BusyBox configuration (statically linked) |
| `board/frost/rootfs-overlay-mmu/` | Startup scripts and login configuration |
| `board/frost/post-image-mmu.sh` | Builds the firmware, stages Debian's kernel and driver modules, and packs the images |
| `board/frost/frost_boot_image.py` | Packs firmware, kernel, device tree, and optional initramfs for the JTAG loader |
| `board/frost/frost,net10g.yaml` | NIC device-tree binding |
| `board/frost/frost,memory-error.yaml` | Memory error unit device-tree binding |

## Toolchain

Buildroot and the Docker image use Bootlin's 2026.08-1 bleeding-edge
musl bundle, with GCC 16.2.0 and Linux 6.12 userspace headers.

Initialize the submodules before a native build. The defconfig's toolchain
URL and the hash in `patches/toolchain-external-custom/` must name the same
Bootlin musl archive as the Dockerfile. After changing Buildroot or the
compiler, use a fresh output directory or clean and fully rebuild the
existing one.

## Build

From the repository root, build in a separate output directory:

```bash
./scripts/frost.py run make -C linux/buildroot O=/workspace/linux/build-mmu \
  BR2_EXTERNAL=/workspace/linux/buildroot-external frost_rv64_defconfig
./scripts/frost.py run make -C linux/buildroot O=/workspace/linux/build-mmu \
  BR2_EXTERNAL=/workspace/linux/buildroot-external
```

The first build downloads the external toolchain. Outputs land in
`linux/build-mmu/images/`:

| File | Purpose |
| --- | --- |
| `Image-debian` | Flat, uncompressed Debian kernel |
| `rootfs-frost.cpio` | Test initramfs with the NIC and memory error modules and their startup scripts |
| `rootfs.cpio` | Base BusyBox/musl initramfs, uncompressed |
| `fw_jump.bin` | OpenSBI firmware |
| `frost.dtb` | Device tree, generated for the selected clock and memory size |
| `sw.mem` / `sw.txt` | Low-BRAM boot shim |
| `sw_ddr.mem` / `sw_ddr.txt` | DDR image containing firmware, kernel, device tree, and initramfs |

## Packing the images for a board

The loader builds any missing component and packs the images for the board's
clock and DDR size:

```bash
./fpga/load_software/load_software.py x3 linux_boot
```

The packer selects matrix names from the vector width and effective Zvvm
switches. Pass `FROST_LINUX_ZVVM=0` to omit the names when preparing a
Linux boot image for an older vector configuration.

It sets `FPGA_CPU_CLK_FREQ` and `FROST_LINUX_MEM_SIZE` (1 GiB on X3). A
standalone build derives the clock from `FROST_LINUX_BOARD` (default
`x3`) and `FROST_LINUX_VECTOR`. VCU118 uses 200 MHz for scalar builds and
100 MHz for vector builds. Standalone images default to 64 MiB of DDR.

```bash
./scripts/frost.py run make -C sw/apps/linux_boot
```

For a distribution NFS root, give the export and its matching kernel and
initramfs. The example uses Debian's raw Image. [Ubuntu setup](../../docs/ubuntu_nfsroot.md#extract-the-ubuntu-kernel-image)

```bash
FROST_LINUX_NFSROOT=192.0.2.1:/srv/nfs/debian \
FROST_LINUX_KERNEL=/srv/nfs/debian/boot/vmlinux-<version> \
FROST_LINUX_INITRD=/srv/nfs/debian/boot/initrd.img-<version> \
  ./fpga/load_software/load_software.py x3 linux_boot
```

Use absolute paths; under `./scripts/frost.py run` they must be inside
`/workspace`, where the checkout is mounted. `FROST_LINUX_IP` sets the
kernel's `ip=` (default `dhcp`) and `FROST_LINUX_MAC` sets the primary 10G
port's MAC address in a generated tree. Use a unique MAC for each interface
on a shared network. The [NFS root options](../README.md#nfs-root) describe
the derived VCU118 RJ-45 address and the kernel's NFS requirements.

To load images built elsewhere, stage both image formats for BRAM and DDR
and set `FROST_LINUX_PREBUILT=1`. The Makefile uses the `.mem` files and
the JTAG loader reads the `.txt` files.

```bash
image_dir=/path/to/packed-images
cp "$image_dir"/{sw.mem,sw.txt,sw_ddr.mem,sw_ddr.txt} sw/apps/linux_boot/
FROST_LINUX_PREBUILT=1 ./fpga/load_software/load_software.py x3 linux_boot
```

The loader's clean step keeps the staged files and the build skips Buildroot.
The loader checks the DTB at the address passed by each staged BRAM shim.
Use images that match the board, enabled hart's vector configuration, clock
and DDR capacity.

## The kernel and the driver modules

[`debian_kernel.py`](../debian_kernel.py) fetches and verifies the pinned
Debian kernel, builds the [NIC](../frost-net10g/README.md) and
[memory error](../frost-memerr/README.md) modules against its headers, and
adds the modules to the test initramfs. The [kernel](../README.md#kernel) and
[module](../README.md#driver-modules) sections of the Linux reference describe
its commands.

The base `rootfs.cpio` must contain `/usr/bin/frost_stress`. In a layered
archive, every spelling of that path must name a regular file with the
`FROST_COUNTERS` marker. A later archive can replace an earlier member.

`make -C sw/apps/linux_boot` rebuilds the composed test initramfs when
`FROST_NET10G_MODULE` or `FROST_MEMERR_MODULE` is set or cleared, its
path changes, or the named module's contents change.

CI builds these images and boots them under QEMU. With the NFS and image
overrides unset, `fpga/linux_boot_soak.py` repeatedly boots the test image on
X3 and scalar VCU118. The `linux_boot` stage in `hw_regression.py` boots
Debian from NFS with this tree's OpenSBI. RTL simulation does not boot Linux.

## Test programs

| Program | Purpose |
| --- | --- |
| `frost_stress` | Boot-time stress of signals, process and memory operations, futexes, and atomics; prints `FROST_USERSPACE_STRESS_PASS` or `FROST_USERSPACE_STRESS_FAIL` |
| `frost_stress --counters` | Runs a fixed workload in a child process and reports its cycles and instructions (counted through `perf_event_open` from the child's exec to its exit), the elapsed time, and IPC; replaces `perf stat` in this image |
| `frost_sigprobe [index]` | vDSO signal-return probe. With no index it runs every variant in order. An index selects one variant by number. |
| `frost_isa_probe` | Queries the ISA extensions the kernel exposes through the live device tree, `/proc/cpuinfo`, `riscv_hwprobe`, `AT_HWCAP`, and `prctl`, checks that the two device tree ISA properties agree on Zfbfmin, Zvfbfmin and Zvfbfwma and their prerequisites, and runs the matching discovery and register-state verification matrix (`FROST_ISA_PROBE` / `FROST_ISA_PROBE_SUMMARY`) |
| `frost_supm_probe` | Verifies Supm discovery (`riscv_hwprobe` and `/proc/cpuinfo`), enables user pointer masking through `prctl(PR_SET_TAGGED_ADDR_CTRL)` at PMLEN 7 and 16, exercises tagged loads, tagged stores, and syscall untagging, and verifies `SIGSEGV` faults on tagged loads and stores once tagging is disabled (`FROST_SUPM_PROBE` / `FROST_SUPM_PROBE_PASS`) |
| `frost_nettest` | Driver loopback test; an optional interface argument selects the NIC. Prints `FROST_NET_LOOPBACK_PASS` or `FROST_NET_LOOPBACK_FAIL <reason>` and leaves the interface down with loopback disabled |

`frost_nettest` opens the interface's sysfs directory, packet and error
counters, and carrier before taking the link down. Reads seek those open
files to offset zero, so they do not traverse an NFS root during loopback.
When the root uses the tested interface, run a static copy from tmpfs and
open any files needed to restore the interface before starting the test.
The NFS-root stage drops dentry and inode caches before the test and sets
`FROST_NETTEST_EXPIRE_NFS_CACHE=1`. This holds the interface down for 65 seconds
before the first counter read, exceeding NFS's default directory attribute
cache lifetime. The stage checks a root write, sync and removal after
restoring MTU, flags and IPv6.

With loopback enabled, two consecutive carrier reads must succeed. On a
five-second timeout the test dumps the NIC link registers and receive
counters before taking the interface down. It watches carrier for another
30 seconds and reports the first late rise measured from the original
wait. A late rise or a diagnostic read error leaves the timeout verdict
unchanged. The test skips this check while loopback is disabled.

On an NFS root the kernel may send frames of its own while the interface is
looped back, typically ARP requests for the server about once a second. They
pass through the NIC like test frames. The test captures traffic on a second
packet socket and checks the idle intervals and verified traffic bursts.
The transmit packet delta, plus drops in a window that takes the link down,
must equal the test frames plus the captured kernel transmissions. The receive
packet delta must equal the test frames plus the captured kernel receives.
Each kernel frame expected by the receive filter must come back exactly once with the bytes it was sent with, up to the
MAC's padding. The test also fails on unsolicited frames, test frames from
other windows and capture drops. The receive filter accepts broadcast,
multicast and the interface's own address. A frame for another station, such
as a TCP segment to the server, counts as sent and must not come back. In
the idle interval that takes the link down,
a kernel frame that does not come back is accounted for only if the driver
counted it in `tx_dropped`. Idle intervals send no test frame and must not
move the error counters. A checked window fails on more than 16 outgoing
kernel frames, an outgoing frame larger than the MTU plus headers allows,
or an unmatched return when an outgoing frame has a partial checksum. If
the capture socket cannot be opened, the test says so and an idle interval
may count no frame at all.

Before each window's verdict the test prints two `foreign frame` lines for
each frame that is not one of its own frames of that window, up to 12 per
window. The first gives the direction, length, addresses and ethertype; the
second decodes ARP, IPv4 with TCP, UDP or ICMP, or names a stale, duplicate or
other-run test frame. A `kernel frames` line reports kernel frames it
accounted for, and a `capture` line gives the window's counts and the
socket's drops. `frost_nettest --selftest` checks the decoder and the
accounting on synthetic frames.

At MTU 1500 the test queues 600 frames before receiving them, with lengths
of 60, 255, 256, 257, 1023, 1024, 1025 and 1514 bytes. It checks their contents
and order across RX ring refills, including both sides of the driver's default
copybreak threshold. It then selects MTU 9000 for short, full-size and jumbo
frames, queued bursts, and a close with traffic outstanding. The test reports
the drain burst counts separately and skips capture accounting while loopback
is off. Any change in the RX or TX error counter during the loopback-on
intervals fails the test.

`fpga/linux_boot_soak.py` fails a boot that passes the stress test but
reports `counters=unavailable`; see
[counter access](../README.md#counters-and-mcounteren).

## Notes

- Customize userspace in `busybox-mmu.fragment` and `rootfs-overlay-mmu/`.
  The test initramfs starts DHCP on the VCU118 RJ-45 NIC when it has no IPv4
  address. The QSFP NIC is available for loopback checks. `frost_nettest` uses packet
  sockets.
- Buildroot does not notice an edited package source. After changing
  `package/frost-stress/src/`, rebuild with `frost-stress-rebuild` and
  regenerate the images; the `sw/apps/linux_boot` Makefile does both
  automatically. The hardware regression builds its own static copies of
  these programs for each configured NFS root.
- A Buildroot output directory records absolute paths, so do not share one
  between Docker and native builds, or between checkouts. Later invocations
  reuse the `BR2_EXTERNAL` saved by the defconfig step.
- After removing packages from the configuration, recreate the output tree.
  Rerunning the defconfig alone leaves the old packages in the rootfs.
- Image packing needs `dtc`. The `frost` image has it; elsewhere, install it
  or set `BR2_PACKAGE_HOST_DTC=y`.
