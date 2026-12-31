# Ubuntu on an NFS root

Ubuntu 26.04 LTS (Resolute Raccoon, riscv64) is the main Linux for FROST.
The loader packs the Ubuntu kernel and initramfs with OpenSBI and a
device tree. The initramfs configures the NIC and mounts an NFS export as
`/`. [Linux reference](../linux/README.md)

Ubuntu 26.04 riscv64 targets RVA23. The vector unit on X3 supplies the V
extension for Ubuntu userspace. X3 lacks the RISC-V hypervisor extension,
so the `kvm` module cannot load. Use [Debian 13](debian_nfsroot.md) for
a scalar image or as the second Linux option.
[Ubuntu RISC-V requirements](https://ubuntu.com/download/risc-v/canonical-built)

The examples use server `192.0.2.1`, board `192.0.2.2` and export
`/srv/nfs/ubuntu`. Use addresses and directories for your network.

## Network and loader requirements

What the board needs from the network:

| Need | Detail |
|---|---|
| Link | An SFP+ 10GBASE-R optic in the X3's DSFP28 cage labelled 2, with fiber to a matching optic on a 10GBASE-R partner: a server NIC port, a switch port, or a media converter running 10G on both ports. The NIC uses lane 1 of that cage (GTY X0Y28), the lane an SFP+ module occupies ([NIC integration](../hw/rtl/peripherals/nic/README.md#integration)). |
| Address | IPv4, which the initramfs configures from the kernel's `ip=` before it mounts the root. Use a static address, or DHCP with a reservation for the board's MAC and an infinite or very long lease: the initramfs takes one lease at boot and nothing renews it. Set the root's resolver separately. |
| MAC | A locally administered address that is unique on the network (`FROST_LINUX_MAC`). Every board defaults to `02:11:22:33:44:55`. |
| NFS server | Linux `nfs-kernel-server` serving NFSv3 over TCP. The initramfs mounts with `vers=3,tcp,hard`, and its klibc `nfsmount` speaks only NFSv2 and NFSv3, so an NFSv4-only server does not work. Export one riscv64 root tree per board, read-write to that board's address, with `no_root_squash`. |
| Firewall | TCP from the board to the server's rpcbind (111), mountd, and nfsd (2049). mountd's port is dynamic unless `port=` is set under `[mountd]` in `/etc/nfs.conf`. |
| apt (optional) | DNS, a route to a distribution mirror or an apt proxy, and a time source: the board has no RTC. |

The loading host needs Vivado, Python, Make, `dtc`, `zstd`,
`unmkinitramfs` (`initramfs-tools-core`), `modinfo` (`kmod`), the
[RISC-V toolchain](tooling.md#shared-risc-v-toolchain), and read access to
the kernel and initramfs files. The loader builds any missing
[firmware or test-image components](../linux/buildroot-external/README.md#build)
itself. Open a UART terminal at 115200 baud, 8N1.

## Build the Ubuntu root

Run these commands on the NFS server as root. Install `mmdebstrap`, the
Ubuntu archive keyring, QEMU user emulation with binfmt support, and the
NFS server. On an older server use `qemu-user-static` with its binfmt
registration.

On Ubuntu, `/usr/share/keyrings/ubuntu-archive-keyring.gpg` comes from
`ubuntu-keyring`. For another server OS, use a trusted Ubuntu machine to
run `apt update` and `apt download ubuntu-keyring` against the
[authenticated Ubuntu archive](https://manpages.ubuntu.com/manpages/resolute/man8/apt-secure.8.html).
Copy the downloaded package to the server and extract it with
`dpkg-deb -x ubuntu-keyring_<version>_all.deb <directory>`. Set `KEY` below
to the extracted `usr/share/keyrings/ubuntu-archive-keyring.gpg`.

```bash
R=/srv/nfs/ubuntu
K=7.0.0-43-generic
V=7.0.0-43.43.1
P=https://ports.ubuntu.com/ubuntu-ports
KEY=/usr/share/keyrings/ubuntu-archive-keyring.gpg

mmdebstrap --architectures=riscv64 --keyring="$KEY" \
  --include=ubuntu-keyring,openssh-server,ca-certificates,dbus,libpam-systemd,systemd-timesyncd \
  resolute "${R:?}" "$P"
: > "${R:?}/etc/apt/sources.list"
cat > "${R:?}/etc/apt/sources.list.d/ubuntu.sources" <<EOF
Types: deb
URIs: $P
Suites: resolute resolute-updates resolute-security
Components: main
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
EOF
chroot "${R:?}" apt-get update
chroot "${R:?}" apt-get install -y --no-install-recommends \
  "linux-image-$K=$V" "linux-modules-$K=$V" "linux-headers-$K=$V" \
  "linux-riscv-headers-7.0.0-43=$V" \
  initramfs-tools=0.151ubuntu1 dkms=3.2.2-1ubuntu1 \
  gcc=4:15.2.0-5ubuntu1 make libc6=2.43-2ubuntu2.9 libc6-dev=2.43-2ubuntu2.9 \
  systemd=259.9-0ubuntu0.1 bash=5.3-2ubuntu1
```

The pinned userspace includes GCC 15.2, glibc 2.43-2ubuntu2.9 and
systemd 259.9-0ubuntu0.1. Use APT's signed indexes for the selected suites.
For a manual archive check, verify the downloaded file from each suite with
`gpgv --keyring "$KEY" InRelease`, check the SHA-256 for its
`main/binary-riscv64/Packages` index,
then check each package against its index entry. If a version has been
superseded, use a signed archive that contains the pin.
[Ubuntu Ports](https://ports.ubuntu.com/ubuntu-ports/dists/)

## Configure the root

Edit the tree as root on the server. With `no_root_squash`, the board sees
those files as root's.

```bash
# R is the directory of the Ubuntu or Debian tree.

# SSH: root logs in with a key only.
install -d -m 700 ${R:?}/root/.ssh
install -m 600 /path/to/key.pub ${R:?}/root/.ssh/authorized_keys
printf 'PermitRootLogin prohibit-password\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n' \
  > ${R:?}/etc/ssh/sshd_config.d/keys-only.conf

# Name. mmdebstrap copied the server's /etc/hostname and /etc/resolv.conf.
echo frost > ${R:?}/etc/hostname
printf '127.0.0.1\tlocalhost\n127.0.1.1\tfrost\n' > ${R:?}/etc/hosts

# Keep the kernel's interface name, eth0: mask udev's predictable naming.
mkdir -p "${R:?}/etc/systemd/network"
ln -sf /dev/null ${R:?}/etc/systemd/network/99-default.link

# A resolver the board can reach; the copy may be a local stub (127.0.0.53).
rm -f ${R:?}/etc/resolv.conf
echo 'nameserver <resolver-ip>' > ${R:?}/etc/resolv.conf

# A time source the board can reach. Without an RTC, the initial clock can
# be stale. apt can reject current repository metadata until the clock is set.
mkdir -p ${R:?}/etc/systemd/timesyncd.conf.d
printf '[Time]\nNTP=<ntp-server>\n' > ${R:?}/etc/systemd/timesyncd.conf.d/ntp.conf

# Console root autologin, required by the Linux regression.
mkdir -p ${R:?}/etc/systemd/system/serial-getty@ttyS0.service.d
cat > ${R:?}/etc/systemd/system/serial-getty@ttyS0.service.d/autologin.conf <<'EOF'
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin root --noreset --noclear --keep-baud 115200,57600,38400,9600 - ${TERM}
EOF

# Allow time for udev to create ttyS0.
mkdir -p ${R:?}/etc/systemd/system.conf.d
cat > ${R:?}/etc/systemd/system.conf.d/device-timeout.conf <<'EOF'
[Manager]
DefaultDeviceTimeoutSec=300s
EOF
```

- The initramfs configures eth0 and mounts the root over it before the real root
  starts, so renaming or reconfiguring eth0 cuts the board off from its root.
  Leave eth0 out of `/etc/network/interfaces` and `interfaces.d`, and enable
  no DHCP client, systemd-networkd, or NetworkManager for it.
- Create the `99-default.link` mask before building the initramfs.
- `/etc/fstab` needs no root entry; the initramfs mounts `/`.
- root has no usable password. Log in over SSH, or on the console through the
  autologin above.

On Ubuntu, include the eth0 naming mask in the initramfs before updating
it. The hook below copies the mask into the image generated by
`initramfs-tools`.

```bash
install -d "${R:?}/etc/initramfs-tools/hooks"
cat > "${R:?}/etc/initramfs-tools/hooks/frost-net-name" <<'EOF'
#!/bin/sh
set -eu
case "${1:-}" in prereqs) exit 0 ;; esac
install -d "${DESTDIR:?}/etc/systemd/network"
ln -sf /dev/null "${DESTDIR:?}/etc/systemd/network/99-default.link"
EOF
chmod 0755 "${R:?}/etc/initramfs-tools/hooks/frost-net-name"
```

## Build drivers and initramfs

Build the [`frost_net10g`](../linux/frost-net10g/README.md) and
[`frost_memerr`](../linux/frost-memerr/README.md) DKMS modules for the pinned
kernel and add `frost_net10g` to the initramfs. Both roots use `frost_net10g`
1.8 and `frost_memerr` 1.7. Run this from the repository root on the server.
Pass `-k` explicitly, because `uname -r` in the chroot reports the server's kernel.

```bash
# Set R to the tree and K to its pinned kernel release.
stage=$(mktemp -d "${R:?}/tmp/frost-modules.XXXXXX")
inside=${stage#"$R"}
for package in frost-net10g frost-memerr; do
  version=$(sed -n 's/^PACKAGE_VERSION="\(.*\)"$/\1/p' "linux/$package/dkms.conf")
  cp -r "linux/$package" "$stage/"
  chroot "${R:?}" dkms add "$inside/$package"
  chroot "${R:?}" dkms build "$package/$version" -k "$K"
  chroot "${R:?}" dkms install "$package/$version" -k "$K"
done
rm -r -- "${R:?}/${inside#/}"

# initramfs-tools' default MODULES=most leaves DKMS modules out: list it.
grep -qxF frost_net10g ${R:?}/etc/initramfs-tools/modules || \
  echo frost_net10g >> ${R:?}/etc/initramfs-tools/modules
chroot ${R:?} update-initramfs -u -k "$K"
chroot ${R:?} lsinitramfs "/boot/initrd.img-$K" | grep frost_net10g
```

`ls /lib/modules` inside the chroot lists installed kernels when several are
present; set `K` to the target release. `lsinitramfs` must show
`frost_net10g.ko` (possibly compressed) under that version's module
directory. Keep `MODULES=most` so the initramfs includes the NFS client.

## Extract the Ubuntu kernel Image

Ubuntu's `vmlinuz` uses an EFI zboot wrapper. The packer needs the raw
RISC-V Image and the matching initramfs. Run this on the loading host
with Python and `zstd` installed.

```bash
python3 linux/ubuntu_image.py "${R:?}/boot/vmlinuz-$K" "${R:?}/boot/Image-$K"
```

The extractor checks the wrapper, payload bounds and Linux Image header.
It creates the output at a free path. Debian already supplies a raw Image
as `/boot/vmlinux-<release>`.

## Export the root

Give the server an address on the board's link (192.0.2.1/24 here), then:

```bash
# R is the installed root. Use a distinct file for each system.
printf '%s 192.0.2.2(rw,sync,no_subtree_check,no_root_squash)\n' "${R:?}" \
  > /etc/exports.d/frost-ubuntu.exports
exportfs -i -o rw,sync,no_subtree_check,no_root_squash "192.0.2.2:${R:?}"
rpcinfo -p | grep -w nfs     # must list version 3 over tcp
showmount -e localhost       # lists the export
```

If version 3 is missing, set `vers3=y` under `[nfsd]` in `/etc/nfs.conf` and
restart `nfs-server`.

Put the export on a dedicated filesystem or keep its size-limited backing
image on storage with independently reserved capacity. A sparse backing file
grows as the board writes. If it sits on the server's root filesystem, it can
exhaust that filesystem's free space. Reserve capacity on separate
storage for each image and leave space for host logs and metadata. Use an
ext4 loop mount with `nofail` when the export is backed by a file. A
`mountpoint` export option prevents serving the empty mount directory if
the loop mount is missing. Pause the client before changing the backing
filesystem, since its export identity changes with the filesystem.

This example moves a tree into a file-backed filesystem while the board is
stopped. Keep the image on dedicated storage.

```bash
truncate -s 20G "${R:?}.img"          # sparse file, grows as data is written
mkfs.ext4 -q -F -L frost-root "${R:?}.img"
mkdir /mnt/img && mount -o loop "${R:?}.img" /mnt/img
cp -a "${R:?}/." /mnt/img/ && umount /mnt/img
mv "${R:?}" "${R:?}.old" && mkdir "${R:?}"
echo "${R:?}.img ${R:?} ext4 loop,nofail,defaults 0 2" >> /etc/fstab
mount "${R:?}" && exportfs -ra
```

## Boot Ubuntu manually

Follow the [X3 quick start](../README.md#on-an-fpga) to build and program
the half-clock image. Set `FROST_CPU_CLK_HZ` to the value shown there for
that build. Set `FROST_LINUX_MAC` to a distinct local address for each board.
The `ip=` parameter is optional for a manual load with DHCP.

```bash
FROST_CPU_CLK_HZ="${FROST_CPU_CLK_HZ:?set it from the X3 quick start}" \
FROST_LINUX_NFSROOT=192.0.2.1:/srv/nfs/ubuntu \
FROST_LINUX_IP=192.0.2.2::192.0.2.1:255.255.255.0:frost:eth0:off \
FROST_LINUX_KERNEL=/srv/nfs/ubuntu/boot/Image-7.0.0-43-generic \
FROST_LINUX_INITRD=/srv/nfs/ubuntu/boot/initrd.img-7.0.0-43-generic \
  ./fpga/load_software/load_software.py x3 linux_boot
```

## Verify the root

```bash
# Optional, on a client that can read the tree: pin the board's host key.
k=$(cut -d' ' -f1,2 ${R:?}/etc/ssh/ssh_host_ed25519_key.pub) &&
  echo "192.0.2.2 $k" >> ~/.ssh/known_hosts

ssh root@192.0.2.2
uname -r                       # the release of the kernel passed to the loader
lsmod | grep frost_net10g      # the NIC driver, loaded by the initramfs
findmnt /                      # 192.0.2.1:${R:?}, nfs, vers=3 ... hard,nolock,proto=tcp
systemctl is-system-running    # running; systemctl --failed lists any failed unit
free -m                        # ~940 MiB of the X3's 1 GiB
```

## Linux regression

Set the roots on the loading host in the environment or `fpga/site.env`.
The environment takes precedence. Omit `export` in `fpga/site.env` and
export `FROST_CPU_CLK_HZ` for the quick-start image.

```sh
export FROST_LINUX_IP=192.0.2.2::192.0.2.1:255.255.255.0:frost:eth0:off
export FROST_LINUX_UBUNTU_NFSROOT=192.0.2.1:/srv/nfs/ubuntu
export FROST_LINUX_DEBIAN_NFSROOT=192.0.2.1:/srv/nfs/debian
```

With both roots configured, the X3 regression runs Ubuntu first and
Debian second. Use `--linux-system ubuntu` or `--linux-system debian`
to select one. A scalar VCU118 configuration selects Debian.
`--skip-coremark` keeps the Linux checks and omits CoreMark.
For a Linux-only check on the X3, run:

```bash
./fpga/hw_regression.py --board x3 linux_boot
```

Each system defaults to its pinned kernel and initramfs under the
export's `boot/` directory. Set `FROST_LINUX_UBUNTU_KERNEL` (or the
`DEBIAN` equivalent) or the corresponding `_INITRD` to override paths.
The default driver versions come from the driver sources. Named roots
also accept `_NET10G_VERSION` and `_MEMERR_VERSION` for that system.
Set `_IP` to override the common board address for one root.
Unqualified NFS and kernel overrides remain valid for the Debian guide's
single-root setup.

A generated device tree supplies NFS boot arguments and disables
periodic background jobs through systemd masks. A supplied DTB uses its
own `/chosen/bootargs` and initramfs addresses. Configure
`FROST_LINUX_UBUNTU_DTB` and `FROST_LINUX_DEBIAN_DTB` separately.

The loading host needs the export directories, `dtc`, `unmkinitramfs`,
`modinfo`, and the Linux cross compiler documented in
[tooling](tooling.md#shared-risc-v-toolchain). Give the regression user
write access to each root's `/usr/local/bin`
(`install -d -m 755 -o <user> "${R:?}/usr/local/bin"`). The checks use console
autologin and an executable `/dev/shm`. Place the NFS server on the
board's subnet so the link recovery can restore its route.

The preflight checks the export, the NFS server, the kernel, the
initramfs, and the cross-build tools. It builds or reuses the required
firmware and checks each configured root's console setup and module
versions. Host or export setup failures get `ENV_FAIL`. A kernel failure
gets `FAIL`. With two configured roots the runner reports each Linux
result independently. `--keep-going` also continues through failures in
other stages.

`--linux-timeout` overrides the stage watchdog. The watchdog covers
packing, loading, boot, and Linux checks. The whole qualification command
also covers firmware preparation, root preflight, and the CoreMark pairs.
Each CoreMark data set has a 100 s limit.

| System | Boot and checks | Whole qualification command |
| --- | ---: | ---: |
| Ubuntu | 2,200 s | 2,900 s |
| Debian | 2,100 s | 2,850 s |

On a loopback carrier timeout, `frost_nettest` prints the
[link registers](../linux/frost-net10g/README.md#diagnosing-carrier-loss)
and receive counters. Allow another 30 seconds for it to report a late
carrier before it restores the interface and reports failure. This
observation interval does not extend the five-second pass deadline.

To diagnose an intermittent `frost_nettest` failure, set
`FROST_HW_NETTEST_REPEAT=<n>` (1 to 20) to run the test n times in one boot.
Each repetition restores the MTU and flags, enables IPv6, and checks the
root before the next.
Repetitions before the last report `FROST_NET_DIAG_PASS rep=<r>` or
`FROST_NET_DIAG_FAIL rep=<r> <reason>`, which do not end the capture, and any
failed repetition fails the stage. A repetition holds the link down for 65
seconds and takes about 80 in all, so raise `--linux-timeout` to match.
`FROST_HW_NETTEST_POKE_NFS=<s>` schedules a background lookup of a fresh name
under `/root`. It accepts delays from 1 to 300 seconds, measured from just
before each repetition runs the test. Choose a delay well inside the
65-second hold to target the outage. The stage prints
`FROST_NET_DIAG: nfs poke scheduled at +<s> s` and discards the lookup result.

The stage checks the NFS mount and systemd and runs the stress and counter
tests. Systemd must report `running`, or `degraded` with only failed
`session-N.scope` units whose `Result` is `resources`. These logind session
races are logged as tolerated. Every other failed unit or result fails the
stage. It loads the memory error driver, requires its scrub self-test and an
accelerated RAM patrol pass with zero memory error counts, and reloads it at
the daily default. It checks that the reloaded driver exposes a readable
patrol counter. The X3 checks require an advancing, unsaturated
CPU-visible ECC poll count.
VCU118 reports the controller's ECC state separately through JTAG in the
`ddr_ecc` stage. The patrol check allows 150 one-second waits. It then runs
`frost_isa_probe` to check ISA discovery and register-state handling against
`--linux-isa-expect`. The default is `present` on X3 and on VCU118 with
`--vector`. Scalar VCU118 and `--vlen 0` select an `absent` probe expectation.
The X3 loader uses its vector device-tree profile. Supply a DTB that matches
the configured core. An explicit `--linux-isa-expect` sets the expectation
for the probe.
It also runs `frost_supm_probe` to check the Supm tagged-address ABI through
`prctl(PR_SET_TAGGED_ADDR_CTRL)`. The stage runs the NIC loopback test from
`/dev/shm` on the interface named in the
kernel `ip=` parameter and checks the interface reported by each run. It drops
dentry and inode caches before the test. Sysfs counters and carrier are
opened before the link goes down.
The test holds the interface down for 65 seconds before reading counters,
exceeding NFS's default directory attribute cache lifetime.
It verifies a queued burst at MTU 1500, including frame lengths around the
RX copybreak threshold, before checking jumbo frames and teardown at MTU 9000.
The shell saves the MTU and flags, disables IPv6, and opens the MTU, flags,
and `disable_ipv6` files before the test drops the link. It restores the
saved MTU and flags and writes `0` to `disable_ipv6` regardless of the
previous IPv6 setting. The open descriptors avoid absolute sysfs or proc
lookups that can revalidate the NFS root. It writes, syncs, and removes a
file on the root to check that the root is reachable again. It leaves
`frost_stress`, `frost_nettest`, `frost_isa_probe`, and `frost_supm_probe`
in `/usr/local/bin`. The unqualified Debian setup also stages
`frost_memerr.ko` there.
Reload the X3 images for a fresh boot: SYSRESET does not restore the mutable
firmware and kernel images in DDR.

### CoreMark executables

The [CoreMark® app](../sw/apps/coremark/README.md#linux) uses the upstream
POSIX port and the Linux cross compiler. The static programs
`frost_coremark_pgo`, `frost_coremark_tuned`, `frost_coremark_o3` and
`frost_coremark_o3_rvc` use the same scalar ELF checks and atomic
installation in `/usr/local/bin` as the stress program. The profiled build
needs a GCC version compatible with the app's branch profiles. Use the pinned musl compiler for static
builds. The build checks the upstream source manifest. The ELF checks reject
even unused vector routines in the C library.
The record includes the GCC target triple so builds with different C
libraries can be identified.

The default run and the `coremark` group build and install these programs
during preflight. With another GCC version than the reference's, a build
failure skips that program in the default selection. Otherwise it is a
failure. Use Buildroot's GCC 16.2 for these builds. After a system's Linux checks
pass, its shell runs each selected program on CPU 0 with the performance
and validation seeds.
Each invocation prints its SHA-256 and flags. The runner checks the
guest digest against the installed executable, checks the reported flags,
and requires a zero exit status, matching CRCs and at least ten seconds.

Use `./fpga/hw_regression.py --board x3 --coremark-variant linux-o3` to
run the Linux checks and the plain `-O3` pair on each configured system.
The other Linux selectors are `linux-pgo`, `linux-tuned` and `linux-o3-rvc`.
The last adds the C extension to `linux-o3`. Both use `-mcmodel=medany`.
Running `linux_boot` alone or passing `--skip-coremark` omits these builds
and measurements. Each result file identifies one Linux system.
In a [full record](../fpga/README.md#coremark-results), each of the three
rounds runs the bare-metal variants, boots the selected system, and runs
its Linux variants. Select Ubuntu with `--linux-system ubuntu`.
Only a reference from the same Linux system supplies a Linux score floor.
Both data sets require valid CRCs even when a reference is unavailable.

## Operation

- One tree per board. Never export a tree read-write to two boards: the
  initramfs mounts with `nolock`, so file locks are local to each board.
- The root is a `hard` mount. If the server or link goes away, processes that
  touch the root block until it returns. The board survives a server restart.
- `no_root_squash` gives the board's root user full control of the tree, so
  export it to the board's address only.
- Manage the tree's packages from one place at a time: apt on the board while
  it runs from the tree, or the chroot only while the board is stopped. Two
  package managers writing one dpkg database corrupt it.
- `reboot` requests SYSRESET through OpenSBI. On X3, reload both images
  when the boot shim prints `Reload BRAM and DDR`. VCU118 flash boot reloads
  its payload from flash. See the [reset behavior](../linux/README.md#memory-map).
  Run `poweroff` or `sync` before reloading so writes reach the server.

Keep the running kernel, matching headers and initramfs together.
Rebuild both DKMS modules for a kernel upgrade, then regenerate the
initramfs and extract that kernel's raw Image. Update the regression pin
with the matching release. Check that both driver versions match their
`dkms.conf` after any driver update.

## Troubleshooting

| Symptom | Check |
|---------|-------|
| eth0 never appears; `SIOCGIFINDEX: No such device` | Run `lsinitramfs` and `dkms status`: the loaded initramfs needs `frost_net10g` for the loaded kernel. Rebuild as in the driver build section. |
| DHCP `IP-Config: no response` | Check the link and the DHCP reservation, or use a static IP. |
| Repeated NFS mount retries; `No route to host` / `NFS over TCP not available` | Check the 10G optical link, the server address, the firewall, and `rpcinfo -p` for NFSv3 over TCP. |
| NFS `Permission denied` | Check the export path and client address with `exportfs -v`. |
| No `/sbin/init` after mount attempts | Fix any mount errors first; otherwise check that the export is a complete riscv64 root. |
| Service permission errors after mounting | Set `no_root_squash` and re-export. |
| `nfs: server ... not responding` | Restore the server or link; the hard mount resumes when it returns. |
| Root stops responding after userspace starts | Something renamed or reconfigured eth0: check the interface mask and any network managers. |
| ttyS0 device timeout; no console login | Increase `DefaultDeviceTimeoutSec` in the root's systemd configuration. SSH can still work. |
| `eth0: re-enabled RX after a MAC domain reset` | Informational link-recovery message. |
| apt metadata is not valid yet | Set the clock or fix NTP. |
| apt cannot resolve names | Check `/etc/resolv.conf` and the route to its resolver. |
| Module missing under `/lib/modules/<version>` | Keep the running kernel installed; install its module, or load a kernel that is installed. An autoremove in the chroot sees the server's kernel. |
| SSH public-key rejection | Check the key, root ownership, mode 700 on `.ssh`, and mode 600 on `authorized_keys`. |
| Regression waits at login / `Login incorrect` | Add the console autologin drop-in from the root configuration. |
| Regression reports degraded systemd | Inspect `systemctl --failed` and `systemctl show -p Result <unit>`. Only `session-N.scope` failures with `Result=resources` are tolerated. |
| `/dev/shm/frost_nettest: Permission denied` | Remove `noexec` from the `/dev/shm` tmpfs. |
| Regression `ENV_FAIL` | Follow the reported export, NFSv3, kernel, initramfs, write-permission, or compiler error. |
| EFI wrapper or missing kernel banner | Extract the raw Image with `linux/ubuntu_image.py` and use the matching initramfs. |
| `modprobe kvm` reports no device | X3 lacks the RISC-V hypervisor extension. |
