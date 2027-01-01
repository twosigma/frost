# FU CDB Adapter

`fu_cdb_adapter` is a one-entry (`DEPTH=1`) or two-entry FIFO (`DEPTH=2`)
holding buffer between a functional unit (FU) and the
[CDB arbiter](../cdb_arbiter/README.md). The wrapper instantiates one adapter
per populated FU slot, seven in the default core and eight with the vector
unit, using `DEPTH=2` for the ALU2 slot and `DEPTH=1` for all other slots. A
pass-through adapter forwards a result granted in the cycle it arrives. An
ungranted result waits in the adapter until a lane is available.
`o_result_pending` tells the wrapper at least one result is waiting, and
`o_result_full` marks full occupancy (`result_pending` when `DEPTH=1`,
occupancy two when `DEPTH=2`). The MUL and MEM instances use `ALWAYS_GRANTED`
to keep the pending flag constant and remove unreachable holding logic.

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
| `DEPTH` | 1 | 2: two-entry FIFO (`held_result` front, `slot1_result` back) with `o_result_full` marking occupancy two. Requires `REGISTER_OUTPUT=0`, `ALWAYS_GRANTED=0`, `ALLOW_GRANT_REFILL=1`, and `ALLOW_GRANT_REFILL_PAYLOAD_WRITE=1`. |
| `REGISTER_OUTPUT` | 0 | 1: no pass-through; every result spends a cycle in the register. |
| `ALLOW_GRANT_REFILL` | 1 | 0: a granted pending adapter goes idle and does not take a new input in the same cycle. |
| `ALLOW_GRANT_REFILL_PAYLOAD_WRITE` | 1 | 0: `held_result` is written on every valid input, a simpler write enable. Legal only if a valid input never arrives while the adapter is pending. |
| `ALWAYS_GRANTED` | 0 | 1: pending is constant zero. Requires `REGISTER_OUTPUT=0`, `ALLOW_GRANT_REFILL=0`, and a grant for every valid output except when full flush discards it. Simulation asserts that grant contract. |
| `INPUT_YOUNGER_PRECOMPUTED` | 0 | 1: the input's partial-flush age check reads `i_fu_result_younger` instead of comparing `i_fu_result.tag`. The producer must drive the compare's value whenever the input and partial flush are both valid; simulation asserts it. Other settings ignore the port. |

The wrapper's settings:

| Adapters | `DEPTH` | `REGISTER_OUTPUT` | `ALLOW_GRANT_REFILL` | `ALLOW_GRANT_REFILL_PAYLOAD_WRITE` | `ALWAYS_GRANTED` |
|----------|---------|-------------------|----------------------|------------------------------------|------------------|
| ALU | 1 | 0 | 1 | 0 | 0 |
| ALU2 | 2 | 0 | 1 | 1 | 0 |
| MUL, MEM | 1 | 0 | 0 | 1 | 1 |
| DIV, FP engine and divider, vector configuration | 1 | 1 | 0 | 1 | 0 |
| FP pipeline | 1 | 0 | 0 | 1 | 0 |

The ALU2 slot uses `DEPTH=2` with `INPUT_YOUNGER_PRECOMPUTED=1`. Its front
entry (`held_result`) presents the oldest-arriving held result and feeds
`o_held_value` and `o_result_pending`. When occupancy is zero, a valid input
passes through to the arbiter and writes `held_result` so `o_held_value`
supplies the live restore after the CDB register. When occupancy is one, the
adapter presents `held_result` and accepts one arrival into `held_result` on a
front departure (grant or front-slot partial flush) or into `slot1_result`
otherwise. When occupancy is two, `o_result_full` stalls the producer and
`slot1_result` promotes to `held_result` on a front departure. Partial flush
checks `held_result`, `slot1_result`, and the incoming result independently so
out-of-order arrivals compact without dropping an older surviving result.

The ALU2 (`DEPTH=2`) and MEM adapters set `INPUT_YOUNGER_PRECOMPUTED`.
ALU2's input tag follows the late choice between INT RS ports 0 and 1, so the
wrapper compares both ports' stage-2 tags and selects the result.

MEM selects the store fault, SC, uncached store or LQ in that order, using
their original valid bits. In parallel it compares each source tag with
the flush tag and the ROB head, and the flush tag with the head. Each
comparison uses the low bits to break a tie in the high bits. If exactly
one tag is below the head, the circular order reverses the numeric order.
MEM applies that correction while qualifying the selected source against
a partial flush. A squashed winner still blocks lower-priority sources.
MEM drives the age port to zero because every remaining valid input is not
younger during a partial flush. The packet's payload and the raw diagnostic
packet keep their original values.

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

The ALU adapter receives no input while pending, allowing
`ALLOW_GRANT_REFILL_PAYLOAD_WRITE=0`. Port 0 can then redirect a staged
non-`JALR` writer to ALU2 if port 1 is empty and ALU2 has space. A full
ALU2 adapter blocks both redirection and staged port-1 issue. The wrapper
checks that neither full adapter receives input. Empty stages can refill
and non-writing conditional branches can issue without an adapter write.

## Flushes

A partial flush (`i_flush_en`) drops entries younger than `i_flush_tag`, with
ages measured from `i_rob_head_tag`. It hides a squashed front entry immediately
and clears it on the next edge. At `DEPTH=2`, the adapter checks the back
entry independently. A surviving back entry moves forward only when a grant
or flush removes the front entry.

The same age check hides a squashed arrival on pass-through and prevents it
from becoming valid in either slot, so it cannot reappear. At `DEPTH=2` with
one entry held, a surviving arrival can replace a squashed front entry on the
same edge. The kill clears only `valid`. The value, tag, and other fields pass
through unchanged, so every consumer must qualify them with `valid`. The
arbiter never grants or selects an invalid input.

The age comparison uses three parallel unsigned tag comparisons. Tags below
the ROB head follow tags at or above it; crossing that boundary reverses the
numeric tag order. This is equivalent to comparing the two unsigned extended
differences from the head, including equal tags and wraparound.

A full flush (`i_flush`) clears `result_pending` (and `slot1_valid` when
`DEPTH=2`) on the next edge but leaves the output alone in the flush cycle. The
arbiter's `i_kill` suppresses both CDB lanes in that cycle.

## Held payload

`held_result` has no reset. While the adapter is idle, it captures every valid
input, even one that is granted or flushed in the same cycle; `result_pending`
alone decides whether the stored front payload is visible. For `DEPTH=1` with
`ALLOW_GRANT_REFILL_PAYLOAD_WRITE=0` (the primary ALU adapter), this keeps the
grant and the full flush out of the wide register's write enable. For `DEPTH=2`
(the ALU2 adapter), `held_result` still captures every idle arrival, while
front replacement at occupancy one or two qualifies the write enable with
`slot0_leave` (`i_grant || partial_flush_held`) to pull in a same-cycle arrival
or promote `slot1_result`.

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
the wrapper asserts. `fu_cdb_adapter_2e` has standalone cocotb unit tests
(registered with `DEPTH=2` and the internal tag compare,
`INPUT_YOUNGER_PRECOMPUTED=0`) and unbounded plus bounded formal proofs
(`formal/fu_cdb_adapter_2e.sby`) comparing the two-entry buffer against an
independent FIFO reference across fill, streaming, drain, live value capture,
reset, full flush, and all partial-flush subsets for both
`INPUT_YOUNGER_PRECOMPUTED=0` and `1`. The wrapper tests exercise every
instance in place, including the ALU2 instance with
`INPUT_YOUNGER_PRECOMPUTED=1`.
`tests/test_fu_cdb_adapter_age.py` proves the production age functions in the
adapter, vector unit and wrapper equal to the extended-subtraction definition for all tag,
flush-tag and head values, without assumptions about which tags are live.
It also checks the vector unit's older-entry predicate against its original
wrapped-distance comparison for every entry, selected tag and head. For MEM
it checks qualification against the raw priority mux followed by a wrapped
distance comparison. It checks the LQ and uncached-store fault ages even
when a different source wins.

See the [test runner](../../../../../../tests/README.md) for commands and the
[formal guide](../../../../../../formal/README.md) for proof scope and assumptions.
