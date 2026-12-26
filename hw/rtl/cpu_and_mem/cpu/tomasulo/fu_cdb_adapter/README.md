# FU CDB Adapter

`fu_cdb_adapter` is a one-entry holding register between a functional unit
(FU) and the [CDB arbiter](../cdb_arbiter/README.md). The wrapper instantiates
one per populated FU slot, seven in the default core and eight with the
vector unit. A pass-through adapter forwards a result granted in the cycle
it arrives. An ungranted result waits in the adapter until a lane is
available. `o_result_pending` tells the wrapper a result is waiting. The MUL
and MEM instances use `ALWAYS_GRANTED` to keep the pending flag constant and
remove unreachable holding logic.

## Behavior

`result_pending` is the control-state bit in the default configuration:

| State | Input and grant | Action |
|-------|-----------------|--------|
| Idle | No input | Output invalid |
| Idle | Input, granted | Pass it through and stay idle |
| Idle | Input, not granted | Latch it and go pending |
| Pending | Not granted | Keep presenting the held result; ignore any input |
| Pending | Granted, no input | Clear and go idle |
| Pending | Granted, new input | Latch the new input and stay pending (refill) |
| Pending | Flush covers the held result | Clear and go idle |

With `REGISTER_OUTPUT` set there is no pass-through: an idle adapter latches
its input instead and presents it from the pending state the next cycle, so
each result takes one extra cycle. With `ALLOW_GRANT_REFILL` clear, a pending
adapter that is granted always goes idle, and an input that arrives in that
cycle is not taken.

## Parameters

| Parameter | Default | Effect when changed |
|-----------|---------|---------------------|
| `REGISTER_OUTPUT` | 0 | 1: no pass-through; every result spends a cycle in the register. |
| `ALLOW_GRANT_REFILL` | 1 | 0: a granted pending adapter goes idle and does not take a new input in the same cycle. |
| `ALLOW_GRANT_REFILL_PAYLOAD_WRITE` | 1 | 0: `held_result` is written on every valid input, a simpler write enable. Legal only if a valid input never arrives while the adapter is pending. |
| `ALWAYS_GRANTED` | 0 | 1: pending is constant zero. Requires `REGISTER_OUTPUT=0`, `ALLOW_GRANT_REFILL=0`, and a grant for every valid output except when full flush discards it. Simulation asserts that grant contract. |
| `INPUT_YOUNGER_PRECOMPUTED` | 0 | 1: the input's partial-flush age check reads `i_fu_result_younger` instead of comparing `i_fu_result.tag`. The producer must drive the compare's value whenever the input and partial flush are both valid; simulation asserts it. Other settings ignore the port. |

The wrapper's settings:

| Adapters | `REGISTER_OUTPUT` | `ALLOW_GRANT_REFILL` | `ALLOW_GRANT_REFILL_PAYLOAD_WRITE` | `ALWAYS_GRANTED` |
|----------|-------------------|----------------------|------------------------------------|------------------|
| ALU, ALU2 | 0 | 1 | 0 | 0 |
| MUL, MEM | 0 | 0 | 1 | 1 |
| DIV, FP engine and divider, vector configuration | 1 | 0 | 1 | 0 |
| FP pipeline | 0 | 0 | 1 | 0 |

The ALU2 and MEM adapters set `INPUT_YOUNGER_PRECOMPUTED`. ALU2's input tag
follows the late choice between INT RS ports 0 and 1, so the wrapper compares
both ports' stage-2 tags and selects the result. MEM qualifies each source
against the partial flush before its final valid reduction, preserving the
original priority: store fault, SC, uncached store, then LQ. A squashed higher
priority source still prevents a lower source from taking its place. MEM
drives the age port to zero because every remaining valid input is not younger
during a partial flush. The packet's payload and the raw diagnostic packet
retain their original values.

`REGISTER_OUTPUT` suits the long-latency units, where one more cycle costs
little and the pass-through valid path hurts timing.

With refill disabled, a result counts as taken only when the adapter is idle.
The MUL and DIV paths, vector-config unit, and LQ hand over a result only
while their adapter is idle, or drop a squashed result without waiting.
FP_RS holds back engine and divider operations while their shared adapter is
pending. The FP pipeline's result FIFO hands over a live result only while
the pipeline adapter is idle. A granted adapter therefore drains first and
can take the next result the following cycle. An adapter that refilled while
its producer waited for idle would take the same result twice.
The store-fault register presents its result for one cycle. A colliding SC
result stays registered until the fault takes the MEM slot. The selected
live MEM result always wins a lane at the
[CDB arbiter](../cdb_arbiter/README.md#priority).

MUL and MEM are the two highest priorities on the two-lane CDB. Every valid
result from either gets a grant, except on a full flush that discards it, so
their adapters would never leave idle. `ALWAYS_GRANTED` makes the pending bit
a constant zero. Both adapters still apply the partial-flush age check to
incoming results, and both still take the real grant for the simulation
assertion. The `mul_adapter_grant` formal target checks both against the
real arbiter.

The ALU adapters keep refill enabled, but neither receives a write while it is
pending: a pending ALU2 adapter blocks staged port-1 issues from writing ALU2
(while permitting an empty port-1 stage-2 slot to refill), and while the ALU
adapter is pending, port 0 writes only through the idle ALU2 adapter when port
0 holds a non-`JALR` CDB writer and port 1's stage-2 slot is empty (while
permitting empty port-0 stage-2 refills and non-writing conditional branch
issues, neither of which writes an adapter); the wrapper asserts both
mutual-exclusion properties. The same guarantee makes
`ALLOW_GRANT_REFILL_PAYLOAD_WRITE=0` legal on both ALU adapters.

## Flushes

A partial flush (`i_flush_en` with `i_flush_tag`, ages measured from
`i_rob_head_tag`) drops a held result younger than the flush point: it is
hidden at once and cleared on the next edge. The same age check hides a
younger result passing through and keeps a refill from taking one, so a
result issued in the flush cycle cannot resurface later. The kill clears only
`valid`. The value, tag, and other fields pass through unchanged, so every
consumer must qualify them with `valid`; the arbiter never grants or selects
an invalid input.

The age comparison uses three parallel unsigned tag comparisons. Tags below
the ROB head follow tags at or above it; crossing that boundary reverses the
numeric tag order. This is equivalent to comparing the two unsigned extended
differences from the head, including equal tags and wraparound.

A full flush (`i_flush`) clears `result_pending` on the next edge but leaves
the output alone in the flush cycle. The arbiter's `i_kill` suppresses both
CDB lanes in that cycle.

## Held payload

`held_result` has no reset. It captures every valid input that arrives while
the adapter is idle, even one that is granted or flushed in the same cycle;
`result_pending` alone decides whether the stored payload is visible. This
keeps the grant and the full flush out of the wide register's write enable.

The ALU adapters depend on that capture. `o_held_value` exposes the stored
value, unqualified, and the wrapper uses it twice: as the merge-tree fallback
value for a pending ALU result, and to restore a live ALU value after the CDB
register (see the [CDB arbiter](../cdb_arbiter/README.md#live-alu-values)).
The other adapters leave `o_held_value` unconnected.

## Verification

The `fu_cdb_adapter` cocotb and formal targets cover the default parameters:
pass-through, held results, back-pressure, both flushes, and tag reuse (a
flushed tag never reappears until a new input brings it back).
`fu_cdb_adapter_payload_no_refill` covers `ALLOW_GRANT_REFILL_PAYLOAD_WRITE=0`;
its formal target assumes no input arrives while the adapter is pending, which
the wrapper asserts. The wrapper tests exercise every instance in place.
`tests/test_fu_cdb_adapter_age.py` proves the production age functions in the
adapter, vector unit and wrapper equal to the extended-subtraction definition for all tag,
flush-tag and head values, without assumptions about which tags are live.
It also checks the vector unit's older-entry predicate against its original
wrapped-distance comparison for every entry, selected tag and head.

See the [test runner](../../../../../../tests/README.md) for commands and the
[formal guide](../../../../../../formal/README.md) for proof scope and assumptions.
