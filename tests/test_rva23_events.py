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

"""Guard the oracles behind the code-publication and block-ownership benches.

The benches (test_rva23_parcel_edges.py and test_rva23_alias_device.py) only
run through ./scripts/frost.py cocotb, so the claims they make live in
verif/cocotb_tests/integration/rva23_events.py. Check the selected cases
and feed the oracles both correct and deliberately broken observations. A rewrite
that stops rejecting a hybrid parcel, a wrapped strobe, a masked event stream
or a misbinned race fails in the fast tests before it can weaken a CLI run.
"""

from itertools import product
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))
from cocotb_tests.integration import rva23_events as ev
from config import RVY_TAG_TABLE
from encoders.compressed_encode import enc_c_j, enc_c_jr, enc_c_li
from encoders.instruction_encode import enc_j

# Independent endpoints for 1 GiB DDR. The internal table occupies the top 8 MiB.
LIMIT = 0xBF80_0000 if RVY_TAG_TABLE else 0xC000_0000
LAST_PAGE = 0x3F7FF if RVY_TAG_TABLE else 0x3FFFF
LAST_BLOCK = 0xFDFFFF if RVY_TAG_TABLE else 0xFFFFFF

FULL = ev.selection(full=True)
BOUNDED = ev.selection()
BENCH = (
    Path(__file__).resolve().parents[1]
    / "verif/cocotb_tests/integration/test_rva23_parcel_edges.py"
)


def rotl32(value: int, count: int) -> int:
    """Rotate a 32-bit mask, the shape of a strobe that wrapped its sector."""
    count %= 32
    return (value << count | value >> (32 - count)) & 0xFFFF_FFFF


# ------------------------------------------------------------------ encodings


def test_encoders_match_the_instruction_encoders() -> None:
    """C.J, C.LI, C.JR and JAL agree with the repository encoders and decode back."""
    for offset in range(-2048, 2048, 2):
        assert ev.c_j(offset) == enc_c_j(offset), offset
        assert ev.decode_c_j(ev.c_j(offset)) == offset
    for rd in (10, 11, 12):
        for imm in (-32, -9, 3, 21, 31):
            assert ev.c_li(rd, imm) == enc_c_li(rd, imm)
    assert ev.c_jr(1) == enc_c_jr(1)
    for rd in (5, 6):
        for offset in (2, -2, 128, -128, 324, -324, 1 << 19, -(1 << 19)):
            assert ev.jal(rd, offset) == enc_j(rd, offset)
            assert ev.decode_jal(ev.jal(rd, offset)) == (rd, offset)
    assert ev.decode_c_j(ev.c_li(10, 1)) is None
    assert ev.decode_jal(ev.c_li(10, 1)) is None


@pytest.mark.parametrize("offset", [1, 2048, -2050, 3])
def test_c_j_rejects_unencodable_offsets(offset: int) -> None:
    """An odd or out-of-range C.J offset is refused rather than truncated."""
    with pytest.raises(AssertionError):
        ev.c_j(offset)


# --------------------------------------------------------------- case selection


def test_sets_and_case_counts() -> None:
    """Both sweeps must visit every requested combination exactly once."""
    assert ev.BASE == 0x8000_0000 and ev.END == LIMIT
    assert ev.APERTURE == (0x3F80_0000 if RVY_TAG_TABLE else 0x4000_0000)
    assert (ev.PAGE, ev.BLOCK, ev.SECTOR) == (4096, 64, 32)
    assert len(ev.SITES) == 13
    assert (len(ev.PAGES), len(ev.BLOCKS)) == ((26, 32) if RVY_TAG_TABLE else (38, 50))
    # All one-hot indices fit. A one-clear index must leave at least
    # 2048 pages or 131072 blocks above it when the table is present.
    full_pages = {0, LAST_PAGE} | {1 << k for k in range(18)}
    page_bit = 11 if RVY_TAG_TABLE else 0
    full_pages.update(0x3FFFF - (1 << k) for k in range(page_bit, 18))
    full_blocks = {0, LAST_BLOCK} | {1 << k for k in range(24)}
    block_bit = 17 if RVY_TAG_TABLE else 0
    full_blocks.update(0xFFFFFF - (1 << k) for k in range(block_bit, 24))
    assert set(ev.PAGES) == full_pages and set(ev.BLOCKS) == full_blocks
    counts = (338, 676, 512) if RVY_TAG_TABLE else (494, 988, 800)
    assert (len(FULL["sites"]), FULL["races"], len(FULL["cbo"])) == counts
    assert (len(BOUNDED["sites"]), BOUNDED["races"], len(BOUNDED["cbo"])) == (
        52,
        104,
        64,
    )
    # A repeated page or block can preserve all the counts above.
    for plan, pages, blocks in (
        (FULL, full_pages, full_blocks),
        (
            BOUNDED,
            {0, 0x1FFFF, 0x20000, LAST_PAGE},
            {0, 0x7FFFFF, 0x800000, LAST_BLOCK},
        ),
    ):
        assert sorted(plan["pages"]) == sorted(pages)
        assert sorted(plan["blocks"]) == sorted(blocks)
        expected_sites = {
            (page, offset, width)
            for page in pages
            for width, offsets in (
                (2, (0, 2, 30, 32, 62, 64, 4094)),
                (4, (0, 28, 32, 60, 64, 4092)),
            )
            for offset in offsets
        }
        assert {(s.page, s.offset, s.width) for s in plan["sites"]} == expected_sites
        assert set(plan["cbo"]) == set(
            product(blocks, ("inval", "clean", "flush", "zero"), (0, 31, 32, 63))
        )
        assert len(plan["doorbell"]) == 4
        assert set(plan["doorbell"]) == {
            (direction, payload, payload + 64)
            for direction in ("cpu_to_peer", "peer_to_cpu")
            for payload in (0x8000_0000, LIMIT - 128)
        }


def test_sites_are_aligned_inside_one_sector_and_page() -> None:
    """Every site is naturally aligned, never crosses a sector, and sits in the aperture."""
    for site in FULL["sites"]:
        assert site.pc % site.width == 0
        assert site.lane + site.width <= ev.SECTOR
        assert ev.BASE <= site.pc and site.pc + site.width <= ev.END
        assert site.sector <= site.pc < site.sector + ev.SECTOR
    lanes = {(s.width, s.lane) for s in BOUNDED["sites"]}
    assert (2, 30) in lanes and (4, 28) in lanes and (2, 0) in lanes and (4, 0) in lanes
    last = ev.Site(LAST_PAGE, 4094, 2)
    assert last.pc == LIMIT - 2 and last.sector == LIMIT - 32
    assert ev.Site(LAST_PAGE, 4092, 4).pc == LIMIT - 4


@pytest.mark.parametrize("width", [2, 4])
def test_site_offset_stays_within_its_page(width: int) -> None:
    """A negative aligned offset can still land inside the physical aperture."""
    for page in (0, 1, LAST_PAGE):
        start = 0x8000_0000 + page * 4096
        assert ev.Site(page, 0, width).pc == start
        assert ev.Site(page, 4096 - width, width).pc == start + 4096 - width
        for offset in (-width, -4096, 4096):
            with pytest.raises(AssertionError, match="parcel offset outside page"):
                ev.Site(page, offset, width)


def test_every_site_image_is_distinguishable() -> None:
    """Old and new parcels differ in every byte lane, and neither mixture is either."""
    for site in FULL["sites"]:
        ev.check_images(site)
        # Pads, guard and parcel never overlap and stay in the aperture.
        old, new = site.bytes_at("old"), site.bytes_at("new")
        assert len(old) == len(new) == site.width + 2 + 8
        assert old.keys() == new.keys()
        changed = {a for a in old if old[a] != new[a]}
        assert changed == set(range(site.pc, site.pc + site.width))
        assert all(ev.BASE <= a < ev.END for a in old)


def test_image_rejection_controls() -> None:
    """A parcel whose halves or bytes coincide would hide a half-written image."""
    site = ev.Site(5, 0, 4)
    old, new = site.image("old"), site.image("new")
    assert ev.classify(old, old, new) == "old" and ev.classify(new, old, new) == "new"
    assert ev.classify(old[:2] + new[2:], old, new) == "hybrid"
    assert ev.classify(new[:1] + old[1:], old, new) == "hybrid"
    half = ev.Site(5, 2, 2)
    old, new = half.image("old"), half.image("new")
    assert ev.classify(old[:1] + new[1:], old, new) == "hybrid"
    assert ev.classify(new[:1] + old[1:], old, new) == "hybrid"
    with pytest.raises(AssertionError):
        ev.classify(b"\x00", old, new)
    with pytest.raises(AssertionError):
        ev.Site(0, 2, 4)
    for page in (LAST_PAGE + 1, 0x40000, -1):
        with pytest.raises(AssertionError):
            ev.Site(page, 0, 2)
    with pytest.raises(AssertionError):
        ev.Site(0, 4094, 4)


def test_sector_sets_cover_site_guard_and_both_pads() -> None:
    """Read-back covers every sector that holds a byte of the neighbourhood."""
    site = ev.Site(LAST_PAGE, 4094, 2)
    assert site.sectors() == [LIMIT - 352, LIMIT - 160, LIMIT - 128, LIMIT - 32]
    first = ev.Site(0, 0, 4)
    assert first.sectors() == [0x8000_0000, 0x8000_0080, 0x8000_0140]
    for site in FULL["sites"]:
        for a in site.bytes_at("old"):
            assert a & ~31 in site.sectors()


# ------------------------------------------------------------------- strobes


def test_strobe_values_at_both_ends() -> None:
    """The strobe is ((1 << width) - 1) << (PA & 31) and never wraps the sector."""
    assert ev.strobe(2, 0x8000_0000) == 0x3
    assert ev.strobe(4, 0x8000_0000) == 0xF
    assert ev.strobe(2, 0x8000_001E) == 0xC000_0000
    assert ev.strobe(4, 0x8000_001C) == 0xF000_0000
    assert ev.strobe(2, LIMIT - 2) == 0xC000_0000
    assert ev.strobe(4, LIMIT - 4) == 0xF000_0000
    assert ev.strobe(4, LIMIT - 32) == 0xF
    for site in FULL["sites"]:
        assert site.strobe == ((1 << site.width) - 1) << (site.pc & 31)
        assert site.strobe < 1 << 32
        ev.check_strobe(site.width, site.pc, site.strobe)


def test_wrapped_and_shifted_strobes_are_rejected() -> None:
    """A final-sector strobe that wrapped, widened or slid fails for every site."""
    for site in FULL["sites"]:
        good = site.strobe
        for bad in (
            rotl32(good, site.width),
            good << 1 & 0xFFFF_FFFF,
            good >> 1,
            good << 32,
            good | good << site.width,
            (good << site.width) & 0xFFFF_FFFF,
        ):
            if bad == good:
                continue
            with pytest.raises(AssertionError):
                ev.check_strobe(site.width, site.pc, bad)
    # The concrete wrap of the last halfword: bytes 30 and 31 become bytes 0 and 1.
    with pytest.raises(AssertionError):
        ev.check_strobe(2, LIMIT - 2, 0x0000_0003)
    with pytest.raises(AssertionError):
        ev.check_strobe(4, LIMIT - 4, 0x0000_000F)
    with pytest.raises(AssertionError):
        ev.check_strobe(2, LIMIT - 2, 0x3_0000_0000)


@pytest.mark.parametrize(
    "width,address",
    [
        (4, LIMIT - 2),
        (4, 0x8000_001E),
        (2, 0x8000_0001),
        (8, 0x8000_001C),
        (3, 0x8000_0000),
    ],
)
def test_strobe_refuses_wrapping_or_unaligned_writes(width: int, address: int) -> None:
    """The model itself will not produce a write that crosses a sector or is misaligned."""
    with pytest.raises(AssertionError):
        ev.strobe(width, address)


# ---------------------------------------------------------------- call oracle


def trace(site: ev.Site, kinds: list[str]) -> tuple[list[ev.Fill], list[str]]:
    """Build the fetches and landing pads for a list of fetched parcel classes."""
    fills = [ev.Fill(10 * i, 10 * i + 5, site.image(k)) for i, k in enumerate(kinds)]
    return fills, list(kinds)


def hybrid(site: ev.Site) -> bytes:
    """Half of the old parcel and half of the new one."""
    old, new = site.image("old"), site.image("new")
    half = site.width // 2
    return old[:half] + new[half:]


ROUNDS = ev.rounds(0)  # write new, then write old


def test_rounds_alternate_and_rotate_phases() -> None:
    """Each site is replaced in both directions, with the acceptance phase rotating."""
    assert [r.replacement for r in ev.rounds(0)] == ["new", "old"]
    seen = set()
    for index in range(4):
        new, old = ev.rounds(index)
        assert old.phase == (new.phase + 2) % 4
        seen.add(new.phase)
    assert seen == {0, 1, 2, 3}


@pytest.mark.parametrize("raced_one", ["old", "new"])
@pytest.mark.parametrize("raced_two", ["old", "new"])
def test_valid_publication_orders_pass(raced_one: str, raced_two: str) -> None:
    """A raced fetch may see either whole parcel, but never anything else."""
    for site in BOUNDED["sites"]:
        fills, pads = trace(site, ["old", raced_one, "new", raced_two, "old"])
        assert ev.check_calls(site, fills, pads, ROUNDS, [3, 4]) == [
            "old",
            raced_one,
            "new",
            raced_two,
            "old",
        ]


def test_hybrid_parcels_are_rejected_wherever_they_appear() -> None:
    """A mixed parcel fails even when the landing pad that it reaches is valid."""
    for site in BOUNDED["sites"]:
        mixed = hybrid(site)
        assert ev.classify(mixed, site.image("old"), site.image("new")) == "hybrid"
        for call in range(5):
            for pad in ("old", "new"):
                kinds = ["old", "new", "new", "old", "old"]
                fills, pads = trace(site, kinds)
                fills[call].parcel = mixed
                pads[call] = pad
                with pytest.raises(AssertionError, match="hybrid"):
                    ev.check_calls(site, fills, pads, ROUNDS, [3, 4])
        with pytest.raises(AssertionError, match="hybrid"):
            ev.check_no_hybrid(site, [ev.Fill(1, 2, mixed)])
        ev.check_no_hybrid(site, [ev.Fill(1, 2, site.image("old"))])


def test_stale_or_early_fetches_are_rejected() -> None:
    """Calls after completion and FENCE.I see the replacement, and the warm call the original."""
    site = ev.Site(0x1FFFF, 28, 4)
    stale_after_sync = ["old", "new", "old", "old", "old"]
    fills, pads = trace(site, stale_after_sync)
    with pytest.raises(AssertionError, match="synchronized call 2"):
        ev.check_calls(site, fills, pads, ROUNDS, [3, 4])
    stale_second = ["old", "new", "new", "new", "new"]
    fills, pads = trace(site, stale_second)
    with pytest.raises(AssertionError, match="synchronized call 4"):
        ev.check_calls(site, fills, pads, ROUNDS, [3, 4])
    fills, pads = trace(site, ["new", "new", "new", "old", "old"])
    with pytest.raises(AssertionError, match="warm call"):
        ev.check_calls(site, fills, pads, ROUNDS, [3, 4])


def test_landing_pad_must_follow_the_fetched_parcel() -> None:
    """Executing the old pad after fetching the new parcel is a failure."""
    site = ev.Site(0x20000, 2, 2)
    kinds = ["old", "new", "new", "old", "old"]
    for call in range(5):
        fills, pads = trace(site, kinds)
        pads[call] = "new" if kinds[call] == "old" else "old"
        with pytest.raises(AssertionError, match="landed on"):
            ev.check_calls(site, fills, pads, ROUNDS, [3, 4])


def test_missing_calls_or_writers_are_rejected() -> None:
    """The count of fetches, pads and accepted writes must match the rounds exactly."""
    site = ev.Site(0, 32, 4)
    kinds = ["old", "new", "new", "old", "old"]
    fills, pads = trace(site, kinds)
    with pytest.raises(AssertionError, match="fetches"):
        ev.check_calls(site, fills[:-1], pads[:-1], ROUNDS, [3, 4])
    with pytest.raises(AssertionError, match="landing pads"):
        ev.check_calls(site, fills, pads[:-1], ROUNDS, [3, 4])
    with pytest.raises(AssertionError):
        ev.check_calls(site, fills, pads, ROUNDS, [3])


def test_assign_fills_picks_the_fetch_that_supplied_each_retirement() -> None:
    """The last fetch before each retirement is used and extra fetches are counted."""
    site = ev.Site(3, 0, 2)
    fills = [
        ev.Fill(10, 15, b"a"),
        ev.Fill(20, 25, b"b"),
        ev.Fill(30, 35, b"c"),
        ev.Fill(40, 45, b"d"),
    ]
    chosen, extra = ev.assign_fills(fills, [16, 46])
    assert [f.parcel for f in chosen] == [b"a", b"d"] and extra == 2
    chosen, extra = ev.assign_fills(fills[:2], [16, 26])
    assert [f.parcel for f in chosen] == [b"a", b"b"] and extra == 0
    assert site.width == 2
    with pytest.raises(AssertionError, match="without a fetch"):
        ev.assign_fills(fills, [16, 18])
    with pytest.raises(AssertionError, match="without a fetch"):
        ev.assign_fills([], [16])
    # A response after the retirement is not that call's fetch.
    with pytest.raises(AssertionError, match="without a fetch"):
        ev.assign_fills([ev.Fill(10, 20, b"a")], [15])


def test_final_image_check_covers_guards_and_pads() -> None:
    """The read-back compares whole sectors, so a stray byte beside the site is caught."""
    for site in BOUNDED["sites"]:
        for final in ("old", "new"):
            model = site.bytes_at(final)
            sectors = {
                base: bytes(model.get(base + i, 0) for i in range(32))
                for base in site.sectors()
            }
            ev.check_sectors(site, final, sectors)
            other = "new" if final == "old" else "old"
            with pytest.raises(AssertionError):
                ev.check_sectors(site, other, sectors)
            # Flip the last byte of the sector holding the site.
            base = site.sector
            damaged = dict(sectors)
            damaged[base] = damaged[base][:-1] + bytes([damaged[base][-1] ^ 0x80])
            with pytest.raises(AssertionError):
                ev.check_sectors(site, final, damaged)
            # A read-back that omits a sector of the neighbourhood is not complete.
            missing = dict(sectors)
            missing.pop(site.sectors()[-1])
            with pytest.raises(AssertionError):
                ev.check_sectors(site, final, missing)


def test_axi_window_rejects_wrapped_and_far_addresses() -> None:
    """The bench may only touch devices, its boot page and the site neighbourhood."""
    boot = 0x8123_4000
    site = ev.Site(LAST_PAGE, 4094, 2)
    for address in (LIMIT - 64, 0x4000_0000, 0x4FFF_FFFF, 0x8123_4040, LIMIT - 512):
        assert ev.allowed_axi(site, boot, address), hex(address)
    for address in (0x8000_0000, 0x5000_0000, 0x9000_0000, 0x3FFF_FFFF):
        assert not ev.allowed_axi(site, boot, address), hex(address)
    low = ev.Site(0, 0, 2)
    assert not ev.allowed_axi(low, boot, LIMIT - 32)
    assert ev.allowed_axi(low, boot, 0x8000_0100)
    for address in (LIMIT, 0xC000_0000, 0x7FFF_FFFF):
        assert not ev.in_range(address)
        assert not ev.allowed_axi(site, boot, address)
    assert ev.in_range(0x8000_0000) and ev.in_range(LIMIT - 1)
    assert ev.in_range(0x4000_0000)
    assert not ev.in_range(0x5000_0000)


def test_stale_target_is_a_line_near_an_earlier_site_only() -> None:
    """A read away from this site passes only just after a site that ran before."""
    first = ev.Site(0, 0, 2)  # parcel at 0x80000000
    last = ev.Site(LAST_PAGE, 4094, 2)
    assert not ev.stale_target([], 0x8000_0000), "the first site has no history"
    assert not ev.stale_target([], LIMIT - 64)
    history = [first, last]
    # The line holding the call target and up to PREFETCH_LINES lines after it.
    reach = ev.PREFETCH_LINES * ev.BLOCK
    for address in (
        0x8000_0000,
        0x8000_001F,
        0x8000_0040,
        0x8000_0080,
        0x8000_0000 + reach,
        0x8000_0000 + reach + 0x3F,
        LIMIT - 64,
        LIMIT - 1,
    ):
        assert ev.stale_target(history, address), hex(address)
    # The line before a target, one line past the reach, other pages and the
    # end of the aperture are unexplained, so a truncated or wrapped address fails.
    for address in (
        0x8000_0000 + reach + ev.BLOCK,
        0x8000_1000,
        LIMIT - 128,
        LIMIT,
        LIMIT + 64,
        0xC000_0000,
        0xC000_0040,
        0xA000_0000,
        0x7FFF_FFC0,
    ):
        assert not ev.stale_target(history, address), hex(address)
    # Only sites that ran before count.
    assert not ev.stale_target([first], LIMIT - 64)
    assert ev.stale_target([last], LIMIT - 64)
    # The distance is the smallest number of lines past any earlier call target.
    assert ev.stale_distance([], 0x8000_0000) is None
    assert ev.stale_distance(history, LIMIT) is None
    assert ev.stale_distance(history, 0xC000_0000) is None
    assert ev.stale_distance(history, 0x7FFF_FFC0) is None
    assert ev.stale_distance(history, 0x8000_0000) == 0
    assert ev.stale_distance(history, 0x8000_0080) == 2
    assert ev.stale_distance(history, LIMIT - 1) == 0
    assert ev.stale_distance([first], LIMIT - 64) == LAST_BLOCK
    near = ev.Site(0, 0x40, 2)  # parcel at 0x80000040
    assert ev.stale_distance([first, near], 0x8000_00C0) == 2
    assert ev.stale_distance([near, first], 0x8000_0000) == 0


# ------------------------------------------------------------------ race bins


def test_race_bins_separate_overlap_from_misses() -> None:
    """Only IF accept <= writer accept < fill counts as an overlap witness."""
    bins = ev.RaceBins()
    assert bins.record("same cycle", 10, 10, 20) == "overlap"
    assert bins.record("last cycle", 10, 19, 20) == "overlap"
    assert bins.record("writer first", 10, 9, 20) == "writer_first"
    assert bins.record("fill first", 10, 20, 20) == "fill_first"
    assert bins.record("long after", 10, 90, 20) == "fill_first"
    assert dict(bins.counts) == {"overlap": 2, "writer_first": 1, "fill_first": 2}
    assert [m[0] for m in bins.misses] == ["writer first", "fill first", "long after"]
    ev.require_overlap(bins, 2)
    with pytest.raises(AssertionError, match="no overlap witness"):
        ev.require_overlap(bins, 3)


def test_masked_or_empty_event_streams_fail_the_witness() -> None:
    """An observation stream with its writer accepts masked or absent cannot pass."""
    empty = ev.RaceBins()
    with pytest.raises(AssertionError, match="no overlap witness"):
        ev.require_overlap(empty)
    masked = ev.RaceBins()
    for i in range(16):
        masked.record(
            f"masked {i}", 100 + 7 * i, 0, 110 + 7 * i
        )  # writer cycle forced to 0
    assert masked.counts["overlap"] == 0 and len(masked.misses) == 16
    with pytest.raises(AssertionError, match="no overlap witness"):
        ev.require_overlap(masked)
    late = ev.RaceBins()
    for i in range(16):
        late.record(
            f"late {i}", 100 + 7 * i, 10**6, 110 + 7 * i
        )  # accept after every fill
    with pytest.raises(AssertionError, match="no overlap witness"):
        ev.require_overlap(late)
    # One real witness among many misses is enough and the misses stay visible.
    late.record("real", 5, 6, 9)
    ev.require_overlap(late)
    assert len(late.misses) == 16 and late.counts["overlap"] == 1


def test_id_queues_are_bounded_and_ordered() -> None:
    """Per-ID histories hold at most their depth, complete in order and reject strays."""
    queues = ev.IdQueues(depth=2)
    queues.accept(1, 5, 0x8000_0000)
    queues.accept(1, 6, 0x8000_0020)
    with pytest.raises(AssertionError, match="outstanding"):
        queues.accept(1, 7, 0x8000_0040)
    queues.accept(2, 8, 0x8000_0060)
    assert queues.outstanding() == 3
    assert queues.complete(1) == (5, 0x8000_0000)
    assert queues.complete(2) == (8, 0x8000_0060)
    assert queues.complete(1) == (6, 0x8000_0020)
    assert queues.outstanding() == 0
    with pytest.raises(AssertionError, match="without a request"):
        queues.complete(1)
    with pytest.raises(AssertionError, match="without a request"):
        queues.complete(9)
    with pytest.raises(AssertionError):
        ev.IdQueues(depth=0)
    queues.accept(1, 9, 0x8000_0080)  # a drained ID is reusable
    assert queues.outstanding() == 1


# -------------------------------------------------------------- block ownership


def views(kind: str, b: int) -> tuple[bytes, bytes]:
    """Independent statement of the coherent and backing windows after one CBO."""
    cold, dirty = ev.cold_block, ev.dirty_block
    visible, stored = {
        "inval": (dirty(b), dirty(b)),
        "clean": (dirty(b), dirty(b)),
        "flush": (dirty(b), dirty(b)),
        "zero": (bytes(64), cold(b)),
    }[kind]
    lo, hi = b > 0, b < LAST_BLOCK
    coherent = (dirty(b - 1) if lo else b"") + visible + (dirty(b + 1) if hi else b"")
    backing = (cold(b - 1) if lo else b"") + stored + (cold(b + 1) if hi else b"")
    return coherent, backing


def test_block_patterns_and_windows() -> None:
    """Baselines have no zero byte, dirty differs everywhere, and ends have one guard."""
    for b in ev.BLOCKS:
        cold, dirty = ev.cold_block(b), ev.dirty_block(b)
        assert len(cold) == len(dirty) == 64
        assert 0 not in cold and 0 not in dirty
        assert all(c != d for c, d in zip(cold, dirty))
        if b < LAST_BLOCK:
            assert ev.cold_block(b + 1) != cold
        assert ev.window(b) == (b > 0, b < LAST_BLOCK)
    assert ev.window(0) == (False, True)
    assert ev.window(LAST_BLOCK) == (True, False)
    assert ev.window(0x7FFFFF) == ev.window(0x800000) == (True, True)
    assert ev.block_address(0) == 0x8000_0000
    assert ev.block_address(LAST_BLOCK) == LIMIT - 64
    assert ev.block_address(0x800000) == 0xA000_0000
    for block in (LAST_BLOCK + 1, 1 << 24, -1):
        with pytest.raises(AssertionError):
            ev.block_address(block)


@pytest.mark.parametrize("kind", ev.CBO_KINDS)
def test_block_windows_accept_the_model_and_reject_each_other(kind: str) -> None:
    """Every kind's correct result passes, and any other kind's result fails."""
    for b in ev.BLOCKS:
        ev.check_window(kind, b, *views(kind, b))
        for other in ev.CBO_KINDS:
            if views(other, b) == views(kind, b):
                continue  # clean and flush leave identical bytes
            with pytest.raises(AssertionError):
                ev.check_window(kind, b, *views(other, b))


@pytest.mark.parametrize("kind", ev.CBO_KINDS)
def test_block_window_guards_and_wrapped_neighbours(kind: str) -> None:
    """Corrupted or wrapped neighbouring blocks are caught at every edge."""
    for b in (0, 1, 0x7FFFFF, 0x800000, LAST_BLOCK - 1, LAST_BLOCK):
        coherent, backing = views(kind, b)
        for index in (0, len(coherent) - 1):
            bad = bytearray(coherent)
            bad[index] ^= 1
            with pytest.raises(AssertionError):
                ev.check_window(kind, b, bytes(bad), backing)
            bad = bytearray(backing)
            bad[index] ^= 1
            with pytest.raises(AssertionError):
                ev.check_window(kind, b, coherent, bytes(bad))
    # The first block has no lower guard and the last no upper one: a window that
    # wrapped to the opposite end of the aperture is a different length and is refused.
    coherent, backing = views(kind, 0)
    assert len(coherent) == len(backing) == 128
    wrapped = ev.dirty_block(LAST_BLOCK) + coherent
    with pytest.raises(AssertionError):
        ev.check_window(kind, 0, wrapped, ev.cold_block(LAST_BLOCK) + backing)
    coherent, backing = views(kind, LAST_BLOCK)
    assert len(coherent) == len(backing) == 128
    wrapped = coherent + ev.dirty_block(0)
    with pytest.raises(AssertionError):
        ev.check_window(kind, LAST_BLOCK, wrapped, backing + ev.cold_block(0))
    assert len(views(kind, 0x7FFFFF)[0]) == 192


def test_block_transactions() -> None:
    """Write-backs happen for clean, flush and inval, and probes use the right opcode."""
    for b in (0, LAST_BLOCK, 0x7FFFFF):
        address = ev.block_address(b)
        for kind in ev.CBO_KINDS:
            writes = [address] if kind in ("clean", "flush", "inval") else []
            opcode = int(kind != "clean")
            probes = (
                [] if kind == "zero" else [(opcode, address), (opcode, address + 32)]
            )
            ev.check_transactions(kind, address, writes, probes)
            ev.check_transactions(kind, address, writes, probes[::-1])
        a = address
        with pytest.raises(AssertionError, match="wrote back"):
            ev.check_transactions("inval", a, [], [(1, a), (1, a + 32)])
        with pytest.raises(AssertionError, match="wrote back"):
            ev.check_transactions("zero", a, [a], [])
        with pytest.raises(AssertionError, match="wrote back"):
            ev.check_transactions("clean", a, [], [(0, a), (0, a + 32)])
        with pytest.raises(AssertionError, match="wrote back"):
            ev.check_transactions("flush", a, [a, a], [(1, a), (1, a + 32)])
        with pytest.raises(AssertionError, match="wrote back"):
            ev.check_transactions("flush", a, [a + 64], [(1, a), (1, a + 32)])
        with pytest.raises(AssertionError):
            ev.check_transactions("clean", a, [a], [(1, a), (1, a + 32)])
        with pytest.raises(AssertionError):
            ev.check_transactions("flush", a, [a], [(0, a), (0, a + 32)])
        with pytest.raises(AssertionError):
            ev.check_transactions("inval", a, [a], [(1, a)])
        with pytest.raises(AssertionError):
            ev.check_transactions("inval", a, [a], [(1, a), (1, a + 32), (1, a + 64)])
        with pytest.raises(AssertionError):
            ev.check_transactions("flush", a, [a], [(1, a), (1, a)])
    # A probe past the end of the aperture is outside the window even for ZERO.
    for address in (LIMIT, 0xC000_0000):
        with pytest.raises(AssertionError, match="outside the aperture"):
            ev.check_transactions("zero", LIMIT - 64, [], [(1, address)])
    with pytest.raises(AssertionError):
        ev.check_transactions(
            "inval", LIMIT - 64, [LIMIT - 64], [(1, LIMIT - 64), (1, 0x8000_0000)]
        )


# -------------------------------------------------------------------- doorbell


def test_doorbell_plan_uses_first_and_last_blocks() -> None:
    """Payload and flag sit in different 64-byte blocks, at both ends of the aperture."""
    assert [d[0] for d in ev.DOORBELLS] == ["cpu_to_peer"] * 2 + ["peer_to_cpu"] * 2
    assert {(p, f) for _, p, f in ev.DOORBELLS} == {
        (0x8000_0000, 0x8000_0040),
        (LIMIT - 128, LIMIT - 64),
    }
    for _, payload, flag in ev.DOORBELLS:
        assert payload // 64 != flag // 64 and payload % 8 == flag % 8 == 0
        assert ev.BASE <= payload < ev.END and ev.BASE <= flag < ev.END
    assert ev.OLD_FLAG != ev.NEW_FLAG and ev.OLD_PAYLOAD != ev.NEW_PAYLOAD


def test_doorbell_oracle_accepts_only_flag_then_payload_order() -> None:
    """A new flag must be followed by the new payload, and the flag never reverts."""
    old, new, payload = ev.OLD_FLAG, ev.NEW_FLAG, ev.NEW_PAYLOAD
    ev.check_doorbell([(old, None), (new, payload)])
    ev.check_doorbell([(old, None), (old, None), (new, payload), (new, payload)])
    ev.check_doorbell([(new, payload)])
    with pytest.raises(AssertionError, match="payload is"):
        ev.check_doorbell([(old, None), (new, ev.OLD_PAYLOAD)])
    with pytest.raises(AssertionError, match="payload is"):
        ev.check_doorbell([(new, ev.OLD_PAYLOAD), (new, payload)])
    with pytest.raises(AssertionError, match="reverted"):
        ev.check_doorbell([(new, payload), (old, None)])
    with pytest.raises(AssertionError, match="never observed"):
        ev.check_doorbell([(old, None), (old, None)])
    with pytest.raises(AssertionError, match="never observed"):
        ev.check_doorbell([])
    with pytest.raises(AssertionError, match="not read"):
        ev.check_doorbell([(new, None)])
    with pytest.raises(AssertionError, match="before flag"):
        ev.check_doorbell([(old, ev.OLD_PAYLOAD), (new, payload)])
    with pytest.raises(AssertionError, match="flag 0x"):
        ev.check_doorbell([(0x1234, None), (new, payload)])


# ------------------------------------------------------------- selection switch


def test_full_sweep_switch_is_documented_and_exact() -> None:
    """Only the exact value 1 of the documented variable selects the full sweep."""
    assert ev.FULL_ENV == "FROST_RVA23_EDGES_FULL"
    assert ev.full_sweep({}) is False
    assert ev.full_sweep({ev.FULL_ENV: "0"}) is False
    assert ev.full_sweep({ev.FULL_ENV: "true"}) is False
    assert ev.full_sweep({ev.FULL_ENV: "1"}) is True
    assert ev.FULL_ENV in BENCH.read_text()


# ------------------------------------------------------- alias and DMA engine


def test_engine_status_polls() -> None:
    """The polled status is BUSY at least once, then DONE alone, and nothing else."""
    ev.check_status_polls([1, 2])
    ev.check_status_polls([1, 1, 1, 2])
    for bad in (
        [],
        [2],
        [1, 1],
        [2, 1],
        [1, 3],
        [1, 6],
        [1, 10],
        [0, 2],
        [1, 2, 2],
        [1, 0],
    ):
        with pytest.raises(AssertionError):
            ev.check_status_polls(bad)


def test_engine_register_writes() -> None:
    """Setup registers are written once in order, followed by exactly one START."""
    setup = [(8, 0x8100_0000), (12, 0x8130_0000), (16, 64), (20, 2)]
    ev.check_engine_registers([*setup, (0, 1)], setup)
    for bad in (
        setup,
        [*setup, (0, 1), (0, 1)],
        [(0, 1), *setup],
        [*setup[1:], (0, 1)],
        [*setup, (0, 3)],
        [*setup, (0, 0)],
        [*setup, (4, 1), (0, 1)],
        [(8, 0x8100_0020), *setup[1:], (0, 1)],
    ):
        with pytest.raises(AssertionError):
            ev.check_engine_registers(bad, setup)


def test_engine_data_and_status_order() -> None:
    """Every destination sector is written once in order and the status write is last."""
    dst, status = 0x8130_0000, 0x8140_0000
    good = [
        (False, 0x8100_0000),
        (True, dst),
        (False, 0x8100_0020),
        (True, dst + 32),
        (True, status),
    ]
    ev.check_engine_data(good, dst, 64, status)
    ev.check_engine_data([r for r in good if r[0]], dst, 64, status)
    for bad in (
        [(True, dst), (True, status), (True, dst + 32)],
        [(True, dst), (True, status)],
        [(True, dst + 32), (True, dst), (True, status)],
        [(True, dst), (True, dst), (True, dst + 32), (True, status)],
        [(True, dst), (True, dst + 32)],
        [(True, dst), (True, dst + 32), (True, status + 32)],
        [(True, dst), (True, dst + 32), (True, dst + 64), (True, status)],
        [(False, dst), (False, dst + 32)],
        [],
    ):
        with pytest.raises(AssertionError):
            ev.check_engine_data(bad, dst, 64, status)


def test_interrupt_window_bins() -> None:
    """The interrupt lands inside the window only between the request and the response."""
    assert ev.classify_window([100], 400, 250) == "inside"
    assert ev.classify_window([100], 400, 101) == "inside"
    assert ev.classify_window([100, 300], 400, 250) == "inside"
    assert ev.classify_window([100], 400, 100) == "before"
    assert ev.classify_window([100], 400, 5) == "before"
    assert ev.classify_window([100], 400, 400) == "after"
    assert ev.classify_window([100], 400, 900) == "after"
    with pytest.raises(AssertionError, match="never reached DDR"):
        ev.classify_window([], 400, 250)
    with pytest.raises(AssertionError, match="before the request"):
        ev.classify_window([100], 100, 250)


def test_interrupt_replay_contract() -> None:
    """A caught NC load launches twice and returns to the load, and an IO load once and after it."""
    pc = 0x1290
    ev.check_interrupt_contract("NC", "inside", 2, pc, pc)
    ev.check_interrupt_contract("NC", "after", 1, pc + 4, pc)
    ev.check_interrupt_contract("NC", "after", 2, pc, pc)
    ev.check_interrupt_contract("IO", "inside", 1, pc + 4, pc)
    ev.check_interrupt_contract("IO", "after", 1, pc + 4, pc)
    for kind, where, launches, mepc in (
        ("NC", "inside", 1, pc + 4),  # not replayed although the interrupt caught it
        ("NC", "inside", 2, pc + 4),  # launched twice but resumed after the load
        ("NC", "inside", 1, pc),  # resumed at the load without a second launch
        ("NC", "inside", 3, pc),
        ("NC", "inside", 0, pc),
        ("IO", "inside", 2, pc),  # an IO load must never replay
        ("IO", "inside", 1, pc),
        ("IO", "after", 2, pc),
        ("IO", "inside", 1, pc + 8),
        ("NC", "before", 2, pc),  # no cross at all
        ("IO", "before", 1, pc + 4),
    ):
        with pytest.raises(AssertionError):
            ev.check_interrupt_contract(kind, where, launches, mepc, pc)


def test_alias_requests_and_single_retirement() -> None:
    """An IO read reaches DDR once, an NC read may replay, and nothing retires twice."""
    line = 0x0200_0000
    ev.check_alias_requests("IO", line, [line])
    ev.check_alias_requests("NC", line, [line])
    ev.check_alias_requests("NC", line, [line, line])
    with pytest.raises(AssertionError, match="IO alias read issued 2"):
        ev.check_alias_requests("IO", line, [line, line])
    with pytest.raises(AssertionError, match="NC alias read issued 3"):
        ev.check_alias_requests("NC", line, [line] * 3)
    with pytest.raises(AssertionError, match="never reached DDR"):
        ev.check_alias_requests("NC", line, [])
    with pytest.raises(AssertionError, match="requests"):
        ev.check_alias_requests("IO", line, [line + 64])
    commits = {0x1000: [(5, 1)], 0x1004: [(6, 2)]}
    ev.check_exactly_once(commits, [0x1000, 0x1004])
    commits[0x1004].append((9, 2))
    with pytest.raises(AssertionError, match="retired 2 times"):
        ev.check_exactly_once(commits, [0x1000, 0x1004])
    with pytest.raises(AssertionError, match="retired 0 times"):
        ev.check_exactly_once(commits, [0x2000])
