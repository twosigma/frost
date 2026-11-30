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

"""Fast checks for the directed TestRIG gap traces."""

import importlib
import shutil
import socket
import subprocess
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TRACES_DIR = REPO_ROOT / "verif" / "testrig" / "traces"
README_PATH = REPO_ROOT / "verif" / "testrig" / "README.md"

testrig = importlib.import_module("test_testrig")
svinval = testrig.svinval

GAP_TRACES = (
    "pte_store_load.S",
    "va_alias_store_load.S",
    "svpbmt_nc_io_order.S",
    "cbo_pending_stores.S",
)


def _trace_words(name: str) -> list[int]:
    lines = (TRACES_DIR / name).read_text(encoding="utf-8").splitlines()
    return [int(line.split()[1], 16) for line in lines if line.startswith(".4byte")]


@pytest.mark.parametrize("name", GAP_TRACES)
def test_gap_traces_registered_and_noshrink(name: str) -> None:
    """Every directed gap trace is registered in README.md and protected by .noshrink."""
    path = TRACES_DIR / name
    assert path.is_file(), f"missing trace {path}"
    text = path.read_text(encoding="utf-8")
    assert f"traces/{name}" in README_PATH.read_text(encoding="utf-8")

    protected = False
    words = 0
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == ".noshrink":
            protected = True
        elif stripped == ".shrink":
            protected = False
        elif stripped.startswith(".4byte"):
            assert protected, (name, line)
            words += 1
    assert words > 100
    assert protected


def test_pte_store_load_covers_ordered_and_unordered_cases() -> None:
    """pte_store_load.S covers SFENCE.VMA, full Svinval, and unordered loads."""
    words = _trace_words("pte_store_load.S")
    sfence_forms: set[tuple[bool, bool]] = set()
    sinval_forms: set[tuple[bool, bool]] = set()
    unordered_x0_loads = 0
    for word in words:
        if word & 0xFE007FFF == 0x12000073:
            rs1, rs2 = (word >> 15) & 31, (word >> 20) & 31
            sfence_forms.add((rs1 == 0, rs2 == 0))
        elif word & 0xFE007FFF == 0x16000073:
            rs1, rs2 = (word >> 15) & 31, (word >> 20) & 31
            sinval_forms.add((rs1 == 0, rs2 == 0))
        # ld x0, 0(rs1): opcode 0x03, funct3 3, rd 0, imm 0.
        elif word & 0xFFF07FFF == 0x00003003:
            unordered_x0_loads += 1

    assert svinval.SFENCE_W_INVAL in words
    assert svinval.SFENCE_INVAL_IR in words
    assert sfence_forms == {(False, False), (False, True), (True, False), (True, True)}
    assert sinval_forms == {(False, False), (False, True), (True, False), (True, True)}
    assert unordered_x0_loads >= 4


def test_cbo_pending_stores_covers_all_four_cbo_ops() -> None:
    """cbo_pending_stores.S covers all four CBO ops and S/U CBIE=01, 11, 00."""
    words = _trace_words("cbo_pending_stores.S")
    cbo_funct12 = {
        (word >> 20) & 0xFFF for word in words if (word & 0x00007FFF) == 0x0000200F
    }
    assert {0x000, 0x001, 0x002, 0x004}.issubset(cbo_funct12)

    # Track menvcfg/senvcfg CBIE fields and privilege transitions from the
    # encoded words so S-mode and U-mode CBIE=01/11 coverage cannot drift.
    regs = [0] * 32
    priv = 3
    mpp = 3
    menvcfg = 0
    senvcfg = 0
    inval_modes: set[tuple[int, int, int]] = set()
    for word in words:
        opcode = word & 0x7F
        rd = (word >> 7) & 31
        funct3 = (word >> 12) & 7
        rs1 = (word >> 15) & 31
        rs2 = (word >> 20) & 31
        imm_i = (word >> 20) - (4096 if word & 0x80000000 else 0)
        if opcode == 0x37 and rd:
            regs[rd] = (word & 0xFFFFF000) | (-1 << 32 if word & 0x80000000 else 0)
            regs[rd] &= (1 << 64) - 1
        elif opcode == 0x13 and rd:
            if funct3 == 0:
                regs[rd] = (regs[rs1] + imm_i) & ((1 << 64) - 1)
            elif funct3 == 1:
                regs[rd] = (regs[rs1] << (imm_i & 63)) & ((1 << 64) - 1)
            elif funct3 == 5:
                regs[rd] = regs[rs1] >> (imm_i & 63)
        elif opcode == 0x1B and funct3 == 0 and rd:  # addiw
            val32 = (regs[rs1] + imm_i) & 0xFFFFFFFF
            regs[rd] = (val32 | (-1 << 32 if val32 & 0x80000000 else 0)) & (
                (1 << 64) - 1
            )
        elif opcode == 0x33 and funct3 == 6 and (word >> 25) == 0 and rd:
            regs[rd] = regs[rs1] | regs[rs2]
        elif word == 0x30200073:  # mret
            priv = mpp
        elif word == 0x00000073:  # ecall -> M
            priv = 3
        elif opcode == 0x73 and funct3 in (1, 2, 3):
            csr = (word >> 20) & 0xFFF
            if csr == 0x30A and funct3 == 1:
                menvcfg = regs[rs1]
            elif csr == 0x10A and funct3 == 1:
                senvcfg = regs[rs1]
            elif csr == 0x300 and funct3 == 3 and (regs[rs1] & 0x1800) == 0x1800:
                mpp = 0
            elif csr == 0x300 and funct3 == 2 and (regs[rs1] & 0x1800) == 0x0800:
                mpp = 1
        elif (word & 0x00007FFF) == 0x0000200F:
            funct12 = (word >> 20) & 0xFFF
            if funct12 == 0x000:  # cbo.inval
                m_cbie = (menvcfg >> 4) & 3
                s_cbie = (senvcfg >> 4) & 3
                inval_modes.add((priv, m_cbie, s_cbie))
                if (priv == 1 and m_cbie == 0) or (
                    priv == 0 and (m_cbie == 0 or s_cbie == 0)
                ):
                    priv = 3
            elif funct12 == 0x004:  # cbo.zero faults back to M in this trace
                priv = 3

    # M-mode invalidate, S-mode CBIE=01 / CBIE=11 / CBIE=00, and U-mode CBIE=01 / CBIE=11.
    assert any(p == 3 for p, _, _ in inval_modes)
    assert any(p == 1 and m == 1 for p, m, _ in inval_modes)
    assert any(p == 1 and m == 3 for p, m, _ in inval_modes)
    assert any(p == 1 and m == 0 for p, m, _ in inval_modes)
    assert any(p == 0 and m == 3 and s == 1 for p, m, s in inval_modes)
    assert any(p == 0 and m == 3 and s == 3 for p, m, s in inval_modes)


def test_svpbmt_and_va_alias_traces_exercise_target_ops() -> None:
    """svpbmt_nc_io_order.S and va_alias_store_load.S cover fences, CMOs, and aliases."""
    svpbmt_words = _trace_words("svpbmt_nc_io_order.S")
    # fence iorw, iorw (0x0ff0000f) and cbo.flush / cbo.clean.
    assert 0x0FF0000F in svpbmt_words
    cbo_ops = {
        (word >> 20) & 0xFFF
        for word in svpbmt_words
        if (word & 0x00007FFF) == 0x0000200F
    }
    assert {0x001, 0x002}.issubset(cbo_ops)

    alias_words = _trace_words("va_alias_store_load.S")
    # Stores and loads using multiple distinct base registers (VA1, VA2, VA_NEG, etc.).
    store_bases = {(word >> 15) & 31 for word in alias_words if (word & 0x7F) == 0x23}
    load_bases = {(word >> 15) & 31 for word in alias_words if (word & 0x7F) == 0x03}
    assert len(store_bases & load_bases) >= 6


@pytest.mark.parametrize(
    ("case", "expect_pass"),
    (
        ("legal_stale_old_translation", True),
        ("unordered_common_sentinel_corrupt", False),
        ("unordered_unexpected_trap", False),
        ("ordered_stale_after_fence", False),
    ),
)
def test_unordered_pte_load_engine_control(
    tmp_path: Path, case: str, expect_pass: bool
) -> None:
    """QCVEngine accepts legal stale translation on ld x0 while rejecting faults/post-fence staleness."""
    engine = shutil.which("QCVEngine")
    if engine is None:
        pytest.skip("QCVEngine is provided by the frost image")
    wire = testrig.rvfi_dii
    # sd x8, 24(x5) -> ld x0, 0(x10) -> ld x21, 8(x10) -> sfence.vma x10, x0 -> ld x22, 0(x10)
    words = [0x0082BC23, 0x00053003, 0x00853A83, svinval.sfence_vma(10, 0), 0x00053B03]
    trace = tmp_path / "unordered.S"
    trace.write_text(".noshrink\n" + "".join(f".4byte {w:#010x}\n" for w in words))

    errors: list[Exception] = []
    listeners = [socket.create_server(("127.0.0.1", 0)) for _ in range(2)]

    def serve(side: int) -> None:
        try:
            listeners[side].settimeout(10)
            with listeners[side].accept()[0] as peer:
                peer.settimeout(10)
                reader = wire.PacketReader(peer)
                records: list[bytes] = []
                while True:
                    try:
                        packet = wire.DiiPacket.decode(reader.read(8))
                    except EOFError:
                        break
                    if packet.is_version_query:
                        peer.sendall(wire.version_query_response())
                    elif packet.cmd == wire.CMD_SET_VERSION:
                        assert packet.insn == 2
                        peer.sendall(wire.version_ack(2))
                    elif packet.cmd == wire.CMD_END_OF_TRACE:
                        peer.sendall(
                            b"".join(records) + wire.RvfiRecord.halt_token().encode_v2()
                        )
                        records = []
                    else:
                        idx = len(records)
                        pc = 0x100 + 4 * idx
                        rec = wire.RvfiRecord(
                            order=idx,
                            insn=packet.insn,
                            mode=wire.MODE_SUPERVISOR,
                            pc_rdata=pc,
                            pc_wdata=pc + 4,
                        )
                        if idx == 0:
                            rec.mem_addr = 0x80012018
                            rec.mem_wmask = 0xFF
                            rec.mem_wdata = 0x200010C7
                        elif idx == 1:
                            # Side 0 reads new page (0xAAAA), side 1 legally reads old page (0x1111);
                            # rd is x0 so rd_addr/rd_wdata stay 0 unless side 1 erroneously traps.
                            if side == 1 and case == "unordered_unexpected_trap":
                                rec.trap, rec.pc_wdata = 1, 0x200
                            elif side == 0:
                                rec.mem_addr, rec.mem_rmask, rec.mem_rdata = (
                                    0x80004000,
                                    0xFF,
                                    0xAAAA,
                                )
                        elif idx == 2:
                            rec.rd_addr = 21
                            rec.rd_wdata = (
                                0xBAD0
                                if (
                                    side == 1
                                    and case == "unordered_common_sentinel_corrupt"
                                )
                                else 0x5555
                            )
                        elif idx == 4:
                            rec.rd_addr = 22
                            rec.rd_wdata = (
                                0x1111
                                if (side == 1 and case == "ordered_stale_after_fence")
                                else 0xAAAA
                            )
                        records.append(rec.encode_v2())
        except Exception as error:
            errors.append(error)

    workers = [
        threading.Thread(target=serve, args=(side,), daemon=True) for side in (0, 1)
    ]
    monitors = [
        testrig.TraceMonitor(name, listener.getsockname()[1], 10)
        for name, listener in zip(("Sail", "FROST"), listeners, strict=True)
    ]
    for worker in workers:
        worker.start()
    try:
        result = subprocess.run(
            [
                engine,
                "-a",
                str(monitors[0].port),
                "-b",
                str(monitors[1].port),
                "-t",
                str(trace),
                "-S",
                "-v",
                "1",
                "-s",
                str(tmp_path),
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    finally:
        for monitor in monitors:
            monitor.close()
        for listener, worker in zip(listeners, workers, strict=True):
            listener.close()
            worker.join(timeout=10)
    assert not errors
    assert all(not monitor.errors for monitor in monitors)
    assert (result.returncode == 0) == expect_pass, result.stdout + result.stderr
