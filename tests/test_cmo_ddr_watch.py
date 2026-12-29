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
from types import SimpleNamespace
from typing import Any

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


LINE = 0x81100000
OFFSET = LINE - 0x80000000
ALL = (1 << 64) - 1
IMAGE = bytes(range(64))


def _watch(*, eviction: bool = False, width: int = 64) -> Any:
    watch = watch_module.CmoDdrWatch(None, "svpbmt_cmo_test")
    watch.width = width
    watch.min_windows = 1
    watch.min_evictions = int(eviction)
    watch.plan = [watch_module.Window(LINE, None if eviction else 1, IMAGE, 3)]
    watch.mark((0xCB0C << 48) | ((3 if eviction else 1) << 38) | LINE, 1)
    return watch


@pytest.mark.parametrize("machine", [False, True])
def test_page_freelist_image(monkeypatch: pytest.MonkeyPatch, machine: bool) -> None:
    """The first cleared block holds pointers in the program's address space."""
    flags = "-DCBO_PAGES_OBJ=32ul" + (" -DCBO_PAGES_MMODE" if machine else "")
    monkeypatch.setenv("EXTRA_CFLAGS", flags)
    op = watch_module.page_windows()[0]
    start = 0x82000000 if machine else 0xFFFFFFD802000000
    assert op.line == 0x82000000
    assert op.image == b"".join(
        (start + offset).to_bytes(8, "little") + bytes(24) for offset in (32, 64)
    )


@pytest.mark.parametrize("writes", [0, 1, 2])
def test_eviction_requires_its_marked_writeback(writes: int) -> None:
    """Each marked dirty half needs a B, even after other successful writes."""
    watch = _watch(eviction=True, width=32)
    watch.pair(4, OFFSET + 64, 0, 0xFFFFFFFF, 2)
    watch.response(4, 0, True, 3)
    for index in range(2):
        pos = index * 32
        watch.evict(LINE + pos, 4)
        if index < writes:
            word = int.from_bytes(IMAGE[pos : pos + 32], "little")
            watch.pair(index, OFFSET + pos, word, 0xFFFFFFFF, 5 + index)
    for index in reversed(range(writes)):
        watch.response(index, 0, True, 10 - index)
    if writes == 2:
        watch.mark(0, 11)
        watch.verify()
    else:
        with pytest.raises(AssertionError, match="successful B"):
            watch.mark(0, 11)


def test_missing_eviction_windows_cannot_pass() -> None:
    """Ordinary CMO windows alone cannot satisfy the eviction floor."""
    watch = _watch()
    watch.min_evictions = 1
    watch.request(LINE, 1, 2)
    watch.pair(1, OFFSET, int.from_bytes(IMAGE, "little"), ALL, 3)
    watch.response(1, 0, True, 4)
    watch.complete(5)
    watch.mark(0, 6)
    with pytest.raises(AssertionError, match=r"0 eviction window\(s\) < 1"):
        watch.verify()


@pytest.mark.parametrize(
    "fault", ["late", "failed", "strobe", "data", "id", "same_edge"]
)
def test_write_attempt_cannot_complete_cmo(fault: str) -> None:
    """Neither a stalled or failed B nor a corrupt write can satisfy a clean."""
    watch = _watch()
    watch.request(LINE, 1, 2)
    data = int.from_bytes(IMAGE, "little")
    if fault in ("strobe", "data"):
        with pytest.raises(AssertionError, match="strobes|DDR write"):
            watch.pair(
                7, OFFSET, data ^ (fault == "data"), ALL - (fault == "strobe"), 3
            )
        return
    watch.pair(7, OFFSET, data, ALL, 3)
    if fault in ("failed", "id"):
        with pytest.raises(AssertionError, match="failed B|without a DDR pair"):
            watch.response(
                8 if fault == "id" else 7, 2 if fault == "failed" else 0, True, 4
            )
    else:
        watch.response(7, 0, fault == "same_edge", 4)
        with pytest.raises(AssertionError, match="successful B|late B"):
            watch.complete(4)


def test_marker_alone_cannot_claim_same_line_write() -> None:
    """The marked line must actually be selected for replacement or maintenance."""
    for eviction in (True, False):
        watch = _watch(eviction=eviction)
        watch.evict(LINE + 64, 2)
        with pytest.raises(AssertionError, match="before its CMO or eviction"):
            watch.pair(1, OFFSET, int.from_bytes(IMAGE, "little"), ALL, 3)


class _Signal:
    """A simulator signal that the test sets directly."""

    def __init__(self, value: int = 0, width: int = 1) -> None:
        self.value = value
        self.width = width

    def __len__(self) -> int:
        return self.width


class _Edge:
    """One clock edge: suspend the watcher until the test resumes it."""

    def __await__(self) -> Any:
        yield


def test_marker_left_by_the_last_run_is_ignored_until_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next run is cleared while reset has yet to reach the hart."""
    monkeypatch.setenv("EXTRA_CFLAGS", "-DCBO_PAGES_CHECK_DDR")
    monkeypatch.setattr(watch_module, "RisingEdge", lambda clock: _Edge())
    monkeypatch.setattr(watch_module, "get_sim_time", lambda: 0)
    sscratch, reset = _Signal(), _Signal()
    # The handles that run_cpu reads. Everything but the two above stays idle.
    cache = SimpleNamespace(
        i_rst=reset,
        i_cmo_valid=_Signal(),
        o_cmo_ready=_Signal(),
        o_cmo_done=_Signal(),
    )
    home = SimpleNamespace(array_response=_Signal(), o_mem_req_valid=_Signal())
    cluster = SimpleNamespace(
        i_coherent_d=_Signal(width=344),
        i_coherent_d_valid=_Signal(),
        gen_coherent_tier=SimpleNamespace(home=home),
    )
    csr_file = SimpleNamespace(sscratch=sscratch)
    hart = SimpleNamespace(
        cpu_inst=SimpleNamespace(csr_file_inst=csr_file),
        gen_coherent_tier=SimpleNamespace(hart_cache=cache),
    )
    cpu = SimpleNamespace(hart=hart, cluster_memory=cluster)
    dut = SimpleNamespace(cpu_and_memory_subsystem=SimpleNamespace(cpu=cpu))
    watch = watch_module.CmoDdrWatch(dut, "cbo_zero_pages")
    observer = watch.run_cpu(None)
    observer.send(None)

    def edge(in_reset: int, marker: int) -> None:
        reset.value, sscratch.value = in_reset, marker
        observer.send(None)

    edge(1, 0)
    edge(0, 0)
    watch.clear()
    # The last run's final loop still holds its last image marker.
    edge(0, (0xCB0D << 48) | (len(watch.images) - 1))
    edge(1, 0)
    edge(0, 0)
    first = watch.plan[0]
    edge(0, (0xCB0C << 48) | (first.expectation << 38) | first.line)
    assert watch.current == first


def test_prior_same_line_b_is_not_the_required_response() -> None:
    """An old response at the right address cannot pay for a new transaction."""
    watch = _watch()
    watch.clear()
    watch.pair(0, OFFSET, 0, ALL, 1)
    watch.mark((0xCB0C << 48) | (1 << 38) | LINE, 2)
    watch.request(LINE, 1, 3)
    watch.pair(1, OFFSET, int.from_bytes(IMAGE, "little"), ALL, 4)
    watch.response(0, 0, True, 5)
    with pytest.raises(AssertionError, match="successful B"):
        watch.complete(6)


def test_w_first_and_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pair old W with the first AW, then discard an unpaired W across reset."""
    monkeypatch.setattr(watch_module, "get_sim_time", lambda: 4)
    pins = SimpleNamespace(
        **{
            name: SimpleNamespace(value=value)
            for name, value in {
                "i_rst": 0,
                "i_axi_awvalid": 0,
                "o_axi_awready": 1,
                "i_axi_awid": 1,
                "i_axi_awaddr": OFFSET,
                "i_axi_wvalid": 1,
                "o_axi_wready": 1,
                "i_axi_wdata": 0x55,
                "i_axi_wstrb": ALL,
            }.items()
        }
    )
    pairs = watch_module.WritePairs()
    assert pairs.sample(pins) is None
    pins.i_axi_awvalid.value = 1
    pins.i_axi_wdata.value = 0xAA
    assert pairs.sample(pins) == (1, OFFSET, 0x55, ALL, 4)
    pins.i_rst.value = 1
    assert pairs.sample(pins) is None
    pins.i_rst.value = pins.i_axi_wvalid.value = 0
    assert pairs.sample(pins) is None
    pins.i_axi_awvalid.value = 0
    pins.i_axi_wvalid.value = 1
    pins.i_axi_wdata.value = 0x33
    assert pairs.sample(pins) == (1, OFFSET, 0x33, ALL, 4)


EVICTION_CASES = (
    ("svpbmt_cmo_test", 2 * 1024**2, 9),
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


def test_svpbmt_windows_expect_inval_writeback() -> None:
    """Every cbo.inval window writes back dirty bytes, including NC, IO and DMA."""
    windows = watch_module.svpbmt_windows()
    assert len(windows) == 30
    assert all(w.kind in (1, 2) and w.expectation == 1 for w in windows[:21])
    assert all(w.kind == 2 and w.dirty for w in windows[18:21])
    assert all(w.kind is None and w.expectation == 3 for w in windows[21:])


def test_home_grant_requires_completed_ddr_write() -> None:
    """Reject a CMO grant before B and a mismatched writeback image."""
    watch = _watch()
    watch.request(LINE, 1, 2)
    watch.home_request = (4, LINE)
    data = int.from_bytes(IMAGE, "little")
    with pytest.raises(AssertionError):
        watch.home_write(LINE, ALL - 1, data)
    watch.home_write(LINE, ALL, data)
    watch.pair(7, OFFSET, data, ALL, 3)
    packet = (4, 4, 1, LINE, 0, 0, 0)
    with pytest.raises(AssertionError, match="successful B"):
        watch.grant(packet, 4)
    watch.response(7, 0, True, 5)
    watch.grant(packet, 6)
    watch.complete(7)
    watch.mark(0, 8)
    watch.verify()
