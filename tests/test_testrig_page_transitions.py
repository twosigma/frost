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

"""Page-transition traces, their expected values and the reply checks."""

import importlib
import shutil
import socket
import subprocess
import threading
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

testrig = importlib.import_module("test_testrig")
wire = testrig.rvfi_dii
stats = testrig.run_stats
oracle = testrig.page_transitions_oracle
cases = importlib.import_module("testrig.page_transitions")

SAIL, FROST = oracle.SIDES
NAMES = tuple(cases.BUILDERS)


def model_records(case: Any, side: str) -> list[Any]:
    """Return the replies of an implementation that behaves as expected."""
    records = []
    fault_pc = 0
    for order, step in enumerate(case.steps):
        record = wire.RvfiRecord(
            order=order,
            insn=step.instruction.word,
            trap=int(step.trap),
            mode=step.mode,
            pc_rdata=step.pc,
            pc_wdata=step.next_pc,
        )
        if step.trap:
            fault_pc = step.pc
        if step.label:
            value = oracle.EXPECTED[case.name][step.label][oracle.SIDES.index(side)]
            record.rd_addr = cases.OBSERVED
            record.rd_wdata = fault_pc if isinstance(value, str) else value
        if step.split_bytes and side == SAIL:
            record.mem_addr = 0x8010_4008
            record.mem_wmask = (1 << step.split_bytes) - 1
            record.mem_wdata = int.from_bytes(
                oracle.SPLIT_DATA[: step.split_bytes], "little"
            )
        records.append(record)
    return records


def records_that_differ_twice(case: Any, side: str) -> list[Any]:
    """Return model replies that also differ where the reply check reads nothing.

    The gigapage trace builds its stored value with an unlabelled addiw at
    ordinal 97. FROST reports the refused-write control's forced value there, so
    with that control the engine sees its two values differ in two replies.
    """
    records = model_records(case, side)
    if case.name == "gigapage_read_only":
        control = next(c for c in oracle.CONTROLS if c.name == "refused-write")
        step = case.steps[97]
        assert step.instruction.text == "addiw x21, x21, -1754" and not step.label
        records[97].rd_addr = 21
        records[97].rd_wdata = control.original if side == SAIL else control.forced
    return records


def check(case: Any, side: str, records: list[Any]) -> tuple[Any, list[bytes]]:
    """Run one counted replay and return its checker and forwarded replies."""
    primary = oracle.Primary(case, side)
    forwarded = [primary.reply(record.encode_v2()) for record in records]
    primary.finish()
    return primary, forwarded


@pytest.mark.parametrize("name", NAMES)
def test_every_observation_has_one_expected_value(name: str) -> None:
    """Labels are unique, all have a literal and the trace fits in one request."""
    case = cases.build(name, 1)
    labels = [step.label for step in case.steps if step.label]
    assert len(set(labels)) == len(labels)
    assert set(labels) == set(oracle.EXPECTED[name])
    assert len(case.words) <= stats.MAX_REQUEST_WORDS
    lines = case.render().splitlines()
    assert lines[1] == ".noshrink" and ".shrink" not in lines
    assert [int(x.split()[1], 16) for x in lines if x[0:6] == ".4byte"] == case.words


def test_required_boundaries_are_covered() -> None:
    """The traces reach the tags, addresses, causes and splits they are for."""
    shared = oracle.EXPECTED["shared_tags"]
    for family in ("sfence", "sinval"):
        for form in ("all", "va", "asid", "va_asid"):
            for tag in ("001", "101"):
                assert shared[f"{family}/{form}/warm/{tag}"] == (0x11A1, 0x11A1)
                assert shared[f"{family}/{form}/b/{tag}"] == (0x22B2, 0x22B2)
                assert shared[f"{family}/{form}/a/{tag}"] == (0x11A1, 0x11A1)
    retry = cases.build("execute_retry", 1)
    faults = [step for step in retry.steps if step.trap]
    assert [step.pc for step in faults] == [0x0060_5020] * 2
    assert retry.steps[retry.index("retried/001")].pc == 0x0060_5020
    gigapage = cases.build("gigapage_read_only", 1)
    assert [oracle.EXPECTED["gigapage_read_only"]["refused/stval"][0]] == [0xC030_0020]
    assert sum(step.trap for step in gigapage.steps) == 2
    split = [s for s in cases.build("split_store", 1).steps if s.split_bytes]
    assert split[0].split_bytes == 3
    assert {step.split_bytes for step in split} == set(range(1, 8))


def test_split_images() -> None:
    """The two lower images differ and the repaired store ends in one image."""
    values = oracle.EXPECTED["split_store"]
    assert values["3+5/invalid/refused/lower"] == (
        0x1211_1044_4342_415E,
        0x4746_4544_4342_415E,
    )
    assert values["3+5/invalid/retried/lower"] == (0x1211_1044_4342_415E,) * 2
    assert values["3+5/invalid/retried/upper"] == (0x8786_8517_1615_1413,) * 2
    differing = [name for name, (sail, frost) in values.items() if sail != frost]
    assert len(differing) == len(cases.SPLIT_ROUNDS)
    assert all(name.endswith("/refused/lower") for name in differing)


@pytest.mark.parametrize("name", NAMES)
def test_page_table_changes_are_fenced(name: str) -> None:
    """A fence directly follows every leaf store made in S-mode."""
    slot = {"shared_tags": 11, "execute_retry": 11, "split_store": 10}.get(name)
    steps = cases.build(name, 1).steps
    changes = 0
    for index, step in enumerate(steps):
        word = step.instruction.word
        # sd rs2, 0(rs1), without the rs2 field.
        if step.mode != cases.PRIV_S or word & ~(0x3FF << 15) != 0x3023:
            continue
        if (word >> 15) & 31 != slot:
            continue
        changes += 1
        following = [s.instruction.word for s in steps[index + 1 : index + 5]]
        if following[0] == cases.SFENCE_W_INVAL:
            # One or two sinval.vma words, then the end of the bracket.
            end = following.index(cases.SFENCE_INVAL_IR)
            assert end in (2, 3)
            assert all(w & 0xFE00_7FFF == 0x1600_0073 for w in following[1:end])
        else:
            assert following[0] & 0xFE00_7FFF == 0x1200_0073
    # Two per fence form, one removal and one restore, or two per split.
    assert changes == {"shared_tags": 16, "execute_retry": 2, "split_store": 18}.get(
        name, 0
    )


@pytest.mark.parametrize("name", NAMES)
def test_expected_replies_reach_the_engine_equal(name: str) -> None:
    """Only the split-store replies are changed, and only on Sail's side."""
    case = cases.build(name, 1)
    forwarded = {}
    for side in oracle.SIDES:
        records = model_records(case, side)
        primary, forwarded[side] = check(case, side, records)
        assert not primary.errors
        changed = [
            index
            for index, (record, raw) in enumerate(
                zip(records, forwarded[side], strict=True)
            )
            if record.encode_v2() != raw
        ]
        assert changed == primary.projected
        lower = [i for i, s in enumerate(case.steps) if s.label.endswith("fused/lower")]
        faults = [i for i, s in enumerate(case.steps) if s.split_bytes]
        assert changed == (sorted(lower + faults) if side == SAIL else [])
    for sail, frost in zip(forwarded[SAIL], forwarded[FROST], strict=True):
        a, b = (wire.decode_v2(BytesIO(raw)) for raw in (sail, frost))
        assert a.mem_wmask == b.mem_wmask
        assert (a.trap, a.mode, a.pc_wdata) == (b.trap, b.mode, b.pc_wdata)
        assert (a.rd_addr, a.rd_wdata) == (b.rd_addr, b.rd_wdata)


@pytest.mark.parametrize("side", (SAIL, FROST))
@pytest.mark.parametrize(
    ("label", "field", "value"),
    (
        ("fault", "trap", 0),
        ("fault", "mode", 3),
        ("fault", "pc_rdata", 0x8001_0000),
        ("fault", "pc_wdata", 0x8004_0000),
        ("fault", "insn", 0x13),
        ("fault", "rd_addr", 20),
        ("fault", "mem_wmask", 0xFF),
        ("fault", "mem_wdata", 0x1716_1514_1312_1110),
        ("3+5/invalid/refused/scause", "rd_wdata", 7),
        ("3+5/invalid/refused/sepc", "rd_wdata", 0x8001_0000),
        ("3+5/invalid/refused/stval", "rd_wdata", 0x0040_0FFD),
        ("3+5/invalid/refused/sstatus", "rd_wdata", 0x2_0000_0000),
        ("3+5/invalid/refused/lower", "rd_wdata", 0x4746_4544_4342_4140),
        ("3+5/invalid/refused/lower", "rd_addr", 21),
        ("3+5/invalid/refused/upper", "rd_wdata", 0x8786_8517_1615_1413),
        ("3+5/invalid/refused/above", "rd_wdata", 0),
        ("3+5/invalid/retried/lower", "rd_wdata", 0x4746_4544_4342_415E),
    ),
)
def test_one_wrong_field_is_rejected(
    side: str, label: str, field: str, value: int
) -> None:
    """A wrong field is reported once and reaches the engine unprojected."""
    case = cases.build("split_store", 1)
    records = model_records(case, side)
    index = (
        next(i for i, step in enumerate(case.steps) if step.split_bytes)
        if label == "fault"
        else case.index(label)
    )
    assert getattr(records[index], field) != value
    setattr(records[index], field, value)
    if field.startswith("mem_"):
        records[index].mem_addr = 0x8040_0FFD
    primary, forwarded = check(case, side, records)
    assert primary.errors and all(f"[{index}]" in error for error in primary.errors)
    assert forwarded[index] == records[index].encode_v2()
    assert index not in primary.projected


def test_reply_count_must_match() -> None:
    """A short or long reply stream fails even if every reply is right."""
    case = cases.build("gigapage_read_only", 1)
    records = model_records(case, FROST)
    assert not check(case, FROST, records)[0].errors
    assert check(case, FROST, records[:-1])[0].errors
    assert check(case, FROST, records + records[-1:])[0].errors


def test_only_the_first_replay_counts() -> None:
    """Repeated, extended, substituted and unknown streams leave the slot alone."""
    session = oracle.positive_session()
    case = cases.build("shared_tags", 1)
    assert session.begin(SAIL, case.words + [0x3430_20F3]) is None
    assert not session.slots[case.words[0]].primary
    primary = session.begin(SAIL, case.words)
    assert isinstance(primary, oracle.Primary)
    assert session.begin(SAIL, case.words) is None
    assert session.slots[case.words[0]].primary == {SAIL: primary}
    assert session.slots[case.words[0]].reruns == {SAIL: 2}
    assert session.begin(FROST, case.words[:-1]) is None
    assert session.begin(FROST, [case.words[0], *case.words[2:]]) is None
    assert session.begin(FROST, []) is None
    assert session.unknown == {SAIL: 0, FROST: 3}
    slot = oracle.Slot(case)
    with pytest.raises(ValueError, match="same first word"):
        oracle.Session([slot, slot])


def engine_text(session: Any, *, mismatches: bool = True) -> str:
    """Return the engine's log for a session that went as designed."""
    text = ""
    for slot in session.slots.values():
        text += f"Reading trace from /tmp/{slot.name}.S\n"
        control = slot.control
        if control is None or not control.wire:
            text += f"{oracle.ENGINE_PASS}\nNo Failure.\n"
            continue
        text += f"{oracle.ENGINE_FAIL}\nReplaying shrunk failed test case:\n"
        if mismatches:
            text += (
                "^ A, B v: mismatch in field rd_wdata: "
                f"{control.original:#x} != {control.forced:#x}\n"
            )
        text += "Failure.\n"
    return text


def replay(session: Any, skip: str = "", replies: Any = model_records) -> None:
    """Give every slot its replays, by default from implementations that agree."""
    for slot in session.slots.values():
        fails = slot.control is not None and slot.control.wire
        for side in oracle.SIDES:
            if skip == slot.name and side == FROST:
                continue
            for attempt in range(1 + oracle.ENGINE_RERUNS * fails):
                suffix = [0x3430_20F3] if attempt == 2 else []
                checker = session.begin(side, slot.case.words + suffix)
                if checker is None:
                    continue
                for record in replies(slot.case, side):
                    checker.reply(record.encode_v2())
                checker.finish()


def test_positive_session_verdict() -> None:
    """A session needs both sides of every case and the engine's pass."""
    session = oracle.positive_session()
    text = engine_text(session)
    assert len(session.errors(text, 0)) == 2 * len(NAMES)
    replay(session)
    assert not session.errors(text, 0)
    assert not session.witnesses()
    assert session.errors(text, 1)
    assert session.errors(text.replace(oracle.ENGINE_PASS, "", 1), 0)
    session.begin(SAIL, cases.build("shared_tags", 1).words)
    assert session.errors(text, 0) == ["shared_tags: unexpected reruns {'Sail': 1}"]
    missing = oracle.positive_session()
    replay(missing, skip="execute_retry")
    assert missing.errors(text, 0) == ["execute_retry FROST: no complete replay"]


def test_control_session_verdict() -> None:
    """Every control must alter one reply and be the only thing rejected."""
    session = oracle.control_session()
    text = engine_text(session)
    replay(session)
    assert not session.errors(text, 3)
    assert len(session.witnesses()) == len(oracle.CONTROLS) == 5
    # The engine must reject the three it can see, for the stated reason.
    assert session.errors(text, 0)
    assert len(session.errors(engine_text(session, mismatches=False), 3)) == 3
    assert session.errors(text.replace("0xd", "0xf"), 3)
    assert session.errors(text.replace(oracle.ENGINE_FAIL, oracle.ENGINE_PASS), 3)
    missing = oracle.control_session()
    replay(missing, skip="split-frost")
    assert all("control split-frost" in e for e in missing.errors(text, 3))
    assert missing.errors(text, 3)


def test_a_repeated_mismatch_line_does_not_count() -> None:
    """The engine's report must name a wire control's values exactly once.

    A second reply differing in the same way passes the reply check and leaves
    the engine's exit status at three, so only the repeated line shows it.
    """
    session = oracle.control_session()
    replay(session, replies=records_that_differ_twice)
    once = engine_text(session)
    assert not session.errors(once, 3)
    (line,) = (x for x in once.splitlines(True) if "0x31415926 != 0x5a5a1234" in x)
    (error,) = session.errors(once.replace(line, line * 2), 3)
    assert error.startswith("control refused-write: unexpected mismatches")
    # A copy-only control must not show in the engine's report at all.
    header = "Reading trace from /tmp/split-frost.S\n"
    (error,) = session.errors(once.replace(header, header + line), 3)
    assert error.startswith("control split-frost: unexpected mismatches")


def test_runner_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The runner passes the controls only when all five were rejected."""
    session = oracle.control_session()
    log = tmp_path / "engine.log"
    log.write_text(engine_text(session), encoding="utf-8")
    assert testrig.check_page_transitions(session, log, 3) == 1
    assert "controls were rejected" not in capsys.readouterr().out
    replay(session)
    assert testrig.check_page_transitions(session, log, 3) == 0
    assert "All 5 page-transition controls were rejected" in capsys.readouterr().out
    assert testrig.check_page_transitions(session, log, 2) == 1


@pytest.mark.parametrize("control", oracle.CONTROLS, ids=lambda control: control.name)
def test_control_without_its_alteration_does_not_count(control: Any) -> None:
    """A control whose reply already had the wrong value is not a witness."""
    session = oracle.control_session()
    slot = next(s for s in session.slots.values() if s.control is control)
    for side in oracle.SIDES:
        records = model_records(slot.case, side)
        if side == control.side:
            records[slot.case.index(control.label)].rd_wdata = control.forced
        checker = session.begin(side, slot.case.words)
        for record in records:
            checker.reply(record.encode_v2())
        checker.finish()
    errors = session.errors(engine_text(session), 3)
    assert any("expected one altered reply" in error for error in errors)


def test_controls_match_the_expected_values() -> None:
    """Each control replaces a value that its side is really expected to have."""
    for control in oracle.CONTROLS:
        pair = oracle.EXPECTED[control.case][control.label]
        assert pair[oracle.SIDES.index(control.side)] == control.original
        assert control.forced != control.original
    assert {control.case for control in oracle.CONTROLS} == set(NAMES)
    # The split controls give each side the other one's image.
    split = [control for control in oracle.CONTROLS if not control.wire]
    assert {(c.side, c.original, c.forced) for c in split} == {
        (FROST, 0x4746_4544_4342_415E, 0x1211_1044_4342_415E),
        (SAIL, 0x1211_1044_4342_415E, 0x4746_4544_4342_415E),
    }


@pytest.mark.parametrize("option", ("--page-transitions", "--page-transition-controls"))
def test_runner_writes_one_trace_per_slot(tmp_path: Path, option: str) -> None:
    """Each mode replays its whole directory, unshrunk and past a failure."""
    arguments = testrig.parse_arguments([option])
    assert arguments.no_shrink and arguments.continue_on_fail
    plan = testrig.prepare_inputs(arguments, tmp_path, tmp_path / "sail.json")
    paths = sorted((tmp_path / "page_transitions").glob("*.S"))
    slots = plan.page_session.slots.values()
    assert sorted(path.stem for path in paths) == sorted(slot.name for slot in slots)
    assert plan.traces == len(paths)
    assert plan.instructions == sum(len(slot.case.words) for slot in slots)
    assert plan.command == ["-d", str(tmp_path / "page_transitions")]
    with pytest.raises(SystemExit):
        testrig.parse_arguments([option, "--misaligned"])


@pytest.mark.parametrize(
    "mode", ("replay", "controls", "repeated", "stale", "unprojected")
)
def test_real_engine(tmp_path: Path, mode: str) -> None:
    """QCVEngine accepts the projected replies and rejects each wire control.

    The controls also show the engine's reruns of a failing trace, which start
    with the same words as the replay that counts. In the repeated mode, a
    second reply differs as one control does, and the engine prints both.
    """
    engine = shutil.which("QCVEngine")
    if engine is None:
        pytest.skip("QCVEngine is provided by the frost image")
    session = (
        oracle.control_session()
        if mode in ("controls", "repeated")
        else oracle.positive_session()
    )
    peers = records_that_differ_twice if mode == "repeated" else model_records
    session.write(tmp_path / "traces")
    seen: dict[str, list[list[int]]] = {side: [] for side in oracle.SIDES}
    errors: list[Exception] = []
    listeners = [socket.create_server(("127.0.0.1", 0)) for _ in oracle.SIDES]

    def replies(side: str, words: list[int]) -> bytes:
        case = session.slots[words[0]].case
        records = peers(case, side)
        if mode == "stale" and side == FROST and case.name == "shared_tags":
            records[case.index("sinval/asid/b/001")].rd_wdata = 0x11A1
        for word in words[len(records) :]:
            records.append(wire.RvfiRecord(order=len(records), insn=word))
        return b"".join(record.encode_v2() for record in records)

    def serve(side: str, listener: socket.socket) -> None:
        try:
            listener.settimeout(testrig.DII_TEST_TIMEOUT_S)
            with listener.accept()[0] as peer:
                peer.settimeout(testrig.DII_TEST_TIMEOUT_S)
                reader = wire.PacketReader(peer)
                words: list[int] = []
                while True:
                    try:
                        packet = wire.DiiPacket.decode(reader.read(8))
                    except EOFError:
                        break
                    if packet.is_version_query:
                        peer.sendall(wire.version_query_response())
                    elif packet.cmd == wire.CMD_SET_VERSION:
                        peer.sendall(wire.version_ack(2))
                    elif packet.cmd == wire.CMD_INSTRUCTION:
                        words.append(packet.insn)
                    else:
                        halt = wire.RvfiRecord.halt_token().encode_v2()
                        peer.sendall(replies(side, words) + halt)
                        seen[side].append(words)
                        words = []
        except Exception as error:
            errors.append(error)

    workers = [
        threading.Thread(target=serve, args=pair, daemon=True)
        for pair in zip(oracle.SIDES, listeners, strict=True)
    ]
    monitors = [
        testrig.TraceMonitor(
            side, listener.getsockname()[1], testrig.DII_TEST_TIMEOUT_S
        )
        for side, listener in zip(oracle.SIDES, listeners, strict=True)
    ]
    for monitor in monitors:
        # Without the session, the engine sees the split stores as they are.
        monitor.observer = None if mode == "unprojected" else session.begin
    for worker in workers:
        worker.start()
    ports = [str(monitor.port) for monitor in monitors]
    try:
        result = subprocess.run(
            [engine, "-a", ports[0], "-b", ports[1], "-d", str(tmp_path / "traces")]
            # The architecture selects the CSR reads appended to the last rerun.
            + ["-r", testrig.DEFAULT_ARCHITECTURE, "-S", "--continue-on-fail"]
            + ["-v", "1", "-s", str(tmp_path)],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=60,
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
    assert seen[SAIL] == seen[FROST]
    found = session.errors(result.stdout, result.returncode)
    if mode in ("replay", "controls"):
        assert not found, result.stdout[-4000:]
        assert result.returncode == (3 if mode == "controls" else 0)
    elif mode == "repeated":
        # The exit status is that of a good control run, but one line came twice.
        assert result.returncode == 3
        (error,) = found
        assert error.startswith("control refused-write: unexpected mismatches")
        report = oracle.engine_reports(result.stdout)["refused-write"]
        assert report.count("rd_wdata: 0x31415926 != 0x5a5a1234") == 2
    elif mode == "stale":
        assert result.returncode == 1
        assert any("sinval/asid/b/001" in error for error in found)
    else:
        # The split-store trace is the only one that needs the session.
        assert result.returncode == 1
        report = oracle.engine_reports(result.stdout)["split_store"]
        assert "mismatch in field rd_wdata" in report
    if mode == "controls":
        for slot in session.slots.values():
            streams = [words for words in seen[SAIL] if words[0] == slot.case.words[0]]
            assert streams[0] == slot.case.words
            size = len(slot.case.words)
            assert all(words[:size] == slot.case.words for words in streams)
            # The last rerun of a trace that trapped has CSR reads appended.
            appended = 3 if any(step.trap for step in slot.case.steps) else 0
            assert [len(words) - size for words in streams] == (
                [0, 0, appended] if slot.control.wire else [0]
            )
