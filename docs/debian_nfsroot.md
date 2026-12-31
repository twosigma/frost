# Debian on an NFS root

Debian 13 (trixie, riscv64) is the second Linux option. Use it on a
scalar image. The VCU118 uses the same Debian kernel, driver and NFS
setup through its RJ-45 or QSFP1 interface.
[Ubuntu and common NFS setup](ubuntu_nfsroot.md), [VCU118 guide](../boards/vcu118/README.md#linux-over-nfs)

The examples use server `192.0.2.1`, board `192.0.2.2` and export
`/srv/nfs/debian`.

## Requirements

Use the shared [network and loader requirements](ubuntu_nfsroot.md#network-and-loader-requirements).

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

Set `R=/srv/nfs/debian` and follow [Configure the root](ubuntu_nfsroot.md#configure-the-root).
The Ubuntu initramfs hook is specific to Ubuntu.

## 3. Build the DKMS drivers and initramfs

Set `K=7.3.4+deb13-riscv64` with the same `R`. Follow
[Build drivers and initramfs](ubuntu_nfsroot.md#build-drivers-and-initramfs).
Debian's `vmlinux-$K` is already the raw Image.

## 4. Export it

Use the common [export setup](ubuntu_nfsroot.md#export-the-root) with
the Debian path and a separate export file such as `frost-debian.exports`.

## 5. Boot

Follow the [X3 quick start](../README.md#on-an-fpga) to build and program
the half-clock image. Set `FROST_CPU_CLK_HZ` to the value shown there for
that build. Open the UART console and load the tree's kernel and initramfs.

```bash
K=7.3.4+deb13-riscv64      # step 3's K, the version in the tree's /boot
FROST_CPU_CLK_HZ="${FROST_CPU_CLK_HZ:?set it from the X3 quick start}" \
FROST_LINUX_NFSROOT=192.0.2.1:/srv/nfs/debian \
FROST_LINUX_IP=192.0.2.2::192.0.2.1:255.255.255.0:frost:eth0:off \
FROST_LINUX_KERNEL=/srv/nfs/debian/boot/vmlinux-$K \
FROST_LINUX_INITRD=/srv/nfs/debian/boot/initrd.img-$K \
  ./fpga/load_software/load_software.py x3 linux_boot
```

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

Follow [Verify the root](ubuntu_nfsroot.md#verify-the-root) with the
Debian directory and export.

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

## Linux regression

Configure `FROST_LINUX_DEBIAN_NFSROOT` and the common `FROST_LINUX_IP`
as described in [Linux regression](ubuntu_nfsroot.md#linux-regression).
Set `--linux-system debian` to select Debian when both roots are configured.
The shared guide lists the [qualification limits](ubuntu_nfsroot.md#linux-regression)
and both driver versions.

For a single Debian root the unqualified variables remain accepted.
The unqualified kernel defaults to the pinned cache from
`python3 linux/debian_kernel.py fetch`. The unqualified
`FROST_LINUX_KERNEL`, `FROST_LINUX_INITRD` and `FROST_LINUX_DTB`
override those files. The unqualified regression builds and stages the
memory error module for the pinned Debian kernel.

### CoreMark executables

See [CoreMark executables](ubuntu_nfsroot.md#coremark-executables).
Use `--linux-system debian --coremark-variant linux-o3` to select
the plain build on Debian.

## Operation

See [Operating an NFS root](ubuntu_nfsroot.md#operation).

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

See [NFS root and regression troubleshooting](ubuntu_nfsroot.md#troubleshooting).
