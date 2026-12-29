#!/usr/bin/env python3

#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""Fetch the pinned Debian RISC-V kernel and build its FROST driver modules.

Use Debian's flat Image and headers, amd64 kbuild tools, and a riscv64 Linux
cross compiler. The initramfs command appends the modules and their loaders to
a copy of the test initramfs.

Cache directories are named by input digests. Builders lock the cache and
publish staged extractions and wrappers by rename; failed manifest checks
trigger re-extraction. Other input versions remain available to readers.
``FROST_DEBIAN_KERNEL_CACHE`` overrides ``linux/debian-kernel``;
``FROST_NET10G_MODULE`` and ``FROST_MEMERR_MODULE`` select prebuilt modules.

Commands print results on stdout and progress on stderr. See "Kernel" and
"Driver modules" in ``linux/README.md``.
"""

import argparse
import contextlib
import fcntl
import hashlib
import http.client
import io
import os
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOWNLOAD_DELAYS = (20, 110)
TRANSIENT_HTTP = frozenset({408, 429, 500, 502, 503, 504})


def log(message: str) -> None:
    """Report progress on stderr, leaving stdout for the answer."""
    print(f"debian_kernel: {message}", file=sys.stderr, flush=True)


def run_logged(command: list[str], env: dict[str, str] | None = None) -> None:
    """Run a command with its stdout sent to our stderr.

    kbuild and strip print to stdout, and a caller that captures our stdout
    wants only the path it asked for.
    """
    sys.stderr.flush()
    try:
        stream: int | None = sys.stderr.fileno()
    except (AttributeError, OSError, io.UnsupportedOperation):
        stream = None
    if stream is not None:
        subprocess.run(command, check=True, env=env, stdout=stream)
        return
    # A caller replaced stderr with something that has no file descriptor (a
    # test harness): collect the child's output and forward it afterwards.
    done = subprocess.run(command, check=True, env=env, capture_output=True, text=True)
    sys.stderr.write(done.stdout)
    sys.stderr.write(done.stderr)


# --- The pin ----------------------------------------------------------------
# Pin every package to one Debian snapshot and source version. The board's NFS
# root must have this release installed; see docs/debian_nfsroot.md,
# "Hardware regression".
SNAPSHOT = "20261118T203058Z"
SNAPSHOT_BASE = (
    f"https://snapshot.debian.org/archive/debian/{SNAPSHOT}/pool/main/l/linux"
)
# Debian's source version, the .deb filename's middle field.
SOURCE_VERSION = "7.3.4-1~bpo13+1"
# uname -r of the packaged kernel: the vermagic release the module must match,
# the /lib/modules directory name, and the release in the boot banner.
KERNEL_RELEASE = "7.3.4+deb13-riscv64"
# The trailing space rejects longer releases with the same prefix, such as
# 7.3.4+deb13-riscv64-debug.
KERNEL_BANNER = f"Linux version {KERNEL_RELEASE} "
# The linux-headers/linux-kbuild trees are named after the ABI, the release
# without the architecture suffix.
KERNEL_ABI = "7.3.4+deb13"


@dataclass(frozen=True)
class DebianPackage:
    """One pinned .deb: its name, architecture, size and sha256."""

    name: str
    arch: str
    size: int
    sha256: str
    # Paths to retain inside the package; extract() defines prefix matching.
    members: tuple[str, ...]

    @property
    def filename(self) -> str:
        """Return the .deb file name, as the pool directory spells it."""
        return f"{self.name}_{SOURCE_VERSION}_{self.arch}.deb"

    @property
    def url(self) -> str:
        """Return the snapshot.debian.org URL of this .deb."""
        return f"{SNAPSHOT_BASE}/{urllib.parse.quote(self.filename)}"


# Debian 7.3 splits the kernel image and metadata out of the linux-image
# metapackage: linux-binary carries the uncompressed flat RISC-V Image (under
# usr/lib/modules/<release>/vmlinuz despite the filename) and linux-base
# carries the kernel configuration.
KERNEL_PACKAGE = DebianPackage(
    name=f"linux-binary-{KERNEL_RELEASE}",
    arch="riscv64",
    size=9_840_336,
    sha256="19baeba7fae2adc9e56f478ad36bb6b52c4b7094944baae8f54a791a5f682b95",
    members=(f"usr/lib/modules/{KERNEL_RELEASE}/vmlinuz",),
)
KERNEL_BASE_PACKAGE = DebianPackage(
    name=f"linux-base-{KERNEL_RELEASE}",
    arch="riscv64",
    size=1_131_616,
    sha256="24252a148269a01a5aa9ba9ff748325a0556a78fa2103b5ef5863c10070f86fd",
    members=(f"usr/lib/modules/{KERNEL_RELEASE}/config",),
)

# The common headers supply the Makefile; architecture headers add .config,
# Module.symvers, and generated headers. linux-kbuild supplies host tools
# (fixdep, modpost, genksyms), so use amd64 tools with riscv64 headers.
#
# Omit the headers' vmlinux so kbuild skips module BTF rather than requiring
# pahole, which the frost image does not include.
HEADER_PACKAGES = (
    DebianPackage(
        name=f"linux-headers-{KERNEL_ABI}-common",
        arch="all",
        size=11_206_644,
        sha256="886647d4a7b05d2aedd22f8e16917c5b75e97e8946966d6bac48962c40b19a06",
        members=(f"usr/src/linux-headers-{KERNEL_ABI}-common/",),
    ),
    DebianPackage(
        name=f"linux-headers-{KERNEL_RELEASE}",
        arch="riscv64",
        size=1_562_692,
        sha256="a3ab93406e1d0185f10ab319bc7df3c1e27d947ad435fe519119f3765a6b8aa1",
        members=(
            f"usr/src/linux-headers-{KERNEL_RELEASE}/.config",
            f"usr/src/linux-headers-{KERNEL_RELEASE}/.kernelvariables",
            f"usr/src/linux-headers-{KERNEL_RELEASE}/Makefile",
            f"usr/src/linux-headers-{KERNEL_RELEASE}/Module.symvers",
            f"usr/src/linux-headers-{KERNEL_RELEASE}/arch/",
            f"usr/src/linux-headers-{KERNEL_RELEASE}/include/",
            f"usr/src/linux-headers-{KERNEL_RELEASE}/scripts",
            f"usr/src/linux-headers-{KERNEL_RELEASE}/tools",
        ),
    ),
    DebianPackage(
        name=f"linux-kbuild-{KERNEL_ABI}",
        arch="amd64",
        size=1_444_904,
        sha256="248cce12d48862f7d38ca51efdb759c031192543d144f18bd36a5df37f156244",
        members=(f"usr/lib/linux-kbuild-{KERNEL_ABI}/",),
    ),
)

PACKAGES = (KERNEL_PACKAGE, KERNEL_BASE_PACKAGE, *HEADER_PACKAGES)

# --- Cache layout -----------------------------------------------------------
# Inside the checkout, like Buildroot's linux/dl and linux/ccache, so the
# container (which mounts only the checkout) and native tools share one cache.
DEFAULT_CACHE = REPO_ROOT / "linux" / "debian-kernel"
CACHE_ENV = "FROST_DEBIAN_KERNEL_CACHE"
# Bump when extraction, fixups, or cache layout change to invalidate reuse.
EXTRACT_VERSION = 3
# Digest characters used in directory names.
KEY_LENGTH = 16


# --- The module build -------------------------------------------------------
@dataclass(frozen=True)
class Driver:
    """An out-of-tree FROST driver, built for the pinned kernel and loaded at boot.

    ``name`` is the module's name and its one source file's stem, in
    ``directory``. ``env`` names a prebuilt module to use instead. The test
    initramfs's ``init_script`` loads it and prints ``pass_token`` or
    ``fail_token``.
    """

    name: str
    directory: Path
    env: str
    pass_token: str
    fail_token: str
    init_script: str
    description: str


# Runs from Buildroot's /etc/init.d/rcS, which the overlay inittab invokes as a
# sysinit entry, so the modules load before the getty and before any network
# test. S03 and S04 put them after the stock S01/S02 scripts.
NET10G = Driver(
    name="frost_net10g",
    directory=REPO_ROOT / "linux" / "frost-net10g",
    env="FROST_NET10G_MODULE",
    pass_token="FROST_NET10G_MODULE_PASS",
    fail_token="FROST_NET10G_MODULE_FAIL",
    init_script="etc/init.d/S03frost-net10g",
    description="the FROST NIC driver",
)
MEMERR = Driver(
    name="frost_memerr",
    directory=REPO_ROOT / "linux" / "frost-memerr",
    env="FROST_MEMERR_MODULE",
    pass_token="FROST_MEMERR_MODULE_PASS",
    fail_token="FROST_MEMERR_MODULE_FAIL",
    init_script="etc/init.d/S04frost-memerr",
    description="the FROST memory error unit driver",
)
DRIVERS = (NET10G, MEMERR)
# The NIC driver's names, which the boot gates use.
DRIVER_DIR = NET10G.directory
MODULE_NAME = NET10G.name
# Debian's .kernelvariables overrides CROSS_COMPILE to this prefix, so the
# module build answers to it with wrapper scripts around whatever riscv64
# Linux-target toolchain is installed (FROST_LINUX_CROSS_COMPILE).
DEBIAN_CROSS_COMPILE = "riscv64-linux-gnu-"
CROSS_ENV = "FROST_LINUX_CROSS_COMPILE"
DEFAULT_CROSS = "riscv64-linux-"
# Bumped when the wrapper set or the build command changes.
BUILD_VERSION = 1
# An optional prebuilt module, named by its driver's env. It must match
# KERNEL_RELEASE; no headers-based validation is performed on it.
MODULE_ENV = NET10G.env

# The tokens the NIC module's init script prints (see module_cpio()), which
# fpga/linux_boot_soak.py and CI's QEMU boot job check. CI's job also checks
# MEMERR.pass_token.
MODULE_PASS_TOKEN = NET10G.pass_token
MODULE_FAIL_TOKEN = NET10G.fail_token
# The line a healthy boot prints, and the pattern fpga/linux_boot_soak.py
# matches it with. The lookahead keeps a longer release, which has this line as
# a prefix, from matching.
MODULE_PASS_LINE = f"{MODULE_PASS_TOKEN} {KERNEL_RELEASE}"
MODULE_PASS_RE = re.compile(re.escape(MODULE_PASS_LINE) + r"(?![\w.+-])")
# The memory error module's line, which the soak requires too.
MEMERR_PASS_LINE = f"{MEMERR.pass_token} {KERNEL_RELEASE}"
MEMERR_PASS_RE = re.compile(re.escape(MEMERR_PASS_LINE) + r"(?![\w.+-])")
MODULE_INIT_SCRIPT = NET10G.init_script

# Require this token in the base archive's frost_stress to check counter support.
# fpga/hw_regression.py also reads it from the Debian root's program.
INITRAMFS_COUNTER_TOKEN = "FROST_COUNTERS"
INITRAMFS_COUNTER_PROGRAM = "usr/bin/frost_stress"
# Buildroot does not notice an edited package source on its own.
FROST_STRESS_REBUILD = (
    "make -C linux/buildroot O=<build dir> frost-stress-rebuild && "
    "make -C linux/buildroot O=<build dir>"
)


def cache_dir(cache: Path | str | None = None) -> Path:
    """Return the cache directory: the argument, the environment, or default."""
    if cache is not None:
        return Path(cache).resolve()
    from_env = os.environ.get(CACHE_ENV, "")
    return Path(from_env).resolve() if from_env else DEFAULT_CACHE


@contextlib.contextmanager
def cache_lock(cache: Path | str | None = None) -> Iterator[None]:
    """Hold the exclusive cache lock during mutation.

    Readers can use immutable published directories without locking. Copy
    verified module bytes under the cache lock. Builders serialize to avoid
    duplicate work or conflicting staging.
    """
    directory = cache_dir(cache)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def staging_dir(cache: Path | str | None = None) -> Path:
    """Return a fresh private directory to build a cache entry in."""
    staging = cache_dir(cache) / "staging" / f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    staging.mkdir(parents=True)
    return staging


def publish(staged: Path, final: Path) -> Path:
    """Publish a complete cache entry by atomic rename.

    Readers see either no entry or the whole entry. If another builder has
    published the same inputs, discard this staging directory.
    """
    try:
        staged.rename(final)
    except OSError:
        shutil.rmtree(staged, ignore_errors=True)
    return final


def pin_digest() -> str:
    """Return a digest of the pin, so a changed pin names a new cache entry."""
    parts = [str(EXTRACT_VERSION), SNAPSHOT, SOURCE_VERSION, KERNEL_RELEASE]
    parts += [f"{p.filename}:{p.sha256}:{'|'.join(p.members)}" for p in PACKAGES]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:KEY_LENGTH]


def sysroot(cache: Path | str | None = None) -> Path:
    """Return the directory the packages extract into, keeping Debian's paths."""
    return cache_dir(cache) / f"sysroot-{pin_digest()}"


def kernel_image(cache: Path | str | None = None) -> Path:
    """Return the path of the flat kernel ``Image`` inside the cache."""
    return sysroot(cache) / "usr" / "lib" / "modules" / KERNEL_RELEASE / "vmlinuz"


def kernel_build_dir(cache: Path | str | None = None) -> Path:
    """Return the headers tree a module build runs ``make -C`` against."""
    return sysroot(cache) / "usr" / "src" / f"linux-headers-{KERNEL_RELEASE}"


def symvers(cache: Path | str | None = None) -> Path:
    """Return the pinned kernel's exported-symbol versions."""
    return kernel_build_dir(cache) / "Module.symvers"


# Record required_files() sizes to detect truncated or incomplete extractions.
MANIFEST_NAME = ".frost-manifest"


def required_files(root: Path) -> dict[str, Path]:
    """Return the paths a complete extraction must hold, keyed by a short name."""
    modules = root / "usr" / "lib" / "modules" / KERNEL_RELEASE
    headers = root / "usr" / "src" / f"linux-headers-{KERNEL_RELEASE}"
    kbuild = root / "usr" / "lib" / f"linux-kbuild-{KERNEL_ABI}"
    return {
        "image": modules / "vmlinuz",
        "config": modules / "config",
        "headers-makefile": headers / "Makefile",
        "headers-config": headers / ".config",
        "symvers": headers / "Module.symvers",
        "common-makefile": (
            root / "usr" / "src" / f"linux-headers-{KERNEL_ABI}-common" / "Makefile"
        ),
        "fixdep": kbuild / "scripts" / "basic" / "fixdep",
        "modpost": kbuild / "scripts" / "mod" / "modpost",
    }


def write_manifest(root: Path) -> None:
    """Record the size of every required file, for validation on reuse."""
    lines = [
        f"{name} {path.stat().st_size}"
        for name, path in sorted(required_files(root).items())
    ]
    (root / MANIFEST_NAME).write_text("\n".join(lines) + "\n")


def manifest_holds(root: Path) -> bool:
    """Return True when every required file is present at its recorded size."""
    manifest = root / MANIFEST_NAME
    recorded: dict[str, str] = {}
    try:
        for line in manifest.read_text().splitlines():
            name, size = line.split(" ", 1)
            if name in recorded:
                return False
            recorded[name] = size
    except (FileNotFoundError, IsADirectoryError, ValueError):
        # A missing file, directory, partial record or decoding error requires repair.
        return False
    paths = required_files(root)
    if set(recorded) != set(paths):
        return False
    for name, path in paths.items():
        if not path.exists() or str(path.stat().st_size) != recorded[name]:
            return False
    return True


def download(package: DebianPackage, dl_dir: Path) -> Path:
    """Return a cached or downloaded .deb with the pinned size and SHA-256.

    Retry transient transfers into a temporary file. Publish the file only
    after validating the pinned size and checksum.
    """
    dl_dir.mkdir(parents=True, exist_ok=True)
    path = dl_dir / package.filename
    if path.exists() and path.stat().st_size == package.size:
        if file_digest(path) == package.sha256:
            return path
    log(f"fetching {package.filename}")
    temporary = dl_dir / f".{package.filename}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        for delay in (*DOWNLOAD_DELAYS, None):
            digest = hashlib.sha256()
            size = 0
            try:
                with urllib.request.urlopen(package.url, timeout=120) as response:
                    length = getattr(response, "length", None)
                    expected = package.size if length is None else length
                    with temporary.open("wb") as out:
                        while chunk := response.read(1 << 20):
                            digest.update(chunk)
                            size += len(chunk)
                            out.write(chunk)
                    # A sized HTTP read can return EOF without raising on a
                    # truncated response. A complete response still needs the pin.
                    if size < expected:
                        raise ConnectionError(
                            f"short transfer: expected {expected} bytes, got {size}"
                        )
            except urllib.error.HTTPError as error:
                error.close()
                if delay is None or error.code not in TRANSIENT_HTTP:
                    raise
            except urllib.error.URLError as error:
                if delay is None or not isinstance(
                    error.reason, (ConnectionError, TimeoutError, socket.gaierror)
                ):
                    raise
            except (ConnectionError, TimeoutError, http.client.IncompleteRead):
                if delay is None:
                    raise
            else:
                break
            log(
                f"transient transfer error for {package.filename}, retrying in {delay}s"
            )
            time.sleep(delay)
        if size != package.size or digest.hexdigest() != package.sha256:
            raise RuntimeError(
                f"{package.url}: expected {package.size} bytes sha256 "
                f"{package.sha256}, got {size} bytes sha256 {digest.hexdigest()}"
            )
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def file_digest(path: Path) -> str:
    """Return a file's sha256, read in chunks rather than all at once."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def deb_data_tar(deb: Path) -> bytes:
    """Return the data.tar member of a .deb (an ar archive) as bytes.

    The ar container is parsed here, with no dependency on dpkg-deb or ar;
    tarfile handles the xz compression inside.
    """
    with deb.open("rb") as handle:
        if handle.read(8) != b"!<arch>\n":
            raise RuntimeError(f"{deb}: not an ar archive")
        while True:
            header = handle.read(60)
            if len(header) < 60:
                raise RuntimeError(f"{deb}: no data.tar member")
            name = header[0:16].decode("ascii").strip().rstrip("/")
            size = int(header[48:58].decode("ascii").strip())
            payload = handle.read(size)
            if size % 2:
                handle.read(1)
            if name.startswith("data.tar"):
                return payload


def extract(package: DebianPackage, deb: Path, destination: Path) -> int:
    """Extract the package's wanted members into destination; return the count.

    Members are selected by the prefixes in ``package.members``: a prefix
    ending in ``/`` takes the whole subtree, any other names one file or
    symlink.
    """
    wanted = 0
    with tarfile.open(fileobj=io.BytesIO(deb_data_tar(deb)), mode="r:*") as tar:
        for member in tar:
            name = member.name.removeprefix("./").lstrip("/")
            if not any(
                name.startswith(prefix) if prefix.endswith("/") else name == prefix
                for prefix in package.members
            ):
                continue
            member.name = name
            tar.extract(member, destination, filter="tar")
            wanted += 1
    if wanted == 0:
        raise RuntimeError(f"{deb}: none of {package.members} is in the package")
    return wanted


def fix_headers_tree(root: Path) -> None:
    """Make the extracted headers tree buildable outside /usr/src.

    Debian's architecture Makefile names both ``KBUILD_OUTPUT`` and the common
    tree by absolute paths under ``/usr/src``, which only resolve when the
    packages are installed. Rewrite both relative to the Makefile; the tree's
    ``scripts`` and ``tools`` symlinks into linux-kbuild are already relative
    and resolve inside the extracted sysroot.
    """
    arch_makefile = (
        root / "usr" / "src" / f"linux-headers-{KERNEL_RELEASE}" / "Makefile"
    )
    kbuild_output = f"KBUILD_OUTPUT=/usr/src/linux-headers-{KERNEL_RELEASE}"
    absolute = f"/usr/src/linux-headers-{KERNEL_ABI}-common/Makefile"
    text = arch_makefile.read_text()
    if absolute not in text:
        raise RuntimeError(
            f"{arch_makefile}: expected an include of {absolute}; the packaging "
            "changed, so re-check this fixup against the new layout"
        )
    if kbuild_output not in text:
        raise RuntimeError(
            f"{arch_makefile}: expected {kbuild_output}; the packaging "
            "changed, so re-check this fixup against that layout"
        )
    relative = (
        "$(dir $(lastword $(MAKEFILE_LIST)))"
        f"../linux-headers-{KERNEL_ABI}-common/Makefile"
    )
    arch_makefile.write_text(
        "# Rewritten by linux/debian_kernel.py: Debian's own lines name\n"
        "# /usr/src by absolute path, which only resolves once the packages\n"
        "# are installed under /usr/src.\n"
        "KBUILD_OUTPUT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))\n"
        f"include {relative}\n"
    )
    # The wrappers from toolchain_bin() answer only to DEBIAN_CROSS_COMPILE, so
    # refuse a tree whose .kernelvariables does not set that prefix.
    variables = (
        root / "usr" / "src" / f"linux-headers-{KERNEL_RELEASE}" / ".kernelvariables"
    )
    if f"CROSS_COMPILE = {DEBIAN_CROSS_COMPILE}" not in variables.read_text():
        raise RuntimeError(
            f"{variables}: no 'CROSS_COMPILE = {DEBIAN_CROSS_COMPILE}'; update "
            "DEBIAN_CROSS_COMPILE in linux/debian_kernel.py to the new prefix"
        )


REQUIRED_IRQCHIP_CONFIG = (
    "CONFIG_RISCV_APLIC",
    "CONFIG_RISCV_APLIC_MSI",
    "CONFIG_RISCV_IMSIC",
)
REQUIRED_ISA_CONFIG = (
    "CONFIG_RISCV_ISA_SUPM",
    "CONFIG_RISCV_ISA_V",
    "CONFIG_RISCV_ISA_SVPBMT",
    "CONFIG_RISCV_ISA_ZICBOM",
    "CONFIG_RISCV_ISA_ZICBOZ",
    "CONFIG_RISCV_ISA_SVNAPOT",
    "CONFIG_RISCV_MISALIGNED",
    "CONFIG_RISCV_PMU_SBI",
)
REQUIRED_DRIVER_CONFIG = (
    "CONFIG_SERIAL_8250",
    "CONFIG_SERIAL_8250_CONSOLE",
    "CONFIG_SERIAL_OF_PLATFORM",
    "CONFIG_POWER_RESET_SYSCON",
    "CONFIG_PAGE_POOL",
    "CONFIG_NET_DEVLINK",
    "CONFIG_DEBUG_FS",
)
REQUIRED_SECURITY_CONFIG = (
    "CONFIG_STRICT_DEVMEM",
    "CONFIG_IO_STRICT_DEVMEM",
)
REQUIRED_KERNEL_CONFIG = (
    *REQUIRED_IRQCHIP_CONFIG,
    *REQUIRED_ISA_CONFIG,
    *REQUIRED_DRIVER_CONFIG,
    *REQUIRED_SECURITY_CONFIG,
)


def check_interrupt_config(root: Path) -> None:
    """Require FROST's interrupt, ISA, driver and /dev/mem options to be built in."""
    config = required_files(root)["config"]
    settings = set(config.read_text().splitlines())
    missing = [name for name in REQUIRED_KERNEL_CONFIG if f"{name}=y" not in settings]
    if missing:
        raise RuntimeError(
            f"{config}: missing required built-in kernel options: {', '.join(missing)}"
        )


def fetch(cache: Path | str | None = None, dl_dir: Path | None = None) -> Path:
    """Download, verify, and extract pinned packages; return the sysroot.

    Reuse an extraction with a valid manifest; replace an invalid one under the lock.
    """
    root = sysroot(cache)
    if manifest_holds(root):
        check_interrupt_config(root)
        return root
    with cache_lock(cache):
        if manifest_holds(root):  # another builder finished while we waited
            check_interrupt_config(root)
            return root
        if root.exists():
            log(f"{root.name} is incomplete; extracting it again")
            shutil.rmtree(root)
        downloads = dl_dir if dl_dir is not None else cache_dir(cache) / "dl"
        debs = [(package, download(package, downloads)) for package in PACKAGES]
        staging = staging_dir(cache)
        try:
            staged = staging / root.name
            staged.mkdir()
            for package, deb in debs:
                extract(package, deb, staged)
            fix_headers_tree(staged)
            check_interrupt_config(staged)
            write_manifest(staged)
            publish(staged, root)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    if not manifest_holds(root):
        raise RuntimeError(f"{root}: extraction did not produce a complete tree")
    log(f"{KERNEL_RELEASE} extracted into {root}")
    return root


def cross_prefix(cross: str | None = None) -> str:
    """Return the riscv64 Linux-target cross prefix to build the module with."""
    return cross or os.environ.get(CROSS_ENV) or DEFAULT_CROSS


def toolchain_identity(cross: str | None = None) -> tuple[Path, str]:
    """Return the compiler found on PATH and a string that identifies it.

    The identity is hashed into the names of the wrapper and module
    directories (see module_dir()).
    """
    prefix = cross_prefix(cross)
    resolved = shutil.which(f"{prefix}gcc")
    if resolved is None:
        raise RuntimeError(
            f"{prefix}gcc is not on PATH: the module needs a riscv64 "
            f"Linux-target cross toolchain (the frost image ships one; set "
            f"{CROSS_ENV} or --cross for another)"
        )
    # Preserve the invocation name: Bootlin and Buildroot wrappers use it to
    # choose the tool. resolve() would lose that name.
    compiler = Path(resolved)
    version = subprocess.run(
        [str(compiler), "--version"], capture_output=True, text=True, check=True
    ).stdout.splitlines()[0]
    machine = subprocess.run(
        [str(compiler), "-dumpmachine"], capture_output=True, text=True, check=True
    ).stdout.strip()
    identity = "\n".join([str(BUILD_VERSION), str(compiler), version, machine])
    return compiler, identity


def toolchain_bin(cache: Path | str | None = None, cross: str | None = None) -> Path:
    """Publish wrappers for Debian's cross prefix and return their directory.

    Debian's headers force ``riscv64-linux-gnu-``. Use scripts, not symlinks:
    toolchain wrappers may choose their binary by invocation name. Separate
    directories by toolchain identity, and rebuild incomplete ones under the lock.
    """
    compiler, identity = toolchain_identity(cross)
    key = hashlib.sha256(identity.encode()).hexdigest()[:KEY_LENGTH]
    out = cache_dir(cache) / f"toolchain-{key}"
    marker = out / ".complete"
    if marker.exists():
        return out
    prefix = cross_prefix(cross)
    # The prefix may be absolute (Buildroot's post-image hook passes
    # $HOST_DIR/bin/riscv64-linux-); only its last component names the tools.
    base = Path(prefix).name
    tool_dir = compiler.parent
    with cache_lock(cache):
        if marker.exists():
            return out
        if out.exists():
            # publish() cannot rename the new entry onto a nonempty directory.
            log(f"{out.name} is incomplete; writing its wrappers again")
            shutil.rmtree(out)
        staging = staging_dir(cache)
        try:
            staged = staging / out.name
            staged.mkdir()
            for tool in sorted(tool_dir.glob(f"{base}*")):
                if not tool.is_file() or not os.access(tool, os.X_OK):
                    continue
                wrapper = staged / f"{DEBIAN_CROSS_COMPILE}{tool.name[len(base) :]}"
                wrapper.write_text(f'#!/bin/sh\nexec "{tool}" "$@"\n')
                wrapper.chmod(0o755)
            if not (staged / f"{DEBIAN_CROSS_COMPILE}objcopy").exists():
                raise RuntimeError(
                    f"{tool_dir}: no {base}objcopy; the module's metadata cannot "
                    "be verified without it"
                )
            (staged / ".complete").write_text(identity + "\n")
            publish(staged, out)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    if not marker.exists():
        raise RuntimeError(f"{out}: the toolchain wrappers were not published")
    return out


def module_dir(
    cache: Path | str | None = None,
    cross: str | None = None,
    driver: Driver = NET10G,
) -> Path:
    """Return a driver's build directory for this pin and toolchain.

    kbuild records Debian's compiler name and the headers path. Separate input
    versions so changes behind those names cannot leave stale objects.
    """
    _, identity = toolchain_identity(cross)
    key = hashlib.sha256(f"{pin_digest()}\n{identity}".encode()).hexdigest()
    return cache_dir(cache) / f"module-{key[:KEY_LENGTH]}" / driver.name


def module_path(
    cache: Path | str | None = None,
    cross: str | None = None,
    driver: Driver = NET10G,
) -> Path:
    """Return the path of a driver's built module inside the cache."""
    return module_dir(cache, cross, driver) / f"{driver.name}.ko"


def elf_section(module: Path, section: str, objcopy: str) -> bytes:
    """Return one section of an ELF object as raw bytes."""
    out = module.parent / f".{module.name}.{section.strip('.')}.bin"
    subprocess.run(
        [objcopy, "-O", "binary", f"--only-section={section}", str(module), str(out)],
        check=True,
        capture_output=True,
    )
    try:
        return out.read_bytes()
    finally:
        out.unlink(missing_ok=True)


def module_info(module: Path, objcopy: str) -> dict[str, list[str]]:
    """Return the module's .modinfo key/value pairs, values grouped by key."""
    fields: dict[str, list[str]] = {}
    for entry in elf_section(module, ".modinfo", objcopy).split(b"\0"):
        if not entry:
            continue
        key, _, value = entry.decode().partition("=")
        fields.setdefault(key, []).append(value)
    return fields


# struct modversion_info: an unsigned long CRC then a 56-byte name, one per
# symbol the module imports (include/linux/module.h, MODULE_NAME_LEN).
MODVERSION_ENTRY = 64


def module_symbol_crcs(module: Path, objcopy: str) -> dict[str, int]:
    """Return the CRC the module recorded for every symbol it imports."""
    blob = elf_section(module, "__versions", objcopy)
    if not blob or len(blob) % MODVERSION_ENTRY:
        raise RuntimeError(
            f"{module}: __versions is {len(blob)} bytes, not a whole number of "
            f"{MODVERSION_ENTRY}-byte entries; the pin sets CONFIG_MODVERSIONS, "
            "so the module must carry symbol CRCs"
        )
    crcs = {}
    for offset in range(0, len(blob), MODVERSION_ENTRY):
        (crc,) = struct.unpack_from("<Q", blob, offset)
        name = blob[offset + 8 : offset + MODVERSION_ENTRY].split(b"\0")[0].decode()
        crcs[name] = crc
    return crcs


def kernel_symbol_crcs(path: Path) -> dict[str, int]:
    """Return the exported-symbol CRCs of Module.symvers."""
    crcs = {}
    for line in path.read_text().splitlines():
        fields = line.split("\t")
        if len(fields) >= 2:
            crcs[fields[1]] = int(fields[0], 16) & 0xFFFFFFFF
    return crcs


def kernel_uses_modversions(cache: Path | str | None = None) -> bool:
    """Return True when the pinned kernel enables CONFIG_MODVERSIONS."""
    files = required_files(sysroot(cache))
    for key in ("config", "headers-config"):
        path = files[key]
        if path.is_file():
            return "CONFIG_MODVERSIONS=y" in path.read_text().splitlines()
    return False


def verify_module(
    module: Path, cache: Path | str | None, objcopy: str, name: str = MODULE_NAME
) -> None:
    """Require the module's name, the pinned release, and matching ABI metadata.

    When CONFIG_MODVERSIONS is enabled, Linux ignores vermagic's release field,
    so check both the release and symbol CRCs against Module.symvers. When
    CONFIG_MODVERSIONS is disabled (Debian 7.3), reject modversions modules and
    require an exact vermagic release match.
    """
    fields = module_info(module, objcopy)
    if fields.get("name") != [name]:
        raise RuntimeError(f"{module}: modinfo name is {fields.get('name')}")
    magic = (fields.get("vermagic") or [""])[0]
    tokens = magic.split()
    if not tokens or tokens[0] != KERNEL_RELEASE:
        raise RuntimeError(
            f"{module}: vermagic {magic!r} is not {KERNEL_RELEASE}'s; it was "
            "built against another kernel's headers"
        )
    if kernel_uses_modversions(cache):
        if "modversions" not in tokens:
            raise RuntimeError(
                f"{module}: vermagic {magic!r} has no modversions; the pin sets "
                "CONFIG_MODVERSIONS"
            )
        exported = kernel_symbol_crcs(symvers(cache))
        wrong = {
            sym: crc
            for sym, crc in module_symbol_crcs(module, objcopy).items()
            if exported.get(sym) != (crc & 0xFFFFFFFF)
        }
        if wrong:
            raise RuntimeError(
                f"{module}: {len(wrong)} symbol CRCs do not match "
                f"{symvers(cache)}: {sorted(wrong)[:5]}"
            )
    elif "modversions" in tokens:
        raise RuntimeError(
            f"{module}: vermagic {magic!r} carries modversions; the pinned "
            "kernel disables CONFIG_MODVERSIONS"
        )


@contextlib.contextmanager
def _locked_module(
    cache: Path | str | None = None,
    cross: str | None = None,
    driver: Driver = NET10G,
) -> Iterator[Path]:
    """Keep the verified build locked until its caller finishes reading.

    Hold the cache lock and update only changed driver sources for kbuild.
    Pass CC explicitly to avoid requiring Debian's versioned compiler name.
    Delete the module and fail if its metadata or symbol CRCs do not match.
    """
    fetch(cache)
    build = module_dir(cache, cross, driver)
    module = build / f"{driver.name}.ko"
    bin_dir = toolchain_bin(cache, cross)
    environment = dict(os.environ)
    environment["PATH"] = f"{bin_dir}{os.pathsep}{environment.get('PATH', '')}"
    objcopy = str(bin_dir / f"{DEBIAN_CROSS_COMPILE}objcopy")
    with cache_lock(cache):
        build.mkdir(parents=True, exist_ok=True)
        for name in ("Makefile", f"{driver.name}.c"):
            source = (driver.directory / name).read_bytes()
            staged = build / name
            if not staged.exists() or staged.read_bytes() != source:
                staged.write_bytes(source)
        run_logged(
            [
                "make",
                "-C",
                str(kernel_build_dir(cache)),
                f"M={build}",
                f"CC={DEBIAN_CROSS_COMPILE}gcc",
                "modules",
            ],
            env=environment,
        )
        # Strip debug information to reduce the JTAG load; INSTALL_MOD_STRIP=1
        # uses the same command.
        run_logged(
            [f"{DEBIAN_CROSS_COMPILE}strip", "--strip-debug", str(module)],
            env=environment,
        )
        try:
            verify_module(module, cache, objcopy, driver.name)
        except Exception:
            # Leave nothing behind at the path a consumer reads: a rejected
            # module must not look like a built one to the next run.
            module.unlink(missing_ok=True)
            raise
        yield module


def build_module(
    cache: Path | str | None = None,
    cross: str | None = None,
    driver: Driver = NET10G,
) -> Path:
    """Build a driver and return its cache path, reusable by later builds."""
    with _locked_module(cache, cross, driver) as module:
        return module


def build_module_bytes(
    cache: Path | str | None = None,
    cross: str | None = None,
    driver: Driver = NET10G,
) -> bytes:
    """Build a driver and return its verified bytes before releasing the lock."""
    with _locked_module(cache, cross, driver) as module:
        return module.read_bytes()


# --- The initramfs ----------------------------------------------------------
# The kernel unpacks concatenated newc archives in order. Append the modules
# and loaders without changing or rebuilding Buildroot's rootfs.cpio.
CPIO_MAGIC = b"070701"
CPIO_TRAILER = "TRAILER!!!"
# Every newc member is padded to 4 bytes. Between two archives the kernel's
# unpacker skips NUL padding and then requires 4-byte alignment
# (init/initramfs.c, do_reset), so an archive to append to must be a multiple
# of 4 bytes long. Our own archive is padded to 512 bytes, like one GNU cpio
# writes.
CPIO_ALIGN = 4
CPIO_BLOCK = 512


def cpio_entry(name: str, mode: int, data: bytes = b"", *, ino: int = 0) -> bytes:
    """Return one newc cpio member: 110-byte header, padded name, padded data."""
    nlink = 2 if mode & 0o040000 else 1
    fields = (
        ino,
        mode,
        0,  # uid: root
        0,  # gid: root
        nlink,
        0,  # mtime: fixed, so the composed archive is reproducible
        len(data),
        0,  # devmajor
        0,  # devminor
        0,  # rdevmajor
        0,  # rdevminor
        len(name) + 1,
        0,  # check: unused by the newc format
    )
    header = CPIO_MAGIC + b"".join(b"%08X" % field for field in fields)
    out = header + name.encode() + b"\0"
    out += b"\0" * (-len(out) % CPIO_ALIGN)
    out += data
    out += b"\0" * (-len(data) % CPIO_ALIGN)
    return out


def cpio_members(archive: bytes) -> Iterator[tuple[str, int, bytes]]:
    """Yield (name, mode, data) for every member of concatenated newc archives.

    Like the kernel's unpacker, it skips the NUL padding between archives, so
    it sees the members of every archive in the file, not only the first.
    """
    at = 0
    while at < len(archive):
        if archive[at] == 0:  # padding between or after archives
            at += 1
            continue
        if archive[at : at + len(CPIO_MAGIC)] != CPIO_MAGIC:
            raise RuntimeError(f"offset {at}: not a newc cpio header")
        if at + 110 > len(archive):
            raise RuntimeError(f"offset {at}: the cpio header is truncated")
        try:
            fields = [
                int(archive[at + 6 + 8 * i : at + 14 + 8 * i], 16) for i in range(13)
            ]
        except ValueError as bad:
            raise RuntimeError(f"offset {at}: unreadable cpio header: {bad}") from bad
        mode, size, namesize = fields[1], fields[6], fields[11]
        at += 110
        name = archive[at : at + namesize - 1].decode()
        at += namesize
        at += -at % CPIO_ALIGN
        data = archive[at : at + size]
        at += size
        at += -at % CPIO_ALIGN
        if name != CPIO_TRAILER:
            yield name, mode, data


def init_script(driver: Driver, release: str = KERNEL_RELEASE) -> str:
    """Return the startup script that loads one driver's module.

    Check ``uname -r`` before loading so the pass token always identifies the
    pinned release, including on kernels that enable CONFIG_MODVERSIONS.
    """
    return f"""#!/bin/sh
# Generated by linux/debian_kernel.py: load {driver.description}, which is a
# module because Debian's kernel has none built in. Check uname -r before
# insmod so the pass token always identifies the pinned release even when a
# kernel enables CONFIG_MODVERSIONS and ignores vermagic's release field.
MODULE=/lib/modules/{release}/{driver.name}.ko
EXPECT={release}
case "$1" in
start)
\tRUNNING=$(uname -r)
\tif [ "$RUNNING" != "$EXPECT" ]; then
\t\techo "{driver.fail_token} kernel $RUNNING is not $EXPECT"
\telif insmod "$MODULE"; then
\t\techo "{driver.pass_token} $RUNNING"
\telse
\t\techo "{driver.fail_token} insmod $MODULE"
\tfi
\t;;
stop)
\trmmod {driver.name} 2>/dev/null
\t;;
esac
# Never stop rcS: the token above is what the boot gates judge.
exit 0
"""


def module_cpio(
    modules: Mapping[Driver, bytes], release: str = KERNEL_RELEASE
) -> bytes:
    """Return a cpio archive containing driver modules and their loaders.

    ``/etc/init.d/rcS`` runs each driver's init_script(). insmod uses a path
    without depmod metadata; include modules.dep for interactive modprobe use.
    """
    directories = (
        "etc",
        "etc/init.d",
        "lib",
        "lib/modules",
        f"lib/modules/{release}",
    )
    out = b""
    ino = 1
    for name in directories:
        out += cpio_entry(name, 0o040755, ino=ino)
        ino += 1
    members = [
        (f"lib/modules/{release}/{driver.name}.ko", 0o100644, module)
        for driver, module in modules.items()
    ]
    dependencies = "".join(f"{driver.name}.ko:\n" for driver in modules)
    members.append(
        (f"lib/modules/{release}/modules.dep", 0o100644, dependencies.encode())
    )
    members += [
        (driver.init_script, 0o100755, init_script(driver, release).encode())
        for driver in modules
    ]
    for name, mode, data in members:
        out += cpio_entry(name, mode, data, ino=ino)
        ino += 1
    out += cpio_entry(CPIO_TRAILER, 0)
    return out + b"\0" * (-len(out) % CPIO_BLOCK)


def prebuilt_module(
    driver: Driver = NET10G, module: Path | str | None = None
) -> Path | None:
    """Return a driver's module built elsewhere, from the argument or its env."""
    named = module if module is not None else os.environ.get(driver.env) or None
    return Path(named) if named is not None else None


def check_base_initramfs(base: Path, payload: bytes) -> None:
    """Require CPIO_ALIGN byte alignment and a counter-capable frost_stress.

    Check for INITRAMFS_COUNTER_TOKEN in the program before appending an archive.
    The kernel unpacks concatenated archives in order, so a later copy replaces
    an earlier one: every copy must be a regular file that holds the token,
    whichever way its path is spelled. Links are not followed.
    """
    if len(payload) % CPIO_ALIGN:
        raise RuntimeError(
            f"{base}: {len(payload)} bytes is not a multiple of {CPIO_ALIGN}; "
            "the kernel's unpacker rejects the padding between two archives "
            "unless the remainder is aligned (init/initramfs.c, do_reset)"
        )
    programs = [
        (mode, data)
        for name, mode, data in cpio_members(payload)
        if os.path.normpath(f"/{name}").lstrip("/") == INITRAMFS_COUNTER_PROGRAM
    ]
    if not programs:
        raise RuntimeError(f"{base}: holds no /{INITRAMFS_COUNTER_PROGRAM}")
    if not all(stat.S_ISREG(mode) for mode, _ in programs):
        raise RuntimeError(
            f"{base}: its /{INITRAMFS_COUNTER_PROGRAM} is not a regular file"
        )
    if any(INITRAMFS_COUNTER_TOKEN.encode() not in data for _, data in programs):
        raise RuntimeError(
            f"{base}: its /{INITRAMFS_COUNTER_PROGRAM} predates "
            f"{INITRAMFS_COUNTER_TOKEN}, so the archive is out of date. "
            f"Rebuild the test userspace:\n"
            f"  {FROST_STRESS_REBUILD}"
        )


def compose_initramfs(
    base: Path,
    out: Path,
    cache: Path | str | None = None,
    cross: str | None = None,
    modules: Mapping[str, Path | str] | None = None,
) -> Path:
    """Validate the base, then append a cpio archive with every driver's module.

    ``modules`` maps a driver's name to a module built elsewhere; the others
    come from their drivers' environment variables or are built.
    """
    given = dict(modules or {})
    unknown = sorted(set(given) - {driver.name for driver in DRIVERS})
    if unknown:
        raise ValueError(f"no driver named {', '.join(unknown)}")
    payload = base.read_bytes()
    check_base_initramfs(base, payload)
    built: dict[Driver, bytes] = {}
    for driver in DRIVERS:
        supplied = prebuilt_module(driver, given.get(driver.name))
        if supplied is not None:
            built[driver] = supplied.read_bytes()
        else:
            built[driver] = build_module_bytes(cache, cross, driver)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(payload + module_cpio(built))
    return out


def main(argv: list[str] | None = None) -> int:
    """Run the command line; return a process status."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--cache",
        default=None,
        help=f"cache directory (default: ${CACHE_ENV} or {DEFAULT_CACHE})",
    )
    parser.add_argument(
        "--cross",
        default=None,
        help=f"riscv64 Linux-target cross prefix (default: ${CROSS_ENV} "
        f"or {DEFAULT_CROSS})",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("fetch", help="download, verify and extract the packages")
    commands.add_parser("release", help=f"print {KERNEL_RELEASE}")
    image = commands.add_parser("image", help="print the kernel Image path")
    image.add_argument(
        "--no-fetch",
        action="store_true",
        help="print the path without downloading anything (for Makefiles)",
    )
    commands.add_parser(
        "module", help="build the driver modules and print their paths, one a line"
    )
    initramfs = commands.add_parser(
        "initramfs", help="write an initramfs holding the driver modules"
    )
    initramfs.add_argument("--base", required=True, help="Buildroot's rootfs.cpio")
    initramfs.add_argument("--out", required=True, help="the composed initramfs")
    initramfs.add_argument(
        "--module",
        default=None,
        help=f"a NIC module built elsewhere, instead of building one (${NET10G.env})",
    )
    initramfs.add_argument(
        "--memerr-module",
        default=None,
        help=(
            "a memory error module built elsewhere, instead of building one "
            f"(${MEMERR.env})"
        ),
    )
    args = parser.parse_args(argv)

    if args.command == "release":
        print(KERNEL_RELEASE)
    elif args.command == "fetch":
        print(fetch(args.cache))
    elif args.command == "image":
        if not args.no_fetch:
            fetch(args.cache)
        print(kernel_image(args.cache))
    elif args.command == "module":
        for driver in DRIVERS:
            print(build_module(args.cache, args.cross, driver))
    elif args.command == "initramfs":
        given = {NET10G.name: args.module, MEMERR.name: args.memerr_module}
        print(
            compose_initramfs(
                Path(args.base),
                Path(args.out),
                args.cache,
                args.cross,
                {name: path for name, path in given.items() if path is not None},
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
