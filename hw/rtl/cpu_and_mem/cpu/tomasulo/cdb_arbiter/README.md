# CDB Arbiter

The common data bus (CDB) broadcasts finished results to the ROB and every
reservation station. It has two lanes. Each cycle, `cdb_arbiter` chooses up to
two of the eight functional-unit (FU) completions to put on them. It is purely
combinational and adds no latency; its clock and reset exist only for the
formal harness.

## Priority

```
MUL  >  MEM  >  ALU  >  ALU2  >  DIV  >  FP_DIV  >  FP_MUL  >  FP_ADD
```

Lane 0 carries the highest-priority valid completion and lane 1 the next, so
`o_grant` is 0-, 1-, or 2-hot. Inputs `i_fu_complete_0` to `_7` and the grant
bits are numbered by `riscv_pkg::fu_type_e` (ALU, MUL, DIV, MEM, FP_ADD,
FP_MUL, FP_DIV, ALU2), which is not the priority order. In the wrapper the FP
engine and divider complete on FP_ADD. The vector configuration unit uses
FP_MUL. The vector unit's off-head vector-to-scalar results and its
head-executed OP-VE and vector-memory completions use FP_DIV's test input.
When that input is idle, FP_DIV takes the FP pipeline's result, including
the scalar operand captured for OPFVF by the fast pipeline.

ALU and ALU2 are the two single-cycle integer pipes fed by the dual-issue INT
reservation station. Either can win either lane, so a stream of pure ALU work
can broadcast two results per cycle. While the ALU adapter holds a result,
INT RS port 0's next result can arrive on the ALU2 slot instead (see the
[wrapper README](../tomasulo_wrapper/README.md)); the held result keeps the
ALU slot, so it still outranks the newer one.

A completion that is not granted stays in its
[`fu_cdb_adapter`](../fu_cdb_adapter/README.md) and competes again the next
cycle. The pipelined MUL path presents results directly and always wins a lane.
The divider
holds its result until its adapter is free; the FP pipeline queues results in
its FIFO, and the FP engine runs one operation at a time and issues no more until its adapter is free.

The order matters for the MEM slot. Store faults, SC results, uncached-store
completions, and loads share it; a store fault cannot wait, an SC result waits
only behind a store fault, and an uncached-store completion waits behind store
faults and SC results. Because only MUL outranks MEM, a MEM result that reaches the arbiter
always wins one of the two lanes outside a full flush, so the MEM adapter is
never left holding a result when the next one arrives. See
[tag reuse](../README.md#cdb-priority-and-tag-reuse) in the back-end overview.

## How long can the oldest result wait?

A continuously presented FP_ADD result at the ROB head can lose at most
**15 consecutive clocks** without recovery. Each loss consumes two other
completions. The head blocks retirement, so only the other 31 entries of the
32-entry ROB can supply them, including instructions dispatched into initially
free entries. Each allocation can win at most once. The core ties the test
inputs low except for slot 6, whose vector completions also use ROB tags. The
[wrapper's tag rule](../README.md#cdb-priority-and-tag-reuse) includes
JALR links waiting in the ALU adapter.

A younger branch can rewind the tail and recycle tags. Even with those
rewinds, **240 lost clocks** is a conservative ceiling for a continuous
request at the head:

- Start with at most 31 other live instructions that have yet to win. Each
  loss spends two of them. At most two can enter on that edge. On a partial
  flush `reorder_buffer.alloc_gate` and `alloc_gate_2` admit none, so the
  supply falls by at least two. At most 15 such flushes can occur during
  consecutive losses.
- Each rewind retains at least the head and the resolving younger branch.
  It can reopen at most 30 slots. Thus there can be at most
  `floor((31 + 15 * 30) / 2)` losses. A full flush cancels the request.

This counts arbitration from presentation to grant. The registered broadcast
follows one clock later. The unit test checks both a single ROB of distinct
tags and a synthetic stream that reuses winning tags for 2,048 clocks.
`cpu_cdb_progress` checks a head square root against real younger execution.

In the wrapper, the FP pipeline shares slot 6 with VTOX and VTOF. A younger
vector completion can win the slot's input mux before a queued FP result
reaches the arbiter. Each such loss uses at least one younger ROB tag, even
when the second lane is idle. Without a rewind, a head FP result can lose
at most 31 clocks at that mux.

## Structure

One balanced tree computes both winners at once. It merges the eight inputs in
priority-ordered pairs, then fours, then a root. Each merge lists its
higher-priority input's packets before its lower one's and keeps the first two
valid packets, so three levels give exactly the fixed-priority result.

`o_grant` comes from the rule rather than from the tree: an FU is granted when
its request is valid and fewer than two higher-priority requests are. Each
grant then reads only the requests that outrank it, while the tree's lane-1
selects read lower-priority requests too. The lane grants still select the
live values.

```mermaid
flowchart TB
    PM["MUL / MEM pair"] --> HIGH["Higher four: top two"]
    PA["ALU / ALU2 pair"] --> HIGH
    PD["DIV / FP_DIV pair"] --> LOW["Lower four: top two"]
    PF["FP_MUL / FP_ADD pair"] --> LOW
    HIGH --> ROOT["Root: top two winners"]
    LOW --> ROOT
    ROOT --> R0["Lane 0 value restore"]
    ROOT --> R1["Lane 1 value restore"]
    LIVE["Live ALU and ALU2 values"] -.-> R0
    LIVE -.-> R1
    R0 --> C0["CDB lane 0"]
    R1 --> C1["CDB lane 1"]
```

Solid arrows carry packets. Dashed arrows carry live ALU values around the
tree.

## Live ALU values

The path from the INT RS through an ALU to the CDB is timing-critical, so the
value of a live ALU result (one passing straight through its adapter) skips
the tree. Its valid bit, tag, and other fields go through the tree like any
packet, and each lane output restores the value with a small mux
(`cdb_live_value_restore`) selected by the grants. Held and test-injected ALU
values go through the tree normally.

For each ALU slot the wrapper supplies three extra inputs and must keep this
rule:

- When `i_alu*_value_is_live` is set, the packet is valid and
  `i_alu*_live_value` equals its value.
- Otherwise `i_alu*_tree_fallback_value` equals its value.

The `tomasulo_wrapper` formal target proves the rule; the standalone arbiter
proof assumes it (`FORMAL_ASSUME_VALUE_SOURCE_CONTRACT`, which the wrapper
sets to 0).

The arbiter also exports each lane's pre-restore value
(`o_lane*_tree_fallback_value`) and live selects (`o_lane*_select_alu*_live`).
The wrapper registers these with the CDB and repeats the restore after the
register. It reads the live value from the ALU adapter's `held_result`, which
captures every result that passes through the adapter, so it needs no second
wide register for the value.

## Full-flush kill

`i_kill` clears `valid` on both lanes and clears `o_grant`. It does not change
which packets are selected; `o_grant_raw` shows the grants before the kill,
and the wrapper leaves it unconnected. The wrapper drives `i_kill` on every
full flush, including commit-time misprediction recovery
(`speculative_flush_all`). The same signal clears every adapter, so a
completion the kill suppresses is discarded, not retried.

## Verification

The `cdb_arbiter` cocotb and formal targets check priority, grants, payload
selection, and the kill against reference models; the formal target compares
the tree and the grants with an independent flat priority encoder. The
unit bench also checks the lane selects and fallback words that the wrapper
registers, for every request mask, both kill states and each valid
combination of live and held ALU results. Wrapper tests cover live, held,
and injected ALU packets.

See the [test runner](../../../../../../tests/README.md) for commands and the
[formal guide](../../../../../../formal/README.md) for proof scope and assumptions.
