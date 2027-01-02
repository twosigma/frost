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

"""Check that suites from a submodule fail without their checkout or without tests."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import subprocess
import sys

import pytest

import suite_guard
import test_arch_compliance
import test_riscv_tests
import test_riscv_torture


def _run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    module: object,
    *arguments: str,
) -> tuple[int, str]:
    monkeypatch.setattr(sys, "argv", ["suite", *arguments])
    status: int = module.main()  # type: ignore[attr-defined]
    return status, capsys.readouterr().out


def test_suite_guard_messages() -> None:
    """A message names the problem, and nothing is reported for a good run."""
    assert suite_guard.no_tests_ran("x", 1, 0) is None
    assert suite_guard.no_tests_ran("x", 0, 2) is None
    assert "no x test ran" in str(suite_guard.no_tests_ran("x", 0, 0))
    assert suite_guard.missing_checkout("x", Path(__file__)) is None
    assert "checkout is missing" in str(
        suite_guard.missing_checkout("x", Path("/nonexistent/x"))
    )


def test_arch_tests_fail_without_the_submodule_or_without_tests(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """The architecture suite no longer returns success for zero tests."""
    arguments = ("--extensions", "I", "--mem-config", "bram")
    monkeypatch.setattr(test_arch_compliance, "SUITE_ROOT", tmp_path / "absent")
    status, output = _run(monkeypatch, capsys, test_arch_compliance, *arguments)
    assert status == 1 and "checkout is missing" in output
    status, output = _run(
        monkeypatch, capsys, test_arch_compliance, "--test", "x/I/src/a.S"
    )
    assert status == 1 and "checkout is missing" in output
    (tmp_path / "present").mkdir()
    monkeypatch.setattr(test_arch_compliance, "SUITE_ROOT", tmp_path / "present")
    status, output = _run(monkeypatch, capsys, test_arch_compliance, *arguments)
    assert status == 1 and "no riscv-arch-test test ran" in output


def test_riscv_tests_fail_without_the_submodule_or_without_tests(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """The ISA and benchmark modes fail on a missing checkout or an empty suite."""
    suite = tmp_path / "riscv-tests"
    monkeypatch.setattr(test_riscv_tests, "RISCV_TESTS_DIR", suite)
    monkeypatch.setattr(test_riscv_tests, "ISA_DIR", suite / "isa")
    monkeypatch.setattr(test_riscv_tests, "BENCH_DIR", suite / "benchmarks")
    modes = (
        ("--suites", "rv64ui", "--mem-config", "bram"),
        ("--benchmarks", "median", "--mem-config", "bram"),
    )
    for arguments in modes:
        status, output = _run(monkeypatch, capsys, test_riscv_tests, *arguments)
        assert status == 1 and "checkout is missing" in output, arguments
    (suite / "isa").mkdir(parents=True)
    (suite / "benchmarks").mkdir()
    (suite / "env").mkdir()
    (suite / "env/encoding.h").write_text("")
    status, output = _run(monkeypatch, capsys, test_riscv_tests, *modes[0])
    assert status == 1 and "no riscv-tests test ran" in output
    monkeypatch.setattr(test_riscv_tests, "run_benchmark_tests", lambda *a, **k: [])
    status, output = _run(monkeypatch, capsys, test_riscv_tests, *modes[1])
    assert status == 1 and "no riscv-tests benchmark test ran" in output


def test_torture_fails_without_the_submodule_or_without_tests(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """The torture run needs the riscv-tests headers and at least one test."""
    header = tmp_path / "env/encoding.h"
    monkeypatch.setattr(test_riscv_torture, "ENV_HEADER", header)
    monkeypatch.setattr(test_riscv_torture, "TORTURE_TESTS_DIR", tmp_path / "tests")
    arguments = ("--all", "--mem-config", "bram")
    status, output = _run(monkeypatch, capsys, test_riscv_torture, *arguments)
    assert status == 1 and "checkout is missing" in output
    header.parent.mkdir()
    header.write_text("")
    (tmp_path / "tests").mkdir()
    status, output = _run(monkeypatch, capsys, test_riscv_torture, *arguments)
    assert status == 1 and "no riscv-torture test ran" in output


def test_populated_sibling_cannot_mask_missing_suite(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """The CLI checks every requested extension, suite and benchmark separately."""
    monkeypatch.setattr(suite_guard, "missing_checkout", lambda *args: None)
    monkeypatch.setattr(test_arch_compliance, "SUITE_ROOT", tmp_path)
    monkeypatch.setattr(
        test_arch_compliance,
        "run_extension_tests",
        lambda ext, **kw: (
            [test_arch_compliance.TestResult("add", ext, "PASS")] if ext == "I" else []
        ),
    )
    status, out = _run(
        monkeypatch, capsys, test_arch_compliance, "--extensions", "I", "CMO"
    )
    assert status == 1 and "no riscv-arch-test test ran for CMO" in out
    monkeypatch.setattr(
        test_riscv_tests,
        "run_suite_tests",
        lambda suite, *args, **kw: (
            [test_riscv_tests.TestResult("add", suite, "PASS")]
            if suite == "rv64ui"
            else []
        ),
    )
    status, out = _run(
        monkeypatch, capsys, test_riscv_tests, "--suites", "rv64ui", "rv64uc"
    )
    assert status == 1 and "no riscv-tests test ran for suite rv64uc" in out
    monkeypatch.setattr(
        test_riscv_tests,
        "run_benchmark_tests",
        lambda *args: [test_riscv_tests.TestResult("median", "benchmarks", "PASS")],
    )
    status, out = _run(
        monkeypatch, capsys, test_riscv_tests, "--benchmarks", "median", "spmv"
    )
    assert status == 1 and "spmv" in out


@pytest.mark.parametrize(
    ("suite", "sources", "profiles"),
    [
        (suite_guard.ACT, 2817, {"bram/m", "ddr/m"}),
        (suite_guard.ISA, 197, {"bram/p", "ddr/p", "ddr/v"}),
    ],
)
def test_pinned_profiles(suite: str, sources: int, profiles: set[str]) -> None:
    """Account for each path in each profile even without either checkout."""
    records = suite_guard.inventory(suite)
    assert len({c.source for c in records}) == sources
    assert len(records) == sources * len(profiles)
    assert {f"{c.tier}/{c.environment}" for c in records} == profiles
    assert all(c.reference for c in records if c.outcome != "EXCLUDED")
    assert all(c.reason for c in records if c.outcome != "PASS")


def test_pinned_union(tmp_path: Path) -> None:
    """A missing environment cannot be supplied by another copy of a passing source."""
    expected = [
        c
        for suite in (suite_guard.ACT, suite_guard.ISA)
        for c in suite_guard.inventory(suite)
        if c.outcome != "EXCLUDED"
    ]
    assert len(expected) == 747 + 426 + 44 + 189 + 193 + 170
    rows = []
    for case in expected:
        if case.suite == suite_guard.ISA:
            body = f"TESTNUM={suite_guard.last_testnums().get(case.source, 1)}"
        else:
            body = "changed=1/2" if case.outcome == "PASS" else ""
        rows.append(replace(case, body=body))
    paged = [c for c in rows if c.environment == "v"]
    other = [c for c in rows if c.environment != "v"]
    suite_guard.write_outcomes(tmp_path / "paged.jsonl", paged)
    suite_guard.write_outcomes(tmp_path / "remaining.jsonl", other)
    suite_guard.reconcile_directory(tmp_path)
    suite_guard.write_outcomes(tmp_path / "paged.jsonl", paged[:-1])
    with pytest.raises(ValueError, match="missing"):
        suite_guard.reconcile_directory(tmp_path)


@pytest.mark.parametrize(
    "damage",
    [
        "missing sibling",
        "unexpected skip",
        "duplicate basename",
        "disabled body",
        "wrong reference",
        "wrong width",
        "wrong shard",
    ],
)
def test_pinned_negative_controls(damage: str) -> None:
    """Keep one good sibling on every negative path, including equal basenames."""
    expected = [
        c
        for c in suite_guard.planned(
            suite_guard.ISA, "ddr", "v", ["rv64uf", "rv64uzfh"]
        )
        if c.source.endswith("/ldst.S")
    ]
    assert {c.source for c in expected} == {"rv64uf/ldst.S", "rv64uzfh/ldst.S"}
    rows = [replace(case, body="TESTNUM=3") for case in expected]
    suite_guard.reconcile(expected, rows)
    if damage == "missing sibling":
        rows.pop()
    elif damage == "unexpected skip":
        rows[-1] = replace(rows[-1], outcome="SKIP", body="", reason="unsupported FP")
    elif damage == "duplicate basename":
        rows[-1] = rows[0]
    elif damage == "disabled body":
        rows[-1] = replace(rows[-1], body="TESTNUM=0")
    elif damage == "wrong reference":
        rows[-1] = replace(rows[-1], reference=rows[0].reference)
    elif damage == "wrong width":
        rows[-1] = replace(rows[-1], width=32)
    else:
        rows[-1] = replace(rows[-1], shard="2/3")
    with pytest.raises(ValueError):
        suite_guard.reconcile(expected, rows)


def test_absent_reference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unreviewed nested files cannot borrow a sibling's reference."""
    arch = test_arch_compliance
    root = tmp_path / "suite"
    monkeypatch.setattr(arch, "SUITE_ROOT", root)
    monkeypatch.setattr(arch, "REFERENCES_DIR", tmp_path / "refs")
    one, two = [
        root / f"rv32i_m/F/src/{path}/same.S" for path in ("first_b15", "second_b15")
    ]
    reference = arch.get_reference_path(one)
    reference.parent.mkdir(parents=True)
    reference.write_text("00000001\n")
    assert arch.get_reference_path(two) != reference
    monkeypatch.setattr(
        arch, "compile_test", lambda *_: pytest.fail("built an unchecked test")
    )
    result = arch.run_single_test(two, "b15")
    assert result.status == "FAIL" and "No reference" in result.message


def test_disabled_body_matches_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even matching signature files cannot certify a wholly disabled ACT body."""
    arch = test_arch_compliance
    monkeypatch.setattr(arch, "SUITE_ROOT", tmp_path)
    monkeypatch.setattr(arch, "SIGNATURE_FILE", tmp_path / "signature")
    monkeypatch.setattr(arch, "get_reference_path", lambda *_: tmp_path / "reference")
    monkeypatch.setattr(arch, "compile_test", lambda *_: (True, ""))
    monkeypatch.setattr(arch, "initial_signature", lambda *_: ["deadbeef"])
    monkeypatch.setattr(
        arch,
        "run_simulation",
        lambda **_: subprocess.CompletedProcess(["make"], 0, "<<PASS>>", ""),
    )
    for word, status in [("00000001", "PASS"), ("deadbeef", "FAIL")]:
        for name in ("signature", "reference"):
            (tmp_path / name).write_text(word + "\n")
        result = arch.run_single_test(tmp_path / "rv64i_m/I/src/add-01.S", "I")
        assert result.status == status
        if status == "FAIL":
            assert "unchanged" in result.message


@pytest.mark.parametrize(
    "output",
    [
        "<<PASS>>",
        "#0000000000000000 <<PASS>>",
        "#0000000000000002 <<PASS>>",
        "<<FAIL>> #0000000000000003 <<PASS>>",
    ],
)
def test_paged_fp_rejects_early_exit(
    monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    """A compatibility exit on FSSR or a truncated half body cannot count."""
    isa = test_riscv_tests
    monkeypatch.setattr(isa, "compile_isa_test", lambda *_: True)
    monkeypatch.setattr(
        isa,
        "run_simulation",
        lambda *_, **kw: subprocess.CompletedProcess(["make"], 0, output, ""),
    )
    src = isa.ISA_DIR / "rv64uzfh/ldst.S"
    result = isa.run_single_isa_test(src, "rv64uzfh", "verilator", "ddr", "v")
    assert result.status == "FAIL"


@pytest.mark.parametrize("begin", [0x18000, 0x80001000])
def test_zcmop_linked_signature(tmp_path: Path, begin: int) -> None:
    """Require the right opcode, link map, seven RV64 values and both bounds."""
    arch = test_arch_compliance
    assert "Zcmop" in arch.SUPPORTED_EXTENSIONS
    listing = tmp_path / "sw.S"
    symbols = {f"inst_{i}": 0x400 + 12 * i for i in range(7)}
    symbols.update(
        begin_signature=begin, signature_x1_1=begin + 8, end_signature=begin + 80
    )
    for n in range(1, 16, 2):
        name = f"c.mop.{n}-01.S"
        path = arch.SUITE_ROOT / "rv64i_m/Zcmop/src" / name
        assert arch.get_reference_path(path).name == "target_reference.py"
        body = "".join(
            f" {0x402 + 12 * i:x}: {0x6001 + 128 * n:04x} c.mop.{n}\n" for i in range(7)
        )
        listing.write_text(body)
        words = arch.target_reference.zcmop_signature(name, symbols, listing)
        guard = ["e7d4b281", "6f5ca309"]
        zero = "00000000"
        assert words == guard + [f"{begin + 8:08x}", zero] * 7 + guard + [zero, zero]
        for i in range(len(words)):
            broken = words.copy()
            broken[i] = f"{int(words[i], 16) ^ 1:08x}"
            assert not arch.compare_signatures(broken, words)[0]
        for key in ("signature_x1_1", "end_signature"):
            with pytest.raises(ValueError, match="layout"):
                arch.target_reference.zcmop_signature(
                    name, {**symbols, key: symbols[key] + 8}, listing
                )
        listing.write_text(body.replace(f"{0x6001 + 128 * n:04x}", "0001", 1))
        with pytest.raises(ValueError, match="seven C.MOP"):
            arch.target_reference.zcmop_signature(name, symbols, listing)


@pytest.mark.parametrize(("mode", "ecall"), [("S", 9), ("U", 8)])
def test_svade_permissions(tmp_path: Path, mode: str, ecall: int) -> None:
    """A clear D bit denies the store only. A clear A bit denies all three."""
    oracle = test_arch_compliance.target_reference
    code = tmp_path / "sw.S"
    code.write_text(
        "".join(
            f"{pc:x}: {op} insn\n"
            for base in range(0x500, 0x5C0, 16)
            for pc, op in zip(
                range(base, base + 16, 4),
                ("00c7aa23", "0147a703", "000780e7", "00000073"),
                strict=True,
            )
        )
    )
    symbols = {
        "main": 0x500,
        "root_pt": 0x80001000,
        "rvtest_slvl2_pg_tbl": 0x80002000,
        "rvtest_slvl1_pg_tbl": 0x80003000,
        "rvtest_data_1": 0x80000404,
        "machine_trap": 0x5C0,
        "signature_x13_1": 8,
        "mtrap_sigptr": 520,
        "trap_log": 1040,
    }
    words = oracle.vm_signature(f"vm_A_and_D_{mode}_mode.S", symbols, code)
    # Failed stores leave memory intact. Failed loads leave a4 intact.
    loaded = [0xFFFFFFFFBEEFCAF2, 32, 32, 32, 32, 96, 96, 96, 96, 160, 160, 160]
    values = [
        int("".join(reversed(words[i : i + 2])), 16) for i in range(0, len(words), 2)
    ]
    assert values[4:28:2] == loaded
    user = 16 if mode == "U" else 0
    assert values[65:89:2] == [0x80001028] * 4 + [0x80002000] * 4 + [0x80003000] * 4
    assert (
        values[66:90:2] == [0x20000000 + user + bits for bits in (79, 207, 143, 15)] * 3
    )
    log = values[130:]
    assert (
        log[::4]
        == [15, ecall, ecall, 15, 13, 12, ecall, 15, 13, 12, ecall] * 3 + [0] * 31
    )
    assert log[:8] == [15, 0x500, 0x140000418, 0, ecall, 0x50C, 0, 0x514]
    assert log[20:24] == [12, 0x140000404, 0x140000404, 0x52C]

    # The same opcode counts can hide a load before the tested store.
    code.write_text(code.read_text().replace("500:", "506:"))
    with pytest.raises(ValueError, match="access sequence"):
        oracle.vm_signature(f"vm_A_and_D_{mode}_mode.S", symbols, code)


@pytest.mark.parametrize(
    ("case", "address", "pattern"),
    [
        ("misaligned", 0x80200000, "superpage"),
        ("reserved_svnapot", 0x80001000, "NAPOT"),
    ],
)
def test_sv39_rejects_wrong_leaf_layout(
    tmp_path: Path, case: str, address: int, pattern: str
) -> None:
    """An aligned superpage or the wrong NAPOT span invalidates the stimulus."""
    listing = tmp_path / "sw.S"
    listing.write_text("")
    with pytest.raises(ValueError, match=pattern):
        test_arch_compliance.target_reference.vm_signature(
            f"vm_{case}_S_mode.S", {"rvtest_data_1": address}, listing
        )


def test_sv39_installed_pte_values() -> None:
    """Missing N, G, RSW or low PPN bits can leave all trap records unchanged."""
    entries = test_arch_compliance.target_reference.expected_page_entries
    symbols = {
        "root_pt": 0x80001000,
        "rvtest_slvl2_pg_tbl": 0x80002000,
        "rvtest_slvl1_pg_tbl": 0x80003000,
        "rvtest_data_1": 0x80010000,
    }
    assert entries("reserved_svnapot", False, symbols) == [
        0x80003000,
        0x80000000200060CF,
    ]
    assert entries("misaligned", True, symbols) == [
        0x80001028,
        0x200040DF,
        0x80002000,
        0x200040DF,
    ]
    assert entries("res_global_pte", False, symbols)[1::2] == [
        0x200000EF,
        0x200000EF,
        0x200040EF,
    ]
    assert entries("reserved_rsw_pte", True, symbols)[-5::2] == [
        0x200041DF,
        0x200042DF,
        0x200043DF,
    ]


def test_vm_trap_and_fli_signatures(tmp_path: Path) -> None:
    """Pin a complete fault sequence independently of the oracle implementation."""
    arch = test_arch_compliance
    listing = tmp_path / "sw.S"
    listing.write_text(
        " 80000500: 00c7aa23 sw\n 80000508: 0147a703 lw\n 80000520: 000780e7 jalr\n 80000538: 00000073 ecall\n"
    )
    syms = {
        "main": 0x80000450,
        "root_pt": 0x80001000,
        "rvtest_slvl2_pg_tbl": 0x80002000,
        "rvtest_slvl1_pg_tbl": 0x80003000,
        "rvtest_data_1": 0x80000404,
        "machine_trap": 0x80000540,
        "signature_x13_1": 8,
        "mtrap_sigptr": 520,
        "trap_log": 1040,
    }
    words = arch.target_reference.vm_signature(
        "vm_nleaf_pte_level0_S_mode.S", syms, listing
    )
    expected = [
        15,
        0x80000500,
        0x140000418,
        0,
        13,
        0x80000508,
        0x140000418,
        0,
        12,
        0x140000404,
        0x140000404,
        0x80000524,
        9,
        0x80000538,
        0,
        0x80000524,
    ]
    offset = syms["trap_log"] // 4
    assert words[offset : offset + 32] == arch.target_reference.hex_words(expected)
    for index in (offset, offset + 2, offset + 4):
        broken = words.copy()
        broken[index] = "00000000"
        assert not arch.compare_signatures(broken, words)[0]
    fli = arch.target_reference.fli_h_signature(
        {"fs_off": 0x80001008, "reserved": 0x80001010}
    )
    assert fli[0:4] == ["ffffbc00", "ffffffff", "000060b5", "00000000"]
    assert fli[124:128] == ["ffff7e00", "ffffffff", "000060b5", "00000000"]
    assert fli[-12:] == [
        "00000002",
        "00000000",
        "80001008",
        "00000000",
        "f41005d3",
        "00000000",
        "00000002",
        "00000000",
        "80001010",
        "00000000",
        "f41015d3",
        "00000000",
    ]
    broken = fli.copy()
    broken[2] = "000040b5"
    assert not arch.compare_signatures(broken, fli)[0]


def test_paged_family_requires_every_body(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Ten passing siblings cannot hide one failed, skipped or absent FP body."""
    isa = test_riscv_tests
    cases = suite_guard.planned(suite_guard.ISA, "ddr", "v", ["rv64uf"])
    assert len(cases) == 11
    rows = [
        isa.TestResult(
            Path(c.source).stem,
            c.family,
            "PASS",
            body=f"TESTNUM={suite_guard.last_testnums()[c.source]}",
        )
        for c in cases
    ]
    monkeypatch.setattr(isa, "ISA_DIR", tmp_path)
    monkeypatch.setattr(isa, "BENCH_DIR", tmp_path)
    monkeypatch.setattr(isa, "RISCV_TESTS_DIR", tmp_path)
    (tmp_path / "env").mkdir()
    (tmp_path / "env/encoding.h").touch()
    monkeypatch.setattr(suite_guard, "check_pin", lambda *_: cases[0].pin)
    monkeypatch.setattr(isa, "run_suite_tests", lambda *a, **kw: rows)
    output = tmp_path / "actual.jsonl"
    args = (
        "--suites",
        "rv64uf",
        "--env",
        "v",
        "--mem-config",
        "ddr",
        "--outcomes",
        str(output),
    )
    assert _run(monkeypatch, capsys, isa, *args)[0] == 0
    assert len(output.read_text().splitlines()) == 11
    rows[-1].body = "TESTNUM=0"
    status, message = _run(monkeypatch, capsys, isa, *args)
    assert status == 1 and "body evidence" in message
    rows[-1].status = "SKIP"
    rows[-1].body = ""
    status, message = _run(monkeypatch, capsys, isa, *args)
    assert status == 1 and "Unexpected outcome" in message
    rows.pop()
    status, message = _run(monkeypatch, capsys, isa, *args)
    assert status == 1 and "missing" in message


def test_sv39_pte_reserved_field_rvy(tmp_path: Path) -> None:
    """Only leaf bit 58 (pte.y) is defined under RVY with YRGE=0; none without RVY."""
    arch = test_arch_compliance
    oracle = arch.target_reference
    code = tmp_path / "sw.S"
    code.write_text(
        "".join(
            f"{pc:x}: {op} insn\n"
            for base in range(0x500, 0x570, 16)
            for pc, op in zip(
                range(base, base + 16, 4),
                ("00c7aa23", "0147a703", "000780e7", "00000073"),
                strict=True,
            )
        )
    )
    symbols = {
        "main": 0x500,
        "root_pt": 0x80001000,
        "rvtest_slvl2_pg_tbl": 0x80002000,
        "rvtest_slvl1_pg_tbl": 0x80003000,
        "rvtest_data_1": 0x80000404,
        "machine_trap": 0x570,
        "signature_x13_1": 8,
        "mtrap_sigptr": 520,
        "trap_log": 1040,
    }
    words_rvy = oracle.vm_signature(
        "vm_pte_reserved_field_S_mode.S", symbols, code, rvy=True
    )
    assert words_rvy == oracle.vm_signature(
        "vm_pte_reserved_field_S_mode.S", symbols, code
    )
    words_off = oracle.vm_signature(
        "vm_pte_reserved_field_S_mode.S", symbols, code, rvy=False
    )

    def decode(words: list[str]) -> list[int]:
        return [
            int("".join(reversed(words[i : i + 2])), 16)
            for i in range(0, len(words), 2)
        ]

    vals_rvy = decode(words_rvy)
    vals_off = decode(words_off)
    # Both builds install identical test PTEs with bits 54..60 set in turn.
    expected_ptes = [0x200000CF | (1 << bit) for bit in range(54, 61)]
    assert vals_rvy[66:80:2] == expected_ptes
    assert vals_off[66:80:2] == expected_ptes
    # Without RVY, every load faults and leaves a4 at 0xbeed.
    assert vals_off[4:18:2] == [0xBEED] * 7
    assert vals_off[130::4][:28] == [15, 13, 12, 9] * 7
    # With RVY and YRGE=0, attempt 5 (bit 58 = pte.y) succeeds (value 0x50);
    # bits 54..57 and 59..60 fault, so attempts 6..7 retain loaded a4 = 0x50.
    assert vals_rvy[4:18:2] == [0xBEED, 0xBEED, 0xBEED, 0xBEED, 0x50, 0x50, 0x50]
    assert vals_rvy[130::4][:25] == [15, 13, 12, 9] * 4 + [9] + [15, 13, 12, 9] * 2
    assert vals_rvy[130 + 16 * 4 : 130 + 17 * 4] == [9, 0x54C, 0, 0x554]
    # The two expectations differ and neither accepts a wrong bit.
    assert not arch.compare_signatures(words_rvy, words_off)[0]
    for extra_bit in (54, 55, 56, 57, 59, 60):
        idx = extra_bit - 54
        mutated = list(oracle.pte_reserved_field_access(rvy=True))
        mutated[idx] = "rwx"
        assert mutated != oracle.pte_reserved_field_access(rvy=True)
        # Replacing attempt idx's load word (a4) breaks the signature check.
        broken = words_rvy.copy()
        word_index = (4 + 2 * idx) * 2
        broken[word_index] = f"{16 * (idx + 1):08x}"
        assert not arch.compare_signatures(broken, words_rvy)[0]


def test_arch_compliance_simulation_rvy_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The Sv39 oracle follows the same RVY build selection as Verilator."""
    arch = test_arch_compliance
    assert arch.simulation_rvy_enabled({}) is True
    assert arch.simulation_rvy_enabled({"FROST_RVY": "1"}) is True
    assert arch.simulation_rvy_enabled({"FROST_RVY": "0"}) is False
    assert (
        arch.simulation_rvy_enabled(
            {
                "FROST_VERILATOR_EXTRA_ARGS": (
                    "+define+FROST_RVY=1 +define+FROST_RVY_HYBRID=1"
                )
            }
        )
        is True
    )
    with pytest.raises(ValueError, match="conflicts"):
        arch.simulation_rvy_enabled(
            {
                "FROST_RVY": "0",
                "FROST_VERILATOR_EXTRA_ARGS": (
                    "+define+FROST_RVY=1 +define+FROST_RVY_HYBRID=1"
                ),
            }
        )

    seen_rvy: list[bool] = []
    monkeypatch.setattr(arch, "SUITE_ROOT", tmp_path)
    monkeypatch.setattr(arch, "SIGNATURE_FILE", tmp_path / "sig.txt")
    monkeypatch.setattr(arch, "compile_test", lambda *_: (True, ""))
    monkeypatch.setattr(arch, "elf_symbols", lambda *_: {})
    monkeypatch.setattr(arch, "initial_signature", lambda *_: ["deadbeef"])
    monkeypatch.setattr(
        arch,
        "run_simulation",
        lambda **_: subprocess.CompletedProcess(["make"], 0, "<<PASS>>", ""),
    )

    def fake_vm_signature(
        name: str, symbols: dict[str, int], disasm: Path, *, rvy: bool = True
    ) -> list[str]:
        seen_rvy.append(rvy)
        return ["00000001"]

    monkeypatch.setattr(arch.target_reference, "vm_signature", fake_vm_signature)
    (tmp_path / "sig.txt").write_text("00000001\n")
    src = tmp_path / "rv64i_m/vm_sv39/src/vm_pte_reserved_field_S_mode.S"
    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
    for setting, expected in ((None, True), ("1", True), ("0", False)):
        if setting is None:
            monkeypatch.delenv("FROST_RVY", raising=False)
        else:
            monkeypatch.setenv("FROST_RVY", setting)
        result = arch.run_single_test(src, "vm_sv39", mem_config="ddr")
        assert result.status == "PASS"
        assert seen_rvy[-1] is expected
