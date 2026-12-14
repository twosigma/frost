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

"""Eviction coverage must fail when the marked line never reaches DDR."""

import importlib
import logging
from pathlib import Path
import shlex
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "verif") not in sys.path:
    sys.path.insert(0, str(ROOT / "verif"))
watch_module = importlib.import_module("cocotb_tests.cache.cmo_ddr_watch")


@pytest.fixture(autouse=True)
def watcher_logger(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide the logger normally installed when cocotb starts a simulator."""
    monkeypatch.setattr(
        watch_module.cocotb,
        "log",
        logging.getLogger("cmo_ddr_watch_test"),
        raising=False,
    )


@pytest.mark.parametrize("writes", [0, 1, 2])
def test_eviction_requires_its_marked_writeback(writes: int) -> None:
    """Other successful windows cannot mask a missing eviction write-back."""
    watch = watch_module.CmoDdrWatch.__new__(watch_module.CmoDdrWatch)
    watch.clear()
    watch.min_windows = 2
    watch.min_evictions = 1
    watch.windows = [[0, 1, 0x81100000, 1], [1, 3, 0x82000000, writes]]
    if writes:
        watch.verify()
    else:
        with pytest.raises(AssertionError, match="expected eviction write-back, 0"):
            watch.verify()


def test_missing_eviction_windows_cannot_pass() -> None:
    """Ordinary CMO windows alone cannot satisfy the eviction floor."""
    watch = watch_module.CmoDdrWatch.__new__(watch_module.CmoDdrWatch)
    watch.clear()
    watch.min_windows = 1
    watch.min_evictions = 1
    watch.windows = [[0, 1, 0x81100000, 1]]
    with pytest.raises(AssertionError, match=r"0 eviction window\(s\) < 1"):
        watch.verify()


EVICTION_CASES = (
    ("svpbmt_cmo_test", 2 * 1024**2, 9),
    ("svpbmt_cmo_test_inval_flush", 2 * 1024**2, 9),
    ("cbo_zero_pages", 2 * 1024**2, 32),
    ("cbo_zero_pages_link1", 2 * 1024**2, 32),
    ("cbo_zero_pages_board", 4 * 1024**2, 32),
    ("cbo_zero_pages_board_ddr", 4 * 1024**2, 12),
    ("cbo_zero_pages_thrash", 4 * 1024**2, 8),
    ("cbo_zero_pages_thrash_sync", 2 * 1024**2, 8),
)


def test_every_eviction_program_variant_has_a_floor() -> None:
    """A new variant must declare its write-back floor and cache geometry."""
    from test_run_cocotb import TEST_REGISTRY

    registered = {
        name
        for name, config in TEST_REGISTRY.items()
        if config.app_name in {"svpbmt_cmo_test", "cbo_zero_pages"}
    }
    assert registered == {name for name, _, _ in EVICTION_CASES}


@pytest.mark.parametrize("name, cache_bytes, evictions", EVICTION_CASES)
def test_eviction_program_geometry_and_floor(
    name: str, cache_bytes: int, evictions: int
) -> None:
    """The program's collision geometry must match the instantiated L2."""
    from test_run_cocotb import TEST_REGISTRY

    config = TEST_REGISTRY[name]
    env = dict(config.extra_env)
    assert env["FROST_CMO_DDR_CHECK"] == "1"
    assert int(env["FROST_CMO_DDR_MIN_EVICTIONS"]) == evictions
    assert int(env.get("FROST_L2_CACHE_BYTES", 2 * 1024**2)) == cache_bytes
    if config.app_name == "cbo_zero_pages":
        aliases = next(
            (
                int(flag.split("=", 1)[1])
                for flag in shlex.split(env.get("EXTRA_CFLAGS", ""))
                if flag.startswith("-DCBO_PAGES_ALIAS=")
            ),
            8,
        )
        assert aliases >= 8
    rtl_capacity = next(
        (
            int(arg.split("=", 1)[1])
            for arg in config.verilator_extra_args
            if arg.startswith("-GL2_CACHE_BYTES=")
        ),
        2 * 1024**2,
    )
    assert rtl_capacity == cache_bytes


@pytest.mark.parametrize("cache_bytes", [2 * 1024**2, 4 * 1024**2])
def test_cbo_zero_pages_l1d_evict_region_disjoint_from_l2_data_sets(
    cache_bytes: int,
) -> None:
    """L1D drain reads must share the L1D set without colliding in the hashed L2."""
    l2_index = importlib.import_module("cocotb_tests.cache.l2_index")
    source = (ROOT / "sw/apps/cbo_zero_pages/main.c").read_text()
    constants: dict[str, int] = {}
    for macro in ("DATA_BASE", "L1D_EVICT_BASE"):
        prefix = f"#define {macro} "
        line = next(entry for entry in source.splitlines() if entry.startswith(prefix))
        constants[macro] = int(line.split()[2].rstrip("ulUL"), 0)

    data_base = constants["DATA_BASE"]
    evict_base = constants["L1D_EVICT_BASE"]
    l1d_way_bytes = 32 * 1024
    page_bytes = 4096
    data_sets = {
        l2_index.l2_set(data_base + round_index * page_bytes, cache_bytes)
        for round_index in range(16)
    }
    for round_index in range(16):
        pa = data_base + round_index * page_bytes
        set_off = pa & (l1d_way_bytes - 1)
        for step in range(8):
            for sector in (0, 32):
                evict_addr = evict_base + step * l1d_way_bytes + set_off + sector
                assert (evict_addr & (l1d_way_bytes - 1)) == (
                    (pa + sector) & (l1d_way_bytes - 1)
                )
                assert l2_index.l2_set(evict_addr, cache_bytes) not in data_sets


def test_independent_axi_channels_and_cmo_deadline() -> None:
    """W first, interleaved IDs and a grant before B exercise separate debts."""
    watch = watch_module.CmoDdrWatch.__new__(watch_module.CmoDdrWatch)
    watch.clear()
    line = 0x81100000
    mask = (1 << 64) - 1
    watch.mark((0xCB0C << 48) | (1 << 38) | line)
    watch.cmo = watch_module.Demand(11, 112, line, 0, 0, 0, 0)
    watch.writeback(line, mask, watch.expected)
    watch.beat(watch.expected, mask, 1)
    watch.address(7, line, 0, 6)
    watch.address(8, line + 64, 0, 6)
    watch.beat(0, mask, 1)
    watch.response(8, 0)
    grant = (4, 112, 1, line, 0, 0)
    with pytest.raises(AssertionError, match="before B"):
        watch.grant(grant)
    with pytest.raises(AssertionError):
        watch.response(7, 2)
    watch.response(7, 0)
    watch.grant(grant)
    watch.mark(0)
    watch.min_windows, watch.min_evictions = 1, 0
    watch.verify()
    with pytest.raises(AssertionError):
        watch.response(7, 0)
    watch.beat(0, mask, 1)
    with pytest.raises(AssertionError):
        watch.verify()


def test_eviction_requires_full_correct_transfer() -> None:
    """Wrong shape, lost bytes, unrelated causes and a late B all fail."""
    watch = watch_module.CmoDdrWatch.__new__(watch_module.CmoDdrWatch)
    watch.clear()
    line = 0x82000000
    mask = (1 << 64) - 1
    watch.mark((0xCB0C << 48) | (3 << 38) | line)
    with pytest.raises(AssertionError):
        watch.address(2, line, 1, 6)
    with pytest.raises(AssertionError):
        watch.beat(0, 0, 1)
    with pytest.raises(AssertionError):
        watch.writeback(line, mask, watch.expected ^ 1)
    watch.cmo = watch_module.Demand(12, 112, line, 0, 0, 0, 0)
    with pytest.raises(AssertionError):
        watch.writeback(line, mask, watch.expected)
    watch.cmo = None
    watch.writeback(line, mask, watch.expected)
    watch.address(2, line, 0, 6)
    with pytest.raises(AssertionError):
        watch.beat(watch.expected ^ 1, mask, 1)
    with pytest.raises(AssertionError):
        watch.mark(0)
