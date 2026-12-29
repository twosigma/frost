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

"""Exercise the UART line editor with the full byte range."""

from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which("gcc"), reason="needs a host C compiler")
@pytest.mark.parametrize("mode", ["-fsigned-char", "-funsigned-char"])
def test_uart_line_bytes(tmp_path: Path, mode: str) -> None:
    """Compare consumed and echoed bytes under either plain char convention."""
    lib = Path(__file__).resolve().parents[1] / "sw/lib"
    source = tmp_path / "uart_line.c"
    source.write_text(r"""
#include <assert.h>
#include <stdint.h>
#include <string.h>

/* Only the register accesses are replaced. An unexpected read fails. */
static uint8_t input[8], echo[16];
static unsigned consumed, sent, available;
#define MMIO_H
#define UART_RX_STATUS (assert(consumed < available), 1u)
#define UART_RX_DATA input[consumed++]
#define UART_TX_STATUS 1u
#define UART_TX echo[sent++]
#include "uart.c"

int main(void)
{
    char buf[4];
    for (unsigned byte = 0; byte <= 255; ++byte) {
        input[0] = byte;
        input[1] = '\r';
        available = 2;
        sent = consumed = 0;
        memset(buf, '!', sizeof(buf));
        unsigned data = byte >= 32 && byte != 127;
        assert(uart_getline(buf, sizeof(buf)) == data);
        assert(consumed == ((byte == '\r' || byte == '\n') ? 1u : 2u));
        assert(buf[data] == 0 && buf[data + 1] == '!');
        if (data)
            assert((unsigned char)buf[0] == byte && echo[0] == byte);
        assert(sent == data + 2 && echo[data] == '\r' && echo[data + 1] == '\n');
    }

    sent = consumed = 0;
    memcpy(input, "a\177b\bxy\n", 7);
    available = 7;
    assert(!uart_getline(NULL, 0));
    assert(!uart_getline(buf, 1) && !buf[0] && !consumed && !sent);
    assert(uart_getline(buf, 3) == 2 && !strcmp(buf, "xy"));
    assert(consumed == 6 && sent == 10);
    assert(!memcmp(echo, "a\b \bb\b \bxy", sent));
    assert(!uart_getline(buf, sizeof(buf)) && !buf[0] && consumed == 7);
    assert(sent == 12 && echo[10] == '\r' && echo[11] == '\n');
    return 0;
}
""")
    exe = tmp_path / "uart_line"
    subprocess.run(
        [
            "gcc",
            "-O2",
            mode,
            "-Wall",
            "-Wextra",
            "-Werror",
            "-I",
            lib / "src",
            "-idirafter",
            lib / "include",
            source,
            "-o",
            exe,
        ],
        check=True,
        timeout=15,
    )
    subprocess.run([exe], cwd=tmp_path, check=True, timeout=5)


@pytest.mark.skipif(not shutil.which("gcc"), reason="needs a host C compiler")
def test_uart_printf_float_truncates(tmp_path: Path) -> None:
    """Truncate binary64 fractions with each host `fenv` rounding mode."""
    from fractions import Fraction
    import struct

    lib = Path(__file__).resolve().parents[1] / "sw/lib"
    source = tmp_path / "uart_float.c"
    source.write_text(r"""
#include <fenv.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
static char out[256];
static int pos;
#define MMIO_H
#define UART_RX_STATUS 0u
#define UART_RX_DATA 0u
#define UART_TX_STATUS 1u
#define UART_TX (*(volatile uint8_t *) (out + (pos < 255 ? pos++ : 255)))
#define UART_PRINTF_ENABLE_FLOAT 1
#include "uart.c"
int main(int argc, char **argv) {
    int rms[] = {FE_TONEAREST, FE_TOWARDZERO, FE_DOWNWARD, FE_UPWARD};
    for (int i = 1; i < argc; ++i) {
        uint64_t bits = strtoull(argv[i], NULL, 16);
        double val;
        __builtin_memcpy(&val, &bits, sizeof(val));
        for (int p = 0; p <= 9; ++p) {
            for (int r = 0; r < 4; ++r) {
                fesetround(rms[r]);
                pos = 0;
                out[0] = 0;
                char fmt[16];
                snprintf(fmt, sizeof(fmt), "%%.%df", p);
                uart_printf(fmt, val);
                out[pos] = 0;
                printf("%016llx %d %d %s\n", (unsigned long long) bits, p, r, out);
            }
        }
    }
    return 0;
}
""")
    exe = tmp_path / "uart_float"
    subprocess.run(
        [
            "gcc",
            "-O2",
            "-frounding-math",
            "-I",
            lib / "src",
            "-idirafter",
            lib / "include",
            source,
            "-lm",
            "-o",
            exe,
        ],
        check=True,
        timeout=15,
    )
    values = [
        0.0,
        -0.0,
        float.fromhex("0x1.3333333333333p-2"),
        float.fromhex("0x1.fffffffffffffp-1"),
        -float.fromhex("0x1.fffffffffffffp-1"),
        2.0**-1074,
        2.0**-1022,
        2.0**-53,
        2.0**-30,
        2.0**-29,
        1.5,
        4503599627370495.5,
        18446744073709549568.0,
    ]
    args = [f"{struct.unpack('<Q', struct.pack('<d', v))[0]:016x}" for v in values]
    lines = subprocess.check_output([exe, *args], text=True, timeout=10).splitlines()
    for line in lines:
        hx, prec_s, _, got = line.split()
        prec = int(prec_s)
        val = struct.unpack("<d", struct.pack("<Q", int(hx, 16)))[0]
        frac = Fraction(abs(val))
        whole = int(frac)
        rem = frac - whole
        want = ("-" if val < 0.0 else "") + str(whole)
        if prec > 0:
            want += "." + f"{int(rem * (10**prec)):0{prec}d}"
        assert got == want, (hx, prec, got, want)


@pytest.mark.skipif(not shutil.which("gcc"), reason="needs a host C compiler")
def test_uart_printf_string_width_bounded(tmp_path: Path) -> None:
    """Stop counting %s once the requested field width is satisfied."""
    lib = Path(__file__).resolve().parents[1] / "sw/lib"
    wrapped = tmp_path / "uart_wrapped.c"
    text = (lib / "src/uart.c").read_text()
    wrapped.write_text(
        text.replace("void uart_puts(", "static void unused_uart_puts(", 1)
    )
    source = tmp_path / "uart_str.c"
    source.write_text(r"""
#include <assert.h>
#include <stdint.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
static char out[64];
static int pos;
static int skip_puts;
#define MMIO_H
#define UART_RX_STATUS 0u
#define UART_RX_DATA 0u
#define UART_TX_STATUS 1u
#define UART_TX (*(volatile uint8_t *) (out + (pos < 63 ? pos++ : 63)))
void uart_puts(const char *s) {
    if (skip_puts)
        return;
    while (*s)
        out[pos++] = *s++;
}
#include "uart_wrapped.c"
int main(void) {
    const char *cases[][2] = {
        {"", "    "},
        {"ab", "  ab"},
        {"abcd", "abcd"},
        {"abcdef", "abcdef"},
    };
    for (int i = 0; i < 4; ++i) {
        pos = 0;
        skip_puts = 0;
        uart_printf("%4s", cases[i][0]);
        out[pos] = 0;
        assert(!strcmp(out, cases[i][1]));
    }
    long page = sysconf(_SC_PAGESIZE);
    char *mem = mmap(NULL, (size_t) (2 * page), PROT_READ | PROT_WRITE,
                     MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    assert(mem != MAP_FAILED);
    assert(mprotect(mem + page, (size_t) page, PROT_NONE) == 0);
    mem[page - 1] = 'x';
    pos = 0;
    skip_puts = 1;
    uart_printf("%1s", mem + page - 1);
    assert(pos == 0);
    munmap(mem, (size_t) (2 * page));
    return 0;
}
""")
    exe = tmp_path / "uart_str"
    subprocess.run(
        [
            "gcc",
            "-O2",
            "-I",
            tmp_path,
            "-I",
            lib / "src",
            "-idirafter",
            lib / "include",
            source,
            "-o",
            exe,
        ],
        check=True,
        timeout=15,
    )
    subprocess.run([exe], check=True, timeout=5)
