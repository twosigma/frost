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

"""Exact timing, recovery and non-transferable resource screens."""

from decimal import Decimal

import pytest

from fpga.ooc import policy


def clean():
    """Return three fully populated native scopes."""
    return dict(zip(policy.SUMMARY, [".250", "0", "0", "2"] * 3, strict=True))


@pytest.mark.parametrize(
    "change",
    [
        {"setup_total": "0"},
        {"pulse_failing": "3"},
        {"hold_sum": "-0.1"},
        {"pulse_total": "nan"},
        {"setup_sum": "inf"},
        {"setup_failing": "1", "setup_worst": "0.01"},
        {"hold_failing": "1.5"},
        {"new": "0"},
    ],
)
def test_summary_fails_closed(change):
    """Reject bad denominators, inconsistent signs and extraneous metrics."""
    with pytest.raises(ValueError):
        policy.summary(clean() | change)


def test_diagnostic_summary():
    """Preserve measured failure counts even at displayed negative zero."""
    assert policy.summary(clean())
    assert not policy.summary(clean() | dict(setup_worst="-0.000", setup_failing="1"))
    whole = {
        (pin, kind): Decimal(".25") for pin in ("a", "b") for kind in ("min", "max")
    }
    policy.reconcile(clean(), whole)
    with pytest.raises(ValueError):
        policy.reconcile(clean(), dict(list(whole.items())[:-1]))
    policy.progress(
        {"a": "-.1", "b": "-.2"}, {"a": "-.1", "b": "-.2"}, {"a": "0", "b": "-.19"}
    )
    with pytest.raises(ValueError):
        policy.progress(
            {"a": "-.1", "b": "-.2"}, {"a": "-.1", "b": "-.2"}, {"a": ".1", "b": "-.21"}
        )


def test_watch_floors():
    """Use the tighter of both matched parents and named watch limits."""
    for name, floor in (
        ("fetch", ".05"),
        ("parcel", ".45"),
        ("r172", ".4"),
        ("cutHold", ".3"),
        ("reset", ".15"),
        ("filter", ".1"),
    ):
        assert policy.minimum(name + ".use", "0") == Decimal(floor)
    policy.timing({"x": ".1"}, {"x": ".3"}, {"x": ".275"})
    with pytest.raises(ValueError):
        policy.timing({"x": ".1"}, {"x": ".3"}, {"x": ".2749"})


def test_executor_watch_floors():
    """Option watches use the existing floors. The event registers have none."""
    for label, floor in (
        ("rolling.due.2.7.max", ".15"),
        ("vector.pair.grant.max", ".1"),
        ("fp.pmu.launch.max", "0"),
    ):
        assert policy.minimum(label, "0") == Decimal(floor)
    # A comparison that turns an option on can add a floor to them.
    changes = {"fp.pmu": ["rolling"]}
    assert policy.minimum("fp.pmu.refill.min", "0", changes) == Decimal(".15")


def test_budget_separation():
    """Apply hard-resource protection and distinguish cost from recovery."""
    base = dict.fromkeys(policy.RESOURCES, 100)
    base["registers"] = 5000
    for feature, (lut, ff) in policy.LIMITS.items():
        trial = base | dict(lut=100 + lut, ff=100 + ff)
        policy.resources(base, trial, feature)
        for field in ("lut", "ff", *policy.HARD):
            with pytest.raises(ValueError):
                policy.resources(base, trial | {field: trial[field] + 1}, feature)
    for cost in (1039, 2268):
        with pytest.raises(ValueError):
            policy.resources(base, base | dict(lut=100 + cost), "filter")
    with pytest.raises(ValueError):
        policy.resources(base, base | dict(control_sets=102), "repair")
    policy.recovery(1000, 3268, 1999)
    with pytest.raises(ValueError, match="recovery"):
        policy.recovery(1000, 3267, 1999)
    with pytest.raises(ValueError, match="cost"):
        policy.recovery(1000, 4000, 2000)
    assert policy.interaction(100, 115, 130, 150) == 5
