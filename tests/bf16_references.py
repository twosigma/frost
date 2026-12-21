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

"""Run isolated BF16 signature probes in the pinned image. No RTL simulator is used."""

import argparse
from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
import hashlib
from itertools import pairwise
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "verif"), str(ROOT)]
from fpga.common.bf16 import Profile  # noqa: E402
from models.bf16_ref import Image, Outcome, check_vrf, execute, probe, disassemble  # noqa: E402
from models.bf16_softfloat import softfloat  # noqa: E402
from testrig import rvfi_dii as wire  # noqa: E402
from test_testrig import free_ports, write_sail_config, merge_settings  # noqa: E402

SPIKE = "02b1dc182164bb73b19b050676dd89f0834f8b2e"
SAIL = "0.16"
ARCHIVE = "f9bb8a32b8f3eddbdf69b3a29d96dff4ba1e77f45877165e0478418367da6bee"
PROBES = (0x448100D3, 0x406100D3, 0x4A2E90D7, 0x4A469457, 0xEE621457, 0xEE405457)


def _cases(profile: Profile) -> Iterator[tuple[int, Image]]:
    for word in PROBES:
        yield word, probe(word)
    if profile.row != "111":
        return
    for word in PROBES[2:]:
        for vt in (0, 16, 24, 11):
            yield word, probe(word, vt=vt)
    for word in (0x4AA69457, 0xEEA21457, 0xEE651457, 0xEEA05457):
        yield word, probe(word, vt=9)
    for word in (0xEC021457, 0xEC601457, 0xEC621057, 0xEE021457):
        yield word, probe(word)
    yield 0xEE805857, probe(0xEE805857, vt=11)
    for vl, start in ((1, 0), (0, 0), (1, 1)):
        yield 0xEC405457, probe(0xEC405457, vl=vl, start=start)
    image = probe(0xEC405457)
    active = replace(image, vrf=bytes([1]) + image.vrf[1:])
    for sticky in (0, 8, 16):
        yield 0xEC405457, replace(active, flags=sticky)
        for malformed in (0xFFFFFFFFFFFE7F81, 0xFFFFFFFF3F800000):
            yield (
                0xEC405457,
                replace(active, flags=sticky, fp=(malformed, *image.fp[1:])),
            )
    for word in (0x48A69457, 0x488E9457, 0x49069457, 0x490E9457):
        for start, vl in ((1, 3), (3, 3), (1, 0)):
            yield word, probe(word, vt=9, vl=vl, start=start)
    for start in (7, 9, 16, 255):
        yield 0xEE621457, probe(0xEE621457, start=start, vl=9, flags=8)


def _stream(word: int, old: Image, vector: bool) -> tuple[list[int], int, list[str]]:
    # x5 is used exclusively for signature data, x6 addresses, x7 scratch.
    words: list[int] = []
    labels: list[str] = []

    def li(rd: int, n: int) -> None:
        for i in range(55, -1, -11):
            if i != 55:
                words.append(11 << 20 | rd << 15 | 1 << 12 | rd << 7 | 0x13)
            words.append(
                ((n >> i) & 2047) << 20 | (rd if i != 55 else 0) << 15 | rd << 7 | 0x13
            )

    def csr(address: int, n: int) -> None:
        li(7, n)
        words.append(address << 20 | 7 << 15 | 0x1073)

    def record(name: str, insn: int) -> None:
        labels.append(name)
        words.append(insn | 5 << 7)

    def dump(prefix: str) -> None:
        for i in range(32):
            record(f"{prefix}f{i}", 0xE2000053 | i << 15)
        if vector:
            for group in range(4):
                li(6, 0x80020000 + group * 256)
                words.append(0xE2800027 | 6 << 15 | group << 10)
                for i in range(32):
                    record(
                        f"{prefix}v{group * 32 + i}", (8 * i) << 20 | 6 << 15 | 0x3003
                    )

    csr(0x300, 0x6600 if vector else 0x6000)
    record("misa", 0x30102073)
    if vector:
        record("vlenb", 0xC2202073)
        for vt in (8, 10, 24):
            record(f"max{vt}", vt << 20 | 0x7057)
        for group in range(4):
            li(6, 0x80020000 + group * 256)
            for i in range(0, 256, 8):
                li(7, old.read(group * 8, i // 8, 8))
                words.append(
                    (i >> 5) << 25 | 7 << 20 | 6 << 15 | (i & 31) << 7 | 0x3023
                )
            words.append(0xE2800007 | 6 << 15 | group << 10)
    for i, x in enumerate(old.fp):
        li(7, x)
        words.append(0xF2000053 | 7 << 15 | i << 7)
    dump("before")
    if vector:
        li(7, old.vl)
        record("length", old.vt << 20 | 7 << 15 | 0x7057)
        csr(15, (old.vxrm << 1) | old.vxsat)
    csr(3, old.frm << 5 | old.flags)
    for addr in (0x342, 0x341, 0x343):
        csr(addr, 0)
    if vector:
        csr(8, old.start)
        record("start", 0x00802073)
    # mtvec is the very next word after the probe. Both paths capture CSRs
    # immediately, without an intervening vector instruction or handler write.
    words.extend((0x00000317, 0x01030313, 0x30531073))
    index = len(words)
    words.append(word)
    for addr, name in ((0x342, "cause"), (0x341, "epc"), (0x343, "tval"), (3, "fcsr")):
        record(name, addr << 20 | 0x2073)
    if vector:
        for addr, name in ((8, "vstart"), (0xC20, "vl"), (0xC21, "vt"), (15, "vcsr")):
            record(name, addr << 20 | 0x2073)
        csr(8, 0)
    dump("after")
    return words, index, labels


def _spike(directory: Path, profile: Profile, words: list[int]) -> list[int]:
    source = directory / "probe.S"
    elf = directory / "probe.elf"
    # -Ttext alone can put the ELF headers in a LOAD segment one page
    # below Spike's RAM. Keep the entry PC and both segments inside RAM.
    script = directory / "probe.ld"
    script.write_text(
        """ENTRY(_start)
SECTIONS {
  . = 0x80000000;
  .text : { *(.text) }
  . = ALIGN(4096);
  .tohost : { *(.tohost) }
}
"""
    )
    source.write_text(
        ".option norvc\n.globl _start\n_start:\n"
        + "".join(f".4byte 0x{x:08x}\n" for x in words)
        + """li t2,1
la t1,tohost
sd t2,0(t1)
1: j 1b
.section .tohost,"aw"
.balign 64
.globl tohost,fromhost
tohost: .dword 0
fromhost: .dword 0
"""
    )
    subprocess.run(
        [
            "riscv64-linux-gcc",
            "-march=rv64gc",
            "-mabi=lp64d",
            "-nostdlib",
            "-static",
            "-no-pie",
            "-Wl,--build-id=none,--no-relax",
            "-T",
            str(script),
            str(source),
            "-o",
            str(elf),
        ],
        check=True,
    )
    proc = subprocess.run(
        [
            "spike",
            "--priv=msu",
            f"--isa={profile.spike}",
            "--log-commits",
            "-m0x80000000:0x400000",
            str(elf),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    log = proc.stdout + proc.stderr
    (directory / "spike.log").write_text(log)
    if proc.returncode:
        raise RuntimeError(log[-512:])
    # Spike also writes x5 in its boot ROM. Check the payload PC and
    # instruction word before taking a signature value from the trace.
    records = re.findall(
        r"^core\s+0:\s+\d+\s+0x([0-9a-fA-F]+)\s+\(0x([0-9a-fA-F]+)\)\s+x\s*5\s+0x([0-9a-fA-F]+)",
        log,
        re.MULTILINE,
    )
    values = []
    for pc_hex, insn_hex, data_hex in records:
        pc = int(pc_hex, 16)
        if pc < 0x80000000:
            continue
        index, offset = divmod(pc - 0x80000000, 4)
        assert not offset and int(insn_hex, 16) == words[index]
        values.append(int(data_hex, 16))
    return values


class SailProbeError(Exception):
    """A protocol failure while awaiting the tested instruction itself."""


def _sail(
    directory: Path, profile: Profile, words: list[int], index: int
) -> tuple[list[int], bool]:
    config = write_sail_config(30, directory, vlen=256 if profile.vector else None)
    settings = json.loads(config.read_text())
    ext: dict[str, Any] = {"Zfbfmin": {"supported": profile.row[0] == "1"}}
    if profile.vector:
        ext.update(
            {
                "V": {
                    "support_level": "Full",
                    "mutable_misa": False,
                    "vlen_exp": 8,
                    "elen_exp": 6,
                    "reserved_behavior": {
                        "illegal_vtype": "IllegalVtype_SetVill",
                        "vstart_out_of_bounds": "Vstart_Illegal",
                    },
                    "vstart": {"zero_required": {"arith": False}},
                },
                "Zvfhmin": {"supported": True},
                "Zvfh": {"supported": profile.half},
                "Zvfbfmin": {"supported": profile.row[1] == "1"},
                "Zvfbfwma": {"supported": profile.row[2] == "1"},
            }
        )
    merge_settings(settings, {"extensions": ext})
    config.write_text(json.dumps(settings, indent=2))
    port, _ = free_ports()
    with (directory / "sail.log").open("wb") as log:
        proc = subprocess.Popen(
            [
                "sail_riscv_sim",
                "--config-override",
                str(config),
                "--disable-trap-loop-detection",
                "--rvfi-dii",
                str(port),
            ],
            stdout=log,
            stderr=log,
        )
        try:
            for _ in range(80):
                try:
                    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
                    break
                except OSError:
                    if proc.poll() is not None:
                        raise RuntimeError("Sail startup failed")
                    time.sleep(0.05)
            else:
                raise TimeoutError("Sail startup")
            with sock:
                reader = wire.PacketReader(sock)
                sock.sendall(wire.DiiPacket(wire.VERSION_QUERY_WORD, 1, 0).encode())
                reader.read(wire.V1_PACKET_BYTES)
                sock.sendall(wire.DiiPacket(2, 1, wire.CMD_SET_VERSION).encode())
                assert reader.read(16) == wire.version_ack(2)
                sock.sendall(wire.DiiPacket(0, 1, 0).encode())
                assert wire.decode_v2(reader).halt
                values = []
                trapped = False
                # Drain setup before sending the probe alone. A model abort
                # must be attributable to that word, even on a TCP reset.
                boundaries = sorted(
                    {*range(0, len(words), 64), index, index + 1, len(words)}
                )
                for base, stop in pairwise(boundaries):
                    group = words[base:stop]
                    sock.sendall(
                        b"".join(wire.DiiPacket(w, 1, 1).encode() for w in group)
                    )
                    for i, w in enumerate(group, base):
                        try:
                            pkt = wire.decode_v2(reader)
                        except (EOFError, ConnectionError) as exc:
                            if i == index:
                                raise SailProbeError(hex(w)) from exc
                            raise
                        assert pkt.pc_rdata == 0x80000000 + 4 * i and pkt.ixl == 2, (
                            i,
                            pkt,
                        )
                        if i == index:
                            trapped = bool(pkt.trap)
                            assert pkt.pc_wdata == pkt.pc_rdata + 4
                        else:
                            assert not pkt.trap, (hex(w), pkt)
                        if pkt.rd_addr == 5:
                            values.append(pkt.rd_wdata)
                return values, trapped
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()


def _compare(
    sig: dict[str, int],
    profile: Profile,
    old: Image,
    want: Outcome,
    word: int,
    model: str,
) -> str:
    assert sig["misa"] >> 62 == 2 and sig["misa"] & 40 == 40
    if profile.vector:
        assert (sig["vlenb"], sig["max8"], sig["max10"], sig["max24"]) == (
            32,
            16,
            64,
            4,
        )
        assert sig["start"] == old.start and sig["length"] == old.vl
        assert (sig["vl"], sig["vt"], sig["vcsr"]) == (
            old.vl,
            old.vt,
            old.vxrm * 2 + old.vxsat,
        )

        def vrf(prefix: str) -> bytes:
            return b"".join(
                sig[f"{prefix}v{i}"].to_bytes(8, "little") for i in range(128)
            )

        assert vrf("before") == old.vrf
    assert tuple(sig[f"beforef{i}"] for i in range(32)) == old.fp
    trap = sig["cause"], sig["epc"], sig["tval"]
    if (
        model == "spike"
        and word in PROBES
        and not want.trap
        and trap == (2, old.pc, word)
    ):
        assert sig["fcsr"] == (old.frm << 5 | old.flags)
        assert tuple(sig[f"afterf{i}"] for i in range(32)) == old.fp
        if profile.vector:
            assert vrf("after") == old.vrf and sig["vstart"] == old.start
        return "unsupported-positive-probe"
    assert tuple(sig[f"afterf{i}"] for i in range(32)) == want.after.fp
    if (
        model == "spike"
        and profile.row == "111"
        and not old.start
        and old.vl == 1
        and trap == (0, 0, 0)
        and want.trap
        and (
            (old.vt == 9 and word in (0xEEA21457, 0xEE651457, 0xEEA05457))
            or (old.vt == 8 and word in (0xEC021457, 0xEC601457))
        )
    ):
        # If the model executed the forbidden alias, constrain the resulting
        # image too. Copy just the colliding input to a legal, disjoint group
        # and project the legal delta back onto the original image.
        image = bytearray(old.vrf)
        rs = 10 if old.vt == 9 else 0
        shift = 15 if word in (0xEE651457, 0xEC601457) else 20
        image[512:576] = image[rs * 32 : rs * 32 + 64]
        surrogate = execute(
            word ^ ((rs ^ 16) << shift), replace(old, vrf=bytes(image)), check=softfloat
        )
        assert not surrogate.trap and sig["vstart"] == 0
        assert sig["fcsr"] == (old.frm << 5 | surrogate.after.flags)
        image = bytearray(old.vrf)
        for offset, value in surrogate.writes.items():
            image[offset] = value
        assert vrf("after") == bytes(image)
        return "expected-source-EEW-disagreement"
    assert trap == (want.trap or (0, 0, 0)), (trap, want.trap)
    if profile.vector:
        check_vrf(old, want, vrf("after"), isa=True)
        assert sig["vstart"] == want.after.start
    expected = old.frm << 5 | want.after.flags
    if (
        model == "sail"
        and profile.row == "111"
        and word == 0xEC405457
        and old.vt == 8
        and old.fp[0] == 0xFFFFFFFFFFFF7F81
        and not want.writes
        and not want.trap
        and not expected & 16
        and sig["fcsr"] == expected | 16
    ):
        return "expected-inactive-NV-disagreement"
    assert sig["fcsr"] == expected, (sig["fcsr"], expected)
    return "matched"


def main() -> None:
    """Keep isolated logs and an explicit disposition for every reference response."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--image", required=True, help="frost image digest")
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)
    assert (
        subprocess.check_output(["sail_riscv_sim", "--version"], text=True).strip()
        == SAIL
    )
    pins = (ROOT / "Dockerfile").read_text()
    assert SPIKE in pins and ARCHIVE in pins
    binaries = [Path(shutil.which(cmd) or cmd) for cmd in ("spike", "sail_riscv_sim")]
    binaries.append(Path("/usr/local/lib/libsoftfloat.so"))
    provenance = {
        "image": args.image,
        "spike": SPIKE,
        "sail": SAIL,
        "sail_archive": ARCHIVE,
        "sha256": {
            str(f): hashlib.sha256(f.read_bytes()).hexdigest() if f.is_file() else None
            for f in binaries
        },
    }
    (args.directory / "pins.json").write_text(json.dumps(provenance, indent=2))
    counts: Counter[str] = Counter()
    profiles = [
        Profile(row, half=h)
        for h in (True, False)
        for row in ("000", "100", "010", "110", "111")
    ]
    profiles += [Profile(row, False) for row in ("000", "100")]
    for p, profile in enumerate(profiles):
        unsupported = False
        for i, (word, original) in enumerate(_cases(profile)):
            words, index, labels = _stream(word, original, profile.vector)
            old = replace(original, pc=0x80000000 + 4 * index)
            want = execute(
                word, old, profile.row, vector=profile.vector, check=softfloat
            )
            for model in ("spike", "sail"):
                directory = args.directory / f"{p:02}-{i:03}-{model}"
                directory.mkdir(exist_ok=True)
                info: dict[str, Any] = {
                    "model": model,
                    "row": profile.defines,
                    "vector": profile.vector,
                    "pre": {
                        "vl": old.vl,
                        "vstart": old.start,
                        "vtype": old.vt,
                        "fflags": old.flags,
                        "frm": old.frm,
                    },
                    "isa": profile.spike,
                    "word": hex(word),
                    "instruction": disassemble(word),
                    "pc": old.pc,
                    "expected_trap": want.trap,
                    "expected_flags": want.after.flags,
                    "expected_start": want.after.start,
                    "expected_writes": want.writes,
                    "program": words,
                }
                try:
                    if model == "spike" and not binaries[0].is_file():
                        status = "unsupported-missing-spike"
                    elif model == "spike" and unsupported and i >= len(PROBES):
                        status = "unsupported-spike-profile"
                    elif model == "spike" and old.start:
                        status = "unsupported-restart"
                    else:
                        if model == "sail":
                            values, trapped = _sail(directory, profile, words, index)
                            assert trapped == bool(want.trap)
                        else:
                            values = _spike(directory, profile, words)
                        info["signature"] = dict(zip(labels, values, strict=True))
                        status = _compare(
                            info["signature"], profile, old, want, word, model
                        )
                except Exception as error:
                    info["failure"] = repr(error)
                    status = "unexplained"
                    if (
                        model == "spike"
                        and isinstance(error, RuntimeError)
                        and re.search(
                            r"(unknown|unsupported|invalid|bad).*(extension|isa)",
                            str(error),
                            re.I,
                        )
                    ):
                        status = "unsupported-spike-isa"
                    if (
                        model == "sail"
                        and isinstance(error, SailProbeError)
                        and word in (0xEE805857, 0xEE405457)
                        and old.vl == 1
                        and not old.start
                        and profile.row == "111"
                        and (directory / "sail.log").is_file()
                        and old.vt == 11
                        and "assert"
                        in (directory / "sail.log").read_text(errors="replace").lower()
                    ):
                        status = "model-failure-m8"
                if model == "spike" and i < len(PROBES) and status != "matched":
                    unsupported = True
                info["status"] = status
                counts[status] += 1
                (directory / "response.json").write_text(json.dumps(info, indent=2))
    (args.directory / "counts.json").write_text(json.dumps(counts, indent=2))
    print(json.dumps(counts, indent=2))
    if counts["unexplained"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
