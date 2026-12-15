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


"""Independent replay vectors and negative controls for AXI and DDR timing."""

import json
from pathlib import Path
import sys

import pytest

import ci_sim_models
from test_run_cocotb import CocotbRunner

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))
try:
    from cocotb_tests.axi.streams import Streams, Trace
    from cocotb_tests.cache.test_axi_ddr_timing import _Schedule, _response_id
    from cocotb_tests.calibration_trace import ddr_model_settings
finally:
    sys.path.pop(0)


@pytest.fixture(autouse=True)
def _clear_pins(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "COCOTB_RANDOM_SEED",
        "COCOTB_PLUSARGS",
        "DDR_MODEL_LATENCY",
        "FROST_DDR_MODEL_SEED",
        "FROST_DDR_STRESS",
        "FROST_DDR_MAX_STALL",
        "FROST_VERILATOR_EXTRA_ARGS",
        "FROST_SIM_MODELS",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize(
    ("seed", "triple", "phases"),
    (
        ("4", (41, 31, 1), (30540, 44607, 8135, 27430, 49253)),
        ("15", (32, 3, 0), (18192, 42935, 10935, 43472, 28996)),
    ),
)
def test_runtime_vectors(
    monkeypatch: pytest.MonkeyPatch,
    seed: str,
    triple: tuple[int, ...],
    phases: tuple[int, ...],
) -> None:
    """Compare runner output to constants, including distinct channel phases."""
    monkeypatch.setenv("FROST_DDR_MODEL_SEED", seed)
    runner = CocotbRunner("program", "frost")
    env = runner.setup_environment()
    assert tuple(ddr_model_settings(env).values()) == triple
    assert tuple(json.loads(env["FROST_DDR_PROFILE"])["seeds"].values()) == phases
    assert (
        env["FROST_DDR_TIMING_ARGS"]
        == f"-GDDR_MODEL_LATENCY={triple[0]} -GDDR_MODEL_LATENCY_JITTER={triple[1]} -GDDR_MODEL_REORDER={triple[2]}"
    )
    assert runner._irq_ddr_response_cycles() == triple[0] + triple[1] + 7 * triple[2]


def test_winning_pins(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ignore superseded pins, even malformed ones, before budgets and capture."""
    monkeypatch.setenv("DDR_MODEL_LATENCY", "invalid")
    monkeypatch.setenv("FROST_DDR_MODEL_SEED", "4")
    monkeypatch.setenv(
        "FROST_VERILATOR_EXTRA_ARGS",
        "-GDDR_MODEL_LATENCY=0080 -GDDR_MODEL_LATENCY=60 "
        "-GDDR_MODEL_REORDER=2 -GDDR_MODEL_REORDER=0 -GDDR_MODEL_LATENCY_JITTER=8'h03",
    )
    runner = CocotbRunner("program", "frost", "irq_take_latency")
    assert runner._irq_ddr_response_cycles() == 63
    env = runner.setup_environment()
    assert tuple(ddr_model_settings(env).values()) == (60, 3, 0)
    assert (
        env["FROST_DDR_TIMING_ARGS"]
        == "-GDDR_MODEL_LATENCY=60 -GDDR_MODEL_LATENCY_JITTER=3 -GDDR_MODEL_REORDER=0"
    )
    assert "0080" not in env["FROST_VERILATOR_EXTRA_ARGS"]
    assert '"DDR_MODEL_LATENCY": 60' in capsys.readouterr().out
    monkeypatch.setenv("DDR_MODEL_LATENCY", "   ")
    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS")
    blank = CocotbRunner("program", "frost").setup_environment()
    assert blank["DDR_MODEL_LATENCY"] == "80"
    assert tuple(ddr_model_settings(blank).values()) == (80, 31, 1)


def test_local_pins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Respect local timing parameters on direct and cache-harness runs."""
    monkeypatch.setenv("FROST_DDR_MODEL_SEED", "4")
    direct = CocotbRunner(
        "memory", "axi_behavioral_memory", verilator_extra_args=("-GLATENCY=2",)
    )
    assert tuple(ddr_model_settings(direct.setup_environment()).values()) == (2, 31, 1)
    cache = CocotbRunner(
        "cache",
        "frost_cache_test_harness",
        verilator_extra_args=("-GMEM_LATENCY=5", "-GMEM_REORDER=1"),
    )
    assert tuple(ddr_model_settings(cache.setup_environment()).values()) == (5, 0, 1)
    monkeypatch.delenv("FROST_DDR_MODEL_SEED")
    legacy = CocotbRunner(
        "memory", "axi_behavioral_memory", verilator_extra_args=("-GJITTER_SEED=82",)
    )
    profile = json.loads(legacy.setup_environment()["FROST_DDR_PROFILE"])
    assert tuple(profile["seeds"].values()) == (82, 82, 1, 2, 3)


def test_calibrated_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep measured IRQ limits tied to the original service and jitter phases."""
    monkeypatch.setenv("FROST_DDR_MODEL_SEED", "4")
    monkeypatch.setenv("FROST_DDR_RD_SEED", "99")
    monkeypatch.setenv("FROST_DDR_MAX_STALL", "11")
    runner = CocotbRunner.for_test("irq_take_latency")
    try:
        profile = json.loads(runner.setup_environment()["FROST_DDR_PROFILE"])
        assert tuple(profile["timing"].values()) == (41, 31, 1)
        assert profile["stress"] == profile["max_stall"] == 0
        assert profile["seeds"]["rd"] == profile["seeds"]["wr"] == 0xACE1
    finally:
        runner.restore_environment()


@pytest.mark.parametrize(
    "pin",
    (
        "LATENCY=65536",
        "LATENCY=65535 -GDDR_MODEL_LATENCY_JITTER=1",
        "LATENCY=65529 -GDDR_MODEL_REORDER=1",
        "LATENCY_JITTER=4294967295",
        "REORDER=2",
    ),
)
def test_invalid_profile(monkeypatch: pytest.MonkeyPatch, pin: str) -> None:
    """Reject a bad winning total rather than narrowing a counter or a divisor."""
    arg = f"-GDDR_MODEL_{pin}"
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", arg)
    runner = CocotbRunner("program", "frost")
    with pytest.raises(ValueError):
        runner.setup_environment()
    with pytest.raises(ValueError):
        ci_sim_models.ddr_timing_args(arg)


@pytest.mark.parametrize(
    "raw",
    (
        "+DDR_MODEL_LATENCY=42",
        "+DDR_MODEL_LATENCY_JITTER=9",
        "+DDR_MODEL_REORDER=0",
        "+ddr_stress=1",
    ),
)
def test_no_unreported_plusarg(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    """Reject timing plusargs before either consumer builds its artifact."""
    monkeypatch.setenv("COCOTB_PLUSARGS", "+axi_error_check=0 " + raw)
    runner = CocotbRunner("program", "frost", "irq_take_latency")
    with pytest.raises(ValueError, match="plusarg"):
        runner._irq_ddr_response_cycles()
    with pytest.raises(ValueError, match="plusarg"):
        ddr_model_settings({"COCOTB_PLUSARGS": raw})


@pytest.mark.parametrize("channel", ("r", "b"))
def test_reject_spurious_ids(channel: str) -> None:
    """Inject an unknown ID, a repeated transfer and an extra offer after drain."""
    frames = list(_Schedule("zero").frames())
    # The first two offers transfer distinct IDs on edges 1 and 2.
    for edge, observed in ((2, 15), (2, 0), (2, None), (len(frames) - 1, 0)):
        expected = frames[edge][4] if channel == "r" else frames[edge][5]
        with pytest.raises(AssertionError, match=f"edge {edge}"):
            _response_id(channel, edge, expected, observed)


def test_stream_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replay transactions and handshakes, with stalls independent of generation."""
    fixed = Streams("bridge/1", 1)
    assert fixed.rng("traffic").getrandbits(24) == 2254257

    def run(seed: str, extra: int) -> tuple[str, str]:
        monkeypatch.setenv("COCOTB_RANDOM_SEED", seed)
        streams = Streams("bridge/1", 1)
        data, timing = streams.rng("traffic"), streams.rng("ingress")
        trace = Trace("bridge")
        edge = 0
        for _ in range(20):
            value = data.getrandbits(64)
            trace.request(value)
            for _ in range(extra):
                timing.random()
            edge += timing.randint(1, 12)
            trace.transfer(edge, value)
        return trace.report()

    baseline = run("4", 0)
    assert run("4", 0) == baseline
    delayed = run("4", 1)
    assert delayed[0] == baseline[0] and delayed[1] != baseline[1]
    other = run("15", 0)
    assert other[0] != baseline[0] and other[1] != baseline[1]
