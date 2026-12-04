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

"""Service hypotheses preserve ownership and the observed DMA pause rule."""

import dataclasses
from pathlib import Path

from typing import Any

import pytest

from test_perf_model import _load, model
from test_perf_memory import advance
from test_perf_full_line import hierarchy, drain

service = _load("memory_service.py", "memory_service_unit_test")


def parameters(**changes: float) -> dict[str, float]:
    """Use distinguishable durations so every wait has a visible consequence."""
    values = dict(
        read_fixed=20.0,
        write_fixed=10.0,
        row_activate=3.0,
        row_precharge=4.0,
        refresh_interval=100.0,
        refresh_busy=20.0,
        read_to_write=5.0,
        write_to_read_same_group=6.0,
        write_to_read_other_group=2.0,
        burst=1.0,
    )
    values.update(changes)
    return values


def controller(**changes: float) -> tuple[Any, Any]:
    """Construct the optional endpoint without altering the default profile."""
    loop = model.EventLoop()
    config = model.DdrConfig(controller="ddr4", service=parameters(**changes))
    return loop, service.Ddr4Service(loop, config)


def submit(
    loop: Any, endpoint: Any, address: int, write: bool = False
) -> list[tuple[int, bool]]:
    """Submit one identity and collect its precise response edge."""
    result = []
    tx = model.AxiTransaction(
        address,
        write,
        model.TransactionId("test", "fill", 0, 5),
        lambda ok: result.append((loop.cycle, ok)),
        "test",
        axi_id=0,
    )
    assert endpoint.submit(tx)
    return result


def test_service_does_not_double_charge_fixed_read_write_means() -> None:
    """Fixed service is distinct from a cold row, transfer and refresh hold."""
    loop, endpoint = controller()
    read = submit(loop, endpoint, 0)
    advance(loop, 24)
    assert read == [(24, True)]
    loop.cycle = 30
    write = submit(loop, endpoint, 512, True)
    advance(loop, 41)
    assert write == [(41, True)]
    assert endpoint.stats["row_hits"] == 1
    assert endpoint.stats["direction_changes"] == 1


def test_conflicting_row_waits_for_precharge_and_activate() -> None:
    """A changed row costs seven cycles beyond the transfer and fixed response."""
    loop, endpoint = controller()
    submit(loop, endpoint, 0)
    advance(loop, 30)
    loop.cycle = 40
    result = submit(loop, endpoint, 1 << 16)
    advance(loop, 68)
    assert result == [(68, True)]
    assert endpoint.stats["row_conflicts"] == 1


def test_refresh_tail_uses_configuration_period_without_random_jitter() -> None:
    """A request in the blackout waits; a later request does not repeat it."""
    loop, endpoint = controller()
    loop.cycle = 105
    blocked = submit(loop, endpoint, 0)
    advance(loop, 144)
    assert blocked == [(144, True)]
    loop.cycle = 150
    clear = submit(loop, endpoint, 512)
    advance(loop, 171)
    assert clear == [(171, True)]
    assert endpoint.stats["refresh_events"] == 1


def test_rejected_identity_does_not_advance_row_or_bus_state() -> None:
    """Backpressure must not reserve phantom memory commands."""
    loop, endpoint = controller()
    submit(loop, endpoint, 0)
    state = (list(endpoint.rows), endpoint.bus_ready, dict(endpoint.stats))
    tx = model.AxiTransaction(
        1 << 16,
        False,
        model.TransactionId("test", "fill", 0, 5),
        lambda ok: None,
        "test",
        axi_id=0,
    )
    assert not endpoint.submit(tx)
    assert endpoint.rows == state[0] and endpoint.bus_ready == state[1]
    assert endpoint.stats["read_service_samples"] == state[2]["read_service_samples"]


def test_periodic_dma_has_one_identity_and_seven_quiet_edges() -> None:
    """The final response drains before pause expires and a new burst starts."""
    memory, loop = hierarchy()
    dma = service.CoherentDma(
        memory,
        dict(
            kind="copy", src=0x88000000, dst=0x89000000, bytes=64, period=1000, start=10
        ),
    )
    assert not dma.paused()
    for _ in range(900):
        loop.run_ready()
        memory.l1d.step()
        memory.l1d.service_replays()
        memory.l1d.step_after_loads()
        assert dma.stats["accepted"] - dma.stats["completed"] in (0, 1)
        if dma.stats["completed"] == 4:
            break
        loop.cycle += 1
    assert dma.stats["completed"] == 4 and not dma.active
    assert dma.paused()
    advance(loop, dma.quiet_until - 1)
    assert not dma.paused()
    dma.stop()
    drain(memory, loop)
    assert dma.stats["accepted"] == dma.stats["completed"]
    assert memory.l2.stats["dma_probes"] == 4
    assert memory.l1d.stats["recall_probes"] == 4
    assert not memory.l2._home_live


def test_dma_pause_keeps_training_and_drains_existing_prefetch_offer() -> None:
    """Pause gates new loading, not observation or an already registered D."""
    cfg = dataclasses.replace(model.ModelConfig(), l2_bytes=4096, l1d_bytes=1024)
    loop = model.EventLoop()
    memory = model.CpuTopMemoryHierarchy(cfg, loop)
    pf = memory.prefetcher
    pf.streams[0] = model.PrefetchStream(0x80000000 // 64, True)
    pf.live[0] = 0x80000100 // 64
    pf.offers.append((0, 0, 0x80000100 // 64))
    pf.observations.append((0, 0x80000040 // 64))
    pf.dma_pause = lambda: True
    pf._pump()
    advance(loop, 30)
    assert pf.stats["observations"] == 1
    assert pf.stats["issued"] == 1
    assert pf.streams[0].line == 0x80000040 // 64
    assert pf.stats["dma_pause_stall"] > 0


def test_service_and_full_line_default_are_not_promoted() -> None:
    """Candidate accuracy gates cannot be bypassed by a new constructor default."""
    config = model.ModelConfig()
    assert not config.l1d_full_line_stores
    assert config.ddr.controller == "behavioral" and config.ddr.service is None
    record = model.configuration_record(config)
    assert "service" not in record["ddr"] and "l1d_full_line_stores" not in record


def test_experiment_profiles_select_independent_mechanisms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loading either public option leaves the other mechanism disabled."""
    directory = Path(__file__).resolve().parents[1] / "perf-modeling/configs"
    monkeypatch.syspath_prepend(str(directory.parent))
    stores = model.load_config(directory / "l1d_full_line_experiment.json")
    ddr = model.load_config(directory / "ddr4_service_experiment.json")
    assert stores.l1d_full_line_stores and stores.ddr.controller == "behavioral"
    assert ddr.ddr.controller == "ddr4" and not ddr.l1d_full_line_stores
    loop = model.EventLoop()
    endpoint = model.SocTopModel(ddr, loop).ddr
    assert endpoint.parameters.read_fixed == ddr.ddr.service["read_fixed"]
    # The row and refresh settings must survive JSON loading without changing
    # the behavioral endpoint or enabling the disjoint-buffer DMA adapter.
    assert endpoint.parameters.refresh_interval > endpoint.parameters.refresh_busy
    response = submit(loop, endpoint, 0)
    advance(loop, 100)
    assert len(response) == 1 and response[0][1]
    assert endpoint.stats["read_service_samples"] == 1
    assert model.ModelConfig().ddr.controller == "behavioral"
    assert not model.ModelConfig().l1d_full_line_stores


@pytest.mark.parametrize(
    "bad",
    [
        dict(refresh_interval=0),
        dict(read_fixed=-1),
        dict(burst=0),
        dict(refresh_busy=float("nan")),
    ],
)
def test_invalid_service_parameters_are_rejected(bad: dict[str, float]) -> None:
    """No invalid fitted value may enter the event scheduler."""
    with pytest.raises(ValueError):
        service.ServiceParameters(**parameters(**bad))
