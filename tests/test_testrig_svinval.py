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

"""Svinval generator ordering and strict comparison controls."""

import importlib
import shutil
import socket
import subprocess
import threading
from pathlib import Path

import pytest

testrig = importlib.import_module("test_testrig")
svinval = testrig.svinval


def test_remaps_order_both_shared_root_asids(tmp_path: Path) -> None:
    """A shared leaf update must invalidate both ASIDs before either is reused."""
    paths = svinval.write_tests(tmp_path, count=34, seed=1885204601, length=200)
    forms = set()
    remaps = 0
    for path in paths:
        words = [
            int(line.split()[1], 16)
            for line in path.read_text().splitlines()
            if line.startswith(".4byte")
        ]
        # The initial table construction is ordered by SFENCE.VMA x0,x0.
        start = words.index(svinval.SFENCE_VMA_ALL) + 1
        for index in range(start, len(words)):
            word = words[index]
            # sd any source, 24(x11): the shared l0[3] PTE.
            if word & ~(31 << 20) != 0x0005BC23:
                continue
            remaps += 1
            assert words[index + 1] == svinval.SFENCE_W_INVAL
            invalidated: set[int] = set()
            for fence in words[index + 2 :]:
                if fence == svinval.SFENCE_INVAL_IR:
                    break
                assert fence & 0xFE007FFF == 0x16000073
                rs1, rs2 = (fence >> 15) & 31, (fence >> 20) & 31
                forms.add((rs1 == 0, rs2 == 0))
                # Fixed x10 names the remapped VA; x14/x15 contain ASIDs 1/2.
                if rs1 in (0, 10):
                    invalidated.update({0: (1, 2), 14: (1,), 15: (2,)}.get(rs2, ()))
            else:
                raise AssertionError("missing SFENCE.INVAL.IR")
            assert invalidated == {1, 2}, (path.name, index, invalidated)
    assert remaps > 20
    assert forms == {(False, False), (False, True), (True, False), (True, True)}


def test_svinval_shrinking_preserves_state_and_fences(tmp_path: Path) -> None:
    """Shrinking cannot detach a PTE store or access from its ordering context."""
    for path in svinval.write_tests(tmp_path, count=2, seed=1885204601, length=200):
        protected = False
        instructions = 0
        for line in path.read_text().splitlines():
            if line == ".noshrink":
                protected = True
            elif line == ".shrink":
                protected = False
            elif line.startswith(".4byte"):
                assert protected, (path.name, line)
                instructions += 1
        assert instructions > 200
        assert protected


@pytest.mark.parametrize("split", (False, True), ids=("sfence-vma", "svinval"))
@pytest.mark.parametrize("fault", (False, True), ids=("remap", "invalidate"))
@pytest.mark.parametrize("stale", (False, True), ids=("agree", "stale"))
def test_ordered_access_comparison(
    tmp_path: Path, split: bool, fault: bool, stale: bool
) -> None:
    """The real engine must reject stale data/trap replies after either fence form."""
    engine = shutil.which("QCVEngine")
    if engine is None:
        pytest.skip("QCVEngine is provided by the frost image")
    wire = testrig.rvfi_dii
    words = [0x01B5BC23]
    words += (
        [svinval.SFENCE_W_INVAL, svinval.sinval_vma(10, 14), svinval.SFENCE_INVAL_IR]
        if split
        else [svinval.sfence_vma(10, 14)]
    )
    words.append(0x00053A83)
    trace = tmp_path / "ordered.S"
    trace.write_text(".noshrink\n" + "".join(f".4byte {w:#010x}\n" for w in words))
    errors: list[Exception] = []
    seen: list[list[int]] = [[], []]
    listeners = [socket.create_server(("127.0.0.1", 0)) for _ in range(2)]

    def serve(side: int) -> None:
        try:
            listeners[side].settimeout(testrig.DII_TEST_TIMEOUT_S)
            with listeners[side].accept()[0] as peer:
                peer.settimeout(testrig.DII_TEST_TIMEOUT_S)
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
                        assert packet.cmd == wire.CMD_INSTRUCTION
                        seen[side].append(packet.insn)
                        pc = 0x100 + 4 * len(records)
                        record = wire.RvfiRecord(
                            order=len(records),
                            insn=packet.insn,
                            mode=wire.MODE_SUPERVISOR,
                            pc_rdata=pc,
                            pc_wdata=pc + 4,
                        )
                        if packet.insn == words[0]:
                            record.mem_addr = 0x80012018
                            record.mem_wmask = 0xFF
                            record.mem_wdata = 0 if fault else 0x200010C7
                        elif packet.insn == words[-1]:
                            if fault and not (side == 1 and stale):
                                record.trap, record.pc_wdata = 1, 0x200
                            else:
                                record.rd_addr = 21
                                record.rd_wdata = 0x11 if side == 1 and stale else 0x22
                        records.append(record.encode_v2())
        except Exception as error:
            errors.append(error)

    workers = [
        threading.Thread(target=serve, args=(side,), daemon=True) for side in (0, 1)
    ]
    monitors = [
        testrig.TraceMonitor(
            name, listener.getsockname()[1], testrig.DII_TEST_TIMEOUT_S
        )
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
            timeout=testrig.DII_TEST_TIMEOUT_S,
            check=False,
        )
    finally:
        for monitor in monitors:
            monitor.close()
        for listener, worker in zip(listeners, workers, strict=True):
            listener.close()
            worker.join(timeout=testrig.DII_TEST_TIMEOUT_S)
            assert not worker.is_alive()
    assert not errors
    assert all(not monitor.errors for monitor in monitors)
    assert all(stream[: len(words)] == words for stream in seen)
    assert all(monitor.traces[0].received >= len(words) for monitor in monitors)
    assert (result.returncode == 0) == (not stale), result.stdout + result.stderr
    assert ("mismatch in field" in result.stdout) == stale
