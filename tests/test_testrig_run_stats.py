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

"""Socket-only tests of transparent TestRIG comparison accounting."""

import importlib
import json
import socket
import threading
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pytest

testrig = importlib.import_module("test_testrig")
wire = testrig.rvfi_dii
stats = importlib.import_module("testrig.run_stats")


@pytest.mark.parametrize(
    ("insn", "trap", "has_memory", "cleared"),
    (
        (0x0204_6427, 0, True, True),  # vse32.v
        (0x0204_6427, 1, True, False),
        (0x0204_6427, 0, False, False),
        (0x2D04_5427, 0, True, True),  # vsoxseg2ei16.v, masked
        (0x2D04_5427, 1, True, False),
        (0x0204_6407, 0, True, False),  # vle32.v
        (0x00A4_6423, 0, True, False),  # sw
        (0x00A4_3427, 0, True, False),  # fsd
    ),
)
def test_vector_store_reply_fields(
    insn: int, trap: int, has_memory: bool, cleared: bool
) -> None:
    """Clear only the mem-data payload of a retired vector store."""
    record = wire.RvfiRecord(
        order=19,
        insn=insn,
        trap=trap,
        pc_rdata=0x8000004C,
        pc_wdata=0x80000050,
        rs1_rdata=0x80010000,
        mem_addr=0x80010004 if has_memory else 0,
        mem_wmask=0xF if has_memory else 0,
        mem_wdata=5 if has_memory else 0,
    )
    raw = record.encode_v2()
    reply = stats.clear_vector_store_fields(raw)
    if cleared:
        expected = replace(record, mem_addr=0, mem_wmask=0, mem_wdata=0)
        mem_data_start = wire.V2_HEADER_BYTES + wire.V2_INT_DATA_BYTES + 8
        assert reply[:mem_data_start] == raw[:mem_data_start]
        assert len(reply) == len(raw)
        assert wire.decode_v2(BytesIO(reply)) == expected
    else:
        assert reply == raw


@pytest.mark.parametrize("version", (1, 2))
@pytest.mark.parametrize("valid", (False, True))
@pytest.mark.parametrize("requested,received", ((0, 0), (2, 0), (2, 1), (2, 2), (2, 3)))
def test_wire_counts(
    version: int,
    valid: bool,
    requested: int,
    received: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-halt replies count with either valid byte; all bytes are preserved."""
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(testrig.DII_TEST_TIMEOUT_S)
    requests: list[bytes] = []
    errors: list[Exception] = []
    records = [
        wire.RvfiRecord(insn=0x3023, order=i, mem_addr=0x80000000, mem_wmask=0xFF)
        for i in range(received)
    ]
    records.append(wire.RvfiRecord.halt_token())
    encode = wire.RvfiRecord.encode_v1 if version == 1 else wire.RvfiRecord.encode_v2
    packets = [encode(r) for r in records]
    if version == 2 and not valid:
        packets = [raw[:37] + b"\x00" + raw[38:] for raw in packets]
    response = b"".join(packets)

    def serve() -> None:
        try:
            with listener.accept()[0] as peer:
                peer.settimeout(testrig.DII_TEST_TIMEOUT_S)
                reader = wire.PacketReader(peer)
                requests.append(reader.read(8))
                peer.sendall(wire.version_query_response())
                requests.append(reader.read(8))
                peer.sendall(wire.version_ack(version))
                for _ in range(requested + 1):
                    requests.append(reader.read(8))
                # Split headers and extension blocks across arbitrary TCP reads.
                for offset in range(0, len(response), 17):
                    peer.sendall(response[offset : offset + 17])
                assert peer.recv(1) == b""
        except Exception as error:
            errors.append(error)

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    coverage_path = tmp_path / "execution_coverage.json"
    if version == 2:
        monkeypatch.setenv("FROST_TESTRIG_COVERAGE_FILE", str(coverage_path))
    else:
        monkeypatch.delenv("FROST_TESTRIG_COVERAGE_FILE", raising=False)
    monitor = stats.TraceMonitor(
        "FROST", listener.getsockname()[1], testrig.DII_TEST_TIMEOUT_S
    )
    sent = [
        wire.DiiPacket(wire.VERSION_QUERY_WORD, 0, wire.CMD_END_OF_TRACE).encode(),
        wire.DiiPacket(version, 0, wire.CMD_SET_VERSION).encode(),
        *[wire.DiiPacket(0x13, 0, wire.CMD_INSTRUCTION).encode()] * requested,
        wire.DiiPacket(0, 0, wire.CMD_END_OF_TRACE).encode(),
    ]
    try:
        with socket.create_connection(
            ("127.0.0.1", monitor.port), timeout=testrig.DII_TEST_TIMEOUT_S
        ) as engine:
            reader = wire.PacketReader(engine)
            engine.sendall(sent[0])
            assert reader.read(88) == wire.version_query_response()
            engine.sendall(sent[1])
            assert reader.read(16) == wire.version_ack(version)
            engine.sendall(b"".join(sent[2:]))
            assert reader.read(len(response)) == response
        worker.join(timeout=testrig.DII_TEST_TIMEOUT_S)
        assert not worker.is_alive()
    finally:
        monitor.close()
        listener.close()
        worker.join(timeout=testrig.DII_TEST_TIMEOUT_S)
    assert not errors
    assert not monitor.errors
    assert monitor.traces == [stats.TraceCounts(requested, received)]
    assert requests == sent
    if version == 2:
        coverage = json.loads(coverage_path.read_text())
        assert coverage["completed_traces"] == 1
        assert coverage["execution_replies"] == received
        assert coverage["instruction_bytes"] == ({"4": received} if received else {})
    else:
        assert not coverage_path.exists()


def test_execution_coverage_configuration_and_traps(tmp_path: Path) -> None:
    """Check observed policy and cause bins and reset the configuration per trace."""
    coverage_path = tmp_path / "execution_coverage.json"
    coverage = stats.ExecutionCoverage(coverage_path)
    entries = (
        wire.RvfiRecord(insn=0x00F570D7),  # vsetvli x1, a0, e16,mf2,tu,mu
        wire.RvfiRecord(insn=0x008C0657),  # masked vadd.vv v12, v8, v24
        wire.RvfiRecord(insn=0x0204_5427),  # vse16.v v8, (s0)
        wire.RvfiRecord(insn=0x0000, trap=1),
        wire.RvfiRecord(insn=0x34202573, rd_addr=10, rd_wdata=2),  # mcause
        wire.RvfiRecord(insn=0x0204_5407, trap=1),  # faulting vle16.v
        wire.RvfiRecord(insn=0x13, intr=1),  # raw interrupt marker
        wire.RvfiRecord(insn=0x34202573, rd_addr=10, rd_wdata=5),  # late cause
        wire.RvfiRecord(insn=0x800570D7),  # vsetvl: unknown source2 value
        wire.RvfiRecord(insn=0xC2102573, rd_addr=10, rd_wdata=0xD9),  # vtype
        wire.RvfiRecord(insn=0x028C0657),  # unmasked vadd.vv
        wire.RvfiRecord(insn=0x4A869C57),  # vfwcvtbf16.f.f.v
        wire.RvfiRecord(insn=0x4A8E9C57),  # vfncvtbf16.f.f.w
    )
    for entry in entries:
        coverage.reply(entry)
    coverage.start_trace()
    coverage.reply(wire.RvfiRecord(insn=0x028C0657))
    coverage.write()
    summary = json.loads(coverage_path.read_text())
    assert summary["trap_replies"] == 2
    assert summary["trap_causes"] == {"0x2": 1}
    assert summary["traps_without_cause_read"] == 1
    assert summary["interrupt_marked_replies"] == 1
    assert summary["vector_configurations"] == {"e16,mf2,tu,mu": 1, "unknown": 1}
    assert summary["vector_operations"] == {
        "0x57/f6=0x00/f3=0/e16,mf2,tu,mu/vm=0/retire": 1,
        "0x27/eew=16/mop=0/nf=1/umop=0x00/e16,mf2,tu,mu/vm=1/retire": 1,
        "0x07/eew=16/mop=0/nf=1/umop=0x00/e16,mf2,tu,mu/vm=1/trap": 1,
        "0x57/f6=0x00/f3=0/e64,m2,ta,ma/vm=1/retire": 1,
        "0x57/f6=0x00/f3=0/unknown/vm=1/retire": 1,
        "0x57/f6=0x12/f3=1/selector=0x0d/e64,m2,ta,ma/vm=1/retire": 1,
        "0x57/f6=0x12/f3=1/selector=0x1d/e64,m2,ta,ma/vm=1/retire": 1,
    }


def test_unconnected_monitor_closes() -> None:
    """Preflight or engine startup failures release reserved ports and threads."""
    monitor = stats.TraceMonitor("peer", 1, 0.1)
    monitor.close()
    monitor.close()
    assert not monitor._thread.is_alive()
    assert not monitor.errors


@pytest.mark.parametrize("version,coverage", ((1, False), (2, False), (2, True)))
def test_truncated_reply(
    version: int, coverage: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Report truncated replies before forwarding or decoding them for coverage."""
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(testrig.DII_TEST_TIMEOUT_S)

    def serve() -> None:
        with listener.accept()[0] as peer:
            peer.settimeout(testrig.DII_TEST_TIMEOUT_S)
            reader = wire.PacketReader(peer)
            reader.read(8)
            peer.sendall(wire.version_ack(version))
            reader.read(16)
            if coverage:
                # The outer packet is complete, but its int-data block has only a tag.
                reply = wire.RvfiRecord(insn=0x13).encode_v2()[
                    : wire.V2_HEADER_BYTES + 8
                ]
                peer.sendall(reply[:8] + len(reply).to_bytes(8, "little") + reply[16:])
            else:
                peer.sendall(b"short")

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    if coverage:
        monkeypatch.setenv(
            "FROST_TESTRIG_COVERAGE_FILE", str(tmp_path / "coverage.json")
        )
    monitor = stats.TraceMonitor(
        "FROST" if coverage else "peer",
        listener.getsockname()[1],
        testrig.DII_TEST_TIMEOUT_S,
    )
    try:
        with socket.create_connection(
            ("127.0.0.1", monitor.port), timeout=testrig.DII_TEST_TIMEOUT_S
        ) as engine:
            reader = wire.PacketReader(engine)
            engine.sendall(wire.DiiPacket(version, 0, wire.CMD_SET_VERSION).encode())
            assert reader.read(16) == wire.version_ack(version)
            engine.sendall(
                wire.DiiPacket(0x13, 0, wire.CMD_INSTRUCTION).encode()
                + wire.DiiPacket(0, 0, wire.CMD_END_OF_TRACE).encode()
            )
            worker.join(timeout=testrig.DII_TEST_TIMEOUT_S)
            assert not worker.is_alive()
            assert engine.recv(1) == b""
        monitor._thread.join(timeout=testrig.DII_TEST_TIMEOUT_S)
        assert monitor.errors
    finally:
        monitor.close()
        listener.close()
