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

from collections.abc import Mapping
import hashlib
import json
from pathlib import Path
import re
import struct
from typing import Any

VCU118_VECTOR_VLENS = (128, 256, 512)
VCU118_DEFAULT_VECTOR_VLEN = 256
VCU118_NETLIST_CONFIG_NAME = "vcu118_netlist_config.json"
VCU118_PROGRAMMED_METADATA_NAME = "programmed_bitstream.json"
VCU118_BITSTREAM_SCHEMA = "vcu118_bitstream_v1"
VCU118_BITSTREAM_UNKNOWN_SCHEMA = "vcu118_bitstream_unknown_v1"
VCU118_NETLIST_SCHEMA = "vcu118_netlist_config_v1"

_ZVL_EXT_RE = re.compile(r"^zvl(\d+)b$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_FDT_MAGIC = 0xD00DFEED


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
    misaligned_hw: bool,
) -> Path:
    """Persist VCU118 synthesis-time vector and clock settings in ``work_dir``."""
    work_dir.mkdir(parents=True, exist_ok=True)
    record = validate_vcu118_metadata(
        {
            "schema": VCU118_NETLIST_SCHEMA,
            "board": "vcu118",
            "vector": vector,
            "vlen": vlen if vector else 0,
            "cpu_clock_hz": cpu_clock_hz,
            "misaligned_hw": misaligned_hw,
        },
        expected_schemas=(VCU118_NETLIST_SCHEMA,),
    )
    path = work_dir / VCU118_NETLIST_CONFIG_NAME
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return path


def write_vcu118_bitstream_metadata(
    bitstream: Path,
    *,
    vector: bool,
    vlen: int,
    cpu_clock_hz: int,
) -> Path:
    """Write ``<bitstream>.json`` beside a generated VCU118 bitstream."""
    digest = file_sha256(bitstream)
    record = validate_vcu118_metadata(
        {
            "schema": VCU118_BITSTREAM_SCHEMA,
            "board": "vcu118",
            "bitstream": bitstream.name,
            "bitstream_sha256": digest,
            "vector": vector,
            "vlen": vlen if vector else 0,
            "cpu_clock_hz": cpu_clock_hz,
        },
        expected_schemas=(VCU118_BITSTREAM_SCHEMA,),
    )
    sidecar = bitstream_metadata_path(bitstream)
    sidecar.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return sidecar


def read_bitstream_sidecar(bitstream: Path) -> dict[str, Any] | None:
    """Read and verify ``<bitstream>.json`` (tied to ``bitstream`` SHA-256), or None."""
    sidecar = bitstream_metadata_path(bitstream)
    if not sidecar.is_file():
        return None
    try:
        raw = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid bitstream metadata {sidecar}: {exc}") from exc
    record = validate_vcu118_metadata(raw, expected_schemas=(VCU118_BITSTREAM_SCHEMA,))
    expected_digest = record["bitstream_sha256"]
    if not bitstream.is_file():
        raise ValueError(
            f"bitstream metadata {sidecar} has no matching bitstream {bitstream}"
        )
    actual_digest = file_sha256(bitstream)
    if actual_digest != expected_digest:
        raise ValueError(
            f"bitstream {bitstream} SHA-256 ({actual_digest[:12]}) does not "
            f"match its metadata {sidecar} ({expected_digest[:12]})"
        )
    return record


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
                "cpu_clock_hz": metadata.get("cpu_clock_hz"),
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
    """Record the programmed VCU118 bitstream's metadata under default work dir."""
    work_dir = project_root / "fpga" / "build" / "vcu118" / "work"
    return _record_board_bitstream_state(
        work_dir / VCU118_PROGRAMMED_METADATA_NAME, bitstream
    )


def read_vcu118_bitstream_metadata(project_root: Path) -> dict[str, Any] | None:
    """Return active VCU118 bitstream metadata in ``project_root``, or None."""
    work_dir = project_root / "fpga" / "build" / "vcu118" / "work"
    return _read_board_bitstream_state(
        work_dir / VCU118_PROGRAMMED_METADATA_NAME,
        work_bit=work_dir / "vcu118_frost.bit",
    )


def _split_riscv_isa_string(isa: str) -> list[str]:
    """Split a ``riscv,isa`` string into lowercase extension tokens."""
    text = isa.strip().lower()
    if not text:
        return []
    head, *multi = text.split("_")
    single: list[str] = []
    for prefix in ("rv64", "rv32", "rv128"):
        if head.startswith(prefix):
            single = list(head[len(prefix) :])
            break
    return [*single, *(tok for tok in multi if tok)]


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
        _split_riscv_isa_string(isa.rstrip(b"\0").decode("ascii")) if isa else None
    )
    ext_tokens = (
        [token.decode("ascii").lower() for token in extensions.split(b"\0") if token]
        if extensions
        else None
    )
    return {
        "has_cpu_isa": bool(isa_tokens or ext_tokens),
        "isa_tokens": isa_tokens,
        "ext_tokens": ext_tokens,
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


def verify_dtb_vector_config(
    blob: bytes,
    *,
    expected_vector: bool | None,
    expected_vlen: int,
    source: str,
) -> set[str]:
    """Validate hart 0's vector configuration and return its advertised extensions."""
    try:
        info = fdt_cpu_isa_info(blob)
    except ValueError as error:
        raise ValueError(f"{source}: {error}") from error
    if not info["has_cpu_isa"]:
        raise ValueError(
            f"{source}: DTB hart 0 lacks riscv,isa and riscv,isa-extensions"
        )

    token_sets = [
        (label, tokens)
        for label, tokens in (
            ("riscv,isa", info["isa_tokens"]),
            ("riscv,isa-extensions", info["ext_tokens"]),
        )
        if tokens is not None
    ]
    if expected_vector is None:
        expected_vector = any("v" in tokens for _, tokens in token_sets)
    for label, tokens in token_sets:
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
    return {token for _, tokens in token_sets for token in tokens}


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
