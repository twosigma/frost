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

"""Negative controls for the translated vector access stream."""

import importlib
from collections import deque
from copy import copy
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

VERIF = Path(__file__).resolve().parents[1] / "verif"
if str(VERIF) not in sys.path:
    sys.path.insert(0, str(VERIF))

order = importlib.import_module("cocotb_tests.vector.element_order")


@pytest.mark.parametrize("vlen", [128, 256, 512])
def test_all_element_attempts(vlen: int) -> None:
    """Plant a swapped element, omitted field and extra issue in every half."""
    reference = order.ElementOrder(vlen)
    for attempt in range(64):
        word, fields = reference.expected[0]
        cached = attempt >= 32
        width = 2 if attempt & 8 else 1
        assert len(fields) == width * (vlen // 32 - bool(attempt & 2))
        rid = 3 if cached else 0
        first = fields[0]
        offset = first.addr % (32 if cached else 8)
        addr = first.addr - offset if cached else first.addr
        size = (3 << offset if first.store else 0) if cached else 1
        data = first.value << (8 * offset)
        other = fields[width].addr
        for fault in (
            "order",
            "missing",
            "kind",
            "size",
            "overlap",
            "reply",
            "encoding",
            "id",
        ):
            bad = copy(reference)
            bad.expected = deque([(word, fields.copy())])
            with pytest.raises(AssertionError):
                if fault == "missing":
                    bad.complete(word)
                elif fault == "encoding":
                    bad.expected[0][1].clear()
                    bad.complete(word ^ (1 << 25))
                elif fault == "order":
                    bad.issue(
                        rid, other & ~31 if cached else other, first.store, size, data
                    )
                elif fault == "kind":
                    bad.issue(rid, addr, not first.store, size, data)
                elif fault == "id":
                    bad.issue(1, addr, first.store, size, data)
                elif fault == "size":
                    bad.issue(rid, addr, first.store, size ^ 1, data)
                else:
                    bad.issue(rid, addr, first.store, size, data)
                    if fault == "overlap":
                        bad.issue(rid, addr, first.store, size, data)
                    else:
                        bad.reply(rid + 1)
        if not attempt & 16:
            bad = copy(reference)
            bad.expected = deque([(word, deque())])
            with pytest.raises(AssertionError):
                bad.complete(word ^ (1 << 20))
        if cached:
            bad = copy(reference)
            bad.expected = deque([(word, fields.copy())])
            with pytest.raises(
                AssertionError, match="store" if first.store else "load"
            ):
                bad.issue(rid, addr, first.store, size, 0)
                bad.reply(rid, 0)
        else:
            bad = copy(reference)
            bad.expected = deque([(word, fields.copy())])
            bad.issue(0, addr, first.store, size, 0)
            if first.store:
                with pytest.raises(AssertionError, match="missing write"):
                    bad.reply(0)
                with pytest.raises(AssertionError, match="store"):
                    bad.bram_write(addr, 3 << offset, 0)
                with pytest.raises(AssertionError):
                    bad.bram_write(addr, 1 << offset, data)
                with pytest.raises(AssertionError):
                    bad.bram_write(addr + 8, 3 << offset, data)
                bad.bram_write(addr, 3 << offset, data)
                with pytest.raises(AssertionError, match="unexpected write"):
                    bad.bram_write(addr, 3 << offset, data)
            else:
                with pytest.raises(AssertionError, match="load"):
                    bad.reply(0, 0)
        while fields:
            field = fields[0]
            offset = field.addr % (32 if cached else 8)
            addr = field.addr - offset if cached else field.addr
            size = (3 << offset if field.store else 0) if cached else 1
            data = field.value << (8 * offset)
            reference.issue(rid, addr, field.store, size, data)
            if field.store and not cached:
                reference.bram_write(addr, 3 << offset, data)
            reference.reply(rid, data)
        with pytest.raises(AssertionError, match="extra field"):
            reference.issue(rid, addr, first.store, size, data)
        with pytest.raises(AssertionError, match="incomplete"):
            reference.verify()
        reference.complete(word)
    reference.verify()


@pytest.mark.parametrize("vlen", [128, 256, 512])
@pytest.mark.skipif(
    shutil.which("spike") is None or shutil.which("riscv64-linux-gcc") is None,
    reason="needs Spike and riscv64-linux-gcc from the frost image",
)
def test_guest_checks(tmp_path: Path, vlen: int) -> None:
    """Corrupt each guest observation independently on an ISA model."""
    apps = VERIF.parent / "sw" / "apps"
    common = apps / "vec_common"
    # Substitute a Spike driver for the DMA program. Keep the same element
    # cases, trap handler, missing leaf, page offsets and register contents.
    source = (apps / "vec_order_test" / "element_order.c").read_text()
    cases, sep, _ = source.partition("int element_order(")
    assert sep
    plants = {
        "if (vt_trap_count != pass)": """
        if (pass && plant == 17) vt_trap_count++;
        """,
        "unsigned long pc = run(form, base);": """
        if (pass && plant == 18) VT_CSR_WRITE(vstart, 0);
        if (pass && plant == 19) VT_CSR_WRITE(vstart, n);
        """,
        "if (!pass) {": """
        if (!pass) {
            if (plant == 1) vt_trap_count = 0;
            if (plant == 2) vt_trap_cause ^= 2;
            if (plant == 3) vt_trap_epc += 4;
            if (plant == 4) vt_trap_tval ^= 2;
            if (plant == 5) vt_trap_vstart ^= 1;
        } else {
            if (plant == 6) pc += 4;
            if (plant == 7) vt_trap_count++;
            if (plant == 8) VT_CSR_WRITE(vstart, 1);
        }
        """,
        "if (a != reg[0][i]": """
        if (i == (pass ? (masked ? n - 1 : half) : 0)) {
            if (plant == 9  + pass * 4) a ^= 1;
            if (plant == 10 + pass * 4) b ^= 1;
            if (plant == 11 + pass * 4) p[0] ^= 1;
            if (plant == 12 + pass * 4) p[1] ^= 1;
        }
        """,
    }
    for anchor, code in plants.items():
        assert cases.count(anchor) == 1
        cases = cases.replace(anchor, code + anchor)
    driver = """
    int main(void)
    {
        unsigned long root = 0x83430000ul;
        volatile uint64_t *tables = (volatile uint64_t *)root;
        asm volatile("csrw pmpaddr0, %0; csrw pmpcfg0, %1" :: "r"(-1L), "r"(31L));
        tables[0] = ((root + 4096) >> 2) | 1;
        tables[512 + 2] = ((root + 8192) >> 2) | 1;
        vt_trap_install();
        VT_CSR_WRITE(satp, (8ul << 60) | (root >> 12));
        VT_EQ(vt_vlenb(), VEC_MAKE_VLEN / 8, "width");
        for (unsigned path = 0; path < 2; path++)
            for (unsigned form = 0; form < 16; form++)
                for (plant = 0; plant < 20; plant++) {
                    vt_trap_clear();
                    VT_CSR_WRITE(vstart, 0);
                    unsigned long pa = path ? 0x83450000ul : 0x28000ul;
                    int ok = element_case(form, 0x400000ul, pa, tables + 1024);
                    VT_EQ(ok, plant == 0, "element check");
                    if (vt_failures) {
                        vt_hex(path); vt_hex(form); vt_hex(plant);
                        return 1;
                    }
                }
        return vt_finish("element order");
    }
    """
    (tmp_path / "main.c").write_text(
        "static volatile unsigned plant;\n" + cases + driver
    )
    subprocess.run(
        [
            "make",
            "-s",
            "-f",
            str(common / "spike" / "Makefile.spike"),
            f"COMMON={common}",
            f"VLEN={vlen}",
        ],
        cwd=tmp_path,
        check=True,
        timeout=60,
    )
    run = subprocess.run(
        [
            "spike",
            f"--isa=rv64gcv_zba_zbb_zvl{vlen}b",
            "-m0x10000:0x30000,0x80000000:0x4000000",
            f"build/sw_vlen{vlen}.elf",
        ],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    output = run.stdout + run.stderr
    assert run.returncode == 0 and "641 checks, 0 failures" in output, output
