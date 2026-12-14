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

"""Stage benchmark drivers without modifying the pinned riscv-tests checkout.

Keep the upstream kernels, timing boundaries and array comparisons. Replace
the diagnostic block in Dhrystone while its locals are live, and replace the
target-side dot products in mm with bounds computed here at build time.
Splits require unique landmarks so missing or ambiguous matches stop the build.
"""

from pathlib import Path
import struct
import sys


def replace_once(source: str, old: str, new: str) -> str:
    """Require an unambiguous match in the pinned source."""
    if source.count(old) != 1:
        raise ValueError(f"expected exactly one {old!r} in benchmark source")
    return source.replace(old, new)


def array_driver(path: Path, source: str) -> str:
    """Isolate the warmup, including the radix sort's second working array."""
    name = path.parent.name
    prefix, rest = source.split("#if PREALLOCATE")
    warmup, timed = rest.split("#endif")
    if name in ("qsort", "rsort"):
        # Only the measured sort may modify input_data. Qualify the golden
        # array in this translation unit without editing the dataset on disk.
        data = (path.parent / "dataset1.h").read_text()
        data = replace_once(data, "type verify_data[", "const type verify_data[")
        prefix = replace_once(prefix, '#include "dataset1.h"', data)
        scratch = "  type warm_scratch[DATA_SIZE];\n" if name == "rsort" else ""
        arg = ", warm_scratch" if name == "rsort" else ""
        setup = f"""
  type warmup[DATA_SIZE];
{scratch}  memcpy(warmup, input_data, sizeof warmup);
  sort(DATA_SIZE, warmup{arg});
"""
        poison = ""
    else:
        if name == "spmv":
            dest, count, bad = "y", "R", "-1.0"  # Nonnegative integer dot products.
        else:
            dest, count, bad = "results_data", "DATA_SIZE", "~verify_data[i]"
        setup = f"\n  __typeof__({dest}) warmup;" + replace_once(warmup, dest, "warmup")
        # Force the initial stores to survive even when GCC can see that the
        # kernel normally overwrites every element (in particular vvadd).
        poison = f"""
  for (int i = 0; i < {count}; ++i)
    {dest}[i] = {bad};
  asm volatile ("" : : "m" ({dest}) : "memory");
"""
    if name == "multiply":
        # The scalar loop must retire at least one store per product. Check
        # the delta after timing, independently of the product comparisons.
        timed = replace_once(
            timed,
            "setStats(1);",
            "setStats(1);\n  uintptr_t start = read_csr(minstret);",
        )
        timed = replace_once(
            timed,
            "setStats(0);",
            """uintptr_t retired = read_csr(minstret) - start;
  setStats(0);
  if (retired < DATA_SIZE)
    return 1;""",
        )
    # Give GCC an observable use of the scratch results before timing.
    return f"""{prefix}#if PREALLOCATE{setup}  asm volatile ("" : : "m" (warmup) : "memory");
#endif
{poison}{timed}"""


def mm_bounds() -> str:
    """Precompute the upstream relative tolerance using exact integer dots."""
    m, n, p, repeats = 24, 25, 24, 8
    state = 0xDEADBEEF

    def operand() -> int:
        nonlocal state
        bit = (state ^ (state >> 1)) & 1
        state = (state >> 1) | (bit << 62)
        # The uint64_t to binary64 conversion rounds to an integral value.
        return int(float(state))

    def bits(value: float) -> str:
        return "0x" + struct.pack(">d", value).hex()

    a = [[operand() for _ in range(p)] for _ in range(m)]
    b = [[operand() for _ in range(n)] for _ in range(p)]
    rows = []
    for row in a:
        for col in zip(*b, strict=True):
            total = repeats * sum(x * y for x, y in zip(row, col, strict=True))
            # Retain the 1e-6 tolerance, rounding only the final bounds.
            low = bits(total * 999_999 / 1_000_000)
            high = bits(total * 1_000_001 / 1_000_000)
            rows.append(f"    {{{low}, {high}}},")
    return "\n".join(rows)


def adapt(path: Path) -> str:
    """Return a checked driver without changing any upstream file."""
    source = path.read_text()
    name = path.parent.name
    if name == "dhrystone":
        prefix, report = source.split('  debug_printf("Final values of the variables')
        _, suffix = report.split("  Microseconds =")
        check = Path(__file__).with_name("dhrystone.inc").read_text()
        return prefix + check + "\n  Microseconds =" + suffix
    if name == "mm":
        prefix, report = source.split("#if 1")
        _, suffix = report.split("#endif")
        check = Path(__file__).with_name("mm.inc").read_text()
        return prefix + replace_once(check, "/* bounds */", mm_bounds()) + suffix
    return array_driver(path, source)


if __name__ == "__main__":
    Path(sys.argv[2]).write_text(adapt(Path(sys.argv[1])))
