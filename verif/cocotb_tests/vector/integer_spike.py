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

"""Generate legal integer dependency chains and check each result with Spike."""

import random
import struct
import subprocess
import tempfile
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from cocotb_tests.vector.integer_stream import CRYPTO, IntegerOp, Op, Result, Stream

SOURCE = (
    Path(__file__).resolve().parents[3] / "hw/sim/vector_reference/integer_trace.cpp"
)
STATE_BYTES = 32  # vl, vtype, vstart, vxsat


def mask_operands(vlen: int, rng: random.Random) -> list[IntegerOp]:
    """Turn a scalar seed into a mask and reuse the resulting indices."""
    count = rng.choice((63, 64, 65, vlen - 1, vlen))
    half = vlen // 2
    # With m8 and SEW=32, the seed is just one 64-bit value. Have the
    # reduction overwrite that same register, then read it as packed bits.
    seed = rng.getrandbits(64)
    red = rng.choice(("wredsum", "wredsumu"))
    scan = rng.choice(("msbf", "msif", "msof"))
    carry = rng.choice(("madc", "msbc"))
    index = rng.choice((0, half - 1, half, 65535))
    return [
        IntegerOp("mv_s_x", 31, sew=64, log_lm=3, vl=1, vx=True, scalar=seed),
        IntegerOp(red, 31, 31, 8, log_lm=3, vl=vlen // 32 + 1, vm=rng.getrandbits(1)),
        IntegerOp("msltu", 0, 16, 8, sew=8, log_lm=3, vl=count),
        IntegerOp(scan, 1, vs2=31, sew=8, log_lm=3, vl=count, vm=0),
        IntegerOp("mxor", 31, 1, 31, sew=8, log_lm=3, vl=count),
        IntegerOp("iota", 8, vs2=31, sew=8, log_lm=3, vl=count),
        IntegerOp("iota", 8, vs2=0, sew=8, log_lm=3, vl=count, vm=0),
        IntegerOp("compress", 16, 31, 8, sew=8, log_lm=3, vl=count),
        IntegerOp(
            "slide1up", 8, vs2=16, sew=8, log_lm=3, vl=count, vx=True, scalar=seed
        ),
        IntegerOp(carry, 31, 8, 16, sew=8, log_lm=3, vl=count, vm=0),
        # The index group is twice as wide as the data. The inserted
        # last index selects the final source element or falls outside it.
        IntegerOp("id", 16, sew=16, log_lm=3, vl=half),
        IntegerOp(
            "slide1down", 16, vs2=16, sew=16, log_lm=3, vl=half, vx=True, scalar=index
        ),
        IntegerOp("rgatherei16", 24, 16, 8, sew=8, log_lm=2, vl=half),
    ]


def program(vlen: int, seed: int) -> list[IntegerOp]:
    """Shuffle all supported geometries and reuse the same groups throughout."""
    rng = random.Random(seed)
    shapes = [
        (w, lm) for w in (8, 16, 32, 64) for lm in range(-3, 4) if w <= 64 * 2**lm
    ]
    rng.shuffle(shapes)
    ops = []
    # A single destination can hold bytes from several recent writers.
    # Change the size of the accumulating elements on each handoff.
    for wide in (False, True):
        a, b, c = rng.sample([8, 16, 24], 3)
        widths = [8, 16, 32] if wide else [8, 16, 32, 64]
        rng.shuffle(widths)
        for i, sew in enumerate(widths):
            lm = 0 if wide else 1
            n = (vlen // sew) << lm
            if i == 0:
                name = "wmulsu" if wide else "mul"
            elif wide:
                name = rng.choice(["wmacc", "wmaccu", "wmaccsu", "wmaccus"])
            else:
                name = rng.choice(["macc", "nmsac"])
            vx = name == "wmaccus" or bool(rng.getrandbits(1))
            ops.append(
                IntegerOp(
                    name,
                    a,
                    b,
                    c,
                    sew=sew,
                    log_lm=lm,
                    vl=n - int(i == 0),
                    vm=int(i != 1),
                    vx=vx,
                    scalar=rng.getrandbits(64) if vx else 0,
                )
            )
    ops.extend(mask_operands(vlen, rng))
    for sew, log_lm in shapes:
        n = int(vlen // sew * 2**log_lm)
        vl = rng.choice([1, n - 1, n, rng.randint(1, n)])
        a, b, c = rng.sample([8, 16, 24], 3)

        rm = rng.randrange(4)

        def add(
            name: str,
            dest: int,
            left: int,
            right: int = 0,
            *,
            length: int = vl,
            masked: bool = False,
            scalar: int | None = None,
            start: int = 0,
        ) -> None:
            """Add a legal operation with this group and rounding mode."""
            ops.append(
                IntegerOp(
                    name,
                    vd=dest,
                    vs2=left,
                    vs1=right,
                    sew=sew,
                    log_lm=log_lm,
                    vl=length,
                    start=start,
                    vm=int(not masked),
                    rm=rm,
                    vx=scalar is not None,
                    scalar=scalar or 0,
                )
            )

        # A mask producer, a dependent in-place operation, then two
        # consecutive writers of the same bytes with different predicates.
        add(rng.choice(["msltu", "mslt", "msne"]), 0, a, b, length=n)
        add(rng.choice(["add", "ror", "sra", "min", "maxu"]), a, a, c, masked=True)
        add(rng.choice(["mul", "mulhu", "mulhsu", "mulh"]), b, a, c)
        add(rng.choice(["macc", "nmsac", "madd", "nmsub"]), b, a, c, masked=True)
        # Unary subcodes and immediate operands use the same field as vs1.
        # Follow them with data consumers, including signed saturation and
        # the high rotate bit.
        add(
            rng.choice(["brev", "brev8", "rev8", "clz", "ctz", "cpop"]),
            c,
            c,
            masked=bool(rng.getrandbits(1)),
        )
        for name, imm in (
            ("ror", rng.choice([0, 1, 31, 32, 33, 63])),
            ("sadd", rng.choice([-16, -1, 0, 1, 15])),
        ):
            ops.append(
                IntegerOp(
                    name,
                    c,
                    vs2=c,
                    sew=sew,
                    log_lm=log_lm,
                    vl=n,
                    vm=rng.getrandbits(1),
                    rm=rm,
                    immediate=imm,
                )
            )
        # Overwrite the carry input or a low data register with a packed
        # mask. The following instruction consumes the new mask or data.
        length = rng.choice([1, n, vl, min(9, n)])
        dest = rng.choice([0, b, c])
        vm = rng.getrandbits(1)
        if dest != c and rng.getrandbits(1):
            imm = rng.choice([-16, -1, 0, 1, 15])
            ops.append(
                IntegerOp(
                    "madc",
                    dest,
                    vs2=b,
                    sew=sew,
                    log_lm=log_lm,
                    vl=length,
                    vm=vm,
                    rm=rm,
                    immediate=imm,
                )
            )
            ops.append(
                IntegerOp(
                    "adc",
                    a,
                    vs2=b,
                    sew=sew,
                    log_lm=log_lm,
                    vl=length,
                    vm=0,
                    rm=rm,
                    immediate=imm,
                )
            )
        else:
            add(rng.choice(["madc", "msbc"]), dest, b, c, length=length, masked=not vm)
            add(rng.choice(["adc", "sbc"]), a, b, c, length=length, masked=True)
        if log_lm == 0:
            add(
                rng.choice(["divu", "div", "remu", "rem"]),
                c,
                c,
                length=min(n, 9),
                masked=True,
                scalar=rng.choice([0, 1, 3, (1 << 64) - 1, 1 << (sew - 1)]),
            )
        if sew < 64 and log_lm < 3:
            # With fractional LMUL the narrow source has to be disjoint.
            high = a + (1 << log_lm) if log_lm >= 0 else b
            left, right = rng.sample([high, c], 2)
            add(
                rng.choice(["wadd", "wsubu", "wmulsu", "wmul"]),
                a,
                left,
                right,
                length=n,
            )
            add(rng.choice(["nclip", "nclipu", "nsra", "nsrl"]), a, a, b, masked=True)
        else:
            add(rng.choice(["smul", "sadd", "ssub", "ssrl", "ssra", "asub"]), b, c, a)
            add("slidedown", b, b, scalar=rng.choice([0, n - 1, n, (1 << 64) - 1]))
        add(rng.choice(["redsum", "redxor", "redmin", "redmaxu"]), b, b, a, masked=True)
        if sew == 64:
            add(
                rng.choice(["clmul", "clmulh"]),
                c,
                c,
                b,
                length=n,
                masked=bool(rng.getrandbits(1)),
                start=rng.randrange(n),
                scalar=rng.getrandbits(64) if rng.getrandbits(1) else None,
            )
        elif log_lm >= 0:
            add("iota", b, 0, length=n)
            add("rgather", c, a, b, length=n)
        else:
            add("compress", c, a, 0, length=n)
        if sew > 8 and log_lm > 0:
            # For an overlapping extension the source must be an integral
            # group, placed at the upper end of the destination.
            group = 1 << log_lm
            factor = rng.choice([k for k in (2, 4, 8) if k <= min(group, sew // 8)])
            source = c + group - group // factor
            add(rng.choice(["sext", "zext"]) + str(factor), c, source, length=n)
            add("slide1down", c, c, length=n, scalar=rng.getrandbits(64))
        if sew in (32, 64) and n >= 4:
            add(
                rng.choice(["vsha2ms", "vsha2ch", "vsha2cl"]),
                c,
                b,
                a,
                length=n,
                start=4 * rng.randrange(n // 4),
            )
            if sew == 32:
                # The previous result occupies c. SHA can read it twice
                # but must keep the destination separate. A broadcast
                # reads a single, possibly unaligned register of c.
                # The remaining forms may overwrite their own source.
                name = rng.choice(list(CRYPTO))
                dest, left, right = b, c, a
                if name.startswith("vsha2"):
                    right = rng.choice([a, c])
                elif name.endswith(".vs"):
                    left += rng.randrange(max(1, int(2**log_lm)))
                else:
                    dest = rng.choice([b, c])
                add(name, dest, left, right, length=n, start=4 * rng.randrange(n // 4))
    return ops


@contextmanager
def spike_reference() -> Iterator[Path]:
    """Build one instruction runner using the image's installed Spike library."""
    with tempfile.TemporaryDirectory() as tmp:
        exe = Path(tmp) / "integer_trace"
        subprocess.run(
            [
                "clang++",
                "-std=c++17",
                "-I/usr/local/include",
                "-L/usr/local/lib",
                "-Wl,-rpath,/usr/local/lib",
                str(SOURCE),
                "-lriscv",
                "-o",
                str(exe),
            ],
            check=True,
            timeout=60,
        )
        yield exe


def compare(
    exe: Path, vlen: int, state: list[int], results: list[Result]
) -> Counter[str]:
    """Validate each full Spike snapshot before using its bytes in the DUT comparison."""
    counts: Counter[str] = Counter()
    row_bytes = vlen // 8
    request = bytearray(b"".join(r.to_bytes(row_bytes, "little") for r in state))
    for result in results:
        op = result.op
        request.extend(
            struct.pack("<6Q", op.insn(), op.scalar, op.vtype, op.vl, op.start, op.rm)
        )
    with tempfile.TemporaryFile() as out:
        subprocess.run(
            [str(exe), str(vlen)],
            input=bytes(request),
            stdout=out,
            check=True,
            timeout=30,
        )
        out.seek(0)
        for i, result in enumerate(results):
            op = result.op
            image = out.read(STATE_BYTES + 32 * row_bytes)
            assert len(image) == STATE_BYTES + 32 * row_bytes, (i, op, len(image))
            status = struct.unpack_from("<4Q", image)
            assert status == (op.vl, op.vtype, 0, int(result.sat)), (
                i,
                op,
                status,
                result.sat,
            )
            # Count inputs before a possible write to v0. A carry or
            # borrow input supplies data even when the bit is zero.
            if not op.vm and op.start < op.vl:
                body = (1 << op.vl) - (1 << op.start)
                ones = (state[0] & body).bit_count()
                zeros = op.vl - op.start - ones
                if op.kind in ("adc", "madc", "sbc", "msbc"):
                    counts["carry_ones"] += ones
                    counts["carry_zeros"] += zeros
                else:
                    counts["active"] += ones
                    counts["masked"] += zeros
                    counts[
                        "mixed" if ones and zeros else "full" if ones else "empty"
                    ] += 1
                    if (
                        op.kind in ("div", "divu", "rem", "remu")
                        and op.vx
                        and op.scalar == 0
                    ):
                        counts["active_zero_divisor"] += ones
            counts["saturating"] += result.sat
            for r, value in result.data.items():
                state[r] = value
            for r, value in enumerate(state):
                p = STATE_BYTES + r * row_bytes
                want = int.from_bytes(image[p : p + row_bytes], "little")
                assert want == value, (i, op, r, hex(want), hex(value))
                if r in result.data:
                    result.data[r] = want
        assert out.read(1) == b""
    return counts


class SpikeStream(Stream):
    """Check the per-instruction Python trace against Spike before issue."""

    def __init__(self, dut: Any, seed: int, reference: Path) -> None:
        """Reuse the same reference executable across seeds."""
        super().__init__(dut, seed)
        self.reference = reference

    def predict(self, program: list[Op], lmul: int) -> None:
        """Take a register snapshot from before the first arithmetic instruction."""
        regs = self.ref.regs.copy()
        super().predict(program, lmul)
        if self.ref.results:
            counts = compare(self.reference, self.vlen, regs, list(self.ref.results))
            self.dut._log.info("Integer mask activity %s", dict(counts))
            assert regs == self.ref.regs
