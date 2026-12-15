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

"""Execute FROST's ISA exit paths on Spike, including malformed guest exits."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from test_riscv_tests import RISCV_TESTS_APP_DIR

PREFIX = os.environ.get("RISCV_PREFIX", "riscv64-linux-")
# Fast Python has no submodules. The pinned vector suite in the image
# carries the same encoding.h as riscv-tests/env.
VECTOR_SUITE = Path(os.environ.get("RISCV_VECTOR_TESTS_DIR", "/opt/riscv-vector-tests"))
ENCODING = VECTOR_SUITE / "env/riscv-test-env/encoding.h"


@pytest.fixture
def exit_app(tmp_path: Path) -> Path:
    """Isolate the real build recipes and adapters for each fault injection."""
    if not (
        ENCODING.is_file() and shutil.which("spike") and shutil.which(PREFIX + "gcc")
    ):
        pytest.skip("needs the frost image's RISC-V tools and encoding.h")
    app = tmp_path / "sw/apps/riscv_tests"
    app.mkdir(parents=True)
    (tmp_path / "sw/common").symlink_to(RISCV_TESTS_APP_DIR.parents[1] / "common")
    for name in (
        "Makefile",
        "riscv_test.h",
        "crt0_riscv_tests_ddr.S",
        "link_riscv_tests_ddr.ld",
        "link_riscv_tests_v.ld",
    ):
        shutil.copy(RISCV_TESTS_APP_DIR / name, app)
    shutil.copytree(RISCV_TESTS_APP_DIR / "env_v", app / "env_v")
    (app / "riscv-tests/env").mkdir(parents=True)
    shutil.copy(ENCODING, app / "riscv-tests/env")
    return app


def run_guest(
    app: Path,
    case: str,
    body: str,
    *,
    env: str = "p",
    mode: str = "U",
    priv: str = "msu",
    isa: str = "rv64gc",
) -> str:
    """Boot at the DDR entry point and decode only actual UART byte stores."""
    source = app / f"{case}.S"
    source.parent.mkdir(exist_ok=True)
    source.write_text(f"""#include "riscv_test.h"
RVTEST_RV64{mode}
RVTEST_CODE_BEGIN
{body}
RVTEST_CODE_END
""")
    subprocess.run(
        ["make", "sw.elf", f"TEST_SRC={case}.S", "MEM_CONFIG=ddr", f"ENV={env}"],
        cwd=app,
        check=True,
        timeout=30,
    )
    # Spike reserves address zero for debug. Its reset ROM jumps to _start.
    subprocess.run(
        [PREFIX + "objcopy", "-R", ".boot", "sw.elf", "spike.elf"],
        cwd=app,
        check=True,
        timeout=10,
    )
    result = subprocess.run(
        [
            "spike",
            f"--isa={isa}_zba_zbb_zbs_zbkb_zicond_zcb_svade",
            f"--priv={priv}",
            "--pmpregions=0",
            "-m0x40000000:0x1000,0x80000000:0x200000",
            "--log-commits",
            "--instructions=50000" if env == "v" else "--instructions=16000",
            "spike.elf",
        ],
        cwd=app,
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    stores = re.findall(
        r" mem 0x(?:0000000040000000|ffffffffffc00000) 0x([0-9a-f]{2})$",
        result.stderr,
        re.MULTILINE,
    )
    return bytes.fromhex("".join(stores)).decode("ascii")


def check_uart(uart: str, fault: str) -> None:
    """Require an explicit verdict even on the negative paths."""
    if fault == "none":
        assert uart == "<<PASS>>\n"
    else:
        assert uart.endswith(" <<FAIL>>\n") and "<<PASS>>" not in uart, uart


def replace_instruction(header: Path, old: str, new: str) -> None:
    """Inject a fault without changing the site where the macro executes."""
    text = header.read_text()
    assert old in text
    header.write_text(text.replace(old, new))


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "wrong-xlen",
        "wrong-privilege",
        "wrong-a7",
        "wrong-a0",
        "wrong-gp",
        "early-ecall",
        "no-case",
    ],
)
def test_physical_exit(exit_app: Path, fault: str) -> None:
    """Require RV64, a numbered case, and the exit convention at the exit PC."""
    header = exit_app / "riscv_test.h"
    body = "li TESTNUM, 2; RVTEST_PASS"
    if fault == "wrong-xlen":
        replace_instruction(header, "slli a0, a0, 31", "slliw a0, a0, 31")
    elif fault == "wrong-a7":
        replace_instruction(header, "li a7, 93", "li a7, 92")
    elif fault == "wrong-a0":
        replace_instruction(header, "li a0, 0;", "li a0, 1;")
    elif fault == "wrong-gp":
        replace_instruction(header, "li TESTNUM, 1;", "li TESTNUM, 2;")
    elif fault == "early-ecall":
        body = "li TESTNUM, 1; li a7, 93; li a0, 0; ecall; RVTEST_FAIL"
    elif fault == "no-case":
        body = "RVTEST_PASS"
    # With only M supported, mret cannot drop to the required U mode.
    priv = "m" if fault == "wrong-privilege" else "msu"
    check_uart(run_guest(exit_app, "rv64ui/probe", body, priv=priv), fault)


@pytest.mark.parametrize(
    ("exit_asm", "expected"),
    [
        ("li TESTNUM, 2; RVTEST_PASS", "<<PASS>>\n"),
        ("li TESTNUM, 2; RVTEST_FAIL", "#00000005 <<FAIL>>\n"),
        ("RVTEST_PASS", "#00000000 <<FAIL>>\n"),
    ],
    ids=["pass", "fail", "no-case"],
)
def test_distant_physical_exit(exit_app: Path, exit_asm: str, expected: str) -> None:
    """Place each exit beyond JAL's 1 MiB reach, as in large RVV tests."""
    body = f"""
    la t0, distant_exit
    jr t0
    .space 0x110000
distant_exit:
    {exit_asm}
"""
    assert run_guest(exit_app, "rv64ui/probe", body) == expected


def test_uncompressed_physical_exit(exit_app: Path) -> None:
    """Preserve eight-byte alignment after the exits, as in rv64mi/ma_addr."""
    body = """
    la t0, handler
    andi t0, t0, 7
    li TESTNUM, 2
    .balign 8
    .option norvc
    beqz t0, pass
    RVTEST_FAIL
pass:
    RVTEST_PASS
    .balign 8
handler:
"""
    assert run_guest(exit_app, "rv64ui/probe", body) == "<<PASS>>\n"


@pytest.mark.parametrize(
    "fault", ["none", "handler-fail", "wrong-pc", "no-u", "skip-trap"]
)
def test_machine_scall(exit_app: Path, fault: str) -> None:
    """Exercise the two ECALLs with a handler whose verdict we control."""
    body = f"""
    li TESTNUM, 1
    li a0, 0
    li t0, MSTATUS_MPP
    csrc mstatus, t0
    la t0, do_scall
    csrw mepc, t0
    {"j pass" if fault == "skip-trap" else "mret"}
do_scall:
    {"nop" if fault == "wrong-pc" else ""}
    ecall
    RVTEST_FAIL
    .align 2
    .global mtvec_handler
mtvec_handler:
    {"RVTEST_FAIL" if fault == "handler-fail" else ""}
pass:
    RVTEST_PASS
"""
    uart = run_guest(
        exit_app, "rv64mi/scall", body, mode="M", priv="m" if fault == "no-u" else "msu"
    )
    check_uart(uart, fault)


@pytest.mark.parametrize("fault", ["none", "user-fail", "early-ecall"])
def test_supervisor_exit_relay(exit_app: Path, fault: str) -> None:
    """The supervisor's second exit must not hide a malformed first exit."""
    user_exit = {
        "none": "RVTEST_PASS",
        "user-fail": "RVTEST_FAIL",
        "early-ecall": "li TESTNUM, 1; li a0, 0; li a7, 93; ecall",
    }[fault]
    body = f"""
    la t0, user
    csrw sepc, t0
    sret
user:
    li TESTNUM, 15
    {user_exit}
    .align 2
    .global stvec_handler
stvec_handler:
    RVTEST_PASS
"""
    check_uart(run_guest(exit_app, "rv64si/csr", body, mode="S"), fault)


@pytest.mark.parametrize(
    "fault",
    ["none", "zero", "high-bits", "early-ecall", "early-case", "no-fp", "bad-sum"],
)
def test_virtual_exit(exit_app: Path, fault: str) -> None:
    """Only the labeled, full-width success after the last FP case can pass."""
    header = exit_app / "env_v/riscv_test.h"
    if fault == "zero":
        replace_instruction(header, "li a0, 1", "li a0, 0")
    elif fault == "high-bits":
        replace_instruction(header, "li a0, 1", "li a0, 0x100000001")
    # Keep the first and last IDs of the pinned fadd test. The short
    # path has a nonzero TESTNUM but never checks 1.0f + 1.0f.
    body = f"""
    li TESTNUM, 2
    {"j pass" if fault == "early-case" else ""}
    li TESTNUM, 11
    li t0, 0x3f800000
    fmv.w.x ft0, t0
    fadd.s ft1, ft0, ft0
    fmv.x.w t0, ft1
    li t1, {"0x40000001" if fault == "bad-sum" else "0x40000000"}
    bne t0, t1, fail
    {"li a0, 1; ecall" if fault == "early-ecall" else ""}
pass:
    RVTEST_PASS
fail:
    RVTEST_FAIL
"""
    uart = run_guest(
        exit_app,
        "rv64uf/fadd",
        body,
        env="v",
        mode="UF",
        isa="rv64imac" if fault == "no-fp" else "rv64gc",
    )
    check_uart(uart, fault)
    if fault == "bad-sum":
        assert uart == "#000000000000000b <<FAIL>>\n"
