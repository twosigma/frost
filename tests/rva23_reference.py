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
import json
import os
import re
import struct
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))
from cocotb_tests import rva23_common as common
from cocotb_tests import rva23_u_exec as q0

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


def run(out: Path) -> None:
    """Use a fresh signature, closed stdin and a non-interactive bounded invocation."""
    out.mkdir(parents=True, exist_ok=True)
    assert not any(out.iterdir()), "output must be empty"
    app = ROOT / "sw/apps/rva23_u_exec"
    selection = out / "selection.inc"
    size = 16 + sum(8 * len(q0.results(t)) + 192 for t in SELECTION)
    selection.write_text(
        f"#define SIGNATURE_BYTES {size}\n"
        + "".join(
            f"trial {t.case}, {len(q0.results(t))}, {t.operand:#x}\n" for t in SELECTION
        )
    )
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
            str(app / "spike.ld"),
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
                selected=[t.key for t in SELECTION],
                excluded=EXCLUDED,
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
                q0.audit(common.Image(elf))
    verify(signature.read_text())
    print(f"Spike checked {len(SELECTION)} records, {size} bytes before padding")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=["rva23_u_exec"], required=True)
    parser.add_argument("--slice", choices=["0"], required=True)
    parser.add_argument("--out", type=Path, required=True)
    run(parser.parse_args().out.resolve())
