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

"""Shared VCU118 bitstream metadata and FDT vector-ISA verification helpers."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from contextlib import suppress
import hashlib
import json
from pathlib import Path
import re
import struct
from typing import TYPE_CHECKING, Any

try:
    from . import zvvm
except ImportError:
    if not TYPE_CHECKING:
        import zvvm

VCU118_VECTOR_VLENS = (128, 256, 512)
VCU118_DEFAULT_VECTOR_VLEN = 256
VCU118_SCALAR_CLOCK_FREQ = 200_000_000
# The clocks of a scalar build (build.py --cpu-clock-hz): the rated one and the
# slower MMCM setting.
VCU118_CPU_CLOCK_HZ_CHOICES = (100_000_000, VCU118_SCALAR_CLOCK_FREQ)
VCU118_VECTOR_CLOCK_FREQ = int(
    Path(__file__).resolve().with_name("vcu118_vector_cpu_clock_hz.txt").read_text()
)
# The clocks of an RVY build with the vector unit: the vector build's own and
# the supported MMCM settings up to 162.5 MHz. Without RVY the vector build
# uses VCU118_VECTOR_CLOCK_FREQ only.
VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES = tuple(
    sorted(
        {
            100_000_000,
            125_000_000,
            150_000_000,
            162_500_000,
            VCU118_VECTOR_CLOCK_FREQ,
        }
    )
)
# Whether build.py builds the RVY hybrid design, and the software tools expect
# it, unless the command line or an image's metadata says otherwise.
DEFAULT_RVY = True
# Default VCU118 RVY CPU clocks for the vector and scalar builds.
VCU118_RVY_VECTOR_DEFAULT_CLOCK_FREQ = 125_000_000
VCU118_RVY_SCALAR_DEFAULT_CLOCK_FREQ = 100_000_000
# Register stages on the cluster-memory links. The SLR1 cluster-memory floorplan
# needs one register on each side of the SLR boundary.
VCU118_MEMORY_LINK_STAGES = (0, 1, 2, 3)
VCU118_SPLIT_MIN_LINK_STAGES = 2
VCU118_NETLIST_CONFIG_NAME = "vcu118_netlist_config.json"
VCU118_PROGRAMMED_METADATA_NAME = "programmed_bitstream.json"
VCU118_BITSTREAM_SCHEMA = "vcu118_bitstream_v1"
VCU118_BITSTREAM_UNKNOWN_SCHEMA = "vcu118_bitstream_unknown_v1"
VCU118_NETLIST_SCHEMA = "vcu118_netlist_config_v3"
VCU118_GTY_RX_EQ_MODES = ("LPM", "DFE")

_ZVL_EXT_RE = re.compile(r"^zvl(\d+)b$")
# One name of a riscv,isa string, with the version a single letter may carry.
_ISA_NAME_RE = re.compile(r"[zsx][^_]*|[a-z](?:\d+(?:p\d+)?)?")
# A version is <major> or <major>p<minor>. As in Linux, trailing digits of that
# form are a version, not part of the name.
_ISA_VERSION_RE = re.compile(r"(?<=[a-z])\d+(?:p\d+)?$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_FDT_MAGIC = 0xD00DFEED


class _RemovedRvyOption(argparse.Action):
    def __call__(
        self, parser: argparse.ArgumentParser, *args: Any, **kwargs: Any
    ) -> None:
        parser.error(
            "--no-rvy-hybrid was last supported in 8724a815ee. "
            "Use --no-rvy to disable RVY. Capability programs run on the default design."
        )


def add_rvy_options(
    parser: argparse.ArgumentParser, *, default: bool | None = None
) -> None:
    """Use the same design selection for synthesis, loading, regression and flash."""
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--rvy",
        "--rvy-hybrid",
        dest="rvy",
        action="store_true",
        default=default,
        help="Use RVY with Zyhybrid (default, unless a recorded image selects otherwise)",
    )
    group.add_argument(
        "--no-rvy",
        dest="rvy",
        action="store_false",
        default=default,
        help="Use the design without RVY",
    )
    parser.add_argument(
        "--no-rvy-hybrid", action=_RemovedRvyOption, nargs=0, help=argparse.SUPPRESS
    )


def file_sha256(path: Path) -> str:
    """Return the lowercase SHA-256 hex digest of ``path``."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def bitstream_metadata_path(bitstream: Path) -> Path:
    """Return the JSON metadata sidecar path next to ``bitstream``."""
    return bitstream.parent / f"{bitstream.name}.json"


def check_recorded_part(record: Mapping[str, Any], board: str) -> None:
    """Reject an incompatible FPGA part when the image metadata names one."""
    if "part" not in record:
        return
    part = record["part"]
    if board == "x3":
        matches = part in ("xcu26_ux35", "xcux35-vsva1365-3-e")
    else:
        matches = (
            board == "vcu118" and isinstance(part, str) and part.startswith("xcvu9p")
        )
    if not matches:
        raise ValueError(f"wrong FPGA part for {board}: {part!r}")


def validate_vcu118_metadata(
    data: object, *, expected_schemas: tuple[str, ...]
) -> dict[str, Any]:
    """Validate and normalize a VCU118 netlist or bitstream metadata record."""
    if not isinstance(data, Mapping):
        raise ValueError("VCU118 metadata must be a JSON object")
    schema = data.get("schema")
    if schema not in expected_schemas:
        raise ValueError(
            f"unexpected VCU118 metadata schema {schema!r}; expected {expected_schemas}"
        )
    if data.get("board") != "vcu118":
        raise ValueError(f"VCU118 metadata has wrong board {data.get('board')!r}")
    check_recorded_part(data, "vcu118")
    if schema in (VCU118_BITSTREAM_SCHEMA, VCU118_BITSTREAM_UNKNOWN_SCHEMA):
        sha = data.get("bitstream_sha256")
        if not isinstance(sha, str) or _SHA256_HEX_RE.fullmatch(sha) is None:
            raise ValueError(
                f"VCU118 bitstream metadata requires a 64-hex bitstream_sha256, got {sha!r}"
            )
    if schema == VCU118_BITSTREAM_UNKNOWN_SCHEMA:
        return dict(data)
    vector = data.get("vector")
    if not isinstance(vector, bool):
        raise ValueError(f"VCU118 metadata has non-boolean vector {vector!r}")
    vlen = data.get("vlen")
    if not isinstance(vlen, int) or isinstance(vlen, bool):
        raise ValueError(f"VCU118 metadata has non-integer vlen {vlen!r}")
    if vector:
        if vlen not in VCU118_VECTOR_VLENS:
            raise ValueError(
                f"VCU118 vector metadata must have vlen in {VCU118_VECTOR_VLENS}, got {vlen}"
            )
    elif vlen != 0:
        raise ValueError(f"VCU118 scalar metadata must have vlen=0, got {vlen}")
    if schema == VCU118_NETLIST_SCHEMA or "vector_fp_lanes" in data:
        lanes = data.get("vector_fp_lanes")
        allowed = {0: (0,), 128: (2,), 256: (2, 4), 512: (2, 4)}[vlen]
        if type(lanes) is not int or lanes not in allowed:
            raise ValueError(
                f"VCU118 vector_fp_lanes must be in {allowed} for VLEN {vlen}"
            )
    clock = data.get("cpu_clock_hz")
    clocks: tuple[int, ...]
    if not vector:
        clocks = VCU118_CPU_CLOCK_HZ_CHOICES
    elif data.get("rvy", False):
        clocks = VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES
    else:
        # Without RVY the vector build's CPU clock is fixed.
        clocks = (VCU118_VECTOR_CLOCK_FREQ,)
    if type(clock) is not int or clock not in clocks:
        raise ValueError(f"VCU118 metadata has invalid cpu_clock_hz {clock!r}")
    if schema == VCU118_NETLIST_SCHEMA or "misaligned_hw" in data:
        if not isinstance(data.get("misaligned_hw"), bool):
            raise ValueError("VCU118 misaligned_hw must be a boolean")
    # The v1 schema permits checkpoints without counter and DDR fields.
    if "perf_counters" in data:
        counters = data["perf_counters"]
        if type(counters) is not int or counters not in (0, 1):
            raise ValueError("VCU118 perf_counters must be 0 or 1")
    if "ddr_capacity_log2_bytes" in data:
        capacity = data["ddr_capacity_log2_bytes"]
        if type(capacity) is not int or not 30 <= capacity <= 37:
            raise ValueError(
                "VCU118 ddr_capacity_log2_bytes must be an integer in 30..37"
            )
    # Records without these fields are of designs without RVY.
    for name in ("rvy", "rvy_hybrid"):
        if not isinstance(data.get(name, False), bool):
            raise ValueError(f"VCU118 {name} must be a boolean")
    if data.get("rvy_hybrid", False) != data.get("rvy", False):
        raise ValueError(
            "VCU118 rvy and rvy_hybrid must match. Rebuild with RVY or --no-rvy"
        )
    # Records without these fields have direct links and the SLR2 floorplan.
    stages = data.get("memory_link_stages", 0)
    if type(stages) is not int or stages not in VCU118_MEMORY_LINK_STAGES:
        raise ValueError(
            f"VCU118 memory_link_stages must be in {VCU118_MEMORY_LINK_STAGES}"
        )
    split = data.get("split_cluster_slr1", False)
    if not isinstance(split, bool):
        raise ValueError("VCU118 split_cluster_slr1 must be a boolean")
    if split and stages < VCU118_SPLIT_MIN_LINK_STAGES:
        raise ValueError(
            "VCU118 split_cluster_slr1 needs memory_link_stages of "
            f"{VCU118_SPLIT_MIN_LINK_STAGES} or more"
        )
    if schema == VCU118_NETLIST_SCHEMA:
        gty_rx_eq = data.get("gty_rx_eq")
        if gty_rx_eq is None:
            raise ValueError(
                "VCU118 netlist metadata does not record its GTY RX equalization mode"
            )
        if not isinstance(gty_rx_eq, str) or gty_rx_eq not in VCU118_GTY_RX_EQ_MODES:
            raise ValueError(f"VCU118 gty_rx_eq must be LPM or DFE, not {gty_rx_eq!r}")
    elif "gty_rx_eq" in data:
        gty_rx_eq = data["gty_rx_eq"]
        if not isinstance(gty_rx_eq, str) or gty_rx_eq not in VCU118_GTY_RX_EQ_MODES:
            raise ValueError(f"VCU118 gty_rx_eq must be LPM or DFE, not {gty_rx_eq!r}")
    zvvm.recorded_switches(data)
    return dict(data)


def read_vcu118_netlist_config(work_dir: Path) -> dict[str, Any] | None:
    """Read ``vcu118_netlist_config.json`` from ``work_dir``, or return None."""
    path = work_dir / VCU118_NETLIST_CONFIG_NAME
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid VCU118 netlist config {path}: {exc}") from exc
    return validate_vcu118_metadata(raw, expected_schemas=(VCU118_NETLIST_SCHEMA,))


def write_vcu118_netlist_config(
    work_dir: Path,
    *,
    vector: bool,
    vlen: int,
    cpu_clock_hz: int,
    vector_fp_lanes: int = 2,
    misaligned_hw: bool,
    perf_counters: int = 0,
    ddr_capacity_log2_bytes: int | None = None,
    memory_link_stages: int = 0,
    split_cluster_slr1: bool = False,
    fp_switches: Mapping[str, int] | None = None,
    gty_rx_eq: str = "LPM",
    rvy: bool = False,
    rvy_hybrid: bool = False,
) -> Path:
    """Persist the VCU118 synthesis settings used to qualify later stages."""
    work_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": VCU118_NETLIST_SCHEMA,
        "board": "vcu118",
        "vector": vector,
        "vlen": vlen if vector else 0,
        "vector_fp_lanes": vector_fp_lanes if vector else 0,
        "cpu_clock_hz": cpu_clock_hz,
        "misaligned_hw": misaligned_hw,
        "perf_counters": perf_counters,
        "gty_rx_eq": gty_rx_eq,
    }
    if ddr_capacity_log2_bytes is not None:
        payload["ddr_capacity_log2_bytes"] = ddr_capacity_log2_bytes
    if memory_link_stages:
        payload["memory_link_stages"] = memory_link_stages
    if split_cluster_slr1:
        payload["split_cluster_slr1"] = True
    if fp_switches is not None:
        payload["fp_switches"] = dict(fp_switches)
    payload |= _rvy_fields(rvy, rvy_hybrid)
    record = validate_vcu118_metadata(
        payload, expected_schemas=(VCU118_NETLIST_SCHEMA,)
    )
    path = work_dir / VCU118_NETLIST_CONFIG_NAME
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return path


def _rvy_fields(rvy: bool, rvy_hybrid: bool) -> dict[str, bool]:
    """Return a record's RVY fields; a design without RVY has none."""
    if rvy != rvy_hybrid:
        raise ValueError("VCU118 rvy and rvy_hybrid must match")
    return {"rvy": True, "rvy_hybrid": True} if rvy else {}


def write_vcu118_bitstream_metadata(
    bitstream: Path,
    *,
    vector: bool,
    vlen: int,
    cpu_clock_hz: int,
    vector_fp_lanes: int = 2,
    gty_rx_eq: str | None = None,
    fp_switches: Mapping[str, int] | None = None,
    rvy: bool = False,
    rvy_hybrid: bool = False,
) -> Path:
    """Write ``<bitstream>.json`` beside a generated VCU118 bitstream."""
    digest = file_sha256(bitstream)
    record = validate_vcu118_metadata(
        {
            "schema": VCU118_BITSTREAM_SCHEMA,
            "board": "vcu118",
            "bitstream": bitstream.name,
            "bitstream_sha256": digest,
            **({"fp_switches": dict(fp_switches)} if fp_switches is not None else {}),
            "vector": vector,
            "vlen": vlen if vector else 0,
            "vector_fp_lanes": vector_fp_lanes if vector else 0,
            "cpu_clock_hz": cpu_clock_hz,
            **({"gty_rx_eq": gty_rx_eq} if gty_rx_eq is not None else {}),
            **_rvy_fields(rvy, rvy_hybrid),
        },
        expected_schemas=(VCU118_BITSTREAM_SCHEMA,),
    )
    sidecar = bitstream_metadata_path(bitstream)
    sidecar.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return sidecar


def read_bitstream_sidecar(bitstream: Path) -> dict[str, Any] | None:
    """Read and verify ``<bitstream>.json`` (tied to ``bitstream`` SHA-256), or None."""
    sidecar = bitstream_metadata_path(bitstream)
    return read_image_sidecar(sidecar)


def read_image_sidecar(sidecar: Path) -> dict[str, Any] | None:
    """Verify the image adjacent to a .bit.json file before using its profile."""
    try:
        raw = json.loads(sidecar.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid VCU118 image metadata {sidecar}: {exc}") from exc
    return _validate_image_profile(raw, image=sidecar.with_suffix(""))


def _validate_image_profile(
    raw: object, *, image: Path | None = None
) -> dict[str, Any]:
    """Check the profile and, at programming time, its source file."""
    record = validate_vcu118_metadata(raw, expected_schemas=(VCU118_BITSTREAM_SCHEMA,))
    if image is None:
        return record
    expected_digest = record["bitstream_sha256"]
    if not image.is_file():
        raise ValueError(f"no matching VCU118 image {image}")
    actual_digest = file_sha256(image)
    if actual_digest != expected_digest:
        raise ValueError(
            f"image {image} SHA-256 ({actual_digest[:12]}) does not "
            f"match its metadata ({expected_digest[:12]})"
        )
    return record


class Vcu118Target:
    """Keep a programmed profile separate for each exact target and server."""

    def __init__(
        self,
        project_root: Path,
        target: str,
        *,
        remote_host: str = "",
        hw_server_url: str | None = None,
    ) -> None:
        """Resolve the same endpoint for a positional host and its default port."""
        if not target.strip() or (remote_host and hw_server_url):
            raise ValueError("invalid VCU118 target or conflicting hardware servers")
        server = hw_server_url or f"{remote_host or 'localhost'}:3121"
        self.context = {"hw_target": target, "hw_server_url": server}
        key = hashlib.sha256(
            json.dumps(self.context, sort_keys=True).encode()
        ).hexdigest()
        work = project_root / "fpga/build/vcu118/work"
        self.path = work / f"programmed_image.{key}.json"

    def record(self, image: Path, profile: dict[str, Any] | None) -> None:
        """Recheck the programmed bytes and clear stale settings on a mismatch."""
        try:
            if profile is not None:
                _validate_image_profile(profile, image=image)
        except (ValueError, OSError):
            self.path.unlink(missing_ok=True)
            raise
        record = {**self.context, "profile": profile}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")

    def read(self) -> dict[str, Any] | None:
        """Read only this target's profile and verify the stored identity."""
        try:
            record = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            raise ValueError(
                f"invalid VCU118 target record {self.path}: {error}"
            ) from error
        if not isinstance(record, dict) or "profile" not in record:
            raise ValueError(f"expected a JSON object with a profile in {self.path}")
        if any(record.get(key) != value for key, value in self.context.items()):
            raise ValueError(f"VCU118 target or server mismatch in {self.path}")
        if record["profile"] is None:
            return None
        return _validate_image_profile(record["profile"])


def _record_board_bitstream_state(state_path: Path, bitstream: Path) -> Path:
    """Persist metadata for ``bitstream`` (or an unknown-metadata marker) at ``state_path``."""
    actual_sha = file_sha256(bitstream)
    metadata = read_bitstream_sidecar(bitstream)
    if metadata is None:
        record = validate_vcu118_metadata(
            {
                "schema": VCU118_BITSTREAM_UNKNOWN_SCHEMA,
                "board": "vcu118",
                "bitstream": bitstream.name,
                "bitstream_path": str(bitstream.resolve()),
                "bitstream_sha256": actual_sha,
            },
            expected_schemas=(VCU118_BITSTREAM_UNKNOWN_SCHEMA,),
        )
    else:
        record = validate_vcu118_metadata(
            {
                "schema": VCU118_BITSTREAM_SCHEMA,
                "board": "vcu118",
                "bitstream": bitstream.name,
                "bitstream_path": str(bitstream.resolve()),
                "bitstream_sha256": actual_sha,
                "vector": metadata["vector"],
                "vlen": metadata["vlen"],
                **(
                    {"vector_fp_lanes": metadata["vector_fp_lanes"]}
                    if "vector_fp_lanes" in metadata
                    else {}
                ),
                "cpu_clock_hz": metadata.get("cpu_clock_hz"),
                **_rvy_fields(
                    metadata.get("rvy", False), metadata.get("rvy_hybrid", False)
                ),
            },
            expected_schemas=(VCU118_BITSTREAM_SCHEMA,),
        )
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return state_path


def _read_board_bitstream_state(
    state_path: Path, *, work_bit: Path | None = None
) -> dict[str, Any] | None:
    """Read ``state_path`` (tied by SHA-256), falling back only to ``work_bit``'s verified sidecar."""
    if state_path.is_file():
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"invalid programmed bitstream metadata {state_path}: {exc}"
            ) from exc
        record = validate_vcu118_metadata(
            raw,
            expected_schemas=(
                VCU118_BITSTREAM_SCHEMA,
                VCU118_BITSTREAM_UNKNOWN_SCHEMA,
            ),
        )
        if record["schema"] == VCU118_BITSTREAM_UNKNOWN_SCHEMA:
            return None
        return record

    if work_bit is not None and work_bit.is_file():
        return read_bitstream_sidecar(work_bit)

    return None


def record_programmed_vcu118_bitstream(
    project_root: Path, bitstream: Path
) -> Path | None:
    """Record a VCU118 image for callers without a selected hardware target."""
    work_dir = project_root / "fpga" / "build" / "vcu118" / "work"
    return _record_board_bitstream_state(
        work_dir / VCU118_PROGRAMMED_METADATA_NAME, bitstream
    )


def read_vcu118_bitstream_metadata(project_root: Path) -> dict[str, Any] | None:
    """Read the unscoped VCU118 record or verified default image for offline use."""
    work_dir = project_root / "fpga" / "build" / "vcu118" / "work"
    return _read_board_bitstream_state(
        work_dir / VCU118_PROGRAMMED_METADATA_NAME,
        work_bit=work_dir / "vcu118_frost.bit",
    )


def _split_riscv_isa_string(isa: str) -> list[str]:
    """Split a ``riscv,isa`` string into lowercase extension names without versions.

    A name starting with z, s or x runs to the next underscore, with or without
    an underscore before it. Any other letter is a single-letter extension.
    """
    text = isa.strip().lower()
    for prefix in ("rv64", "rv32", "rv128"):
        if text.startswith(prefix):
            text = text[len(prefix) :]
            break
    else:
        # Without a base prefix, the first run of letters names no extension.
        text = text.partition("_")[2]
    return [_ISA_VERSION_RE.sub("", name) for name in _ISA_NAME_RE.findall(text)]


FDT_HEADER_BYTES = 40
FDT_BEGIN_NODE = 1
FDT_END_NODE = 2
FDT_PROP = 3
FDT_NOP = 4
FDT_END = 9


def fdt_nodes(dtb: bytes) -> dict[tuple[str, ...], dict[str, bytes]]:
    """Read the node properties of a compiled FDT, including its root node."""
    if len(dtb) < FDT_HEADER_BYTES:
        raise ValueError(
            f"DTB is {len(dtb)} bytes; shorter than the 40-byte FDT header"
        )
    (
        magic,
        totalsize,
        off_struct,
        off_strings,
        _off_rsv,
        _ver,
        _compat,
        _boot,
        sz_strings,
        sz_struct,
    ) = struct.unpack_from(">10I", dtb, 0)
    if magic != _FDT_MAGIC:
        raise ValueError(
            f"invalid DTB magic 0x{magic:08x}; expected 0x{_FDT_MAGIC:08x}"
        )
    if totalsize != len(dtb):
        raise ValueError(
            f"DTB header totalsize {totalsize} does not match file size {len(dtb)}"
        )
    if not (
        FDT_HEADER_BYTES <= off_struct <= off_struct + sz_struct <= totalsize
        and FDT_HEADER_BYTES <= off_strings <= off_strings + sz_strings <= totalsize
        and (
            off_struct + sz_struct <= off_strings
            or off_strings + sz_strings <= off_struct
        )
    ):
        raise ValueError("DTB structure or strings block exceeds totalsize")

    strings = dtb[off_strings : off_strings + sz_strings]
    cursor = off_struct
    end = off_struct + sz_struct
    path: list[str] = []
    nodes: dict[tuple[str, ...], dict[str, bytes]] = {}

    while cursor + 4 <= end:
        (token,) = struct.unpack_from(">I", dtb, cursor)
        cursor += 4
        if token == FDT_BEGIN_NODE:
            nul = dtb.find(b"\x00", cursor, end)
            if nul < 0:
                raise ValueError("unterminated node name in DTB")
            path.append(dtb[cursor:nul].decode("ascii", errors="replace"))
            if (len(path) == 1) != (path[-1] == "") or tuple(path) in nodes:
                raise ValueError("invalid or duplicate node in DTB")
            nodes[tuple(path)] = {}
            cursor = (nul + 4) & ~3
        elif token == FDT_END_NODE:
            if not path:
                raise ValueError("unbalanced FDT_END_NODE in DTB")
            path.pop()
        elif token == FDT_PROP:
            if cursor + 8 > end:
                raise ValueError("truncated FDT_PROP header in DTB")
            prop_len, nameoff = struct.unpack_from(">II", dtb, cursor)
            cursor += 8
            if cursor + prop_len > end or nameoff >= len(strings):
                raise ValueError("truncated FDT_PROP payload or name offset in DTB")
            nul = strings.find(b"\x00", nameoff)
            if nul < 0:
                raise ValueError("unterminated property name in DTB")
            prop_name = strings[nameoff:nul].decode("ascii", errors="replace")
            value = dtb[cursor : cursor + prop_len]
            cursor = (cursor + prop_len + 3) & ~3
            if not path:
                raise ValueError("FDT_PROP outside a node in DTB")
            props = nodes[tuple(path)]
            if prop_name in props:
                raise ValueError(f"duplicate DTB property {prop_name}")
            props[prop_name] = value
        elif token == FDT_NOP:
            continue
        elif token == FDT_END:
            if path or ("",) not in nodes:
                raise ValueError("unbalanced FDT_END in DTB")
            return nodes
        else:
            raise ValueError(f"unknown FDT token 0x{token:08x} in DTB")
    raise ValueError("missing FDT_END in DTB")


def fdt_node_enabled(props: dict[str, bytes]) -> bool:
    """Return whether the DTB node has an enabled status."""
    return props.get("status", b"okay\0") in (b"ok\0", b"okay\0")


def _decode_fdt_string(raw: bytes, prop_name: str) -> str:
    """Decode a single non-empty NUL-terminated ASCII FDT string property."""
    if not raw or not raw.endswith(b"\0"):
        raise ValueError(f"DTB {prop_name} must be a non-empty NUL-terminated string")
    body = raw[:-1]
    if not body or b"\0" in body:
        raise ValueError(f"DTB {prop_name} must be a single non-empty string")
    try:
        text = body.decode("ascii")
    except UnicodeDecodeError as error:
        raise ValueError(f"DTB {prop_name} must be ASCII") from error
    if any(ch.isspace() for ch in text):
        raise ValueError(f"DTB {prop_name} must not contain whitespace")
    return text


def _decode_fdt_string_list(raw: bytes, prop_name: str) -> list[str]:
    """Decode a non-empty NUL-terminated ASCII FDT string-list property."""
    if not raw or not raw.endswith(b"\0"):
        raise ValueError(
            f"DTB {prop_name} must be a non-empty NUL-terminated string list"
        )
    parts = raw[:-1].split(b"\0")
    if any(not part for part in parts):
        raise ValueError(f"DTB {prop_name} contains an empty string entry")
    tokens: list[str] = []
    for part in parts:
        try:
            text = part.decode("ascii")
        except UnicodeDecodeError as error:
            raise ValueError(f"DTB {prop_name} must be ASCII") from error
        if any(ch.isspace() for ch in text):
            raise ValueError(f"DTB {prop_name} must not contain whitespace")
        tokens.append(text.lower())
    return tokens


def fdt_cpu_isa_info(blob: bytes) -> dict[str, Any]:
    """Read the ISA properties of enabled hart 0, using reg as the hart ID."""
    nodes = fdt_nodes(blob)
    cpus = nodes.get(("", "cpus"), {})
    address_cells = int.from_bytes(cpus.get("#address-cells", b"\0\0\0\1"), "big")
    boot_harts = [
        props
        for path, props in nodes.items()
        if len(path) == 3
        and path[:2] == ("", "cpus")
        and props.get("device_type") == b"cpu\0"
        and address_cells in (1, 2)
        and props.get("reg") == bytes(4 * address_cells)
        and fdt_node_enabled(props)
    ]
    if len(boot_harts) != 1:
        raise ValueError("DTB must describe exactly one enabled hart 0")
    cpu = boot_harts[0]
    isa = cpu.get("riscv,isa")
    extensions = cpu.get("riscv,isa-extensions")
    isa_tokens = (
        _split_riscv_isa_string(_decode_fdt_string(isa, "riscv,isa"))
        if isa is not None
        else None
    )
    ext_tokens = (
        _decode_fdt_string_list(extensions, "riscv,isa-extensions")
        if extensions is not None
        else None
    )
    properties = {
        label: tokens
        for label, tokens in (
            ("riscv,isa", isa_tokens),
            ("riscv,isa-extensions", ext_tokens),
        )
        if tokens is not None
    }
    return {
        "has_cpu_isa": bool(isa_tokens or ext_tokens),
        "isa_tokens": isa_tokens,
        "ext_tokens": ext_tokens,
        "properties": properties,
    }


def _summarize_zvl_and_v(tokens: list[str]) -> tuple[bool, int | None]:
    """Return ``(has_v, max_zvl_bits)`` from a list of lowercase ISA tokens."""
    has_v = "v" in tokens
    zvl_bits: list[int] = []
    for tok in tokens:
        match = _ZVL_EXT_RE.fullmatch(tok)
        if match is not None:
            zvl_bits.append(int(match.group(1)))
    return has_v, (max(zvl_bits) if zvl_bits else None)


def verify_dtb_vector_properties(
    blob: bytes,
    *,
    expected_vector: bool | None,
    expected_vlen: int,
    source: str,
    matrix: zvvm.Profile | None = None,
    zvvm_policy: bool | None = None,
) -> dict[str, set[str]]:
    """Validate hart 0's vector configuration and return per-property ISA tokens."""
    try:
        info = fdt_cpu_isa_info(blob)
    except ValueError as error:
        raise ValueError(f"{source}: {error}") from error
    if not info["has_cpu_isa"]:
        raise ValueError(
            f"{source}: DTB hart 0 lacks riscv,isa and riscv,isa-extensions"
        )

    properties: dict[str, list[str]] = info["properties"]
    if expected_vector is None:
        expected_vector = any("v" in tokens for tokens in properties.values())
    for label, tokens in properties.items():
        has_v, max_zvl = _summarize_zvl_and_v(tokens)
        if not expected_vector:
            if has_v or any(token.startswith("zv") for token in tokens):
                raise ValueError(
                    f"{source}: scalar target cannot use a DTB advertising vector "
                    f"({label} has v={has_v}, max Zvl={max_zvl})"
                )
        else:
            if not has_v:
                raise ValueError(
                    f"{source}: vector target (VLEN {expected_vlen}) requires 'v' in {label}"
                )
            if max_zvl != expected_vlen:
                raise ValueError(
                    f"{source}: DTB {label} advertises VLEN {max_zvl}, "
                    f"expected VLEN {expected_vlen}"
                )
    result = {label: set(tokens) for label, tokens in properties.items()}
    if matrix is None:
        matrix = zvvm.Profile.from_env(
            {}, expected_vector, expected_vlen if expected_vector else 256
        )
    matrix.check_isa(result, source, zvvm_policy)
    return result


def verify_dtb_vector_config(
    blob: bytes,
    *,
    expected_vector: bool | None,
    expected_vlen: int,
    source: str,
    matrix: zvvm.Profile | None = None,
    zvvm_policy: bool | None = None,
) -> set[str]:
    """Validate hart 0's vector configuration and return its advertised extensions."""
    properties = verify_dtb_vector_properties(
        blob,
        expected_vector=expected_vector,
        expected_vlen=expected_vlen,
        source=source,
        matrix=matrix,
        zvvm_policy=zvvm_policy,
    )
    return {token for tokens in properties.values() for token in tokens}


def verify_dtb_rvy_hybrid(
    isa: set[str], expected: bool, source: str, *, rvy: bool | None = None
) -> None:
    """Check that a DTB's extensions are those of a build with or without RVY.

    RVY and Zyhybrid always appear together, including in legacy records.
    """
    design = "the RVY hybrid design" if expected else "a design without RVY"
    if (
        rvy not in (None, expected)
        or ("zyhybrid" in isa) != expected
        or ("y" in isa) != expected
    ):
        raise ValueError(f"{source}: DTB extensions are not those of {design}")


def extract_dtb_from_flash_image(flash_image: Path) -> bytes:
    """Extract the packed DTB payload from a 4 MiB VCU118 flash boot image."""
    data = flash_image.read_bytes()
    dtb_partition_offset = 0x200000
    header_size = 32
    if len(data) < dtb_partition_offset + header_size:
        raise ValueError(f"{flash_image}: too small for DTB flash partition")
    magic, version, _load, payload_len, _crc, _entry, _, _ = struct.unpack_from(
        "<8I", data, dtb_partition_offset
    )
    if magic != 0x54535246 or version != 1:
        raise ValueError(f"{flash_image}: invalid FRST header on DTB partition")
    start = dtb_partition_offset + header_size
    end = start + payload_len
    if payload_len < 40 or end > len(data):
        raise ValueError(f"{flash_image}: invalid DTB payload length {payload_len}")
    return data[start:end]


def check_image_completion(
    image: Path, board: str, *, require_verified: bool = False
) -> dict[str, Any] | None:
    """Check the image and its completion record and return its verified design profile."""
    path = image.with_suffix(".complete.json")
    sidecar = image.with_name(image.name + ".json")
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if require_verified:
            raise ValueError(f"missing completion record {path}") from None
        return read_image_sidecar(sidecar) if board == "vcu118" else None
    try:
        record = json.loads(raw)
        if not isinstance(record, dict):
            raise ValueError("expected a JSON object")
        if record.get("board") != board:
            raise ValueError(f"expected board {board}, found {record.get('board')!r}")
        check_recorded_part(record, board)
        if record.get(image.name) != file_sha256(image):
            raise ValueError(f"SHA-256 mismatch for {image.name}")
        if "gty_rx_eq" in record and record["gty_rx_eq"] not in ("LPM", "DFE"):
            raise ValueError(
                f"invalid GTY RX equalization mode {record['gty_rx_eq']!r}"
            )
        config = image.with_name(
            VCU118_NETLIST_CONFIG_NAME if board == "vcu118" else "netlist_config.json"
        )
        # A copied image may carry its completion record without the build directory.
        netlist = None
        config_data = None
        if config.name in record:
            with suppress(FileNotFoundError):
                config_data = config.read_bytes()
        if config_data is not None:
            if record[config.name] != hashlib.sha256(config_data).hexdigest():
                raise ValueError(f"SHA-256 mismatch for {config.name}")
            netlist = json.loads(config_data)
            if not isinstance(netlist, dict):
                raise ValueError(f"expected a JSON object in {config.name}")
            if netlist.get("gty_rx_eq") != record.get("gty_rx_eq"):
                raise ValueError(f"gty_rx_eq disagrees with {config.name}")
            for key in ("rvy", "rvy_hybrid"):
                value = netlist.get(key, False if board == "vcu118" else 0)
                if (
                    type(value) is not (bool if board == "vcu118" else int)
                ) or value not in (0, 1):
                    raise ValueError(f"invalid {key} in {config.name}")
            if netlist.get("rvy", False) != netlist.get("rvy_hybrid", False):
                raise ValueError(f"rvy and rvy_hybrid must match in {config.name}")
        if board == "vcu118" and require_verified and sidecar.name not in record:
            raise ValueError(f"missing digest for {sidecar.name}")
        if board == "vcu118" and sidecar.name in record:
            if not sidecar.is_file() or record[sidecar.name] != file_sha256(sidecar):
                raise ValueError(f"SHA-256 mismatch for {sidecar.name}")
        profile = read_image_sidecar(sidecar) if board == "vcu118" else None
        if profile is not None and profile.get("gty_rx_eq") != record.get("gty_rx_eq"):
            raise ValueError(f"gty_rx_eq disagrees with {sidecar.name}")
        if "vector_fp_lanes" in record:
            lanes = record["vector_fp_lanes"]
            if type(lanes) is not int or lanes not in (0, 2, 4):
                raise ValueError(f"invalid vector_fp_lanes {lanes!r}")
            if profile is not None and profile.get("vector_fp_lanes", lanes) != lanes:
                raise ValueError(f"vector_fp_lanes disagrees with {sidecar.name}")
        if board == "x3":
            if require_verified and (
                netlist is None
                or type(netlist.get("vector")) is not bool
                or netlist.get("cpu_clock_div") != 1
            ):
                raise ValueError(
                    "submission needs a verified X3 netlist with the standard CPU clock"
                )
            return netlist
        if profile is not None and netlist is not None:
            for key in ("vector", "rvy", "rvy_hybrid"):
                if (key in netlist or key != "vector") and netlist.get(
                    key, False
                ) != profile.get(key, False):
                    raise ValueError(f"{key} disagrees with {sidecar.name}")
        if require_verified and profile is None:
            raise ValueError(f"missing verified profile in {sidecar.name}")
        return profile
    except ValueError as error:
        raise ValueError(f"invalid completion record {path}: {error}") from error
