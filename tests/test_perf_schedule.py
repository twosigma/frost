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

"""Reject impossible observer spans and account for work ahead of retirement."""

from pathlib import Path

from test_perf_model import _load


def test_schedule_observer_rejects_early_forward_and_put_ack(tmp_path: Path) -> None:
    """Separate memory, forward and installation edges; match W/WA identities."""
    observer = _load("tools/summarize_schedule.py", "schedule_observer_test")
    home = (
        "D 10 0 80000000 0 0 1 0\n"
        "W 12 0 0 80000000 0 0 1 0 0\n"
        "T 14 0 80000000\n"
        "L 19 0 0 80000000 0 0 1 0 0 0 0 0\n"
        "F 106 1 80000000 0\n"
        "A 107 8 80000000 0 2 1\n"
        "G 108 0 80000000 0 1 0\n"
        "Z 110 8\n"
        "C 119 0 80000000 0 1\n"
        "U 121 0 80000000 0 1\n"
        "B 140 90000000 0\n"
        "K 154 90000000 0\n"
        "R 200 1 90000000 0\n"
        "V 207 1\n"
    )
    l1 = (
        "S 1 1 0 80000000 0 0 0 0\n"
        "L 3 0 80000000 0 0 0 1\n"
        "A 4 0 80000000 1\n"
        "D 7 1 80000000 0\n"
        "G 108 1 80000000\n"
        "I 109 2 1 0 0 0\n"
        "S 110 1 2 80000000 0 1 0 0\n"
        "L 112 2 80000000 0 1 0 1\n"
        "N 115 1 80000000\n"
        "C 119 1 80000000\n"
        "U 121 1 80000000\n"
    )
    (tmp_path / "schedule_home.log").write_text(home)
    (tmp_path / "schedule_l1d.log").write_text(l1)
    (tmp_path / "home_probe.log").write_text("M 21 0 80000000 0\nR 105 0\n")
    result = observer.summarize(tmp_path)
    assert result["passed"], result["violations"]
    assert result["counts"]["grant_victim_changed"] == 1
    assert result["witnesses"]["primary_forward"]["G"] == 108
    for old, new, message in (
        ("G 108", "G 107", "forward_to_primary_G"),
        ("K 154", "K 153", "home_W_to_WA"),
    ):
        (tmp_path / "schedule_home.log").write_text(home.replace(old, new))
        result = observer.summarize(tmp_path)
        assert not result["passed"]
        assert any(message in error for error in result["violations"])


def test_window_bound_credits_speculative_and_partial_work() -> None:
    """A larger ROB must weaken the bound; accounting cannot charge a partial hop."""
    calibration = _load("tools/board_calibration.py", "board_calibration")
    bounds = _load("tools/schedule_bound.py", "schedule_bound_test")
    builder = calibration.model.ProgramBuilder()
    calibration.board_workloads.KERNELS["dram_chase"].build(builder)
    ops = builder.ops
    small = bounds.window_bound(ops, 750, 2, 32, 600, 180)
    large = bounds.window_bound(ops, 750, 2, 64, 600, 180)
    assert (
        large["minimum_cycles_per_reported_access"]
        < small["minimum_cycles_per_reported_access"]
    )
    assert small["free_completed_loads_in_full_rob"] >= 32 // 5
    assert (
        small["complete_serial_hops"]
        < small["remaining_loads_at_latest_start"] - 32 // 5
    )
    assert small["maximum_credited_accesses"] > 450
