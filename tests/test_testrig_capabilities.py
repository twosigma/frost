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

"""Check RV64Y register traces and their observations over RVFI-DII."""

import shutil
from pathlib import Path

import pytest

import test_testrig
from test_testrig_vector import _compare_two_sail


def test_capability_traces(tmp_path: Path) -> None:
    """Every trace establishes its own authority and reads the derived fields."""
    generate = test_testrig.capabilities.write_tests
    paths = generate(tmp_path / "first", 10, 42)
    texts = [p.read_text() for p in paths]
    assert len(texts) == 10
    assert texts == [p.read_text() for p in generate(tmp_path / "again", 10, 42)]
    assert texts != [p.read_text() for p in generate(tmp_path / "other", 10, 43)]
    for text in texts:
        lines = text.splitlines()
        assert lines[0] == ".noshrink" and ".shrink" not in lines
        assert int(lines[1].split()[1], 16) & ~0xF80 == 0x03F02073
        assert text.count(".4byte") == text.count(".assert trap == 0")
        for name in (
            "ybndsw",
            "ybndsrw",
            "ybaser",
            "ytopr",
            "ylenr",
            "ypermc",
            "ypermr",
            "yseale",
            "yunseals",
            "ytyper",
            "yhiw",
            "ybld",
            "yhir",
            "ytagr",
        ):
            assert f"# {name} " in text
    for mask in test_testrig.capabilities.PERMISSION_LOSSES.values():
        expected = test_testrig.capabilities.ROOT_PERMS & ~mask
        assert any(f'rd_wdata == {expected:#x} "ypermr ' in text for text in texts)


@pytest.mark.parametrize("vlen", (None, 128))
def test_capability_readbacks(tmp_path: Path, vlen: int | None) -> None:
    """Require the explicit assertions to hold in both Sail configurations."""
    traces = tmp_path / "traces"
    test_testrig.capabilities.write_tests(traces, 10, 42)
    shutil.copy(test_testrig.SAVED_TRACES_DIR / "capability_csrs.S", traces)
    if vlen:
        shutil.copy(test_testrig.VERIF_DIR / "testrig/vector_state_results.S", traces)
    result = _compare_two_sail(tmp_path, traces, vlen, vlen)
    assert result.returncode == 0 and "No Failure" in result.stdout, (
        result.stdout[-2000:] + result.stderr[-2000:]
    )
