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

"""Build a standalone deterministic RVA23 signature and compare Spike word by word."""

import argparse
import gzip
import json
import os
import re
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))
from cocotb_tests import rva23_common as common
from cocotb_tests import rva23_u_exec as q0
from cocotb_tests import rva23_order as order

ROOT = Path(__file__).resolve().parents[1]

ISA = "rv64imafdcv_zicsr_zifencei_zba_zbb_zbs_zfa_zfhmin_zvfhmin_zvbb_zvl256b_zicond_zimop_zcmop_zcb_zicclsm"
EXCLUDED = {
    8: "counter gates",
    9: "HPM selector",
    16: "cache block",
    17: "cache management",
    19: "zero gates",
    32: "TW policy",
    33: "pointer masking",
}
SELECTION = [
    t
    for t in q0.TRIALS
    if t.case not in EXCLUDED and (not t.phase or t.case in (21, 25))
]


def verify(text: str) -> None:
    """Reassemble little-endian HTIF words and require exact payload and padding."""
    words = text.splitlines()
    assert all(re.fullmatch("[0-9a-fA-F]{8}", w) for w in words), "signature word"
    raw = b"".join(int(w, 16).to_bytes(4, "little") for w in words)
    assert len(raw) >= 16, "missing signature"
    vb, misa = struct.unpack_from("<QQ", raw)
    bits = sum(1 << (ord(c) - 65) for c in "IMAFDCV")
    assert vb == 32 and misa >> 62 == 2 and misa & bits == bits, "Spike architecture"
    offset = 16
    for t in SELECTION:
        values = q0.results(t)
        expected = struct.pack(f"<{len(values)}Q", *values) + q0.memory(t)
        assert raw[offset : offset + len(expected)] == expected, (
            f"{t.key} Spike result at {offset}"
        )
        offset += len(expected)
    assert raw[offset:] == bytes(-offset % 16), "signature length or padding"


def selection_text(suite: Any) -> tuple[str, int]:
    """Emit inputs and lengths only. Portable bytes come from actual execution."""
    size = 16 + sum(12 + len(b) for b in suite.EXPECTED.values())
    rows = "".join(
        f"trial {key.replace('/', ',')},{len(data)}\n"
        for key, data in suite.EXPECTED.items()
    )
    return f"#define SIGNATURE_BYTES {size}\n" + rows, size


def portable(text: str, suite: Any) -> dict[str, bytes]:
    """Check each HTIF header and result in independent selection order."""
    words = text.splitlines()
    assert all(re.fullmatch("[0-9a-fA-F]{8}", w) for w in words), "signature word"
    raw = b"".join(int(w, 16).to_bytes(4, "little") for w in words)
    assert len(raw) >= 16, "preamble"
    vb, misa = struct.unpack_from("<QQ", raw)
    bits = sum(1 << (ord(c) - 65) for c in "IMAFDCV")
    assert vb == 32 and misa >> 62 == 2 and misa & bits == bits, "Spike architecture"
    rows = {}
    offset = 16
    for key, data in suite.EXPECTED.items():
        assert raw[offset : offset + 12] == struct.pack(
            "<3I", *map(int, key.split("/")), len(data)
        ), key + " header"
        offset += 12
        rows[key] = raw[offset : offset + len(data)]
        order.equal(key + " Spike", rows[key], data)
        offset += len(data)
    assert raw[offset:] == bytes(-offset % 16), "padding"
    return rows


def compare(directory: Path, suite: Any, spike: dict[str, bytes]) -> dict[str, str]:
    """Reopen all three independent raw target boots and replay their checkers."""
    required = {"bram-1", "bram-2", "ddr-1"}
    assert {d.name for d in directory.iterdir()} == required, "boot set"
    run = None
    provenance = order.provenance(suite)
    epochs = set()
    first = None
    receipts = {}
    for name in sorted(required):
        root = directory / name
        packet = (root / "receipt.json").read_bytes()
        r = json.loads(packet)
        assert (r["suite"], r["slice"], r["selection"]) == (
            suite.NUMBER,
            0,
            list(spike),
        )
        assert r["run"] and (run is None or run == r["run"]), "qualification"
        run = r["run"]
        assert f"{r['tier']}-{r['boot']}" == name, "duplicate boot"
        epoch = (r["tier"], r["epoch"])
        assert epoch not in epochs and 0 < r["cycles"] <= suite.WATCHDOG, (
            "stale receipt"
        )
        epochs.add(epoch)
        assert r["provenance"] == provenance and r["argv"] and r["argv"][0], (
            "inputs or toolchain"
        )
        order.validate_environment(r["env"])
        if name == "bram-1":
            first = r
        if name == "bram-2":
            assert first and first["epoch"] < r["epoch"] and first["env"] == r["env"], (
                "reset"
            )
            assert first["argv"] == r["argv"] and all(
                first["files"][key] == r["files"][key]
                for key in (*order.IMAGES, "sw.elf")
            )
            assert first["files"]["log.gz"] != r["files"]["log.gz"], "duplicate log"
        data = {
            k: (root / k).read_bytes()
            for k in (*order.IMAGES, "signature", "sw.elf", "projection", "log.gz")
        }
        assert r["files"] == {k: [len(v), order.digest(v)] for k, v in data.items()}, (
            "artifact digest"
        )
        image = common.Image(root / "sw.elf")
        image.check_map(suite.NUMBER)
        assert (image.pc["u_begin"] >= 0x80000000) == (r["tier"] == "ddr")
        suite.audit(image)
        order.check_text(image, r["tier"])
        rows, soc = json.loads(gzip.decompress(data["log.gz"]))
        assert r["epoch"] < rows[0][1] and rows[-1][0] <= r["cycles"], "cycle envelope"
        actual = order.verify(suite, data["signature"], rows, image.pc, soc, False)
        assert b"".join(actual.values()) == data["projection"]
        for key, b in actual.items():
            order.equal(name + " " + key, b, spike[key])
        receipts[name] = order.digest(packet)
    return receipts


def run(out: Path, name: str = "rva23_u_exec", observed: Path | None = None) -> None:
    """Use a fresh signature, closed stdin and a non-interactive bounded invocation."""
    out.mkdir(parents=True, exist_ok=True)
    assert not any(out.iterdir()), "output must be empty"
    suite = common.program(name)
    app = ROOT / "sw/apps" / name
    selection = out / "selection.inc"
    size = 16 + sum(8 * len(q0.results(t)) + 192 for t in SELECTION)
    selection.write_text(
        f"#define SIGNATURE_BYTES {size}\n"
        + "".join(
            f"trial {t.case}, {len(q0.results(t))}, {t.operand:#x}\n" for t in SELECTION
        )
    )
    selected = [t.key for t in SELECTION]
    excluded = {str(k): v for k, v in EXCLUDED.items()}
    if suite is not q0:
        inputs, size = selection_text(suite)
        selection.write_text(inputs)
        selected = list(suite.EXPECTED)
        excluded = {
            f"{t.case}/{t.phase}": suite.EXCLUSIONS[t.case]
            for t in suite.LAYOUT
            if f"{t.case}/{t.phase}" not in selected
        }
    elf = out / "reference.elf"
    signature = out / "signature"
    gcc = os.environ.get("RISCV_PREFIX", "riscv64-linux-") + "gcc"
    commands = [
        [
            gcc,
            "-march=" + ISA,
            "-mabi=lp64d",
            "-mcmodel=medany",
            "-nostdlib",
            "-no-pie",
            "-static",
            "-Wl,--no-relax",
            "-Wl,--build-id=none",
            "-DRVA23_REFERENCE",
            "-I" + str(out),
            "-T",
            str(ROOT / "sw/apps/rva23_u_exec/spike.ld"),
            str(app / "spike_start.S"),
            str(app / "probes.S"),
            "-o",
            str(elf),
        ],
        [
            "spike",
            "--isa=" + ISA,
            "+signature=" + str(signature),
            "+signature-granularity=4",
            str(elf),
        ],
    ]
    (out / "selection.json").write_text(
        json.dumps(
            dict(
                commands=commands,
                selected=selected,
                excluded=excluded,
                suite=name,
                scope="Deterministic results only. Privilege and fault phases run on the DUT.",
            ),
            indent=2,
        )
    )
    with (out / "run.log").open("w") as log:
        for command in commands:
            subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                check=True,
                timeout=120,
            )
            if command[0] == gcc:
                suite.audit(common.Image(elf))
    if suite is not q0:
        rows = portable(signature.read_text(), suite)
        receipts = compare(observed, suite, rows) if observed else {}
        files = [
            elf,
            signature,
            selection,
            out / "selection.json",
            app / "probes.S",
            app / "spike_start.S",
            app / "ops.inc",
        ]
        report = dict(
            targets=receipts,
            provenance=order.provenance(suite),
            revision="02b1dc182164bb73b19b050676dd89f0834f8b2e",
            files={str(f): order.digest(f.read_bytes()) for f in files},
            bytes=size + (-size % 16),
            compiler=subprocess.check_output(
                [gcc, "--version"], text=True, timeout=120, stdin=subprocess.DEVNULL
            ),
        )
        (out / "reference.json").write_text(json.dumps(report, indent=2))
        print(name, len(rows), "Spike rows,", len(receipts), "compared boots")
        return
    assert observed is None, "target export is for successor suites"
    verify(signature.read_text())
    print(f"Spike checked {len(SELECTION)} records, {size} bytes before padding")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=list(common.SUITES), required=True)
    parser.add_argument("--slice", choices=["0"], required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--observed", type=Path)
    args = parser.parse_args()
    run(args.out.resolve(), args.suite, args.observed)
