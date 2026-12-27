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
