# Debian on an NFS root

This guide boots Debian 13 (trixie, riscv64) on the Alveo X3 with its root
filesystem on an NFS server, which the board reaches through the FROST NIC
over a 10GBASE-R optical link. The JTAG loader packs Debian's kernel and
initramfs with OpenSBI and a device tree; the initramfs loads the FROST NIC
module and mounts the export as `/`. The [Linux reference](../linux/README.md)
describes the boot interface.

The VCU118 uses the same kernel, driver and NFS setup through its RJ-45
or QSFP1 interface. Its [board guide](../boards/vcu118/README.md#debian-over-nfs)
gives the loader and interface selections. The commands below select X3.

Examples use server `192.0.2.1`, board `192.0.2.2`, and export
`/srv/nfs/debian`; substitute your own. The loader uses the board's default CPU
clock unless `FROST_CPU_CLK_HZ` is set for a divided-clock build.

## Requirements

What the board needs from the network:

| Need | Detail |
|---|---|
| Link | An SFP+ 10GBASE-R optic in the X3's DSFP28 cage labelled 2, with fiber to a matching optic on a 10GBASE-R partner: a server NIC port, a switch port, or a media converter running 10G on both ports. The NIC uses lane 1 of that cage (GTY X0Y28), the lane an SFP+ module occupies ([NIC integration](../hw/rtl/peripherals/nic/README.md#integration)). |
| Address | IPv4, which the initramfs configures from the kernel's `ip=` before it mounts the root. Use a static address, or DHCP with a reservation for the board's MAC and an infinite or very long lease: the initramfs takes one lease at boot and nothing renews it. Debian does not take DNS servers from that lease. |
| MAC | A locally administered address that is unique on the network (`FROST_LINUX_MAC`). Every board defaults to `02:11:22:33:44:55`. |
| NFS server | Linux `nfs-kernel-server` serving NFSv3 over TCP. The initramfs mounts with `vers=3,tcp,hard`, and its klibc `nfsmount` speaks only NFSv2 and NFSv3, so an NFSv4-only server does not work. Export one riscv64 root tree per board, read-write to that board's address, with `no_root_squash`. |
| Firewall | TCP from the board to the server's rpcbind (111), mountd, and nfsd (2049). mountd's port is dynamic unless `port=` is set under `[mountd]` in `/etc/nfs.conf`. |
| apt (optional) | DNS, a route to a Debian mirror or an apt proxy, and a time source: the board has no RTC. |

The loading host needs Vivado, Python, Make, `dtc`, the
[RISC-V toolchain](tooling.md#shared-risc-v-toolchain), and read access to
the kernel and initramfs files. The loader builds any missing
[firmware or test-image components](../linux/buildroot-external/README.md#build)
itself. Open a UART terminal at 115200 baud, 8N1.

## 1. Build the root filesystem

Run these on the server (Debian or Ubuntu) as root. `mmdebstrap`, and `chroot`
after it, run the riscv64 programs under QEMU user emulation registered
through binfmt. Every path goes through `${R:?}`, so a command refuses to run
if `R` is unset instead of touching the server's own files.

```bash
apt install nfs-kernel-server mmdebstrap qemu-user qemu-user-binfmt
# With QEMU older than 9.1 (Debian 12, Ubuntu 24.04), install qemu-user-static
# in place of qemu-user and qemu-user-binfmt. A server that is not Debian
# itself (Ubuntu, say) also needs debian-archive-keyring.
R=/srv/nfs/debian
mmdebstrap --arch=riscv64 \
  --include=openssh-server,ca-certificates,dbus,libpam-systemd,systemd-timesyncd \
  trixie ${R:?} http://deb.debian.org/debian

# Enable trixie-backports and install the pinned 7.3 kernel, its headers,
# kbuild, and DKMS.
echo 'deb http://deb.debian.org/debian trixie-backports main' \
  > ${R:?}/etc/apt/sources.list.d/trixie-backports.list
chroot ${R:?} apt-get update
chroot ${R:?} apt-get install -y --no-install-recommends -t trixie-backports \
  linux-image-7.3.4+deb13-riscv64=7.3.4-1~bpo13+1 \
  linux-headers-7.3.4+deb13-riscv64=7.3.4-1~bpo13+1 \
  linux-headers-7.3.4+deb13-common=7.3.4-1~bpo13+1 \
  linux-kbuild-7.3.4+deb13=7.3.4-1~bpo13+1 \
  dkms
```

The tree needs about 1.2 GB, including kernel headers and build tools. The
explicit sources select `trixie main` and `trixie-backports main`; add the
updates and security sources you need. The chroot starts with a copy of the
server's resolver settings.

The `trixie-backports` 7.3 kernel (`CONFIG_RISCV_ISA_SUPM=y`) exposes the
`Supm` tagged-address ABI for FROST's `Ssnpm` pointer masking; `linux-base`
from `trixie-backports` populates `/boot/vmlinux-7.3.4+deb13-riscv64` and
`update-initramfs` writes `/boot/initrd.img-7.3.4+deb13-riscv64`. A manual
boot works with any installed kernel and its matching initramfs; the hardware
regression requires the pinned release (`python3 linux/debian_kernel.py release`
prints it).

## 2. Configure the tree

Edit the tree as root on the server. With `no_root_squash`, the board sees
those files as root's.

```bash
R=/srv/nfs/debian

# SSH: root logs in with a key only.
install -d -m 700 ${R:?}/root/.ssh
install -m 600 /path/to/key.pub ${R:?}/root/.ssh/authorized_keys
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\n' \
  > ${R:?}/etc/ssh/sshd_config.d/keys-only.conf

# Name. mmdebstrap copied the server's /etc/hostname and /etc/resolv.conf.
echo frost > ${R:?}/etc/hostname
printf '127.0.0.1\tlocalhost\n127.0.1.1\tfrost\n' > ${R:?}/etc/hosts

# Keep the kernel's interface name, eth0: mask udev's predictable naming.
ln -sf /dev/null ${R:?}/etc/systemd/network/99-default.link

# A resolver the board can reach; the copy may be a local stub (127.0.0.53).
rm -f ${R:?}/etc/resolv.conf
echo 'nameserver <resolver-ip>' > ${R:?}/etc/resolv.conf

# A time source the board can reach. Without an RTC, the initial clock can
# be stale. apt can reject current repository metadata until the clock is set.
mkdir -p ${R:?}/etc/systemd/timesyncd.conf.d
printf '[Time]\nNTP=<ntp-server>\n' > ${R:?}/etc/systemd/timesyncd.conf.d/ntp.conf

# Console root autologin, required by hardware regression.
mkdir -p ${R:?}/etc/systemd/system/serial-getty@ttyS0.service.d
cat > ${R:?}/etc/systemd/system/serial-getty@ttyS0.service.d/autologin.conf <<'EOF'
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin root --noreset --noclear --keep-baud 115200,57600,38400,9600 - ${TERM}
EOF

# Allow slower bitstreams enough time for udev to create ttyS0.
mkdir -p ${R:?}/etc/systemd/system.conf.d
cat > ${R:?}/etc/systemd/system.conf.d/device-timeout.conf <<'EOF'
[Manager]
DefaultDeviceTimeoutSec=300s
EOF
```

- The initramfs configures eth0 and mounts the root over it before Debian
  starts, so renaming or reconfiguring eth0 cuts the board off from its root.
  Leave eth0 out of `/etc/network/interfaces` and `interfaces.d`, and enable
  no DHCP client, systemd-networkd, or NetworkManager for it.
- Create the `99-default.link` mask before step 3: the initramfs built there
  copies it.
- `/etc/fstab` needs no root entry; the initramfs mounts `/`.
- root has no usable password. Log in over SSH, or on the console through the
  autologin above.

## 3. Build the DKMS drivers and initramfs

Build the [`frost_net10g`](../linux/frost-net10g/README.md) and
[`frost_memerr`](../linux/frost-memerr/README.md) DKMS modules for the pinned
kernel and add `frost_net10g` to the initramfs. Run this from the repository
root on the server. Pass `-k` explicitly, because `uname -r` in the chroot
reports the server's kernel.

```bash
R=/srv/nfs/debian
K=7.3.4+deb13-riscv64
net_ver=$(sed -n 's/^PACKAGE_VERSION="\(.*\)"$/\1/p' linux/frost-net10g/dkms.conf)
cp -r linux/frost-net10g ${R:?}/tmp/
chroot ${R:?} dkms add /tmp/frost-net10g   # copies it to /usr/src/frost-net10g-$net_ver
chroot ${R:?} dkms build "frost-net10g/$net_ver" -k "$K"
chroot ${R:?} dkms install "frost-net10g/$net_ver" -k "$K"
rm -r ${R:?}/tmp/frost-net10g

memerr_ver=$(sed -n 's/^PACKAGE_VERSION="\(.*\)"$/\1/p' linux/frost-memerr/dkms.conf)
cp -r linux/frost-memerr ${R:?}/tmp/
chroot ${R:?} dkms add /tmp/frost-memerr   # copies it to /usr/src/frost-memerr-$memerr_ver
chroot ${R:?} dkms build "frost-memerr/$memerr_ver" -k "$K"
chroot ${R:?} dkms install "frost-memerr/$memerr_ver" -k "$K"
rm -r ${R:?}/tmp/frost-memerr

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

## 4. Export it

Give the server an address on the board's link (192.0.2.1/24 here), then:

```bash
echo '/srv/nfs/debian 192.0.2.2(rw,sync,no_subtree_check,no_root_squash)' >> /etc/exports
exportfs -ra
rpcinfo -p | grep -w nfs     # must list version 3 over tcp
showmount -e localhost       # lists the export
```

If version 3 is missing, set `vers3=y` under `[nfsd]` in `/etc/nfs.conf` and
restart `nfs-server`.

Put the export on a dedicated filesystem or keep its size-limited backing
image on storage with independently reserved capacity. A sparse backing file
grows as the board writes. If it sits on the server's root filesystem, it can
exhaust that filesystem's free space. The following example moves the tree into
a file-backed filesystem with the board stopped. Use `/srv/nfs` on dedicated
storage for the image.

```bash
truncate -s 20G /srv/nfs/debian.img          # sparse file, grows as data is written
mkfs.ext4 -q -F -L frost-root /srv/nfs/debian.img
# with the board stopped, move the tree into it and mount it in its place
mkdir /mnt/img && mount -o loop /srv/nfs/debian.img /mnt/img
cp -a /srv/nfs/debian/. /mnt/img/ && umount /mnt/img
mv /srv/nfs/debian /srv/nfs/debian.old && mkdir /srv/nfs/debian
echo '/srv/nfs/debian.img /srv/nfs/debian ext4 loop,nofail,defaults 0 2' >> /etc/fstab
mount /srv/nfs/debian && exportfs -ra
```

`nofail` keeps a missing image from blocking the server's own boot. Boot the
board again afterwards: the server identifies an exported filesystem
internally, and the swap changes that identity.

## 5. Boot

Build and program the bitstream, open the UART console, and load the tree's
kernel and initramfs:

```bash
./fpga/build/build.py x3
./fpga/program_bitstream/program_bitstream.py x3
K=7.3.4+deb13-riscv64      # step 3's K, the version in the tree's /boot
FROST_LINUX_NFSROOT=192.0.2.1:/srv/nfs/debian \
FROST_LINUX_IP=192.0.2.2::192.0.2.1:255.255.255.0:frost:eth0:off \
FROST_LINUX_KERNEL=/srv/nfs/debian/boot/vmlinux-$K \
FROST_LINUX_INITRD=/srv/nfs/debian/boot/initrd.img-$K \
  ./fpga/load_software/load_software.py x3 linux_boot
```

- For a divided-clock build, set `FROST_CPU_CLK_HZ` to the configured CPU clock in Hz.
- Give each board its own `FROST_LINUX_MAC`.
- `FROST_LINUX_IP` takes the kernel's `ip=` syntax. For a manual load with a
  generated device tree, leaving it unset selects DHCP.
- Kernel and initramfs paths must be absolute and readable on the loading
  host. Debian's `vmlinux-<version>` is an uncompressed RISC-V `Image` and
  needs no conversion; the compressed `vmlinuz-<version>` does not work. The
  kernel unpacks the initramfs itself.
- Check the packer's summary for `Linux Image` and, on X3,
  `memory 0x40000000 B`. The load takes several minutes.

Multi-user startup takes about three minutes after the load. The console
shows the NIC, `IP-Config: eth0 complete`, the NFS mount, and systemd's
startup. `Unknown kernel command line parameters` for `boot=nfs`, `nfsroot`,
and `ip` is expected: the initramfs consumes them. With a static IP, the
initramfs can also report missing search or nameserver values; configure DNS
in the root tree instead.

## 6. Verify

```bash
# Optional, on a client that can read the tree: pin the board's host key.
k=$(cut -d' ' -f1,2 /srv/nfs/debian/etc/ssh/ssh_host_ed25519_key.pub) &&
  echo "192.0.2.2 $k" >> ~/.ssh/known_hosts

ssh root@192.0.2.2
uname -r                       # the packed kernel: 7.3.4+deb13-riscv64 here
lsmod | grep frost_net10g      # the NIC driver, loaded by the initramfs
findmnt /                      # 192.0.2.1:/srv/nfs/debian, nfs, vers=3 ... hard,nolock,proto=tcp
systemctl is-system-running    # running; systemctl --failed lists any failed unit
free -m                        # ~940 MiB of the X3's 1 GiB
```

## 7. apt

One way to give the board a route to a mirror is NAT on the server, which the
`ip=` above already names as the board's gateway. This needs `iptables`:

```bash
echo 'net.ipv4.ip_forward = 1' > /etc/sysctl.d/90-board-nat.conf
sysctl -p /etc/sysctl.d/90-board-nat.conf
cat > /etc/systemd/system/board-nat.service <<'EOF'
[Unit]
Description=NAT for the board's subnet

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/iptables -t nat -A POSTROUTING -s 192.0.2.0/24 ! -d 192.0.2.0/24 -j MASQUERADE
ExecStop=/usr/sbin/iptables -t nat -D POSTROUTING -s 192.0.2.0/24 ! -d 192.0.2.0/24 -j MASQUERADE

[Install]
WantedBy=multi-user.target
EOF
systemctl enable --now board-nat.service
```

With `ip_forward` set, the firewall's `FORWARD` rules control which traffic
the server forwards. The chain policy applies when no rule decides the
packet. Docker can set this policy to `DROP`. Under `DROP`, accept the board's
traffic and its replies, with a matching delete for each rule, in the
`[Service]` section:

```text
ExecStart=/usr/sbin/iptables -I FORWARD -s 192.0.2.0/24 -j ACCEPT
ExecStart=/usr/sbin/iptables -I FORWARD -d 192.0.2.0/24 -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
ExecStop=/usr/sbin/iptables -D FORWARD -s 192.0.2.0/24 -j ACCEPT
ExecStop=/usr/sbin/iptables -D FORWARD -d 192.0.2.0/24 -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
```

An apt proxy replaces NAT: put `Acquire::http::Proxy "http://<proxy>:<port>/";`
in `/srv/nfs/debian/etc/apt/apt.conf.d/90proxy`.

Until the board reaches a time source, set its clock from a host whose clock
is right, then update. Each apt step takes minutes: the board does the work,
and its root filesystem is across the network.

```bash
ssh root@192.0.2.2 date -s @$(date +%s)
ssh root@192.0.2.2 'apt update && apt install -y <package>'
```

A kernel update takes effect only at the next load; see
[Operation](#operation).

## Hardware regression

The `linux_boot` stage requires `FROST_LINUX_NFSROOT` and `FROST_LINUX_IP`.
Set them in the environment or in the Git-ignored `fpga/site.env`.

```
FROST_LINUX_NFSROOT=192.0.2.1:/srv/nfs/debian
FROST_LINUX_IP=192.0.2.2::192.0.2.1:255.255.255.0:frost:eth0:off
```

On X3 the ISA probe expects Linux to expose V by default. Leave off
`linux_boot` to run the default stage list.

```bash
./fpga/hw_regression.py --board x3 linux_boot
```

The stage packs the pinned kernel from the checkout's cache
(`linux/debian-kernel`) and that release's `boot/initrd.img-<version>` from
the export. `FROST_LINUX_KERNEL` and `FROST_LINUX_INITRD` override either
file. `site.env` accepts these overrides too, and the environment wins over
the file. The packer uses a supplied DTB (`--linux-dtb` or
`FROST_LINUX_DTB`) with its existing boot arguments. Include the NFS boot
arguments and IP settings in its
`/chosen/bootargs`, and match `/chosen/linux,initrd-start` and
`/chosen/linux,initrd-end` to the packed initramfs. With a generated DTB,
the regression appends `systemd.mask=` words via
`FROST_LINUX_EXTRA_BOOTARGS`; to match that in a supplied DTB, add
`systemd.mask=apt-daily.timer systemd.mask=apt-daily-upgrade.timer
systemd.mask=dpkg-db-backup.timer systemd.mask=e2scrub_all.timer
systemd.mask=fstrim.timer systemd.mask=logrotate.timer
systemd.mask=systemd-tmpfiles-clean.timer systemd.mask=cron.service
systemd.mask=crond.service systemd.mask=atd.service
systemd.mask=anacron.service systemd.mask=anacron.timer` to
`/chosen/bootargs`. The tree must match the selected board, the enabled
hart's advertised ISA and clock, and the DDR range available to Linux.

Beyond a root that boots by hand, the stage needs:

| Need | Why |
|---|---|
| The export directory on the loading host | The stage reads the tree's console configuration and installs programs into it. If the server is another machine, mount the export on the loading host at the same path, or run the regression on the server. |
| The console autologin from step 2 | The stage logs in on the UART, and root has no usable password. |
| `usr/local/bin` writable by the user running the regression | Before each run, the stage cross-compiles `frost_stress`, `frost_nettest`, `frost_isa_probe`, and `frost_supm_probe` from `linux/buildroot-external/package/frost-stress` and installs them there, so the programs it runs come from this checkout. The tree belongs to root, so give that one directory away: `install -d -m 755 -o <user> /srv/nfs/debian/usr/local/bin`. |
| A riscv64 Linux cross compiler on the loading host | Use Debian's `gcc-riscv64-linux-gnu`, a `FROST_LINUX_CROSS_COMPILE` prefix, or the toolchain a Buildroot build leaves in `linux/build-mmu/host/bin` to build those programs as static binaries. The `frost_stress` build uses `-march=rv64g_zicntr` for its reads of the `time` CSR. Preflight checks ELF attributes for `v` and `zve*` with `readelf` and checks for vector instruction encodings and vector CSR accesses with `objdump`. The instruction scan allows these encodings only in `frost_isa_probe` routines whose names start with `isa_probe_`. |
| The pinned kernel release on the root | The stage requires that release's boot banner, and the preflight reads the release out of the packed `Image` first. Install that version on the root, with `frost_net10g` in its initramfs (step 3). |
| The pinned kernel in the checkout's cache | Unless `FROST_LINUX_KERNEL` names a kernel, the stage packs the one in `linux/debian-kernel` (or `FROST_DEBIAN_KERNEL_CACHE`), and the preflight fails if it is not there yet. Run `python3 linux/debian_kernel.py fetch` once to fill the cache. |
| NFSv3 over TCP | Step 4. The preflight sends the server an NFSv3 NULL call. |
| A server on the board's own subnet | `frost_nettest` takes the root's interface down and loops it back. The kernel may send ARP requests for the server meanwhile; the test captures them and accounts for them in its counter checks. When the interface comes back, the kernel restores its connected route but not a route through a gateway, so a server behind a gateway can leave the root stranded. The preflight reports which case applies. |
| An executable `/dev/shm` | `frost_nettest` runs from a copy in `/dev/shm` while the root's link is down, so that tmpfs must not be mounted `noexec`. |
| A fresh initramfs after driver changes | The initramfs carries the DKMS build from step 3. After editing `linux/frost-net10g`, repeat step 3. Preflight unpacks the early section and first compressed archive with `unmkinitramfs`. It requires at least one `frost_net10g.ko` (including `.xz`, `.zst`, and `.gz` copies) and uses `modinfo -F version` to check each copy against `MODULE_VERSION` in `linux/frost-net10g/frost_net10g.c`. For a mismatch it names the file and both versions. If the module is missing or a tool fails, it reports the problem and the required version. The Linux stage checks the loaded driver's version after boot through `/sys/module/frost_net10g/version`. Raise `MODULE_VERSION` and `PACKAGE_VERSION` in `dkms.conf` with every driver change. |
| `unmkinitramfs` and `modinfo` on the loading host | Required on `PATH` (`initramfs-tools-core` and `kmod`) so the preflight can unpack the initramfs (early section and first compressed archive) and check every unpacked copy of `frost_net10g`. |

Before any stage touches the board, a preflight builds or reuses the test
userspace and firmware and checks `dtc`, the export, the NFS server, the
kernel and initramfs files, the driver version in the initramfs, the
autologin, and the cross build. It reports a problem as `ENV_FAIL`, not as
a failure of the design under test. Without `--keep-going`, the run prints the
problem as `ERROR: linux_boot: ...` and stops before the first stage, with no
summary. With `--keep-going`, the other stages run, and the summary lists
`linux_boot` with the status `ENV_FAIL`. Missing, timed-out, or failing
`unmkinitramfs` or `modinfo` tools report the same environment failure with the
tool name and the step 3 rebuild steps. After boot reaches its shell prompt and
before `frost_nettest`, the Linux stage reads `/sys/module/frost_net10g/version`
and fails with the same step 3 rebuild instructions if the loaded driver
version differs, is missing, or is unreadable.

`--linux-timeout` (default 1200 seconds) sets the stage timeout. The initial
firmware preparation and NFS root preflight run before the Linux stage timer
starts. The stage timeout covers the loader's firmware check, image packing
and JTAG load, Linux boot through the NFS mount, systemd startup, and the
stage tests. Extra repetitions and slower images can take longer.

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
`frost_stress`, `frost_nettest`, `frost_isa_probe`, `frost_supm_probe`, and
`frost_memerr.ko` in `/usr/local/bin`.
Reload the X3 images for a fresh boot: SYSRESET does not restore the mutable
firmware and kernel images in DDR.

### CoreMark® executables

The [CoreMark® app](../sw/apps/coremark/README.md#linux) uses the upstream
POSIX port and the Linux cross compiler. The static programs
`frost_coremark_pgo`, `frost_coremark_tuned`, `frost_coremark_o3` and
`frost_coremark_o3_rvc` use the same scalar ELF checks and atomic
installation in `/usr/local/bin` as the stress program. The profiled build needs a GCC version compatible
with the app's branch profiles. Use the pinned musl compiler for static
builds. The build checks the upstream source manifest. The ELF checks reject
even unused vector routines in the C library.
The record includes the GCC target triple so builds with different C
libraries can be identified.

The default run and the `coremark` group build and install these programs
during preflight. With another GCC version than the reference's, a build
failure skips that program in the default selection. Otherwise it is a
failure. Use Buildroot's GCC 16.2 for these builds. After all Debian checks
pass, the same shell runs each selected program on CPU 0 with the performance
and validation seeds. A record session boots Debian after the bare-metal runs
in each of its three rounds. The published validation result comes from the
round with the middle performance score for that build.
Each invocation prints its SHA-256 and flags. The runner checks the
guest digest against the installed executable, checks the reported flags,
and requires a zero exit status, matching CRCs and at least ten seconds.

Use `./fpga/hw_regression.py --board x3 --coremark-variant linux-o3` for
just the Debian checks and the plain `-O3` pair. The other Linux selectors
are `linux-pgo`, `linux-tuned` and `linux-o3-rvc`. The last adds the C extension
to `linux-o3`. Both use `-mcmodel=medany`. Running `linux_boot` alone or passing
`--skip-coremark` omits these builds and measurements.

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

### Kernel updates

apt installs a kernel beside the running one. For the pinned backports
kernel, enable `trixie-backports` as in step 1 and install the exact kernel
image, headers, and kbuild packages with `-t trixie-backports`. When a
kernel's headers arrive in the same apt run, DKMS builds `frost_net10g` and
`frost_memerr` for it before `update-initramfs` builds its initramfs; if
upgrading `frost_net10g` or `frost_memerr` at the same time, remove the older
DKMS version, add, build, and install the source for the target kernel, and
run `update-initramfs -u -k <version>`. The
[driver guide](../linux/frost-net10g/README.md#an-nfs-root-needs-the-module-in-the-initramfs)
covers headers that arrive later. Then:

1. Check the new initramfs with `lsinitramfs`, as in step 3.
2. Load the new version's `vmlinux` and `initrd.img` (step 5). The board boots
   whatever the last load packed.
3. Until that load, keep the running kernel installed. Its
   `/lib/modules/<version>` in the tree supplies every module loaded after the
   initramfs.

`apt autoremove` and `apt full-upgrade` (which also removes unused kernels)
keep the running kernel when they run on the board. In a chroot on the
server, `uname -r` names the server's kernel instead, so apt cannot tell which
kernel the board runs.

## Troubleshooting

| Symptom | Check |
|---------|-------|
| eth0 never appears; `SIOCGIFINDEX: No such device` | Run `lsinitramfs` and `dkms status`: the loaded initramfs needs `frost_net10g` for the loaded kernel. Rebuild as in step 3. |
| DHCP `IP-Config: no response` | Check the link and the DHCP reservation, or use a static IP. |
| Repeated NFS mount retries; `No route to host` / `NFS over TCP not available` | Check the 10G optical link, the server address, the firewall, and `rpcinfo -p` for NFSv3 over TCP. |
| NFS `Permission denied` | Check the export path and client address with `exportfs -v`. |
| No `/sbin/init` after mount attempts | Fix any mount errors first; otherwise check that the export is a complete riscv64 root. |
| Service permission errors after mounting | Set `no_root_squash` and re-export. |
| `nfs: server ... not responding` | Restore the server or link; the hard mount resumes when it returns. |
| Root stops responding after userspace starts | Something renamed or reconfigured eth0: check step 2's mask and any network managers. |
| ttyS0 device timeout; no console login | Increase `DefaultDeviceTimeoutSec` as in step 2. SSH can still work. |
| `eth0: re-enabled RX after a MAC domain reset` | Informational link-recovery message. |
| apt metadata is not valid yet | Set the clock or fix NTP. |
| apt cannot resolve names | Check `/etc/resolv.conf` and the route to its resolver. |
| Module missing under `/lib/modules/<version>` | Keep the running kernel installed; install its module, or load a kernel that is installed. An autoremove in the chroot sees the server's kernel. |
| SSH public-key rejection | Check the key, root ownership, mode 700 on `.ssh`, and mode 600 on `authorized_keys`. |
| Regression waits at login / `Login incorrect` | Add the console autologin drop-in from step 2. |
| Regression reports degraded systemd | Inspect `systemctl --failed` and `systemctl show -p Result <unit>`. Only `session-N.scope` failures with `Result=resources` are tolerated. |
| `/dev/shm/frost_nettest: Permission denied` | Remove `noexec` from the `/dev/shm` tmpfs. |
| Regression `ENV_FAIL` | Follow the reported export, NFSv3, kernel, initramfs, write-permission, or compiler error. |
