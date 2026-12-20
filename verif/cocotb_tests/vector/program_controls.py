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

"""Run disposable Spike and UART controls with python3 -m cocotb_tests.vector.program_controls."""

import argparse
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

from test_vector_reference import APPS_DIR, SPIKE_EXTENSIONS, SPIKE_MAKEFILE
from vector_string_shards import STRING_SHARDS

from .program_results import check_stream, check_string_shard

_EXTENSIONS = SPIKE_EXTENSIONS + "_zicntr"
_TRAP = '__asm__ volatile("ebreak" ::: "memory");'


def _spike(app: Path, flags: str, failure: str = "", sources: str = "") -> str:
    """Require a clean build and an actual program verdict, including the failing check."""
    with TemporaryDirectory() as build:
        subprocess.run(
            [
                "make",
                "-s",
                "-f",
                SPIKE_MAKEFILE,
                "VLEN=128",
                f"BUILD={build}",
                f"EXTS={_EXTENSIONS}",
                f"EXTRA_CFLAGS={flags}",
                *([f"EXTRA_SRC={sources}"] if sources else []),
            ],
            cwd=app,
            check=True,
        )
        run = subprocess.run(
            [
                "spike",
                f"--isa=rv64imafdcv_{_EXTENSIONS}_zvl128b",
                "-m0x80000000:0x400000",
                f"{build}/sw_vlen128.elf",
            ],
            text=True,
            capture_output=True,
            timeout=300,
        )
    output = run.stdout + run.stderr
    if failure:
        assert run.returncode == 1 and "<<FAIL>>" in output and failure in output, (
            output
        )
        assert "<<PASS>>" not in output, output
    else:
        assert (
            run.returncode == 0 and "<<PASS>>" in output and "<<FAIL>>" not in output
        ), output
    return output


def _change(source: str, anchor: str, replacement: str) -> str:
    """Fail loudly if a source edit no longer targets a unique operation."""
    assert source.count(anchor) == 1, anchor
    return source.replace(anchor, replacement)


def _controls(
    app: Path, mutations: list[tuple[str, str, str]], *, extra: str = ""
) -> str:
    """Run the original and each single mutation from fresh main.c files."""
    main = app / "main.c"
    original = main.read_text() + extra
    sources = "kernels.S" if app.name == "vec_perf_bench" else ""
    flags = "-DVT_QUICK -DVEC_VLEN=128"
    main.write_text(original)
    output = _spike(app, flags, sources=sources)
    for anchor, replacement, failure in mutations:
        main.write_text(_change(original, anchor, replacement))
        _spike(app, flags, failure, sources)
        print(f"{app.name} rejected {failure}", flush=True)
    return output


def _programs(root: Path) -> None:
    """Corrupt legal runs while keeping the remaining controls intact."""
    (root / "vec_common").symlink_to(APPS_DIR / "vec_common")
    for name in (
        "crypto",
        "crypto_exec_test",
        "dot_int",
        "string",
        "string_sweep",
        "zvbb",
        "stream_bench",
        "perf_bench",
    ):
        app = root / f"vec_{name}"
        app.mkdir()
        for src in (APPS_DIR / app.name).iterdir():
            if src.suffix in (".c", ".h", ".S", ".inc") and src.name != "sw.S":
                shutil.copyfile(src, app / src.name)

    _controls(
        root / "vec_crypto",
        [("test_sha256();", f"test_sha256(); {_TRAP}", "unexpected crypto trap")],
    )
    _controls(
        root / "vec_dot_int",
        [("test_int();", f"test_int(); {_TRAP}", "unexpected dot trap")],
    )
    _controls(
        root / "vec_crypto_exec_test",
        [
            (
                "unsigned changed = 0;",
                """unsigned changed = 0;
        images->result[1][1] ^= 1;
        images->reference[1][1] ^= 1;""",
                "overlap known answer",
            ),
        ],
    )
    for name, anchor, failure in (
        (
            "vec_string",
            "test_dispatch_edges();",
            "unexpected trap before page-end checks",
        ),
        (
            "vec_string_sweep",
            'run_section("memmove", test_memmove);',
            "unexpected string trap",
        ),
    ):
        controls = [
            (anchor, "{ " + anchor + " " + _TRAP + " }", failure),
            (
                "void *result = memmove_rvv(d, s, n);",
                "void *result = memmove_rvv(d, s, n); result = d + 1;",
                "memmove overlap",
            ),
        ]
        if name == "vec_string":
            store = "char *result = strcpy_rvv((char *) b_ + 8, (char *) s);"
            controls.append((store, store + " result++;", "strcpy at the page end"))
        else:
            controls.append(
                (
                    "test_main_page_end();",
                    _TRAP + " test_main_page_end();",
                    "no trap from bounded or string reads",
                )
            )
        _controls(root / name, controls)
    _controls(
        root / "vec_zvbb",
        [
            ("RUN4(vandn_vv)", _TRAP + " RUN4(vandn_vv)", "vandn_vv e8 trap"),
            ("vandn.vv v12, v8, v10", "nop", "vandn_vv e8"),
            ("vwsll.vv v12, v8, v9", "nop", "vwsll e8"),
            ("vclmulh.vv v14, v8, v10", "nop", "vclmul/vclmulh"),
            ("vclmul.vx v9, v8, %3", "nop", "vclmul.vx line"),
        ],
    )
    stream = _controls(
        root / "vec_stream_bench",
        [
            (
                "fn(copy_dst, copy_src, n);\n    VT_EQ",
                "/* no warm copy */\n    VT_EQ",
                "warm copy",
            ),
            (
                "fn(add_c, add_a, add_b, n);\n    for",
                "/* no warm add */\n    for",
                "warm add",
            ),
            ("uint64_t seed =", _TRAP + " uint64_t seed =", "unexpected stream trap"),
            *[
                (
                    f'uint64_t c1 = rdcycle();\n    VT_TRUE(c1 > c0, "positive {op} cycles");',
                    f'uint64_t c1 = c0;\n    VT_TRUE(c1 > c0, "positive {op} cycles");',
                    f"positive {op} cycles",
                )
                for op in ("copy", "add")
            ],
        ],
    )
    check_stream(stream, 128)
    row = next(line for line in stream.splitlines() if line.startswith("BENCH "))
    for bad in (
        stream.replace(row, ""),
        stream.replace(row, row + "\n" + row),
        stream.replace("VLEN=128", "VLEN=256"),
        stream.replace(row, re.sub(r": \d+", ": 0", row)),
        stream.replace("cyc/16B", "cyc/elem"),
    ):
        try:
            check_stream(bad, 128)
        except ValueError:
            continue
        raise AssertionError("accepted damaged stream output")
    _benchmark(root / "vec_perf_bench")


def _benchmark(app: Path) -> None:
    """Exercise the actual probes and timer with a two-sample scalar/vector fixture."""
    fixture = r"""
#include "bench.c"
static uint32_t data[4];
static unsigned calls[8];
static void sample(void)
{
    unsigned id = VT_CSR_READ(sscratch);
    unsigned which = ++calls[id];
    if (id && which == 2)
        __asm__ volatile(".rept 64; nop; .endr");
    for (unsigned i = 0; i < 4; i++)
        data[i] = 10 + i;
    (void) which;
}
unsigned bench_workloads(void)
{
    bench_pair("exact", sample, sample, data, sizeof data, 0);
    bench_variant("variant", sample, sample, data, sizeof data, 0);
    bench_pair("tolerant", sample, sample, data, sizeof data, 0.00001f);
    for (unsigned id = 2; id <= 7; id++)
        VT_EQ(calls[id], 2, "two timed samples");
    return bench_failures();
}
unsigned bench_crypto(void) { return 0; }
"""
    output = _controls(
        app,
        [
            (
                "#define DOT_N 64",
                "#define DOT_N 64\n#define dot_i32_scalar_asm(a,b,n) (dot_i32_scalar_asm(a,b,n) + 1)",
                "dot_i32_scalar line",
            ),
            *[
                (
                    "uint64_t elapsed = fn(iters, &out);",
                    f"uint64_t elapsed = fn(iters, &out); if (fn == {fn}) out.{lane}++;",
                    label,
                )
                for fn, lane, label in (
                    ("bench_vadd_m1_vl4", "lanes[3]", "vadd_m1_vl4"),
                    ("bench_vadd_indep", "lanes[27]", "vadd_indep"),
                    ("overlap", "lanes[11]", "overlapped load"),
                    ("bench_vwmul_vl4", "wide[3]", "vwmul_vl4"),
                    (
                        "bench_vmv_xs_behind_vec",
                        "lanes[15]",
                        "add behind scalar transfer",
                    ),
                )
            ],
            (
                "    memcpy_scalar_asm(copy_ref, copy_src, COPY_N);\n    c1",
                "    /* missed copy */\n    c1",
                "memcpy_scalar line",
            ),
            (
                "    memcpy_m1_rvv(copy_dst, copy_src, COPY_N);\n    c1",
                "    /* missed copy */\n    c1",
                "memcpy_m1_rvv source",
            ),
            (
                "    (void) which;",
                "    if (id == 2 && which == 1) data[3]++;",
                "paired results",
            ),
            (
                "    (void) which;",
                "    if (id == 3 && which == 1) data[3]++;",
                "paired results",
            ),
            *[
                (
                    "    for (unsigned i = 0; i < 4; i++)\n        data[i]",
                    f"    if (id == {side} && which == 1) return;\n    for (unsigned i = 0; i < 4; i++)\n        data[i]",
                    "paired results",
                )
                for side in (5, 7)
            ],
        ],
        extra=fixture,
    )
    assert "PAIR exact" in output and "VARIANT variant" in output


def _shards() -> None:
    """Compare every compiled quick selection to the observer and damage its records."""
    for part in STRING_SHARDS:
        output = _spike(APPS_DIR / "vec_string_sweep", part.cflags)
        check_string_shard(output, part.name)
        signature = re.search(r"signature=(0x[0-9a-f]{16})", output)
        assert signature is not None
        for bad in (
            output.replace("SECTION ", ""),
            re.sub(r"cases=\d+", "cases=0", output),
            output.replace(signature[1], f"0x{int(signature[1], 16) ^ 1:016x}"),
            re.sub(r"checks=\d+", "checks=0", output),
        ):
            try:
                check_string_shard(bad, part.name)
            except ValueError:
                continue
            raise AssertionError(f"accepted corrupt string record for {part.name}")
    print(f"Checked {len(STRING_SHARDS)} string shards and their damaged records")


def main() -> None:
    """Select the program mutations or every registered Spike shard."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--shards", action="store_true", help="check every quick string shard"
    )
    if parser.parse_args().shards:
        _shards()
    else:
        with TemporaryDirectory() as tmp:
            _programs(Path(tmp))
        print("Vector program controls passed")


if __name__ == "__main__":
    main()
