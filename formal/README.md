# Formal Verification

FROST checks its RTL with [SymbiYosys](https://github.com/YosysHQ/sby) as well
as simulation. The targets cover the fetch stage, the out-of-order back end
(ROB, rename, reservation stations, load and store queues), the execution
units, the MMU and caches, clock-domain crossings and distributed-RAM
structures, the NIC's clock-crossing FIFO, TX stream, DMA front end and
interrupt controller, the GTY reset supervisors, the APLIC and the IMSIC. In
`tests/test_run_formal.py`, CI schedules the nonempty `tasks` entries
in `FORMAL_TARGETS`. An explicit `--target` also selects an entry's
`local_tasks` or a target from `LOCAL_FORMAL_TARGETS`. A CI job
skips a task whose inputs are unchanged since a run in which
it passed ([reuse in CI](../tests/README.md#reusing-formal-and-synthesis-results)).

Locally and in CI, `tests/formal_process.py` sets `YOSYS_MAX_THREADS=1` in
the child environment, overriding any value in the calling shell. This
covers every Yosys process of the SymbiYosys runs that it starts,
including model preparation and witness replay. Only the `read_slang`
front end still uses its own threads, while it reads the sources. Threaded
`opt_clean` in Yosys 0.70 can remove live memory write ports (Yosys issue
6418). Separate proof workers can still run in parallel.
`tests/test_rvy_cap_mutation.py` and `tests/test_rvy_vec_head_mutation.py`
start `sby` themselves, in CI too, and do not set the limit. For these and
any other direct `sby` run, set `YOSYS_MAX_THREADS=1` in the environment.

When a model build fails, the runner prints the Yosys step and its
return code or the termination notice from SymbiYosys. If the step
created a log, the runner shows up to 20 lines from its last 16 KiB,
keeping the final 512 bytes of each line.
To diagnose a local run, pass `--keep-failed DIRECTORY` along with the target
and task. The runner saves the staged sources, generated models, logs and any
witness for a failure or timeout. It also saves both attempts when automatic
retry recovers a preparation error. Each retained run uses a new subdirectory
and the runner prints its location. Successful first attempts use temporary
storage.

Most properties live in the RTL module they check, under
`ifdef FORMAL`. The `.sv` harnesses in this directory hold the proofs that
connect several modules or compare two instances of one. `read_slang` defines
`SYNTHESIS` by default unless the task passes `--no-synthesis-define`.
Pass `-DFORMAL` to include the inline `ifdef FORMAL` blocks, such as
`async_fifo`'s reset-contract assumptions. Because `read_slang` keeps `(* anyconst *)`
as an attribute on an undriven wire and `free_undefined.ys` (`setundef -anyseq`)
turns it into a per-cycle free input, `read_slang` harnesses that need a
trace-constant value must sample an `(* anyseq *)` input during reset into a
held register. A fast check rejects any active `(* anyconst *)` in a `.sv`
file under `formal/` elaborated by `read_slang` unless that line or the line
before it carries `// anyconst-free-input-ok: <reason>`.

Run `./scripts/frost.py formal --target <name>` for `rob_serializer`,
`issue_lane_tag_bit` or `cdb_live_value_restore`. Each runs `prove` and
`cover` with a 90-second limit per task. The restore target also runs
`valw_prove` under the same limit with 154-bit producer and tree values.
Both combinational targets use depth 2 for induction and reachability.
The serializer uses unbounded PDR with the proof depth option set to 8
and a separate depth-12 reachability search. Its retirement check applies
the ROB's ready, exception and recovery gates to the serializer's retirement
stall output. The parent ROB checks the actual commit and start signals.

Run `./scripts/frost.py formal --target fp_pipe_lzc` to check the production
leading-zero trees. Both depth-2 tasks have a limit of 90 seconds
each. The harness uses an unconstrained input, no assumptions and no state.
The script requires three assertions and twelve covers. As a negative
control, temporarily change only the harness's `.i_value(value)` binding to
`.i_value(value == 3 ? Width'(1) : value)`. The two low bits then disagree
with the reference on input 3 and the proof must fail at every width.

The [operand-independence proofs](operand_independence.md) enumerate the
implemented Zkt/Zvkt instructions, their execution paths, the shared public
controls and the limits of the two-copy completion and handshake properties.
The scalar product proofs compare the three vector widths and the
scalar-only build and require both shared side ports to stay idle.
The [scheduling checks](../tests/test_operand_scheduling.py) trace drivers
through dispatch, scalar register files, rename, stations, bypasses, FP
slide and vector configuration result arbitration, CDB, ROB, store
commit and discard, commit buses, connections to vector
issue and vector arbitration under equal peer controls. At equal byte
enables they also check the vector register file's banks and selectors. The
`cpu_top_operand_timing` cocotb program runs a finite VLEN 256 simulation
comparing all five issue ports, grants, active vector register
addresses, vector performance events and bus traces. The
[form checks](../tests/test_operand_forms.py)
test the assembled selectors against the actual scalar and auxiliary
vector proof assumptions. The simulation checks the corresponding issue
ports and instruction words.

At VLEN 256 and 512 the default slide and group tasks use four FP lanes.
The hosted `slide256_lanes2_prove` and `slide512_lanes2_prove` tasks in
`zvkt_exec` and `group256_lanes2_prove` and `group512_lanes2_prove` in
`zvkt_group` instantiate two. Both full lanes keep their checks. Only the
four-lane builds have extra lanes to check for idle state.

At VLEN 128, 256 and 512, `zvkt_exec` compares the integer executor's
port reservations, read pauses and stream readiness. For both copies,
it proves that the multiply stream flags its last read exactly when the
beat index equals the limit, even during a paired pause. Separate covers
reach a last-read replacement, a finishing write with a successor, and
resumption after a paired FP grant. The FP slide tasks check dependency
masks and the absence of paired requests. All three executors compare
four read selectors from the first accepted instruction onward, and
the destination on each enabled write. The group check compares rows
on issue and destinations on active writes. All four paths check byte
enables and performance events for equal execution predicates. Carry,
borrow and merge bits remain free. The integer proof also checks the
destinations and byte enables of live forwarding slots. See the
[mask conditions](operand_independence.md#byte-enables) for the exact
comparison points. Crypto covers exercise dependent stream handoffs
including the early AES tap, distance-four forwarding and the split
SHA-512 write tap at VLEN 128.

The off-head VMV.X.S target uses the `vec_unit.sv` region preserved in
`zvkt_vtox_body.svh`; `tests/test_zvkt_vtox_projection.py` checks that its
executable tokens match the production source. Layout and ordinary comments are
ignored, strings and synthesis directives in comments are compared, operators
compare as lexical tokens (`&&` differs from `& &`), and a mismatch names the
first differing token in each file. The two helper functions and the start of
the region are found by name in the token stream, so indentation, spacing and
sharing a line with the previous item do not matter, and an attribute written
before a declaration is part of the compared text. Each must be declared exactly
once in the file, as a module item of its own directly in the module (not in a
generate or other block, not as the body of an `if`, `else` or `for`) and
outside conditional compilation, because the text cannot tell which of several
declarations, or which branch, is live. The check does not expand the
preprocessor. Anywhere in `vec_unit.sv` it refuses a `define`, `undef` or macro
use, because a macro can build the name of a declaration, and any `include`
except the store-walk proof inputs under `ifdef VEC_UNIT_STORE_WALK_PROOF`. It
also refuses a conditional directive that shares its line with other text or
takes anything but one name; the compared text itself holds no directive at
all. Each branch of a conditional must open and close its own blocks, generate
regions, functions, cases, modules and parentheses, and a conditional directive
in the module must sit between whole module items, not inside one (such as after
the `if (cond)` of a generate whose body is the next item), so a declaration
nests the same way under any defines, and the file may hold only the module
`vec_unit`.
Neither file may hold a control character other than tab and newline, or a
backslash outside a string or comment, because tools split such text into
tokens differently (an escaped identifier can hold `//`). It also stops when
it cannot match the module and block structure. The formal runner
enforces the same check, and each off-head task's CI reuse key includes both the
production source and the projection checker. The projection includes the
production port-4 arbiter and compares its request and retained grant between
copies, alongside the off-head control and active read address.
At VLEN 512 the copies share an arbitrary bit per ROB entry for a matrix
destination spanning sixteen registers. When that bit is set, the high
part of the off-head comparison checks register bit 4 alone.
The target also checks that partial flushes pause completion and preserve older
pending results, including a grant offered during the pause. A granted result
may admit the next pending tag on the same edge; assertions preserve the old
result until its grant and check the new tag in the operand-check state. Covers
reach both the handoff and completion of the following result.

The predictor comparisons use the `predictor_reference/` sources from commit
`89670c4757ebcc7c2d84491b28caebd02a1ff4a8`. The reference keeps its own
instruction definitions, decoder and target helpers. Its package differs from
that commit only in `RasDepth`, which must equal the core's so that the packets
on both sides have the same width. A fast test checks this and the Git blob ID
of each copy without needing repository history.

`vec_int_exec_mask` checks the production `vec_int_exec` packed mask logical
path at VLEN 128 against the [RVV 1.0 mask logical
semantics](https://docs.riscv.org/reference/isa/v20260120/unpriv/v-st-ext.html).
Its reference selects one result bit from a four-entry Boolean truth table
for each index in `vstart <= i < vl`, retaining every other destination bit.
Retaining tail bits is this implementation's permitted tail-agnostic choice.
All eight operations (`vmandn`, `vmand`, `vmor`, `vmxor`, `vmorn`, `vmnand`,
`vmnor`, `vmxnor`) and the equal-source aliases (`vmmv`, `vmclr`, `vmset`,
`vmnot`) are included. This checks the executor's use of `vstart`; the
architectural CSR clear belongs to its caller. The 24 cover goals
use BTOR and replay the resulting witnesses in Yosys.

The harness issues one instruction after reset. Register addresses and all
32 initial register images are symbolic. A byte-write register file with
two-cycle reads models source/destination overlap. When both sources name
one register, the second read port can return an independent symbolic
value. This exercises the executor even with inputs that the register
file cannot produce. The reference uses one value for both operands.
The `vmset` and `vmclr` covers require different low bytes on the
two copies with all eight bits active. `vstart` spans the full input range
and `vl` spans zero through VLMAX for every legal
SEW/LMUL at VLEN 128 and ELEN 64, including `vl=128`. Only the instruction
class, legal vector settings and that `vl` bound constrain the inputs.
The actual executor and its arithmetic submodules are elaborated together.
No executor state or arithmetic result is assumed or replaced.

The depth-12 BMC checks each write's destination, byte enables and enabled
bits, the number of beats, saturation remaining clear, completion by cycle
9, the final destination and an arbitrary other register. The deadline
assertion also covers `vl=0` and `vstart>=vl`, which must complete without a
write. Twenty-four covers reach completed nonempty executions of all eight
opcodes and four aliases, positive `vstart`, a partial upper beat, zero
`vl`, a nonzero empty body, disjoint operands, each destination overlap,
destination v0, full-length two-beat writes and the 63/64 restart boundary.
Both tasks run in the parallel `test-formal` matrix of
[`.github/workflows/ci.yml`](../.github/workflows/ci.yml), with per-task SBY
and runner allowances calibrated to at least 2.2 times their measured runtime
under parallel load in [`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/).
Container runner measurements on 2026-12-02 recorded 180 seconds for `bmc` and
75 seconds for `cover` (serial). Fast checks enforce exclusive task selection,
matching limits, and the 2.2-times parallel budget margins.

`rs_int_equiv` compares the complete integer reservation station with the
[frozen reference](rs_int_reference/README.md) at 16 rows with an eight-row
second-port window and age scheduling disabled. The comparison uses four
issue-tag banks, two external lane exports, internal back-to-back wakeup on
the first issue port only (`B2B_PORT1=0`) and dual issue. The core also
enables age scheduling, a 16-row second-port window and back-to-back wakeup on
the second port. Those settings have separate checks: `rs_age_branch_selector`
and the age tasks of `rs_b2b_wakeup` and `rs_stage2_payload_equiv`. All 76
original input/output ports retain their real widths. The comparison also
checks the admitted-lane export, with
the three admission inputs explicitly bound to the original defaults. The
reference has no FP-store flag, so its adapter ties `o_has_fp_store` to zero,
which the integer station must match.
The frozen comparison runs without RVY. Two outputs exist only with RVY.
`rvy_rs_shift` compares `o_issue_shift_amount` to the primary issue
packet and `rvy_mem_bounds` compares `o_mem_bounds_pending` to the
issued memory authority. Each comparison holds from the first payload
load (requiring a one-hot primary winner mask for `rvy_rs_shift`), including stalls and invalid packets, in both RVY configurations.
The station's two dispatch-lane inputs are free inputs shared by both copies.
`DISPATCH_CDB_2_VIEW` keeps its default, off, so the comparison also shows that
they affect no output or state. The frozen reference gains only those unused
input ports and a validity alias; its implementation bytes remain unchanged. The independent `rs_b2b_admission`
induction covers the registered guard, both guard states and reopening. Every output is compared in the same cycle, including idle
payload, status, branch observations, pre-issue arrays, head queries and
performance events. The entire mapped register and payload-memory state is
also compared: 392 registers containing 21,793 bits in each copy. The runner
checks these observations against the compiled model before accepting a pass.
Each adapter is elaborated and opened before flattening or saving it. Typed
interface declarations let the standalone frontend check imported model ports;
the proof replaces those declarations with the compiled stations before
elaboration, and the register/state audit rejects incomplete replacements.

The initial edge resets control while both FU-ready inputs are low, leaving
arbitrary paired payload state intact. Subsequent resets, flushes, FU readiness,
CDB metadata and values, repairs and dispatch payload are free. Dispatch obeys
capacity and intent admission rules; blocked intents can still write free rows
speculatively. Partial recovery cancels dispatch validity but may retain intent;
full flushes may coincide with stale packets. There is
no assumed row, opcode, hint, selector or lane invariant. Assertions prove
valid-row opcode/class/hint consistency, all four selected-hint/presence
relations, every lane-1 copy's equality to stage-2 validity, ready vectors,
issue masks, occupancy transitions and all output/state equalities together
by induction from reset. Neither design cuts readiness, payload, selection
or lane feedback.
An asserted harness-start relation records that the first edge has occurred,
so induction can use the prior state without an extra unrolling step.
Separate register-word equalities repeat the full state relation, exposing
paired words for solver substitution. Preparation flattens the comparison
hierarchy after the runner's compiled-model audit snapshot is written.
The proof starts a fresh solver for each query so the equalities can be
simplified again; cover uses incremental solving.
Cover retains machine-readable witnesses while suppressing optional VCD
dumps, whose internal-signal evaluation is expensive in the flattened model.

The covers include consumers of either lane, simultaneous source wakes, a
held producer, port-1 issue while port 0 is blocked, branches below a candidate,
empty/full windows and a full station, deferred delivery, partial flushes with
retained dispatch intent, full flushes with stale packets, concurrent issue and
allocation, and reuse of a removed row.
The existing ALU-connected `rs_b2b_wakeup` tasks retain their integration checks.
Both `rs_int_equiv` tasks run in the parallel `test-formal` matrix of
[`.github/workflows/ci.yml`](../.github/workflows/ci.yml). Complete Docker
invocations measured 559 seconds for
`prove` and 403.127 CPU seconds for `cover` (including model preparation and the
runner's undefined-opening and compiled-model audits). The
current parallel-calibrated allowances and shard budgets live in
`formal/rs_int_equiv.sby`, `tests/test_run_formal.py`, and
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/),
set to at least 2.42 times each measurement for two workers.

The script adds output observations with `add -output` and connects them to
existing nets without replacing any functional driver. The runner pins both
assertion sources, the complete elaboration and observation commands, task
options and the reference bytes. It also checks that the two compiled copies
share every input and that their state observations cover every register bit.
Before flattening, explicit guards require all 161 assertions, seven input
or initial-state assumptions and 15 covers in the compiled comparison.

Run through the pinned Docker image:

```bash
./scripts/frost.py formal --list-targets                            # targets, their tasks, and task descriptions
./scripts/frost.py formal --target trap_unit                        # every task of one target
./scripts/frost.py formal --target pc_tage_events --task pc_tage_events_prove  # one task of one target
./scripts/frost.py formal --task bmc                                # one task on every CI target that declares it
./scripts/frost.py formal                                           # all CI targets
```

| Task | Checks |
| --- | --- |
| `bmc` | Every assertion holds on every trace up to the script's depth |
| `cover` | Every cover statement is reachable |
| `prove` | Every assertion holds in all reachable states (k-induction or ABC PDR) |

### L1D read returns

Run `./scripts/frost.py formal --target coherence_l1d_return` for all five
tasks. The controller has two sets, one way, three miss
endpoints, four store records and eight read IDs.

`prove` and `prove_serial` use four-step induction with write overlap enabled
and disabled respectively. Only the reset inputs of the 64 data bits and
one error bit on the actual return registers are replaced with free values.
An assertion checks those values reach the outputs on every sampled reset.
An independent resetful writer tracks round-robin row selection, bypass
priority and stalls. After reset, valid and ID must always agree. Data and
error must agree whenever either writer offers a response, even during
backpressure or fatal stop. Idle data holds its previous value, which can
be arbitrary until the first write. An open idle edge clears error.

`consumer_prove` checks the router and load queue in one step with arbitrary
register state. It allows any invalid cached payload and checks the winning
source, response acceptance, data writes, fill, CDB, AMO and reservation
effects. All three proofs have a 180-second limit.

`cover` and `cover_serial` each have 19 goals, depth 48 and a 600-second
limit. Only these tasks drive request and grant histories. They reach each
return path, a row beating a different hit, GrantFail with zero data,
stalled and blocked responses, fatal stop, ID reuse and a busy reset with
its first new response. The overlap witness distinguishes the retiring
grant from a successor lookup on another set and endpoint. The serial
witness keeps the successor waiting through commit.

### L1D store way reuse and the next load

Run `./scripts/frost.py formal --target coherence_l1d_reuse`. The two
104-frame tasks exercise the controller from reset with four ways, two
sets, three request endpoints, eight store records and overlapping writes.
The home stalls each request for one cycle, grants it, then releases the
endpoint on completion. Probe replies and CPU read results are accepted
immediately.

Two stores first bring A and B into different Modified ways of the same
set. The next stores target A, B and A with independent nonzero byte
masks. One more write merges into A on the edge where B retires and
seals A. A probe for A arrives on the reuse cycle or one of the next
three cycles. It must wait for the write and see the merged bytes. Two
loads then read B and A with the same arbitrary slot ID.

The 16 assertions compare the saved way against the warm-up writes and
the data against a per-byte history. B must hit. A must hit after a
snapshot. After invalidation the isolated load of A must offer one GetS
four cycles after issue and keep it stable through the stall. The shadow
lookup must agree without allocating a second request. The trace must
drain by cycle 101, including six store acknowledgements, five record
retirements, the probe and both loads.

The two covers exercise a snapshot on reuse and an invalidation two
cycles later in separate traces. Both require a changed byte on the
sealing edge, a byte kept from the promoted store and a byte untouched by
both writes. The checks concern one dword per line and the specified
service schedule. They do not establish progress with arbitrary traffic
or a later store reacquiring permission. In `Coherence L1D 1`, `bmc`
allows 300 seconds and `cover` allows 240 seconds.

### Overlapping L1D writes

CI runs `overlap_array_prove`, `overlap_l1d_prove` and
`overlap_array_cover` for `coherence_l1d_overlap`.
The proofs check write retirement, physical BRAM row exclusion, reader
ownership and read-overlap cancellation on store pushes, pending twins and
store-blocked slots. The four-way array witnesses exercise independent
dispatch, same-set blocking, hit-port and hint conflicts, drain, tag-only
update and reset. The controller proof uses one way. Select the target
explicitly to include `overlap_bytes_bmc`, `overlap_l1d_cover` and
`overlap_trace_bmc`. The diagnostics exercise different-set lookup, same-set
blocking and UpdateWait store-push cancellation with stalled completions. Add
`--task` to run just one.

CI also runs `coherence_l1d_local_overlap` on the one-way and four-way
three-endpoint ownership models. The two unbounded proofs count from
each accepted write and check `update_done` against that independent count.
For non-maintenance operations in `UpdateWait`, they check the saved write
actions, commit, store pop, endpoint installation and read-owner clears.
They also check local atomic completion and that a successor grant uses a
different endpoint from the retiring grant.

Only the two cover tasks schedule public requests. They retain all transitions
from reset and query five witnesses at step 20 in each geometry. A tag-only
probe completes while `update_ready` is low. A local atomic write and three
handoffs (grant to grant, store to read and grant to store) each see high
`update_ready` while the masked write is pending and low `update_ready` at
completion. These are witnesses in the local cutpoint model. The connected
array prevents high readiness during that pending cycle.

### L1D frozen victims and Put payloads

CI runs both targets below.

```bash
./scripts/frost.py formal --target coherence_l1d_put
./scripts/frost.py formal --target coherence_l1d_put_home
```

The controller model uses two sets, one way, three miss endpoints and four
store records. The first clock resets arbitrary state. All later resets and
traffic are free in the proofs. The script substitutes independent binary
values for the 256 Freeze data bits and the 256 data bits in each Put slot
on every reset. The two 292-bit packet muxes keep their header and
maintenance resets. The array, controller and both endpoints stay connected.

The depth-2 induction tasks `prove` and `prove_withdraw` enable write overlap.
`prove_serial_keep` and `prove_serial_withdraw` use serial writes. Only the
withdraw variants suppress an absorbed W offer. Each checks the entire row
on Grant, Twin and maintenance entry to Freeze, including bank ownership,
response data validity and the three store-bank taint assertions. The
writer invariant includes the store that enters Update from Lookup by
reusing a Modified way. A separate resetful packet writer, two reference
endpoints and a selector check the capture, lifetime and every W offer,
including the first cycle of a stall.
A probe saves the matched generation before the reply copies it. The
comparison follows that copy through R independently of slot retirement.
A separate check tracks a filter answer and its canceled lookup through
independent R acceptance and controller stops. The lookup stays canceled
until the controller advances, even when the stop input pulses.
Invalid reset payloads may differ until their first write.

The depth-180 `cover` and `cover_withdraw` tasks drive stores to both sectors,
a conflicting zero write, probes and maintenance. Their 16 goals each include
both slots, a line hit and a sweep, snapshot absorption before WA, and use
of both slots with different bytes after reset in Freeze or stalled Present.

The depth-4 `coherence_l1d_put_home` induction composes at the channel pins.
It accepts arbitrary packets with independent idle W data and checks the
real W, R and WA links with zero through three stages. The one-way home
has one engine, one fill and two Put slots. Checks cover its W selection
before acceptance, Put storage, reply bytes, acknowledgement keys and WA
arbitration. These are payload and transport properties. They impose no
progress requirement on the peer. Both targets allow 300 seconds per proof
and 720 seconds per cover.

### Within-instruction vector FP reads

These targets take explicit numeric configurations. Use
`./scripts/frost.py formal --target vec_fp_refill_identity` to run the
on and off variants. Unprefixed tasks compile `FROST_VEC_FP_ROLLING=1`.
Tasks prefixed with `original_` select zero. The targets retain the
same five-read, two-write register file interface in either configuration.
For `vec_fp_cut`, `vec_fp_roll_unit`, `vec_fp_roll_csr` and `vec_fp_pair`,
use the outer
prefix `lanes2_` for two lanes at VLEN 256. The same tasks without it use
four lanes. For example, `lanes2_original_bmc` selects two lanes without
general read-ahead in the cut and unit targets. Each pair of tasks has
the same depth, engine and inputs except for the lane parameter.
The two-lane cut also proves that general read-ahead needs at least two
beats per group. Its snapshot check includes a matching transfer from
the separate BF16 reader when enabled. Besides the eight-register replay,
`general_bmc` checks arbitrary instructions for 16 frames from reset.
The induction runs a new solver for each query.

CI selects `vec_fp_cut:lanes2_general_bmc`,
`vec_fp_pair:lanes2_accumulate_bmc` and `vec_fp_roll_unit:lanes2_zero_bmc`.
Use an explicit target and task to run the other configurations.

| Target | Induction, BMC, cover depths | Scope |
| --- | --- | --- |
| `vec_fp_cut` | 8, 16, 64 or 72, 96 | Phase and current write equations, BF16 snapshot capture from the saved group, owner and age with two lanes, original registered schedule with both readers off, and an eight-register FMA replay. Both original-reader replays check each write address and byte mask and require every beat to drain to idle in 72 frames. The rolling replay uses 64 frames. `general_bmc` checks arbitrary instructions for 16 frames |
| `vec_fp_roll` | 16, 64, 160, 192 | The four BMC tasks per mode partition native half, native single, widening half and widening single. Each checks pair positions, canceled early reads, retained operands, source rows and partial tails. With the repeated `0xf3` mask, ordinary reads skip the empty pair at positions 2 and 3 of each byte. The reference reads the mask independently and the cover reaches position 4 after one launch. Rolling reads visit the empty pair without launching. The ordinary schedule also checks for three launches per mask byte at drain. The rolling walks require read-ahead to resume after a stalled row refills. Each walk instantiates all four choices for the reset-sampled delay. The local proof retains arbitrary per-lane stalls. For these instruction shapes it proves that the separate two-lane BF16 reader cannot install a row. The two inductions and `stall_cover` allow 1,800 seconds each. Rolling covers also witness native double (`roll_short`), `vfmadd`, `vfcvt`, `vfwadd.wf` and `vfwadd.wv` across eight words. In the original schedule the four identical stream decode checks merge into one at preparation. `stall_cover` searches 64 clocks. |
| `vec_fp_refill_identity` | 12, 80, 128 | Owner, word, route and row checks at the transfer. The two read stages use the actual register file in the bounded runs. |
| `vec_fp_roll_double` | 160 | The local `double_bmc` and `original_double_bmc` walks check native FP64 group positions, retained operands, and partial tails. The first checks cancellation and refill. The second checks the launch count and skipping empty masked pairs across register boundaries. |
| `vec_fp_roll_lanes` | 24, 128, 160 | Real arithmetic lane readiness, latency changes, exclusion, fixed exact products and an iterative divide |
| `vec_fp_handoff` | 24, 160, 192 | Two registered owners, early finish, transfer debt, returned exceptions and slot reuse |
| `vec_fp_roll_unit` | 2, 160, 256 | Allocation, retired arithmetic, selected FP ports, redirects and speculative reservation removal in the vector unit |
| `vec_fp_roll_csr` | 16, 384 | CPU commit, CSR flag merge and suppression, rounding mode and pending status, including BF16 matrix completion. The rolling inductions run in CI with two and four lanes. |
| `vec_fp_roll_sum` | 16, 160, 256 | Accumulator feedback and original group boundary reads. `long_cover` searches 3,072 clocks for the 128-term FP16 sum and next acceptance. |

`vec_fp_roll_csr:prove` and `lanes2_prove` follow the matrix class and flag-writing format
from allocation to the active CSR entry. They check that a joined FP
instruction retains that entry, that the BF16 controller owns the last
column through the drain and that its report cannot outlive that owner.
Product and addition cells return arbitrary values and flags. Use the
`cover` task for the matrix flag witness.

The local tasks `vec_fp_roll:prove` and `original_prove` explicitly select
two lanes and use a fresh Boolector query per induction and reset step.
Complete runs with and without read-ahead took 181.179 and 110.240 CPU
seconds respectively within the 1,800-second limit. The bounded walks
and cover tasks keep their own engines.

The transition proofs check local invariants with recurrent reset.
The phase, stream and refill proofs compare each 32-bit slice's word,
position and load enable with the shared decision. This includes an
inductive check that a missed take preserves all three banks.
In `vec_fp_refill_identity` the two-lane induction with read-ahead
checks that only the selected single-precision FMA enters predecode,
no dedicated BF16 snapshot is active or installed, and no rolling
group has just one beat. These are asserted invariants. In particular,
an installed BF16 snapshot could otherwise explain skipping the
address stage after a rejected response in an arbitrary induction state.
The bounded traces check additional reset-to-drain schedules. The stream
and fixed-service models have symbolic arithmetic results and flags.
The service model uses nine clocks for a native FMA, eleven for
a widening FMA, eight for float to integer, ten for integer to float
and four or eleven for widening or narrowing float conversions.
The real-lane check compares the FMA delays with the same model.
The ordered adder uses three clocks for FP16 and four for FP32 and FP64.
Widening takes two additional clocks.
In the separate sum unit's absence, the 128-term FP16 witness uses the
ordered adder. It starts at clock 10, adds seven clocks at each of
seven register boundaries and writes at clock 445. BTORMC checks both
160-frame handoff tasks and searches for the long sum witness, which
uses Yosys VCD replay. Numerical validation uses the actual lanes,
SoftFloat and the separate Spike transcript. A cover task alone establishes
reachability only. The connected tasks have explicit local timeouts
separate from the measured CI memory jobs.

The four `vec_fp_roll_unit` inductions check queue occupancy and issue
with two or four lanes, with and without read-ahead. The first two
commits can push only at clocks 4 and 5. Neither widening instruction
can join a packed dot. The proof bounds the tail, relates the pointers
to the count and checks the pairing bits in both slots after insertion.
This rules out a spurious joined issue that could bypass the usual
FP ready check in an arbitrary induction state. The proof checks these
facts alongside the original seven assertions at depth two. It has no
input assumptions and allows another reset on any clock.

The first committed widening instruction starts at clock 5 after reset
and writes 48 elements. The second writes 40. A two-lane beat writes
eight bytes, a four-lane beat sixteen. This gives 44 or 22 writes.
The second start follows the last beat of the first instruction.

| FP lanes | Writes | Second start with read-ahead | Second start without read-ahead |
| ---: | ---: | ---: | ---: |
| 2 | 44 | 33 | 53 |
| 4 | 22 | 22 | 41 |

The four-lane reader spends an extra clock on extraction with read-ahead
because each row spans only two beats. Without read-ahead each of five
row crossings costs four clocks.

The vector-unit safety tasks retain the production arithmetic modules
and the full bounded checks keep symbolic arrays. `vec_fp_roll_unit:bmc` and
`original_bmc` therefore need about 56 GiB of free memory for all 160 steps.
A run that stops for memory covers only the steps it has passed. The check that
both instructions have finished begins at step 140. For the unit covers and the 160-frame
`zero_bmc` variants,
unspecified initial bits and the VRF read data are set to zero. Both unmasked
widening multiply-accumulates read positive zero and write positive zero,
so the image is self-consistent across both instructions. Redirects and
partial flushes are symbolic. The address, issue, write and completion
checks use the same harness in safety and reachability runs. The
zero-data checks exercise the assertions on this concrete input image.
They give no guarantee about other arithmetic values or initial images.

The CPU CSR target uses induction for all four combinations of lane
count and read-ahead. Each checks the same 16 assertions with three
assumptions at every step, including the first 192 clocks. The separate
384-clock searches keep the arbitration logic needed for witnesses.

Retirement is checked at the boundary of a ready ROB
head. A symbolic allocation provides the matching instruction, class,
tag and fault to the vector unit before the head can retire. Tags
alternate to separate successive commits. The head can represent OP-V,
OP-VE, a non-translation CSR or a scalar flag source. Covers permit a
second scalar report beside a scalar head. Safety also permits that report
beside a vector head. The input stream excludes speculative execution,
memory operations, vector configuration changes and other serializing
instructions. The ROB serializer and commit gates, registered commit buses,
CSR wait and acknowledgement, vector queue, FP control and context
reports, scalar merge and CSR file remain connected.

The script replaces fetch, prediction, dispatch, scalar execution,
memory, interrupt and trap producers, VRF data, integer and crypto
executors, FP lanes and ordered arithmetic with free outputs. It also
frees unrelated ROB fields, retirement holds and vector configuration.
Safety varies memory and group hazards independently. Covers retain
the corresponding arbitration. The first clock resets the design.
Integer and crypto stream readiness and integer finishing require a
prior issue on the same client since it was idle. Queue occupancy,
ownership and CSR exclusion are checked properties. A paired reader,
a busy FP port, a live FP context and an active BF16 matrix operation require an
active FP flag owner. The witnesses show
reachability under these interfaces and do not certify a complete CPU
instruction stream or numerical FP results.

### Packed dots beside FP

These targets compile the vector executors with
`DOT_PAIR` or `DOT_FP_PAIR` set. For example,
`./scripts/frost.py formal --target vec_fp_pair` runs every task of the third
one.

| Target | Tasks and depths | Scope |
| --- | --- | --- |
| `vec_fp_pair_queue` | Hosted `prove` and `registered_prove` 12, local `cover` and `registered_cover` 30 | A four-entry reference queue checks order, data, count and once-only delivery under any grants, with direct and registered data output. |
| `vec_int_slot` | `prove` 7, `cover` 46 | Induction admits repeated packed dots at legal handoffs and arbitrary unannounced read data. It checks announcements, read spacing, the low 32 bits of each multiplier operand and full destination beats. Cover searches for two dots with quiet unannounced data. |
| `vec_fp_pair` | `convert_bmc`, `accumulate_bmc` and `rolling_bmc` 76, `widen_bmc` 84, `convert_cover` and `accumulate_cover` 92, `widen_cover` 102 | `vec_fp_exec` runs one sharing instruction from reset to idle. A read request can be refused, but not twice in a row. Writes can be withheld for eight clocks in total in the bounded tasks and for 28 in the covers. Each register row holds a fixed pattern. One fixed value stands for a row that the instruction has overwritten, an unused port and a clock that answers no grant. The checks cover the captured operands, one write per register with all its bytes, pending masks, flags and completion. A separate launch history checks every lane response at ten, nine or eleven clocks for conversion, accumulation or widening. Conversion uses the two general lanes in both configurations. The other forms use all lanes, reserving one complete row every four launches with two lanes or every two launches with four. The covers exercise denied writes, fill all four queue entries and convert in place. `rolling_bmc` enables read-ahead for other instructions. |
| `vec_pair_walk` | `bmc` 24, `accumulate_bmc`, `widen_bmc` and `convert_bmc` 58, `cover` 90, and each of the five with the prefix `rolling_` at the same depth | One program of six instructions with free register groups goes through `vec_unit`, `vec_engine` and the executors. The first is a packed dot, the second an FP instruction that can join it, and the rest any sharing forms. The program has no memory operation, flush, fault or nonzero `vstart`. Register reads and lane results are zero, so data are not checked. The simulation checks of those four modules are the properties. The checks of other modules, such as `vec_fp_contexts`, are not compiled. `bmc` leaves the FP form and the commit stalls free. The longer bounded tasks fix the form and commit without stalls. Both cover tasks retain the goals with a first FP accumulate and also seek a deferred widening write. At most five other instructions can each compete for four writes. This cannot test the cutoff after 32 denials. The `rolling_` tasks enable read-ahead beside port sharing. `rolling_cover` also reaches an instruction that reads ahead after a joined one. |
| `vec_pair_walk` | `starve_bmc` and `starve_cover` 162 | A full dot, a disjoint `vfmacc.vv` and 24 more dots to the same accumulator with read-ahead enabled. The stream respects queue backpressure. The check counts consecutive FP write denials, checks all four grants at the write port and requires service and drain by clock 160. |

A six-instruction walk with one joined FP instruction allows at most 20
competing writes. The issue cutoff needs 32 consecutive denials. The longer
walk covers a waiting FP word at the cutoff with a dot that could otherwise
issue. The issue decision is registered, so a dot can still issue on the
first clock of the cutoff. Subsequent dots wait. A second cover follows the
blocked word to its grant. This walk uses the engine's own arbitration.
The stall assumptions of `vec_fp_pair` apply only to its standalone checks.

The first two targets prove small blocks by induction. The last two are
bounded and hold only to the stated depth, for one instruction and for one
program from reset. Every target checks a single copy of the design. None
compares sharing with the exclusive schedule, and none proves the port
arbitration of `vec_engine` by induction. In CI, `vec_fp_exclusive` proves by
induction the issue rules of `vec_unit` that keep port sharing and read-ahead
apart. `vec_dot_fp_pair` checks numerical results, flushes, traps and restarts
in simulation.

`vec_pair_walk` and `vec_pair_bf16` also set the one-thread limit in
their Yosys scripts. With several threads, `opt_clean` of
Yosys 0.70 can remove write ports of a memory that is in use, because one
thread rebuilds a hash table while others look up memories in it (upstream
Yosys issue 6418). The proof would then check a design with a memory that is
never written. `vec_pair_walk`, with 106 written or initialised memories, lost
write ports that way, and so did a small test design with 51. No rule for which
designs can be hit has been established here.

### FP sums in their own unit

CI runs the eight ordered and eight unordered tasks of `vec_fp_sum` in
`Vector and floating-point 5`. The twelve executor and three memory tasks
of `vec_fp_release` run in CI. Use `./scripts/frost.py formal --target vec_fp_sum`
or `--target vec_fp_release` to run a whole target.

| Target | Tasks and depths | Scope |
| --- | --- | --- |
| `vec_fp_sum` | Ordered `prove` 3 and `cover` 24 with a queue of four beats; `counts_prove`, `slots_prove`, `bounds_prove`, `order_prove`, `data_prove` and `ports_prove` 3 with the full queue of 32 | Beats arrive with any mask, any gaps, any rounding mode and any operands, and reset can come at any time. The adder is open: it returns arbitrary values and flags 3 to 15 clocks after each launch, a time that is fixed during one sum. Addition n gets the n-th active element and the result of addition n-1, or the seed. A widening addition keeps its operands, widths and rounding mode, and nothing else launches, until the clock that returns its result has passed, as `vec_ordered_sum` requires. A waiting element launches once nothing is in flight, or in the clock that returns a same-width addition. The number of additions, the final value, the flags and the target register are checked at completion. A sum never stops while it has a beat or an addition to finish. |
| `vec_fp_sum` (`unordered_*`) | Seven proofs at depth 2 and cover at depth 24 | Two copies share the widths, length, register data and beat schedule, with independent masks. The proofs check identical position pairs at every node, including when a node copies its only live input or stays empty. They also check operand use, flags, ownership and completion at both queue sizes. |
| `vec_fp_release` | `prove`, `wire_prove`, `rolling_prove`, `pair_prove`, `two256_prove` and `two512_prove` 3; `bmc` 16; `cover` and `two512_cover` 24; `rolling_cover`, `pair_cover` and `two256_cover` 40; `memory_bmc` 20; `memory_cover` and `queue_cover_release` 28 | With the unit, a finished instruction reserves only its destination. The first twelve tasks check `vec_fp_exec` with free instructions, register masks, read routing, port grants, data and lane timing. While an instruction still has registers to read, it is the one unfinished owner and all of its registers stay reserved. After that its destination stays reserved until it leaves. No register is captured for a finished instruction. A request is accepted only when every earlier instruction has finished or finishes on that edge. `wire_prove` takes register data without the extra output register, `rolling_prove` reads register groups ahead and `pair_prove` waits for port grants, the last two at VLEN 256 and replayed at VLEN 512 in `Vector FP 512`. `bmc` repeats the checks from reset, so that a fault in them gives a trace. The three memory tasks run `vec_fp_mem_overlap`'s queue configuration with contexts that release their sources: no vector load writes a register that an unfinished FP instruction reads or writes or that a finished one has yet to write, and no vector store reads a register with an FP write pending. |

The `vec_fp_sum` checks hold by induction for sums of up to four times the queue
depth in beats. The four local `lanes4_*` tasks repeat both proofs and both
covers with a four-beat queue and four lanes. The four-lane unordered cover
allows 32 frames and searches a single sum offered in consecutive beats with
the result held. It preserves all nine goals. No induction uses that schedule.
The other tasks use two lanes.
With the full queue, the
checks are split into six groups. Each group assumes only groups before it, so
the six tasks prove the unit only together.

For unordered sums, position zero labels the seed. The other leaves are
numbered by beat and lane, and a separate sequence labels internal nodes.
The proof tracks both copies' labels through widening, the partial FIFO and
returns. It checks each pair and the physical register transfers, with
independent arithmetic results and flags. A second check conserves an
arbitrary bit using XOR in place of addition. Copies and empty nodes use
the same return delay as addition, three, four or five clocks according to
destination width. The widening reference derives values and invalid from
raw fields and checks that only active conversions contribute flags.
The sum proof leaves addition arithmetic to `vec_ordered_add`. The executor
benches check the beat schedule and compare results and flags with SoftFloat.

### Replaying vector FP proofs at VLEN 512

`tests/run_vec_fp_v512.py` stages each source configuration and its inputs
in a private directory. It changes the top's VLEN and raises depth bounds
for longer traces. Run a target alone to visit its applicable tasks in
order, or supply task names after it. Use `--setup` to validate the tasks
and prepare the SBY input without starting a solver. Use `--timeout SECONDS`
to replace the solver limit per task. At 512, the `vec_fp_roll*` replays
default to four hours per task. Other replays inherit the source limit.
The source targets keep their original widths and budgets.

The long reset-to-drain BMC walks at 512 use BTORMC for
`vec_fp_roll`, `vec_fp_roll_double`, `vec_fp_roll_lanes4`,
`vec_fp_roll_sum` and `vec_fp_roll_unit`. This avoids expanding
each cycle of the register and operand arrays into SMT. The CSR
walk retains ABC. Both sum BMC tasks retain `--checkall` from their
source configuration. The 512-bit covers for `vec_fp_roll` and
`vec_fp_roll_lanes4` also use BTORMC. Yosys replays the witnesses.
Inductions and all remaining covers use the source engines.
The two-lane 512-bit rolling cover can stall early beats independently
to reach a blocked crossing after the operands swap. The four bounded
delay schedules remain fixed.
The unit covers use zero VRF data, now 2,560 bits across five ports. The ordinary unit safety walks keep symbolic arrays. The `zero_bmc`
variants use the same zero-data image as coverage.

The `Vector FP 512` job runs 23 replays in addition to the source
tasks. It checks the due position in all three configurations, rolling
and paired release, exclusion, idle integer slots, both lane counts in
the mode proof, the integer slot handoff, the four-lane pair queue and
the snapshot cut. Each safety task has its cover in the job where the
source supplies one for that configuration, except for the cut, which
runs only `prove`.
The 512-bit exclusion replay checks all 16 assertions and seven covers,
including `c_matrix`. The CSR replay includes the matrix BF16 controller.
It checks 16 assertions, nine rolling covers and eight ordinary covers,
including the matrix report.

The hosted limits in `tests/run_vec_fp_v512.py` allow at least 2.42 times
the measured container CPU seconds, in whole minutes. Each limit applies to both
the runner and SBY. With two workers, a 12 GB memory cap and 600 seconds
for setup, the job plan rounds up to 1,919 seconds. The job allows 78
minutes. The driver stages a temporary proof tree for each replay and
uses the same one-thread Yosys limit as the other proof runs.

```sh
./scripts/frost.py run python3 tests/run_vec_fp_v512.py vec_fp_due unpaired_prove
```

Use the same names as at 256 for `vec_fp_cut`, `vec_fp_due`,
`vec_fp_handoff`, `vec_fp_refill_identity`, `vec_fp_release`,
`vec_fp_roll`, `vec_fp_roll_double`, `vec_fp_roll_lanes4`,
`vec_fp_roll_csr`, `vec_fp_roll_sum` and `vec_fp_roll_unit`. Release
uses the rolling and paired tasks.
The refill identity induction proves that the unmasked FP32 command
uses four rows of `VLEN / 64` pairs. It checks that the phase copies
match the state and that a stale tag vetoes every operand slice.
The bounded checks exercise the physical register file.
The lane-only `vec_fp_roll_lanes` has no VLEN.
At 512 the two original-reader `vec_fp_cut` replays use 104 frames to
check all writes and the final idle state.

At 512 a two-lane register takes at least four beats. For this width and
lane count `vec_fp_due` covers the first request, a crossing, an advance
after the first row and the final crossing in place of the short-row
entry, crossing, cancellation and restart goals. The stall witness
checks that the due position survives and resumes. Four lanes retain
the short-row cancellation case with FP64. A full e16 m8 group requires
128 two-lane beats. The rolling walks allow 224 frames for the producer,
refills and drain. The long sum cover allows 6144 frames. A 512-bit proof
still requires the same free-value treatment and safety contracts as its
source. Large unit walks may exceed the memory available for local runs.

For port sharing, use `vec_fp_exclusive`, `vec_fp_pair_queue`,
`vec_fp_pair_queue_lanes4`, `vec_fp_pair`, `vec_int_slot`,
`vec_int_idle` and `vec_pair_walk`. Run `vec_fp_pair` again with
`--two-rows` for the 32-result panel. The four-row conversion can
need 32 beats. The cover driver permits 48 denied write clocks so
all rows can queue together. Safety uses the source stall bound.
The target `mutations` runs the planted faults from
`test_vec_fp_options_mutations.py` at 512 and checks the assertion name
and counterexample. The last-group fault issues an extra read even though
the due position is correct. The bound check compares the requested row
with the final group. Each of the eleven cases allows 300 seconds by default,
including SBY setup. Use `--timeout` to set both the inner solver limit
and the outer process limit in seconds.

For BF16, use `bf16_walk_v256` and `bf16_owners_v256` as source
names for the 512-bit driver. The watched word can be any of 16,
and the watched mask spans all 128 elements. Replay the rolling
bounded tasks of `bf16_off_equiv`, the mode tasks of `vec_fp_modes` and
both orders of `vec_pair_bf16`. Only bounded checks are expected to pass
for `bf16_off_equiv`. Induction also fails at VLEN 256. The witnesses
`pair_first_cover` and `pair_last_cover` must each reach all
three modes. A second program supplies two peer dots for contention.
Free values stay symbolic. The ordinary BF16 walk disables both read-ahead
paths. The mixed setting with only general read-ahead enabled is exercised
by the stream simulation. The sum command bit is checked while live,
and the sum handshake and busy state on every cycle after reset.
Run `tests/bf16_mutations.py` with
`--vlen 512` to use the wider stream, VMU, geometry and stress checks.

### Local FP lane checks

Use `--target` and `--task` together to run the 21 additional local checks.
The four sum tasks above use a short queue. The others are listed here.

- `vec_fp_lite_equiv` compares the reduced and full lane on supported
  arithmetic with shared symbolic arithmetic results. The two proofs
  check general and executor configurations. The executor-mode lane cover
  has seven goals. Two caller proofs and a six-goal VLEN 256 caller cover
  check when the four-lane executor may use each lane. They use abstract
  results, legal dispatch, no sum unit, no BF16 and no paired port use.
- `vec_fp_pair_queue_lanes4` checks order, data, count and once-only
  delivery with direct and registered output. Both have proof and cover.
  The queue has no byte-enable port. In the bounded `vec_fp_pair` tasks,
  `p_enable` checks all byte enables at the executor output.
- `vec_fp_roll_lanes4` checks rolling control by induction, exercises the
  FP32, widening FP32 and single-beat FP64 streams in three bounded tasks
  and includes a cover task.
- `vec_fp_modes` keeps `lanes2_prove` and `lanes2_cover` for two lanes.

CI runs `vec_fp_release` induction and cover with two lanes at each vector
length. The default uses 128 bits. The `two256_*` tasks enable read-ahead
and shared ports together. The `two512_*` tasks have neither option.
The separate rolling and pair checks use four lanes at 256 bits. A check
on the executor parameter catches a missing connection in both proof
and cover mode.

The executor inductions of `vec_fp_release` assume only that a request is
valid while the executor is ready. The executor BMC uses 16 frames.
The executor checks that the sum unit gets the adder output unchanged
except for unordered FP64, where valid, data and flags must match the
previous cycle. The adder output is arbitrary in these checks.
The bounded memory tasks use registers
`v8` to `v11` at VLEN 128 with both early loads and the separate sum unit.
They use the real issue queue, memory unit and FP reservation contexts
from `vec_fp_mem_overlap`. The engine schedule and head launches are
abstract. The head can launch with older arithmetic queued as long as the
descriptor fits and there is no staged push. In addition to the twelve
queue checks, `p_queued_load_held` requires the write hold in either load
context while older arithmetic remains queued. Covers reach a launch that
conflicts with a waiting FP instruction and an older FP issue beside a
held load of the same register. `memory_cover` checks fourteen witnesses.
`queue_cover_release` checks the release of a promoted load beside a live
FP owner from step 17, retaining all transitions from reset. These checks
concern register ownership.
The FP sum datapath is checked separately.

### Store, translation and recovery paths

All four safety models assume reset initially and use induction.
The modeled producers supply arbitrary inputs after reset. Their covers
exercise the interfaces and make no claim about an instruction sequence
from boot.

| Target | What the checks establish |
| --- | --- |
| [`tomasulo_translation`](tomasulo_translation.sby) | Depth two. The wrapper and DMMU translate loads and stores with arbitrary walk replies. Store faults produce the correct cause and virtual trap address and suppress both SQ updates. A successful SC reaches the SQ without the ordinary issue pulse. Load updates carry the address, tag, memory type and fault. The proof assumes initial reset and equal ROB head-tag copies. The 13-frame search has eight goals including page and access faults, cancellation and a late reply. |
| [`tomasulo_write_route`](tomasulo_write_route.sby) | Depth four. Check every launch between the SQ, write buffer and wrapper port, including direct mode after a fence. Drain and unbuffered packets carry their respective data, masks, addresses, sizes and sidebands. Direct writes return both completion and error. The proof assumes initial reset, SQ copy equality and equal ROB head-tag copies. The 20-frame search exercises absorption, drain, direct launch and acknowledgment. The separate `store_wbuf:bmc_deep` checks retained bytes and the last value in memory through 20 frames. |
| [`tomasulo_pullback`](tomasulo_pullback.sby) | Depth six. The CPU's decoded queue, tracker, dispatch and recovery controller stay connected with the backend and commit inputs free. A partial cut excludes both memory dispatch lanes on that edge and the next edge while the store queue rebuilds its tail. Checkpoint save and restore cannot coincide. Six goals in 14 frames include each recovery source, two-lane dispatch and dispatch after refill. |
| [`coherence_drain`](coherence_drain.sby) | Depth four. Follow a cached write in `frost_hart` through the router to the L1D store buffer push and the 512-entry deferred L0 update. The proof assumes initial reset, matching SQ write controls and sector, and equal ROB head-tag copies. For drains also check the L0 address, hashed index and tag. Check permission, payload, strobes and suppression of a hit while a lookup is pending. Four goals in 22 frames reach a conflict, full and partial masks and consecutive drains. |

The pullback and drain scripts use `memory_collect` after opening
undefined values. Grouping all ports of each memory before
`opt_clean -purge` lets Yosys discard memories outside the checks.

The write-route check stops at the wrapper port. It does not prove
eventual completion. The connected cache check exposes read requests,
fill and invalidation traffic, tag results, competing atomic operations
and downstream credit as free inputs. It checks the store-buffer input
and the deferred RAM write, without claiming L1D acceptance or eventual
installation. Direct SQ invalidation addresses are supplied separately.
The recovery check observes the two dispatch lanes upstream of SQ
allocation. It does not assume a legal ROB history or prove retirement
of the instructions after the cut.

### VLEN 256 issue and memory traffic

| Target | What the checks establish |
| --- | --- |
| [`vec_restart_queue`](vec_restart_queue.sby) | Depth-three induction from the sampled instruction, VL and live vstart at arithmetic retirement through the staging register, eight queue entries and engine pins. The tracker checks every valid slot and both pointer advances. The 24-frame covers exercise a stalled packed dot at SEW 32, LMUL 2, VL 15 and vstart 9 after the live input has gone to zero, a simultaneous handoff and the last slot before a wrap. |
| [`vec_vmu_write`](vec_vmu_write.sby) | Depth-two induction from each response sector at writeback to the VRF write port. An independent byte loop places the sector in the register group at its signed byte offset. It checks every data byte, enable, register number, cancellation and progression to the next row. Only the first reset is assumed. The proof begins after the VMU selects the response sector. A 14-frame cover requires an enabled write to byte 31 on the same port. |
| [`vec_vmu_route_256`](vec_vmu_route_256.sby) | The 41 routing assertions and two witnesses for forwarding a changed, nonzero byte, at depth 14. Two byte-element commands choose v8 through v15, eight page offsets, masks, pages and complete or partial registers. The spans are 0–31, 0–63, 5–46 and 35–62. The watched command is a load. The other may be a load or a store. Reply order, service stalls and write holds are free under the original interface rules. |
| [`vec_fp_memory_256`](vec_fp_memory_256.sby) | Fourteen frames with the shared ports and FP source release enabled. Thirteen assertions check register reservations and conflict decisions. Four witnesses exercise a load beside queued FP work, the older FP issue, release of the read dependency and a disjoint load beside two FP owners. |

The queue check retains the engine boundary and abstracts the register
file and execution units. It checks transfer of the restart state.
`vec_dot_exec` checks the separate arithmetic path. Neither result
establishes end-to-end execution of an arbitrary sequence of instructions.

The FP overlap check uses the issue and descriptor cutpoints of
`vec_fp_release:memory_bmc`. A descriptor stays in one aligned 32-byte
sector with eight contiguous 32-bit elements or four at stride eight.
With port sharing, issuing FP work can leave stale bits in the unowned
integer masks. The check requires the auxiliary reservation to be invalid
and both effective integer masks to be zero. The original 128-bit task
still checks the stored non-group masks while busy. This is a check of
register ownership. It does not compare FP values or store payloads.

### Local reachability diagnostics

Select one of the following targets explicitly, for example
`./scripts/frost.py formal --target ptw_reach --task cover`.
The runner lists these targets as local only. They investigate the scope of
existing proofs. Some intentionally ask for events excluded by the original
environment. The accompanying safety runs and larger geometries have no
calibrated CI budgets. They share the runner's script and input audits and
require a normal PASS. For an unreachable goal, read the named cover results
in verbose output. A timeout alone says nothing about reachability.

| Target | Scope |
| --- | --- |
| `rob_retire_successor_reach` | A checkpointed conditional branch resolves with two older entries and one younger entry live. The delayed backend flush reclaims the younger tag. The 13-frame check follows both older retirements, the recovered branch and the first redirected successor, with a symbolic target. |
| `reorder_buffer_reach` | Sixteen pairs fill all 32 entries without a flush. A bitmap tracks every accepted allocation and retirement. The legal trace retires and reuses tag zero. Backpressure tasks leave both request valids free after filling. A dispatch check verifies the two capacity gates on actual output packets. |
| `mul_adapter_grant_reach` | The arbiter supplies grants in competition. Modular tag distances feed a precomputed adapter beside the internally comparing one. A second ALU adapter uses separate early and late selectors modeled on the wrapper. |
| `l2tlb_reach` | A fill, hit, matching flush and first retry with no intervening fill, plus two hit responses and a unit stress case with simultaneous discard and walker response. In the CPU the walker is silent on discard. The separate `l2tlb` cancellation tasks exercise that path. Both geometries use page + ASID invalidation. The 16-frame cover includes a full ASID-only scan at two sets. Production checks safety through the global retry at step 13 (14 frames). |
| `ptw_reach` | Each discard can change the watched line. A pending read retains its issue-time bytes. Check a changed pointer at the same PTE address and a late old reply before a change of root, with two, one and zero entries per walk cache. |
| `coherent_local_owners_reach` | A directed L1D and home run tracks a failed SC by tag, stalls its result until a DMA probe is pending, checks exclusion and the unchanged data, then attempts a successful SC with different data. Both 140-frame tasks hold the symbolic byte index constant as intended by its `anyconst` declaration. `bmc` checks the disjunction of all assertion failures at each frame. |
| `axi_mux_reach` | All three geometries allow requests at the old response limit. A saturated counter permits arbitrary further responses until reset. The witnesses exercise exact debt before saturation, counting downstream responses as they enter the response skids. |
| `axi_coherent_bridge_reach` | A control sequence pairs two reads of one byte with a write, reversed line responses and a stalled R channel. Additional goals ask for different bytes and error codes under the original constant-image assumption. |
| `pd_history_legacy_reach`, `pd_history_reach` | Witness JAL decode and prove that a lone JAL cannot request a history entry in the disabled PD candidate. Separately track a JAL from either slot through the enabled history unit, early restore, retirement without training and retired restore against an independent single-entry reference. |

For a frontend diagnostic, make a temporary copy of
`coherent_local_owners_reach.sby`, omit `-DOWNER_STABLE_BYTE` and change
the assumption count from 24 to 23. Running its `bmc` task from `formal/`
lets `read_slang` and undefined-value handling select a different byte
after sampling. For example, moving `f_local_byte` from 0 to 2 between
cycles 42 and 43 makes `p_local_image` fail at step 44 on unchanged data.
Check the native witness because conversion can lose the index change.

### CI task budgets

Other task names are parameter or width variants of these, such as
`bmc_xlen32` or `bmc_xilinx`. Each target and task has its own SymbiYosys
time budget. The runner's default timeout is 40 minutes. Per-task overrides live in
each `.sby` file and `SBY_TASK_TIMEOUT_OVERRIDES_S` in
`tests/test_run_formal.py`, calibrated from recorded measurements in
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/) so
each CI task retains at least 2.2 times its parallel-load duration. The
`reorder_buffer:bmc` check retains every assertion at depth 12 (3,962 seconds
in a serial container run; its cover reached all 14 statements in 229 seconds).
The five `coherence_l1d:coh_l1d_control_*_bmc` tasks partition the
original single-endpoint control assertions at depth 40. Sixteen
three-endpoint BMC tasks also run at depth 40. These include the hold,
complement, acquire, store, store-acquisition, atomic, path, shadow, insertion and
read groups, the thirteen-check grant control task, and five endpoint cases of
Modified-line preservation (endpoint 1 split by `pending_q`).
The atomic phase induction uses a store-pop premise checked for 40 frames.
The separate three-endpoint prefetch BMC enables streaming at depth 34.

For `frost_tag_controller:tagctl_fair_prove`, SBY adds `-v -l` to ABC PDR.
Passing `-l` a second time disables time-based output switching in the
pinned ABC. The joint invariant, fairness contract and 2,400-second
allowance are unchanged.
Each of the zero-line, full-line, withdrawn zero-line and withdrawn full-line
control models runs as three disjoint depth-40 tasks: the original `_bmc` name
(`coh_l1d_zero_bmc`, `coh_l1d_full_bmc`, `coh_l1d_withdraw_zero_bmc` and
`coh_l1d_withdraw_full_bmc`) keeps the 163 remaining assertions,
`_stores_bmc` the 42 store and twin checks and `_grants_bmc` the
16 grant checks, together all 221 original assertions. Each
task retains all original covers, input histories and assumptions, including
the independently proved store-buffer lemmas, and none assumes a result from
another. These tasks run on the Glucose backend, except
`coh_l1d_zero_stores_bmc`, which uses CaDiCaL. Earlier runs took 55 to 72
minutes (the default engine did not finish the full-line task's last frame in
180 minutes). The three zero-line tasks and the six grant BMCs optimize the
combinational AIG with `dc2` before BMC3, and the grant BMCs use CaDiCaL. This
preserves the transition relation, inputs, assumptions, assertions and depth.
The 12,360-second allowance for `coh_l1d_multi_data2_bmc` uses a measurement
with two tasks running together, so a two-worker plan does not apply the
contention factor to it.
The three grant families (`coh_l1d_control_grants_*`) and the zero-line tasks
run across the parallel `test-formal` matrix in
[`.github/workflows/ci.yml`](../.github/workflows/ci.yml), where every job's
planned parallel runtime stays below 80% of its timeout. The zero-line set also
includes `coh_l1d_zero_buffer_prove` and `coh_l1d_zero_buffer_cover`. The
component PDR task proves three buffer-state invariants without RTL
assumptions; the 12-cycle cover reaches four occupied records with the
invariants active. Both use four records, matching the control model; the
production buffer has eight. `coh_l1d_buffer_lemma_prove` and
`coh_l1d_buffer_lemma_withdraw_prove` prove the five store-buffer lemmas that
the control tasks assume, without consumer assumptions.
`coh_l1d_zero_multi_bmc` and `coh_l1d_full_multi_bmc` run at
depth 30; `coh_l1d_zero_payload_bmc`, `coh_l1d_withdraw_full_payload_bmc`,
`coh_l1d_withdraw_zero_payload_bmc`, and `coh_l1d_full_payload_bmc` run at
depth 40; `coh_l1d_zero_cover`, `coh_l1d_full_cover`,
`coh_l1d_full_lookahead_cover`, `coh_l1d_withdraw_full_cover`,
`coh_l1d_full_hold_cover`, and `coh_l1d_stream_cover` (including serialization
of its four eight-endpoint witnesses) run at depth 80;
`coh_l1d_zero_stream_hint_bmc`, `coh_l1d_zero_stream_line_bmc` (which assumes
the store-buffer lemmas that `coh_l1d_buffer_lemma_stream_prove` proves), the
upper-sector endpoint 0 and 2 cases, and endpoint 1's read, store, look-ahead,
prefetch, and remaining-operation parts run at depth 31;
`coh_l1d_zero_stream_bmc` runs at depth 250; `coh_l1d_zero_progress_cover` and
`coh_l1d_zero_request_cover` run at depths 230 and 250;
`coh_l1d_buffer_contract_bmc` runs at depth 30; `coh_l1d_answer_bmc` and
`coh_l1d_stream_answer_bmc` run at depths 20 and 16,
`coh_l1d_stream_answer_cover` runs at depth 64 (measured at 232.01 seconds,
1.75 GiB peak), `coh_l1d_window_q_prove` runs at depth 2 (measured at 46.57
seconds, 387.1 MiB runner peak / 318.4 MiB standalone SBY peak); and
`coherence_array:coh_array4_port_bmc` runs at depth 24.

All six bounded checks of `coherence_array` use
ABC `dc2` followed by `bmc3 -g` (Glucose). Each checks all 22 assertions
from reset with the request and update way bounds. The hit-port checks
also retain all 13 cover statements.

`coh_l1d_stream_free_bmc` (control), `coh_l1d_stream_free_ep_bmc` (pairwise
endpoint distinctness), `coh_l1d_stream_free_store_bmc` (store head, probe
exclusion and yield checks), `coh_l1d_stream_free_store_acq_bmc` (store
endpoint, acquisition and launch checks) and `coh_l1d_stream_free_grant_bmc`
(grant, snapshot and probe checks) partition 226 checks at depth 32.
The other 16 use unbounded proofs, including `coh_l1d_stream_free_data_prove`
for read ownership and shadow agreement. The main stream proofs
`coh_l1d_stream_prove` (control), `coh_l1d_stream_store_prove`
(store probe exclusion and yield), `coh_l1d_stream_data_prove` (array data,
shadow-tag and insert-lookup checks), `coh_l1d_stream_read_status_prove`
(read-status, read-turn, grant-attribute, snapshot-owner and atomic-identity
checks, using the `coh_l1d_stream_path_slots_prove` hit-path slot lemma), and
`coh_l1d_stream_snapshot_hold_prove` (independent snapshot probe-reply image
and hold checks) partition the unbounded stream assertions. The control proof uses three-step induction. All four
`line_client_link` BMCs (`line_link0_bmc`, `line_link1_bmc`,
`line_link1_four_bmc`, and `line_link1_eight_bmc`) preserve undefined bits with
`memory_map -keepdc` and `opt -keepdc`. The L1D, store-boundary,
`line_client_link`, and `coherence_array` per-task timeouts live in their
respective `.sby` files and `SBY_TASK_TIMEOUT_OVERRIDES_S` in
`tests/test_run_formal.py`, each calibrated to at least 2.2 times its measured
parallel-load duration in
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/)
(a CI runner repeats a local solver search step for step in about 1.2 times its
serial time, and runner speed varies between runs). Individual SBY tasks can
set shorter limits.

Serial local container measurements include:
`coh_l1d_zero_stream_upper_ep1_prefetch_bmc` (369.3 s), its store case
(311.1 s), its read case (1,614.5 s), endpoint 2's case (1,021.1 s),
endpoint 0's case (3,381.7 s), `coh_l1d_turn_cover` (475.8 s),
`coh_l1d_zero_stream_line_bmc` (1,876.7 s), `coh_l1d_stream_bmc` (3,294.6 s),
`coh_l1d_withdraw_zero_payload_bmc` (3,446.1 s), `coh_l1d_withdraw_zero_bmc`
(6,816.6 s), and `coh_l1d_zero_payload_bmc` (2,629.6 s). All of these tasks run
in the parallel `test-formal` matrix in
[`.github/workflows/ci.yml`](../.github/workflows/ci.yml), with current
parallel-calibrated limits in `formal/coherence_l1d.sby`,
`tests/test_run_formal.py`, and
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/).

`coh_l1d_perf_prove` uses depth 4 (timeout in `formal/coherence_l1d.sby`) to
prove that the L1D performance event stream equals the direct serializer
delayed by one cycle, including reset and the pre-debit sums for hits,
misses and the subset of hits resolved under a miss. The reference counts
that subset from the new slot mask and the same lookup's miss count.
Its cutpoints admit arbitrary raw event bundles and newly captured slot
masks. The controller and data paths are outside this serializer proof.
Equality of the pre-debit sums preserves the direct serializer's credit bound.

The `fp_forward_wake:slot2_*` safety tasks each have assertion-enable
covers at the same depth. The 12-frame free-input prefix uses 16 assertions;
the 16-frame dispatch program retains all 20 original assertions; and a
20-frame task extends the allocation assertion through killed-offer reuse.
The separate 17-frame free-input cover retains the three-entry held-offer
witness. Per-task SBY and runner limits live in `formal/fp_forward_wake.sby`
and `tests/test_run_formal.py` (all at least 2.2 times their parallel-load
measurements in
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/)).
The earlier serial container measurements below include frontend and invocation
overhead. The budget records include the current costs with fast forwarding.
With the updated load queue and reservation station, `slot2_cover` and
`slot2_reuse_cover` took 437.438 and 296.925 CPU seconds respectively.
They run on separate single-worker jobs with limits of 1,020 and 720
seconds.

| Task | Measured seconds |
| --- | ---: |
| `slot2_bmc` | 334.63 |
| `slot2_prefix_cover` | 68.67 |
| `slot2_program_bmc` | 899.94 |
| `slot2_program_cover` | 138.11 |
| `slot2_reuse_bmc` | 361.08 |
| `slot2_reuse_cover` | 85.94 |
| `slot2_cover` | 127.08 |

These tasks run in the parallel `test-formal` matrix in
[`.github/workflows/ci.yml`](../.github/workflows/ci.yml).

`coherent_hart_cache_production` passed all four 200-frame safety cases and
the combined publication cover. The measurements below are complete runner
invocations on the eight-record store buffer, taken beside other formal jobs
on a shared host.

| Task | Budgeted measurement (seconds) | Task allowance (seconds) |
| --- | ---: | ---: |
| `bmc_bits0` | 646 | 1,620 |
| `bmc_bits1` | 724 | 1,800 |
| `bmc_bits2` | 673 | 1,680 |
| `bmc_bits3` | 612 | 1,500 |
| `cover` | 101.82 | 600 |

Every allowance exceeds 2.2 times its measurement, and the tasks run in the
parallel `test-formal` matrix. The cover reaches the combined predicate at
frame 193, within the safety bound. Independent replay of the BTOR witness
checked initial values, transitions, supplied states and clock constraints,
and confirmed four occupied records, 97 stores, the fence and both publications.
The existing behavioural-cache task variants remain token-identical after
preprocessing; the full-line reference change applies only to the production
variant.

`coherence_array_reset_promote:bmc` and `:cover` passed in 81.77 and 17.59
seconds including invocation overhead, with 600 seconds allowed for each, and
run in the parallel `test-formal` matrix. The insertion sampler advances only
on accepted updates marked as insertions. The witness therefore performs 614
lookup/insertion pairs from the production reset seed before the promoted
insertion and readback, retaining all array assertions through 4,950 frames.
The cover reaches its predicate at frame 4,936. Only the observer is
conditional on `FORMAL` and `COHERENCE_ARRAY_RESET_PROMOTE`; the
insertion-driven sampler is the production behavior.

The 39 `coherence_home` tasks and the four `coherence_home_fast_d_order`
tasks run in the `test-formal` matrix of
[`.github/workflows/ci.yml`](../.github/workflows/ci.yml). Matching SBY and
runner limits are enforced by `tests/test_run_formal.py` against
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/).

For current per-task SBY and runner timeouts across the `coherence_l1d`,
`coherence_store_boundary`, and `coherence_store_home` families (all sized at
least 2.2 times their parallel-load measurements), see the respective `.sby`
files, `SBY_TASK_TIMEOUT_OVERRIDES_S` in `tests/test_run_formal.py`, and
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/).
The `coherence_l1d` store-data BMCs keep depth 40. The bounded store-home
cover depths are:

| Target | Cover task | Depth |
| --- | --- | ---: |
| `coherence_store_home` | `cover_conflict` | 233 |
| `coherence_store_home` | `cover_pressure` | 235 |
| `coherence_store_home` | `cover_wide` | 240 |
| `coherence_store_home` | `link_cover_pressure` | 250 |
| `coherence_store_home` | `cover_free_siblings` (`skip 105`) | 260 |
| `coherence_store_home` | `cover_free_pressure` (`skip 225`) | 380 |

The `cover_conflict`, `cover_pressure` and `link_cover_pressure` depths
leave twenty frames beyond their first reachable depths of 213, 215 and 230.
The bounded checks canonicalize
packed word selections before bit mapping. The linked sibling tasks use
ABC BMC3 with CaDiCaL. The direct tasks and linked pressure tasks use
its default solver.

Each bounded schedule checks the two values of the one-bit watched-byte
choice in two tasks: the task without a suffix checks the first byte,
and its `_second` task checks the second. Together they cover every
watch value. The byte values are arbitrary, and reset and the initial
state are those of the other tasks. The preparation script checks that
both eight-bit byte constants remain and that the bounded models have
no assumptions. No case assumes a result from another case.

Two additional PDR tasks run on the free-state hart snapshot model
(`coh_hart_maint_free_owned_prove` and `coh_hart_maint_free_prove`). The first
proves all 286 ownership facts without assumptions: the read-request fact pairs
each IF or PTW bridge with its home entry from D acceptance to U release and
checks their request key, address and phases across G and C. The second task
uses those ownership facts to prove the other 89 assertions.

The `coherence_l1d_sc_acquire` tasks bind a checker to the single-endpoint
L1D independently of the depth-40 partitions. The one-way model has two
32-byte sets, four store records and one stream, with zero and full-line
stores enabled. `prove` and `prove_prims` use Boolector induction at depth
four on the portable and Xilinx LUT phase decoders. They assume initial
reset and a fatal stop held until reset. All traffic inputs are free.
After reset, on active cycles, `p_acquire_zero_read` excludes atomic
ownership whenever a non-AMO read enters Acquire on endpoint 0. The
checker also verifies the AMO exception at LocalCheck, the stall event
on a genuine miss and the request and write-back credits for an unowned
read miss. Yosys checks the named assertion after flattening.

The two depth-128 covers use a directed driver and the same controller.
Three stores evict two dirty sectors. A put acknowledgement returns credit
as the controller selects a disjoint LW or LR.W while an SC.D waits for
the home. Each witness keeps the missed slot pending, sends the SC first,
receives GrantFail and a matching U, then retries the miss with credit
and checks one request and one response for the original read. Separate
witnesses let the selected load take credit ahead of a queued AMO or
maintenance before atomic ownership. Two more exercise a live request
and a full write-back buffer independently. These are reachability checks.
The induction has no dependency on the driver or the store-buffer lemmas.

The single-endpoint L1D control assertions run in five independent depth-40
tasks for ownership, grants, probes, stores and paths. The three-endpoint
control checks include 16 depth-40 tasks. These are
`coh_l1d_multi_hold_bmc`, `coh_l1d_multi_bmc`, `coh_l1d_multi_acquire_bmc`,
`coh_l1d_multi_atomic_bmc` (owner and context), `coh_l1d_multi_store_bmc`
(head and yield), `coh_l1d_multi_store_acq_bmc` (endpoint and acquisition), the
six grant tasks (endpoint 1 split exhaustively by `pending_q` between
`coh_l1d_multi_grant_ep1_bmc` and `coh_l1d_multi_grant_ep1_store_bmc`), and the
path and read assertions split among `coh_l1d_multi_path_bmc`,
`coh_l1d_multi_shadow_bmc`, `coh_l1d_multi_insert_bmc` and
`coh_l1d_multi_read_bmc`.

The acquisition BMC checks the endpoint index, exact ready signal,
request validity, admission and ready payload. The other three checks
run in `coh_l1d_multi_acquire_prove`. Eight-step induction proves
`p_acquire_read_role`, `p_acquire_read_payload` and `p_request_payload`
together with 32 ownership assertions and two additional invariants.
A look-ahead lookup excludes an atomic through the wait for its reply.
Each read slot holds a legal kind. Reset writes an ordinary read to
all eight slots. An allocation only writes a legal input kind. Proving
this excludes the reserved encoding from an arbitrary induction state.

The induction keeps the array and write pipe connected. It observes
the endpoint phases and removes their duplicate initial reset premises.
It keeps the controller's environment and assumes no assertion from
the bounded tasks.

`coh_l1d_multi_atomic_phase_prove` uses four-step induction for
`p_atomic_store_exclusive`, `p_bounded_atomic_write_phase`,
`p_bounded_pending_atomic` and `p_bounded_sc_write_done`. It proves
17 control and six retirement, endpoint and atomic invariants alongside
them. It keeps the same 34 controller assumptions as the acquisition
induction and uses all 37 of its conclusions. It also uses
`p_bounded_store_pop_pending` from `coh_l1d_multi_store_acq_bmc`.
That independent 40-frame check limits the combined guarantee to the
original 40 frames. The phase step needs neither of the BMC's conflict
and read-to-store match lemmas.

`coh_l1d_multi_prefetch_bmc` enables streaming
with three endpoints, one stream and four store records. It checks
the 11 prefetch and stream replacement assertions through 34 frames using
ABC BMC3 with CaDiCaL. It assumes two identities proved on the same
streaming configuration with zero and full-line stores disabled and
`i_write_zero` tied low. `coh_l1d_conflict_multi_stream_prove` checks
`p_prefetch_conflict_split` for both `prefetch_busy` values with arbitrary
controller state. `coh_l1d_rd_match_multi_stream_prove` proves
`p_bounded_rd_store_match` by 2-step induction with only initial reset and
the same producer cutpoints as `coh_l1d_rd_match_multi_prove`.
`coh_l1d_multi_prefetch_cover` uses the existing three-load training schedule
and allows channel replies from reset. It keeps the BMC's streaming parameters
and witnesses the exact clocked enable of each assertion within the same bound,
including a prefetch acquisition, an incoming atomic-class read on its acceptance
edge, and a speculative grant. Cover queries start at frame 4 after the
initial grant flag has settled, with every transition from reset retained.

The local ownership and sector proofs in `coherence_l1d` cut `array_valid`,
`array_hit`, `array_state`, `array_addr`, `array_data`, `array_way`,
`array_available` and `update_ready`. Each can vary independently on every
cycle. The path proof also cuts `path_ready`, `path_hit` and `path_data`.

In the three-endpoint models, `WRITE_OVERLAP=1` separates write acceptance
from completion. The array's `write_pipe_q` remains connected to
`update_done`. A masked write accepted at edge t completes at t+2 and a
tag-only write at t+1, unless reset intervenes. A clean maintenance visit
can leave `UpdateWait` on `update_ready` without a write. The single-endpoint
model uses the serial schedule and completes on `update_ready`.

`coh_l1d_local_multi_owned_prove` and `coh_l1d_local_ways_owned_prove` each
prove 31 ownership facts and `p_tail_token`. In an active non-maintenance
`UpdateWait`, either `update_done` is high or a masked write was accepted on
the preceding edge. `coh_l1d_multi_path_prove` uses just the 31 ownership
lemmas from the one-way model to prove `p_bounded_path_slots` and
`p_bounded_path_answer_once` by four-step induction.

The eight-endpoint `coh_l1d_stream_owned_prove` keeps the array connected.
Under `STREAM_UNBOUNDED_PROOF`, `p_owned_pending` checks the saved retirement
actions and successor ownership. While an accepted write waits for
`update_done`, the idle array refuses a second write. That readiness check
depends on the real array and cannot be assumed at the local cutpoint.

Three additional
narrow-counter tasks (`PATH_CONF_BITS=1`) exercise hit-path confidence release
and re-arm inside depth 40 (`coh_l1d_conf1_stores_bmc` with 35 assertions,
`coh_l1d_conf1_paths_bmc` with 77 and `coh_l1d_conf1_multi_store_bmc` with 15),
paired with
`coh_l1d_conf1_cover`, whose two covers reach release (`c_path_low_conf_shadow`)
and re-arm (`c_path_conf_rearm`). All four-record and
intervening-load store-boundary partitions likewise run as independent tasks
in the `test-formal` matrix of [`.github/workflows/ci.yml`](../.github/workflows/ci.yml).

The four-record and intervening-load store-boundary checks run on four store
records. `bmc_four_value_1` and the intervening-load flow and value checks are
split by the cycle in which the normal load issues, into disjoint, exhaustive
windows that all keep the reset frame: `bmc_four_value_1_w0`/`w1` (`<70`,
`>=70`), `bmc_intervening_other_flow_w0a`/`w0b`/`w0c`/`w1` and
`bmc_intervening_same_value_w0a`/`w0b`/`w0c`/`w1` (`<26`, `26..47`, `48..69`,
`>=70`), and `bmc_intervening_other_value_w0a1a`/`w0a1b`/`w0a2`/`w0b`/`w1`
(`<13`, `13..25`, `26..47`, `48..69`, `>=70`). The other-sector flow and
value checks for cycles 26 through 47 declare separate timeouts in
`formal/coherence_store_boundary.sby`: `18,840` seconds for
`bmc_intervening_other_flow_w0b` (exceeding the historical `16,200`-second
partition target by `2,640` seconds) and `13,260` seconds for
`bmc_intervening_other_value_w0a2` (`bmc_intervening_other_flow_w0a` for `<26`
uses `16,320` seconds and `bmc_intervening_other_value_w0b` for `48..69` uses
`12,360` seconds). All windows retain the reset frame.

Four records suffice for these programs. The non-`FOUR_STORES` programs
issue at most three non-zero stores
(`bmc_envelope_intervening`, `bmc_envelope_amo` and `bmc_envelope_sc`, depth
140) and `FOUR_STORES` at most four (`bmc_envelope_four`, depth 114), all
without assumptions. In `coherence_store_record_equiv.sby`, `buf_equiv_3_prove`
and `buf_equiv_4_prove` prove by unbounded `abc pdr` that four- and
eight-record `coherence_store_buffer` instances agree on live metadata,
head tags, masks, enabled head bytes and read masks at live indices.
Pointers agree modulo four and slots 4–7 stay empty. The models share a
free head miss input and require occupied pop, seal and acquisition
targets and no pair acquisition at index 3. Readiness is compared up
to but excluding the fourth push, after which no more stores launch and
`store_queue` masks `i_coherent_store_ready` whenever no committed store
remains to launch. On push four with all three records still present,
both buffers must withhold further credit if the last two allocations
crossed a page boundary, the head missed on the previous edge and there
is no merge claim. The tasks `l1d_equiv_3_bmc` and `l1d_equiv_4_bmc` are 14-frame
BMCs on the four-versus-eight-record `coherence_l1d` miter. Eight records are
also checked directly to 70 frames (`bmc_four_8rec`), 80 frames
(`bmc_probe_kept_other_flow` and `bmc_probe_kept_other_value`) and 85 frames
(`bmc_amo_same_8rec`), and covered to 120 frames (`cover_four`).

`coherence_l1d_grant:prove` retains `p_grant_keeps_modified` and closes it
with unbounded two-step induction on the existing scalar stream model: eight request
endpoints, eight read slots, eight store records, two writeback slots, one way,
two 32-byte sets, 32-bit addresses, stream prefetching enabled, and zero/full-line
stores disabled. The model uses the defaults `HOME_LINE_BYTES=64`,
`PREFETCH_PORT=1`, `GRANT_LAUNCH=1` and `WITHDRAW_ABSORBED_W=0`, with
`TAG_BITS=2`; the combined-feature model below also proves 32-byte home lines. It holds `i_write_zero` at 0:
`ZERO_LINE=0` removes the store buffer's `cbo.zero` path, so this configuration
must not issue zero writes. The controller still inspects `i_write_zero`, so
it is not a don't-care input. This restriction matches the scalar ownership
dependencies; all other 45 inputs, including `i_write_more` and `i_next_same`,
remain free under the existing interface assumptions.
Before memory expansion the proof drops output port flags and synthesis
preservation attributes, then prunes logic unused by the checks. It keeps
all 27 assertions. It uses the matching read/local ownership facts from
`coh_l1d_stream_owned_prove` and snapshot/array facts from
`coh_l1d_stream_snapshot_prove` as proved helper assumptions. Neither the target assertion nor the new
ownership lemmas is assumed. The actual array, tag copy and endpoint state
remain connected; there are no cutpoints.

The new per-sector lemma holds from request acceptance through the successful
installation. The endpoint's Done phase can overlap controller lookup,
victim capture and Update. UpdateWait ends this exclusion: a successful atomic
or SC installation may leave Modified data resident while C/U still keep its
endpoint live. The supporting assertions cover same-sector acquisition
exclusion, captured conflict comparisons, the prefetch tag copy, the hint's
absence result, and the saved AMO/SC address. The 27 assertions include a
shared helper requiring a head store's sector to have no live endpoint owner
throughout Acquire, including its wait for write-back credit. The helper also
requires the acquisition lookup to address that sector. SC is part of the
theorem.

The paired 48-frame `cover` and `install_bmc` tasks use an identical public-input
schedule for a load, LR, AMO or SC grant followed by a local read. An interface
driver supplies G/U replies. It sends CheckSC and waits for the L1D's successful
CheckAck before GrantM. The watched word and two byte bases are
symbolic; each base expands into distinct byte lanes. The bounded task checks
the initial returned value, installation image, subsequent local read, SC
probe acknowledgement and absence of a fatal error, alongside the unchanged grant
assertion. It also requires installation and the required read responses by frame
47 for every symbolic choice, and forbids a second home request during readback.
It does not establish arbitrary independent data in all 32 lanes.
Both scheduled tasks lower the logic before converting undefined bits to
free values. This includes undefined constants introduced during mapping.
The bounded task runs ABC `bmc3 -g` on all seven assertions. Boolector
replays a counterexample if ABC finds one. The cover task uses BTORMC.
The nine covers reached installation at steps 16, 16, 17 and 24, local readback
at steps 26, 26, 37 and 45, and Modified residency during C/U at step 30.
`prefetch_cover` uses the existing load-only hint schedule and reaches an
actual prefetch installation at step 78; it has no paired byte check.

All four tasks pass through the repository runner on the eight-record model.
The table gives measured durations and the higher of the current and
previous measurements used to set limits. Durations include SBY clock and
process time, taking the larger value. The two scheduled tasks also include
whole-runner wall time, rounded up.

| Task | Measured seconds | Budget seconds | Limit seconds |
| --- | ---: | ---: | ---: |
| `prove` | 253 | 253 | 600 |
| `cover` | 112 | 292.747 | 900 |
| `prefetch_cover` | 60 | 72 | 300 |
| `install_bmc` | 214 | 974.951 | 2880 |

The SBY and runner limits in `formal/coherence_l1d_grant.sby` and
`tests/test_run_formal.py` each exceed 2.2 times the recorded budget in
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/).
Fast tests pin those budgets, the retained target assertion, the dependency
models and the paired installation schedules.

The scalar unbounded result has a limited configuration and environment.
`coherence_l1d_grant_line` below extends it to stream, zero and full-line
stores together for both 64-byte and 32-byte home lines. Both standalone
models retain legal grant classes, atomic/probe serialization and the
same-sector SC/writeback premise, along with CPU credit, serialization and
reservation contracts. The actual endpoints enforce response identity and
address. Directed dirty/probe/writeback and home-route histories are checked
separately. `coherence_l1d_home` below discharges the home premises for the
combined-feature, eight-endpoint model with direct connections and 64-byte
home lines, extending the narrow `coherence_sc_wa` composition.
`coherence_l1d_link` extends that model through the production shared links
with one, two and three register stages. Four-way replacement, 32-byte
home-line composition and CPU-side contracts remain outside that composition.
No universal production-configuration or complete boundary proof is claimed.

`coherence_l1d_grant_line` checks the unchanged `p_grant_keeps_modified`
assertion with an unbounded induction chain with stream prefetching, `cbo.zero` writes
and full-line stores enabled together (`ZERO_LINE=1`, `FULL_LINE=1`). The
model is the scalar one otherwise: eight request endpoints, eight read slots,
eight store records, two write-back slots, one way, two 32-byte sets, 32-bit
addresses, `TAG_BITS=2`, `HOME_LINE_BYTES=64`, `PREFETCH_PORT=1`,
`GRANT_LAUNCH=1` and `WITHDRAW_ABSORBED_W=0`. A matching set of four
`_32` proof tasks uses `HOME_LINE_BYTES=32`; all four stages retain eight
store records. Every input, including
`i_write_zero`, `i_write_more` and `i_next_same`, is free under the same
standalone interface assumptions, with the actual array, store buffer and
endpoints connected and no cutpoints. The proof stages read one model, and each
assumes only facts that an earlier one proves:

- `owned_prove` (8-step induction) proves the 51 read, local ownership,
  array-progress and hit-path load-kind facts of `coh_l1d_stream_owned_prove`
  and five twin facts: only an owed twin runs `TwinOp`, and in its lookup and
  update phases; while a twin is owed only `TwinOp` or a probe leaves Idle; the
  owed twin's endpoint is live, installed and waiting in Done, and endpoint 0
  then holds no atomic grant; local checks serve an AMO read or an SC; and only
  probes absorb or reply. The write-overlap controller saves the retirement
  actions at Update and checks them against the live actions in UpdateWait.
  To keep the twin bit stable, the 64-byte proof also checks 30 store,
  atomic, controller and endpoint facts. Three helpers cover paired records,
  the owed head and the installing grant. Two more check the read kind
  through LocalCheck and Acquire. Only an AMO can acquire as a read
  while an atomic operation is active. This rules out an LR turning into
  an SC when endpoint 0 regains write-back credit. The 32-byte proof
  checks two helpers that exclude successful `GrantMZero` responses
  both in the queue and during installation.
  Both proofs pass only the original 56 facts to later stages.
- `match_prove` (2-step induction) independently proves the registered
  read/store sector-match identity on every cycle outside reset, including
  during a fatal stop. It assumes no result from another proof.
- `array_prove` (5-step induction, 64-byte home lines) assumes those 57 facts
  and proves 14: ten array/controller consistency checks, active-state
  stickiness, grant endpoint phase consistency, and two helper assertions
  bounding the way indices and classifying operations in Freeze. The helpers
  rule out arbitrary induction states containing a probe in Freeze or
  maintenance way 1 in this one-way model.
  The controller checks also bound the previous and reused store ways
  while their flags are valid. Reuse requires a store in Lookup, an idle
  array and no other lookup.
  With write overlap enabled, a store in UpdateWait cannot find the array
  in WriteWait (its data write uses the write pipeline while the array
  phase stays Idle).
- `records_prove` (3-step induction, 64-byte home lines) assumes the earlier
  57 ownership/match facts and 14 array facts. It proves 43 store-record,
  endpoint, atomic and pair-ownership facts, plus two acquisition helpers.
  `p_gl_amo_latched_kind` checks the selected AMO's latched kind in LocalCheck
  and Acquire. `p_gl_read_acquire_atomic_kind` checks that a read acquires with
  a live atomic only for AMOs. A third helper, `p_gl_next_read_clear`,
  excludes a pending pair's upper sector from the registered read handoff.
  This covers the direct transition from UpdateWait to LookupWait that
  bypasses the usual Lookup check. The record lemmas restate the store buffer's
  own invariants on the outputs the controller reads (zero, twin, upper and
  full shapes, the last scalar's sector and a waiting twin).
  They also prove that the youngest record's cached sector, byte mask and
  contributor count match its RAM and metadata fields. Together with the
  independent match proof, these identities exclude inconsistent cached copies
  from induction.
- `snapshot_prove` (5-step induction) checks the remaining 25 snapshot,
  write-back and acquisition facts for 64-byte home lines, assuming only
  the earlier ownership, match, array and record results. The freeze
  check reads the tag array for the previous sector while its store
  history is valid within a store operation. It also checks the pending
  sector on reuse and during Update and UpdateWait. Each entry must
  match the sector and be Modified. In Update a store must write the
  pending sector in Modified state, even while the array stalls. This
  prevents an arbitrary induction state from overwriting the previous
  tag with an unrelated line. The link proofs use the same
  controller and tag checks. The SC/writeback proof checks the saved
  ways, reuse conditions and tags in its own L1D invariant. The original
  experiment took 544 seconds with a 0.89 GiB peak. The normal runner passed
  in 557 seconds with a 0.94 GiB peak. The 32-byte chain
  checks all 80 facts directly from the earlier 57. The original 80 obligations
  remain covered in both chains: the 53 snapshot and absorbed-PutM assertions,
  the head-address and holder-zero identities and 25 store-record and twin
  lemmas. The 64-byte split is 12 original array facts, 43 record facts and
  25 remaining facts, with no overlap or omission. Both ownership tasks,
  the records task and the 32-byte snapshot task drop output ports and
  preservation attributes after selecting the checks. This removes unused
  logic while keeping every input free. They use a fresh solver for each
  query. Each batched proof checks every base frame and the complete
  induction window of three, five or eight transitions.
  Together, the record and snapshot lemmas place an owed twin at the head
  with its GetMZero endpoint in
  Done (and restrict `twin_owed` to `HOME_LINE_BYTES == 64`, since owed twins
  come only from `GrantMZero`, which the home issues only for 64-byte lines),
  fix its lookup address, exclude a live PutM of its sector and keep a
  usable write-back slot. The pair lemmas show that a GetMZero endpoint holds
  its block's upper sector alone from acceptance until its twin installs: no
  other live endpoint holds that sector, no acquisition in progress or
  look-ahead candidate targets it, and no older record holds it; a GetMZero is
  accepted only when the registered upper-sector sample is still exact. The
  class lemmas tie each endpoint's store and zero flags to its request, admit
  GrantMZero only for a GetMZero, and hold an installing grant equal to its
  endpoint's.
- `prove` (2-step induction) assumes the earlier ownership and match facts and
  all 80 original snapshot facts, then proves the scalar proof's
  27 assertions, including `p_grant_keeps_modified`, the per-sector ownership
  lemmas and the head-store sector exclusion throughout Acquire. The 64-byte
  Boolector proof passed in 1,214 seconds on hosted CI (1,214.904 seconds
  including the test runner). [Hosted proof log](https://github.com/twosigma/frost/actions/runs/49905458299/job/153948256092)
  A local run in the pinned image passed in 1,497.852 seconds. The SBY and
  runner limits are both 3,600 seconds based on the slower sample.

Eight snapshot checks name the twin-line paths explicitly:
`p_snap_store_buf_0` (eight-record credit for a claimed full-line write),
`p_snap_store_buf_2` (the grant read turn recorded during `TwinOp`),
`p_snap_store_buf_3` (an owed twin's endpoint without an acquired record),
`p_snap_ep_meta_2` and `p_snap_ep_meta_4` (endpoint 0's write-back
reservation and its victim while its twin is owed), `p_snap_freeze_cons` and
`p_snap_wb_tag` (a twin's victim freeze and Modified update) and
`p_snap_op_wb_1` (for 64-byte home lines, a twin's record allocated after the
look-ahead sample; for 32-byte home lines, twin allocation invalidates the
sample so twins are checked too). With zero and full-line stores disabled each
added term is constant, so the scalar tasks check the same assertions as
before.

Four cover tasks for each home-line width start the same model from reset.
Each removes the assertions and ties some public inputs to constants: no probes, maintenance
or fatal stop, and every consumer ready. The ties narrow only the witness
search; the proofs keep every input free. `cover` (22 frames) reaches the
scalar load, LR, AMO and SC installation witnesses at steps 16, 16, 17 and 20,
a pending GetMZero pair beside another live endpoint at step 17, and the
stage-1 and stage-2 hit-path load witnesses (`c_read_path_req_load` and
`c_read_path_s2_load`) at steps 3 and 8.
`zero_cover` (28 frames) also issues no reads, atomic writes or SCs, and
reaches a twin installation at step 25. `hit_cover` (32 frames) uses one
address, writes only atomically and issues no SCs or write-back
acknowledgements. It reaches a non-store grant whose lookup hits its sector at
step 30: an LR installs the line Shared and an AMO's grant then finds it there.
`buffer_cover` (40 frames) reaches all eight occupied records and a zero
pair whose lower record occupies slot 7 and whose twin wraps to slot 0.
These tasks do not train a stream or reach Modified residency during C/U; the
scalar model's `prefetch_cover` and `cover` reach those at steps 78 and 30.

The 32-byte `zero_cover_32` searches 40 frames with address `0x80000000` and
both stream hints low, leaving the zero request and write mask free so writes
obey store credit. It requires the upper zero record to pop during its own
`GrantOp`. The 32-byte covers reach the four scalar grant installations, an
upper zero record installing its own grant, a non-store grant hitting its
sector, full occupancy and a zero pair spanning slots 7 and 0. That width has
no pending two-sector grant or TwinOp: each sector acquires its own home line.

| Task | Retained seconds (rounded up) |
| --- | ---: |
| `owned_prove` | 523 |
| `match_prove` | 74 |
| `array_prove` | 171 |
| `records_prove` | 1,521 |
| `snapshot_prove` | 4,068 |
| `prove` | 1,498 |
| `cover` | 349 |
| `zero_cover` | 270 |
| `hit_cover` | 764 |
| `buffer_cover` | 204 |
| `owned_prove_32` | 342 |
| `match_prove_32` | 93 |
| `snapshot_prove_32` | 2,524 |
| `prove_32` | 340 |
| `cover_32` | 210 |
| `zero_cover_32` | 661 |
| `hit_cover_32` | 675 |
| `buffer_cover_32` | 157 |

The allowances use the largest retained measurements in
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/).
The 32-byte snapshot proof passed in 2,523.54 seconds with the saved
way and Modified tag assertions.
The array proof allows 420 seconds for a 171-second measurement with
two-worker contention and the task margin. The 64-byte snapshot proof
allows 9,000 seconds and its 32-byte counterpart allows 6,300 seconds.

The earlier `HOME_LINE_BYTES=32` snapshot induction failure at
`p_snap_op_wb_2` was a reset-reachable coherence bug: `coherence_l1d` did not
invalidate `look_snapshot_valid_q` or `look_valid_q` on `store_twin_alloc`, so
a `cbo.zero` twin allocated into a reused slot could look ahead with stale
conflict bits while a dirty write-back for that sector remained live in
`wb_live`, issue `GetMZero`, install zeros Modified alongside the live `PutM`,
and later return stale data on probe absorption. Gating both valid registers
with `!(HOME_LINE_BYTES != 64 && store_twin_alloc)` fixes the 32-byte
configuration while keeping the 64-byte configuration cycle-identical (where
twins are blocked from look-ahead). The closed-cluster regression
`cbo_zero_twin_waits_for_live_writeback` in
`verif/cocotb_tests/cache/test_coherence_cbo_zero.py` exercises the race
directly, and `owned_prove_32`, `match_prove_32`, `snapshot_prove_32` and
`prove_32` now close
the 32-byte unbounded induction chain on the same standalone one-way,
eight-endpoint geometry; four-way replacement, delayed links and home
composition remain outside these proofs.

`coherence_l1d_progress` checks a finite mixed burst on the production L1D,
store buffer, array and endpoints. The cache has four request endpoints, one
way and two 32-byte sets, with stream prefetching enabled and zero and full-line
stores disabled; its store records and streams keep their production counts
(eight and four). Four scalar stores occupy different sectors of one set;
four ordinary loads then miss on four other sectors of that set. Payloads
are zero. Fatal stop, probes, maintenance, atomics, errors and further CPU
requests are idle. Reset acts once. Observer connections read controller wires
without cutting their drivers.
The production modules contribute no unit-proof assumptions.

The environment accepts each offered D, C and W within `K = 4` cycles,
offers each matching G after an accepted D, each U after an accepted C and
each ordinary WA after an accepted W within four cycles, and accepts a CPU
read response within four cycles. The per-endpoint G and U deadlines include
arbitration on their shared ports. Four endpoints fit within four service
opportunities on each shared response port. Responses hold their identities
and payloads through backpressure. The assumptions constrain
offers and external readiness, not the controller's acceptance or installation.

`progress_bmc` checks 160 frames with the per-cycle channel choices free under
those deadlines. A load watchdog starts at its first observed miss and waits
for its line's C offer; a borrowed-store watchdog starts when its nonzero
endpoint holds an uninstalled store and waits for that endpoint's C offer.
The load deadline is 100 cycles and the borrowed-store deadline is 64 cycles.
C follows installation, so the deadlines include allocation, service and
installation. The finite burst has four read slots and four ordered stores.
A four-endpoint cache lends up to two nonzero endpoints to stores, so up to
three store acquisitions are uninstalled at once: one on endpoint 0 and one
on each lent endpoint. The allowances
include their lookup and grant turns, channel delays and dirty-victim
writebacks. A waiting load starts its watchdog before endpoint allocation;
the borrowed-store watchdog starts with an endpoint allocated. The load
allowance also includes that allocation wait. The bounds apply to this
geometry and burst. Arbitrary ongoing CPU traffic is outside this check.
An available lookahead with no higher-priority operation takes Lookup on the
next cycle (`N = 1`). A waiting read keeps lookahead from starting on a
store's read turn and while a borrowed store is live, so the eligibility in
`p_look_progress` excludes both. The load priority gate can suppress lookahead
throughout continuing load traffic; a younger store can instead progress at
the head.

`progress_cover` queries frames 112 through 159, keeping every transition from
reset. Its cover-only driver selects the oldest pending G, U and WA and
services D, G, U, W and WA on their fourth opportunities, with C and CPU
response consumers ready. The assertion task's channel assumptions remain
active. One cover requires all four load installations within their bounds
and their CPU responses, all four store installations, a borrowed-store
completion within its bound, lookahead resuming after suppression, its one-cycle
eligible turn, and delayed W/WA and U service. These events occur in one
legal trace. These bounds are allowances, not tight maxima.
An assertion also requires all eight C offers and all four CPU responses by
cycle 156, inside the 160-frame horizon. Each offered response, including a
stalled one, must name a load issued on a previous cycle.
IDs 0 to 3 issue once each at cycles 6 to 9. IDs 4 to 7 cannot satisfy
their low-bit aliases. The witness excludes unexpected replies throughout.
The registered load-priority gate
must clear by cycle 158, allowing two cycles for its sampled waiting flags.

The local `coherence_l1d_arbitration:bmc` task proves that every offered
G, U or WA in this burst is accepted immediately. Despite the public task
name it uses four-step induction. It removes all 14 channel assumptions,
including the deadlines and the requirement to hold stalled packets.
Twenty-seven helper assertions check the endpoint phases and packet keys
and rule out absorption in this probe-free burst. The three readiness
checks and all helpers are proved together from reset.
The proof removes unused logic, preserves undefined bits during
optimization and lets undriven wires and remaining undefined bits
take arbitrary values on each cycle.

This also covers the opportunity-based interpretation of the seven
`progress_bmc` checks. A competing reply loses an opportunity only when
another reply was stalled on the previous cycle. The readiness proof
keeps all three stall flags clear from reset. The two ways of counting
therefore agree on every cycle through the 160-frame progress check.
The bounded depth-160 local cover (`skip 158`) retains the opportunity
counters, deadline assumptions and free choices of which packet to offer; pair
reachability remains open after exhausting the 10 GiB solver limit before frame
159.

The task timeouts are 2400 seconds for
`progress_bmc` and 180 seconds for `progress_cover` in the SBY file and runner.
CI runs both tasks and two progress
mutations. One mutation withholds the lookahead turn; the other
prevents selection of a borrowed-store grant. The corresponding progress
assertion must fail for each mutation. Each mutation has a 900-second
subprocess allowance.

`coherence_grant_history` composes the production L1D, home, store buffer,
arrays, endpoints and links for directed grant histories. The L1D has eight
endpoints, stream prefetching, zero stores and full-line stores enabled together.
The default model has one way, two 32-byte L1D sets and 64-byte home lines.
All these compositions contain one L1D hart.
The harness drives legal public CPU requests and memory replies; it does not
assume an ownership invariant or any other assertion. These directed models
compile the production logic without the component unit-proof assumptions.
Tests check that the repeated grant predicate matches the RTL assertion. Each
history has a separate reachability task and a bounded task that checks returned
read bytes, complete installation images and the original non-store-grant/Modified
predicate. The basic histories check 400 frames and require completion by
frame 380 for every symbolic choice. The four-way SC history checks 600 frames
with completion by frame 580. The borrowed-pair replacement variants check
800 frames with completion by frame 780.

The histories exercise a borrowed full pair replacing a dirty upper-sector
victim, an upper-sector demand preceding a zero store, a zero arriving on the
prefetch decision edge, a zero twin still pending in the store buffer, a demand
attaching to a prefetch, snapshot retention followed by clean/flush/regrant,
and same-sector writeback exclusion alongside a different-sector load. LR and
AMO histories check the old returned value, installed sector and subsequent
local read. The AMO also checks its write. The SC history combines a retained
DMA snapshot, a dirty eviction and probe absorption. The DMA result lets the
SC issue, but the snapshot still blocks a same-sector writeback until Release.
The driver delays DMA Done until the hart accepts the SC probe, so the dirty
offer cannot transfer while the SC is still queued. Both link configurations
require an unaccepted W offer, absorption and DMA Release. The two-stage
variant also requires withdrawal and stalls W ingress until absorption so an
empty link cannot accept the offer first. The direct link leaves W connected.
Successful SC installation, atomic write and readback all have byte checks.

`withdraw_w4_l32_s2` fills the other three ways of the set before evicting
the dirty sector. It checks the stalled W payload and the home-checked SC
handoff on a two-stage link with 32-byte home lines. The SC targets the
watched dword. After the local load, a separate coherent line client reads
all 32 bytes through the home, checking both the SC data and every untouched
byte of the recalled image. In cover mode, the fatal-stop traffic starts
after the peer read returns. The cover writes dword two. The bounded task
checks all four choices. As in the one-way histories, the harness supplies a
matching reservation and atomic protection.

The borrowed-pair history runs the Cartesian product of one/four L1D ways,
32/64-byte home lines and zero/two link stages. Every upper way is dirtied with
a distinct pattern before replacement. The home has one way and a 512-byte
capacity; these tasks do not claim all home geometries. Fixed cover values
are a subset of the bounded task's choices. Two arbitrary byte bases and an
arbitrary watched dword are captured at reset. Written dwords expand their base
into distinct byte lanes; this is not arbitrary independent data in every lane. Memory stores the exact
base/zero representation and asserts that every writeback fits it. The pair
history also records the accepted public stores independently for its expected
image.

`coherence_grant_routes` sends two private reads to the lower and upper sectors
of one cold 64-byte home line. Memory replies wait until the second request
takes a non-primary fill seat. Completion requires the primary to forward and
the waiter to wake, dispatch again and return through a resident home engine.
The 200-frame bounded task checks both complete installation images and both
returned reads against an arbitrary 512-bit memory image and watched dword,
captured at reset, with no assumptions. All paths must finish by frame 180.
The paired cover reached completion at step 47. The cover and bounded tasks
measured 67 and 215 seconds; their parallel-calibrated limits live in
`formal/coherence_grant_routes.sby`, `tests/test_run_formal.py`, and
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/).

The cover tasks for `coherence_grant_history`, `coherence_grant_routes`,
`coherence_snapshot` and `coherence_store_home` append a fatal-stop check
to the normal traffic. `coherence_line_stop_cover.svh` issues reads through
the cluster's hart line client until a successor enters on a stalled D edge.
It holds stop from the next cycle. Three covers observe the client before
the D link, checking that the stalled head remains valid, transfers under
stop and leaves D idle with the successor still queued. The bounded safety
tasks keep the original request schedules and tie external stop low.

`coherence_home_grant` proves grant classes at the actual home for the six
private-data L1D request opcodes (`port_class == 0`): `GetS`, `LoadReserved`,
`GetM`, `Atomic`, `GetMZero` and `StoreConditional`. Its `p_contract_*` checks
apply to non-error results and grants. All other request opcodes are outside
these grant-class checks; `allowed()` accepts them by default. The original home assertions remain
active for their own checks of those paths.

The model uses three completions, two engines, two fills, one way and two
resident lines, for both 32- and 64-byte lines, full addresses and arbitrary
channel and memory data. `ULTRA = 0`, `PREFETCH_SLOTS = 0` and
`FAST_TAG_LAUNCH = 0`. For each line size, `range*_prove` establishes twelve
buffer and way-index bounds without assuming other assertions. The matched
`boundary*_prove` uses exactly those bounds, keeps all original home
assertions, and proves the five grant-class checks together with four
completion-selector bounds. No grant-class or ownership assertion becomes
a premise. The home retains its original reset, fatal-stop, Put-alignment
and pending-memory-response environment contracts.

Separate covers drive load, LR, AMO, successful SC and zero-store grants;
`GetM` requests and `GrantFail` responses have no dedicated witness in these
five cover targets. The SC cover also requires a checked probe followed by
a read probe with the same identity. The separate `coherence_home_serial`
induction below proves home-side atomic/probe serialization.
`coherence_l1d_home` discharges the same-sector SC/writeback premise and the
other home premises at directly connected inputs of an eight-endpoint L1D.
`coherence_l1d_link` carries these premises to the L1D through the production
shared links with one through three register stages.

`coherence_home_serial` uses the identical 64-byte home model and input
contracts. All eight legal L1D request identities are admitted; the home can
hold three completions concurrently. The proof does not reduce the request
identity to endpoint 0 or constrain the channel data, request addresses,
reply values or ready inputs. It observes each successful atomic GrantM
handshake until that completion's U release, and each CheckSC handshake until
release. During the former interval the home offers no same-address probe;
during the latter any same-address ProbeRead carries the checked transaction
identity. These are home-output properties. The `coherence_l1d_link` composition below
proves their corresponding properties at the L1D after registered links.

The new four-step induction checks 46 assertions, including these two rules,
completion ownership, same-sector predecessor order, pin/recall exclusion,
probe ownership and DMA result/release state. It assumes only assertions
already proved by `range64_prove` and `boundary64_prove`, with their unchanged
four environment assumptions. None of the new serialization assertions is
assumed. The corresponding source-equality and assertion-selection checks
are in `test_home_serial_contract_model`.

The cover task removes assertions and drives two same-address requests from
reset. For each of the eight identities it reaches an AMO grant with a blocked
younger request, an SC grant with a blocked younger request, and an SC read
probe after CheckSC. All 24 witnesses replay successfully, at steps 29, 30
and 25 respectively. The cover-only primary-input schedule adds no safety
premise. Nonzero SC identities exercise the home's legal protocol; the actual
L1D uses endpoint 0 for SC.

Both serialization tasks pass through the repository runner in the pinned
image. Complete invocations took 161 seconds for `prove` and 69 for `cover`,
rounded up; their limits in `formal/coherence_home_serial.sby` and
`tests/test_run_formal.py` exceed 2.2 times their parallel-load measurements in
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/).
The largest measured container peak was 1,834,975,232 bytes,
below the 14 GB hosted-task ceiling. Both tasks run in the parallel
`test-formal` matrix. The two predecessor proofs also pass again on this source.

`coherence_l1d_home` composes the actual eight-endpoint L1D with the same
64-byte home used by `coherence_home_grant` and `coherence_home_serial`.
The L1D has one way, two 32-byte sets, stream prefetching, `cbo.zero` and
full-line stores enabled together. The home has three concurrent completions,
two engines, two fills, one way and two resident lines. The L1D's
`HOME_CACHE_BYTES=128` and `HOME_WAYS=1` match the home's two sets
(standalone grant tasks use the default 2 MiB, four-way home description with
8,192 sets); all 50 ownership and 79 snapshot invariants are reproved on this
matched two-set composition. D and C use real nine-input arbiters, including
a legal DMA requester. Separate I-cache, PTW, Zicbom, prefetch-agent and
line-client home requesters are outside this model. Addresses, memory data,
errors, response order and latency, DMA data, byte enables and backpressure
are free. All CPU inputs retain their original connections and 23 contracts.
There are no cutpoints. `WITHDRAW_ABSORBED_W=0` matches the direct connection.
This direct-link driver fixes its DMA completion status to `Consumed`, so an
errored DMA grant leaves that request pending. The linked model below returns
`Error` for that case and covers later DMA and SC progress after recovery.

Only the L1D's standalone home assumptions are disabled. The home's four
input contracts become assertions. Each stage consumes only earlier results:

- `env_prove` (4 steps) checks those four contracts, five supporting facts and
  thirteen array/controller phase, countdown, response-valid and probe-mask
  facts (including the overlapped grant's array lookup and completion token in
  `UpdateWait`). These twenty-two assertions are proved without consuming any
  other stage.
- `metadata_prove` (4 steps) checks 18 packet and controller facts using the
  home results and the established input contracts. For a selected PutM,
  `p_sc_put_busy_exact` checks the live sector matches and the issued subset
  that masks W against direct comparisons.
- `request_prove` (4 steps) uses only the home results and input contracts to
  check the 31 request identities and opcode classifications alongside the
  one-hot endpoint phase check (`hart.p_owned_phase`, 32 assertions total).
- `routing_prove` (3 steps) checks 106 assertions for D/C arbitration, DMA
  packet routing, home completion ownership and return routing to each L1D
  endpoint, including the grant-class assertions, using only the home results,
  input contracts, metadata, request facts and `hart.p_owned_phase`.
- `owned_prove` (8 steps, batched with a fresh solver) checks the 50 original
  read/local ownership facts alongside 41 local helper assertions (the six
  array/hit-path checks, 30 store/endpoint/atomic facts, three pair-record
  helpers and two read-kind helpers), assuming the home results, input
  contracts, request facts and proved grant classes (`p_route_grant_class` and
  `p_route_captured_class`). Only the original 50 ownership facts pass to later
  stages.
- `path_prove` (3 steps) proves the 32 hit-path request facts of
  `coherence_l1d_path_facts.svh`, `p_route_path_request` and the eight
  read-kind bounds among them, from the joint stage's own premises: the home
  results, the input contracts and the ownership, metadata and request facts.
  A load whose hit-path offer is refused stays requested while a non-read
  lookup waits; without these facts the joint stage's three-step induction
  fails on `p_route_path_request`, as the link stages' did at four steps.
- `match_prove` (3 steps) independently checks that the registered read/store
  sector match tracks the store ring under the original joint premises.
- `probe_prove` (3 steps) uses the routing result to check 17 probe and reply
  packet, ownership and controller facts. From the first reset edge onward,
  each of the eight reply keys must match the packet's transaction ID and
  sector address, including when the reply is idle or stalled. This checks
  both capture paths and holds even though the home model has two engines.
- Eleven three-step proofs use these results to check the other 204 assertions.
  `prove` checks the sixteen home premises and the nine hit-path request and
  read-kind assertions. The other tasks cover the store ring, store-pair
  ownership (batched with the local `p_gl_next_read_clear` handoff helper, 7
  assertions total), store-record shape, store lookup and acquisition, grant
  and twin installation, look-ahead samples, PutM ownership, writeback, array
  state and controller state.
- `store_zero_shape_prove` checks the record fields needed by a GetMZero
  acquisition. Eight `store_zero_conflict_*_prove` tasks check the upper-sector
  conflict condition, one for each possible selected store record. All nine
  tasks use three-step induction and the original conclusions from earlier
  cycles. `store_lookup_prove` uses their results at its current clock sample.

The stages select all 328 assertion cells before choosing the proof
goals. Yosys checks the size of each set and the disjointness and completeness
of the partition. The routing, match and probe tasks check the original
predicates at the clock sample where SBY makes their results available to
consumers. The partition groups receive peer conditions from the previous
cycle, with the history disabled initially. At the first failure of any
original assertion, the prior-cycle conditions still hold. The nine GetMZero
proofs therefore establish their facts in that cycle, including the conflict
check for the selected slot. The lookup group can use these facts in the
failing cycle alongside the shared premises. The partition proves the
original conjunction and preserves the induction relationship between
snapshot ownership and the SC/writeback exclusion.

Each stage uses the same eight-record model.
The ring contributes eight validity checks and sixteen look-ahead sample
checks, one per record and writeback slot. The two nine-port arbiters' vector
`p_control_later` assertions check every port. The script preserves equivalent
arbiter cells until stage selection so `routing_prove` checks
`c_arbiter.p_valid_select` alongside the other direct arbiter properties.

The array facts exclude unreachable induction states in which an arbitrary
write-delay count keeps an answered shadow lookup alive until its former read
slot is reused. The write countdown is bounded by `DATA_WRITE_LATENCY + 1`;
lookup countdowns use their configured latencies. Controller/array phase
relations also exclude a stale reply while the controller waits to issue a
lookup. A hit-port prefetch bypasses the lookup phase, and a probe update
changes tags without a data write. The consumer keeps all fifty original
ownership assertions and its eight-step depth.

The home results are the matched `range64_prove`, `boundary64_prove` and
`coherence_home_serial:prove` theorems. Five reset-cover profiles reach all
eight live endpoints, successful and failed SC grants, the checked SC read
probe, same-sector ordinary and absorbed writeback acknowledgements before
SC GrantM, and SC GrantM beside a live other-sector writeback. Twelve
sticky-history checks witness eight events. The scalar endpoint cover
samples its sticky history at frame 50. The separate hybrid
`rvy_endpoints_cover` samples all 150 frames for the endpoint history,
a successful tagged read with nonzero upper data, a tagged writeback
and the first writeback of the prefix store. The last cover requires
its address, both dwords and the tag together. Memory supplies no tags
before this writeback. The hybrid task adds the CPU's capability-store
alignment contract. The harness already gates capability writes on a
full mask and a 16-byte aligned address.

The separate four-step hybrid induction `rvy_tags_prove` uses the same
CPU contracts and free inputs. It checks the source of the read response,
stability of its upper dword and tag under backpressure, and zero tags on
memory reads. The error-response tag and general writeback-source checks
remain outside this induction.

In the direct and staged absorbed profiles, the DMA reader holds Done
until the hart accepts the SC probe. The DMA result lets SC issue while the outstanding
snapshot keeps the dirty writeback from transferring at the home. Cover
schedules constrain only cover inputs. `test_l1d_home_composition_contract`
audits the CPU wiring, parameters, assumption count and stage selections.
`test_l1d_home_partition_history_preserves_first_failure` checks that SBY
preparation preserves both sampling choices when a peer also fails.
`test_l1d_home_lemma_checks_the_last_legal_sample` checks a failure at a
sample that the environment permits even when it permits no successor.

The budget entries retain earlier pinned-image observations. The following
measurements predate the theorem split and include source and artifact
validation. The allowances for the earlier stages still cover those runs.

| Composition task | Prior recorded seconds | Earlier merge seconds | Recorded runner seconds |
| --- | --- | --- | --- |
| `env_prove` | 92 | 99 | 154 |
| `metadata_prove` | 94 | 103 | 182 |
| `owned_prove` | 619 | 778 | 927 |
| `request_prove` | 106 | 101 | 195 |
| `path_prove` | — | — | 103 |
| Original joint `prove` | 2,488 | 2,238 | 2,139 |
| `atomic_cover` | 116 | 105 | 121 |
| `ordinary_cover` | 135 | 118 | 131 |
| `absorbed_cover` | 135 | 137 | 137 |
| `other_cover` | 128 | 132 | 146 |
| `endpoints_cover` | 116 | 127 | 117 |

`path_prove` and the original joint `prove`, which used the read-slot facts,
ran under a 32 GiB container limit beside at most one other proof and peaked at
1,064,235,008 and 1,112,588,288 bytes. The original `prove` measurements of
2,932, 3,234 and 3,632 seconds describe earlier configurations of that same
combined stage. After the store ring grew to eight records, two hosted runs
passed the reset base case and then hit the 8,820-second deadline in the full
three-step induction query. [First hosted run](https://github.com/twosigma/frost/actions/runs/49905458299/job/153948282222)
[Second hosted run](https://github.com/twosigma/frost/actions/runs/49978176607/job/154516857188)

| Stage | Retained measurement seconds |
| --- | ---: |
| `routing_prove` | 110.324 |
| `match_prove` | 52.448 |
| `probe_prove` | 45.442 |
| Eleven conclusion partitions | 80.478–437 |
| `store_lookup_prove` | 87.772 |
| Nine GetMZero proofs | 55.342–124.113 |

The restored environment, ownership and store-pair proofs at `fd6cf1234`
pass in 60, 574 and 437 SBY seconds, respectively. The budget uses the
largest applicable completed observations (154, 927 and 437 seconds).
The 25-assertion `prove` conclusion partition uses its own 80.478-second
measurement. The monolithic theorem observations are marked superseded
because they cover a different assertion set.

Per-task limits live in `formal/coherence_l1d_home.sby` and
`tests/test_run_formal.py`, each at least 2.2 times every retained parallel-load
observation for its current configuration in
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/).
Both limits are 1,260 seconds for `store_pair_prove` and 840 seconds for
`array_prove`. The latter took 325 seconds with two workers checking store
reuse. The highest retained peak is 5,264,420,864 bytes.

Earlier merged runs used a 14 GiB container limit and peaked at
5,225,025,536 bytes. The prior checkpoint used a 13 GiB limit and peaked
at 5,257,535,488 bytes. Those observations remain retained. These results
apply to direct links. The following composition handles registered links;
CPU-side contracts, four-way replacement and 32-byte home-line composition
remain open.

| Prerequisite | Prior recorded seconds | Merged runner seconds |
| --- | --- | --- |
| `coherence_home_grant:range64_prove` | 36 | 51 |
| `coherence_home_grant:boundary64_prove` | 283 | 409 |
| `coherence_home_serial:prove` | 161 | 176 |

All three prerequisites pass again, each with at least a 2.2x parallel-load
allowance in its `.sby` file and `tests/test_run_formal.py`.

`coherence_l1d_link` carries the same sixteen home premises through the
production registered channels with `LINK_STAGES=1,2,3`, on the direct
composition's eight-endpoint geometry with stream prefetching, `cbo.zero` and
full-line stores enabled together: one L1D way, two 32-byte sets, 32-bit
addresses and `TAG_BITS=2`, beside the one-way home with 64-byte lines. The home
has two sets, matching the direct composition. Every channel uses the same
register depth in a task; mixed depths and depths above three are not covered.
This model connects one L1D hart; a second private hart, I-cache, page-table
walkers, Zicbom, separate prefetch agents and line clients remain outside the
composition. D and C each merge all eight endpoints before one shared credit
link, as in `coherent_hart_cache` and `cpu_top`. The home arbitrates that
channel against a DMA agent that issues one allocating 32-byte request at a time
(`non_alloc = 0`), while production `coherence_dma_ingress` has 4 slots
(`SLOTS=4`) and non-allocating requests (`i_req_non_alloc`). Successful requests complete
as `Consumed`; errors complete as `Error`, matching the production ingress. DMA
cancellation is outside this model. P uses a one-credit link; R, WA, G and U use
always-taken links; W uses the production mirror link. `WITHDRAW_ABSORBED_W=1`
matches these registered connections. The source, DMA and memory inputs remain
free under the same 23 CPU contracts. These include initial reset, sticky fatal
stop, issue credits, local reservation and atomic protection, and bounded
maintenance responses. No standalone link assumptions or channel cutpoints are
added.

The FIFO monitor uses constant lookup choices for its small head/count fields. A
separate one-step `ring_prove` at each link depth proves these choices equal the
original modulo arithmetic for every encoding, including unused heads, with zero
assumptions. This changes only observer arithmetic.

At each link depth, matched environment, metadata, request, routing and
ownership stages precede the joint proof. They read the same source and
parameters (with local helper defines on `owned_prove` and the joint `prove`
stage). Their induction depths are 4, 4, 4, 4 and 8 respectively. A separate
three-step `history_prove` checks two reset and put-selection history facts
without assuming any earlier result. These activate the home blocking checks
from the first state of the joint induction, excluding an arbitrary selected put
with unset history flags. The joint stage consumes these facts only after they
pass. A separate four-step `probe_prove` establishes P/R ownership, packet
identity, controller phase constraints and probe-location uniqueness. Every live
R register preserves the source's clear error bit and aligned address. This
stage retains 25, 29 or 33 checks for one, two or three registers respectively.
The metadata stage has 21, 23 or 25 checks according to the link depth.
Each depth checks both PutM masks as in the direct composition.
Environment retains 9 assertions; `request_prove` checks the 31 request
classifications alongside `hart.p_owned_phase` (32 assertions) without assuming
ownership. At two and three registers, `channel_prove` (4 steps) first proves
FIFO positions, credits, packet headers and shared arbiter state from metadata,
request facts and `hart.p_owned_phase`. The routing stage consumes those facts
only after their producer passes; the one-register routing stage proves them in
its own induction. The routing stage proves request and completion ownership
through D, G, C and U, including the shared arbiters and grant classes.
`owned_prove` (8 steps, batched with a fresh solver) then consumes the home
results, input contracts, request facts and proved grant classes
(`p_route_grant_class` and `p_route_captured_class`) to prove the 50 original
read/local ownership facts alongside 41 local helper assertions (the six
array/hit-path checks, 30 store/endpoint/atomic facts, three pair-record
helpers and two read-kind helpers, 91 assertions total), passing only the
original 50 ownership facts to later stages.

A separate four-step `writeback_prove` checks mirrored W returns, frozen-put
ownership, absorbed replies and keyed WA acknowledgements before the joint
consumer uses those facts. It assumes only the already proved transport and
private ownership facts. A four-step `path_prove` stage proves 32 hit-path
request facts from the controller stage's premises. A load offered to the hit
path but not taken stays requested while a non-read lookup waits, so the stage
proves that the requested slot stays valid, unanswered and a load: it is in no
hit-path stage and is not the read under lookup, local check or acquisition, and
no other route answers it first. Load endpoints, the local atomic and a failed
read keep valid, unanswered slots, and endpoint reads are loads and local atomic
reads AMOs. These read-slot facts live in `coherence_l1d_path_facts.svh`, which
the home composition proves as well. They have no term for the controller being
active, since a fatal stop can freeze the controller while the slot flags and
the hit path's later stages keep changing. Without them the four-step induction
failed from unreachable states in which another route answers and frees the
requested slot. That shows four steps are not enough; a deeper induction was not
tried. A four-step `controller_prove` stage assumes the 23 of
them it does not prove itself and proves 25 facts about acquisition addresses,
atomic state and captured grants.
Store-ring facts, endpoint acquisition metadata, atomic grant classification and
endpoint drain checks are proved with the queue snapshots in a later stage. A
separate four-step `mirror_prove` stage checks sequence bits and return-register
positions; the three-register writeback stage consumes those facts. Its
`wcontrol_prove` stage first checks header ownership and acknowledgement order
with 96 assertions; `writeback_prove` then keeps the seven original full-payload
assertions using those proved control facts. A four-step `phase_prove` stage
proves ten register-consistency checks and the one-way selector bounds, using
only the earlier ownership and probe facts. A separate four-step `classes_prove`
stage proves eleven grant-class checks, the probe-format check and equality of
endpoint zero's saved acquisition and request packets from the earlier routing
results. A four-step `queue_prove` stage then proves 70 assertions, including 51
more of the 81 snapshot facts and nineteen store and atomic control checks, using
only the ownership, controller, phase and receiver-class results, together with
the eight saved-grant class checks already proved by routing. It does not
consume home-engine assertions. The twin lookup snapshot relates its address to
the pending store head and requires a free victim slot. A further queue check
proves that an owed twin has no acquired store record using its endpoint. The
same-sector twin/writeback exclusion remains a joint assertion.

With one link stage, the joint proof checks 94 assertions by two-step
induction. When the home selects a grant, the registered opcode must
match the opcode in the selected result buffer until the grant leaves.
The buffer check excludes a same-sector writeback without an acknowledgement
in flight for a successful SC. Without the opcode check, an arbitrary
induction state can pair a buffered `GrantFail` with an outgoing `GrantM`
and bypass the exclusion. A retiring write can also launch a read that
skips lookup. Its prepared address must name the sector of the valid read
slot used to check for store conflicts. The proof asserts both facts
alongside the other 92 checks.

With two and three link stages the joint proof uses three-step induction,
batched with a fresh solver, for 100 and 108 assertions respectively.
All three joint proofs include the remaining 20 snapshot
facts, the local `p_gl_next_read_clear` overlapped-read handoff helper, the
sixteen original interface premises and the remaining link receiver and credit
checks. Other link checks are established by the earlier transport stages. The
joint proof consumes only the earlier home and matched private-stage results and
the independently proved queue facts.

The one-stage routing, mirror and writeback guards count 348, 4 and 57
assertions with a signal on the predicate port after optimization. They also
verify named ownership and sequence properties in that selection. Yosys can
retain different names for equivalent constant-true checks, which can change
the number of cells in a partition.

Transport lemmas track each endpoint through requests in the shared credit
links, home completions, grants in flight, private completion and releases in
flight. The home can issue a successor's probe after releasing an atomic
completion while its U packet is still in flight. The lemmas show that the
release reaches the L1D before that probe, and preserve the checked-SC identity
until the L1D sees the release. Writeback lemmas track ordinary and absorbed
ownership through mirror W, R replies and WA acknowledgements. A same-sector
acknowledgement reaches the L1D before its successful SC grant. Each R register
also preserves the SC read reply's absorption of a matching live writeback, so
the exclusion remains available when the home consumes the delayed reply.
Fatal-stop behavior remains in the model, combining `i_fatal_stop`, `hart_fatal`
and `home_fatal` directly rather than crossing `link_fatal_in`/`link_fatal_out`.
A monitor records an absorbed reply that drains from R after the home stops; its
assertions require fatal stop and continued ownership of the frozen put. This
accounts for the stopped receiver without restricting fatal-stop inputs or the
original interface properties.

Finally, `s1_grant_prove`, `s2_grant_prove` and `s3_grant_prove` recheck the
unchanged `p_grant_keeps_modified` with writeback withdrawal enabled by two-step
induction. These stages prove 28 assertions. The shared grant helper and link
assertion require a head store's sector to have no live endpoint owner
throughout Acquire, including its wait for write-back credit. This excludes
conflicting owners before an acquisition handshake can occur. They consume
only the 50 ownership facts, all 79 snapshot facts from the phase, queue and joint
stages, and sixteen home premises already proved for that exact connected model,
together with the original 23 CPU contracts. Thus none of the sixteen home
premises remains a standalone assumption in the composed grant result. Because
the grant stages depend on the `queue` and joint (`s{1,2,3}_prove`) stages for
those assumed snapshot and home facts, running only `*_grant_prove` after an
RTL change proves nothing; any targeted rerun must include those preceding
stages.

Nine reset-cover profiles at each depth reach SC GrantM and GrantFail, the
checked SC read probe, ordinary and absorbed same-sector writeback before SC
GrantM, other-sector writeback alongside SC GrantM, an AMO grant and an
other-sector probe while that AMO remains granted, and grants received by all
eight endpoint identities. The LR/zero profile reaches the endpoint-zero shared
and zero-grant class predicates and the twin-sector installation. The DMA error
profile reaches an Error completion, a later successful DMA grant and then SC
GrantM. The hit-cover profile (`s{1,2,3}_hit_cover`) loads `0x40`, drains the
read, and issues an AMO to `0x40`, reaching the grant theorem's own trigger (a
non-store grant whose lookup hits its sector). All 66 cover checks pass and
replay across these twenty-seven profiles. Cover-only schedules add no safety
premise. The retain profile (`s{1,2,3}_retain_cover`, 20 steps) runs the proof
harness itself instead of the cover wrapper, under its 23 CPU contracts alone
with fatal stops free, and reaches the states the read-slot facts above are
for: a load refused during a non-read lookup stays requested and is then
taken, and a fatal stop freezes the controller while such a request is kept.
With one link stage both are first reached at step 8.
`test_l1d_link_composition_contract` audits input wiring, shared
arbitration, link modes, parameters, original assumption count and predecessor
selections. `tests/test_coherence_l1d_path_mutations.py` plants two bugs, and
each must fail `p_route_path_request` with a counterexample both in
`s1_path_prove` and in `s1_controller_prove`, which assumes the path facts.
Letting LR and AMO reads raise the hit-path request fails both stages' base
cases at step 3 (61 and 59 seconds; 94 and 97 in an earlier run, which the
records keep). Letting the response port free the slot of a request kept
through a non-read lookup first fails at step 8, past the four-step base case,
so that case runs each stage's own premises and targets as a twelve-step
bounded check (130 and 118 seconds). Both bugs also fail the home
composition's `path_prove` and `prove`, whose base cases end at step 2: the
first in six-step bounded checks (58 and 61 seconds), the second in
twelve-step ones at step 8 (108 and 129 seconds). Every case has a 900-second
allowance.

All 54 safety tasks pass unbounded induction. Together with the 30 cover
profiles, the runner registers 84 tasks. The table records retained
completed measurements in seconds, including the hosted one-stage joint
proof. It excludes reused results. `s2_writeback_prove` uses the 604-second
measurement from the five-worker merge run. The three hit covers ran under
a 14 GiB container limit. The path and controller stages ran two at a time,
and the retain covers ran beside one other proof. The three queue proofs
ran with seven concurrent proof workers.
They check the Modified tags and the pending Modified write address,
using the saved store way from the phase proofs.
Each queue proof has a 2,460-second limit.

| Link task | One stage seconds | Two stages seconds | Three stages seconds |
| --- | --- | --- | --- |
| `env_prove` | 100 | 103 | 149 |
| `metadata_prove` | 124 | 109 | 113 |
| `owned_prove` | 629 | 566 | 759 |
| `request_prove` | 131 | 120 | 130 |
| `ring_prove` | 51 | 40 | 41 |
| `channel_prove` | — | 544 | 744 |
| `routing_prove` | 949 | 1126 | 1406 |
| `history_prove` | 123 | 123 | 118 |
| `probe_prove` | 245 | 269 | 360 |
| `path_prove` | 211 | 246 | 226 |
| `controller_prove` | 289 | 277 | 295 |
| `mirror_prove` | 123 | 127 | 128 |
| `wcontrol_prove` | — | — | 592 |
| `writeback_prove` | 491 | 604 | 224 |
| `phase_prove` | 143 | 139 | 133 |
| `classes_prove` | 119 | 154 | 139 |
| `queue_prove` | 702.02 | 1000.31 | 788.75 |
| `prove` | 1737.598 | 1411 | 3329 |
| `grant_prove` | 139 | 319 | 245 |
| `atomic_cover` | 150 | 155 | 135 |
| `ordinary_cover` | 158 | 153 | 159 |
| `absorbed_cover` | 166 | 124 | 157 |
| `other_cover` | 147 | 116 | 151 |
| `line_cover` | 142 | 172 | 174 |
| `error_cover` | 152 | 140 | 186 |
| `amo_cover` | 143 | 116 | 161 |
| `endpoints_cover` | 189 | 168 | 209 |
| `hit_cover` | 170 | 148 | 156 |
| `retain_cover` | 62 | 59 | 61 |

After the read-slot facts moved to `coherence_l1d_path_facts.svh`, the path
stages passed again in 136, 162 and 154 seconds and the controller stages in
199, 199 and 187 seconds; each record keeps the task's largest measurement.

The restored ownership proofs at `fd6cf1234` pass in 510, 463 and 457 SBY
seconds. The one- and two-stage joint proofs pass in 889.78 and 586.89
pytest call seconds. The larger one-stage observation comes from
[hosted run 50307577876](https://github.com/twosigma/frost/actions/runs/50307577876/job/155383666753),
and the two-stage record uses the retained 1,411-second measurement. The
restored three-stage joint proof takes 3,327 SBY seconds and 3,329 seconds
for the complete solo invocation.

Per-task SBY and runner limits live in `formal/coherence_l1d_link.sby` and
`tests/test_run_formal.py`, each at least 2.2 times its parallel-load
measurement in
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/),
and all 84 tasks run in the parallel `test-formal` matrix of
[`.github/workflows/ci.yml`](../.github/workflows/ci.yml). The one-, two- and
three-stage joint proofs have 4,500-, 4,560- and 7,800-second allowances.
The three-stage joint proof runs in a one-worker job, where no other solver
runs beside it. Of the other 83 tasks, 48 run in two-worker jobs and 35
run in three-worker jobs.

The earlier measurement campaign used a 13 GiB container limit for most
tasks. The hit covers used 14 GiB. The path and controller stages and retain
covers used 32 GiB and peaked below 1.9 GB in samples taken every five
seconds. The largest measured peak in that campaign was 5,436,207,104 bytes,
below 14 GB. The restored three-stage joint proof completed alone with a
16 GiB container limit. Its recorded 1.80 GB peak comes from hosted runs of
the proof alone in its job and includes the importer's 10% margin.
These proofs cover one-way caches and 64-byte home lines with one through
three register stages. CPU-side contract discharge, four-way replacement
and 32-byte home-line composition remain open.

`rvy_tags32_prove` and `rvy_tags64_prove` use four-step induction at
the two line sizes with the four external contracts. They check zero
tags for memory reads and DMA grants, and stable tags on a stalled
memory request. They assume none of the index lemmas.

The six scalar `coherence_home_grant` tasks include two covers. Both reach
zero, load, LR, AMO and successful SC grants at steps 12, 14, 14, 28 and 29.

| Home task | Measured seconds |
| --- | --- |
| `range32_prove` | 19 |
| `range64_prove` | 36 |
| `boundary32_prove` | 94 |
| `boundary64_prove` | 283 |
| `boundary32_cover` | 25 |
| `boundary64_cover` | 42 |

Per-task limits live in `formal/coherence_home_grant.sby` and
`tests/test_run_formal.py`, each exceeding 2.2 times its parallel-load
measurement; these tasks and the two route tasks run in the parallel
`test-formal` matrix.

The table records earlier runs of the nineteen composed history pairs under a
13.75 GB container limit. All durations and allowances below are in seconds, and
peaks are container kernel memory peaks in decimal GB.

| History prefix | Cover step | Cover seconds | BMC seconds | Cover / BMC peak GB | Cover / BMC allowances |
| --- | --- | --- | --- | --- | --- |
| `pair` | 185 | 62 | 139 | 1.04 / 4.51 | 600 / 1,800 |
| `upper_zero` | 99 | 49 | 104 | 0.97 / 3.31 | 600 / 1,800 |
| `arrival` | 212 | 58 | 106 | 0.97 / 3.35 | 600 / 1,800 |
| `attached` | 129 | 56 | 117 | 0.98 / 3.33 | 600 / 1,800 |
| `snapshot` | 177 | 62 | 110 | 0.98 / 3.65 | 600 / 1,800 |
| `writeback` | 152 | 56 | 106 | 0.97 / 3.34 | 600 / 1,800 |
| `pending` | 221 | 69 | 119 | 1.30 / 3.61 | 1,800 / 1,800 |
| `lr` | 46 | 45 | 106 | 1.00 / 3.31 | 600 / 1,800 |
| `amo` | 75 | 45 | 98 | 1.00 / 3.36 | 600 / 1,800 |
| `withdraw_s0` | 186 | 60 | 109 | 1.23 / 3.48 | 1,200 / 1,800 |
| `withdraw_s2` | 226 | 72 | 125 | 1.24 / 4.00 | 1,200 / 1,800 |
| `matrix_w1_l32_s0` | 197 | 52 | 176 | 0.78 / 7.85 | 1,800 / 1,800 |
| `matrix_w1_l32_s2` | 242 | 65 | 214 | 0.95 / 10.43 | 1,800 / 1,800 |
| `matrix_w1_l64_s2` | 229 | 71 | 229 | 1.19 / 11.25 | 1,800 / 1,800 |
| `matrix_w4_l32_s0` | 320 | 82 | 196 | 0.80 / 8.14 | 1,800 / 1,800 |
| `matrix_w4_l32_s2` | 389 | 98 | 216 | 1.45 / 10.69 | 1,800 / 1,800 |
| `matrix_w4_l64_s0` | 308 | 77 | 219 | 1.14 / 10.57 | 1,800 / 1,800 |
| `matrix_w4_l64_s2` | 376 | 95 | 240 | 1.62 / 11.50 | 1,800 / 1,800 |
| `withdraw_w4_l32_s2` | 422 | 173 | 772 | 1.64 / 4.44 | 1,800 / 2,400 |

Every cover reaches its complete history, and every paired byte check passes.
The allowances exceed 2.2 times the measured runner durations. All thirty-eight
tasks bit-blast word-level cells with `techmap` and `opt -fast -keepdc` before
export, keeping the entire target within `DONT_CARE_SAFE` and every task under
12 GB (11.50 GB peak on `matrix_w4_l64_s2_bmc`). The bounded histories
use `abc bmc3` except for `withdraw_w4_l32_s2_bmc`, which uses BTOR.

All 38 `coherence_grant_history` tasks run in two-worker jobs of the
[`test-formal` matrix](../.github/workflows/ci.yml), with per-task
limits in `formal/coherence_grant_history.sby` and
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/).

The `coherence_l1d_home` composition discharges the home premises at direct
L1D inputs, using the eight-identity atomic/probe result from
`coherence_home_serial`. `coherence_l1d_link` proves transfer through one,
two and three register stages and rechecks the unchanged grant assertion
with writeback withdrawal enabled. Four-way replacement, 32-byte home-line
composition and CPU-side contracts remain open. The standalone combined-feature
grant chain separately proves both 32-byte and 64-byte home lines.

The grant family keeps thirteen original assertions together and checks
`p_grant_keeps_modified` in four cases, `coh_l1d_multi_grant_ep0_bmc` through
`coh_l1d_multi_grant_ep3_bmc`. Only the assertion is guarded by the selected
`grant_ep_q` value; operational logic, inputs, assumptions and depth are
unchanged. Three endpoints give a two-bit index, so the four cases exhaust
all encodings, including the padded index. Their conjunction is exactly
the original assertion. All five tasks preserve all fourteen covers (the twelve
original covers plus `c_path_low_conf_shadow` and `c_path_conf_rearm`).
All five BMCs are required to replace the former grant task.
Every existing cover task is unchanged. The BMCs check every step from zero
through 39; BMC mode does not query cover reachability. Separate mutation
checks allow a failed grant to launch, suppress dirty-victim data validity,
or report a Modified state during a grant hit. Both the original and split
models fail the same assertions at steps 12, 27 and 30, respectively.

Before this merge, on the same source and image, the original grant task
passed in 10,437 seconds. The five replacement tasks passed in 286 seconds (control),
845 (endpoint 0), 6,692 (endpoint 1), 2,731 (endpoint 2) and 38 (padded
endpoint 3). The largest query is 36% shorter; the sum is 10,592 seconds,
about 1.5% greater. Splitting permits parallel CI execution. Each task
allowance exceeds 2.2 times its measured duration; the numbers above use
the slower completed repeat where
available. The original and endpoint 1 ran concurrently on the shared host.
On the merged tree, the padded endpoint 3 case passed in 80.41 seconds
including the runner (77 seconds SBY clock, 71 seconds process). Its
180-second allowance gives 2.24 times the largest of those measurements.

A later complete runner measurement for padded endpoint 3 took 60 seconds,
preserving the earlier 38-second observation and the same assertions,
assumptions, engine and depth; per-task limits for the five grant tasks live
in `formal/coherence_l1d.sby`, `tests/test_run_formal.py`, and
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/).

The fast budget suite checks every grant task's per-task allowance and the
parallel job timeout of its `test-formal` shard in
[`.github/workflows/ci.yml`](../.github/workflows/ci.yml), keeping every job
at or below 360 minutes.

Before this split, the combined grant task had a 16,620-second allowance
in a 360-minute job. That allowance used paired runs: main `7beacf895`
passed in 4,572.09 seconds and `dfac6a115` in 10,568.13 seconds through
frames 0–39. Their ratio, 2.311446, scaled the available main CI maximum
of 2,813.92 seconds to 6,504.22 seconds. The CI reference is
[run 46209746620](https://github.com/twosigma/frost/actions/runs/46209746620/job/141197556227):
the available history contained one fresh execution and four newer uses of
its pass marker. The paired runs removed only timeout directives and used
a six-hour outer ceiling, retaining all fourteen assertions and parameters.
The five tasks above replace that combined query and retain its checks;
their individual limits cover the measured case durations across the parallel
`test-formal` shards (the shared task retains its 16,620-second allowance, and
the endpoint partitions retain their independent allowances).

This proof still uses one way, two 32-byte sets, 32-bit addresses, three
request endpoints, eight read slots, eight store records and two write-back
slots. Scalar and sector data are already outside the final grant cone;
address comparisons, store masks and ownership histories dominate its cost.
Output pruning uses the AIG backend's normal deletion; deleting top output
ports earlier removed no additional state. Depth 40 is retained:
external backpressure and repeated transactions give no finite longest
grant history from which to justify a smaller bound.

The zero-line, full-line, withdrawn-put (`WITHDRAW_ABSORBED_W=1`), L1D data
word, store payload/grant, four-way data, and AXI bridge tasks all run across
the subsystem-grouped parallel `test-formal` jobs in
[`.github/workflows/ci.yml`](../.github/workflows/ci.yml). The scheduled local
real-array checks partition depth 80 into three independent tasks without
cross-partition assumptions: `coh_l1d_local_data_bmc` checks arbitrary-byte
preservation and deferred probe data (CaDiCaL), `coh_l1d_local_hold_bmc` checks
the grant multiplexer, local image, load payload and reply holds (CaDiCaL), and
`coh_l1d_local_control_bmc` checks every remaining assertion (BMC3's default
solver). Fast tests require the same model as the scheduled local cover,
complementary assertion selections, and exactly one CI job per task.

The 42-cycle scripted stream checks are likewise partitioned:
`coh_l1d_stream_bmc` keeps every assertion except five wide payload identities
and holds, which `coh_l1d_stream_hold_bmc` checks. Both retain the original
scripted model, interface assumptions, depth 42, and BMC3 with CaDiCaL. Fast
tests check that the two selections cover the full model and that neither
assumes the other's facts.

The free-input, no-store stream checks use the same partition at depth 24:
`coh_l1d_stream_free_nostore_hold_bmc` checks those five payload holds and
`coh_l1d_stream_free_nostore_bmc` keeps every other assertion. Both retain the
original no-store input constraint. The fast model tests cover both stream
variants and reject extra assumptions, cutpoints and input ties.

The independent `coh_l1d_stream_outlier_prove` also proves all five shared
payload assertions without a depth bound. Its free-input, stores-enabled
model includes the scripted and no-store specializations; none of the BMCs
assumes its facts. Count guards require all 247 checks before selection (after
combining five bounded loop assertions into named universal reductions). The
scripted and no-store stream control BMCs retain 242 assertions, and the
payload tasks retain the complementary five. The free-input, stores-enabled
depth-32 check uses the independently proved prefetch-conflict and
read-to-store match identities. The eight-endpoint
`coh_l1d_rd_match_stream_prove` keeps word-level comparisons for Boolector
and proves the registered match identity by two-step induction with the
initial reset assumption. Of 242 assertions, five depth-32 tasks check 226.
The other 16 have unbounded proofs on the same eight-endpoint geometry. `coh_l1d_stream_free_ep_bmc` checks
pairwise live-endpoint distinctness (1) at depth 32 with a 2,400-second
allowance. `coh_l1d_stream_free_store_bmc`
checks store head, probe exclusion and yield (10). `coh_l1d_stream_free_store_acq_bmc`
checks store endpoint, acquisition and launch (10).
`coh_l1d_stream_free_grant_bmc` checks grants, snapshots and probes (13).
`coh_l1d_stream_free_bmc` checks the other 192 bounded assertions.

The data group keeps arbitrary inputs, stores, the full array and the
original reset contract. Count guards account for all 16 original checks.

| Checks | Proof and dependencies |
| --- | --- |
| `p_path_shadowed` | `coh_l1d_stream_owned_prove` with no assumed assertions |
| `p_bounded_path_slots`, `p_bounded_path_answer_once` | `coh_l1d_stream_path_slots_prove` using 45 ownership and local lemmas |
| `p_read_hit_data`, `p_skipped_array_data_unused`, `p_shadow_tags_only`, `p_insert_lookup_set`, `p_insert_lookup_valid`, `p_insert_lookup_way` | `coh_l1d_stream_data_prove` using the prefetch conflict identity, ownership and local lemmas, snapshot array consistency and absorbed-clean ownership |
| `p_read_status_exact`, `p_read_turn_pointer` | `coh_l1d_stream_read_status_prove` using prefetch conflict, ownership, local, array progress, hit-path, snapshot and path-slot lemmas |
| `p_read_owned_exact`, `p_bounded_shadow_agreement`, `p_block_zero_exact`, `p_bounded_grant_pick_live`, `p_bounded_array_available` | `coh_l1d_stream_free_data_prove` using the read-status task's premises plus `p_go_copies` and `p_go_array_init` from `coherence_l1d_grant:prove` |

The last task uses four-step Boolector induction with eight supporting
invariants. It compares the pending hit to the resident tag and relates
each pipeline request to its read slot. The tag copy and initialization
facts are independent of that comparison. No bounded result enters the stream induction.

The control BMCs and unbounded control proofs
include the absorbed-PutM ownership, snapshot-image control and held-reply
checks. The 161 unbounded stream checks split acyclically into
`coh_l1d_stream_store_prove` (2 store probe-exclusion and yield assertions,
11 minutes, PDR), `coh_l1d_stream_data_prove` (8 array data, shadow-tag and
insert-lookup assertions, 10 minutes, PDR), `coh_l1d_stream_read_status_prove`
(11 grant-attribute, read-status, read-turn, snapshot-owner and atomic-identity
assertions, 9 minutes, 3-step word-level Boolector induction using the
upstream ownership, snapshot and `coh_l1d_stream_path_slots_prove` hit-path
slot lemmas), `coh_l1d_stream_snapshot_hold_prove` (2 snapshot probe-reply
image and hold assertions, 5 minutes, independent PDR with no lemma
assumptions), and `coh_l1d_stream_prove` (138 remaining control assertions,
66 minutes, three-step Boolector induction with 17 additional control
invariants). `coh_l1d_stream_path_slots_prove` (5 minutes, 4-step
word-level Boolector induction) proves the 22 `PATH_SLOTS_PROOF` hit-path slot
unownedness and exclusion lemmas on the full-array eight-endpoint stream model
(matching `coh_l1d_stream_owned_prove`, with no cutpoints), assuming only the
45 lemmas from `coh_l1d_stream_owned_prove`.
The stream branch of `coherence_l1d_boundary.svh` checks
reply and lookup ownership, legal phase and operation pairs, and the
acquisition and write state of endpoint zero. The helpers introduce no
additional assumptions. Separate count checks protect both assertion sets.
`coh_l1d_stream_snapshot_prove` uses 8-step induction to prove snapshot
invariants, including absorbed-PutM ownership, on the same stream model. It
uses the read ownership, array-progress and hit-path load-kind lemmas from
`coh_l1d_stream_owned_prove`. `coh_l1d_snapshot_cover` exercises the
StoreConditional grant ordering constraint and snapshot probe paths.
The unbounded stream partitions (`coh_l1d_stream_prove`,
`coh_l1d_stream_store_prove`, `coh_l1d_stream_data_prove`,
`coh_l1d_stream_read_status_prove` and `coh_l1d_stream_snapshot_hold_prove`)
together retain all 161 assertions; the companion
`coh_l1d_stream_store_limit_prove` (600-second allowance) proves
`p_borrowed_store_limit` and `p_store_endpoint_limit`
(together with their two inductive helper invariants `p_store_limit_ep0_head`
and `p_store_limit_borrow_done`) unbounded by 3-step induction on the identical
eight-endpoint stream model, assuming only the 45 read-ownership and local
lemmas proved by `coh_l1d_stream_owned_prove` and the 53 invariants proved by
`coh_l1d_stream_snapshot_prove`.
The companion `coh_l1d_stream_borrow_cover` runs on the `coh_l1d_stream_free_bmc`
depth-32 model (with unrelated non-store inputs tied off and cover queries
starting from frame 18, preserving every transition from reset) and witnesses
both `c_stream_head_borrow` (frame 19) and `c_stream_two_borrowed` (frame 27)
within the stream BMC's bound (measured at 738 seconds solo and 829 seconds
under load, 1,920-second allowance).
On the identical stream model, the ownership proof retains 52 assertions: 29
read ownership lemmas, 16 local facts (including the five
`p_local_{addr,tag,size,way,read}_stable` checks), four array-progress facts
(`p_read_array_*`), two hit-path load-kind facts (`p_read_path_req_load` and
`p_read_path_s2_load`), and `p_snap_active_sticky`. Its grant-lookup lemma
proves that the captured prefetch class matches the endpoint's current
acquisition. An active shadow lookup awaiting a hit-path answer retains its
load kind; a stage-1 hit-path request's slot, and a valid, unanswered stage-2
slot, hold ordinary loads.
Each partition consumes the read/local facts and removes `p_read_array_*`
and `p_read_path_*`; the snapshot proof consumes the 29 read ownership lemmas,
`p_read_array_*` and `p_read_path_*` and retains 53 assertions. Exact property
counts guard these selections, the five stability checks and the additional
ownership lemmas. `coh_l1d_stream_owned_cover` reaches an active, unanswered
shadow lookup in `LookupWait`, and active, unanswered stage-1 and stage-2
hit-path loads, at steps 9, 3 and 8 on the eight-endpoint ownership model with
free inputs. It retains three covers at depth 80 with a 600-second
allowance. The matching
`coh_l1d_stream_prefetch_cover` uses the existing hint driver to train a stream
and answer its requests, reaching a grant lookup with `grant_prefetch_q` set on
that same eight-endpoint geometry. Its one cover queries from frame 64 with
every transition from reset retained through depth 160 and a 1,800-second
allowance. Both run in the parallel `test-formal` matrix. Output hiding lets
optimization prune cones unrelated to the covers or interface assumptions.
The proof tasks retain their original interface assumptions and scripts.
The read-status reference retires both buffered and bypassed responses after
every completion source.
`coh_l1d_hint_cover` preloads a resident sector, trains the stream with three
preceding misses, and covers dropping that hint followed by checking and
acquiring its absent successor. It retains exactly one cover at depth 160
with a 1,200-second allowance.
The standalone L1D assumption that an accepted StoreConditional `GrantM`
has no live same-sector `wb_live` slot is discharged for the one-endpoint,
scalar-store configuration in `coherence_sc_wa`. This unbounded proof has
zero assumptions and composes production `coherence_l1d`, production
`coherence_home`, a legal DMA requester, a free-latency memory responder,
and all eight real `coherence_link` channels for `LINK_STAGES` 0, 1, 2, and 3.
The three-stage proof took 544.74 seconds with seven proof workers.
Its SBY and runner limits are 1,380 seconds.
For a selected PutM, the completion invariant checks the live match
and requires every issued match to block W through the issued mask.
It uses an eight-bit request-address domain, disables stream prefetching,
zero stores and full-line stores, and issues no ordinary reads. It does not
establish the eight-endpoint combined-feature premise; `coherence_l1d_home`
establishes that premise with direct links, and `coherence_l1d_link` with
one through three register stages and the production shared D/C links.
Fast tests pin the complete contracts, source
specialization, registration, shard membership and allowances.

For the absorbed-writeback cover, the DMA read holds its completion on C until
the hart accepts the StoreConditional's `CheckSC` probe. The issued
StoreConditional then keeps W blocked when DMA releases its slot, so its
`ProbeRead` absorbs the same-sector writeback before `GrantM`.

Opening undefined values with `free_undefined.ys` adds per-RAM free inputs
that lengthen the boundary tasks. The `test-formal` matrix in
[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) assigns each case
to exactly one job. Keep a job's name when its tasks change, because the name
selects its reuse cache.

Four jobs cover RVY. The tag controller, memory and coherence, Zyhybrid,
and capability core jobs select the capability tasks and their mutation
checks independently of the ordinary jobs. Each uses one worker.

The `test-formal` matrix has 73 jobs. Of these, 56 use two workers, 6 use
three and 11 use one. The `workers` field controls concurrency. Of the jobs
with `serial` in their names, 22 use two workers, 3 use three and 7 use one.

| Three-worker job | Memory index | Job limit (minutes) |
| --- | ---: | ---: |
| Coherence L1D 8 | 7 | 330 |
| Coherence L1D 9 | 8 | 330 |
| Load and store queues 1 | 24 | 360 |
| Coherence system serial 15 | 64 | 360 |
| Coherence system serial 16 | 65 | 360 |
| Core and vector serial 6 | 72 | 360 |

`Core and vector serial 8` holds all ten
`vec_sector` tasks and their mutation check at `workers: 2` (`cover_ff` allows
780 seconds against its 307-second serial measurement, covering the 742.94-second
two-worker margin). Each parallel task needs at least 2.2 times its slowest
applicable completed time after scaling for contention.

The 11 single-worker jobs are `RVY tag controller`, `RVY memory and coherence`,
`RVY Zyhybrid`, `RVY capability core`, `Coherence L1D
serial 1` (`coh_l1d_multi_store_acq_bmc` solo, with a 20,400-second task limit
and a 360-minute job limit), `Coherence L1D serial 2`, `Coherence L1D serial 3`,
`Coherence L1D serial 16` (the three-stage L1D link joint proof
`link_s3_prove`), `Coherence system serial 1`, `Load and store queues serial 1`,
and `Load and store queues serial 2`. A case whose recorded peak is above
12.0 GB stays in its area's two-worker job and runs alone there.

A filter names a family when its job holds every case with that prefix, and
single cases otherwise. `Other tasks` selects every case that no listed prefix
covers, so the cases of a new target usually run there. A new case of a split
family can match no filter. The fast shard check then fails until a job of its
area lists the case. When no job has room, add one with a `memory_index`
above the highest assigned index. Retired indices stay reserved.

Size a job with the slowest completed run of each case. That includes a run
that its record keeps only in `observations` because it took longer than the
case's limit divided by 2.2.

Each entry declares its filter, job limit, `workers` (`1..4`) and
`budget_convention` (`allowances` or `measured`). The matrix lists jobs by
decreasing estimated duration from `tests/fixtures/ci_hosted_job_seconds.json`.
Each estimate adds 600 seconds of setup to the memory-aware task plan and
rounds the sum up to whole seconds. Ties follow increasing `memory_index`.
Task limits come from `formal/*.sby` and `tests/test_run_formal.py`.

`tests/ci_parallel.py formal` keeps pytest collection order with one worker.
With several workers it picks the longest waiting task that fits the 12.0 GB
concurrent memory budget, leaving 4 GB on a 16 GB hosted runner. A task with
no recorded peak or a peak above 12.0 GB runs alone. Parallel jobs require a
peak for every task. Each job allows at least 2.2 times its planned wall time
within 360 minutes. A job with a Coherence L1D task among several has a
330-minute cap. `tests/test_ci_job_order.py` replays every parallel job through
the workers' queue and compares it with the plan.

The fast shard check collects the workflow's actual test
command and checks every selected proof, mutation and installed-tool check. The
[measurement fixture](../tests/fixtures/ci_formal_budgets/) contains the
machine-readable per-case records, with sources. Every collected case needs a
record with `seconds` and `source` under `measurements/<test-module>/`,
regardless of its job's convention. Records measured directly under parallel load
on a 4-CPU container include `"parallel_workers"`. For a task eligible to
overlap, `tests/ci_formal.py` scales a measurement made with fewer workers
by the full job factor (`1.00x`, `1.10x`, `1.28x`, `1.45x` for 1 to 4
workers). Exclusive tasks use the unscaled time. Missing declarations,
missing measurements, stale cases, limits below 2.2 times the parallel-load
measurement, job timeouts below 2.2 times the measured wall
time, `workers > 1` shards missing a recorded peak on any task, unusable
task allowances, and equality at the 80% boundary all fail the
fast suite. Summed plans charge the runner allowance, including its fallback,
even when an inner SBY timeout is shorter. The margin check uses the smaller of
the runner and SBY limits. A timed-out measurement is a lower bound and cannot
certify a completed plan.

Each formal queue passes `--memory-records formal-memory-records.jsonl` to
`tests/ci_parallel.py formal`, which appends one JSON line per fresh pass
(`task`, `peak_bytes`, `seconds`, `method`, `exact`, `upper_bound_bytes`, the
sample count and `max_overlap`). CI requires a `formal-memory-<memory_index>`
upload when the job records a new pass. Each matrix row keeps its index when
reordered. The scheduler tracks `max_overlap`
at slot claims and releases. It counts the largest number of simultaneously
occupied slots during each task, including its own. Failed, timed-out and skipped
tasks count toward concurrent tasks' `max_overlap` while they hold a slot.
Only passed tasks emit memory records. A single-worker job keeps pytest's
collection order while recording. The job's container cannot create a cgroup of
its own, so memory is sampled every 0.2 seconds. For a task that runs alone, the
worker uses the container's `memory.current`, the quantity the container `memory.peak`
records in the fixtures measure (`cgroup-sampler`). For overlapping tasks,
each worker uses the summed resident memory of itself and everything it started
(`rss-tree-sampler`). Against the container `memory.peak`
of the same task alone in a fresh container (twelve tasks from 0.1 to 8.3 GB)
the container samples ranged from 0.97 to 1.00 of the peak and the resident
sums from 0.90 to 1.27.

A sample can miss an allocation shorter than the interval, and the container's
`memory.peak` cannot be reset per task, so only some records are measured
peaks. A record is `exact` when the task ran alone and the container's own
`memory.peak` rose during it. Every record also carries `upper_bound_bytes`,
the container's `memory.peak` after the task; the container's lifetime peak is
at least the task's own peak however short its spikes, so it is a sound but
pessimistic bound (a 128 MiB burst lasting 0.1 s after a 384 MiB task, which both
samplers miss, is bounded by 384 MiB plus the container baseline instead of
being recorded as 22 MB).

`tests/import_formal_memory.py --run <run id>` (or a directory of records)
writes the largest adjusted peak for each task as `memory_peak_bytes` with a
`memory_source` label. The default margin is 10% for exact peaks or bounds
raised to at least their own sample. Plain cgroup samples receive 10% and plain
RSS samples 20%. An adjusted plain sample can raise a task's value without
`--accept-sampled`. The flag admits tasks that have only plain samples. Each
records file represents one job container. `memory.peak` is a lifetime figure,
so the bound for a later solo task can inherit the combined peak of earlier
overlapping tasks. The importer requires a positive integer for `max_overlap`
when present and assumes 1 for legacy records that omit the field. It excludes
a whole file when any of its records has `max_overlap` above 1, including when
a pass overlapped a failed or timed-out task. If only unsuccessful tasks
overlapped, a later solo pass can still contribute a lifetime bound.
`--accept-overlapped` makes every record in the file eligible, including later
solo tasks and exact records. Older artifacts counted overlap at the 0.2 s
memory samples and can undercount brief overlaps. The importer requires
`--allow-lower` to lower an existing value (integer or float). Lower one only
with a solo measurement that, with its margin, still covers every hosted sample
of the task. The importer skips tasks with no measurement file, and prints how
many tasks gained, raised or kept a record and how many of the fixtures now
have one. The scheduler uses the largest `memory_peak_bytes` or `peak_bytes`
from the task record and its retained observations. A shard can declare
`workers > 1` only if every task has a recorded peak and the plan respects the
concurrent memory cap and the task and job margins.

The recorded plans combine fresh CI call durations with successful local
container receipts for new and updated proofs. The merged-source receipts
from 2026-12-04 retain earlier observations beside each task and use the
largest successful duration for its allowance check. Pre-partition measurements
of `coh_l1d_multi_bmc` and `vec_head_mmu` are excluded from their successor
partitions. Recorded successful local measurements remain available for
allowance-sized jobs as well. Larger previously recorded group measurements
remain floors on the summed per-task plans; they never replace missing case
measurements. Both conventions reserve exactly 600 seconds, and every job is
capped at 360 minutes.

The former single-endpoint control conjunction (`coh_l1d_bmc`, 11,942.61
seconds in CI) and other-sector kept-probe conjunction (`bmc_probe_kept_other`,
a 10,503-second timeout) cannot fit the six-hour ceiling at 2.2 times those
observations. The load queue's core-configuration BMC
(`load_queue:bmc_core_config`) reached its 2,400-second CI limit after the
load-queue L0 index hash and store write buffer. Each proof now has independent
assertion partitions that share a prepared model.

| Original proof | Independent tasks | Assertions | Depth |
| --- | --- | --- | --- |
| `coh_l1d_bmc` | `coh_l1d_control_ownership_bmc` | 36 | 40 |
| `coh_l1d_bmc` | `coh_l1d_control_grants_bmc` | 41 | 40 |
| `coh_l1d_bmc` | `coh_l1d_control_probes_bmc` | 9 | 40 |
| `coh_l1d_bmc` | `coh_l1d_control_stores_bmc` | 35 | 40 |
| `coh_l1d_bmc` | `coh_l1d_control_paths_bmc` | 77 | 40 |
| `bmc_probe_kept_other` | `bmc_probe_kept_other_flow` | 22 | 80 |
| `bmc_probe_kept_other` | `bmc_probe_kept_other_value` (`p_load_value`) | 1 | 80 |
| `load_queue:bmc_core_config` | `bmc_core_config_amo` (`p_amo_*`) | 75 | 12 |
| `load_queue:bmc_core_config` | `bmc_core_config_queue` | 183 | 12 |

Each group proves its own assertions and assumes none of another group's.
The L1D groups retain all 34 original assumptions, including the independently
proved prefetch-conflict fact. The probe groups have no assumptions. The
load-queue groups retain all 67 original assumptions and share
44 covers. Two exercise capture-time SQ exclusion for arriving and waiting
loads. One reaches a delayed SC clear with a matching fill and an active
DMA invalidation.
The partition test pins the engine for each group.
The paths group is the complement of the other four L1D groups, including
unnamed assertions. The probe flow group is the complement of `p_load_value`,
and the load-queue `bmc_core_config_queue` group is the complement of
`p_amo_*`.

`tests/test_formal_control_partitions.py` compares the resolved configurations
with the original models recorded in
`tests/fixtures/formal_control_partitions.json`. It elaborates each original
model, applies the groups' actual Yosys selections, and requires their disjoint
union to equal all 198, 23 or 258 assertions. It pins the property cell
identities and checks identical assumption and cover sets. Negative checks
reject missing or overlapping assertions, added assumptions, changed commands
and reduced depths.

Each independent group completed in the pinned container through the real
formal runner, with no reuse. Measurements include startup, artifact
validation and any pauses required by host load. Recorded pauses remain
charged in these conservative plans; no result relies on deducting them.
Per-task receipts and current parallel-calibrated limits (at least 2.2 times
each parallel-load measurement) live in
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/),
`formal/*.sby`, and `tests/test_run_formal.py`, and shard membership and
timeouts live in the `test-formal` matrix of
[`.github/workflows/ci.yml`](../.github/workflows/ci.yml). Historical
conjunction measurements are context and are not borrowed for successor groups.

| Independent task | Serial measured seconds |
| --- | ---: |
| `coh_l1d_control_ownership_bmc` | 7,962.192 |
| `coh_l1d_control_grants_bmc` | 5,505.607 |
| `coh_l1d_control_probes_bmc` | 2,183.548 |
| `coh_l1d_control_stores_bmc` | 3,340.621 |
| `coh_l1d_control_paths_bmc` | 5,187.760 |
| `bmc_probe_kept_other_flow` | 1,571.843 |
| `bmc_probe_kept_other_value` | 6,126.652 |

At depth 80, `coherence_store_boundary:cover_edges_same_combined` keeps
the three load-staging covers for capture, acknowledgement and drain.
Three additional covers require a merge. After reset, store tags 0 and 1
write the same eight bytes at `0x80000000` on consecutive cycles. The
first store allocates a record containing eight `0x11` bytes. The second
must combine into that live slot, keep its tag and mask, raise its
contributor count from one to two and replace all eight bytes with `0x22`.
The monitor follows the sole record through its pop. The three covers
stage load tag 2 at the second store's capture, its acknowledgement and
the first empty cycle, respectively. Each requires the load to return
`0x2222222222222222` without an exception after drain. The delayed
`cover_edges_same` and different-sector `cover_edges_other` each retain
four covers, including promotion from two records to one.

The four-record `coherence_store_boundary` BMC checks frames 0–113 with
the L1D hit path. `bmc_four_control` checks the 22 control assertions with
all four choices of `WATCHED_STORE`. The ten value tasks each check
`p_load_value`. Stores 1 and 3 use `bmc_four_value_1` and `bmc_four_value_3`
with unrestricted issue timing. Stores 0 and 2 each use four tasks.

| Post-reset issue cycle | Watched store 0 | Earlier local time (s) | Watched store 2 | Local time (s) |
| --- | --- | ---: | --- | ---: |
| 0–47 | `bmc_four_value_0_w0` | 1,565 | `bmc_four_value_2_w0` | 2,176.573 |
| 48–72 | `bmc_four_value_0_w1` | 1,508 | `bmc_four_value_2_w1` | 2,419.902 |
| 73–91 | `bmc_four_value_0_w2` | 3,640 | `bmc_four_value_2_w2` | 4,844.449 |
| 92 and later | `bmc_four_value_0_w3` | 4,111 | `bmc_four_value_2_w3` | 3,903.009 |

All four windows preserve frame 0 (reset) and have no environment assumptions.
After reset the first normal-load issue sets `addressed_q`, preventing another
issue. Its cycle falls in exactly one window. Every window also allows a trace
with no issue. Channel stalls and store data remain independent of that
choice. The four-record tasks each have a limit of at most 15,840 seconds.

Two depth-140 tasks check the AMO home completion.
`bmc_amo_other_home_id` checks the requester, transaction ID and address
through the production endpoint and serial home with arbitrary requester
inputs and local handshakes. Every input history from the composed model is
possible in that check. `bmc_amo_other_home_result` checks the completion
status and write-done bit in the composed store-boundary model. The two
comparisons cover the entire completion payload at each original check.
The SBY and runner limits are 600 seconds for identity and 1,800 seconds
for the result. The budget records retain the
hosted timeout after frame 138 and the later hosted pass in 11,475.441
seconds for the combined comparison.

`cover_four` keeps its depth of 120 and reaches the handoff
cover at frame 57 and the drain cover at frame 92, leaving at least 22 frames
before the BMC depth. Restoring the four-record partitions to depth 120 is an
open [verification item](../ROADMAP.md#verification).

The CI jobs collect `tests/test_run_formal.py`,
`tests/test_pa_bridge_mutation.py`, `tests/test_predictor_mutations.py`,
`tests/test_fp_forward_wake_mutations.py`,
`tests/test_probe_launch_mutations.py`,
`tests/test_lq_port1_amo_mutations.py`,
`tests/test_coherence_l1d_path_mutations.py`,
`tests/test_coherence_l1d_progress_mutations.py`,
`tests/test_coherence_l1d_lemma_mutations.py`, plus the vector mutation suites
`tests/test_vec_head_mmu_run_hold_mutations.py`,
`tests/test_vec_head_mmu_lemma_mutations.py`,
`tests/test_vec_head_mmu_reuse_mutations.py`,
`tests/test_vec_scalar_boundary_mutations.py`, `tests/test_vec_vmt_mutations.py`,
`tests/test_vec_vrf_read_arbiter_mutations.py`,
`tests/test_vec_head_prepare_mutations.py`, `tests/test_vec_vmu_mutations.py`,
`tests/test_vec_unit_prepare_mutations.py`,
`tests/test_vec_unit_csr_memory_mutations.py`,
`tests/test_vec_store_walk_mutations.py`,
`tests/test_vec_mem_admit_mutations.py`,
`tests/test_vec_fp_mem_overlap_mutations.py`,
`tests/test_vec_fp_options_mutations.py`,
`tests/test_vec_vmu_fwd_mutations.py`,
`tests/test_vec_vmu_pipe_mutations.py`, and
`tests/test_vec_sector_mutations.py`
with `-m formal` and a task filter from the `test-formal` matrix in
[`.github/workflows/ci.yml`](../.github/workflows/ci.yml). CI dispatches the
selected cases through `tests/ci_parallel.py formal`. The RVY mutation checks
in `tests/test_rvy_cap_mutation.py` and `tests/test_rvy_vec_head_mutation.py` are
collected with them; they change one expression of a capability helper, of the operand
classifier or of the vector head's check and expect the proof that covers it to fail. To inspect a job's
selection, run `./scripts/frost.py run pytest` with the same files,
`--collect-only -q -m formal` and its `-k` filter.
The `./scripts/frost.py pytest` shortcut collects only cocotb tests.

The CSR BMC tasks use depth 20 and the ROB BMC task uses depth 12. The hart
maintenance composition uses ABC PDR with depth 32 and assumes 286 facts.
An independent 8-step induction checks those facts on the same model, and
their unbounded proof is required to establish the composition. The induction
assumes no properties from the composition task. `coh_hart_maint_cover`
uses depth 160. The ownership cover uses 46, the four-record cover 240,
and the free four-record and retained-snapshot covers 220. The separate
`coherent_hart_cache_production` cover uses 200. Per-task SBY and runner
timeouts live in `formal/*.sby` and
`tests/test_run_formal.py`; the runner's timeout controls wall-clock allowance,
and proof depths and engines come from each SBY file.
`--verbose` prints solver output, and timeouts report up to the last 40
captured log lines, including output from shutdown. On Linux the runner
starts a private session for each proof. On a timeout, interrupt or termination
request it signals the proof command, then stops surviving processes in
that session, including solver commands in separate process groups.
It drains both pipes before reaping the command so the session ID stays
reserved during cleanup. The runner uses `/proc` and signals tools through
process file descriptors when permitted. If the kernel or container
refuses those calls, it rechecks each tool's session before signaling by
PID. Without `/proc`, cleanup can only target the command itself.

If Yosys aborts model preparation on the RTLIL `memory_strings.count`
assertion for `MEMID`, the runner logs the error and retries once in a
fresh SBY directory. This requires an SBY `ERROR` exit (code 16) with no
engine result or trace. Both attempts share the task's wall-clock limit.
The verdict and extra-error scans exclude SBY's timestamp/workdir prefixes
and complete staging and launch messages. The staging matcher reserves
quote-period-whitespace as a delimiter to keep trailing diagnostics visible.
The runner removes the temporary directories, logs and counterexample
traces when the task ends. Formal values are two-state, so these checks
do not cover X or Z behavior in simulation.

## Producer contract diagnostics

The [contract checks](diagnostics/README.md) in `formal/diagnostics/`
probe premises and cover gaps. An unreached goal or a failing assertion
can be the expected result. The normal solver exit status is preserved.

The `coherence_store_home:cover_wide`, `lq_result_valid` and `lq_capture`
frontend ABC commands use `-exe "stdbuf -o0 yosys-abc"`. This flushes replies on the
interactive pipe and avoids a stalled exchange with Yosys. It changes neither
the mapping commands nor the solver, assertions, assumptions or bounds. The
closed script grammar accepts only this exact executable string; arbitrary
executables and scripts remain rejected.

All ten `lq_capture` and seven `lq_result_valid` parameter cases use
this launch. Capture allows 360 seconds at 16 entries and 120 seconds
otherwise. Result validity allows 210 seconds at 16 entries and 90
seconds otherwise. The CI budget fixture records per-case durations and
peaks.

## In-contract witnesses

CI runs the following cases from reset. Each
cover asks whether the check can fire under its input contract. Safety
comes from the paired BMC or induction. The bridge searches have 180-second
limits. The FP store gather reached its witness at step 15 in 368.602
CPU seconds. Its cover task allows 1,260 seconds.
The other cases have 600-second limits.

| CI target and task | Depth | Safety companion | Witness |
| --- | ---: | --- | --- |
| `bridge_requests:reuse_cover` | 20 | `coherence_control:coh_reader_prove` | An early grant reuses a released identity at a different address. The home must return the current address. |
| `bridge_requests:dma_write_cover` | 20 | `coherence_control:coh_ingress_prove` | The source-2 DMA bridge accepts a write. |
| `fp_store_gather:gather_cover` | 20 | `vec_fp_mem_overlap:queue_bmc` | A store promoted from the second descriptor gathers a register during an FP write. The model retains all 12 queue assertions and five exclusions checked by `fp_owners:exclusions_prove`. |
| `array_held_hit:bram_cover`, `bram31_cover` | 30 | `coherence_array_equiv:coh_array_equiv_data0_bmc`, `coh_array_equiv_data31_bmc` | A block RAM hit holds matching response data for byte 0 or 31 across a stall through acceptance. |
| `array_held_hit:uram_cover` | 40 | `coherence_array_equiv:coh_array_equiv_uram_data5_bmc` | The held UltraRAM response matches on byte 5 through acceptance. |
| `array_held_hit:hit_port_cover` | 30 | `coherence_array_equiv:coh_array_equiv_port_data0_bmc` | Byte 0 matches across a stall. The extra port accepts a read of another set during the stall and reports a hit as the held response is taken. |
| `vmu_forwarding:byte_cover`, `wide_byte_cover` | 16, 15 | `vec_vmu_ctx:route_bmc`, `route_v512_bmc` | A store accepted before the load data arrives sends a changed, nonzero byte at VLEN 128 or 512. |
| `vmu_forwarding:denied_cover`, `error_wait_cover` | 18 | `vec_vmu_ctx:ctx_fast_bmc`, `err_fast_bmc` | A denied read gets service for the same register, or a load fails while its dependent store waits. |
| `vmu_forwarding:overwrite_program_cover` | 36 | `vmu_forwarding:overwrite_program_bmc` | Load 1 overwrites load 0's byte and store 2 sends load 1's value. |

In the one-way array cases, the last accepted update must be a partial
write with different values for the compared byte and its neighbor. The
held hit must return distinct bytes from that row with comparison enabled.
The [local lane searches](diagnostics/README.md) let the solver choose a
trace-constant lane. CI fixes the lane to match each data proof.

The VMU routing covers check the store trigger and the delivered byte
separately. The two byte witnesses use the ordered settings of the
routing BMCs. The denied-read and error witnesses use all three memory
options and pair with explicit local safety checks. The overwrite pair checks two full aligned loads to v8 and
a store to another page. Service is eager and other readers are idle.
The initial byte, response data and release times of the write holds
are free. All 41 route assertions run over frames 0 through 35. This
bound applies only to that program and service schedule.

## Two kinds of target

Property targets check a module's own assertions, usually with `bmc` from
reset to a fixed depth plus `cover`, and a few with an unbounded `prove`. The
module's `assume` statements model its inputs, usually a reset on the first
cycle followed by a legal input protocol. The tables note the assumptions and
limits most likely to matter; the module's `ifdef FORMAL` block states its
full environment.

Equivalence targets check logic that is written in a restructured form:
computed ahead for each value of a late signal,
split into parallel scans, or built from Xilinx LUT primitives. The proof
keeps a plain reference expression beside the fast one, under a proof define
in the module (for example `SQ_LIVE_COUNT_LOCAL_PROOF`) or in a harness here,
and asserts that the two are equal. Unless a table says otherwise, these
targets make no assumptions. Inputs are arbitrary on every cycle, registers
start in arbitrary state, and the scripts cut out RAMs and submodules whose
contents don't matter, which leaves their outputs arbitrary too. Most run as
depth-1 BMC. Because the start state is unconstrained, that single step
covers every state, reachable or not, so it proves a combinational or
next-state identity outright rather than to a bound. Many scripts also pin
the number of assertions, assumptions, or covers with `select -assert-count`
qualified by `r:FLAVOR=assert`, `r:FLAVOR=assume`, or `r:FLAVOR=cover`, and
reject assumptions and initial values with `select -assert-none` (matching both
`t:$assume` and `t:$check r:FLAVOR=assume %i`), so a proof cannot pass with
its properties compiled out or reclassified as assumptions.

### Tasks requiring `rIC3`

The 25 formal tasks below use `aiger rIC3`, which the project container image
does not install. They are listed once in `tests/ci_formal.py`
(`RIC3_UNAVAILABLE_TASKS`) and kept in `LOCAL_FORMAL_TARGETS` or `local_tasks`
in `tests/test_run_formal.py`, outside the required `test-formal` CI selection.
Each affected shard reports its excluded tasks on fresh runs and on complete
reuse. The proof summary reads the filter with `tests/ci_formal.py ric3-not-run`
in both cases. Where `rIC3` is on `PATH`, run them explicitly by target:

```bash
python3 tests/test_run_formal.py --target frost_tag_controller_open
python3 tests/test_run_formal.py --target rvy_sail_ref
python3 tests/test_run_formal.py --target rvy_sail_ref_hybrid
```

- `frost_tag_controller_open` (11 tasks): `tagctl_open_e2e_prove`,
  `tagctl_open_fair_e2e_prove`, `tagctl_open_full_prove`,
  `tagctl_open_joint_prove`, `tagctl_open_r8_prove`,
  `tagctl_open_r8_e2e_prove`, `tagctl_open_r16_prove`, `tagctl_open_r32_prove`,
  `tagctl_open_r64_prove`, `tagctl_open_wide_prove`,
  `tagctl_open_wide_e2e_prove`.
- `rvy_sail_ref` (6 tasks): `sail_bounds_kind_prove`, `sail_perms_kind_prove`,
  `sail_setbounds_kind_prove`, `sail_subset_kind_prove`, `sail_cu_g3_bmc`,
  `sail_cu_g3_prove`.
- `rvy_sail_ref_hybrid` (8 tasks): `sail_bounds_kind_prove`,
  `sail_perms_kind_prove`, `sail_setbounds_kind_prove`,
  `sail_subset_kind_prove`, `sail_cu_g3_bmc`, `sail_cu_g3_prove`,
  `sail_cu_g6_bmc`, `sail_cu_g6_prove`.

### Primitive twins

The grouped operand-selection models leave 158 unconstrained cells in each
indexed RS model and 280 in each issue-tag-bank model after opening undefined
values. The combined counts are 328 and 575. The restructured models leave
35,126 indexed comparison points, 48,225 portable bank points and 52,865
primitive bank points. The two station comparisons check exact counts of free
cells and minimum counts of comparison points. Each new lowest-index group
lookup adds an unreachable default that the proof leaves free. For these D-row
models the change in named comparison bits is 142 − 16D. The previous lower
bounds were below the parent counts. Register, initializer, port and free-state
checks remain intact; no architectural output, state register or assumption is
excluded.


The FPGA build defines `FROST_XILINX_PRIMS`, which selects Xilinx LUT, MUXF,
FDRE and CARRY8 instances. Most simulations, most formal tasks and the ASIC
flow compile the portable branch. Some benches, including
`data_mem_response_mux_xilinx`, exercise the Xilinx primitives.

For the load queue, Tomasulo wrapper and SoC, run each comparison's
`prove` and `cover` tasks (plus `product_prove` and `product_cover` for
`issue_valid_pins` with `CL_PRODUCT_WAKEUP=1`) with the following commands.

```bash
./scripts/frost.py formal --target lq_state_pins
./scripts/frost.py formal --target issue_valid_pins
./scripts/frost.py formal --target issue_lane_tag_bit
./scripts/frost.py formal --target mmio_read_pins
```

Each harness compares the production portable and primitive implementations
with an independent expected result. The pin checks give both implementations
the same arbitrary inputs at the boundary of the selected logic. The
individual inputs can vary independently on every cycle. The checks leave
upstream producers and unrelated outputs outside the proof. The tag check
instantiates the production helper directly. CI runs all four pairs.

The fast test `test_pin_connections_reach_assertions` elaborates the
MMIO and load queue comparisons up to their pin connections. It leaves
the two sets of cut inputs independent and checks that each still
feeds an assertion after optimization. A second pass cuts the observed
outputs so that each tap must independently reach an assertion too.
This is a structural check. The proofs above still share input values
between the two implementations.

Run `./scripts/frost.py run pytest tests/test_prim_twins.py -m slow` for the
opt-in negative controls. Each stages a private copy of a registered proof,
changes one LUT bit or one enable in the primitive branch and requires the
original `prove` task to report an assertion failure in the harness, or in the
wrapper itself for `cl_product_wakeup`. Use `-k u_int_issue_valid_1`, for
example, to select just the second lane.

For whole-module comparisons the Yosys script reads
the module twice, once as shipped and once with the macro defined and Yosys's `xilinx/cells_sim.v`
primitive models, flattens both (memories become registers, enable and reset
flops are unmapped), and pairs registers and nets by name with `equiv_make`.
Cells from the primitive models carry a `from_prim` attribute. The selection
`@blk` follows those cells to the equivalence points they drive. Each task
fixes a floor on that count so that a primitive whose output folds to a
constant cannot silently reduce the coverage below the floor.

The 31 in-script comparison tasks across the 15 `*_twin` targets,
`id_stage_kill_equiv` and `rs_issue_tag_banks` open each form with
`free_undefined.ys`. After memory mapping they give undriven bits free
values, keep named nets and remove unused cells. Sequential targets cut their
register outputs into input/output pairs: each reader sees an arbitrary current
value and each register drives a next-state comparison, with all registers on
the rising edge of their declared clock input. The ports must match in position,
name, direction, width, declared indices and signedness. The runner checks those
declarations in `twin_ports.json` and checks each register's clock connection
and edge.

The comparison opens the two stashed forms under `twin_both` before
`equiv_make`. Tasks that pair free values across forms use `autoname t:$anyseq`
in each form so that corresponding free cells of equal width share one arbitrary
value per cycle, one-to-one; the remaining tasks keep independent free cells in
each form. The scripts pin the free-cell census and a floor on the total points
(and on `@blk` for primitive twins), then run unrestricted `equiv_simple` and
`equiv_status -assert` on every point. From any equal paired state the forms
agree on outputs and next state, including the first cycle. The in-script
comparisons hand `prim_twin_done.sv` (also opened with `free_undefined.ys`) to
SymbiYosys after `equiv_status -assert`.

The ID kill comparisons have 1,144 paired free cells without vectors and
1,288 with vectors. Each form also has 234 or 300 independent free cells,
respectively, after opening undefined values in the operand classifiers.
That gives 1,378 and 1,588 free cells per form. Both comparisons retain the
7,395-point floor and prove every point, including all eight stage outputs.

These counts hold for the default BF16 switches (`FROST_ZFBFMIN=1`,
`FROST_VECTOR_ZVFBFMIN=1`, `FROST_VECTOR_ZVFBFWMA=1`,
`FROST_VECTOR_BF16_ROLLING=0`). `fp_engine_twin` has 79 registers and
`fp_engine_slim_twin` has 61 (with BF16 disabled, 60 and 42 registers, and
1,064 / 1,148 paired free cells in `id_stage_kill_equiv` before `Zfh`/`Zbkx`).

Every in-script comparison declares its two forms, register and free-cell
counts, initial-value counts, primitive-cone floor and total point floor in
`TWIN_COMPARISONS`. The fast registry test and the formal runner check the
complete command sequence of each form through its stash, including commands in
included scripts. Immediately after the undefined-value opening each form checks
its declared pre-flattening count of initialized nets (zero for modules without
initialized RAMs). Before the register cut it checks its declared post-mapping
count of initialized nets, rejects unsupported state cells and checks its
declared register count. Commands that remove or overwrite initialization are
forbidden, except where a comparison explicitly declares `unset_init_wires`
(used by `reservation_station_twin`, `rs_issue_tag_banks`,
`rs_issue_clear`, `rs_primary_payload`, `rs_divide_gate`, `tomasulo_wrapper`,
`fp_forward_wake`, `rs_mem_broadcast`, `rs_mem_progress`, `rs_b2b_wakeup`, and `rs_int_equiv`
right after `free_undefined.ys` to clear `init` on the four two-state enum
registers `stage2_op`, `stage2_branch_op`, `gen_issue2.stage2b_op`, and
`gen_issue2.stage2b_branch_op` so those registers start from any state). Most
targets reject explicit register initializers in either form;
the five RAM-containing targets (`coherence_home_twin`,
`coherence_l1d_twin`, `reservation_station_twin`, `rs_issue_tag_banks`, and
`store_queue_twin`) preserve their compiled `a:init` attributes and the runner
checks in `twin_ports.json` that both forms have the declared count and
bit-for-bit identical initial values.

A combinational task declares zero registers and no clock. A task with
registers names one scalar clock input. Both forms check that this input
drives every `$dff.CLK` before the cut. The runner independently checks the
compiled register count, compiled init attributes and the rising edge and
clock source of each register. It resolves the named input in each module's
own bit numbering.

Both stashes feed the same `twin_ports.json` dump and `equiv_make`.
A successful comparison requires matching compiled port declarations (and
matching compiled initial values where present), all point floors and
unrestricted `equiv_simple` and `equiv_status -assert`.
`UNDEFINED_OPENING_TWINS` is empty.

The L1D twin names the internal combinational terms of
`coherence_l1d_page_filter.sv` and `coherence_read_flags.sv` in both
forms after naming the free cells. This compares internal filter logic
and the retained ready bits before completion and response masking, even
when those terms have no RTL signal names. Each selection must contain
wires and exclude free cells in both forms. The register, free-cell and comparison point checks
still apply to the complete L1D.

For an L1D count change, inspect each implementation before and after
`autoname t:$anyseq`, then compare the names across implementations.
A disabled RAM write can leave a free address or data input. The chosen
name can depend on which RAM row Yosys visits first. Matching names
produce one paired cell in `equiv_make`. Different names leave two
independent cells. Check the mux select and write enable on both sides
before changing the paired and independent counts.

The `l1d_twin_four` configuration has four ways in a 256-byte array,
five tag bits, eight misses and eight store records. It enables stream
prefetch, early grant launch, overlap and both zero and full-line writes.
The comparison includes the high way-select bit, all 24 initializer
attributes per side, at least 245 primitive points and 81,508 points
overall. It uses the same unrestricted comparison as the one-way tasks.

For `coherence_l1d_twin`, keep `!ep_borrowed_done_next[ep]` as the outer `if`
when computing `borrowed_younger_eligible` in `coherence_l1d.sv`. Combining
it with the inner head and twin exclusions changes the Yosys `$anyseq`
counts checked by the twin.

The predictor twins compare two instances with SystemVerilog assertions.
`backing_btb_twin`, `backing_btb_precompare_twin`, `pd_history_twin`,
`tage_predictor_twin` and `ittage_predictor_twin` each have `bmc`, `prove`
and `cover` tasks. The PD and history twin uses its default `bmc` only
on explicit runs and for the mutation tests. It also has proof and cover
pairs for slot-2 bimodal and cold return redirects. The direction predictor
twin adds all three modes for the halfword key.
`PREDICTOR_ASSERTION_TASKS` identifies these 22 tasks by their preparation
commands, staged file map and the tokens
of the source files containing the checks. These include the named and
unnamed checks, their guards and the PD fetch assumptions. The registered
task mode determines which checks the harness keeps. The runner verifies
the staged harness source after the proof. In `pd_history_twin`, the reference
receives the selected path PC for slot 2 and a bubble on either branch
direction change. The candidate receives the sequential wire PC and must
select the full target and suppress a wrong-path instruction itself.
The candidate applies the core's per-slot PCC permission mask to the
registered control-flow classes before history accepts them. The frozen
comparison runs without RVY, so this mask permits both slots. The RVY
fetch proof checks the packet verdict and the directed trap tests check
history ownership with one or both instructions refused.

The cold-return tasks of `pd_history_twin` set `COLD_RETURN` in the candidate.
The reference leaves a return that neither BTB predicts to execute, so one
assumption excludes every trace in which fetch presents such a return, and all
67 comparisons apply to the traces that remain. In slot 2 the assumption covers
the data of a bubble too. Those bits can choose the history bit of a slot-1 jump
that nothing predicted, which the jump's recovery replaces. The cover requires a
backing return to pop the stack under the assumption.

`rs_payload_twin` uses a two-instance assertion harness. It checks wrapper
outputs and valid issue packets to depth 5, with depth 6 for `bmc_commit_2`
and `cover_cmo_request`. The remaining twin scripts require the declared
full comparison described above.

Keep `keep_hierarchy` attributes inside `FROST_XILINX_PRIMS` or
`FROST_VIVADO_SYNTH` guards. Native flattening can leave those cells in
the proof model, where ABC and BTOR conversion can drop their output
drivers. `tests/test_sby_includes.py` checks staged HDL, including headers.
The archived predictor and CSR comparison sources use Slang to inline the
original modules.

`tests/test_prim_twins.py` requires each `FROST_XILINX_PRIMS` block in
`hw/rtl` to have a registered comparison or a reason in `NOT_COVERED` or
`NON_LOGIC`. All primitive blocks have comparisons and `NOT_COVERED` is
empty. The test rejects stale exceptions. For a covered block it checks that
the source's `read`, `read_verilog` or `read_slang` command passes
`-D FROST_XILINX_PRIMS`, loads `+/xilinx/cells_sim.v` with
`read_verilog -formal`, and retains a module from that source in the elaborated
top or the stashed top compared by `equiv_make`. For files covered by a
`*_twin.sby` entry, it scans both macro arms for literal edge controls,
initialization, `always_ff`, `always_latch` and FD-family instances. The
per-form state checks and compiled interface check also see state declared
outside those arms.

CI runs these primitive-twin comparisons, the INT_RS issue-tag copy proofs
(`rs_issue_tag_banks`, `rs_issue_tag_copies`), the dispatch bypass copy proof
(`dispatch_station_bypass_copies`), the floating-point admission proof
(`reservation_station_full_copies`), the tagged predictor's table-copy proof
(`tage_copy_convergence`), `rs_payload_twin`, and `tomasulo_wrapper` across
the parallel `test-formal` matrix in
[`.github/workflows/ci.yml`](../.github/workflows/ci.yml).

### Arithmetic in the reservation-station payload twin

The six safety tasks replace only combinational data at five points in
each wrapper. The two integer ALUs have separate result words. The word
multiplier has three partial products, the full multiplier has four tile
products, and the carry-less unit has one polynomial product before slice
selection. Before removing the arithmetic drivers, the script checks
the port counts, input widths, registers and drivers. It rejects undefined
values in the shared functions and storage in the logic feeding each
replaced product. The script connects the replacements after flattening. The simultaneous CMO request cover uses the original
arithmetic so that a free value cannot manufacture a witness.

For each point and frame, A gets a fresh arbitrary vector. B gets that
vector if the actual arguments match, and a separate fresh vector otherwise.
The ALU comparison includes the instruction and operation, both operands,
the shift hint, both immediates, link and side result. The full multiplier
uses both 65-bit operands at launch, including their sign or zero extensions.
The tile comparison uses the two registered 64-bit inputs to the tiles.
The word comparison uses both low words in full. Separate vectors let
different units produce different results even for identical operands.
There is no assumption about agreement, valid, or the result.

To replay a concrete trace, start with its identical explicit and zero
initial values and choose the same inputs, undefined bits and independent
idle payloads. At each cut choose A's concrete result and, on a mismatch,
B's concrete result too. Equal arguments to these stateless functions give
equal results, including during a bubble. All dependent logic therefore
sees the concrete values for this frame. The real flops take the same
steps, which repeats the argument through the last frame. This includes a
result feeding a branch, a load address, an exception or another operation.
The replay preserves every assumption. Extra result choices can produce
spurious failures. Every concrete failure has a replay provided the
shared functions are combinational and defined on their compared pins.

All six tasks keep the 126 assumptions. The 176 existing comparisons
keep their owners. The general task adds 16 checks for the multiply/divide
issue packet while valid, each launch signal, each unit's inputs on launch,
and both ALU tags while valid. The issue packet includes the operation,
ROB tag and full source words, including bits ignored by word operations.
The pin checks see the extensions and operation selects actually used.
Sharing depends on the inputs in each frame, so even the sixth frame is
covered without extending the five-frame launch checks.

The real product registers sample data even on invalid cycles. A bubble
can write unequal data, and a faulty hold can expose it later. Tags, valid
bits, flushes, tracker movement, slice selection, adapters and arbitration
remain in the RTL. A killed product can arrive after a flush. A select
that depends on an idle bit can choose different units in the twins. The
divider keeps its operand-dependent completion, kill and result hold.
For instance, a memo hit can finish sooner than an ordinary divide.
The first launch can occur in frame 3, counting from zero. The five-frame
bus checks can see the inputs of a full multiply or divide but end before
those results reach a bus. The floating-point multiply-add path uses
abstract data.
Like the wrapper comparison, this tests independence from idle payloads.
An identical arithmetic error or fixed exchange of two results in both
copies need not cause a difference.

## Targets

Grouped by area; `--list-targets` shows each target's tasks.

### Recovery, control and coherence companions

| Target and tasks | Scope |
| --- | --- |
| `coherence_grant_timing` (`edges_pair_bmc`, `edges_pair_cover`, `edges_upper_zero_bmc`, `edges_upper_zero_cover`, `edges_arrival_bmc`, `edges_arrival_cover`, `edges_attached_bmc`, `edges_attached_cover`, `edges_snapshot_bmc`, `edges_snapshot_cover`, `edges_pending_bmc`, `edges_pending_freeze_cover`, `pair_busy_bmc`, `pair_busy_cover`, `gp_attached_cover`, `pair_alt_w1_l32_s0_bmc`, `pair_alt_w1_l32_s0_cover`, `pair_alt_w1_l32_s2_bmc`, `pair_alt_w1_l32_s2_cover`, `pair_alt_w1_l64_s0_bmc`, `pair_alt_w1_l64_s0_cover`, `pair_alt_w1_l64_s2_bmc`, `pair_alt_w1_l64_s2_cover`, `pair_alt_w4_l32_s0_bmc`, `pair_alt_w4_l32_s0_cover`, `pair_alt_w4_l32_s2_bmc`, `pair_alt_w4_l32_s2_cover`, `pair_alt_w4_l64_s0_bmc`, `pair_alt_w4_l64_s0_cover`, `pair_alt_w4_l64_s2_bmc`, `pair_alt_w4_l64_s2_cover`) | L1D sector installation and readback across grant timings, requests and cache geometries. |
| [`coherence_l1d_tail`](coherence_l1d_tail.sby) | Four-way controller with eight endpoints and eight store records. The 15 write-overlap properties and one-hot phases of all eight request endpoints are proved together by induction at depth 5. The depth-36 trace driver covers concurrent grants, a conflict, completion, an overlapped read and its cancellation. The proof omits the trace driver. |
| [`coherence_grant_images`](coherence_grant_images.sby) | Induction for prefetch data and blocked demand grants, with 160-frame training, writeback, SC and twin-install traces. |
| `coherence_grant_line_history` (`line_scalar_cover`, `line32_scalar_cover`) | L1D grant line history for scalar writes after a zero-line allocation. |
| `coherence_grant_stall` (`stall_cover`) | Completion and release stalls on L1D grants. |
| `dma_fault` (`dma_fault_bmc`) | Cold DMA read fault with one stalled grant and matching error completion. |
| `store_link_history` (`link_conflict_first_bmc`, `link_conflict_second_bmc`, `link_put_first_bmc`, `link_put_second_bmc`) | Linked store serialization and writeback pressure for the selected byte. |
| `maintenance_production_cross` (`maint_cross_prod_bmc`, `maint_cross_prod_cover`) | Production cache maintenance through delayed rewrite, discard and consecutive fences. |
| `vec_csr_ring` (`fp_ring_cover`) | FP issue queue head wrap at the staged retirement input. One witness holds at most four entries through wrap, with an FP pop, push and flags on the same edge. A separate full push with a pop is a stress case outside the caller contract. |
| `vec_scalar_wrap` (`vscalar_wrap_nc_bmc`, `vscalar_wrap_nc_cover`, `vscalar_wrap_io_bmc`, `vscalar_wrap_io_cover`, `vscalar_wrap_cached_bmc`, `vscalar_wrap_cached_cover`) | Scalar and vector boundary behavior at tag wrap for all three memory paths. |
| `fetch_accepted` (`fetch_accepted_fetch_error_ownership_base_cover`, `fetch_accepted_fetch_error_ownership_direct_cover`, `fetch_accepted_fetch_shadow_capture_base_cover`, `fetch_accepted_fetch_shadow_capture_victim0_cover`, `fetch_accepted_fetch_shadow_capture_victim1_cover`, `fetch_accepted_fetch_shadow_capture_direct_cover`, `fetch_accepted_fetch_shadow_capture_pair_cover`, `fetch_accepted_fetch_shadow_capture_pair_direct_cover`, `fetch_accepted_fetch_shadow_capture_pair_uncached_bmc`, `fetch_accepted_fetch_shadow_capture_pair_uncached_cover`) | Fetch acceptance, redirects and physical error ownership using line IDs tracked from port handshakes. |
| `fp_pipe_full_reuse` (`fp_pipe_full_reuse_bmc`, `fp_pipe_full_reuse_cover`) | Pipelined FP credit saturation and tag reuse through a real double divide. |
| `rs_fold_delivery` (`rs_fold_delivery_cover`) | Deferred slot-two operand delivery across partial recovery and stale dispatch. |
| `rs_mem_history` (`mem_onehot_history_bmc`, `mem_onehot_history_cover`) | Real-RAM MEM reservation station issue at the last row, hold and reuse. The flush path reserves a separate branch tag between the two loads in the last rows, then reuses the first two younger tags after recovery. The acceptance paths fill all eight rows with four pairs. |
| `rs_b2b_admission16` (`prove16`, `cover16`) | Registered admission on the 16-row INT reservation station, including lane 1 and reopening after a stall. |
| `coherence_control_cover` (`coh_atomic_select_cover`, `coh_atomic_select_wide_cover`, `coh_atomic_pair_cover`, `coh_atomic_pair_wide_cover`, `coh_c_payload_cover`, `coh_c_payload_wide_cover`, `coh_arbiter_result_cover`, `coh_atomic_guard_cover`, `coh_atomic_guard_sources_cover`, `coh_read_flags_cover`, `coh_read_select_cover`, `coh_read_select64_cover`, `coh_read_select_xilinx_cover`, `coh_read_select64_xilinx_cover`, `coh_grant_select2_cover`, `coh_grant_select4_cover`, `coh_grant_select8_cover`, `coh_read_owners1_cover`, `coh_read_owners3_cover`, `coh_read_owners4_cover`, `coh_read_owners8_cover`, `coh_miss_credit1_cover`, `coh_miss_credit3_cover`, `coh_miss_credit4_cover`, `coh_miss_credit8_cover`) | Coherence helper covers for selector priority, missed credits, release timing, atomic data and arbiter results. |
| `coherence_completion_history` (`coh_completions_pairs_cover`, `coh_completions_fast_partition_cover`, `coh_completions_history_plain_cover`, `coh_completions_history_pairs_cover`, `coh_completions_history_partition_cover`, `coh_completions_history_partition2_cover`, `coh_completions_history_fast_cover`, `coh_completions_history_fast_late_cover`, `coh_completions_history_fast_partition_cover`) | Home completion slot occupancy, simultaneous transitions, fast grants and partition reuse. |
| `coherence_home` (`coh_home_fill_result_cover`) | Concurrent engine and memory-fill results in the composed home. |
| `rob_replay_history` (`f071_local_bmc`, `f071_local_cover`) | Twelve frames of replay cause, state after a trap flush and clean reuse at the same tag. The 30-frame search covers both CDB orders for nonbranch completions. Two additional histories follow a completed JALR stalled at the head. On release, the two buses deliver distinct live tags. Each bus in turn must deliver the link value for the same head and retirement must write that value to x1. |

### Additional investigations outside CI

The files under [investigations](investigations/) contain companion tasks,
including completed local checks awaiting CI budgeting, searches that still
need a completed run and a measured CI budget, and traces awaiting review.
Run them from `formal/`, the base for their `[files]` paths.
For example, from the repository root, run

```sh
./scripts/frost.py run env YOSYS_MAX_THREADS=1 bash -c 'cd formal && sby -f -d /tmp/restore investigations/core_restore_wfi.sby core_restore_wfi_cover'
```

Both `core_restore_wfi` tasks use 64 frames with the same CPU model and
a single initial reset assumption. The model keeps 17 WFI assertions,
four retirement checks, three WFI input contracts checked as assertions
and four restore checks across the two commit lanes and register banks.
Its 27 covers include a saved wake, the successor held during a drain
and interrupt arrival around atomic admission. The script checks each
assertion group before sending the model to the solver. Passing those
checks establishes the model contents only.

`fv040_untied_bmc` reproduces the store ACK mismatch at step 4 when
`ZERO_LINE=0` and `i_write_zero` is unconstrained. The scalar tasks follow
the parent configuration and tie that input low. The disabled buffer
decodes a scalar push while the checker still tests the raw zero bit.
The untied task deliberately violates that input contract.

`fv040_path1_cover` reaches `c_fv040_rearm` at step 23. With a store miss
pending and the one-bit confidence counter clear, a stage-3 hit matches
the slot of a shadow lookup. A stalled response blocks bypass. The same
slot enters stage 4 and confidence returns to one. The older response
stays valid with its ID, data and error unchanged.

The cover samples the hit. `p_fv040_buffer` checks the transfer one cycle
later if reset stays low. A trace that ends in reset can reach the cover
without exercising the assertion. The separate `fv040_path1_bmc` targets
all safety assertions over 80 frames and remains outside CI.

The two original fetch error BMCs retain their free inputs. The base trace
moves backward from offset 28 to offset 0 of the same line. The IMMU in
`if_stage` supplies the PC offset and the following aligned word, including
across a page boundary. This rules out that pair.

In `fetch_accepted_fetch_error_ownership_direct_bmc`, the step-11 failure
follows a PC change after an unaccepted fetch with `i_retarget` and
`i_fetch_replay_consume` low. The provider sets `retarget_now` and expires
the borrowed fault. The checker expects it to persist because the physical
line matches. This PC change violates the caller's contract. While the
selected cached provider has no valid window, `fetch_pc_decoupled` holds
the PC or signals a redirect alongside the changed PC. The decoupled
front end ties replay consumption low.

The registered `fetch_accepted_fetch_error_ownership_direct_cover` reaches
`c_prefetch_retry` at step 15. The xRET target borrows the opposite fill
engine. Its fault survives the unrelated prefetch reply. After a redirect
away and back to the same physical line, a fresh read succeeds. The
`held` flag tracks a stable, line-aligned PC separately on each visit
without constraining the inputs. This is one witness in the bounded
provider model. Its `aligned_demand` requires `i_need_word1` at the start
of a line, while `if_stage` can assert it only at the last word.

The `fetch_window_*` companions apply the same IMMU wiring as
`FETCH_PAIR_PROOF` and leave PC changes free. The direct monitor checks
expiry on a retarget before or during the unrelated clean return and
retention during a held request. `fetch_window_direct_cover` requires
both `c_moved_pc_expires` and `c_prefetch_retry`.

In the directed pending zero-store history (`HISTORY=6`), the full
lower-sector grant replaces a dirty victim in the one-way L1D. All three
training reads have returned and no read slot is live. The writeback slot
accepts the victim on the same `Freeze` edge that the array accepts the
lower sector, so the controller goes straight to `UpdateWait`.

The registered `edges_pending_freeze_cover` targets that write, the upper
twin write in `Update` and both readbacks. The 400-frame `edges_pending_bmc`
checks both zero installs at the array handshake regardless of phase,
verifies the readbacks and requires completion by cycle 380.

The lower-sector store never reaches `Update` on this schedule.
The later `Update` write at that address serves a read. This bounded
result leaves the question open under mixed traffic.

The L1D forwarding tasks use a 32-bit controller or a 56-bit controller
with a parallel 64-bit read selector. The 64-bit path accepts the same
requests through a 74-bit payload and checks its choice against the L1D.
The endpoint and array interfaces support up to 56 physical address bits.

The bounded and inductive ABC tasks that specify `aigsmt boolector` use
the image's Boolector to reconstruct failing witnesses and identify the
assertion. The option takes effect only after an ABC failure.

The local [`rs_fold_delivery_bmc`](investigations/rs_fold_delivery.sby)
uses `abc bmc3 -g` with `aigsmt boolector`. It checks
204 model assertions over frames 0–9 (7 `p_fold_*` deferred slot-two
delivery assertions plus both-slot delivery checks and the direct
pre-issue tag identity check under `RS_PRETAG_LOCAL_PROOF`).
The 9 source assumptions in the station's fold harness cover reset,
partial-flush dispatch suppression, capacity limits and slot-1 intent.
The generated clock constraint brings the ABC count to 10.
Because frame 0 resets the rows and slot 1 takes the lowest free row,
the two slot-1 fallback checks on `indexed_delivery_1` and
`indexed_delivery_2` for `repair_slot1_target_q[15]` can first become
enabled at frame 10, outside the 10-frame bound. A separate depth-12
`smtbmc boolector` witness run under the same 9 assumptions reached both
row-15 enables with matching fallback values at step 10.

[`fp_forward_live`](fp_forward_live.sby) proves all 19 assertions by
induction with free launches, competitors, flushes and abstract FP data.
A surviving FMA offer reaches the FIFO on the next edge. A fast offer
excludes a competing FMA offer, an occupied skid and a collision that
could fill it. Its surviving tail therefore writes the FIFO directly too.
The queued word has at most sixteen older results including the adapter.
Each service opportunity consumes one unit of this budget or grants the
tracked result. A held result needs at most one more. Seventeen is the
exact maximum in this model for each path, independent of elapsed stalls.

Only the cover task selects a launch and arbitration schedule. Separate
streams of seventeen fast operations or seventeen FMAs fill the adapter
and FIFO. Two competitors block service until the tracked word is queued.
After sixteen opportunities one blocked cycle puts it in the adapter.
A distinct live ALU result shares the last grant. The registered pair
appears at step 39 for fast operations and 44 for FMAs. The proof checks
the FP word against the FIFO write data and the arbiter input. The ALU
tag and word must match the grant inputs. Arithmetic is outside this model.

Each row lists only tasks outside the runner. Keep the original proofs and
bounds in place when promoting a companion into its registered target.

| Review | Configuration | Tasks outside CI |
| --- | --- | --- |
| F035, F049 | [`core_restore_wfi`](investigations/core_restore_wfi.sby) | `core_restore_wfi_bmc`, `core_restore_wfi_cover` |
| F038 | [`coherence_grant_timing`](investigations/coherence_grant_timing.sby) | `pending_skew_bmc`, `pending_skew_cover`, `gp_clean_bmc`, `gp_clean_cover`, `gp_flush_bmc`, `gp_flush_cover`, `gp_pair_bmc`, `gp_pair_cover`, `gp_zero_bmc`, `gp_zero_cover`, `gp_attached_bmc` |
| F039 | [`coherence_grant_line_history`](investigations/coherence_grant_line_history.sby) | `line_train_cover`, `line_put_cover`, `line_twin_cover`, `line_sc_cover`, `line64_history_bmc`, `line32_train_cover`, `line32_put_cover`, `line32_sc_cover`, `line32_history_bmc` |
| F039 | [`coherence_grant_stall`](investigations/coherence_grant_stall.sby) | `stall_bmc` |
| F040 | [`coherence_l1d_pressure`](investigations/coherence_l1d_pressure.sby) | `fv040_untied_bmc`, `fv040_path1_bmc`, `fv040_path1_cover`, `fv040_path6_bmc`, `fv040_path6_cover`, `fv040_single_bmc`, `fv040_single_cover`, `fv040_stream_bmc`, `fv040_stream_cover` |
| F041 | [`coherence_store_replay`](investigations/coherence_store_replay.sby) | `fv041_old_bmc`, `fv041_old_cover`, `fv041_old_late_bmc`, `fv041_old_late_cover`, `fv041_same_bmc`, `fv041_same_cover`, `fv041_other_bmc`, `fv041_other_cover` |
| F043 | [`snapshot_edge`](investigations/snapshot_edge.sby) | `snapshot_edge_bmc`, `snapshot_edge_cover` |
| F043 | [`snapshot_rhold`](investigations/snapshot_rhold.sby) | `snapshot_rhold_bmc`, `snapshot_rhold_cover` |
| F043 | [`dma_fault`](investigations/dma_fault.sby) | `dma_fault_cover` |
| F043 | [`store_link_history`](investigations/store_link_history.sby) | `link_conflict_first_cover`, `link_conflict_second_cover`, `link_put_first_cover`, `link_put_second_cover` |
| F044 | [`maintenance_cross`](investigations/maintenance_cross.sby) | `coh_hart_maint_cross_cover` |
| F045 | [`vec_csr_ring`](investigations/vec_csr_ring.sby) | `fp_ring_bmc` |
| F045 | [`vec_csr_mix`](investigations/vec_csr_mix.sby) | `csr_mix_bmc`, `csr_mix_cover` |
| F048 | [`fp_restore`](investigations/fp_restore.sby) | `fp_restore_bmc`, `fp_restore_cover` |
| F054 | [`vec_fp_stream_real`](investigations/vec_fp_stream_real.sby) | `f16_due_bmc`, `f16_due_cover`, `sum_due_bmc`, `sum_due_cover` |
| F059 | [`fetch_accepted`](investigations/fetch_accepted.sby) | `fetch_window_base_bmc`, `fetch_window_direct_bmc`, `fetch_window_direct_cover`, `fetch_accepted_fetch_error_ownership_base_bmc`, `fetch_accepted_fetch_error_ownership_direct_bmc`, `fetch_accepted_fetch_shadow_capture_base_bmc`, `fetch_accepted_fetch_shadow_capture_victim0_bmc`, `fetch_accepted_fetch_shadow_capture_victim1_bmc`, `fetch_accepted_fetch_shadow_capture_direct_bmc`, `fetch_accepted_fetch_shadow_capture_pair_bmc`, `fetch_accepted_fetch_shadow_capture_pair_direct_bmc` |
| F063 | [`fp_issue_reuse`](investigations/fp_issue_reuse.sby) | `fp_issue_reuse_bmc`, `fp_issue_reuse_cover` |
| F064, F065 | [`rs_split`](investigations/rs_split.sby) | `rs_split_bmc`, `rs_split_cover` |
| F064 | [`rs_fold_delivery`](investigations/rs_fold_delivery.sby) | `rs_fold_delivery_bmc` |
| F068 | [`coherence_l1d_selection`](investigations/coherence_l1d_selection.sby) | `l1d_forward_32_rtl_bmc`, `l1d_forward_32_rtl_cover`, `l1d_forward_32_xilinx_bmc`, `l1d_forward_32_xilinx_cover`, `l1d_forward_64_rtl_bmc`, `l1d_forward_64_rtl_cover`, `l1d_forward_64_xilinx_bmc`, `l1d_forward_64_xilinx_cover`, `l1d_reuse_1_bmc`, `l1d_reuse_1_cover`, `l1d_reuse_3_bmc`, `l1d_reuse_3_cover`, `l1d_reuse_4_bmc`, `l1d_reuse_4_cover`, `l1d_reuse_8_bmc`, `l1d_reuse_8_cover` |
| F071 | [`rob_replay_history`](investigations/rob_replay_history.sby) | `f071_local_bmc` |
| F071 | [`rob_replay_source`](investigations/rob_replay_source.sby) | `f071_source_bmc`, `f071_source_cover` |
| Vector division | [`vec_div_lane_radix4`](investigations/vec_div_lane_radix4.sby) | `prove_64`, `bmc_sew8`, `cover_64` |
| BF16 | [`bf16_retire_program`](investigations/bf16_retire_program.sby) | `retire_cover`, `drain_cover` |

In the local radix-4 divider investigation, `prove_64` checks the controller,
each digit decision and the updates to the remainder and quotient registers
after alignment and each division step. It does not prove the end-to-end
64-bit quotient and remainder against a division operator. `bmc_sew8`
checks that relation and latency for 8-bit operands within its bound.
`cover_64` exercises the fast paths, long divisions, resets and reuse.

The two BF16 retirement covers give examples. They fix the program and set
every other free value to zero, except that `retire_cover` chooses a scenario
of `bf16_retire_program.sv` (six are named; the other two values put the
multiply-add first at SEW 32) and how long scenario 3's mispredicted branch
waits. In `bf16_retire_program`, a short program enters at the decode stage of
a CPU with a vector unit. The model includes the loop predictor. The program
has no memory instructions, so the absent vector memory unit reports idle
and ready with no load destinations. The separate ownership proofs keep the
memory unit and inspect its outstanding load reports. `retire_cover` seeks a
BF16 instruction that retires with a nonzero `vstart`, a mispredicted branch
while a retired one enters the vector queue, and the traps of a conversion
and a multiply-add at an unsupported element width. `drain_cover` asks for
the widening conversion, the narrowing conversion and the vector-vector
multiply-add to retire and the vector unit to become idle.
`vec_pair_bf16` reaches a join with a packed dot and read-ahead swaps for both
BF16 and non-BF16 FP operations in one program (via `bf_roll_take` at two lanes
or BF16-qualified `roll_swap` at the default four lanes).
At VLEN 256 the dedicated two-lane reader can handle BF16 conversions
and multiply-adds on streams starting at zero with more than eight
elements. With that path disabled, general read-ahead can handle BF16
widening and widening multiply-adds with two or four lanes. BF16 narrowing
on the general path needs four lanes. A restart uses ordinary reads.

The formal command inventory includes the `setundef` commands in the local
BF16 retirement witness.

`investigations/coherence_grant_line_history.sby` passes `-D GRANT_LINE_PROOF`
when reading `coherence_store_buffer.sv`, matching `coherence_grant_line_history.sby`
and the store-buffer ports connected by `coherence_l1d.sv` under that macro.
Its nine original depth-160 tasks stay local. [`coherence_grant_images`](coherence_grant_images.sby)
checks the eight history assertions by induction at both home line sizes.
One checks the full image, address, state and mask at prefetch installation.
The other seven check the pending grants on endpoints 1 through 7 while
both writeback slots are occupied. Induction also checks that endpoint
zero never tracks a prefetch, that the active prefetch has a nonzero
endpoint and that the image survives until installation.

The five imported properties come from `coherence_l1d_grant_line` at the
same geometry. The two ownership tasks establish phase, installation and
pending ownership. For 32-byte lines `snapshot_prove_32` establishes
`p_snap_active_sticky` and `p_snap_ep_meta_6`. For 64-byte lines
`owned_prove` and `records_prove` establish those two facts respectively.
The other controller assertions in the original BMC are outside this
history induction.

Separate witnesses drive only the public inputs, under the original
interface assumptions. Three sequential loads train the stream. A
64-byte home line also allows a full store pair alongside the prefetch.
Dirty evictions use both writeback slots before a matching acknowledgment
lets the waiting demand drain. Endpoint zero handles the SC check. On a
64-byte line a read and a probe of a different block arrive while a
twin is due, followed by installation. The scalar-write witnesses stay
in `coherence_grant_line_history`.

The original `investigations/rob_replay_history.sby` checks all 48
assertions together. CI splits the same 12-frame safety bound between
`reorder_buffer:bmc` for the 45 underlying assertions and
`rob_replay_history:f071_local_bmc` for the three replay checks.
This bound reaches replay but excludes a full ROB with pointer wraparound.
The replay task keeps the source assumptions, flattens the RAM drivers
and removes unused output ports before compiling the model for ABC.

The two old-response covers in `investigations/coherence_store_replay.sby`
have short witnesses. Use store bytes 0x34 and 0xa7, release D, C and U
when their respective `fv_waited` bits are set and release G when
`delayed` is set. These choices restrict only the witness search.
The stale response and fresh readback occur at steps 25 and 48 for
back-to-back stores and at steps 26 and 56 with a delayed second store.
Neither trace establishes the 120-frame safety bound.

`investigations/coherence_grant_stall.sby:stall_bmc` runs `btor btormc` after
`techmap`, `opt -fast -keepdc`, and `setundef -undriven -anyseq` (matching
`coherence_grant_history.sby`), passing depth 49 (`k = 0..48`) with 10
assertions, 67 `$assume` cells (68 BTOR constraints), and 0 covers in 249 s;
depth 49 clears the one-cycle `async2sync` registration boundary so
`p_go_schedule_drain` and `p_go_schedule_complete` (`f_go_cycle_q == 46` at
`k = 47`) are checked at `k = 48`. It remains outside CI.

### Fetch and branch prediction

Use `./scripts/frost.py formal --target decode_targets` for the RV64
arithmetic checks and `./scripts/frost.py formal --target if_direction_payload`
for the stall capture checks. The two
`decode_targets` tasks and the `if_direction_payload` cover search have
90-second limits. The [measurements](../tests/fixtures/ci_formal_budgets/sources/local-decode-targets.json)
include both the solver times and the wall time of each target.

Two helpers remain in source lists without a production instance.
`pd_redirect_next_equiv` checks the standalone `pd_redirect_next` and the
frozen PD reference uses its own copy. Live `pd_stage` registers candidates
before selecting the redirect. Live `if_stage` carries the F0 prediction
through F1 and the parcel queue. The `pd_stage` and `if_stage`
[cocotb benches](../tests/README.md) check these paths independently.

The composed PD/ID payload transition check runs with
`./scripts/frost.py run python3 formal/check_pd_payload_equivalence.py`.
Changed PD and ID payload may differ only while the packet is invalid.
Slot 2's fast-taken bit must agree whenever either slot is valid, because
slot 2's cold-return candidate can select the history bit for a slot-1 jump.
Other state remains paired. The same relation applies to the next state
across reset, flush, redirect, advance and independent stalls.

The reference keeps the payload registers from `2c162d85e`. It applies
the later control changes between `cc822d4bc` and `eb3c2a8ef`, including
fetch-fault decode, call replay and cold returns. The check pins the two
resulting source hashes before adapting the ITTAGE width, target sign
extension and comparison groups. The reference also captures the two
control-flow flags and slot-1 backing choice using its own decode. Their
current and next values are paired like the other control registers.
Bubbles have no control-flow class and cannot own the backing prediction.
The check proves that the next state preserves both conditions.
The adapter selects the slot-2 target PC, discards the partner on
either direction change and keeps branch arithmetic sequential. The
slot-2 PC is compared even when the packet is invalid.
Both designs receive the same arbitrary jump prediction enable.
Both decoder configurations are checked. Negative controls require
counterexamples for the original lost push, payload and validity mutations,
and an unqualified output. The history twin also compares PD packets only
while valid.

The `if_prediction_walk_past` `width_prove` task closes 28 assertions,
including `p_width_provider_held_need_word1`, by unbounded depth-2 k-induction
(`smtbmc boolector`) with only the initial-reset assumption.
`p_translation_pc` checks the instruction MMU input and predictor lookup
address against the fetch PC after reset, including held requests. The
predictor contract checks the same invariant in its address proof.
`p_if_f1_short_win_at_line_end` checks the saved width for valid and
collapsed-armed requests. `p_if_f1_resteer_page_cross_exact` checks that the
precomputed page-cross bit matches the actual F1 resteer target for valid
requests, for both a tag-mismatch refetch and a forward step. The recorded
width task calibration measured 9.63/26.39 seconds (proof/cover in the pinned
image). The `fetch_shadow_capture` provider pair tasks measure 11.35/27.92 seconds
(proof/cover), 15.67/54.82 seconds in direct mode, and 6.22/12.23 seconds
uncached (ceiling-rounded to 0.01 seconds). Per-task limits live in
`formal/if_prediction_walk_past.sby`, `formal/fetch_shadow_capture.sby`, and
`tests/test_run_formal.py`, and
[`tests/fixtures/ci_formal_budgets/`](../tests/fixtures/ci_formal_budgets/)
records these measurements and source hashes; the fetch CI selectors include
the width tasks, and every allowance exceeds 2.2 times its parallel-load
duration.

The `predictor_fetch_contract` and `if_prediction_walk_past` harnesses give
IF arbitrary instruction-MMU addresses, valid bits, and faults. They hold
page-table walk request-ready and response-valid low. For translated fetches
that require a completed walk, the IF-to-PD packet checks run only in
simulation. For example, `pa_vm_fetch_test_64g` executes code through an
Sv39 mapping to the final physical DDR page with `p_if_slot2_pc_step_exact`
and `p_pd_slot2_cond_branch_predecode_exact` enabled.

The compact queue also has an unbounded representation check in
`check_fetch_queue_refinement.py`. It relates every stored bit to main's queue,
checks reset, and checks an arbitrary transition for each occupancy and ring
head. The refinement check exercises zero through four parcels on the raw interface;
a selected prepared arrival has one through four. Both require parcel and
metadata headroom. Parcel data and compression sidebands may disagree. This
check also exercises requested drains beyond availability, preserving the
reference's parcel clamp and metadata retirement. The registered queue BMC and
cover tasks use the production protocol instead: each valid arrival has one
through four parcels, shifted arrivals have at most three, and the requested
drain cannot exceed availability. Both prepared and raw modes are registered.
The relation covers occupancies 0 through 16 and metadata occupancies 0 through
8; it does not assign semantics to the reference's unreachable overflow states.

`--native --raw` also lowers the candidate through Yosys's Verilog frontend.
Arrival and next-row index sums are explicitly truncated to their wrap widths
before indexing. This prevents wider index contexts from selecting an undefined
parcel or row. The `arrival_wrap` and `row_wrap` mutations restore those unsafe
inline sums; run them with `--native --raw`. Failed SAT checks retain their
`result.json` and counterexample before returning failure.

`--actual` extracts the real IF queue instance. `--integrated` keeps IF, the queue,
the PC controller, and the two-word BTB controller together, with other child outputs arbitrary.
It proves caller headroom and the registered BTB span property inductively and
compares every IF output and every paired next-state bit. The reset relation
couples only the empty-metadata predicate used by unreset checkpoint payload;
reset establishes the complete queue relation. `check_fetch_shape_range.py`
separately checks the actual BTB span output, F1 capture, and the selected taken
shape's range; an unused taken shape may be zero. The provider replica check is
`check_fetch_provider_equivalence.py`. The IF comparison uses the
current fetch producer and predictor interface on both sides. The reference
takes the registered window availability from `9173f2a99` and the scalar
queue instance and drain from `0ada53f59`. Both sides receive arbitrary
predecode bits. The script checks parcel and metadata port widths before
matching state. The scalar reference decides pairing and history ownership
directly from full parcel records. Its backing hit uses the scalar slot
validity and the address region check. The implementation uses compact
queue controls and qualifies the backing hit for each arrival case.
This comparison does not independently check prediction logic.
The hart reference uses `9173f2a99` with one registered provider selector
per word for all fields, including the full predecode sideband. Both sides
include the hold, reload and bypass logic in `frost_fetch_owner`. The queue reference
remains `2c162d85e`. Reference objects and source hashes are recorded in the
results. The provider check pairs every fatal-control bit and compares
all child-boundary outputs, with only the two selector replicas related to the
original selector. Its inverted-selector mutation must still fail.

`--fast-btb-index-bits` selects the fast BTB size of both sides of the integrated
check: 8 for 256 entries, the default, or 9 for 512. The script sets the index
width parameter on each instance. It then
measures the valid bits, row index and tag widths of both elaborated sides, and
stops before building the miter if either side differs from that size. Tables of
two sizes predict differently by design, so such a comparison could not pass.
The `btb_geometry` mutation builds the current IF with the other size and must be
rejected there.

Before retaining the PC controller in this model, the complete integrated
comparison passed all 273 queries in 12,164 seconds in the pinned image,
including 12,130.87 seconds in its Yosys script. Its original 28,800-second
allowance and memory observation remain in the
[earlier receipt](../tests/fixtures/ci_formal_budgets/sources/recorded-integrated-fetch-refinement.json).
Before the branch pairing change, the comparison with the real PC controller
retained passed all 273 queries, pairing 8,916 state bits with no unmatched state. The complete
invocation measured 13,105 seconds, rounded up for the wrapper's one-second
clock resolution, and peaked at 1,993,240,576 bytes within its 13 GiB container.
The standalone allowance is now 30,000 seconds, above 2.2 times that complete
measurement. The
[current receipt](../tests/fixtures/ci_formal_budgets/sources/recorded-integrated-fetch-pc-refinement.json)
records both the as-run allowance and the increased allowance, source hashes,
and full result.

`check_fetch_pc_controls.py` is retained as a historical, obsolete-interface
fail-closed check (exercised as a fail-closed negative by
`tests/test_fetch_queue_refinement.py`). Historically it compared IF and its PC
controller with the merged reference `0e1469953`, pairing every stored bit and
comparing every output and next-state bit for arbitrary current state, pipeline
controls, instruction windows, and other child outputs. The PC's prediction
qualifiers could omit the served-word comparison because a mismatch selects the
higher F1 resteer arm, while other child input values, request capture, and RAS
updates were still compared, and its `--mutation` check reversed the span
classification in the new qualifier. Run `--external-tage-fold` to select the
production CPU's external TAGE-fold setting; the default checks the IF module's
internal-fold setting. `--fast-btb-index-bits` gives both sides one fast BTB
size, as above. The comparison last passed at `8f9188a5f`, before `067ef4871`
split `fetch_pc_decoupled`'s `i_span_btb_fire` input into separate live and
collapsed spanning requests that the pinned reference does not connect.
`prove()` now checks the pinned connection against the declared input in the
current module header ahead of elaboration and
fails fast with a `RuntimeError` on current checkouts; the active fetch-owner
check is `check_fetch_provider_equivalence.py` against `frost_fetch_owner.sv`.

The PD/ID check is
`check_pd_payload_equivalence.py`, which compares payload whenever its packet is
valid and always compares packet control. `check_fetch_queue_transition.py`
checks a supplied queue snapshot against the current implementation when they
share the same state encoding, over all states and inputs with no protocol
assumptions; it records both source hashes and exact state accounting. These scripts retain their miter,
state accounting, source snapshots, and negative-control counterexamples under
`sim_build/`.

| Target | Checks |
| --- | --- |
| `btb_invalidate_hold` | Unbounded induction over decoupled `if_stage` and `fetch_btb_2w` (at `BTB_INDEX_BITS=2` with arbitrary over-approximating RAM reads) with arbitrary updates and lookups: `i_btb_invalidate` holds `btb_invalidate_active` high for four cycles, clears both even and odd valid-bit banks, and forces all lookups to miss even when updates arrive before or during every cycle of the hold; reset and `btb_invalidate_active`, and nothing else, drive `backing_btb_clear`, the net `if_stage` connects to the backing BTB's reset (`backing_btb` is a black box here, so the `if_stage` bench checks the connection); eligible taken training sampled on the final held edge must set its selected valid bit in the first open cycle. Covers witness dropped updates on all four hold cycles, that installation from empty banks and a post-reset invalidation driving the backing clear |
| `backing_btb` | At 8 entries in two and four ways, with arbitrary lookups, packets, updates, refreshes and resets after an initial reset: each slot's hit, size, return type and target equal a lookup of a mirror of the sets at the slot's own PC, so both lookup images and the update array match every write, image 1 one set ahead; a slot 2 in the word after the last set and every read during reset or the sweep miss; a request in stage B holds its set's current value and one in stage C its current entries; a refresh changes only replacement state; and every cleared set holds each valid tag once. The `prove` and `prove_four_way` tasks prove all 23 assertions (including lookup and update RAM equivalence against the shadow mirror) for all reachable states on the real RAMs with `abc pdr`, alongside `cover` and `cover_four_way` (including `c_prove_stage_b_mirror_hit`). The `size_select` tasks (one step, two and four ways, no reset qualifier) check that slot 2's hit, size, return type and target, formed for each size of slot 1 and selected by the packet's size, equal the single reduction over the ways at slot 2's halfword that they replace, and that each size's return type and target equal that reduction at that size, for every value of the tag, payload and request registers and every packet. A fetch redirect drops both the outstanding read and the held read. |
| `decode_targets` | Depth-2 proof and cover search with no assumptions. Eleven assertions compare `immediate_decoder` with signed field extraction from a free instruction, `branch_target_precompute` with full-width B, J, U and fault-address sums and prediction selection, and `pd_target_high_precompute` with the high bits of PC plus or minus 8 KiB. The adders also accept independent free operands. Nine witnesses exercise negative fields, both directions of address wrap for branches and jumps, high-PC carry and borrow, and matching and mismatching predictions on each faulting halfword. |
| `branch_prediction_resolution` | A one-step combinational comparison checks that two arbitrary predictions of the same issued conditional branch or JALR produce the same ROB update identity, outcome and target. For surviving issues, the tag and full target are checked against the issue packet. The six conditional predicates and unconditional JALR direction are checked against the operation and operands. Each wrong direction or taken target requests recovery. Direct predictions use ID’s comparison against the PC-relative target. Covers reach both direction changes on BLTU with opposite operand sign bits, a wrong target on JALR, distinct unused targets on a correctly predicted BLTU fall-through, and an older issue surviving and the cutoff issue being discarded across ROB wrap with live checkpoints. A trap, return or fence flush suppresses every issue. A checkpointed issue names a checkpoint below `NumCheckpoints`. |
| `backing_btb_twin` | `prove` compares both hits, sizes, return flags, targets, both by-size fields and all five RAM interfaces with the original backing BTB. It checks predictions on hits and misses every cycle. The two copies start with corresponding arbitrary registers. Held data may differ while its valid bit is clear. `bmc` checks five cycles. `cover` reaches aligned and shifted held hits and a redirect that clears a valid held read. |
| `backing_btb_precompare_twin` | `prove` compares `backing_btb` with `PRECOMPARE_WIN_PC=1` against `PRECOMPARE_WIN_PC=0` on all legacy outputs, all five RAM interfaces, shared registers, and all four-halfword window outputs (`o_win_hit`, `o_win_compressed`, `o_win_return`, `o_win_target`) every cycle after the first edge under the IF lookup-alignment contract (`i_lookup_index == i_lookup_pc[IndexBits+1:2]` and `i_win_pc == $past(i_lookup_pc)`). A lookup made during reset or the clear returns zero in all four window outputs. `bmc` checks five cycles. `cover` reaches image-0 and image-1 window hits, last-set image-1 suppression, redirect clearing of `o_win_hit`, and a lookup during the clear that reads a matching return entry. |
| `fetch_parcel_queue` | Standalone formal proof (`bmc` and `bmc_raw` depth 8, `cover` and `cover_raw` depth 10) of the decoupled 16-halfword, 8-window parcel queue (`PARCEL_WIDTH=4`, `META_WIDTH=4`, `PREPARED_DRAIN=1` for the prepared tasks and `0` for the raw tasks, arbitrary legal pushes, requested drains within availability, and flushes after reset; prepared masks are one-hot): tracks an arbitrary watched parcel slot and watched window-metadata slot against the four-bank FF ring and two-bank distributed-RAM metadata ring, proving exact occupancy, its thermometer and low one-hot encodings, local bank occupancies, live head-control projections, and pointer and row-index invariants (`rd_row_q`, `wr_row_q`, `bank_free_q`), `o_avail_ge`, zero-cycle empty and partial bypass, window-metadata bypass and ownership across pushes/pops, and synchronous clearing of pointers, counts, and `o_stop_fetch` on flush or reset. Covers reach zero-cycle empty bypass, partial bypass, two-window metadata retirement, `o_stop_fetch` assertion, and wraparound. |
| `predictor_fetch_contract` | The real decoupled `if_stage` (`fetch_parcel_queue`, `fetch_pc_decoupled`, and `backing_btb`) receives arbitrary instruction windows with their matching memory sidebands and an initial reset. The backing BTB's five RAM reads are independent arbitrary words. `prove_order` checks slot ordering, fault and bubble propagation, the first-slot branch flag and the registered PD restore arm. `prove_addresses` checks both slot PCs, backing outputs and reserved queue space using the separately proved queue-source invariant. For any fixed physical slot it also proves that an occupied native return marked for pairing retains its zero upper half in the next occupied entry, including across ring wrap. The monitor samples the slot on the first edge and verifies that it holds its choice. This arbitrary index affects no core state or assumptions. Only `prove_order` takes the conjunction over all slots as a premise. `prove_buffer_source` establishes the pointer, occupancy, free-bank, and head-control invariants (`p_queue_source_on_use`). `prove_queue_sideband` independently establishes stored predecode sidebands (`p_queue_sideband`) with only initial reset assumed. The order and slot-source checks assume these two queue lemmas, retaining every original packet assertion. `prove_slot1_sources` uses those invariants to check the first slot's expansion and source-register fields across empty bypass and queued reads. `prove_slot2_sources` checks the second slot's decoded fields. `prove_targets` checks native and compressed target sums and selectors, with the second slot's native candidate checked when selected. It also checks the full ITTAGE targets at capture, after bank selection and at both slot outputs. `bmc` checks the packet conditions for six cycles. `cover` reaches a live pair, a PD restore, a queued compressed instruction, and a zero-cycle bypassed compressed instruction. `cover_backing` steers a translated two-wide loop at virtual PC `0xffff_fff8` near the 32-bit physical region boundary, maps memories with `-keepdc`, and reaches both `c_backing_hit` and `c_backing_hit_near_region_boundary` after the full 512-set reset sweep (per-task limits live in `formal/predictor_fetch_contract.sby`). |
| `pd_history_twin` | `prove` compares both decode packets with invalid bubble payload masked by each packet's `inject_nop` bit in `pd_history_twin_side.sv`, redirect values, return-stack changes, backing refreshes, full histories, four direction index folds, both training outputs and FTQ activity against John Goodacre's original backing BTB and TAGE/ITTAGE PD and history stages together. Both history stages use IF's sequential bank index. The reference annuls a partner on a direction change and gives a surviving taken partner the older packet's registered target PC. The frozen design uses a 39-bit address width to carry full indirect targets. The harness fills its extra backing target bits from the first slot PC and sign-extends an indirect redirect from bit 38. For a redirected fast-taken JALR writing x1 or x5, the comparison requires the push omitted by the original PD and computes its link from the reference slot's PC and instruction length. All other push and link values must match the original outputs. On the original interface, the freely chosen early outcome updates both path and direction. The candidate receives that outcome on both pins, and the comparison includes its saved direction bit. The recovery proof separately checks independent path and direction inputs. The original stages predate both the history-only FTQ entries that JALs take for their early recovery and the 2-deep slot-2 training hold FIFO and use the original `(12, 24, 64, 128)` TAGE history lengths, so the candidate runs with `JAL_ENTRIES` and `DUAL_HOLD` cleared and `HIST1..HIST4` set to `(12, 24, 64, 128)`; `tage_history_recovery` checks the stage with them enabled and with the default `(6, 18, 54, 128)` history lengths. The two slots' native and compressed target fields are free, including their low sums and high selectors. The three separate first-slot source-field equalities are also omitted. After the initial reset, the comparison assumes the same fifteen packet assertions and registered PD restore assertion that IF proves in `predictor_fetch_contract.sv`. Both designs start with corresponding arbitrary register contents. Each FTQ read port has independent arbitrary data shared across the two designs. Both histories receive the same arbitrary two-bit IF base direction independently of the steered packet. CI checks all 67 comparisons by three-step induction. The local `bmc` uses the same model for the twelve-cycle reset traces in the predictor mutation tests. `cover` reaches a redirect, replay of a fast-taken call in each slot, both kinds of training and an FTQ write. |
| `pd_history_twin`, `*_slot2_bimodal` tasks | Three-step induction checks the same 67 comparisons with the candidate's `SLOT2_BIMODAL` set. It excludes a live slot-2 branch that its bimodal bit alone predicts taken, which the original never redirects, and requires equal outputs for every other packet. `cover_slot2_bimodal` also reaches the same branch with a tag hit, so the exclusion does not hide it. Both sides receive the same independently supplied IF base direction, including the slot-2 fallback when enabled. |
| `tage_predictor_twin` | `prove` compares both direction banks, every provider and alternate field, the held lookup and all 16 RAM copies with the frozen direction predictor. The live predictor runs with `HALFWORD_KEY` cleared, `HIST1..HIST4` set to `(12, 24, 64, 128)`, `ALLOC_MAX=1`, `UPDATE_ALT_ON_WEAK=0`, `USE_ALT_ON_NA=0`, and `LOOP_PRED_EN=0`, because the frozen one has one entry per word, hashes `(12, 24, 64, 128)` bits of direction history, allocates at most one table, does not update the alternate counter on a weak provider, and does not include `use_alt_on_na` or the post-flop loop predictor; it takes its index fold from the full input history using the same `(12, 24, 64, 128)` lengths. Each RAM copy has its own arbitrary read data, shared between designs. `bmc` checks five cycles. `cover` reaches a changed row for an owned provider and a misprediction that installs a valid entry in an empty row of the first table. Both writes must update both copies after startup. |
| `tage_predictor_twin`, `*_halfword_key` tasks | The comparison of the row above with the live predictor's `HALFWORD_KEY` set (still with `HIST1..HIST4=(12, 24, 64, 128)`, `ALLOC_MAX=1`, `UPDATE_ALT_ON_WEAK=0`, `USE_ALT_ON_NA=0`, and `LOOP_PRED_EN=0`). Its word results, held lookup and RAM pins match the frozen predictor. Its two upper-halfword results match the frozen predictor's registered entries compared with the word's tags with bit 0 inverted: every table's hit, the direction of the longest match, and the presence and direction of the next shorter one. `cover_halfword_key` also reaches a word whose halfwords hit with opposite directions, and an upper halfword that alone has an alternate, which disagrees with its provider. |
| `ittage_predictor_twin` | `prove` compares both indirect banks, hit and target outputs and all 12 RAM copies with the frozen indirect predictor, both storing bits 38 through 1, under the same initial register contents and arbitrary fetch and training inputs. The live predictor runs with `IttageReplaceClearsUseful` cleared, because the frozen one keeps a replaced entry's usefulness. `bmc` checks five cycles. `cover` reaches a changed row for an owned provider and a misprediction that installs a valid entry in an empty row of the first table. Both writes must update both copies after startup. |
| `ittage_training` | `prove` checks the captured indirect lookup across stalls, idle write suppression, saved training bank and indices, back-to-back write forwarding, at most one allocation and only on a misprediction, the owned provider's next confidence, usefulness and full Sv39 target, and provider write-back. Every RAM copy starts arbitrary. `cover` reaches allocation, an unowned provider write and the replacement of a useful entry's target in each of the three tables. Both clear `IttageReplaceClearsUseful`, so the replacement keeps usefulness. `prove_clears_useful` and `cover_clears_useful` repeat them with it set, as in the core, where the replacement clears usefulness; `cover_clears_useful` also reaches the next training taking over that entry. |
| `tage_history_owners` | Induction checks that at most one slot owns a fetch target queue (FTQ) entry at predecode and at allocation. A write of the FTQ index by ROB tag cannot coincide with an early read or either registered retirement of that tag, including non-branch retirement. The harness checks the four simulation predicates on `tage_history` signals and verifies the selected slot and write tag. Arbitrary instruction parcels feed the decompressor and `pd_stage` with IF pairing, bubble and fault rules, including a conditional branch followed by its sequential non-control instruction. Independently, scalar decoded candidates feed `dispatch`. Each edge samples an arbitrary 32-entry circular ROB window. Allocation uses pre-edge free space, retirement takes up to two oldest entries and resolution selects a live entry outside that retiring prefix. Their strobes and tags arrive together one cycle later. The six-frame `cover` shares the proof model and reaches both owner slots, both retirement lanes, simultaneous early and dual retirement reads across allocation wrap and a conditional branch paired with its fall-through at predecode and at allocation. This interface proof leaves ordering between packets and the contents of saved histories to other checks. |
| `tage_history_recovery` | `prove` checks both full-width lookup histories against an independent retirement fold over both slots, including full restores, early taken and not-taken restores from the FTQ read, PD redirects, accepted slot directions, and the pre-branch history saved at FTQ write. `cover` reaches each restore arm, both early outcomes, a taken redirect with a clear direction-history bit, dual retirement and a slot-2 direction push. JALs take FTQ entries here (`JAL_ENTRIES`, from `riscv_pkg::EarlyJalRecovery`) under the same free inputs. All four folded table indices match independent folds of the full direction history at retirement, early capture, speculative update and lookup. The recovery tag and the retirement bus are inputs to this module.  It also checks commit arbitration, the two-deep oldest-first slot-2 hold FIFO (`DUAL_HOLD`, 27 assertions / 15 covers in `tage_history_recovery` and 32 assertions / 17 covers in `pd_history_reach`), and both held slots' FTQ addresses and training payloads across redirects, same-cycle shift-on-drain, tail replacement, and per-slot FTQ reuse invalidation/compaction. |
| `tage_copy_convergence` | `tage_predictor` with arbitrary inputs and arbitrary table contents, for one freely chosen bank and index in all four tables. `prove` (unbounded, 2-induction) starts the entry's lookup and training copies equal and proves that they stay equal, that every write of the reference enable (an owned provider, a weak-provider alternate update, an allocation or a usefulness decrement) is made, that every training writes its provider's entry (which the reference enable does not guarantee), that from the second cycle each copy's next value and the training read that the next training registers take equal their values under the reference enable (where only the provider write-back writes the entry, it writes the value both copies hold), and that the default `USE_ALT_ON_NA=1` and `LOOP_PRED_EN=1` selectors match their exact post-flop override conditions across both banks and halfwords, saturating signed `[-8, +7]` counter update, and reconstructed `raw_prov_taken` usefulness training. The proof keeps eighteen full-size SMT memory arrays (sixteen TAGE table copies plus two loop-predictor bank arrays) with independent arbitrary initial contents. A predictor whose copies are equal therefore behaves as it would without the write-back. `bmc_unequal` (three steps) starts the copies unequal and checks that the first write to the entry, which can come in the second step from any table contents and training registers, leaves them equal; `prove`'s invariant keeps them equal after that. `cover` reaches a write-back with equal copies, a `use_alt_on_na` override, a counter increment, a decrement suppressing override, an overridden weak provider incrementing usefulness against its reconstructed counter direction, a `loop_predictor` override, and a loop-overridden single-table TAGE provider decrementing usefulness against its owned training-copy counter (`p_loop_raw_prov_owned_independent` proves owned-counter reconstruction holds unconditionally under `LOOP_PRED_EN=1`, independent of loop RAM contents); `cover_unequal` reaches a write-back at an entry whose copies differ |
| `loop_predictor` | Local standalone target (`tasks=()`, `local_tasks` in `FORMAL_TARGETS`; run with `./scripts/frost.py formal --target loop_predictor`). `prove` and `prove_halfword_key` (unbounded 2-induction with unconstrained initial RAMs) and `bmc` / `bmc_halfword_key` (8-step BMC from zero-initialized RAMs) check exact next-state training across the two-stage read/write pipeline and write-through bypass, exact post-flop override selection across both banks and halfwords, `HALFWORD_KEY=0` upper/lower equivalence, and `i_lookup_capture_q=0` hold invariance. `cover` and `cover_halfword_key` (depth 4 with unconstrained initial RAMs) reach fixed-trip learning, exit and safe-body overrides, exceeded-trip reset, false-exit and lagged-exit self-healing, iter-0 direction flip, 2-way age eviction, confidence saturation, capture-low hold, and opposite-direction halfwords in the same set. |
| `fetch_ghr_dir_override` | Local target with four GHR rows per bank (`BTB_INDEX_BITS=2`, `BIM_BITS=4`) and no assumptions. Two-step induction with arbitrary initial RAM checks folds, both lookup rows against the bank PC index and history fold, the registered training bank, halfword, row and tag against the previous PC and saved folds, the captured outcome and allocation flag against the previous request, training valid gated by reset, invalidation and scrub, scrub zero writes, hit and jump protection, strong-only overrides and target, tier and word-1 rules. It checks the PC-only winner against raw counter priority and compares its eligibility, position and size across two GHR states for equal fast-BTB reads. Reset-start `bmc` checks ten steps with a 1,200-second limit, including scrub exclusion and a shadow of lookup and bypassed training that samples valid, outcome and allocation directly from the request. The 12-step `cover` reaches scrub completion, both override directions, a weak match, bypassed promotion, a taken jump hit with a matching strong not-taken entry and invalidation after scrub. |
| `imem_predecode_twin` | Compares the actual metadata-disabled fetch data and registered bank select against the frozen original live cone. Both forms use the production RAM wrapper with four rows per parity and no preload. Both modeled port clocks share a rising edge, and every register's inputs and outputs are checked with arbitrary paired state, addresses, writes, resets and enables. The gate form also assembles the word pair with primitive muxes using the parity-ordered words. The script checks both forms for initial values before and after flattening, opens undefined values separately and proves every comparison point. The task has a 60-second budget. Physical clock offsets, preload and same-address hardware collisions are outside the model |
| `pd_backing_redirect` | `pd_stage` with arbitrary packets, tagged-predictor hits, backing BTB results and pipeline control after an initial reset. A conditional-branch direction redirect or backing jump redirect fires only for its slot's registered branch, JAL or JALR (of the entry's size for a backing hit), with bubble and fetch fault clear and any fast-taken restriction satisfied; a slot-2 redirect has a valid slot 2; a push or pop comes only with the redirect of a call or return, and a refresh names the redirecting slot's PC. The qualified redirect, its direction, its slot-2 flag and its full-width target (selected into the shared target registers) equal PD's reference models, and a backing redirect whose entry type matches its instruction takes the decoded-rule target. Simulation waits for known operands. For each live, non-faulting slot the proof assumes IF supplies the split source fields of the effective instruction. PD checks the reconstructed slot-2 source registers against bits 19 through 15 and 24 through 20 after reset. Assumes that IF's RV64C expansions and both slots' predecoded target candidates match the packet's instructions, that a slot-2 backing hit lies in slot 1's target-address region (4 GiB at the default width), as `backing_btb` checks, that slot 2's backing return type and target for the packet's `sel_compressed` are IF's slot-2 backing outputs, as `if_slot2_precompute` checks, that slot 2's IF input PC equals slot 1's PC plus its raw-parcel size, and that a paired control has a non-control successor. A direction change discards either partner. A matching taken branch, JAL x0 or return keeps the full target PC. Covers reach both paths and both jump types. `if_slot2_precompute` proves the PC step using IF's `sel_compressed`; simulation assertion `p_if_slot1_size_matches_raw_parcel` checks that size against the raw parcel, and `p_pd_slot2_pc_matches_raw_slot1_step` checks the resulting PC step at PD. Simulation assertion `p_if_single_control` checks the single-control pairing contract and branch history selection on IF's final output, including stall replay. The walk-past harness also checks both contracts with each provider's predecode and parity replicas derived from its instruction words. A redirect from a halfword-aligned packet PC is halfword-aligned when the return stack is empty or has an aligned top. Only one slot contributes qualified redirect sources. A backing hit and an indirect hit may coincide for the same JALR. An indirect selection belongs to a taken JALR. A taken direction redirect selects the branch PC plus its decoded B-immediate. Both slots have covers for indirect and direction redirects. Each live indirect redirect selects its own captured target even when the backing entry also hits. A reserved compressed jump preserves its illegal-instruction trap, suppresses the younger slot and contributes no predictor history. The proof covers a paired younger JALR with an indirect-table hit and a live slot-2 indirect redirect across an address-region boundary. Both slots' registered indirect candidates and the shared target select match the compare-before-register equations across reset, flush and stall. Each slot's final history bit matches its branch direction or the selected jump target's bit 2 for all fast predictions. The `prove_indirect` task uses induction over the same packet assumptions, with `COLD_RETURN` set, to prove nine assertions without a cycle bound. An ITTAGE redirect in either slot must push exactly when the destination is x1 or x5 and must never pop. The other assertions cover both slots’ indirect eligibility and full-width target payloads, the older and younger illegal-slot redirect vetoes, and the older trap’s history veto. The `bmc_cold_return` and `cover_cold_return` tasks repeat the checks with `COLD_RETURN` set and add five assertions about a cold return: it comes from its own live return without a fast prediction, no backing entry hits in its slot, jump predictions were enabled and the stack held an entry when its packet was captured, it pops the stack and goes to the packet's stack top, and it refreshes no entry. `prove_cold_return` proves these five by induction. Their covers reach a cold return in each slot, both sizes, a coroutine swap and one held by a stall. They also reach live returns that send no redirect: beside a backing entry of the other size, with jump predictions disabled, and after a flush during a stall |
| `pd_redirect_next_equiv` | The standalone helper's redirect fields, including the selection between the two captured candidates (both formats' low sums and high selects, the format bit, the PC low bits and slot-2 carry, the fall-through select and the PC high bits) equal the expressions they replace, for any decode terms, packet PC, IF candidates, backing BTB result and stack state, all free (one step; the module is combinational). The slot-1 backing owner has no combinational path to either wide address candidate. In the replaced form the slot selects come first, slot 1's size is the addend of slot 2's PC sum, and the backing target reads slot 2's return type and target as IF's slot-2 outputs, which are the per-size entries at the packet's `sel_compressed` (`if_slot2_precompute`) |
| `pd_id_slot2_redirect` | `pd_stage` and `id_stage` composed with arbitrary two-slot packets, tagged-predictor hits, backing BTB hits, indirect-target hits and targets, stalls and flushes after an initial reset. Whenever PD fires a slot-2 redirect (tagged branch taken override, tagged branch not-taken veto, backing BTB jump redirect, or indirect JALR redirect) and the bundle advances into ID, ID's registered slot-2 `btb_predicted_taken` equals PD's redirect direction, a taken redirect's registered `btb_predicted_target` equals PD's redirect target, a not-taken veto preserves slot 2's incoming BTB target, and slot 1's registered prediction metadata is unchanged. A redirect requires a live, fault-free slot. A not-taken redirect targets that slot's fall-through. A slot-2 indirect-only hit targets its captured address. Covers include an indirect redirect, a killed JALR behind a slot-1 veto, and a veto held across a stall. The proof uses PD's assumptions above. The `pd_id_slot2_vector_*` tasks repeat both with the vector floating-point decode (`VECTOR=1`), and the `pd_id_slot2_bimodal_*` tasks with `SLOT2_BIMODAL=1`. Those add three assertions: slot 2's registered taken flag is the tagged direction when a tag hit and the bimodal bit otherwise, only a tagged not-taken direction sets the not-taken flag, and a live slot-2 branch with the taken flag, no taken fast prediction and no slot-1 request redirects to its own target. Covers reach a redirect without a tag hit, and a tagged not-taken branch whose bimodal bit is set. The `pd_id_cold_return_*` tasks repeat both with `COLD_RETURN` set. A cold return pops the stack, and ID dispatches its slot predicted taken to the packet's stack top. Covers reach one in each slot |
| `if_slot2_precompute` | `if_stage`'s decoupled drain slot-2 precompute cone (parallel `+2` and `+4` alignment, RV64C expansion, split-target candidates, and TAGE/ITTAGE window-metadata selection) across empty bypass, partial bypass, queued parcels, cross-window slot-2 metadata (`s2_uses_meta1`), stalls, and fetch faults after an initial reset. Precomputed `is_cond_branch`, native and compressed split-target candidates, and `tage_valid`/`tage_taken` equal direct functions of the final post-mux slot-2 packet. The `if_slot2_halfword_*` tasks set `TAGE_HALFWORD_KEY`, and the others clear it. `if_slot2_halfword_bmc` checks both slots' TAGE coverage, the whole lookup with the tags of the halfword the instruction starts in, and `tage_valid`/`tage_taken`: an uncovered word clears `tage_valid`, while `tage_taken` keeps the raw selected direction. No other assertion depends on the parameter. `if_slot2_halfword_cover` also reaches a compressed pair in one word with opposite predictions, slot 2 in either halfword after a 4-byte slot 1, an upper start that misses while its word's lower halfword matches, a pair in two windows, and an uncovered start whose tables match. Slot 2's bimodal bit is zero, or with `SLOT2_BIMODAL=1` the bit of its own first halfword. `if_slot2_bimodal_bmc` checks only that packet assertion with the parameter set. The parameter also affects `o_tage_base_taken[1]`, which the fetch simulation checks separately. Slot 2's per-size backing return type and target selected by `sel_compressed` equal IF's slot-2 backing outputs without a reset qualifier, and both indirect lookup payloads match their parcel's window word. For arbitrary head controls and available lengths, both validity bits and the one-hot drain count match the scalar pairing rules. At most one slot carries control flow. The shared lookup history follows a slot-1 branch even with a sequential partner in a different window. Covers reach this case with distinct histories, stalled packets, and ITTAGE hits. |
| `debug_fetch_barrier` | GO follows a sampled invalidation, preserves the captured target, and cannot replay after acknowledgement. Withdrawal cancels GO, reset clears pending work, and a held request reaches GO. Assumes an initial reset and acknowledgements only for presented GO requests. A cover withdraws a request after invalidation, then acknowledges a different address. This is an interface stress case. |
| `fetch_owner_hold` | `frost_fetch_owner` with free live selections, split hints, provider replies, fatal stops, redirects and launch requests after an initial reset. An abstract fetch stage owes at most one window, launches only on the live-owner valid and retires on either valid. Instruction validity keeps the live-owner form. The registered-owner bypass fires exactly when a single owner has a usable reply under a live mismatch, even before the consumer checks for an owed window. An owed window launched under a single owner holds all three owner copies and suppresses the split reload pulse, and its owner's reply always retires it. With the owner replying within three cycles, the window retires within three cycles (a bounded non-deadlock check). At all other times the owners follow the live selection one cycle late. That includes an owed window launched under a split owner, even after its owner has become single: it never holds an owner copy, and a reply for a live selection that has been steady for two cycles retires it. Assumes the hint equals the XOR of the two word owners when the translation is valid (`frost_hart` `p_split_hint_exact`). Depth-12 `bmc` and `cover`, and an unbounded `prove`; covers reach a late reply after an owner change, a reply after a wait, a split owner held by the live check, a split reload after a bypass retirement, and retirement at the full bounded wait. For a window launched under a split owner they reach a single owner's reply after a wait, and a retirement after the owner has moved from one single provider to the other |
| `fetch_owner_lead` | Unbounded induction on `frost_hart` (`prove` with two direct ports and `prove_pair_uncached` with two strict uncached slots) keeping the real IMMU, both fetch providers, `frost_fetch_owner`, and `if_stage` while leaving predictors, parcel queue, PD, lookup results, direct-row storage, and back-end outputs free. Under initial reset, coherent reset leaves, and six core-level assumptions (split hint matches word-tier XOR, TLB context invalidation ends with a PC redirect, privilege and translation mode change only on a PC redirect, every redirect reaches the PC, debug fetch invalidation occurs only with untranslated fetch or on/right after a PC redirect, and tile fatal stop is sticky until reset), proves that every non-faulting F1 or collapsed IF accept takes word 0 from a provider that leads its held request (`owns_line0`), closing the single-owner split-request case of `fetch_sideband_delivery`. Covers reach F1 accept, collapsed accept, and F1 accept of a window launched under a split owner |
| `debug_go_pipeline` | The Debug Module presents a single registered GO source and holds its target until acknowledgement or cancellation. The sequencer leaves GO on acknowledgement. Module reset, deactivation, `ndmreset`, core reset and fatal stop withdraw GO. A pending resume that sees the hart outside Debug Mode completes in any state and withdraws its GO, which can read 1 for at most one clock outside Debug Mode. `ndmreset` also ends a waiting command or a resume, however much later the core reset follows. An interrupted resume stays unacknowledged. Module reset and deactivation clear `resumeack`. The covers reach reset of an acknowledged resume and deactivation when a resume would otherwise finish. A `resumereq` without `haltreq` leaves `resumeack` clear, including when an earlier resume completes on the same edge, with or without `ndmreset`. Otherwise a resume that completes while the hart is available is acknowledged, and nothing else sets `resumeack`. Inactive outputs stay quiet and the first halt waits for slice publication. When the registered reset request falls with a halt pending, the halt output must be high. A sampled core reset can also start the hold. The covers show release with clear reset readback and capture of a core reset without a reset request from the debugger. The proof assumes an initial reset and acknowledgements only for presented GO. It checks the sequencers and GO stage at the hart and slice-writer interfaces |
| `debug_module_rvy` | The Debug Module built with `FROST_RVY=1`: the capability tag it offers the hart through `ddata` is never set on a value failing the integrity check, on a value that is not a capability subset of the debug root, or while the `a0` transfer carries no tag (a 32-, 64- or 128-bit Access Register transfer), and a 32- or 64-bit transfer offers zero metadata. The settled tag matches the root subset check. The a1 word and flag follow cmd_write_ack at acceptance. A data write suppresses the offered tag for one cycle. Absent reset or a competing idle DMI write, a flagged pulse preserves data0–3 and data10. A hart write pulse or idle edge restores the full view unless a new command is accepted. The reference computes expected acceptance and the a1 schedule from DMI inputs, state and command bits. On a non-acknowledgement hart write, the scalar view preserves data2–3 and the untagged view preserves data10, except during reset, deactivation or a simultaneous idle DMI write. Depth-2 induction checks 13 assertions without assumptions. Five depth-3 covers start from arbitrary state. Covers reach an offered tag, a refused tag, flagged and unflagged pulses that restore the full view, and acceptance of a size-4 write with an acknowledgement through program-buffer autoexec. The proof covers what the module presents, not the hart's use of it |
| `early_backend_hold` | After the first edge, the combined backend hold equals the early-recovery hold OR independently sampled fatal stop, and every station hold copy equals the combined hold. Reset, flush and overlapping fatal and recovery requests are covered. For a coherent not-taken launch, the active recovery is not taken and its target equals the launching issue’s PC plus two or four, independently sampled from its PC and length. Covers reach a taken recovery and both fall-through lengths. All three properties use unbounded induction from arbitrary initial state with no assumptions. |
| `early_redirect_completion` | Standalone controller contract for the issue recovery and flush controllers (with externally supplied `i_checkpoint_younger_than_flush` and `i_checkpoint_unresolved` masks and unconstrained issue, update, commit, reset, and staged-JAL packets; without the CPU issue hold, ROB, RAT, age generator, or FTQ): issues a frontend flush for an accepted early redirect, blocks any overlapping early launch during the two recovery cycles, directs scalar checkpoint release to the recovering JAL checkpoint on ordinary completion, and registers the supplied younger-checkpoint flush-free mask on the qualified backend flush. At the next edge the backend flush carries the same ROB tag or an older full flush supersedes it. Covers reach ordinary branch, JALR, and early JAL completion, a cold JAL whose older unresolved checkpoint retains the same owner without release on either port from launch through the backend flush, controller-level D+2 issue suppression followed by a supplied commit recovery or D+4 early recovery with the same live older owner at issue and update and through commit fallback, an older head commit, trap, xRET, native fence, and translation recovery. |
| `wfi_commit_guard` | When the interrupt resume PC selects its WFI arm, the generating head was a legal, non-discarded WFI and the saved PC is its successor (PC+4). The generating head also passed the ROB slot-one retirement gate unless a drain, early-recovery, early-flush, coherent-retire or fatal-stop hold intentionally preserved the waiting WFI. An interrupt hold after a WFI retirement preserves its successor PC. A WFI behind a retiring store can still seed during the drain. Covers reach both cases. A pending take holds back new atomics. The guard checks admitted heads and coherent ownership independently. The resume proof checks the store-side shield across a clear or commit-releasing boundary with no parked read pending. An admitted atomic without a prior commit keeps `device_read_shield_q` and stays unheld while an interrupt drains or arms. The armed tasks below also check parked reads, inherited shields and bounded progress. Covers reach the drain-wait-to-armed gap with an uncached precise store pending (`c_wfi_precise_gap`) and an admitted atomic acquiring the store-side device shield without a parked device read under an interrupt (`c_wfi_admitted_store_shield_under_irq`). The resume proof runs at depth 6 and replaces the blanket idle-other-causes assumption with surrounding CSR serialization, trap/xRET head ownership and WFI completion contracts. It retains the real hold registers and leaves commit recovery and full flush free. Covers reach a selected WFI arm, a WFI preserved by the drain, early-recovery and early-flush holds with slot one unready (the coherent-retire and fatal-stop holds have no dedicated cover), CSR commits, illegal WFI, step hold, and a WFI head during recovery/full flush. The retirement proof tracks a reference window from accepted redirects and flush requests, including the early redirect cycle before the backend flush. A valid WFI at the head cannot retire while that window is closed; its covers reach an otherwise ready WFI during an early redirect, commit recovery, early backend flush and full flush. A blocked wait retains a sampled wake until retirement is permitted or a full flush discards it. A cover reaches retirement on that saved wake after an early backend flush. |
| `rob_wfi_head_ready` | Either allocation slot completes a WFI in the ROB. A valid nonexceptional WFI head is stored-ready under the ROB's held-result contract and disjoint WFI and control-flow classes. One cover reaches a waiting slot-one WFI. Another tracks its tag to retirement on an interrupt in the serializer wait state. Two more reach WFI heads during recovery from a mispredicted JAL. One allocates the fall-through WFI alone as the older JAL retires. The other stresses the ROB with a synthetic JAL/WFI pair. Native WFI cannot start the second fetch slot, and dispatch also vetoes that pair. These are ROB input traces. |
| `fetch_sideband_store` | Induction checks all eight words of an arbitrary row in the 64-row cached and 256-row Normal fetch arrays. The Normal tasks also check receipt, cancellation, faults and both half writes against accepted requests. Both cover tasks reach a fill, a hit and a two-word read across a line boundary. |
| `fetch_sideband_delivery` | Induction through both providers and the hart mux to [IF acceptance](#fetch-sideband-delivery). The low port uses either direct storage or two strict uncached slots. Covers include short, split and faulted replies. |
| `fetch_parcel_delivery` | Six-frame BMC and twelve-frame cover on the same CPU model. Check the accepted window, queue controls and both registered PD packets. Exercise direct, queued and mixed delivery, faults, stalls, legal slot-2 jumps and paired branch, jump and return targets. |
| `fetch_error_ownership` | Both provider modes keep demanded faults through stalls, unresolved reloads and same-address response redirects. A resolved reload drops errors outside its candidate lines, and invalidation clears both records. Covers for each parity reach a matching translation after a gap with the error still present. The reference checks full physical identities. It assumes reset, the line-port response protocol and the IMMU's word-1 address contract (`immu.sv` `p_word1_same_page`). Legacy mode has 13 enabled assertions and eight covers. Its retained-cell census also counts five disabled direct-mode checks, for 18 assertion cells. Direct mode has 24 enabled assertions and 17 covers, including an independent full fault-record oracle, xRET hint preservation across intervening non-xRET retargets and spending on xRET retargets, borrowed-engine failures, five `borrow_demand` / xRET-hint covers (borrow activation, owned error responses per borrowed engine, hint spent on an xRET redirect after an intervening retarget, and `borrow_demand` after an intervening retarget), and live faults surviving unrelated responses of the same physical parity. Its census also counts eight disabled legacy checks, for 32 assertion cells. Sampled tags use explicit full-line widths, and checked ownership of the held physical window makes retention inductive. Another assertion finds the held word-1 line among the two fill candidates, where the window lookup reads it. Each proof and cover task has a 600-second allowance and runs in the parallel `test-formal` matrix. |
| `fetch_shadow_capture` | The pair tasks check that every outstanding line fill belongs to its provider, including speculative requests. The DDR fetch buffer's eviction shadows hold the same pending tags and payloads as a capture on the slot-write enable, and a per-word slot install writes what a whole-slot install would. Default, one-entry, and no victim store. Grouped direct-cache writes match whole-line captures, including invalid entries after their first write and coincident clears or errors; `prove_direct` runs at depth 7, and both shadow and direct capture references track fills outstanding at invalidation independently of `fill_discard_q`. In the four-entry direct configuration, hit comparisons match complete stored tags under the asserted valid-entry index invariant, and bank-0 wrap indexing matches independent line reads under the IMMU same-line word-pair contract (`immu.sv` `p_word1_same_page`) and an inductive held-pair invariant. Both held lines are also checked to be fill candidates, which is where the window lookup reads them. Pair tasks check cached, direct and strict uncached 8-byte providers with response errors enabled. They leave translation validity, faults, PC movement, retarget and invalidate free; each published window must retain the owed virtual and physical pair, resolved validity and translation faults, with only current-request bus errors and real data entries supplying its fault and byte availability. Invalidation expires the saved translation, and a retargeted held window cannot publish even at the same VA. Covers reach unresolved accepted steering, replacement of a ready physical window at the same VA, an invalidated page fault followed by a clean translation, bus-error retries before and after fault publication, and subsequent clean publication. The required-width bit is captured and selected with the same virtual/physical pair. Short line-end windows may omit word 1 only when that bit is clear. The published word-1 certificate matches resident payload or an owned fault; a complete request cannot publish clean word 0 without that certificate. Covers include complete boundary replies, word-1 faults, partial replies and same-VA width changes. The pair tasks assume the IMMU preserves page offsets even while invalid and gives both words the same page outside a page crossing, as checked by `immu_page_offset`; a held-pair invariant keeps full windows within one fetch line. All tasks assume an initial reset and fill responses that match outstanding requests |
| `if_direction_payload` | Depth-8 BMC and unbounded PDR retain the non-NOP direction equivalence check through both `stall_capture_reg` instances. Independent expected data checks the raw captures and replay even when both copies could fail together. A flush is required on the first cycle. Depth-8 covers require release and immediate recapture with different data, a flush during a hold and a flush on stall entry. |
| `if_fault_ras_veto` | Fetch-faulted packets leaving decoupled `if_stage` in either slot never carry `btb_predicted_taken`, a word-0 fetch fault at F0 vetoes spanning-branch steering and F0 RAS pushes/pops (including their registered `_q` copies on the next edge), and a spanning second-word fault clears pending speculative F0 RAS ops and triggers the registered RAS restore (`ras_restore_q`). `p_fault_packet_clears_slot2_taken` asserts directly on raw `s2_fault` as well as `o_from_if_to_pd_2.fetch_fault`. Covers reach the F0 spanning-fault veto, spanning-tail fault restore, slot-1 `fetch_fault_hi` taken suppression, slot-2 fault deferral, and slot-2 fault veto of a raw BTB taken prediction (`cover_slot2_fault_vetoes_raw_btb`). `prove_slot2_veto_redundant` proves by unbounded induction on intact `if_stage` (abstracting predictor arrays and `immu`) that `o_from_if_to_pd_2.fetch_fault` is always low, a valid slot 2 never carries a slot-1 or slot-2 fault, and a slot-1 fault always suppresses slot 2. |
| `if_prediction_walk_past` | Bounded (`bmc` and `bmc_drain` depth 12, `continuity` depth 8, `cover` depth 10) on the integrated decoupled `if_stage` (`fetch_parcel_queue` and `fetch_pc_decoupled`) with arbitrary instruction windows, canonical predecode sidebands, unconstrained predictor stubs, and pipeline controls after an initial reset: in `bmc`, an interior-halfword, size-mismatch, non-control, or faulting fast-BTB hit triggers `f1_false_btb`, cancels `btb_predicted_taken`, blocks F0 launch, and selects F1 resteer (`arm 5`) or cancels a pending spanning target; slot 2 never emits behind a bubble or fault, uses the first target parcel behind a taken prediction, and supplies the sequential PC for PD arithmetic. `bmc_drain` checks exact queue availability for both slots, including certified expansion of short predicted windows. The word-1 certificate is unconstrained so both widths are explored. `width_prove` connects `o_fetch_need_word1`, `o_fetch_cached_retarget`, and `o_tage_hist_push` with zero new assumptions and checks the early F0 steering and valid request width against the tag-qualified controls, suppression of live PC arms on a translation miss, cross-tier consumption of word 0 alone with prediction disabled, complete-boundary word-1 certification, uncertified boundary rejection, short-window word-1 exclusion, complete-window fault veto, prediction/RAS recovery ownership, consumed-width recovery address and precomputed `f1_resteer_even_dir_idx`, F1 short-window line-end geometry and resteer page-cross exactness, pending request retention, sampled and held branch-kind/strength metadata for complete and spanning requests, same-cycle `o_fetch_need_word1` for every captured complete boundary request, and a single-provider harness model of `fetch_provider`'s request logic (`ask_load` / `retarget_now`, omitting `provider_handoff`) with unbounded depth-2 k-induction (`smtbmc boolector`). `width_cover` (depth 12) reaches native and compressed word-1 predictions, word-1 fault recovery, a partial reply, expansion during a pipeline stall, uncertified complete-boundary F1 resteer and collapsed rejection, short and complete boundary resteer direction indices, a collapsed-boundary cached retarget reloading the harness's modeled held-width register (`f_prov_need_word1_q`, not `fetch_provider`'s real register), and a held complete boundary request in that model. Both width tasks and `protect_cover` leave PD `ras_push`, `ras_pop`, and `ras_link` unconstrained; `protect_cover` (depth 12) reaches six covers verifying broadened cached interior weak-return entry protection on both live F0 and early spanning/collapsed paths, bare-mode cross-tier uncached-to-cached PD pure-call protection with `o_fetch_need_word1`, and three single-qualifier contrast cases showing bare cached-to-cached, translated uncached-to-cached, and bare uncached-to-uncached PD pure calls realign (`pc_realign_allowed`). `prove_queue_source` independently proves the queue representation for this same arbitrary-input harness, with only the original initial-reset assumption. The two bounded tasks partition all nine integration assertions. `bmc` uses the proved paired-target lemma, and both tasks use the queue-source lemma. The target decomposition is described below. In `continuity`, without redirects or faults, emitted slot-1 PCs advance continuously by each bundle's size or predicted taken target. Covers reach an interior-halfword false-BTB resteer, a real slot-2 pair, an indirect hit behind reserved `C.JR x0`, and a slot-2 backing hit blocked across a 4 GiB region boundary. `tage_start_prove` sets `TAGE_HALFWORD_KEY`, and the TAGE stub answers every lookup of one freely chosen word alike. In either slot, a covered instruction that starts in that word carries the word's indices, the tags of its own halfword in every table, matching or not, and that halfword's matches. The one-step induction covers the held lookup and all eight queue records, which power up arbitrary but consistent with the chosen lookup. It compares by the word and halfword of the instruction's first parcel. `tage_start_cover` (depth 6) reaches both halfwords of even and odd words in each slot, opposite directions in one word, a native instruction across two windows, both bypasses, held and collapsed windows, and a queued start after a stall. |
| `pc_tage_events` | Unbounded induction (`pc_tage_events_prove`, depth 3) and `pc_tage_events_cover` (depth 3) over decoupled `fetch_pc_decoupled` with zero assumptions (`pc_tage_events_btb_512_prove` repeats the induction with the row index of a 512-entry fast BTB): proves next-PC priority arm decode (`o_npc_sel`), `o_pc_update_en`, next-PC target selection, PC register load/hold, the matching translation PC and predictor lookup address after reset, the registered page-end bit `o_pc_page_cross` (equal to `&o_pc[11:2]` from the first reset on, with the BTB's page-end input formed from its target), the entry-policy realignment guard for arbitrary entry/recovery choices and forced short windows on tier changes, and both sequential predictor indices with an arbitrary port-change bit outside F0 launch, registered `o_tage_hist_restore_arm` and `o_tage_hist_push`, and registered `o_fetch_redirect` / `o_fetch_cached_retarget` / `o_fetch_xret_retarget` pulses (including collapsed-lead transfers clearing realignment onto a fetch-line boundary and xRET-only qualification of `o_fetch_xret_retarget`) against a direct reference. Sixteen covers reach redirect arms 1 and 4, xRET and trap-without-xRET arm-1 retargets, F1 resteer arm 5, hold arm 6, spanning/BTB push arms 7 and 8, sequential arm 13, the page-end bit set by sequential arm 13 and by BTB arm 8, sequential line-end steps with realignment allowed, protected and overridden by a tier change, and both arm-7 and arm-8 collapsed-boundary cached-retarget pulses. The fast `test_fetch_pc_selection_equiv.py` checks every state and output against the original priority chain, which takes each arm's page-end bit from its target (the resteer arm's from the precomputed input when indices are precomputed), with direct and precomputed resteer indices and the row index widths of 256-entry, 512-entry and larger BTBs, and rejects a changed spanning-arm predicate, sequential page-end compare or collapsed-accept window. |
| `ras_checkpoint` | The return-address stack's outputs, next pointer, and count equal the reference equations, and so does every entry write: a push or swap writes its link address, a restore writes the saved top entry back, and nothing else changes |
| `ras_flush_checkpoint` | On a full flush, `ras_flush_checkpoint` restores either a live ROB head's latest dispatched pointer, depth, and full return address (`i_restore_head`) or its 16-entry commit-updated architectural retired RAS state (`!i_restore_head`, covering empty-ROB full flushes and traps squashing a retiring ROB head), while unconditionally setting `ras_misprediction` and clearing push/pop replay so a coincident commit-time misprediction cannot restore a freed checkpoint or replay a squashed call/return. All other recovery fields pass through, and non-flush cycles pass `i_recovery` through unmodified. Unbounded induction (`prove`) checks both one arbitrary dispatch tag across both dispatch slots and RAM banks and the full 16-entry architectural retired stack through dual-slot program-order commit updates (push, pop, swap, saturation, wrap, and reset) with zero assumptions (8 assertions). Thirteen covers (`cover`) reach both dispatch slots and banks, tag wrap, freed-checkpoint suppression over a simultaneous call replay, empty-ROB restore (empty and non-empty retired stack), squashed-commit trap fallback, dual-slot commit combinations (`push+swap`, `swap+push`, `pop+push`), and `tos` wrap with saturation. |
| `rvc_predecode` | The fill-time RV64C/Zcb/Zcmop expansion, illegal flag and source metadata equal the reference decompressor for all 65,536 parcels; `c.ebreak` (`0x9002`) is the sole compressed parcel whose expansion sets bits 6 and 4, and SYSTEM funct3=100 permits pairing. For either half of any fetch word, the predecoder marks a compressed direct jump legal and selects JAL x0. The control and conditional-branch classes match the parcel decode, and the two disjoint slot-2 classes recover the full slot-2 start predicate. With Zyhybrid, the stored capability expansion converts to the reference RV64C instruction and illegal flag for every compressed parcel. |

`wfi_commit_guard` checks that a WFI exposed after an atomic retires with
a halt or interrupt take armed cannot seed PC+4, even when another hold
would allow a waiting WFI to do so. A cover reaches a raw WFI seed with
both the atomic and drain holds active, no higher-priority resume source
and the WFI arm suppressed. The saved PC must still point to the WFI.
The seven-step `cover` has a 240-second allowance. The full run used
81.617 CPU seconds before the two-worker contention and margin factors.

The resume covers also exercise the two atomic admission branches directly.
`c_wfi_admitted_atomic_retained` keeps an admitted head's shield set and its
start hold clear while a take is armed. In `c_wfi_back_to_back_atomic_deferred`,
the first atomic retires during drain wait. Its successor reaches the gate
with the registered prior commit and the old shield both set before the take
arms. The next cycle holds the successor and clears the shield. The resume
model abstracts trap decisions and the registered commit pipeline.

#### Armed interrupts and deferred atomics

The `armed_prove` task uses induction at depth 7 with a 180 s timeout.
`armed_cover` runs to depth 16 with a 540 s timeout and writes Yosys
witnesses. The model retains the CPU's ROB, commit pipeline, request
router, coherent guard, misaligned-access engine, trap unit and interrupt
shields. The vector head MMU's sequencing and payload registers are free
except for its shield register. Both tasks enable vector, misaligned,
variable uncached and cached-tier support.

After reset, `p_armed_exclusion` checks that `atomic_start_hold_q` excludes
`device_read_shield_q`, `amo_at_head_shield_q`, `atomic_live_shield_q`,
`lq_device_request_pending` and even a parked device read hidden by
`device_start_hold`. The six contracts at the abstract interfaces are
independent of the progress bound.

- A valid head keeps its tag and atomic class until raw retirement or
  router flush. An uncommitted precise SQ request requires a valid head.
- A device handoff owns a non-atomic head and cannot retire on that edge.
  The LQ checks the head tag, LR/AMO fault on device pages or PBMT IO, and
  SC uses the store path. The read still owes a response while parked,
  including its accept edge. The router retains address and kind until
  acceptance or cancellation. The proof derives the parked owner's class.
- A coherent request comes from an unheld atomic after a registered head
  match, before retirement. An unretired context can flush only on a trap
  and can take that trap only after the home releases it.

`p_armed_progress` checks every continuously drained window. Starting at an
armed sample `t`, at least one of `trap_taken` (including a synchronous
exception), raw head retirement or withdrawal of all armed classes must
occur by `t+5`, under the following service conditions.

- At `t+4` the home has released any retired context, the assist is idle
  or finishing without a new fault, and the nonfatal vector controller is
  idle. There is no hart stop, router flush, pending ROB trap, return,
  single-step hold or CSR interrupt refresh. A live debug source must be
  armed. An M- or S-target class with a pending, locally enabled source
  must be armed with a surviving candidate only if it is globally enabled.
- At `t+5` a still-armed class has a live request outside fence quiescence.
  CSR, recovery, flush, fatal and vector queue holds are clear. A scalar
  device request or atomic admitted before arming has a stored-ready ROB
  result with serializer permission, or a pending exception. Admission is
  tracked from requests and drain history, so a deferred SC owes no result.

These conditions guard only the progress assertion. The proof checks the
actual shield releases, trap selection and retirement gates. It supplies
no latency guarantee for memory or for repeated source changes. Covers
exercise both sides of the pre-arm boundary and reach the deadline with
an accepted device read, a precise store, a live coherent atomic, vector
or assist service, a retired context released by the home, and withdrawal.
Two covers witness an armed interrupt or debug halt taking at the deadline
while an M- or S-target class is globally masked, pending and unarmed at
both the service sample and the deadline.

`c_timer_withdrawal_releases_atomic` follows a held atomic as MTIP drops and
drain wait clears. The arm clears on the next cycle and the same ROB head gains
its shield when the start hold releases. Trap entry, flush and retirement stay
idle through the release.

`c_step_takes_after_vector_drain` follows a stepped retirement that exposes an
AMO. The scalar SQ gate at the load queue input is open while retired vector
memory keeps the debug take waiting and the step masks the live atomic shield.
Once vector memory drains, the trap unit takes the single-step halt with that
AMO still at the head. The load queue and vector memory table are blackboxed,
so the witness describes their control interfaces.

The `step_issue_prove` task elaborates the load queue and vector memory
table with the same CPU parameters. It cuts register and memory state,
leaves blackbox outputs free and uses depth-one induction without
assumptions. While `step_done_q` is set, the backend recovery hold makes
the load queue see a busy bus. The proof checks that busy signal and
independently excludes both a read request and an AMO launch. This covers
every cycle of a vector drain, even with the scalar SQ empty and the atomic
start hold clear. It says nothing about completion of an earlier request.
The `cpu_top_vec_ff_irq` bench reaches the waiting AMO from reset and checks
its execution after debug return.

### Decode, rename, and dispatch

| Target | Checks |
| --- | --- |
| `decoded_bundle_queue` | FIFO order and payload against an independent queue model, unbounded, at depths 4 and 2 (`prove_depth2`). At depth 4, `prove_pop_copies` also checks separate head and mirror inputs under the equal pop contract proved by dispatch. The queue has covers for bypass, full, wraparound, simultaneous push and pop, and flush of a nonempty queue. See below |
| `dispatch_admission` | Bundle, slot-2, station and checkpoint admission equal the reference equations, and a firing slot 2 never reads FP source 3 (so done-repair channel 6 stays idle). The independent allocation strobes must agree with bundle admission given equal copies of the FP capacity bit. The station checks this equality after the first edge. The proof assumes only FP_RS ops read FP source 3, which `instr_operand_classifier` checks. `bmc_queued` and `bmc_queued_vector` use the CPU's slot-2 queue-valid contract with VECTOR disabled and enabled. The vector build also takes registered slot-1 station selects. All three tasks check station capacity against the encoded type, and that dispatch never sends a load or store while the load or store queue's registered full flag is set, or its for-2 flag when slot 1 also allocates there; both queues assume this. Each packet sent to MEM_RS has a free row, allocates a ROB entry in the same cycle and carries that entry's tag, which `rs_mem_progress` relies on |
| `reservation_station_full_copies` | All nine local dispatch full flags match the primary after one edge from arbitrary register values. Depth-2 induction checks the ten-copy configuration without assumptions |
| `dispatch_station_bypass_copies` | The INT_RS, MUL_RS and MEM_RS bypass valid bits and tags equal the generic requests after one clock edge from any initial state. The link and two result banks also receive the same addresses on channels 1, 2, 4 and 5. The proof checks all nine assertions without assumptions with depth-2 induction |
| `instr_operand_classifier` | Decode's operand-class fields equal classification through the decoder's operation enum for every instruction bit pattern, injected NOPs, illegal flags, and fetch faults, without the vector unit (`bmc`) and with it (`vector_bmc`). `VARITH_F` uses FP_RS (`RS_FP`, `uses_fp_rs1=1`) to capture its renamed scalar operand through `fp_shim`'s pipelined fast scalar FP path on CDB slot 6 (or `fp_engine` on slot 4 when `PIPELINE=0`) before vector execution; `VTOF` (`vfmv.f.s`) uses `RS_NONE` and completes through the vector unit with an f-register result. Vector FP arithmetic produces FP flags; only FP_RS ops read FP source 3; MOP decode matches the Zimop masks. On the scalar floating-point opcodes, the legal encodings of format `10` (H) are exactly those of Zfh, of Zfa with Zfh and, where the build has it, `fcvt.bf16.s`. Each arithmetic one selects the operation of its single-precision counterpart, and `FpHalfFmtBit` of the I-immediate marks the format. `rvy_bmc` is the build with `FROST_RVY=1`, where the capability operations of opcode 1111011 decode and the address arithmetic uses INT_RS and the capability unit's operations MUL_RS; `rvy_hybrid_bmc` adds `FROST_RVY_HYBRID=1`, with YMODER and YMODEW (MUL_RS) and YMODESW classed as FENCE.I |
| `rvy_slot2_class` | The fetch predecode never offers an instruction as the second of a pair behind a branch when `dispatch` refuses it there (control flow, CSR access, fence, atomic, xRET, WFI), and never pairs a serializing one at all: such a pair would wait at `dispatch` for good. Every 32-bit word is taken as native and as 16-bit code, at either halfword, through the decompressor and the ID decoders themselves, without the vector unit (`bmc`), with it (`vector_bmc`), with `FROST_RVY=1` (`rvy_bmc`) and with `FROST_RVY_HYBRID=1` (`rvy_hybrid_bmc`), there in either pointer mode and with the Y enable on or off |
| `register_alias_table` | x0 is never renamed; a rename records its ROB tag; an INT commit clears a mapping only if the mapping still holds the committing tag; reset clears mappings and checkpoints; a full flush clears the checkpoints and, unless a checkpoint restore coincides, the mappings; a reclaim-all restore frees every checkpoint. Proved unboundedly by depth-3 induction (`prove`) alongside depth-6 `bmc` and depth-16 `cover` with nine standalone witnesses, including restore on full flush with a surviving mapping, reclaim-all outside flush and retention of a live mapping when the retiring tag differs |
| `flush_rat_bridge` | Eight-frame `bmc` and `cover` connect scalar `dispatch`, `early_misprediction_recovery`, `misprediction_flush_controller` and `register_alias_table` with the core's checkpoint ownership and age logic. An empty 32-entry ROB starts at an arbitrary tag. A sequence model retires up to two entries in order and presents a qualified early launch as a taken branch miss on a live, non-retiring checkpoint. The checks cover full-flush priority, blocked renames and saves, restore ID and owner, inactive reclaim-all, both individual frees, and the delayed mask. At commit the controller captures the occupied slots before individual frees. The `rat_checkpoint_restore` model uses the pool after those frees. The bridge checks the raw mask separately and compares its effect on occupied slots and the next CPU and RAT pools, including save priority on reuse. Witnesses include wrapped age comparisons, older recovery taking priority, held slot-2 training, a save on the mask edge and a conditional branch saving its checkpoint while its fall-through renames. The ROB and launch selection are modeled. Snapshot data and JAL staging are outside this bound. |
| `rat_checkpoint_restore` | Register alias table coupled to a 32-entry circular ROB, per-allocation epoch toggle, 1-cycle pipelined commit bus, and 2-phase early and commit-time branch recovery, unbounded (`prove_int_active`, `prove_int_ckpt_lo`, `prove_int_ckpt_mid`, `prove_int_ckpt_hi`, `prove_fp_active`, `prove_fp_ckpt_lo`, `prove_fp_ckpt_mid`, `prove_fp_ckpt_hi`) against an epoch-free instruction-sequence oracle for symbolic-constant watched registers across all 31 non-zero INT registers, all 32 FP registers, and all 12 checkpoint slots (IDs 0-3, 4-7 and 8-11 per partition; the 4-bit ID is assumed below 12). All eight tasks are required: each checks its owning partition while assuming only the preceding cycle's assertion results, so a first failure remains admissible in its owning partition. Dynamic `x0` probe lookups report unrenamed zero; lowest-free checkpoint allocation and availability match pool occupancy (`cover`, depth 15, follows twelve consecutive saves using the lowest free ID from an empty pool through a save to slot `11` and `o_checkpoint_available == 0`. Other witnesses include a slot-2 save that overlays slot 1's rename and restores its tag after a different rename, restoration of an older tag after a fall-through rename, restoration of a live integer link after a younger rename to the same register, commit-time recovery clearing active rename state, and slot-2 FP commit clearing); slot-1 branch saves exclude a younger rename and slot-2 branch saves overlay a same-cycle slot-1 rename; early restores retain the jump’s own integer link and recover older unretired producers from the snapshot, and restore `o_ras_tos`, `o_ras_valid_count`, and the full `o_ras_top`; and dual-lane commits clear only matching tags. Assumes an initial reset and non-`x0` destination encoding. Unexplored inputs: watched lookups run only on `src1` ports; INT `src2` is checked only at `x0`; FP `src2` and `src3` are tied to `0`; register-file value passthrough is unchecked; a restore never coincides with `i_flush_all`; early restore selects live control-flow instructions with an integer destination or no destination; non-watched commits never name the watched register; recovery and free timing follow the harness's model of `cpu_ooo`; and `i_checkpoint_restore_reclaim_all` is free here whereas the core ties it to `0` (`misprediction_flush_controller`) |
| `l0_store_boundary_twin` | The SQ write stage, invalidate port and L0 byte strobes equal the original address-decoded boundary for every selected beat and launch decision |
| `decoded_bundle_queue_twin` | Every comparison point of the queue agrees for arbitrary inputs, common register state and paired free values, including the producer stall and shadow-next selects (LUT3 and LUT5) with split shadow stall and four late copies |
| `id_stage_kill_equiv` | `id_stage`, without the vector unit (`id_kill_equiv`) and with it (`id_kill_equiv_vector`), with early CSR-gated legality and post-classifier masking equals `id_stage` with `is_illegal_instruction` and `is_fetch_fault` applied inside `instr_operand_classifier`, across all 38 operand-class bits, register next states, and all eight stage outputs for both slots, for every instruction word, CSR legality input, and `inject_nop` state. Both forms open undefined values, cut every register, verify matching compiled ports and prove every comparison point, within a 120-second limit (see Primitive twins) |

`decoded_bundle_queue` uses an 8-bit symbolic payload, so the check does not
depend on decode fields. It also covers the registered head copy and a 3-bit
registered shadow tied to the payload's low bits. It assumes an initial
reset, pops only of a valid bundle, no producer overwrite before acceptance,
and that the announced next shadow value (`i_shadow_next`) arrives on the next
cycle; simulation asserts the last three. The split shadow select that
`cpu_ooo` enables (`SPLIT_SHADOW_STALL`) is checked in simulation only.

The integrated local AMO cover (`coherent_local_atomic:amo_cover`) completed
in 635.33 seconds with the registered admission and load selection changes.
The SC cover completed in 847.92 seconds. Both inner allowances are 2,100
seconds; the runner retains 2,400 seconds. The depth, engines, assumptions,
assertions and four goals in each cover are unchanged.
The matching SC bounded check completed in 1,127.03 seconds. Its inner and
runner allowances are 3,000 seconds, retaining the same 100-cycle bound.

### Reservation stations and the Tomasulo wrapper

| Target | Checks |
| --- | --- |
| `mem_wakeup_merge` | An early load wakeup keeps both registered CDB broadcasts and takes at most one idle lane. Assumes the load's tag is not on a valid registered lane, which `tomasulo_wrapper` asserts |
| `rs_age_rob` | Induction checks an arbitrary fixed pair of rows in the 16-entry integer station. The actual age bit must order distinct live tags by distance from the ROB head. This covers all 120 pairs. The head advances by up to two and cannot pass a waiting instruction. Dispatch fits the free rows and appends younger tags in slot order. The proof disables speculative payload writes and lets any subset of existing rows issue. The cover observes both slots allocate across tag wrap and checks the selected pair on the next edge. Simulation checks every live pair together, including with speculative writes. |
| `reservation_station` | Dispatch, wakeup, issue, and flush properties at the module defaults and with the INT station's features. See below |
| `rs_alloc_parallel` | The parallel search for the first and second free entries equals the serial search at depths 4, 8, 16, and 32 |
| `rs_divide_gate` | The MUL divide gate and the six-entry FP station's engine gate. The model requires busy on the clock after an unsquashed engine issue. Busy can clear on any later clock and can rise only after such an issue. The wrapper checks these transitions at the FP station’s busy input in simulation and both bounded wrapper tasks. `fp_gate_prove` checks the presented opcode against the gate using the real opcode RAM. `fp_gate_cover` reaches a pipelined FMA bypassing a waiting engine operation, engine release and a squashed launch. |
| [`fp_pipe_lzc`](fp_pipe_lzc.sby) | Prove each count equals a linear first-one search for every input. The FP32 and FP64 ordered adders use 27 and 56 bits. The three FMA windows use 217. At each width, reach zero, the isolated top and bottom bits and a middle bit competing with the bottom bit. |
| `fp_engine_op_class` | Unbounded one-step proof over every `instr_op_e` bit pattern with no assumptions: `reservation_station` (`DIVIDE_ISSUE_GATE=1`, `FP_ENGINE_GATE=1`) and `fp_shim` (`PIPELINE=1`) classify every opcode identically between the engine gate (`dispatch_is_divide`, `dispatch_is_divide_2`) and the shim (`eng_issue`, `!is_pipe_op`). `cover` reaches pipelined, engine, `FMADD_D`, and `FDIV_D` opcodes. |
| [`fp_forward_live`](fp_forward_live.sby) | Prove the last queued FP and live ALU words reach separate broadcast lanes. Exercise a full adapter and FIFO and all seventeen service opportunities. |
| `fp_forward_wake` | **Partly addressed:** post-wake slot-two memory safety is checked on a short dispatch program through 16 frames, with allocation extended through 20. Unrestricted dispatch beyond the 12-frame prefix, three-entry held-offer safety, and sustained arbitrary dispatch combined with repair/recovery remain unproved. `slot2_bmc` keeps 13 original assertions and proves three stronger absence facts for the seven original implications whose data cannot be reached in this prefix. `slot2_program_bmc` retains all 20 original assertions through 16 frames; `slot2_reuse_bmc` extends the unchanged allocation assertion through 20 frames. Each safety task has a matching cover task at the same depth, including a generated cover of every active assertion's exact enable. Neither adds assumptions or imports another task's assertions. See the slot-two coverage table below for the input scope, implication argument and trigger witnesses. There is no production second FP compute lane: [dispatch](../hw/rtl/cpu_and_mem/cpu/tomasulo/dispatch/README.md) serializes FP compute in slot two, and `tomasulo_wrapper.sv` wires `fp_rs_dispatch_to_rs_2` to zero. Driving its unused input would not witness a second producer; enabling one requires a functional RTL change, outside formal-only guards. The 15-frame `bmc` varies dispatch across `FMADD_D`, `FDIV_D`, `FADD_S`, `FSQRT_D`, and FP loads, with consecutive producers on the first FP dispatch lane, competing completion sources, and variable memory load latency/data. The 20-frame `delivery_bmc` drives an older load, consecutive FP operations, competing completions, done-repair bypass inputs (`i_bypass_valid_1..3` / `i_bypass_tag_1..3` matching `done_prev`), `i_backend_recovery_hold`, `i_flush_after_head_commit`, `i_trap_taken`, and free slot-2 branch updates (`i_branch_update`) with free issue stalls, load returns, and CDB timing (per-task limits live in `formal/fp_forward_wake.sby`); `delivery_cover` uses the same input model (combining repair/recovery inputs with sustained arbitrary dispatch in `bmc` timed out on frame 14 at 4,800 s, and enabling `i_mem_rs_dispatch_2` via `FP_FORWARD_SLOT2_MEM` in `delivery_bmc` timed out on frame 19 at 2,400 s; both combinations remain deferred). The wrapper safety checks are bounded from reset. `bmc` and `delivery_bmc` track an offer to the registered CDB or a covering flush, ROB ownership and tag reuse, the FP issue gates, done-repair interaction with `fp_dispatch_pending` (in `delivery_bmc`), and exclusion on both merged wakeup lanes for all three sources. `cover` reaches consumed offers, both result lanes, load wakeup, recovery and reuse. `fifo_prove` follows an arbitrarily selected offer by physical FIFO position until service or squash, even with duplicate input tags. `route_prove` checks retention across unlimited arbitration stalls and the word on the registered lane after a grant. `route_cover` reaches a held grant and both registered lanes. `bmc_cover` (depth 15, 14 covers) and `delivery_cover` (depth 20, 18 covers) witness the registered wake, engine-issue (`c_engine_issue_and_busy`) and reuse covers under the same defines and bounds as `bmc` and `delivery_bmc`; `delivery_cover` also reaches done-repair (`c_fp_pending_done_repair`), the recovery stall (`c_backend_recovery_hold_blocks_fp`) and a slot-two branch update (`c_slot2_branch_update`). No cover requires a taken trap. The older held-offer witnesses require one queued FIFO entry in `bmc_cover` and two in `delivery_cover`. `slot2_program_cover` reaches slot-two memory dispatch, simultaneous memory dispatch in both slots, source forwarding, engine launch, offer kills and survival, consumer flush, a held offer with a queued FIFO entry, and both nonzero CDB words within the 16-frame safety bound. `slot2_reuse_cover` reaches killed-offer reuse within its 20-frame allocation check. `slot2_cover` retains the free-input witnesses, including a held live offer with at least three real shim FIFO entries; its later traces are reachability evidence only. The production split-router intent and the one-versus-two memory capacity checks are driven consistently with the selected dispatch classes. `fifo_cover` (depth 20) witnesses full occupancy, service pop and head delivery for `fifo_prove`; unbounded `credit_prove` (with `cutpoint w:dut.fp_pipe_busy`) and `credit_cover` (depth 6) prove and witness `p_route_pipeline_credit`; and unbounded `service_prove` (depth 2) and `service_cover` (depth 45, `skip 43`) compose the real `fp_shim`, `fu_cdb_adapter`, `cdb_arbiter`, and registered two-lane CDB output stage to prove both the tight slot-6 service bound (`services_q <= 17`) and `p_forward_service` (`services_q < 36`) while witnessing `services_q == 17`. |
| `rs_dispatch_defer` | Dispatch's six CDB-deferral decisions and six lane-1 matches equal the reference equations, with and without insertion-time repair (`bmc_repair`), and with dispatch reading its own copy of lane 1 (`bmc_lane1_view`) |
| `rs_issue2_selector` | The second issue port's balanced selector equals a serial scan at 16 entries |
| `rs_indexed_deferred_fold` | In allocation-indexed stations, the allocation tokens are one-hot and cover every pending delivery, and the shared repair/deferred buses and factored selects give the same write enables and data as the serial priority; unbounded at the INT, MEM, and MUL sizes and with three sources. It removes the payload RAMs and output logic, so it covers the write decisions, not the whole station |
| `rs_mem_broadcast` | Two eight-entry MEM stations with both dispatch ports and raw LQ prematch expose 27 compared outputs. The harness leaves the back-to-back valid, admission and tag outputs unconnected for both lanes. A MEM station ties those three outputs to zero. With `BROADCAST_FREE_SOURCE_VALUES` on and off, all state agrees except for the two operands of a free row or an empty issue stage. The relation includes each row's copied load class and FP-store class. Only the two operands of an empty primary issue packet are masked at the interface. Dispatch obeys capacity and slot-1 intent on allocation edges. Reset, flush, wakeups (the back-to-back lanes included), repair and FU backpressure are free. The portable and Xilinx LUT forms use unbounded induction. Covers from reset follow a surplus slot-1 write until that row is allocated and issued, through intervening full and partial flushes, on dual dispatch, and during simultaneous dispatch and issue. |
| `rs_mem_progress` | The eight-entry MEM station with `TRACK_FP_STORE=1` and the wrapper's other parameters. The admission guard, both lanes, CDB, repairs, issue-port readiness and flushes are free. A row waits from its first cycle with both operands resident until it is selected into the issue stage. Any flush ends the count, and a row that survives a partial flush starts another. `prove_wait` counts the selections that a waiting row loses, for any port stalls. Each loss goes to a lower resident row, and losses plus other resident rows plus the ROB room left when the wait starts never exceed 38, so the row is selected after at most 38 losses. The full flags that dispatch reads match the occupancy count. `prove_cycles` adds one assumption, that the port blocks for at most four consecutive waiting cycles (`STALL_MAX=4`), and bounds the wait at (38 + 1) * (4 + 1) = 195 cycles. These two assume that dispatch obeys capacity and slot-1 intent, and that at most 31 instructions enter behind the waiting one, the limit that `rob_occupancy` proves. Neither covers the time in the issue stage or after it, or a row whose operands are not resident. `prove_tags` follows dispatches, issues and flushes by ROB tag for any port stalls and any number of instructions: `o_has_fp_store` equals the presence of a resident FP store, resident tags differ, and a dispatched operation is selected at most once. Its packet then stays in the issue stage, under the tag of its row, until the port accepts it once or a flush removes it. The task assumes that dispatch obeys capacity and slot-1 intent and takes only tags that are not live. All three proofs are inductive. Covers from reset reach a last row that loses three selections, a loss to a row woken by a lane, a partial flush that spares the waiting row, an immediate issue, and one FP store that is dispatched into the last row, loses to two younger loads dispatched into lower rows during its wait, is selected, is held in the issue stage and is accepted. The cover follows that store by its tag up to its first acceptance, and the cover task gives the tag to no other dispatch meanwhile. |
| `rs_mem_guard` | The back-to-back guard in the real `tomasulo_wrapper`, at `MEM_RS_FP_STORE_SCOPE` 0 (`_broad`) and 1 (`_scoped`). The guard is restated from its rule: FP work that overlaps two resident memory operations closes it, with the scope on only if one is an FP store, and it reopens after sixteen consecutive cycles without the overlap, the default interval. The proofs compare the overlap, the quiet counter, the admission register and its next value, and check that admitted lanes equal raw lanes gated by that register. FP activity, the station's occupancy and, with the scope on, its FP-store flag are free. With the scope off the flag is checked to be zero. Covers close the guard and, with the scope on, overlap two memory operations with FP work while it stays open. They do not reach reopening, which takes sixteen cycles: the induction checks it, and the `tomasulo_b2b_wakeup` simulations reach it. |
| `rs_mem_cooldown` | The guard with `MEM_RS_FP_COOLDOWN_SHORT=1`, and the wait of a ready FP store, in the real `tomasulo_wrapper`. Every child except the reservation stations is a blackbox with free outputs, and the FP activity terms are free. `prove_cooldown_broad` and `prove_cooldown_scoped` repeat the checks of `rs_mem_guard` for an interval of four cycles, at `MEM_RS_FP_STORE_SCOPE` 0 and 1. Their cover closes the guard, restarts the interval on its last cycle and reopens the guard. `prove_store_wait` watches one MEM_RS row while it holds an FP store with both operands resident, with the scope on. It proves the two bounds of `rs_mem_progress`, at most 38 lost selections and at most 195 cycles, with the wrapper's own guard, INT_RS lanes and station parameters. It assumes the same rules of dispatch, the same limit of 31 instructions behind the store, which `rob_occupancy` proves, and a port that blocks for at most four consecutive waiting cycles. `prove_store_wait_default` proves the same for the interval of sixteen cycles. The interval does not enter the argument, and without the limit of 31 the bounds fail at either interval. All of these proofs are inductive. The wait cover closes the guard during the store's wait, passes a whole interval, reopens it, and selects a load that was dispatched during the wait and woken on an admitted lane before it selects the store. |
| `rob_occupancy` | The full 32-entry `reorder_buffer`, by induction from reset. `prove_bound` assumes only the initial reset, with requests, completions, retirement and both flushes free. Each of the six registered head tags matches the head index. With the ROB removed, the product wakeup, translation, write route, L0 fill and coherent drain proofs assume this equality. The tail never leads the head by more than 32, every live entry lies between them, the full flags state that distance, and an allocation takes a tag that is not live. For any live entry, at most 31 allocations are accepted behind it before it retires or a flush, which is the ROB room that `rs_mem_progress` and `cdb_fp_progress` assume. `prove_requests` adds dispatch's request rules (no request in a flush, none while the registered full flag for that many entries is set, slot 2 only with slot 1) and proves that every request is accepted. Neither allocation port can reuse a tag on the cycle immediately after either slot retires it. A full-ring cover reuses both tags two cycles after a double retirement. `dispatch_admission` checks the flush and pairing rules in the admission equations, `reorder_buffer_reach` checks both full flags against the request packets, and simulation checks all of the rules at the ROB's ports. `prove_bound` does not depend on them. Covers from reset fill the ROB behind one entry, then retire that entry and reuse its tag with the ROB full again. |
| `rob_link_value_ram` | The three-bank ROB value memory equals the four-bank one under the one-branch-allocation rule and, for head ports, one-hot read addresses. Separate proofs check binary and one-hot reads at 32 × 64. Only `valw_prove` checks both, including all four equal repair addresses, against one reference at the full register width (32 × 154), including forwarding during the pending link write. `prove_copy` checks that both staged allocation addresses equal the preceding input after every edge without assumptions |
| `rob_link_dispatch` | In all four bundle-valid and register-value configurations, dispatch admits a ready writer after a conditional on either path or a predicted linkless jump, assigns the checkpoint to slot 1 and allocates at most one branch or jump per pair. The proof assumes equal FP full flags, which the station checks after its first edge. The common value stays free |
| `sq_live_result_select` | The early store address and MMIO flag equal the reference priority of the fresh sum, the hold and the own-answer sum |
| `sq_early_sq_copy` | Both per-half address copies and the MMIO copy equal the untranslated packet or zero; the instantiated wrapper's final packets, upper-half address copies, and capture enables equal the translation select for arbitrary state, reset, flush and translation inputs; depth-6 covers reach both translation transitions, fresh, held and own-answer addresses, MMIO and reset |
| `rs_payload_twin` | Two `tomasulo_wrapper` copies receive the same inputs, including PMM. Both start with the RTL's explicit initial values and zero in otherwise undefined initial bits. While a stage holds no packet, the stage2/stage2b fields selected by `RS_STAGE2_PAYLOAD_HAVOC` are arbitrary and independent. The MUL station retains its last issued operation because it also controls readiness. The comparison includes head retirement and vector configuration. It checks payloads (issue packets, CDB, commit, memory and walk requests, trap value) while valid. It omits `o_perf_event_pulse_q`, `o_coherent_write_more` and `o_coherent_next_same`. The performance counter snapshot is a separate comparison. The twin enables the coherent CMO requester, shares its ready and done inputs, and compares valid on every cycle and kind and address while valid. The other wrapper parameters have their defaults, which differ from the core's: `SPLIT_RS_DISPATCH`, `ENABLE_DISPATCH_DONE_REPAIR`, `ROB_SHARED_LINK_BANK`, `REGISTERED_SECTOR_MATCH`, `MEM_RESPONSE_ERRORS` and `CACHE_NORMAL_MEMORY` are 0, `L0_CACHE_DEPTH` is 128 and `PERF_COUNTERS` is 1; `VECTOR` is 0. Address translation is off (the wrapper's formal assumption). The safety tasks share free combinational results on equal inputs as described in [Arithmetic in the reservation-station payload twin](#arithmetic-in-the-reservation-station-payload-twin). Four tasks check the two CDB and two combinational commit packets, one checks the bypass and register-read operands, and one checks the remaining outputs and arithmetic launches. Five tasks use depth 5 to cover dispatch, issue and an ALU result. The second commit task also checks the three CMO outputs at depth 6. A committed store-queue entry first raises CMO valid in frame 5, counting the initial frame as 0. The registered `cover_cmo_request` task requires both copies to raise valid within the same six frames with the second commit assertions and concrete integer arithmetic. `rs_stage2_payload_equiv` is the unbounded proof that a held payload is unchanged. After a deliberate change to the script, harness or other proof inputs outside the design RTL, run `python3 tests/rs_payload_twin_partition.py` in the formal image. The command also runs the registered request cover. Review the guarded comparisons and their compiled enables and operands for each task, then update the expected comparisons and SHA-256 hashes in `test_rs_payload_twin_assertion_groups` |
| `rs_stage2_payload_equiv` | Unbounded induction across the INT (both legacy lowest-index and oldest-first branch-first `int_age_prove`/`int_age_cover` with `AGE_BRANCH_SCHED=1`, `B2B_PORT1=1`, full 16-entry window), MUL and MEM (each with back-to-back wakeup, INT with dual issue) and FP station configurations: whenever `stage2_valid` or `stage2b_valid` holds, the FU-ready-loaded payload registers equal an `issue_fire`/`issue_fire_2`-gated reference across stalls, partial and full flushes, back-to-back issues, and mid-run resets, with `o_issue_is_jalr` and `MUL_RS` `o_issue.op` hold checks and reachability covers. The payload RAM cells are cut after hierarchy so every RAM output is free on each clock. The six-entry FP configuration checks each forward select, each operand's next-cycle value on a forward without a matching CDB lane, operand stability while held, and each resident source's deferred capture |
| `store_completion_cofactor` | Unbounded proof of the direct ROB store-completion assertion from `tomasulo_wrapper` and the live `coherent_store_pm_select` equations. The runner extracts the named cone from the staged production wrapper. Translation mode, issue qualifiers, CMO flags, DMMU address, RS base and immediate, PMM mode, the shared PMA verdict, both memory flags and the 64-bit cached base and size are free. The effective address uses the wrapper's pointer mask and sum. The proof selects the split or full completion body using the production width rule and checks the assertion with zero assumptions. A depth-9 cover uses the DMMU and DTLB with a held MEM_RS stage and matching walk responses. It reaches completion, deferral, faults, stalls, kills, and overlapping RS issue and DMMU return. |
| `rs_primary_payload` | INT_RS's grouped port-0 payload read, address, and entry clear equal indexed selection at depths 4, 8, and 16; an unbounded proof compares grouped payload RAMs, opcode registers, and a single-bit register copy with a single RAM, including simultaneous writes to the same row |
| `rs_issue_clear` | The second issue port's one-hot entry clear equals the indexed clear, for single and dual issue at several depths, with the legacy eight-entry window, and with the full 16-entry `AGE_BRANCH_SCHED=1`/`B2B_PORT1=1` INT configuration (`bmc16_age`, 240 s timeout, assuming exhaustive all-triples `age_tri` transitivity discharged by `rs_age_branch_selector`) |
| `rs_pretag_cofactor` | The pre-issue ROB tag, computed for each combination of the two CDB valid bits, equals the reference priority select in two station configurations; the export tasks also check the candidate ready vectors |
| `rs_mem_onehot` | Seven tasks for the eight-entry MEM station with `ONEHOT_INDEX_ISSUE=1`: an unbounded check that the masked ready vector is one-hot and matches the lowest-index ready entry; three depth-1 raw-wakeup candidate/export checks without assumptions; unbounded held-payload equivalence with free RAM outputs; and depth-6 early-lane value checks and covers with free early-wakeup admission. |
| `rs_raw_pretag` | With the real early-wakeup merger and free back-to-back lanes, the MEM station's look-ahead candidates and ready vectors agree with its issue winner |
| `rs_lq_prematch` | Bounded and unbounded checks connect MEM_RS and the LQ through the wakeup merger and the translation and hold selects. Every candidate match and the registered selected match equal a direct tag CAM. A surviving load repeats its tag through a bare stage-2 hold |
| `rs_issue_tag_banks` | With `ISSUE2_WINDOW=8`, `AGE_BRANCH_SCHED=0` and `B2B_WAKEUP=0`, INT_RS with four issue-tag copies (`ISSUE_CDB_TAG_BANKS=4`), each bank input driven by its lane's tag, equals INT_RS with the single tags: every output and every next state are the same for any register state and input. `int_equiv` compares the portable builds and `int_equiv_prims` the Xilinx-primitive builds. Both forms open undefined values with `free_undefined.ys`, preserve matching compiled RAM initializers, flatten as in the primitive twins, verify matching compiled ports and initial values in `twin_ports.json`, and cut every flop so its readers take a free input in its place (the state) and its output is compared (the next state). `equiv_make` pairs ports and nets by name, `equiv_struct -icells` adds a point for each pair of matching cells, and unrestricted `equiv_simple` and `equiv_status -assert` must prove every point. A sat check in each build confirms that one entry of each quarter compares against its lane's tag. Each copy equals its tag after one clock edge, which `rs_issue_tag_copies` proves, and a station whose state equals the single-tag station's, with bank inputs equal to the tags, has the same outputs and next state. The two builds therefore behave alike from reset or any corresponding initial state under those options |
| `rs_int_stage_admission` | Decoupled INT stage-2 admission and CDB-adapter handoff. `prove` (unbounded, zero assumptions) checks exact equivalence against adapter-coupled readiness when both ALU adapters have space, port-0/1 valid identities, empty-stage quietness, recovery-hold blocking, JALR exclusion from pending bypass and ALU2 spill, pure conditional bypass without adapter writes, and adapter no-overwrite/spill coherence. `bmc` (depth 8) and `cover` (depth 10) wire the four-entry `AGE_BRANCH_SCHED=1`/`B2B_PORT1=1` INT station, both `int_alu_shim` instances, and a single-entry ALU adapter and a two-entry ALU2 adapter with the decoupled ready/spill equations to check two-stage conservation over a symbolic watched ROB tag, mutual exclusion across RS/stage2/stage2b and all three adapter slots, B2B lane consistency, and precomputed partial-flush age, while covering empty-stage refills and conditional bypass under dual pending, concurrent conditional port-0 and writer port-1 issue, JALR hold under an active ready base, a watched consumer dispatched unready on `src1` (with no prior CDB/repair/B2B wake) waking via B2B from the blocked port-0 producer with a distinct forwarded value into empty port 1 under dual pending, and wrap-around partial flush |
| `rs_b2b_wakeup` | Back-to-back wakeup. `bmc` and `cover` (legacy port-0-only B2B) and `bmc_age_p1` and `cover_age_p1` (`AGE_BRANCH_SCHED=1`, `B2B_PORT1=1`, full-depth second-issue window): INT_RS with four issue-tag banks and two exported lane copies, beside the two `int_alu_shim` copies that compute its forwarded results, connected as `tomasulo_wrapper` connects them. Early-wakeup admission is a free input in every task, so the same assertions cover transitions to and from CDB-only wakeup. The station's standalone assumptions hold, and the environment keeps a live stage-2 tag off both CDB lanes and out of allocation; the wrapper checks both rules in simulation. `bmc` (four entries, the lower two in the second-issue window, depth 8) checks the `RS_B2B_WAKEUP_PROOF` assertions: each lane's register copies equal the stage-2 state they copy, a source a lane wakes matches no other lane or CDB lane, port 1 issues no entry on a lane, each port-0 issue edge captures the woken result in both operands, and a watched producer whose result a consumer took stays in its stage-2 register, with the packet its ALU read, until the unit takes it or a flush removes it. `bmc_age_p1` (four entries, full window, depth 8) checks the same lane-copy, exclusion, and held-producer invariants plus port-1 lane-0 and lane-1 operand capture on both sources (`p_b2b_port1_src1/2_lane0/1`). `cover` (eight entries, a four-entry window, depth 8) reaches a port-0 issue on each lane, a capture from a held producer and a chain of three; `cover_age_p1` (eight entries, full window, depth 8) additionally reaches port-1 issues woken from both ALU lanes (`c_b2b_port1_lane0/1`). `mem_bmc` and `mem_cover` (eight MEM_RS entries) and `mul_bmc` and `mul_cover` (four MUL_RS entries), depth 6, read the lanes and their words from free inputs with distinct tags off the CDB lanes: a source a lane wakes matches no other lane or CDB lane, an entry issued on a lane presents that lane's word, and the covers reach an issue on each lane and one with a source on each. The local `mem_registered_bmc`, `mul_registered_bmc` and matching `*_registered_cover` tasks also run six frames with the exported admission bits set to lane validity masked by the free guard, the relation checked by `rs_b2b_admission16`. They check every source match against admission and also reach a valid lane with the guard closed. The `reservation_station` tagged tasks check the station's own assertions in the INT configuration |
| `rs_issue_tag_copies` | Each of `tomasulo_wrapper`'s INT_RS issue-tag copies equals its tag after one clock edge, from any initial state: the wrapper is read as `tomasulo_wrapper` reads it, the eight copy assertions (the wrapper's only checks gated by `$initstate`) are kept, every other assertion, every assumption and every cover is removed, the outputs are deleted and the two next-tag nets are cut to free values; induction of depth 2 |
| `tomasulo_wrapper` | The back end together (ROB, RAT, four stations, CDB arbiter, and memory queues): a full flush or reset empties every structure, each station's copy of the CDB matches the bus, and the stations' ROB-tag rule holds with the real ROB allocator. See below |
| `tomasulo_wrapper_commit_bus` | The wrapper's ROB, commit pipeline, RAT and fence flush, with both retirement and rename lanes. See below |
| `tomasulo_wbuf` | Bounded checks of store ordering, forwarding, deferred L0 updates and clears, and drain progress in the wrapper. See [Write buffer and deferred L0 stores](#write-buffer-and-deferred-l0-stores) for the configuration and coverage. |
| `tomasulo_wbuf_fill` | A cached read launched while the write buffer holds or absorbs a byte of its dword never fills the L0, from launch through drain, completion and reuse of the entry. See [Write buffer and deferred L0 stores](#write-buffer-and-deferred-l0-stores) |
| `reservation_station_twin` | The indexed source-write selects (LUT5 and LUT3) in the INT-station configuration equal their portable form. Both forms open undefined values, preserve matching compiled RAM initializers, cut every register, verify matching compiled ports and prove every comparison point including the LUT cone, within a 600-second limit (see Primitive twins) |

`reservation_station` checks the module's default parameters at BMC depth
12; no production station uses exactly those defaults. The `*_tag_indexed`
tasks turn on the INT station's features, back-to-back wakeup included, at 8
entries, with BMC depth 8: the
last entry first wakes, survives a partial flush or captures a deferred CDB
delivery at step 6 (`cover_last_entry_*`), and the per-entry checks judge it
one cycle later. Both have depth-20 cover tasks. Standalone, the station assumes a reset, a legal
dispatch environment (for example, no dispatch during a partial flush or into
a full station), and, for the INT features, that a dispatched ROB tag is not
already live in the station and that two dispatches in one cycle carry
different tags. The deferred CDB delivery checks stop short of the final
write of the broadcast value; directed cocotb tests and simulation assertions
cover that step.

`tomasulo_wrapper` replaces those assumptions with the real allocator. It
builds every station with `FORMAL_STANDALONE_ENV=0`, which keeps the
station's assertions, drops its standalone assumptions, and turns the tag
rule into an assertion. The INT station has its real 16 entries and 8-entry
second-issue window. Dispatch uses the single-slot bus
(`SPLIT_RS_DISPATCH=0`), so no station receives two dispatches in one cycle;
the standalone `reservation_station` tasks cover that case. Besides a reset
and legal back-pressure, rename, and checkpoint inputs, the environment
assumes that dispatch comes with an allocation and uses that cycle's ROB tag,
that a partial flush names a live ROB entry, and that address translation is
off (the `tlb` and `ptw` targets and `vm_test` cover translation). INT_RS's
issue-tag copies and the tags they copy have no reset: their initial values
are assumed equal, and every later cycle asserts the equality (to depth 4 in
`bmc`, to depth 6 in `bmc_depth6`, and by induction from any initial state in
`rs_issue_tag_copies`). Depth 4 (`bmc`, `fp_repair_bmc`) keeps the concrete
ALU, integer multipliers, and FP engine/divider; depth 6 (`bmc_depth6`,
`bmc_wakeup_depth6`, `fp_repair_bmc_depth6`) abstracts those leaf arithmetic
units (`FP_SHIM_ABSTRACT_PROOF` plus freeing `alu`, `multiplier`,
`dsp_tiled_multiplier_unsigned`, and `cl_multiplier` outputs with `anyseq`,
since formal mode reads only their data results) and uses `abc bmc3 -c`. At
depth 4 or 6 the proof does not reach ROB tag wraparound; simulation covers
tag reuse. Depth 4 checks frames 0 through 3; depth 6 checks frames 4 and 5,
reaching port-0 ALU2 redirect (`p_alu_held_result_presents_via_alu2`,
`p_alu_redirect_port1_idle`, `p_alu_redirect_packet`), held-ALU-result commit
stalls (`p_commit_waits_for_held_alu_result`,
`p_commit_2_waits_for_held_alu_result`), and staged faulting loads in
`mem_wakeup_merge`. `bmc_depth6` checks all 815 station and non-commit-bus
wrapper assertions with 63 assumptions and free `i_fu_complete_*` ports.
The wrapper and `tomasulo_wbuf` both count seven input equalities for the
station copies. Each of the three stations receives matching bypass valid
bits and tags, and all four recovery hold copies match the common hold.
A non-faulting load reaches its staged result at frame 6, so
`p_int_early_load_matches_mem`, `p_mul_early_load_matches_mem`,
`p_fp_early_load_matches_mem`,
`p_early_load_accepted_or_recovering`, and `p_early_load_really_broadcasts`
are not exercised at depth 4 or 6. The three commit-bus properties
(`p_registered_native_fence_implies_flush`,
`p_native_fence_copy_matches_non_translation_flush`, and
`p_rename_wins_over_commit`) are proved to depth 10 in
`tomasulo_wrapper_commit_bus`, a separate environment that supplies the ROB's
one-class allocation and slot-2 rename contracts. `bmc_wakeup_depth6` checks
all 55 `mem_wakeup_merge` assertions at depth 6 (including the five
`duplicates_registered_lane` checks) with unused test-injection ports
`i_fu_complete_0..7` tied to zero (matching `cpu_ooo`) and
`TOMASULO_WRAPPER_LQ_SQ_DISJOINT` matching `instr_operand_classifier`'s
mutually exclusive `needs_lq`/`needs_sq` outputs. Three registered cover tasks
check non-vacuity of the abstract-FU and narrowed wakeup environments:
`cover_depth6` (depth 6, matching `bmc_depth6`'s 63 assumptions) reaches
port-0 ALU2 redirect, a done head waiting on a held ALU result, and wakeup
merges at frames 4 and 5; `cover_wakeup_depth6` (depth 6, matching
`bmc_wakeup_depth6`'s 64 assumptions and zeroed `i_fu_complete_0..7`) reaches
simultaneous in-flight loads and stores, partial recovery and full flush with
both queues occupied, memory wakeup merges at frames 4 and 5 (including a
staged load alongside a registered CDB broadcast), and `FU_ALU` and `FU_ALU2`
completions on the registered CDB; `cover_fu_depth6` (depth 8, same narrowed
environment with `i_translation_active` tied low, which keeps the data MMU out
of its search) reaches carry-less multiplier (`MUL_SEL_CL`), word multiplier
(`MUL_SEL_SEXT_W`), and abstract `fp_shim` engine (`FU_FP_ADD`) completions on
the CDB through their adapters (`fp_fma_pipe` and 64-bit `multiplier` require
longer pipelines covered by `fp_forward_wake`, including its `route_prove` and
`route_cover` tasks, and `int_muldiv_shim`). The wrapper is built with
its default parameters, not the core's: `SPLIT_RS_DISPATCH`,
`ROB_SHARED_LINK_BANK`, `REGISTERED_SECTOR_MATCH`, `MEM_RESPONSE_ERRORS`,
`CACHE_NORMAL_MEMORY`, `CMO_HOME` and `VECTOR` are 0 and `L0_CACHE_DEPTH` is
128 (`fp_repair_bmc` and `fp_repair_bmc_depth6` set
`ENABLE_DISPATCH_DONE_REPAIR`).
`fp_repair_bmc` and `fp_repair_bmc_depth6` enable the FP dispatch done repair,
as the CPU does, and assume the repair channels carry the pending FP
instruction's source readiness and tags.
`cover_alu_granted`, `cover_alu_held` and `cover_alu_head` each hold one of
the three ALU-issue covers (port 0's result passing through the ALU2 adapter,
granted or held, and a done head waiting for the link the ALU adapter holds),
`cover` holds 17 ordinary goals, and `cover_b2b_reopen` holds the
admission-reopening goal. All five searches map memory state to registers
before the solver runs, preserving undefined values with `-keepdc`. With 12
checkpoints the three ALU-issue covers took 50 to 60 minutes at step 5 of a
single cover task, and Boolector's incremental search for the remaining two at
step 5 could stall after the first was reached; each split ALU-issue task keeps
its single goal, free inputs, assumptions and depth 6, reaching step 5 in 262,
291 and 247 seconds within its default 2,400-second process allowance. The
other searches extend to depth 24. Reopening needs admission to close, sixteen
cycles without FP activity overlapping at least two resident memory rows to
expire, and a live integer producer on each side of the transition.
The producer can change. The standalone admission tasks also cover
reopening with the same stalled producer.
Its query runs at frame 23, with every transition from reset retained; no
input or internal value is constrained to select a witness. Querying the final
frame avoids spending the search budget on earlier reachability queries while
keeping the original cover goal and depth 24. The ordinary depth-24 cover
keeps its 5,400-second process allowance. `cover_b2b_reopen` has a
6,300-second process allowance. The reopening check clears
`MEM_RS_FP_STORE_SCOPE` and `CL_TWO_STAGE`. It uses the one-cycle
carry-less multiplier. The budget still reflects the earlier three-cycle
model. Its completed run took 2,737 seconds. The two shorter measurements
in the record also predate the one-cycle configuration. The default memory
guard also requires an FP store. `rs_mem_guard` proves when it reopens.
The two depth-24 queries remove output roots and flatten the hierarchy so
cleanup can discard logic outside their goals and assumptions. Explicit
inventory checks preserve the 18 goals before partitioning, the 17 plus one
after partitioning, and all 63 assumptions before and after cleanup. No
inputs or internal signals are cut for this reduction.
Assertions are omitted from these cover searches only; the safety tasks
retain every assertion.
The abstract functional unit completion search (`cover_fu_depth6`) also maps
memory state while preserving undefined values. It uses three covers, 64
assumptions and depth 8. The multiplier covers reach step 6 and the FP-engine
result reaches the CDB at step 7. Its 2,400-second process
allowance exceeds eleven times the measured 207-second mapped search.

For `tomasulo_wbuf`, the concrete `bmc` keeps the full output interface.
The six abstract tasks clear the output port flags before flattening so
cleanup can discard logic that feeds only unobserved outputs. The three
ABC checks map the logic to gates. The three BTOR searches keep word-level
operations and hide internal wire names before cleanup. This prevents
partly unused buses from aliasing live inputs in the witness map during
Yosys replay. After preparation `bmc` and `cover` check that 63 assumptions
remain and the abstract tasks check for 64. The runner and SBY enforce the
same limits.

| Task | Depth | Assertions | Covers | Allowance (s) |
| --- | ---: | ---: | ---: | ---: |
| `bmc` | 4 | 833 | 21 | 2,400 |
| `cover` | 4 | 0 | 9 | 2,400 |
| `wbuf_bmc` | 12 | 13 | 0 | 14,340 |
| `wbuf_unchecked_bmc` | 12 | 2 | 0 | 13,080 |
| `drain_bmc` | 16 | 2 | 0 | 2,400 |
| `wbuf_cover` | 12 | 0 | 4 | 3,600 |
| `wbuf_cover_l0` | 14 | 0 | 2 | 3,300 |
| `wbuf_cover_drain` | 16 | 0 | 4 | 2,400 |

For `wbuf_cover`, SBY can list the retired-load L0 hit as an unnamed
trace. The witness converter treats BTOR state entries for `$anyseq` as
initial values even when the solver assigns a different value each cycle.
Match the property number to the `bad` entry in `design_btor.btor` and
use the per-cycle assignments in the raw `.wit` file for replay. With
those assignments the retired-load hit replays at step 10.

`tomasulo_wrapper_commit_bus` checks the registered commit path at depth 10.
It reads the wrapper's connections from the 32-entry ROB to the commit
pipeline and both RAT clear ports. With neither lane renaming the register,
a matching slot-1 commit clears the stored INT or FP mapping. When slot 1
commits a different tag to the INT register, a matching slot-2 commit clears
the mapping. If neither commit matches, the mapping and its tag are
preserved. For an FP register, a matching commit from either slot clears
the mapping. A commit to that FP register preserves the mapping and tag
when neither slot matches. The stored valid bits are observed before the
lookup's ROB liveness qualification, since the ROB invalidates a retiring
tag one cycle before the RAT consumes the registered clear. Rename takes
precedence over clearing, with slot 2 winning if both slots rename the same
register. The wrapper's two fence checks distinguish FENCE.I and SFENCE.VMA
from a flush delayed after a translation CSR commit.

The proof uses the ROB's reset, allocation, and completion contracts,
including one serializing class per allocation. Dispatch checks that rule in
simulation. Rename fields and tags follow the allocation packets and ROB
responses. Both rename lanes are idle during a full flush, and the shared
link bank requires at most one branch or jump per pair. The scalar
harness supplies CDB completions, the committed-store drain indication, an
SFENCE.VMA operand issue, cache-sync readiness, and the one-cycle CSR start
acknowledgement. Full flush is driven by the fence flush pulse or an external
flush request. The model keeps partial recovery, checkpoints, direct store
completion, memory replay, and the ALU held-result path idle.

Both cover tasks limit CSR requests to CSRRW writes to `satp` to guide the
delayed flush search. BMC retains the full CSR address and operation space.
The covers reach all seven RAT assertion enables. The INT and FP
slot-2 clear covers observe two commits to the same register, with slot 2
matching and clearing the mapping. The FP mismatch cover observes two
commits to the same register that leave a younger mapping and its tag
intact. Covers also reach both rename priorities, a younger retirement
that hides a mapping in the lookup before it clears, FENCE.I, SFENCE.VMA,
and a `satp` write followed by its delayed flush. The `cover_translation` task
checks the delayed flush independently. The `cover` task keeps the other
twelve goals at the same depth and with the same assumptions. All three
tasks run in the parallel `test-formal` matrix. See
`formal/tomasulo_wrapper_commit_bus.sby` and `tests/test_run_formal.py` for
the limits. BMC uses ABC and replays failures with Boolector to report the
failing assertion.

#### Write buffer and deferred L0 stores

`tomasulo_wbuf` enables `CACHE_NORMAL_MEMORY`, `CMO_HOME`, `STORE_WBUF`,
`L0_STORE_DEFER`, `REGISTERED_SECTOR_MATCH` and `LQ_PROBE_LAUNCH` together.
The scalar wrapper runs with translation off. These bounded checks differ
from the full coherent `cpu_ooo` configuration in several ways.

- `bmc` checks the wrapper and station assertions to depth 4 with the default
  128-entry L0. It skips the solver's separate query on whether the
  assumptions can hold together. At step 3 that query has taken 13 seconds in
  one version of the design and 1,400 seconds in another. `cover` answers the
  question on the same build. Each of its nine goals needs a trace that
  satisfies every assumption through step 3. They are a commit, a commit to
  the FP register file, three commits to the tracked integer register, a
  completion beside a dispatch, two flushes and a checkpoint restore.
- The other tasks abstract arithmetic units and use eight L0
  entries. The LQ, SQ and buffer still hash `PA[5:3] ^ PA[8:6]`, but the L0
  uses one RAM bank. The 512-entry configuration uses eight banks and folds
  in `PA[14:12]`. All eight entries in the small cache share one block
  index, so a tag-blind `cbo.zero` invalidation suppresses every lookup on
  its launch cycle.
- `SPLIT_RS_DISPATCH`, `ENABLE_DISPATCH_DONE_REPAIR` and
  `ROB_SHARED_LINK_BANK` stay at zero. The core enables all three.
  `MEM_RESPONSE_ERRORS=0` gives the SQ `PRECISE_UNCACHED=0` and the LQ
  `CACHE_UNCACHED_DATA=1`, permitting uncached fills. The precise uncached
  store and bus-error paths used with `VARIABLE_UNCACHED=1` are outside
  these checks.
- The abstract tasks allow only memory-station dispatch and tie the eight
  completion injection ports low. Neither ROB slot allocates an instruction
  that starts done (JAL, FENCE, FENCE.I, WFI or MRET). The
  `tomasulo_wrapper_wbuf` simulation exercises commit-time fence drains.
  Early recovery follows a partial flush outside head-commit recovery.
  No store dispatches in the cycle after a partial flush, when the SQ
  rebuilds its tail; the core's front end is empty then. The router can
  acknowledge only outstanding writes.

`wbuf_bmc` checks 13 assertions from reset through frame 11. The proof
tracks one symbolic cached byte, comparing the latest value leaving the SQ
with the value written at the router port. An AMO write to its dword ends
value tracking. While the two values differ, a load probing that byte must
match the store check and a load still awaited by the ROB cannot hit in L0.
A buffer forward must carry the latest byte. If the buffer absorbs that
byte on the probe edge, even an older entry covering the whole load cannot
forward. An SQ match retains priority.

`wbuf_unchecked_bmc` checks loads that skip the store check. Such a load does
not read the byte's dword while the two values differ, and the response to its
read does not fill the L0 with that dword while they differ. The model differs
from `wbuf_bmc` in two ways. The operand values that dispatch reads from the
ROB are free, which allows every behavior of the full model and more, and
removes six copies of the ROB's value RAM. The branch update port is idle, so
every load and store completes through its station. Frame 11, the last one, is
the first in which a load could read a beat that only the buffer holds: with
the buffer's sets and veto tied low, the read assertion fails there.

Each drain beat requires prior L1D credit and drives the L0 store port with
its address, block flag, hash and update permission. Outside a coherent cut
hold, a plain drain beat has update permission exactly when it is
write-through or `ENABLE_L0_CACHED_STORE_UPDATE` is set. Any update outside
the write-through PMA, from a drain or a direct write, is a plain cached
router write (cached PMA, not MMIO, SC or `cbo.zero`) with the hold low.
Memory in this model changes at the router write; `lq_l0_store_update`
checks the L0 against the L1D's later installation and coherent cuts. The
lookup must miss on the draining dword or zero block. Inside `lq_l0_cache`,
the proof predicts the action of each non-block launch from the strobes,
resident tag, previous store, fill and invalidations. One cycle later it
checks the RAM write enable, index, tag, data, byte enables and next valid
bit for an update, or the invalidation for a clear, allowing a different-tag
fill to replace the entry. `lookup_pending` must identify exactly a lookup
of the pending dword and suppress its hit. These checks include pass-through
writes and use the wrapper inputs without standalone cache assumptions.
External read data remains unconstrained.

A pass-through write requires an empty buffer with no drain outstanding.
An empty buffer must have written the latest tracked value. `drain_bmc`
extends to depth 16. It checks the registered drain after four quiet
cycles without an absorb, or five when a byte store repeats an offset in
the current 32-byte sector. An independent SQ byte mask restarts on a
sector change and clears on a fence, pass-through, wider store or block
zero. The deadline holds until the buffer has credit and no load or write
blocks it. A lone open plain entry must also wait for its deadline unless
age or demand forces a drain.

All three tasks use ABC `bmc3`. The deferred L0 check previously took
1,199.563 seconds with CaDiCaL. The allowances of `wbuf_bmc` and
`wbuf_unchecked_bmc` are at least 2.2 times their slowest recorded runs.
The deeper progress check uses Glucose. The three BTOR cover searches
keep word-level operations. For `wbuf_cover_l0`, Yosys propagates the
existing translation-off assumption before the search.

| Cover task | Depth | Scenarios |
| --- | ---: | --- |
| `wbuf_cover` | 12 | A stale load probe, a buffer forward, a stale L0 hit for a retired load allowed by the free branch update and a read of another dword without a store check while the byte is stale |
| `wbuf_cover_l0` | 14 | L0 hits beside and after a drain |
| `wbuf_cover_drain` | 16 | SQ pass-through, an empty buffer after a drain and actual drains at both deadlines with credit also available one cycle earlier |

`tomasulo_wbuf_fill` runs the real LQ, L0 and buffer with the wrapper's
wiring between them. Every other block, each stored load payload and each L0
row is free. `prove` also keeps the SQ and holds by induction at depth 2. It
follows one free cached slot from a launch to its response or next launch.
The buffer's entries and the SQ's write, compared with the address on the
memory port, say whether the read was launched beside a buffered byte. If it
was, neither the fill request nor the L0's tag, data and valid writes may
occur at the response, whatever the buffer did in between. The 12 assertions
also check that the checked, launched and saved dwords agree on every cached
launch, that `o_fill_veto` equals the reference there, that the buffer holds
only cached addresses and that the uncached snapshot never launches beside a
buffered byte. The four proof assumptions are the initial reset, equal ROB
head-tag copies and the two staged address class checks from `load_queue`.

`bmc` (depth 8) searches the two fill assertions from reset and `cover`
(depth 10) reaches a vetoed response beside an undrained entry, a vetoed
response when the buffer held no byte in the cycle before, a fill of a cached
beat and a fill of an uncached beat. These tasks replace the SQ by its
registered cached flag and equal copies of the write pulse, cache class
and sector address. The real SQ in `prove` checks both conditions.

#### Slot-two memory forwarding scope and trigger witnesses

`slot2_bmc` and `slot2_prefix_cover` retain arbitrary per-cycle primary and
slot-two dispatch, operand readiness, dependencies, stalls, load responses
and data. Through frames 0–11, the initial wake is reachable only at frame
11. The task proves `p_prefix_no_offer`, `p_prefix_no_registered_wake` and
`p_prefix_no_forwarded_consumers` on every active cycle. The first fact
implies all six original `offer_q`-guarded checks in this prefix; the last
implies `p_flush_covers_consumers`, since its checked vector is zero. These
stronger assertions replace those seven implications only in the prefix
pair. The other 13 original assertions remain unchanged.

`slot2_program_bmc` and `slot2_program_cover` use the same production DUT
and all 20 original assertions through frames 0–15. The driver offers an
initial load, optionally with a second allocation; an FP producer at cycle
2–5, chosen at reset; its consumer on the next cycle; optional FP operations
on the following two cycles; and a final allocation at cycle 18, reached
only by the reuse pair. The second allocation class remains free, including
a load. Consumer dependencies independently select the three operands of
tag 1. Flushes, stalls, commit
permission, engine latency, memory responses, operation choices and data
remain free each cycle. The repair/recovery extensions of `delivery_bmc`
are not enabled. `slot2_reuse_bmc` uses exactly this input model and extends
only `p_no_reallocation` through frame 19, reaching reuse after a killed
offer. It assumes none of the other assertions. The other 19 assertions
are checked only through frame 15 in this program.

The three companion cover tasks generate covers of every retained
assertion's exact clocked enable with `chformal -assert -coverenable`. The
program cover has 20 native covers plus 20 enable covers; the prefix has
12 plus 16; the reuse
cover has one native reuse cover plus its allocation-enable cover. Covers
with identical predicates may merge during lowering. Native covers require
real forwarding on each source, registered wake, engine launch, nonempty
consumer flush, offer kill, and both nonzero CDB words. Reuse is covered
with the allocation assertion at depth 20.

The separate `slot2_cover` retains all 22 free-input witnesses at depth 17,
including the original three-entry held-offer predicate at frame 16. The
predicate requires a live watched offer, a held result, no kill, and at
least three real shim FIFO entries. It is not reachable within the short
program's 20 frames. These free-input traces do not extend the 12-frame
free-input safety result. Three-entry held-offer safety and unrestricted
post-wake dispatch remain unproved; a 17-frame free-input state partition
exhausted its 1,800-second limit while checking frame 14.

Frames below are first reachable solver frames. Each enable cover is
generated directly from the named assertion, with the same clock and
enable; additional native predicates exercise its substantive state.
A dash denotes an implication replaced by a proved prefix absence fact.

| Assertion | Prefix enable (depth 12) | Program enable (depth 16) | Additional witness |
| --- | ---: | ---: | --- |
| `p_engine_available` | 5 | 8 |  |
| `p_engine_busy_transition` | 2 | 2 | `c_engine_launch_transition`: 9 |
| `p_engine_class` | 5 | 6 |  |
| `p_flush_covers_consumers` | — | 2 | `c_flush_forwarded_consumer`: 13 |
| `p_forward_service` | — | 13 |  |
| `p_forward_word_lane0` | — | 15 | `c_word_lane0`: 15 |
| `p_forward_word_lane1` | — | 15 | `c_word_lane1`: 15 |
| `p_fresh_fp_issue` | 5 | 6 |  |
| `p_no_reallocation` | 2 | 2 | `c_reuse_after_killed_offer`: 19 in the depth-20 reuse pair |
| `p_offer_retained` | — | 13 | `c_offer_queued_fifo_and_held`: 15 |
| `p_offer_rob_owner` | — | 13 |  |
| `p_pipeline_credit` | 5 | 6 |  |
| `p_pipeline_fresh_tag` | 5 | 6 |  |
| `p_src1_exclusive` | 2 | 2 | `c_src1_forward_rows`: 12 |
| `p_src2_exclusive` | 2 | 2 | `c_src2_forward_rows`: 12 |
| `p_src3_exclusive` | 2 | 2 | `c_src3_forward_rows`: 12 |
| `p_station_offer_owner` | — | 13 |  |
| `p_wake_excludes_lane0` | 11 | 12 | `c_previous_wake`: 13 |
| `p_wake_excludes_lane1` | 11 | 12 | `c_previous_wake`: 13 |
| `p_wake_has_issuer` | 11 | 12 |  |
| `p_prefix_no_forwarded_consumers` | 2 | — | Proved absence in the free prefix |
| `p_prefix_no_offer` | 2 | — | Proved absence in the free prefix |
| `p_prefix_no_registered_wake` | 2 | — | Proved absence in the free prefix |

The depth-20 reuse pair also reaches the enable of `p_no_reallocation`
at frame 2. Its native reuse predicate reaches frame 19. The same
input model is used for the 16-frame program pair; no assertion is
assumed in any of these tasks. Raw BTOR witness replay independently
checked the initial wake, all three source-forward predicates, engine
launch, registered wake, nonempty consumer flush, both nonzero CDB
words, killed-offer reuse and the free-input three-entry held offer.

### Load and store queues

`lq_capture:coh_lq_capture_checked_prove` checks the eight-entry queue
with `STORE_STRB_PMA_CHECKED=1`. A store group qualifies for local
completion only if every push since the holders were empty carries
checked bytes and no atomic takes ownership. The proof checks the next
qualification bit, the decision to park the load and the separate veto
on external reads for arbitrary current state. It cuts the registers and
L0 storage, uses combinational sector matching and disables probe launch.

`lq_capture:coh_lq_capture_probe_prove` repeats the checked case with
`PROBE_LAUNCH=1` and `REGISTERED_SECTOR_MATCH=1`. The scalar configuration
also selects the 512-entry deferred L0, external store index and one-hot
preissue selection. At this cut the staged comparisons are arbitrary
registers. The reference selects the previous push comparison for a new
record, applies live word masks and checks the atomic transition at holder
zero. It does not relate those comparison bits to current addresses.
Even when a qualified store permits local completion, a raw conflict must
block both launch paths and discard a speculative read at its verdict.
Without a conflict an outstanding read can settle while the port is busy.

`lq_capture:rvy_prove` checks the same probe configuration with RVY. A
capability load waits for every matching sector, even when the store
mask misses both words of the addressed doubleword. A local forward
cannot bypass this hold.

`lq_probe_store` starts from reset with one committed store. The SQ write
enters `store_wbuf`, which acknowledges it before load allocation. No SQ
entry remains. The buffer supplies the registered forwarding verdict, beat
sets and fill veto. The harness varies downstream credit so the drain
reaches `coherence_store_buffer` on each of the four cycles after probe
launch, including the verdict and the L1D answer. The model returns the
old beat under the original slot ID even for a discarded request. It uses
the four-cycle hit path through the request register, stages 2 and 3 and
the output register. The byte masks of the two instructions determine
the expected result.

| Older store and younger load | Speculative read | Required result |
|---|---|---|
| SB at byte 1, LBU at byte 0 | Keep | Zero-extend byte 0 from the old beat |
| SD and LD at the same address | Discard | Forward all eight stored bytes |
| SB at byte 0, LD at the same address | Discard | Wait while the record holds the word |

The 16-frame safety check tracks the request, live slot, record and result.
The read must never fill the L0 because other bytes in the beat can be
stale. Twelve covers witness the three outcomes at each drain position
with different old and stored data. The `bmc` and `cover` tasks allow
360 and 240 seconds respectively in `Load and store queues 2`.

A plain drain occupies the read port in `tomasulo_wrapper`. The L1D
registers its holder and word mask on that edge. A push on the verdict
cycle first holds the word one cycle later.
The capture proof checks a simultaneous verdict and relaxed hold with
arbitrary register values. The trace models the SQ write port, credit
and read response. It omits the L1D controller, record release, subsequent
retries and flushes.

`lq_local_store` follows an aligned doubleword load from reset through
the eight-entry queue, the 512-entry L0 and the result register. It
enables registered sector matching, probe launch and deferred store
writes. A full store populates one of four dwords in a cached sector.
A second store drains to that dword in any of four cycles around address
issue. Its eight strobes select the expected bytes independently of the
L0. A matching holder stays live. A modeled older SQ store can supply the
whole load, block it with a partial match or force a probe by sharing
address bits `[8:3]` without overlapping the load. Early recovery can kill
the load even while the result waits for acceptance.

The 14-frame `bmc` and `cover` tasks allow 360 and 240 seconds respectively in
`Load and store queues 2`. The seven assertions check read suppression,
local source and observation, recovery, ownership, data and progress.
All six covers require a nonzero drain delay. They show a probe during
the deferred write followed by a hit returning bytes from both stores,
a hit with an unrelated older SQ store, a distinct forward, a staged
hit killed by recovery, a partial match and a group disqualified by zero
strobes after a probe. The harness drives the holder, checked
strobes and SQ verdict at the queue boundary. It does not check the
producers of those signals or other memory traffic.

The two load-queue core-configuration BMCs use the same transition relation
and check frames 0–11. `bmc_core_config_amo` checks the 75 `p_amo_*` assertions,
and `bmc_core_config_queue` checks the other 183 assertions, including
the selected load at capture. An independent monitor follows a possible
writer of any page-offset byte from the first live load cycle. A slot
remains a possible writer until it leaves or names a different single
beat. An excluded load cannot contain that byte, even after waiting.
Four assertions check the SC clear delay, port 2 address and index,
independent AMO/vector reservation compare and a miss for the cleared
dword on the next lookup cycle.
`tests/test_formal_control_partitions.py` elaborates the unpartitioned model
and checks the exact assertion union, with identical assumptions and covers.
Both groups leave the SC fault address and valid bit free to drive L0
invalidation. ABC BMC3 uses CaDiCaL for `bmc`, `bmc_no_prepare_busy_queue`,
`bmc_probe_launch` and `bmc_core_config_queue`, and Glucose for
`bmc_core_config_amo` and `bmc_no_prepare_busy_amo`.

With busy-port preparation disabled, `bmc_no_prepare_busy_amo` checks the
75 `p_amo_*` assertions and `bmc_no_prepare_busy_queue` checks the other 170
(using `dc2` and CaDiCaL). Both use the same depth-12 model with 40 assumptions
and 24 covers. The partition test compares them to the saved configuration of
the combined proof and pins `bmc_no_prepare_busy_queue`'s engine.

CI also runs both core-configuration BMCs, `cover_core_config` and
`bmc_l0_defer`, which checks the queue with deferred L0 store writes. The two
`store_queue_twin` tasks each have a 240-second limit.

#### Load selection and completion

Run `./scripts/frost.py formal --target lq_units` for all three tasks.
Each uses depth 2 and a 180-second limit. The script
rejects state and assumptions. Each helper has independent inputs.
Use `--task prove` for all 118 assertions, `--task cover` for the 61 control
witnesses or `--task load_lanes_cover` for the 84 data patterns. The lane
task omits the control logic from each waveform.

* `lq_issue_selector` is the queue's simulation and formal reference.
  A linear scan minimizes the unsigned pair of registered age and physical
  index over the eight rows. It checks CDB, stored, arriving and merged
  grants. The two head paths check their masks directly and their winning
  tags and indices for a unique head. Witnesses include wrapped tags, ties,
  a stale AMO block in an invalid row, competing address sources and an LR
  before and after committed stores drain. The `coherent_cpu` selector
  tasks separately compare the live selector with this reference.
* The `load_unit` reference shifts a symbolic beat and subtracts the
  lane modulus for negative signed results. For each naturally aligned
  byte, halfword and word offset, both extensions reach alternating bytes,
  the largest positive signed value and the first value with the sign bit
  set. Doubleword loads use the full beat outside this unit.
* `lq_capture_prepare` checks all four L0 and SQ forwarding configurations.
  Each copy and clear can be disabled, hit-only, enabled when unheld or
  unconditional. The checks include the final selectors for launch hold,
  fault priority and replacement. A partial flush closes the capture gate.
  A full flush can write a dead payload while clearing the pending state.
* `lq_result_valid_prepare` checks both response choices with and without
  a hit. The harness checks reply acceptance separately, then checks that
  either completion sets validity unless the row is allocated again.
  Its valid inputs describe buffered data. The parent qualifies
  response ownership. Run `./scripts/frost.py cocotb load_queue` for
  `test_flush_cycle_sq_check_payload_capture_contract`,
  `test_flush_reuses_slot_and_tag_before_response` and
  `test_late_reply_after_replacement_release`. The last case contrasts a
  dropped beat with a surviving one behind a stalled completion.

For the standalone C payload helper, run `--target coherence_control` and
`--target coherence_control_cover`. The `coh_c_payload` tasks check 50
bits and their `wide` variants check 74. The production hart and cluster
use `coherence_d_arbiter` for C. Run `./scripts/frost.py cocotb frost_cluster_memory`
to check the cluster's four sources at the home interface. Its
`competing_c_packets` case presents distinct hart and line replies together.

#### Queue targets

| Target | Checks |
| --- | --- |
| `load_queue` | Allocation and back-pressure, dependency cleanup, memory issue, router cancellation, staged AMOs, and CDB broadcast, with busy-port load preparation on and off. Uses the module defaults (`lq_prematch_cofactors` and `lq_ram_payload` check the CPU's pre-issue compares and store forwarding) and assumes each address update follows its look-ahead, live entries hold distinct ROB tags, preissue selected-tag identity and non-coincident stage-1/stage-2 same-tag delivery (matching the producer contracts of `reservation_station`, `tomasulo_wrapper`, and `dmmu`, not separately proved here), and no allocation arrives while the registered full flags it exports are set, which `dispatch_admission` proves of dispatch. The queue checks that those flags never show room it does not have, so no allocation reaches a full queue. `bmc`, `bmc_no_prepare_busy_amo`, `bmc_no_prepare_busy_queue`, `bmc_probe_launch`, the two core-configuration BMCs (8-entry load queue with forwarding, L0 cache, response errors, Normal caching, SQ exclusion at capture, registered sector match, vector holds, probe launch and preissue candidates, with `PREISSUE_READY_PICK=0`), and `bmc_age_order` (with `F_LQ_AGE_ORDER_PROOF`) run to depth 12, reaching tag-matched normal-AMO CDB completion (`cover_normal_amo_cdb_complete`) and younger-load unblock (`cover_normal_amo_younger_unblock`) inside frames 0–11. Companion depth-14 covers (`cover_depth14`, `cover_no_prepare_busy_depth14`, `cover_probe_launch_depth14`, and `cover_core_config`) witness every guarded path alongside depth-20 covers (`cover`, `cover_no_prepare_busy`, `cover_probe_launch`). `prove_cached_slots` (unbounded depth-2 induction) proves cached-slot occupancy, exhaustion hold and response invariants; per-task limits live in `formal/load_queue.sby` and `tests/test_run_formal.py`. `bmc_age_order` checks registered ROB-head-relative age order (`p_age_mature_matches_dep_head`, `p_age_mature_pair_order_dep`, `p_age_mature_pair_order_live`), first-cycle ineligibility (`p_age_no_first_cycle_eligible`), and oldest-eligible Phase A/B selection (`p_age_issue_mem_oldest_eligible`, `p_age_issue_cdb_oldest_eligible`). `cover`, `cover_no_prepare_busy`, and `cover_probe_launch` also reach non-head older-load staging eviction (`cover_nonhead_load_evicts_staged_load`), non-head oldest memory selection at a higher physical slot (`cover_oldest_higher_slot_selected`), and oldest CDB selection at a higher physical slot (`cover_cdb_oldest_higher_slot_selected`). `bmc_probe_launch` and `cover_probe_launch` enable forwarding and `PROBE_LAUNCH=1`, checking dropped-response isolation, verdict transitions, and the direct `cbo.zero` pending-twin/block-invalidation hold via `p_probe_block_inval_no_launch`, `p_probe_zero_twin_no_launch`, and sole-blocker covers. `prove_pre_match` proves the split pre-issue match registers equal a direct registered compare. `prove_port1_amo` proves by unbounded 1-step induction at `DEPTH=4`, `L0_CACHE_DEPTH=8`, `PROBE_LAUNCH=1`, and `ENABLE_SQ_FORWARD_FAST_PATH=1` under the ROB's in-order allocation, in-order retirement, and early-recovery flush contract that an active AMO write (`amo_state == AMO_WRITE_ACTIVE`), including cycles before acknowledgement, never coincides with an L0 cache hit (`cache_hit_fast_path`) or a store-queue forward (`sq_do_forward`), via `p_amo_port1_exclusive`. `cover_port1_amo` reaches a port-1 L0 cache hit, a port-1 AMO write while a younger address-valid load waits on `older_amo_block_q`, and a port-1 store-queue forward after that AMO write without a full flush |
| `load_queue_amo_compute` | AMO capture of operands and memory tier, the result of every AMO except MIN and MAX (which `load_queue` checks), kill on reset or flush, coherence blocking, and stable write data, over 4 cycles. See below |
| `lq_alloc_mask` | The parallel first and second allocation masks equal the reference search and capacity checks at depths 4, 8, and 16 |
| `lq_cached_flags` | Cached-slot invalidation and LR-suppression next state equals the reference priority equations |
| `lq_cached_hold` | Cached-slot hold next state equals the reference reduction over the full slot mask |
| `lq_sq_exclusion` | Unbounded induction for an arbitrary LQ/SQ pair. The dependency lasts through continuous slot validity. A miss on a one-hot lookup of the sampled store keys requires a plain integer load and excludes every tracked unknown or equal beat. Independent virtual addresses and physical page numbers check disjoint byte ranges for single-beat accesses, including Sv39 aliases. The lookup in the write buffer's sets is checked against one buffered dword with its own virtual address and physical page: a load that passes both lookups does not overlap a dword that the sets name or the veto covers. The core queue checks the selected load's size, sign control, alignment, memory class and byte exclusion at capture. Covers exercise an alias conflict, a disjoint cached beat on the same physical page, slot reuse, a buffered alias, a buffered beat at the same offset of another frame and a load that passes beside a buffered beat. The wrapper independently checks live stores by commit and ROB age, and buffered stores by address, in simulation |
| `lq_sq_commit_window` | Two scalar or capability stores and two scalar loads in the first two dwords (bytes 0 to 15) of one 32-byte sector, on the production load queue (two entries, eight L0 entries), store queue (two entries) and write buffer (two entries, one gathering cycle), joined as the wrapper joins them. The ROB head passes a retiring store one cycle before the store's registered commit reaches the queues. Access sizes, the dword, naturally aligned offsets, data, load issue, retirement of one or two operations and every memory latency are free, with no assumptions. Dispatch and store issue are fixed. Each load returns the bytes program order gives it, checked through one byte of the two dwords whose dword and lane are symbolic, including when its probe, read, verdict or forwarded value meets the commit cycle and when a kept read stays in flight while the store drains. Each store is tracked at the load queue's exclusion inputs. From the first cycle in which a load's address can arrive until the cycle that pushes the checked byte into an L1D record, its store's beat is named by an SQ slot, by both of the buffer's sets or by the buffer's veto. Both loads follow the stores (`bmc`, 17 frames), or the first load precedes them and warms the L0 (`bmc_warm`, 20 frames). The `_direct_drain` tasks send stores to the L1D without the write buffer, for 16 and 20 frames. Covers at the same depths reach a probe beside a commit on the first port, on both ports and (warm) on the second port alone, reads kept in and after the commit cycle, a value forwarded in and after it, and (loads after the stores) a kept read answered after the stored byte has been written to the L1D, followed by a load of that byte. With the buffer they also reach a load whose address arrives while only the buffer's sets name the store and, with both loads after the stores, one that then reads the other dword without ever probing and before the store drains, and on the direct route a push whose store an SQ slot still names. Each of the eight scalar tasks has an `rvy_hybrid_` counterpart with the same depth and no assumptions. The scalar build checks dword stores with the narrow datapath. The hybrid BMCs also check the registered SQ write against the issuing store's ROB tag, both independent dwords and the capability tag. Hybrid high-byte covers require the second load to observe the first store after a disjoint write, or the second store after an overlap. A scalar load waits for an overlapping capability store to leave the SQ. In the warm program the first load must complete before either store retires. Both warm bounds include the later answer from the upper dword. A granule write invalidates the L0 block. The L1D is a model with two store records and free read data outside the checked byte, so `coherence_store_boundary` covers the production L1D. Flushes, faults, atomics, uncached accesses and the other two dwords of the sector are outside this program |
| `lq_capacity` | The full and full-for-two flags equal comparisons of the entry count |
| `lq_l0_cache` | The L0 cache at 128 and 256 entries: MMIO never hits, a hit needs a valid matching tag, an admitted fill then hits with its data, byte-enabled store updates replace exactly the selected bytes and preserve the others, and flush/DMA invalidation clears entries. Store updates take priority over fills; AMO/DMA invalidation overrides them. The balanced store/AMO tag comparisons and preselected update-invalidation predicates equal their direct reference expressions. `bmc`/`bmc_256` check 8 cycles from reset, `prove`/`prove_256` prove all 22 assertions unboundedly by k-induction, and `cover`/`cover_256` run to depth 12 covering fill-hit, partial-store hit, post-reset non-empty flush, DMA lookup suppression, and store and AMO invalidation reachability. With the deferred store write (`*_defer` tasks) each registered verdict matches the entry the launch edge left: nothing means the dword is absent, a partial update means it is present, and a clear leaves it absent; a pending store's dword never hits. |
| `lq_l0_lookup` | Valid-bit selection and permission equal direct indexed lookup for arbitrary valid bits, index and invalidation inputs at 8, 16, 32, 128, 256 and 512 entries. Portable and primitive (LUT6 with MUXF7, MUXF8 and MUXF9) implementations are proved without state or assumptions |
| `lq_l0_store_update` | The production `lq_l0_cache` (eight entries, hashed index, deferred store write) takes router write beats with the core's L0 permission. The write-through PMA qualifies, as does a plain cached store outside a coherent cut hold under `riscv_pkg::l0_cached_store_update_ok`. A model beside it holds up to three of the L1D's uninstalled writes of one symbolic cached dword, in order, and one coherent cut at a time. The probe, store, port 2, other fill and lookup addresses share the tracked address bits above the index and two low tag bits. The lower bits vary independently. The tracked byte's local value is the installed byte with the uninstalled writes applied. The lookup type varies independently. A capability load must miss even after a matching fill or store update. `c_granule_probe` requests a granule between two ordinary hits on its low dword. Miss witnesses for invalidation and refill still require scalar lookups. The L1D installs the writes in order, never during a cut or external write of the line. A cut holds from the probe capture until the CPU side is invalidated. Its admission queries the L0 line, including a pending deferred update, and registers a clean or held answer. A clean answer skips the invalidation, and the external write lands after the cut. Reads issue with no write pending and no cut of the line. A read issued while the external write is outstanding returns data ordered after it. A store, cut or port 2 write of the dword kills a read's fill, and the cut also kills fills of its line. Other fills, port 2 writes, cbo.zero blocks and read-fence flushes are otherwise free. Every L0 hit of the dword, in every cycle, must return the local value (`p_l0_hit_local`), and after a clean answer no dword of the cut line may hit until the hold ends (`p_clean_answer_holds`). `bmc` checks 30 assertions and `cover` searches 28 goals over the same 13 frames from reset. The goals include hits on bytes of a full and of a partial store before installation, a hit across an external write that changed the byte after a clean answer, a plain cached store of the line during the hold after a clean answer, a fill ordered after an external write, both admission answers and a hit on a filled value. Three goals follow a partial store whose installation coincides with a different-set fill offer. The updated byte hits on capture of a cut, the query sees the line held and the lookup misses when an external write changes the byte. Starting from a filled entry, `c_post_refill_hit` also requires a read on that miss, a surviving refill in the next cycle and a hit on the external byte at frame 12 with no fill offered. The external byte differs from both the initial and installed values. Installation is modeled at the L0 boundary. Setting the `CUT_GATE` parameter to 0 drops the cut-hold term from the permission and breaks `p_clean_answer_holds` |
| `lq_prematch_cofactors` | Every candidate match and its registered selection equal a direct tag CAM, for candidate-tag inputs, ready-vector picks, translation, and idle entries; bounded and unbounded |
| `lq_ram_payload` | The load-result RAM's two write ports and the CDB value mux equal the reference priority, in the default, store-forwarding (`bmc_forward`), forwarding-without-L0 (`bmc_forward_only`), and CPU-settings (`bmc_core`) builds. The CPU settings enable response errors, Normal-memory caching and pre-issue ready selection. An independent shift-and-extend reference checks the L0 and memory payloads for all aligned integer widths, including the bypass values. Also shows that a cache hit never coincides with a staged AMO at the ROB head |
| `lq_capture` | Monotonicity holds for the capture and clear producer choices. Staged state uses SQ emptiness or a per-load exclusion only on a new capture or replacement. Coherent capture enables, clear decisions, completion validity, bypass eligibility, entry release, and staged control next state equal the reference for arbitrary current state at depths 4, 8, and 16. Forwarding, L0 and primitive variants check result validity, allocation, sector matching and memory launch against their reference equations. The checked-strobe cases separate local completion from read permission and include probe launch and retention with registered comparisons |
| `lq_probe_store` | A probe launched before a store drains keeps the answer for disjoint bytes, forwards a full match and waits on a partial match |
| `lq_local_store` | A held load returns the byte merge or a complete SQ forward. An unqualified push or partial match blocks completion, and recovery discards a killed result |
| `lq_local_store_ext` | Twelve-frame BMC (`abc bmc3 -c`, 600 s limit) and cover (`btor btormc`, 300 s limit) with zero explicit formal assumptions over `load_queue`'s `gen_local_store` path. In 12 frames we vary aligned load width and offset, extension and L0 permission, allow cut, atomic, invalidation and admission after warm-up, permit block invalidation only on the second push and force busy on pushes. Within 12 frames a sector hold blocks the modeled memory read. An L0 hit excludes a live cut, atomic operation, coherence invalidation, block invalidation or admission pulse. A held hit also excludes a prior block push, cut at push, prior atomic activity, unrefilled invalidation and an empty mask. A kill suppresses results from that cycle onward. Each valid result must equal the byte merge or modeled SQ data after shifting and sign or zero extension. Four covers reach valid results for signed byte and word loads, an unsigned halfword load and an SQ forward without requiring acceptance. Six reach a staged, otherwise eligible load with no hit or observation under one veto (cut, atomic, invalidation or admission now, or cut or block invalidation at the second push). One load and two pushes target one cached dword over 12 frames. Separate `coherence_store_boundary` tasks exercise selected word and doubleword sequences with L1D. To isolate the load queue's gates, the harness allows nonzero L0 strobes on a push during a cut or a cached cbo.zero. The processor wrapper drives zero strobes in both cases on cached DDR. |
| `lq_units` | Linear age selection, aligned RV64 lane extraction, capture release classes and buffered result validity for arbitrary helper inputs. See [Load selection and completion](#load-selection-and-completion). |
| `lq_age_groups` | Entry eligibility and grouped age selection equal their direct equations for every pin-input combination, including tails padded with zeros, in portable and primitive implementations |
| `lq_capture_pins` | Capture-class, in-flight-mask, bypass-source, entry-release, staged-match, ring-gather and candidate-source choices equal independent Boolean references for every pin-input combination; portable and primitive implementations |
| `lq_result_valid` | Every entry's result-valid next-state wire and register D equal the completion and allocation reference equations for arbitrary current state and inputs at depths 4, 8, and 16. Eight-entry tasks also cover disabling either or both of forwarding and L0 completion, and the primitive LUTs, including the merge of both completions with allocation. Acceptance implies not-drop through the DUT producer equations. RAM outputs and register state are unconstrained; the DUT supplies all combinational control relationships |
| `lq_result_pins` | The three standalone helpers for local completion, response acceptance and allocation match independent equations for every pin input in both portable and LUT forms |
| `lq_state_pins` | With a 512-entry Normal-memory L0 and probe launch enabled, depth-3 induction checks all 64 CDB mux bits, SQ control on every edge including reset and full flush, and cached-slot invalidation and LR suppression after reset. The SQ index, tag, size, operation flags, PBMT IO bit and full address become defined on capture. Each of the three address copies has an independent enable and first write. Depth-6 covers exercise all four mux selector combinations, capture, hold, reset, full flush, LR suppression and relaunch, a probe invalidating one slot as a launch clears another, and a launch seeding invalidation from a shared fill conflict. The `load_queue_probe_inval` cocotb test checks admission through the connected queue. |
| `lq_sector_copy` | The staged load's registered sector and holder matches equal its entry's registered matches at `sq_check_idx` after every edge, from any state, for arbitrary takes, raw address matches and stored sectors; candidate source/index and entry/staged match producers remain connected; portable and FDRE index cells; unbounded |
| `lq_sector_holders` | CI runs five depth-10 covers with registered sector matching and probe launch enabled. They exercise holder turnover, an address update alongside a different preissue, a change in probe priority, a partial flush that leaves one load, and a cached response on a matching cut. This is the `lq_holders` diagnostic model. Safety is checked separately by `coherent_cpu:coh_lq_reg_sector_prove`. |
| `lq_replace_select` | At depths 4, 8 and 16, replacement follows the reference ROB-head and ring-position priority and both RAM write ports match their reference. Payload RAM outputs, cache data, indexed validity, tag match with permission and the line query are arbitrary. The model retains the cache hit equation at the queue boundary |
| `lq_response_bypass` | The load-response bypass pulse equals the reference pulse qualified by full acceptance; the separate partial-flush guard makes the reference's age comparison redundant. The address write selects the last matching entry on a valid update. The early issue tag advances exactly when the completion stage takes a result. Both response trackers detect the same store overlap before and after selecting the drain address |
| `lq_tag_order` | ROB-tag age order and the full-window boundary equal the reference computed in wider arithmetic, for all tags |
| `sq_committed_empty` | Committed-empty next state equals the reference over full flush and registered and same-cycle commits. All four final outputs include pending coherent stores, the selected SC write and an arriving cached write |
| `sq_live_count` | Both per-half live store counters' next values equal the reference arithmetic for each allocation outcome, and their sum equals the full-queue adder form. Each entry's staged removal equals one expression of its causes (the partial-flush kill and failed-SC terms that `sq_valid` uses, the Zicbom free and the completing write), and each half's next value equals the adder form over that expression's entries counted one at a time. Every register value and input is free, with no assumptions. `bmc` runs with the module's default parameters and `bmc_cpu` with the CPU's |
| `sq_next_same` | The same-sector claim (`o_coherent_next_same`'s next value), formed for each launch outcome and selected by the launch, equals one expression of the cursor entry, sent marks and last write after the cycle's launch and allocation, for every register value and input and with no assumptions. The same check compares each sent register's input with allocation clearing followed by a completing write or a Zicbom drain. `bmc` uses the module's default parameters and `bmc_cpu` the CPU's: trusted dispatch room, precise uncached writes and buffered Normal-memory writes |
| `vec_dot_lane` | Induction checks both 32-bit accumulators of the packed byte dot lane against signed or unsigned byte products with independent word wrap. Operands, signedness, bubbles and subsequent resets are free. The covers reach all four sign combinations, a back-to-back change of operation and maximal unsigned products wrapping both accumulators. |
| `vec_dot_exec` | The 25-frame BMC and cover share seven assertions and eleven cover goals. The harness issues one legal `Zvdot4a8i` packed dot product (formerly `Zvqdotq`) to `vec_int_exec` with disjoint registers and fixed, distinguishable data. At the default VLEN 256, LMUL 1 and 2 use lengths 7 and 15. At VLEN 512 they use lengths 15 and 31. Restart is at element 1 or one element into the second register. An arbitrary mask or unmasked execution determines the exact write set. Each active word must be written once with all four bytes and the expected sum, without saturation. Covers include all seven encodings, a register crossing, restart in the second register, a mask hole and an empty write set. |
| `vec_int_exec_mask` | VLEN-128 production packed mask executor against independent bit truth tables for all eight operations and four aliases. A symbolic shared VRF with two-cycle reads includes every overlap, legal SEW/LMUL, zero and partial-beat vl, arbitrary vstart, prestart and tail preservation, exact writes and bounded completion. Depth-12 BMC and 24 completed-execution covers; scope and assumptions above |
| `vec_int_exec_mask_pair` | CI runs `pair_cover` at depth 24. The standalone `pair_bmc` at that depth is open. Both use VLEN 256 and a common byte-write VRF. The next instruction reads the first destination on the first idle issue opportunity with e8,m8, zero start, arbitrary opcode, destination, vs2 and legal VL. The assertions check both results, enabled bytes, untouched registers and completion by cycle 11 per operation. Pair witnesses require distinct operations and VL, including a two-beat result on either side of zero VL and a changed source bit consumed by XOR after four beats. `pair_cover` maps memories to registers with `memory_map -keepdc` so witness replay supports arrays with nonzero starting indices. |
| `vec_fp_contexts` | Two committed FP instruction owners interlock RAW/WAW/WAR hazards unless the executor qualifies rounded operand forwarding from a finished producer. They keep read/write masks live through ordered completion and publish each owner's accumulated flags precisely. Completion may coincide with the final actual write. Seven-bit ghost balances prove the six-bit pending-write counters count every reservation and actual write without wrap, including simultaneous allocation, reservation, write, finish, flags and completion. Assumes an initial reset, allocation only when the independent reference admits it, an allocation matching the prepared hazard query while owners remain live, a read/write union containing the destination mask, events naming live owners, writes consuming reserved credits and finish occurring once with no later reservation. Admission uses registered finish state; an empty owner completing on its finish edge becomes available after that edge. Reset may recur at any cycle. BMC checks 16 frames; SMT k-induction proves the properties without a time bound. The producer must reserve only with fewer than 63 writes pending for that owner before the edge, even when a write returns on the same edge. The proof takes this as an input contract. The 68-frame cover task has fourteen goals and reaches 63 consecutive reservations followed by a write that returns the same owner to 62, two live owners, each dependency block, qualified forwarding, completion on the final write, reuse of a completing owner, younger completion held behind older writes, simultaneous events and reset with both owners pending. Each task allows 300 seconds in both SBY and the runner. These tasks check the combinational hazard; `vec_unit` uses the registered conflict verdicts (`REGISTERED_HAZARD`), which `vec_fp_mem_overlap` and `vec_csr_pending` compose with the production queue |
| `vec_fp_forward` | A symbolic owner and beat prove rounded data identity through direct return forwarding, stored reads, allocation invalidation and synchronous reset. Other owners and beats cannot corrupt the selected beat. The producer must not return into an owner allocated on the same edge. BMC and covers use 12 frames; k-induction uses four. Six covers exercise direct and stored reads, another owner returning, replacement, concurrent allocation/return and reset. Each task allows 300 seconds; runs in Vector and floating-point 2 |
| `vec_fp_exclusive` | Port sharing and FP read-ahead exclude each other in `vec_unit` at VLEN 256 with both options enabled. For any program, stall, flush and memory traffic, induction shows that an FP instruction that joined a packed dot does not read ahead, that nothing issues beside an instruction that reads ahead, and that an FP instruction that did not join runs without integer, group, matrix or crypto work in the engine. The integer executor, register file, FP lanes and memory units have free outputs. The proof assumes the integer executor's contract, which `vec_int_idle` proves, and room in the queue for every arrival. It also assumes that a committed instruction carries the class recorded at dispatch, and `p_class` checks that each recorded class names at most one executor. A paired FP operation cannot be a divide or square root. On an iterative relaunch the FP executor owns the arithmetic ports alone. The matrix executor stays idle throughout FP ownership, including joins and iterative relaunches. Covers reach a matrix issue, a join, a dot beside a joined instruction, read-ahead and both reuse and disjoint launches with an outstanding tag. |
| `vec_int_idle` | At VLEN 128, 256 and 512, induction proves the integer executor drains its write tags before going idle, stays idle until issue and offers handoff only when busy. During product and reduction reads, the registered last-beat flag matches the current beat and its limit, including when a paired read pauses a multiply. Its registered idle output always matches the controller state and the pending write. Only stream instructions may replace a stream early. `vec_fixed_owner` checks this at the issue pins. The 14-frame base includes even the longest single-read reduction. The last read schedules a final write six to nine clocks later based on the vector and element widths. Two final reads cannot reserve the same cycle. The 256-bit covers reach a replacement, drain and both short and long reduction returns. |
| `vec_fp_due` | FP read-ahead registers a clock early that the operand registers will load the next group. Induction shows that this decode equals the position computed from the next state, group and pair of `vec_fp_exec`, for every instruction, stall and reset. The source tasks use VLEN 256. The hosted `test_vec_fp_512[vec_fp_due-prove]` replay runs the paired four-lane proof at VLEN 512. The paired proofs compare the next read request with entry to PRE or READ, including a denied grant during a scalar insert. Every configuration checks that each read-ahead request has another source group. The default, `unpaired_` and `bf16_` tasks use four lanes. They check both BF16 conversions on the general read-ahead path, including narrowing admission, row bounds and both address strides. Each proof checks the retry bit through a stall and the fresh tag and position at the next address. Nine covers per four-lane configuration reach a narrowing group crossing, a new request during refill and each way into, through and out of the load position. The two-lane proofs require at least two beats per group and exclude narrowing on this path, including while a retry waits for ADDRESS. Their cover retains all eight other goals. Only `unpaired_` disables port sharing. The `bf16_` and `lanes2_bf16_` tasks enable the BF16 extensions and disable dedicated BF16 read-ahead, which otherwise requires two lanes. `tests/test_vec_fp_options_mutations.py` checks these properties with planted faults. |
| `vec_fp_mem_overlap` | Composes production `vec_unit`, production two-context `vec_vmu` and production two-owner `vec_fp_contexts` (with the registered conflict verdicts `vec_unit` uses) at VLEN 128 over registers v8..v11 under arbitrary FP execution schedules, line-client backpressure and out-of-order memory replies. This target sets `FROST_VEC_SUM_UNIT=0` and requires an empty issue queue at descriptor launch (`count_q == 0 && !cpush_valid_q`). The `vec_fp_release` memory tasks check the same queue properties with source release and older arithmetic queued at launch. The production admission checks are in `vec_issue_admission` and `vec_unit_prepare`. Ten assertions prove that every live FP context exports its read and write masks into `vec_unit`'s arithmetic reservations, no `vec_vmu` load writes a register read or written by either live FP context (actual access), no `vec_vmu` store gathers a register written by either live FP context (actual access), write-eligible loads (excluding `vmu_wb_hold` early loads) and live stores stay disjoint from conflicting arithmetic reservations, registered `conflict_q[k]` matches `conflicts(...)` for every live owner, registered `vmu_hazard_q` matches the age-qualified live verdict (`older_load_mask` excluding younger loads plus `vmu_store_mask`, which equals raw VMU occupancy under this harness's empty-VIQ launch restriction) whenever the VIQ is non-empty, `pop_fp_exec` admits only conflict-free FP operations against those older loads and active stores when `vec_fp_contexts` is ready, and FP issues keep `non_grp_*_mask_q` clear so each owner releases independently. Depth-20 BMC (`abc bmc3`, 969.232 CPU seconds, 2,400-second allowance) and 24-frame coverage (300-second allowance) with five covers reaching WAR holds on older and younger FP sources, per-context release of a held load beside a remaining FP context, disjoint load execution beside two live FP contexts, and a third FP blocked by `vmu_hazard_q`. A negative mutation (`tests/test_vec_fp_mem_overlap_mutations.py::test_vec_fp_mem_overlap_rejects_dropped_fp_read_mask`, 600-second allowance) drops `eng_rd_mask` and removes `p_fp_masks_in_arith_res`. Only the mutation holds a reader of v8 open and offers loads of v8 to a ready client. It checks from frame 17 with every transition from reset and requires a waveform for a failure of `p_no_vmu_load_write_fp_rw`. `queue_bmc`, `queue_cover` and `queue_cover_release` let a retired span enter the second retired descriptor entry behind a waiting one, as admission allows (the `vec_unit_prepare` admission proofs check that capacity), so older FP work, two queued descriptors and both memory contexts overlap. The ten assertions then cover both entries, and two more check the summaries the head and the off-head read path consume: a store keeps `older_vec_store_busy_q` set from retirement until its write is acknowledged, and a load that has not yet written a watched register keeps an off-head read of that register blocked (`backend_vload_live`, its one-cycle copy or `backend_wr_mask_q`). Seven more covers reach two queued descriptors beside two live FP contexts with the second load naming a live FP register, a load promoted from the second entry and held only by FP sources (tracked per VMU context under `EARLY_LOAD=1`), release of that same promoted load's WAR hold beside a remaining FP context, a store or a load in the second entry behind the other kind for two cycles, a store the memory unit accepted beside its load waiting for the load's write while an FP context is live, and the older-store summary held by a store that only the memory unit's posted-store record still holds. Depth-20 BMC (9,600-second allowance) and 28-frame coverage split across `queue_cover` (the other 11 covers, 1,140-second allowance) and `queue_cover_release` (`c_q_promoted_war_release` with `skip 17` and all transitions from reset preserved, 720-second allowance). `tests/test_vec_fp_mem_overlap_mutations.py` also plants three second-entry bugs, each with a 360-second allowance, that must fail with a named assertion and a VCD trace: a store in the second entry missing from the older-store summary (`p_q_store_summary`), a load there missing from the off-head pending flag (`p_q_load_summary`), and an arithmetic check of the newest entry instead of the one the memory unit is offered, which lets a waiting load or store launch over live FP registers (`p_reservations_disjoint`). The last runs a second time with that assertion removed, when a memory access must use a register a live FP context has not finished with (`p_no_vmu_load_write_fp_rw` or `p_no_vmu_store_read_fp_wr`). `tests/test_vec_vmu_fwd_mutations.py` plants a load-to-store forwarding exemption granted by dropping the live load's report, which the reservation rule must reject in `queue_bmc` |
| `vec_vtype_tracker` | A surviving vector allocation predicts a clear vstart through delayed architectural reload, including checkpoints saved while vtype is unknown. The check covers configuration, arithmetic, floating point, cryptographic element groups, vector-to-scalar moves, loads and stores. With a known vtype, the restart indication must also preserve nonzero values across idle cycles, architectural reload and restore of a watched checkpoint. A later retiring CSR supersedes the prediction; full flush discards it, and partial recovery restores the saved ownership. The tracked vtype follows its rule in every cycle: reset, a full flush and a retiring CSR make it unknown; vsetvli and vsetivli install the vtype of their immediate, compared with the specification's rule (vill for a reserved setting or a SEW above LMUL * 64); vsetvl makes it unknown; any other cycle keeps a known vtype; an unknown vtype reloads the architectural vtype exactly when the last three cycles had no reset and no configuration instruction allocating or in flight, and none is in flight now; and a restore returns the vtype that its checkpoint's allocation produced, for one arbitrary watched checkpoint. Assumes an initial reset, no allocation during reset/recovery/CSR retirement, no checkpoint save during recovery, a checkpoint save only while slot 1 allocates (bundles dispatch whole; the core asserts it), restore only of a checkpoint saved since the last full flush, and no restore during reset, a full flush or an architectural reload. Architectural values and the delayed configuration indication are otherwise free. Bounded to 12 frames, and unbounded by property-directed reachability; covers reach reload with older nonzero architectural vstart, checkpoint restore and later CSR retirement, a legal and a vill immediate configuration, a known vtype held, a register-form configuration reloaded with a different vtype, a restore that makes the vtype known, and a branch checkpoint restoring a nonzero restart indication over a predicted clear |
| `vec_lmul_legality_equiv` | The combinational `bmc` checks `vec_arith_legality` with the ROB head's group alignment check against `vector_arith_illegal` for every instruction and vtype at VLEN 128, 256 and 512. This includes floating point, crypto geometry and packed dot bounds for arbitrary `vl` and `vstart`. Given slot 1's legality, dispatch with VECTOR=1 must apply the arithmetic rule (also for VTOF), vill for VTOX and the restart restrictions for every operation and restart flag. Carry-less multiply, whole moves and packed dots permit element restart. Scalar inserts require a zero index. Crypto groups require multiples of four. Scalar extraction ignores the index, while population count and first-set reject a nonzero index. The `prove` task checks the registered legality and restart classes at ready against the current instruction and vtype, using the sampled restart index for packed dots. The queue must keep an unpopped, unflushed head and the tracker must keep a known vtype without allocation or flush. The core checks the live index at allocation. The `cover` task reaches ready legal and illegal results. Equivalence is relative to the reference function. |
| `vec_hold_rows` | Range-ordering holds against the vector memory table, driven by a ghost program with two allocations a cycle, flush tag rollback, and retirement only as the head passes. A flushed table entry is freed on the flush edge or the next. Table ranges are fixed once published and can change after reuse. Scalar addresses are written once with full symbolic physical widths and upper PPNs, without any no-wrap exclusion (covering top-of-address-space wrap overlap via `c_pa_wrap_overlap`), and the starting sequence can place tags near wrap. An older live table entry holds a scalar entry when the vector range or scalar address is unknown, the ranges share a byte, or the scalar entry is atomic. Cache-block entries use their aligned 64-byte block. A settled hold always has such a cause. Once every vector entry is free, every hold is released. Eventual memory completion requires environment fairness. `vhold_lq_bmc` and `vhold_lq_bmc_cover` run to depth 8 with the load queue's address-update port, `vhold_sq_bmc`, `vhold_sq_cursor_bmc`, `vhold_sq_bmc_cover`, and `vhold_sq_cursor_bmc_cover` run to depth 9 with the store queue's per-entry addresses, and `vhold_lq_cover`, `cover`, and `vhold_sq_cursor_cover` retain their 16-frame cover depth. Both cover slot-2 allocation behind a table entry, free and reallocation, table range reuse, settled post-reuse release (`c_range_reuse_settled_release`), unknown-to-known release, tag wrap, a retired table entry, a flush-cleanup entry that overlaps a settled scalar entry without holding it, and a scalar allocation during cleanup. Both cleanup witnesses forbid head advancement on any rollback edge in their traces. The store-queue cover also isolates a hold from a single neighboring sector within a scalar cache block. `vhold_sq_new_idx16_prove` and `vhold_sq_new_idx16_cover` prove and witness the 16-entry store-queue new-index update unboundedly; per-task solver limits live in `formal/vec_hold_rows.sby` and `tests/test_run_formal.py`. NC/IO classification is latched with scalar address updates and conservatively holds only older vector entries, with covers for differing alias PPNs, address maturation and younger-only release. Property-only guards retain three assertions and 15 LQ / 16 SQ covers |
| `vec_hold_reuse` | CI runs the load, direct store and cursor store covers at depth 16. All three standalone BMCs at that depth are open. For the direct and cursor store paths, the `_bmc_d11` and `_cover_d11` tasks check three assertions and reach 17 covers per path through step 10. Under the lifecycle and range contracts, `c_late_changed_release` follows a rollback at the head, cleanup on the last permitted edge and next-edge allocation of the same slot. A settled younger access to the old page misses the new range and is released. |
| `vec_sector` | Cached page-bounded FF and stride-two loads, with 17 unbounded control/byte-enable assertions and a 90-frame byte-value check per mode. Independent invariant proofs certify the composition; five covers per mode witness completion and first/later faults. See [sector proof scope](#sector-proof-scope) for the fixed scenario and cancellation boundary |
| `vec_vmu` | A 193-byte read crossing seven sectors: request order and count, first-request latency, identity conservation, pipeline stage ordering, completion after every sector response (`o_done` mutually exclusive with `o_idle`/`i_cmd_valid` and returning to `o_idle` on the next edge), request stability under backpressure, and stage A/M/L register stability when downstream stages, the selected slot or the request-queue entry are full. `bmc` and `cover_bmc` run the aligned command (`i_page_offset = 0`) to 27 frames (completing at frame 24 and returning to idle at 25) and `cover` retains its 90-frame depth, all under the same `-D VEC_VMU_PROOF` define without cover-only schedules, covering completion, full-slot occupancy, all six identities live (`c_six_live`), back-to-back load requests (`c_consec_loads`), `o_done` return to idle (`c_done_enters_idle`), and request backpressure (`c_req_stall_reached`). `misaligned_bmc` (`-D VEC_VMU_MISALIGNED`) runs the same 193-byte read at `i_page_offset = 1` through 34 frames to prove partial first-sector and multi-beat writeback under arbitrary response order and request stalls. Both BMCs use CaDiCaL (`abc bmc3 -c`) with arbitrary initial values on registers that load the constant descriptor and on the unused store datapath. Masked byte data and other widths are checked by `vec_vmu_ctx` and the unit bench. |
| `vec_vmu_short` | Compare the combinational selector on a free descriptor during reset with an independent byte count and alignment check. Compare the mask expansion with the original variable index at every frame. One retired contiguous load that starts in L, checked from reset for 18 frames at each VLEN. The six BMC and cover tasks allow 420 seconds each. The first offer is two clocks after acceptance for a nonempty mask. The client grants by frame 5 and replies by frame 8. A held write can proceed at frame 9. The checker compares the prepared register window with the ordinary address equations, checks each enabled byte once and requires the matching VMT release. Covers include an empty mask, the upper half at v0 and a stalled full sector. |
| `vec_vmu_writeback` | Two independent checks of retired 16-byte loads at VLEN 128 from reset through drain in 28 frames. The first varies the reply order, data, destinations and hold durations of two loads. The second gives a third load a context on the cycle of its completion pulse. The third reply precedes the remaining older reply. The new load must wait only if it overlaps the surviving destination. Twenty-eight assertions check requests, writeback, wait events, completion and VMT release one cycle after the final write. Eight covers include both reuse directions with and without overlap. No stores, response faults or split sectors. |
| `vec_vmu_ctx` | The memory unit's two instruction contexts and its posted-store record against a ghost of three commands in program order (two in `route_v512_bmc`), at VLEN 128 and 512. Each command is a byte-element load or store of a one- or two-register group from v8..v15: a whole register, two registers, a span with a nonzero first element, or one that starts in the group's second register, under an arbitrary active mask, so sectors may be partly or wholly inactive. It sits at one of eight page offsets (three cross into a second page) on one of two pages, is either a retired span or a command that must run alone, and has VMT segments that cover exactly its sectors; at VLEN 512 one register spans two or three sectors. The caller holds a command for an arbitrary time; the line client stalls requests and answers any outstanding identity at any time, with no fairness assumption. The production port-4 arbiter grants the VRF read port, with free requests and reads on its other two ports; `ctx_fast_bmc` instead leaves the grant free on every cycle, which checks the unit's registered read gate on its own. Requests are attributed by order: each command's active sectors ascending, then the next command's. `early_bmc` checks identity conservation, request order and kind, one completion per command after its last request and response with its VMT release, a VMT release only after the edge that took the command's last acknowledgement, the owner of every valid identity and queued request (a live context or the record, and the command that made the request), that every live command is held by exactly one context or the record, two contexts plus a record that holds only retired stores, that a command which must run alone starts in an empty unit, idle and store-busy outputs, the reported load registers, and the ordering contract: no request to a sector of an older live store or of the record, no store request to a sector of an older live load, no store request carrying a byte of an older load sector that has not answered, no younger load writing a register an older load owns, and no load write of a register an older live store has not finished reading. A load writes no register after its release flag has dropped, even if the flag rises again (`p_write_before_release`), and a context that takes a command has no register write of its last command left (`p_accept_after_last_write`). Load-to-store forwarding is checked from the interface, byte by byte: a store sector reads a register only after every older load sector with a byte of that register in the sector's VRF window has answered and every older load write of those bytes has landed, none on the read's edge or later (`p_gather_after_pending_write`), never beside a live serial load (`p_serial_producer`), and, while no other owner keeps the port, on the cycle after the last write still to come from an older load identity whose registers include the one read and whose 32-byte window meets the sector's (`p_fwd_progress`, against the identities the ghost attributes to the load; like the unit, it ignores where the windows are cut to the commands' bytes). `route_bmc` and `route_v512_bmc` add a watched byte of one load command, which must reach its register with the data its sector's response carried, and a watched byte of a later store that reads that register through a one-byte VRF model (read-first on a write's edge), which must reach the store's request with the same data (`p_fwd_route_data`). In the ordered routing models the watched load owns its destination exclusively while live. The overwrite program enables early loads, so two loads can own the watched register at once. For every write to that byte, `p_route_writer` then checks that the writing context names the oldest owning command. Both writes update the register model. Only the watched load's own write is compared to its response. `err_fast_bmc` lets responses carry an error: the other assertions hold until it, and from its edge no request, VRF read or write, completion or VMT release follows and `o_fatal_addr` names the failing sector. `ctx_cover` reaches two live commands, a third command in a context a completed one freed, overlapping loads, a later command's request while an older store waits for its acknowledgements, four outstanding identities, a response for a younger command while an older one waits, both contexts draining on one edge and both request-queue entries full, and, for forwarding and the record, a store waiting beside its load, a read on the cycle after the load's write, a read after the load's second sector answered first, a read while the load sector of the register's other bytes has not answered, a store request offered two edges and accepted three edges after the load's last write of its register, the byte delivered with the store accepted before the load's response, a move on the capture edge, a deferred move beside a new load, a move with the last request queued while a new command takes the freed context, the record and a context draining on one edge, a serial store that captures while the record is free and completes from its context, a serial command waiting only for the record, a forwarded store waiting for a record of the same sector, the next load accepted on the edge after the store's capture, and a retired store waiting for a serial load of its registers. `v512_cover` reaches the forwarding covers, including that read beside the other bytes' outstanding sector, and a move at VLEN 512; `err_cover` reaches a load-sector error while a forwarded store waits and an acknowledgement error on a record-owned identity. CI runs `route_bmc`, `route_v512_bmc`, `v512_bmc`, `v512_cover` and `err_cover` with all three memory options off. The `early_cover` task enables only `EARLY_LOAD`. The 34 goals in `ctx_fast_cover` and the three 18-frame CI safety tasks `early_bmc`, `ctx_fast_bmc` and `err_fast_bmc` use `EARLY_LOAD`, `FAST_TURN` and `STRIDE_SPAN` together. The byte commands do not exercise stride-8 addressing. The caller can hold back a retired load's writes from acceptance to any later time. Loads may share destinations, but a load writes no register an older load owns (`p_load_write_order`), and a held load writes nothing (`p_held_load_silent`). A load owns its registers until its release flag drops. With all three options enabled, the context and free-grant BMCs check 37 assertions and the error BMC checks 41. These include `p_write_before_done` and `p_one_completion`. A context cannot complete in the cycle its own write lands. Only one context or the posted-store record can complete per cycle. Routing retains 41 assertions. With the options off, the wide context check has 33 assertions, the error check 37 and routing 38. BMC depth is 18 at VLEN 128 and 16 for routing, and 16 at VLEN 512 and 15 for routing. The covers have depth 40. They use eager presentation, no other port owner and zero data, with request stalls and response order free. The 28 ordered cases in `ctx_cover` run with all three switches off. The 34 covers of `ctx_fast_cover` include those cases, a last-write release, same-cycle reuse of a done context, a released load waiting for the other context and the three cases of `early_cover`. Those three reach two live loads into one register, the younger one answered first and its completion. A covered completion can fall beyond the BMC bound. `test_early_load_write_order` checks the writes through completion in simulation. The two error and eight wide forwarding covers run separately. The ordered comparisons `ctx_bmc`, `ctx_grant_bmc` and `err_bmc` are available by explicit target. The mutation tests use the ordered context and error models for faults such as a violation of `p_loads_disjoint`. Five 600-second planted bugs in `tests/test_vec_vmu_mutations.py` must fail a named property with a trace: a load sharing a live load's destination group (`p_loads_disjoint`), two completions on one edge (`p_idle_empty`, or the store-busy or load-mask output it leaves stale), completion once the requests are issued (`p_done_drained`), a load beside a live store of the same sector (`p_after_older_store`) and a store beside a live load of the same sector (`p_store_after_older_load`) |
| `vec_vmu_fwd_idle` | Vector-idle inertness of load-to-store forwarding: two memory units, one built with forwarding and the posted-store record and one without, share every input while no command is ever presented, so no request leaves and no response arrives; fatal stops, read grants and data, request readiness and the idle command fields stay arbitrary. On every cycle after reset the units show the same status, completion, ownership, read, write, request and fatal outputs, and the same addresses, data, identities and indices on each of those whose valid is set (`p_idle_outputs`). `prove` is unbounded (PDR, 300 seconds); `cover` reaches the comparison while idle and after a fatal stop (120 seconds). A forwarding build whose record starts valid must fail `p_idle_outputs` |
| `vec_head_mmu` | A two-page four-element load with successful translation or a page-one fault: responses echo the accepted request VPN, no descriptor before both distinct pages have responded, one CDB completion and one descriptor per instruction, the page-fault cause on a faulting completion, normal launch at retirement, every commit of the instruction consumed by that launch, partial launch bounded below the faulting element, older-store drain, the registered interrupt shield, and the pending head-fault flag (`o_vmem_head_fault` high on faulting completions and low on non-faulting completions and retirement wait). The commit arrives at least two cycles after the CDB accepts the completion (the registered CDB and the registered commit bus); `vec_unit` clears the head's vector memory flag one cycle after that acceptance through `vhead_cdb_done_q`, and the harness allows either the acceptance-edge clear or the registered one-cycle-later clear (N or N+1). Bounded to 48 frames (`bmc`) with 90-frame covers (`cover`) including separate earliest commits for the two clear schedules. Each witness checks the actual head flag on the cycle before commit. `stride_bmc` (no page fault), `stride_fault_e0_bmc` (element-0 page-0/1 faults), `stride_fault_e2_bmc` (element-2 page-2 fault) and `stride_cover` run a three-element strided load or store at VLEN 128, and `index_bmc` (uninterrupted, no page fault), `index_fault_e0_bmc` (uninterrupted, element-0 page-0/1 faults), `index_fault_e2_bmc` (uninterrupted, element-2 page-2 fault), `index_irq_bmc` (mid-run interrupt pause and flush to idle), `index_irq_resume_bmc` (mid-run interrupt withdrawal and resume) and `index_cover` run an ordered or unordered indexed load or store whose index register gives the same elements; the elements straddle and share three pages, with any one page faulting and the base tagged under either pointer-masking length, a walker that answers in the next cycle and a memory unit that completes an element in the cycle after its launch: walks request the masked page numbers, elements 1 and 2 take page 0x401 from the translation reuse table so a full run makes exactly three walks, each element's descriptor covers that element alone in element order after its pages have been translated in this attempt and older stores have drained, under the shield, one at a time, with the shield dropping between completed elements and advertising the next element as `vstart`; when an interrupt is armed at a boundary, admission pauses with `vstart` equal to the next element, a flush returns cleanly to idle, and a withdrawn interrupt resumes the run; the completion follows exactly the elements before the faulting one, with the load/store page-fault cause, that element as `vstart` and its address (or the next page's base) as `xtval`; loads report each register write; no range is written and retirement frees the entry. Any cached element response can also fail, including either sector of a split element. An upper-sector error reports the sector base, including `0x401800` for the split within one page. The checks count only successful elements toward the written prefix, require the shield to stay up on failure and check the access-fault cause, address and restart index. All ten tasks run 60 frames, enough for the run to retire; the indexed tasks fix pointer masking off, while the strided ones cover pointer masking alongside the between-element shield drop and `vstart` sideband. `uncached_bmc` (normal), `uncached_fault_bmc` (misalignment and element-1 bus error / FoF trim), `uncached_irq_bmc` (mid-run interrupt stop), `uncached_seg_bmc` (segment normal), `uncached_seg_fault_bmc` (segment misalignment and bus error), `uncached_seg_irq_bmc` (segment mid-run interrupt stop) and `uncached_cover` run a two-element unit-stride, strided, fault-only-first, or two-field segment load or store at VLEN 128 targeting low BRAM or MMIO, with optional misalignment, element-1 bus error, or mid-run interrupt stop, and an unconstrained per-cycle grant-allow signal so the environment can withhold the registered port grant arbitrarily: every beat follows older-store drain, a full cycle of settled head shield, and a registered bus-hold/grant handshake, flies alone with exact element/field address and width order, never emits a cached VMU descriptor or VMT range, never carries the NC/IO page bit (these tasks run untranslated), reports alignment faults with exact `vstart` and `xtval`, reports bus-error faults with exact cause, `vstart`, and VRF write count (bus-error `xtval` is checked in the `vec_head_mmu_v*` unit bench; fault-only-first element 1 instead trims `vl`), and pauses with `vstart = 1` and suppresses later launches on a mid-run interrupt flush. `uncached_cover` also reaches a beat launched after a withheld grant. `uncached_bmc`, `uncached_fault_bmc` and `uncached_irq_bmc` cover unit-stride, strided and fault-only-first forms to 36 frames; `uncached_seg_bmc`, `uncached_seg_fault_bmc` and `uncached_seg_irq_bmc` cover two-field segments to 44 frames; `uncached_cover` covers all forms to 44 frames. `run_hold_prove` is an unbounded depth-2 proof from arbitrary state with all inputs free: an inductive structural invariant restricts `run_started_q` to the run-path states (`run_q && !has_p0_only_elems_q`), `idx_vrf_cap_q` to `HM_RUN_IDX_CAP`, and `HM_PREPARED` to a saved arm or seek state with a matching `run_q`; across every run-path state (no selected subset), once `run_started_q` is set, `!head_matches_q` without reset, `flush_q`, or `fatal_q` holds every non-response run state (element seek, indexed prep with single-capture `idx_vrf_q`, address/split, per-page checks/walk request/walk evaluation, arm/settle/launch, uncached read/pre, trim, and fault arm/settle) together with `run_started_q`, `shield_q`, `unc_bus_hold_q`, and in-progress datapath registers while suppressing new publications and VRF reads, keeps already-accepted-work states (`HM_WALK_WAIT_P0/P1`, `HM_RUN_WAIT`, `HM_RUN_UNC_WAIT`, `HM_RUN_UNC_WB`) and post-run states (`HM_CDB_OK`, `HM_CDB_FAULT`, `HM_WAIT_RETIRE`, `HM_WAIT_TRAP`) responding only to accepted work without abandoning to `HM_IDLE`, cleanly abandons pre-start settle/launch/uncached states and holds pre-start walk requests on `!head_matches_q` (unpublished preparation instead cancels to `HM_IDLE`), and proves that `fault_pending_q` inductively tracks `HM_CDB_FAULT`/`HM_WAIT_TRAP` and gates `o_vmem_head_fault`. A second inductive invariant follows each page's leaf class from the walk response it consumed, or from its Bare check, to the beat: `o_unc_req_pbmt` is high exactly when the page that supplies the beat's address is mapped NC or IO, for either page of a segment. Preparation cancellation and parking in `HM_PREPARED` apply only before a run starts, so neither can release a held run; parked preparation keeps the shield and fault flag low, span admission (`i_span_admit`) releases only a held cached span, and cancellation returns to idle; the parking properties cover states whose saved resume state is an arm or seek state, which the resume-domain property keeps invariant. The same structural invariant proves that the tile span flag is clear once a run starts. A failed tile span goes to private restart before it can park. That transition keeps preparation active and the shield, fault and run-started flags clear. The task guards 40 assertions and no covers. `run_hold_cover` (40 frames, with all 40 `run_hold_prove` assertions active and no assumption keeping the head matched or forbidding flushes) starts a translated indexed load with two active elements across v16 and v17 (e32,m2, `vstart=3`, `vl=5`) and witnesses, after element 3 completes, holds in `HM_RUN_LAUNCH` (from `HM_RUN_ARM`), `HM_CHECK_P0`, and `HM_RUN_IDX_CAP` (with `idx_vrf_cap_q` retaining the captured index word across a cycle where `i_vrf_read_data` changes to a distinct stale value), walk (`HM_WALK_WAIT_P0`) and VMU (`HM_RUN_WAIT`) responses consumed during a mismatch, resume on head rematch through element-4 launch, CDB completion and retirement without any flush, and flush cancellation back to `HM_IDLE` during a hold, both generally and specifically while `HM_RUN_IDX_CAP` holds with `idx_vrf_cap_q` set. Five planted bugs must fail `run_hold_prove` checked as a depth-3 bounded search from an unrestricted state and produce a witness: a launch that advances without its head, preparation cancellation or parking without the started-run guard, an index word recaptured while held, and a store-data read while held. The older-store drain before every translated walk can last any number of cycles, so every later state can occur at almost any frame of a bounded check. Helper invariants state the registers of each reachable state, including the held index register and its group offset, the reuse table entries, its next victim and each registered page lookup: `span_lemma_prove`, `stride_lemma_prove` and `index_lemma_prove` prove them, with the task properties, by induction at depth 4 (44, 75 and 75 assertions with 4, 3 and 6 covers) under the span environment and the most general strided and indexed environments (every fault page and, for the indexed form, every interrupt mode). Each induction also proves that ordinary accesses keep tile mode and span eligibility clear, with the tile decode clear after admission. `bmc`, `cover` and the strided and indexed bounded and cover tasks assume only the original helper invariants, with unchanged depths, properties and environments. `cover`, `stride_cover` and `index_cover` also reach a completion after a page check held 24 cycles by the drain. Three planted bugs check both directions: a walk before the drain fails the strided invariants, and a wrong fault `vstart` output or a partial launch past page 0 fails `stride_fault_e0_bmc` or `bmc` with the invariants assumed. The bounded cached, strided/indexed and uncached tasks respectively guard 15, 28 and 28 assertions and retain their 4, 3/6 and 7 covers; `cover`, `stride_cover` and `index_cover` have 5, 4 and 7. `page_reuse_prove` and `page_reuse_cover` check all four slots of `vec_page_reuse` with arbitrary inputs after reset. Induction at depth 3 tracks a watched VPN, frame and both rights through every fill, lookup, hold and clear. Every valid entry and registered hit must originate in a matching fill since the last clear. The proof checks uniqueness, replacement, access rights, lookup against the table before the edge, stable saved payloads and clear priority. The 10-frame cover reaches two hits with all four entries live, an evicted copy and a clear racing a fill. Both tasks guard 14 assertions and 4 covers. `reuse_rules_prove` checks 12 assertions at depth 2 from arbitrary state under the shared component assumptions. The read grant is given, with no preparation, older vector store, configuration commit, pending trim or partial flush. It checks the two permissions, live owner and matching response, clear and fill priority, canonical hits, drain before a missed page requests a walk, and restart of both pages after an invalidation before a run element arms, including a head mismatch hold. Two bounded runs at VLEN 128 exercise the table in the head. `reuse_evict_bmc` (58 frames, 2340 seconds) and `reuse_evict_cover` (68 frames) run an indexed load or store with next-cycle replies. The middle element either hits or fills two further pages, so that the third element replaces its second page's entry with the fifth fill and uses its saved copy. Any of the three original pages can fault. `reuse_inval_bmc` (40 frames) and `reuse_inval_cover` (50 frames) run a two-element strided load or store whose second element takes its page from the table, with a walker that may hold a request for a cycle and answers one or two cycles after accepting it, and one invalidation at any cycle that discards the walk in flight (`reuse_rules_prove` covers any sequence of invalidations, one transition at a time). In both the memory unit completes an element in the cycle after its launch, and: every entry holds a page answered without a fault since the last invalidation, with that page's frame; an element arms only when each of its pages was so answered and no invalidation arrives as it arms; elements launch one at a time, in order, before any faulting element, with each page's own frame; and the completion reports the first page fault or cached element response error exactly. Each guards 9 assertions. The eviction run covers retirement, a page-0 hit with no walk, the launch that reads the evicted entry's copy and a fault (4 covers), and the invalidation run covers retirement, the hit, and invalidation in a page-0 check holding a hit, in a page-0 walk wait, in a page-1 phase and in the arm, each then retiring (6 covers). Four planted bugs must fail with a trace: a table that ignores invalidation fails `p_inval_drops`, a page-1 hit read through the entry it was looked up in fails `p_reuse_frames` in `reuse_evict_bmc`, and a page-1 hit taken before the canonicality check fails `p_take1_checked`, and an invalidation ignored during a head-mismatch hold fails `p_stale_mark`. Per-task solver limits live in `formal/vec_head_mmu.sby`, `tests/test_run_formal.py`, and `tests/fixtures/ci_formal_budgets/` |
| `vec_head_pbmt` | At VLEN 256 with `STRIDE_SPAN=1`, `prove` checks all 40 run-hold and page-class assertions by depth-2 induction with free inputs. From reset, `cover` follows a stride-eight word load through an Sv39 walk to low BRAM. The first element issues at the translated address with `o_unc_req_pbmt` set for both NC and IO leaves in separate traces within 40 frames. |
| `vec_head_mmu_pm` | The head translation unit at VLEN 128 under pointer masking, observed only through its ports. The aligned tasks fix a unit-stride, strided or masked fault-only-first load of four 32-bit elements at a symbolic tagged base and stride (4-byte aligned), `i_pm_mode` assumed to be PMLEN 7 or PMLEN 16, translation on (sign extension) or off (zero extension), a symbolic mask, a symbolic refused page and a leaf that targets cached DDR or a device. `i_int_take_armed` is free in every cycle. The walker, the vector unit and the uncached port answer only accepted requests. Three assertions check that a reported fault address is the `pm_tval` transform of one of the four element addresses, every walk request names the page of such a transform and every uncached request uses that transform's physical address (the leaf's frame and the transform's page offset under translation). A walk request omits the tag bits, so an address left untransformed on the first or second page shows in the address a fault reports. `pm_span_bmc` is bounded to 20 frames and `pm_span_cover` to 28. The cover witnesses a first-page fault with a tagged base, a second-page fault at each pointer-masking length with translation and one without it, a walk request for the second page, uncached requests with and without translation, and on the strided and fault-only-first forms a first-element fault with translation and an uncached request without it. The aligned tasks guard 3 assertions and 9 covers. The separate 34-frame pair checks the exact faulting byte and fault-only-first retirement for unaligned words, as described below. |
| `vec_scalar_boundary` | Production LQ, precise SQ and VMT with a concrete older retired vector owner and nondeterministically delayed completion. The scalar NC alias and device address have PPNs distinct from the cached vector range; neither request may issue before vector completion, including the address-update edge. The disjoint cached and younger-vector covers require a live vector owner with a known range at scalar issue. The owner has retired in the disjoint case and has yet to retire in the younger-vector case. Both covers exclude vector completion on the issue edge. Eight 28-frame tasks (`vscalar_{nc,io,cached,younger}_{bmc,cover}`) and four 30-frame tasks with two older retired owners that complete in either order (`vscalar_two_{nc,io}_{bmc,cover}`), with no response-fairness assumptions; NC/IO tasks guard four assertions and three covers, the two-owner tasks add a fourth cover after only one owner completes, and controls guard two assertions and two covers, plus missing-MMIO-term mutations. Component-local formal environments are disabled; only the composed harness supplies assumptions and properties |
| `vec_pmu` | Unbounded induction checks reset, all 16 observer bits, pulse alignment and descriptor, port and dependency priority against queue handshakes at VLEN 256. Engine, VMU and head outputs are arbitrary. No assumptions. |
| `vec_issue_admission` | Seven assertions use unbounded induction to check disjoint group issue while one older retired descriptor waits, cancellation, progress for both issue and memory acceptance, and the empty-queue credit after the final issue. Six covers reach independent issue beside a waiting load and a waiting store, an alias stall, cancellation, memory progress and the final issue credit. The VIQ and descriptor queues run from reset. The memory unit, head and arithmetic engine can stall independently. Induction uses four frames and coverage uses twenty-four. `prove` and `cover` build the unit with `FROST_VEC_EARLY_LOAD=0`. `early_prove` and `early_cover` build the unit with `FROST_VEC_EARLY_LOAD=1` and add ten assertions and three covers. From the launch, acceptance and issue pulses alone they count the queued arithmetic that is older than each waiting descriptor and each memory context. While the queue has never overflowed, the unit's delayed counts equal these. Older arithmetic can issue past a waiting descriptor, and younger arithmetic passes one only by the group rule. A store or serial load enters after all older arithmetic. A retired load holds its register writes from acceptance through the last older issue and any overlap with registered arithmetic reservations. Each held context must release on the first eligible edge unless it takes a new command. The release cover follows one held load through an older issue and its own release. The issue verdict leaves out exactly the loads that are younger than the queue head. Every task and its covers assume only reset: instruction words, `vl`, vtype, `vstart` and operands are free, and the head, memory unit and engine are cut points with free outputs. |
| `vec_head_admission` | Retained ordinary load/store decode and checked span addresses: fourteen assertions prove ordinary-form legality matches full decode, the saved resume states, scalar base and stride register selection, the captured tile bit and element width, both cache entries, each hit and the registered address equations for warm and newly decoded spans by unbounded induction with arbitrary inputs. Five covers reach load and store hits, an aligned operand change, a misaligned group miss and address capture on a cold decode. The overlap tasks retain all sixteen preparation assertions and add ten checks for cached decode, registered head ownership, fresh epochs, operand and decode progress, the reserved range and credit, the settled shield, and retirement within seven ready cycles from the operand read for warm and cold Bare spans. Sixteen covers reach cached loads and stores, cancellation and retry, and reservation and retirement beside older work for both a cold and a warm span. Decode induction uses five frames and descriptor coverage twenty-five; overlap BMC uses forty frames and coverage fifty-five. No decoded descriptor or address helper is assumed. The decode tasks assume only reset: the instruction word, vtype, `vl`, `vstart`, operands, flushes and tag reuse are free, and an independent reference decode checks every ordinary form across the SEW, LMUL and register-alignment space. The overlap tasks are deliberately narrow: one head at tag 3 runs `vle32.v v8,(a0)` or `vse32.v v8,(a0)` with `vl` 4, e32/m1, `vstart` 0 and one base value per translation mode (`0x80000100` Bare, `0x400100` translated). Older-store and backend completion, the timing of walk replies and their fault and cache-attribute choice stay free, but every reply carries one PPN (`0x80000`), level 0 and read, write and dirty non-user permissions, and a full flush is free only until the CDB completion. The VRF read grant and prepare enable are always on, the vector memory unit never reports completion or a fatal error, and the uncached port is never ready and never responds. They establish ownership, epoch, credit and retirement timing for that one span shape; cached and fresh decode and address equality for every other form rest on the decode tasks and on the simulation assertion that a cached decode equals the fresh one. `overlap_bmc` is the longest of the four tasks (forty frames, a one-hour limit in `formal/vec_head_admission.sby`), and these restrictions are assumptions in the head's proof blocks in `vec_head_mmu.sv`, so widening them means editing that RTL file. `tests/test_vec_admission_environment.py` compares the complete assumption list of each environment, with the process and every `if` condition each assumption sits under, against the one it records. It fails when an environment gains, loses or changes an assumption or one of those conditions, or when an assumption moves under `else`, `case` or a loop, which it does not follow. It does not expand the preprocessor or tokenize like the tools. It evaluates `ifdef`, `ifndef`, `elsif`, `else` and `endif` against each task's defines and the `FORMAL` and `YOSYS` macros that `read -formal` defines, and it fails on a directive that shares its line with other text or lacks its one name, on any `define`, `undef`, `include` or macro use in the active text of the file it reads, and on a macro that the file tests and a file read before it defines or undefines, since the frontends carry a `define` on to the files after it. It also fails on text the tools may split into tokens differently: an escaped identifier, a control character other than tab or newline, or a comment with `translate_off` or `translate_on`. A script line that sets defines outside a read, or a read command with an option other than `-formal`, `-sv`, `-D`, `-G`, `--top`, `--single-unit` or `--blackboxed-module`, fails too. An assumption counts only in the top module that the task's script elaborates (`vec_head_mmu` for the head tasks, `vec_unit` for the issue task): one in another module, or in a checker, interface, program, class or package, fails the read, because it may never reach the proof. The file may hold only modules, one definition of the top, and other modules only if the top instantiates them (`vec_page_reuse` is one). Every branch of a conditional must open and close its own blocks, so a directive cannot move a block or module boundary under other defines. A guard or an assumption cannot be added or removed behind any of these. It also checks that this row quotes the recorded tag, `vl`, vtype, `vstart`, base values, PPN, level and instruction words, so this description changes with the environment. |
| `vec_head_prepare` | Unpublished preparation with delayed older-store acknowledgements, independently owned walk responses, arbitrary span admission, cancellation and same-VPN retry. Sixteen assertions check private metadata/faults, no VRF read, store-safe walks, head/epoch ownership, drain before epoch reuse, consumed fresh responses, inert obsolete responses, and that only a fault-free cached span arms before the older backend drains. Nine covers include bare/translated overlap, prepared faults, an admitted arm beside busy older work, cancellation with an old reply, retirement and uncached fallback. BMC depth 40; coverage depth 55 (per-task limits live in `formal/vec_head_prepare.sby` and `tests/test_run_formal.py`). The six direct-bound tasks run with them (see below). The store-guard, prepared-fault, corrupted-epoch and unrestricted-admission mutations must emit named safety witnesses |
| `vec_unit_csr_memory` | The production vector unit retires a cached store, a disjoint load and an FP divide. Memory responses and request stalls are arbitrary; a full flush may follow retirement. A ghost arithmetic engine accepts the actual issue pulse, remains busy for an arbitrary duration, and publishes flags on its first idle cycle. Six assertions check uninterrupted FP CSR ownership from retirement through flag publication, no CSR reservation for memory alone, no saturation effect, exact auxiliary read/write reservations and store-source capture before the FP overwrite. Four covers reach flags with both memory commands live (the posted store in its context or, once captured, in the posted-store record), the same event after a full flush, CSR release before memory drains, and complete drain. The arithmetic datapath contract is checked by the directed `vec_unit_memorder_v128/256/512` tests with real FP division and byte-exact store readback. Both tasks retain a 70-frame bound; safety has 2,400 seconds and coverage 600 seconds. Mutations removing active CSR capture or clearing it on a flush use the SMT engine and must fail with a named ownership assertion and a VCD trace |
| `vec_unit_prepare` | Production head, descriptor handoff, read arbiter and VMU composition. The arithmetic engine is abstracted as idle for the two-memory-instruction traces, with arbitrary VRF data; memory request/response control remains concrete. Cached-load to uncached-load checks write-port exclusion and full drain; cached-store to translated-load checks the actual older-store summary through acknowledgement. Separate store-to-walk tasks use a cached or uncached unit-stride load, or a cached masked strided load that exercises a serial descriptor. The memory modes check read grants and that serial or partial memory launches wait for an idle memory unit; independent cached spans can overlap. The arithmetic mode (`arith_early_bmc` in CI and `arith_bmc` for an explicit ordered comparison) retires one vadd.vx or vmacc.vv and one cached vle8.v or vse8.v in either order, with registers from v8..v11; the engine is a ghost that holds the arithmetic instruction's registers for an arbitrary time and exports them while busy. Its four extra assertions forbid a memory-unit write of a register that executing arithmetic reads or writes, a store gather of a register it writes, and either access to the registers of older arithmetic that has retired but not finished, queued or executing. Its covers reach a memory launch beside executing older arithmetic and an arithmetic issue beside an active memory transfer. CI runs `arith_early_bmc` and `arith_early_cover` with early loads enabled and `arith_cover` with them disabled. A tenth assertion requires older arithmetic to be queued before a memory instruction launches (`p_older_arith_queued`), and the cover reaches the register write of a load that entered beside arithmetic using its registers. Five, six and nine assertions in the write-port, store-to-walk and arithmetic modes; the write-port and arithmetic modes have two covers each, and the store-to-walk covers are described below; BMC depth 75 for write-port exclusion and store-to-walk ordering and 45 for the arithmetic mode. Bound store-to-walk coverage uses depth 75, the unbound memory covers use depth 90, and arithmetic coverage uses depth 50 (per-task limits live in `formal/vec_unit_prepare.sby` and `tests/test_run_formal.py`). The write-port, store-ordering and arithmetic checks use the bit-level engine. Two planted bugs in the arithmetic mode, group-engine sources left out of the read reservation and an auxiliary instruction that releases its registers before its executor finishes, must each fail one of its four ordering assertions with a trace. They run with the SMT engine (see `tests/test_vec_unit_prepare_mutations.py` and `tests/fixtures/ci_formal_budgets/` for current parallel-calibrated limits) |
| `vec_vrf_read_arbiter` | The depth-3 control task proves one-owner grants, retention through synchronous capture, retired-store priority and equivalence to the original recurrence after reset. It also proves that all ten pairs of readers return identical data for equal addresses on the preceding edge. This check uses one byte of the production five-reader, two-writer VRF with arbitrary addresses, writes and initial storage. It also checks all 25 ordered reader pairs on consecutive edges when the first edge does not write the addressed byte. The control task guards 15 assertions and 3 covers. At VLEN 128/256/512, depth-12 BMC checks a granted port's captured byte against an independent model with a symbolic byte index (4 assertions and 6 covers retained). The depth-8 cover tasks include both instances (15 assertions and 7 covers), reaching consecutive store captures from different registers and all five readers agreeing with an earlier read of a nonzero unwritten byte. No request or response fairness is assumed. The VLEN-128/256 data BMC tasks allow 600 seconds and VLEN-512 allows 1,320 seconds with the bit-level engine. Control, coverage and the capture-grant-theft mutation run alongside them in the parallel `test-formal` matrix. Head component proofs assume a read grant. The grant proof and head, VMU and composed unit benches check contention and stalled reads. |
| `vec_vmt` | The production completion merger and memory table against a ghost reorder buffer: pre-edge-free allocation, delayed flush cleanup, retirement winning over cleanup, fixed ranges, exact quiet/full, and allocation generations. Independent head and memory producers capture an index, sequence and generation token at retirement and may return it once, after an arbitrary delay or on that edge. The proof checks that every retained token stays live and retired with its captured generation, that each completed bit owns that live entry, and that simultaneous producers name distinct owners; it does not assume the completed entry is live. All 12 ordered producer pairs, completion plus commit plus flush, each entry's generation wrap, and a flush that keeps two retired entries are covered. The unchanged head/VMU proofs and unit checks cover producer service; this composition assumes their completion contract. 14 frames, exactly 39 assertions and 27 covers, 1,800 seconds per task. The dropped-memory-completion mutation must fail `p_completion_mask` and emit a witness within 180 seconds |
| `vec_vmt_wrap` | `vmt_bmc` and `cover` keep all 39 assertions and the legal-token premise at depth 14. A fourth allocation of slot zero wraps the generation. Its retired owner holds a matching memory token, consumes it and leaves the slot and both tokens clear. |
| `fv118` | `fv118_bmc` and `fv118_cover` follow six owners of slot zero at VLEN 128 through 320 frames. A directed ROB history, modeled translations and delayed line replies drive the real vector head, descriptor queue, VMU, completion merger, table and scalar hold logic. Only the arithmetic engine is abstracted as idle. Publication coincides with a younger rollback, a fault discards the prefix, and a different-page restart reuses its slot. A stride load returns through the head. The fourth owner completes after generation wrap and two more owners revisit earlier generations. Completion is checked against the owner at launch, acceptance, request and response. `fv118_cover` selects rollback at publication and stalls each reply for one cycle. The standalone BMC leaves both inputs free. The four cover traces are legal under these broader inputs. |
| `sq_repair_mmio` | The own-answer repair's two MMIO flags, formed beside their adders, equal MMIO classification of the full base-plus-immediate sum, including overflow |
| `store_queue` | Live-count consistency, write prerequisites (committed, address and data valid), in-flight bounds (up to two overlapping cached plain writes, never shared with uncached, SC, `cbo.zero`, Zicbom or MMIO writes), the `o_coherent_write_more` and `o_coherent_next_same` hints, forwarding (including an independent capture-time reference checking that `u_sq_data_fwd` delivers the pre-edge winning payload and byte shift on the consume cycle), and that committed stores survive a partial flush. The nine-step `rvy_bmc` task also checks that the shifted low dword and unshifted upper bits come from the same winning row, that a live capability store cannot advertise a single exclusion key, that a write carries its entry's capability mark, and that a capability write invalidates the L0 block. A cached cbo.zero entry leaves as one write at its block base, marked for the L1D and for a block-wide L0 invalidation, and that write completes it. An uncached entry's beat count belongs to the drain cursor's unsent zero entry; each zero beat writes eight zero bytes with every strobe inside the entry's block, and only the eighth beat completes the entry. A Zicbom entry supplies its underlying physical DDR address to load forwarding and the vector range check. The native frontend check verifies an independent address predicate and enable for each store-queue slot. It issues no scalar data beat; it is released only as the committed drain cursor when not vector-held over its 64-byte block, with no write in flight or on the bus and no sent entry left, and frees on the next cycle; covers reach overlapping cached writes, a Zicbom entry freeing and a flush or inval block pulse. Formal builds of `store_queue` use a linear forwarding selector in place of the shipped fixed-priority newest pick; `sq_forwarding_unit:tree_equiv` proves the shipped pick equivalent to that linear selector through `read_slang`. Assumes, among other input rules, no allocation while the post-flush tail pullback is pending or while the registered full flags are set (which `dispatch_admission` proves of dispatch), and no combinational commit pulse during a flush. `bmc_trusted` and `cover_trusted` build the queue as the core does (`TRUST_DISPATCH_VALID`, `CACHE_NORMAL_MEMORY`, `PRECISE_UNCACHED`, `CMO_HOME`): allocation relies on dispatch for room, and the proof checks that the registered full flags never understate the live window and that the trusted enables equal the room-checked ones; a cover reaches a precise uncached store's completion. For precise uncached stores they assume the core's rule from a launch until the queue reports completion: the ROB head tag and the device shield stay, no full flush arrives, no partial flush kills the store, and an SC with a success permit or in flight is never discarded as failed. These five input premises are checked in simulation only by `p_uncached_head_holds`, `p_uncached_shield_holds`, `p_uncached_no_flush`, `p_uncached_not_killed` and `p_sc_discard_not_permitted`. The dispatch proof in `tomasulo_pullback` addresses the separate allocation restriction during tail rebuild. `bmc`, `bmc_trusted`, `bmc_cover`, and `bmc_trusted_cover` run 14 cycles (steps 0–13), with `bmc` and `bmc_trusted` using `abc bmc3` and `-keepdc` memory mapping, while `cover` and `cover_trusted` retain their 20-cycle cover depth; the 31 covers reach a full queue, a partial flush meeting committed entries in slots 14 and 15, a fully dead window (`cover_dead_window_collapse_antecedent`), and a wrapped forwarding winner inside the 14-cycle BMC bound |
| `store_wbuf` | Committed-store retention and per-byte drain order, newest-value forwarding, a matching load during absorption, pending coverage, drain credit and completion ownership. `bmc` checks depth 14 with ABC `bmc3`. For depth 20, `bmc_deep` uses ABC `dc2` and the CaDiCaL backend of `bmc3` on the same model. The 23 assertions use one symbolic byte and an independent count of router writes awaiting in-order completion. The environment assumes SQ credit, allows arbitrary response delay after launch and excludes pass-through writes. The 11 scenarios in `cover` (depth 24) include two unanswered writes, simultaneous completion and refill, a late final response and an SQ cursor overriding gathering and load priority. `scan_bmc` checks one edge from any buffer state: the winning entry, match, forward, wait, forwarded bytes and `o_fill_veto` equal a byte-by-byte walk of the entries and the absorbed write (six assertions, no assumptions). `scan_cover` (depth 10) reaches a load that passes an undrained entry holding other bytes of its dword, an older entry forwarding past a younger one, a partial entry that makes the load wait, a forward beside an absorbed neighbor and a veto between a drain and its done. With RVY, `rvy_bmc` (depth 14) and `rvy_cover` (depth 24) free capability stores and loads and add four assertions on the symbolic byte's granule: its tag in memory equals the last absorbed write's once no entry holds it, a capability forward carries that tag, and the drain shapes of capability and scalar writes; three covers reach a tagged capability drain, a tagged forward and a lane cleared by a scalar merge. `rvy_scan_bmc` and `rvy_scan_cover` check the scan with `FROST_RVY=1`, over a granule for a capability load or store: eight assertions, including the tag of a forward and the data and mask of any byte after one update, and three assumptions on the shapes of those accesses. The `tomasulo_wrapper_wbuf` cocotb test covers integration, and the `tomasulo_wbuf` and `tomasulo_wbuf_fill` formal targets check the buffer composed in the wrapper. |
| `store_wbuf_exclusion` | Unbounded induction for the beat sets and the veto that the LQ's exclusion check reads, with no assumption on any input. Whenever an entry holds a byte of a load's 8-byte beat, for any load address, both sets name the beat or the veto is high, except for a write absorbed in the last cycle, where the proof models the store's SQ slot (`lq_sq_commit_window` checks plain stores with the real SQ). The hybrid tasks count both dwords of an absorbed capability store and cover a read of the upper dword before the beat sets include it. They also cover a capability load that overlaps only an upper buffered beat. The sets equal the entries' key values of the cycle before, for a symbolic key in each group, and differ from the current values only in the cycle after an absorbed write or after an entry frees. The veto equals a zero entry held in the last cycle. Covers start from reset and reach an allocation and a merge that adds a dword, both named only by the SQ, a zero block that the sets alone would miss, and a load allowed past a buffered store |
| `store_wbuf_claim` | CI checks all 25 assertions with `claim_bmc_d8` and reaches all 13 covers with `claim_cover_d8` in the same eight frames (steps 0 through 7). The 24-frame `claim_cover` runs in CI. Its standalone `claim_bmc` is open at depth 24. A same-sector credit requires a nonzeroing write and the next drain it authorizes must remain in the last drained sector. Covers include a credit spanning a gap and adjacent drains to different sectors despite write-more. |
| `store_queue_twin` | The primitive selects for write launch, write completion, in-flight special, sent bits and the same-sector claim match their portable forms at the module defaults and with the CPU settings (`TRUST_DISPATCH_VALID`, `PRECISE_UNCACHED`, `CACHE_NORMAL_MEMORY`, `STORE_WBUF`). Both forms open undefined values, preserve matching compiled RAM initializers, cut every register, verify matching compiled ports and prove every comparison point including the LUT cone (see Primitive twins; limits in `formal/store_queue_twin.sby`) |
| `sq_forwarding_unit` | Store-queue forwarding unit against an independent ring-order scan from `i_sq_head_idx`, with four-step induction at eight entries (`prove`) and at the core's sixteen (`prove_cpu`), plus a bounded six-step `cover` at sixteen. The reference scans the physical slots twice, enabling slots from the head onward on the first pass and slots below it on the second. Each participates once in ring order, without a variable-index read of every entry field at every step. The checks cover the older-store address-known flag, dword and 64-byte `cbo.zero` conflict detection, Zicbom load conflicts through both views of a DDR block, same-cycle dual commit snoops, Zicbom, `cbo.zero`, MMIO, and SC forwarding vetoes, full byte-lane coverage, and registered winner-index and store-offset payload selection. `tree_equiv` (`read_slang` with `SYNTHESIS` defined and `FORMAL` undefined on the shipped copy, unbounded, assuming only an initial reset with no input assumptions) proves the shipped `ifndef FORMAL` fixed-priority newest pick (the highest-index conflict below the ring head, else the highest-index conflict at or above it) equivalent to the `ifdef FORMAL` linear ring scan, at the core's `SqDepth`. Both selectors receive the same free load and store capability flags. Their full-width reads of an arbitrary store array share a word for equal indices and are independent for distinct indices. The comparison checks every data bit on a match. Two further checks cover the cycle of a registered store commit without a premise on the ring order: a store named by either commit port ranks older than every load whatever the head reads, and a store the head has just passed ranks older than every live load whatever the commit ports read, given that the head advances by at most two and that the load entered the ROB before the head passed the store. Both sizes assume an initial reset, equal replicated probe addresses, `sq_is_zero` whenever `sq_is_cmo` is set, and write-once forwarding RAM stability through the consume cycle. The reference computes its own byte masks. |
| `line_align` | Extract and place in `line_align` equal a byte-by-byte reference for arbitrary lines, data, offsets and byte counts, and a placed access reads back unchanged, for 32-byte lines with 8 data bytes (`bmc`), 64-byte lines (`bmc_64x8`) and 32 data bytes (`bmc_32x32`) |
| `ma_engine` | The misaligned-access engine from reset with an arbitrary walker, register file and line client: registered request controls equal their issue-state decodes, no sector request before both parts pass their checks, the lower sector issued first and an upper one only for a split access, each identity issued once with a stable payload, every check recorded before a request, completion only after every response, a load's response error reported as a load access fault after every response, at most one completion or fault and one register write per access, a store's masks covering exactly its bytes, nothing completed, faulted or requested on the edge that samples a hart stop or receives a failed write, and a failed write or hart stop terminal from the next cycle. The 16-frame BMC and cover tasks assume starts only while idle and one response per issued identity, at least a cycle after its request. The unbounded proof checks the request controls against their issue-state decodes and verifies that a failed write sets `o_fatal_error` until reset, including on a simultaneous hart stop. A stop alone cannot set the flag. The proof assumes an initial reset and leaves every subsequent input free. The full profile tracks distinct split replies through fatal stop, checks the lowest failing load address, and requires a failed store to remain busy and report fatal. It witnesses an upper error before lower success, a distinct late reply in S_FATAL, and restart on the first idle edge after a fault. `ma_request_cover` and `cover` both exercise refusal and acceptance of the upper request at depth 16. |
| `ma_pkg` | The misaligned-access checks in `ma_pkg` equal direct references for an arbitrary address, size and part verdicts: access size, misalignment, sector and page crossing (agreeing with `line_align`'s crossing flag), the upper part's first byte, which part's verdict decides, the cause and trap value, the loaded register value, the leaf permission rule, superpage PPN composition and the physical-range check |

`load_queue_amo_compute` starts from arbitrary state, with no reset or
admission assumptions, so it includes AMO states the queue cannot normally
reach. It makes no claim about scheduling, interrupts, or liveness. Its
script counts the named checks it relies on (`p_local_*`, `cover_local_*`,
and `p_lq_*_free_tree_*`): adding or renaming one of those means updating the
count.

In [`vec_head_mmu_pm`](vec_head_mmu_pm.sby), only `pm_unaligned_fault_bmc`
and `pm_unaligned_fault_cover` define `PM_UNALIGNED_FAULT` for the harness.
Both run `btormc` for up to 34 frames with 5 assertions and 9 covers.
The aligned `pm_span_bmc` checks three assertions with `btormc` for 20
frames. Its 28-frame cover uses SMTBMC with Boolector.
The four-word load is an unmasked `vle32`, masked `vlse32` or masked
`vle32ff`. The tag, Sv39 sign, PMLEN (7 or 16), all 12 bits of the base
page offset and all four mask bits are symbolic. Strides range from 0 to
15 or 4096 to 4111 bytes. One of eight pages is refused, so even a page
containing only the tail of a word can fault. Other pages map to cached DDR.
Interrupts are off. The walker accepts immediately and both the walker and
VMU answer one cycle after acceptance.

The reference scans the bytes of active elements in index order. A fault
on a word's starting page reports the masked start address. For a word at
offset `0xffd`, `0xffe` or `0xfff` whose second page is refused, it reports
offset zero on that page. The checks require a completion within four
cycles of a refusal, the expected exception decision, and the load page
fault cause, exact `xtval` and `vstart` on a trap. A `vle32ff` refusal
at index zero traps. At any higher index the load completes normally and
trims `vl` to that index at retirement, two cycles after the CDB grant.

Tagged witnesses reach an unaligned single-page fault, a split word's
low-page fault, high-page faults in both span and strided loads, and
a masked skip leading to either a later fault or success. They also reach
a `vle32ff` trap, a trim to 3 after element 0 succeeds, and a trim with
element 0 masked off. All nine witnesses occur by step 31.
Longer runs can still have elements or retirement pending at frame 33.

Each measurement includes setup for one SBY invocation in a
fresh container. The peak comes from the container's `memory.peak`.

| Task | Wall time (s) | Peak (bytes) | SBY and runner limit (s) |
| --- | ---: | ---: | ---: |
| `pm_unaligned_fault_bmc` | 53.710214416 | 187,568,128 | 420 |
| `pm_unaligned_fault_cover` | 9.696318773 | 171,687,936 | 120 |

The [vector measurements](vec_memory_measurements.json) and
[CI budgets](../tests/fixtures/ci_formal_budgets/) record the task costs.

`vec_unit_prepare` checks store-to-walk ordering in three fixed scenarios.
Each starts with a cached `vse8.v`; the second instruction is a translated
load. Every BMC checks the same six assertions at depth 75 with ABC's
`bmc3`. The uncached case simplifies the combinational logic with `dc2`
and uses Glucose with a 2400-second allowance.
Each bound cover has exactly its BMC's script, bindings, assumptions and depth.

| Scenario | BMC | Bound cover | Binding certificate |
| --- | --- | --- | --- |
| Cached `vle8.v` | `store_walk_bmc` | `store_walk_assert_cover` | `store_walk_inputs_prove` |
| Uncached `vle8.v` | `store_walk_uncached_bmc` | `store_walk_uncached_cover` | `store_walk_uncached_inputs_prove` |
| Cached masked `vlse8.v` | `store_walk_serial_bmc` | `store_walk_serial_cover` | `store_walk_serial_inputs_prove` |

The 48 bindings contain 43 `vec_unit` input ports and five blackboxed
`vec_engine` outputs: `eng_idle`, `eng_grp_ready`, `eng_fp_ready`, `eng_wr_mask`
and `eng_rd_mask`. They restate each scenario's instruction classes,
architectural state, allocation and retirement schedules, scalar addresses,
idle arithmetic, and responses gated by pending-request trackers. Each
`*_inputs_prove` task uses `abc pdr` on its unbound model to prove the complete
tuple at every cycle. Its additional define enables
`p_store_walk_input_bindings` in `vec_unit_store_walk_inputs.svh`; it selects
that assertion and keeps all scenario assumptions. Each BMC and its bound
cover substitute the certified tuple through `vec_unit_store_walk_bindings.ys`.
Request backpressure, response delays and identities, allocation faults,
payloads and other unconstrained inputs are arbitrary. Memory control is
production RTL.

The bound covers select the reachable triggers for their scenario, outside
reset. The cached, uncached and serial tasks have six, five and six covers,
respectively. The cached task also covers a walk after overlapping preparation
and a translated load's VMU write after second retirement.

| Assertion | Trigger | Bound cover scenario |
| --- | --- | --- |
| `p_write_port_exclusive` | `vmu_xw_en`; separate `vhead_vrf_write_en` witness | Cached and serial; uncached head write |
| `p_uncached_after_full_drain` | `o_unc_req_valid` | Uncached |
| `p_serial_launch_alone` | `vmu_accept && !vmem_desc_free_vmt_q` | Serial |
| `p_read_grant_exclusive` | Any of `vmu_xr_en`, `vhead_vrf_read_en`, `ov_xr_en` | All three |
| `p_read_grant_owned` | Any of the same read enables | All three |
| `p_walk_after_vector_ack` | `o_walk_req_valid` | All three |

The VMU store gather reaches both read assertions. A separate serial cover
reaches the masked load's head read. `ov_xr_en` is unreachable because both
instructions are memory operations. `write_port_bmc` also checks write
exclusion and uncached drain with cached and uncached loads. `arith_early_bmc`
checks VMU read ownership beside arithmetic.

`store_walk_cover` uses the unbound cached model, including the `f_bound_*`
observer wires, at depth 90. Its script selects only two covers: a walk after
overlapping preparation and a translated load's VMU write after second
retirement. It does not cover every assertion trigger. The fast suite checks
each bound BMC/cover pair for identical scripts and depth, compares its
unbound model with its binding certificate, and requires every substitution
in that certificate. Task limits live in `formal/vec_unit_prepare.sby` and
`tests/test_run_formal.py`.

`tests/test_vec_store_walk_mutations.py` runs the cached bound BMC with each
of three isolated production bugs: allowing a walk before older stores drain,
omitting the VMU from the older-store summary, and releasing the posted-store
busy report before acknowledgement. ABC must reject each bug with `trace.aiw`;
SMT checks the same bound model and depth and must fail
`p_walk_after_vector_ack` with a VCD trace, independently of AIG witness
conversion. CI runs all ten store-to-walk tasks and the three mutation
cases. Measurements and historical samples live in
`tests/fixtures/ci_formal_budgets/`.

The admission tasks of `vec_unit_prepare` use four one-byte cached commands
at VLEN 128 with distinct VMT identities: two loads followed by two stores,
using either register 8 throughout or registers 8 and 9 in alternation.
The sequence uses bare addresses and successful cache responses; fatal
stops and asynchronous interrupts are disabled. Responses may be delayed
and reordered independently. Request stalls, configuration cancellation
and partial flushes remain arbitrary. A full flush may arrive after the four
retirements, discarding only younger work, or while the head instruction is
armed (it has published its range and holds its reserved entry but has not
completed), discarding it and all younger work while older retired
descriptors drain. The head-safe input drops in the flush cycle, as in the
core. `vec_unit_admit_formal` connects only input values and controller
expressions already required by these assumptions. Other inputs and initial
payload storage remain unconstrained.

The unbounded safety proof has four dependent tasks:

| Task | Guarantees and dependencies | Allowance |
| --- | --- | --- |
| `admit_metadata_prove` | Five assertions prove live instruction/VMT metadata, the allocation bound, inactive arithmetic and the head completion source in the concrete model. The substituted wires are compared with the actual registers under their guards. No other lemma is assumed. | 180 seconds |
| `admit_shape_prove` | Assuming only those five proved facts, depth-two induction proves the decoded-span registers equal their replacement wires after a successful decode. Eight supporting assertions are proved together with that equality. Initial storage stays free. | 60 seconds |
| `admit_queue_prove` | The proved metadata and shape equalities permit guarded substitutions. Any valid queue entry may be dequeued, which includes every real acceptance. Fourteen assertions prove credit before publication, capacity, conservation, both FIFO identities, selected-payload stability, the retirement/enqueue/issue bounds, and that a flushed armed head returns its entry and leaves no completion, publication or descriptor behind. | 900 seconds |
| `admit_owner_prove` | The actual acceptance logic and the fourteen proved queue facts check current conflict clearance and owned, exactly-once completion. Fourteen supporting state invariants track the identities of both contexts and of the posted-store record (each holds an owned, unfinished entry, no two hold the same one, only one completes at a time, and the record's busy flag is its valid-or-done state), that a load report belongs to a live load context and the issue datapath to a live, issuing context (the record frees a store's context without a completion, on its capture edge), accepted/live/finished masks, cached-clear validity and decoded head state. All seventeen assertions are proved together by induction, with depth 12. Without the record terms a four-step induction completes an entry nobody owns or one already finished (`p_completion_owned`, `p_completion_once`), or leaves a context holding an entry the record finished (`p_owner_ctx0`, `p_owner_ctx1`), a planted bug in `tests/test_vec_vmu_fwd_mutations.py`. | 180 seconds |

The head register and pending instruction describe byte loads or stores.
Both retained decode entries have byte width when valid. Operand capture
selects one active byte and no translation. Both address paths stay on a
single cached page, so a later uncached element run cannot overwrite the
shape. The proof checks the allowed service states and the prepared
resume state as well. These checks apply only to the concrete admission
contract and introduce no new premises for the queue or owner.

Metadata and queue safety use reachability induction. Shape and ownership
use temporal induction. These establish all fourteen composition properties
without a finite safety horizon.
The substitutions in `vec_mem_admit_bindings.ys`
leave values arbitrary before their proved guards hold; the inactive engine
outputs, the FP ready flag included, were already fixed by the input
contract. Each replaced register's disconnected driver is removed, and a
netlist check rejects conflicting drivers. Metadata and shape tasks retain
the concrete registers and compare them with the exact wires the later tasks
use. None of their conclusions is assumed by its own proof. CI
runs all four tasks and the cover. The queue proof took
345 seconds in a loaded run; its 900-second allowance is more than 2.2 times
that duration.

`admit_cover` retains the full concrete model and its fourteen assertions.
Its ten covers require two queued descriptors with both contexts busy,
simultaneous retirement/enqueue/dequeue, drain after a younger full flush,
recovery after partial flush and configuration cancellation, reserved credit
beside both contexts, and drain of every retired descriptor after a full
flush that discards an armed third or fourth instruction: one in its settle
cycle, one while its completion is offered, and one behind two retired
descriptors that have not finished. One more holds a store that the memory
unit accepted beside its load in the posted-store record. It uses depth 110;
a loaded run took
2,068.09 seconds and the allowance is 5,100 seconds. Coverage fixes independent
registers, ready requests, zero response data and lowest-pending-identity
response order. It cancels the fourth preparation once for configuration and
once for a partial flush; response timing stays free. The safety tasks retain both register layouts, arbitrary response
timing and data, arbitrary cancellations, and no response fairness
assumption.

Two depth-128 cover tasks exercise the same queue and ownership partitions
as their respective proofs. `admit_queue_reach` and `admit_owner_reach`
retain the ten goals and add four with actual VMU acceptance throughout
the prefix. They witness a stable held descriptor accepted later, replies
in reverse issue order, and an owned completion beside either acceptance
or enqueue of a different descriptor. Neither task imports the concrete
cover's traffic restrictions.

Four mutations steal reserved capacity, retain a stale clear verdict, discard
retired work on a younger flush, and leave an armed head in place across a
full flush (`p_armed_flush_released`). Each must fail a named ownership
assertion and produce a witness. The retired-work case allows 3,000
seconds and the other three allow 2,580 seconds each.
The four 85-frame SMT checks use the package defaults. The `stolen_credit`
case uses the queue proof's fourteen assertions and its input substitutions.
It stalls the abstract dequeue so both entries fill before the next command
asks for credit. The other cases use the concrete model without the
cover-only restrictions, substituted registers or assumed lemmas.
`stale_clear` alternates loads and stores at one address. A store conflicts
with the outstanding load even when two retired loads may share registers.
The check requires `p_selected_owner_clear` to fail. The negative witnesses
hold responses and disable preparation retries. Positive safety checks
keep both arbitrary.

`tests/test_vec_vmu_fwd_mutations.py` plants the bugs of the memory unit's
load-to-store forwarding and posted-store record in private copies of the
RTL, or of the admission proof code, and runs the one task that must catch
each. A case must fail only its named assertions with a trace; assertions
that report the same defect earlier are removed from that run. In
`vec_vmu_ctx:ctx_bmc`: a verdict without the writeback-beat term, so a read
meets the write's edge; beat 1 of a two-register sector read with beat 0's
cover vector and verdict in stage G, so beat 1 reads early; identity
ranges recorded without `vd`; a window test that drops load windows starting
before the store sector's; the first store sector's window test kept for the
next sector; a load identity pending only until its response arrives, so
the store reads before the writeback writes its bytes (all six
`p_gather_after_pending_write`); a load identity pending only once its
response has arrived (`p_store_after_dependent_response`); a store identity's stale register
fields counted, so the store waits on its own earlier sector
(`p_fwd_progress`); the store's identities or queued request left with its
freed context after the move (`p_owner_conservation`); `o_done` pulsed on
the move, and the record's completion overwritten by, or dropped beside, a
context completing on the same edge (`p_done_once`); the record completing
on any acknowledgement it owns (`p_posted_vmt`); serial stores moving
(`p_serial_stays`); the record missing from `o_store_busy`, from the
unit-empty test and from `o_idle` (`p_store_busy`, `p_serial_alone`,
`p_idle_empty`); its segments missing from the acceptance check
(`p_after_older_store`); a store waiting for a forwarded register giving up
the issue datapath, so the next load starts once the older load completes
(`p_write_after_older_gather`); and an exemption whose load mask leaves
out serial loads, so a store forwards from a serial load
(`p_serial_producer`).
The first two again in `route_bmc` put the older byte in the store's request
through the read-first VRF model (`p_fwd_route_data`). Register-granular
waits, which hold a store sector for the load sector of its register's other
bytes, fail `p_fwd_progress` in `ctx_bmc` on a fixed copy whose second
register spans two load sectors. In `v512_bmc`, on fixed copies: the
writeback beat tested against the window of the identity next to allocate,
so a read meets the beat that writes its bytes
(`p_gather_after_pending_write`, at bound 16), and a writeback-beat term
without the window test, which holds a store sector for a beat of its
register's other bytes (`p_fwd_progress`). In `err_bmc`: a
store that keeps reading after a response error (`p_err_no_gather`) and a
record whose VMT release an error does not hold back (`p_err_no_done`). In
`vec_vmu_fwd_idle`: a forwarding build whose record starts valid
(`p_idle_outputs`). In `vec_fp_mem_overlap:queue_bmc`, with the SMT engine:
the exemption granted by dropping the live load's report when a store of
its registers is accepted, so an FP reader of the load's destination issues
early (one of the three FP reservation assertions; the registered-hazard
and off-head load summary checks, which see the dropped report first, are
removed). In `vec_unit_prepare:admit_owner_prove`, the mutation removes
the posted store record from the VMT ownership and distinctness checks.
It retains the record's busy-state and completion exclusion checks so an
inconsistent busy flag cannot cause an earlier admission conflict.
Four-step induction rejects the missing ownership checks
(`p_completion_owned`, `p_completion_once`, or `p_owner_ctx0` or
`p_owner_ctx1` for a context left holding an entry the record finished).
The next-load case fixes a copy loop and raises the bound to 24, since that
load's write lands at step 21; the two-register route case fixes a
two-register copy. The dropped load report case allows 660 seconds. The
other cases allow 540 seconds each.

`tests/test_vec_vmu_pipe_mutations.py` plants fifteen bugs of the pipelined
sector-issue stages and streaming store gather in private copies of
`vec_vmu.sv`: stage A advancing into a frozen stage M (`vec_vmu:bmc`), stage M
overwriting a held stage L (`p_req_order`), stage L ignoring slot or queue
occupancy (`vec_vmu:bmc`: `p_identity`, `p_request_stable`), premature
`ctx_issuing_q` release entering stage L (`p_done_issued`), stale cover bits
or stage-G verdicts loaded at store hand-off (`p_gather_after_pending_write`),
gather data not cleared at hand-off (`route_bmc`: `p_store_masked_zero`), load
request addresses read from stage A (`p_req_order`), an empty final sector
skipped without clearing the store report (`p_store_mask`), occupied pipeline
stages surviving a fatal error (`err_bmc`: `p_pipe_stage_order`), `o_ready`
asserting with stages occupied (`p_pipe_stage_order`), a streaming hand-off
loading `g_fwd_ready_q` from the current register instead of the next register
(`p_gather_after_pending_write`, on a fixed two-register copy), a stage G read
beat that never sets the last-capture flag (`p_pipe_last_cap_equiv`), and a
stage L empty flag that is never set (`p_pipe_empty_equiv`). Each case allows
480 seconds.

The `vec_head_prepare` direct-bound tasks prove and cover all three vector
lengths. They compare the ordinary-span bounds against a priority search of
the original active mask for arbitrary instruction and CSR register contents,
including empty, single-element and full masks. Each has three assertions,
three covers, depth one and a 90-second allowance; the slowest took 36
seconds in a loaded run.

### ROB, CSRs, traps, and recovery

With profiling counters enabled, `csr_file:bmc` passes all 186 prepared
assertions to ABC BMC3 with CaDiCaL for frames 0 through 19. The hosted
`csr_file:pm_mode_bmc` runs SMTBMC with Boolector on the same prepared
model for the same 20 frames. It checks that the assumptions are
satisfiable at each step and selects just the three pointer-masking
assertions for its safety queries. Run both tasks to include that
satisfiability check.

The vector CSR safety tasks use `PERF_COUNTERS=0`, `VECTOR=1` and `VLEN=256`.
`csr_file:vector_rmw_prove` proves `p_csr_local_rmw_matches_generic` and
`p_mtvec_local_rmw_matches_generic` with unbounded ABC PDR.
`csr_file:vector_bmc` checks the other 188 assertions through frame 19 with
ABC CaDiCaL. Both use the original 30 assumptions and 51 cover statements.
These tasks assume `vl <= VLMAX <= VLEN` on the configuration input even
while idle. The separate `csr_vector_updates` induction has no assumptions.
The elaboration checks require the two assertion sets to be disjoint and to
contain all 190 original cells, including their original enables and predicates.
`csr_file:vector_presat_bmc` uses Boolector to generate a 20-frame witness
satisfying the assumptions and all 190 assertions together. The runner
requires that witness to accept the satisfiability check. See the
[task measurements](../tests/fixtures/ci_formal_budgets/).

| Target | Checks |
| --- | --- |
| `csr_commit_cofactor` | Stored CSR state other than `mstatus`, `mie`, `fflags`, and `frm`, architectural counters, the registered pointer-masking mode, and the translation-invalidate request equal a reference model of reset, trap and Debug Mode entry, DRET, and CSR writes after each edge, from arbitrary state; the `mstatus`, `mie`, and privilege next state equals the reference's for the same current state. The trap unit's entry enables must match its trap inputs. Unbounded. `prove_vector` repeats the integrated, counters-off task with VECTOR=1 and VLEN 256; it checks the same selected control transitions with vector state enabled, while `csr_file:vector_bmc` checks vector CSR storage. `prove_integrated` and `prove_perf_off` use the CPU's setting, in which a CSR commit never coincides with a trap or xRET |
| `csr_sscofpmf` | Sscofpmf, per HPM counter 3..10: OF is sticky, set on a wrap and changed only by a wrap or an `mhpmevent` write; a counter write installs the CSR result and never overflows; otherwise the counter adds its staged count and the wrap is exactly the 64-bit unsigned overflow; `mcountinhibit`, a deselected event, a counter write, or the xINH bit of the event's privilege stage zero, and an uninhibited event stages its input, with inhibition reconstructed independently from sampled xINH bits and event privilege; each counter takes its fixed, alternate, vector or profiling input, and a profiling pulse requires the same profiling selector at routing and sampling; an independent classification gives counters 3 (its fixed event), 4 and 10 the previous cycle's privilege; `mhpmevent` writes install OF, xINH and the selector; VSINH, VUINH and WPRI read zero. Each request is exactly a wrap with old OF clear, and their independently referenced OR registers once. LCOFIP equals a software write through `mip` or delegated `sip`, or its old value, with the registered hardware request taking priority. Unbounded, from arbitrary state, with no assumptions; `prove_integrated` uses the CPU's commit setting, and `prove_perf_off` also disables the profiling counters while retaining architectural HPM behavior. The two vector tasks verify all three privilege stages, external pulse routing and the configuration, VS and saved-trap pipeline with profiling enabled and disabled |
| `csr_vector_updates` | At VLEN 256, prove from arbitrary state that `vl` holds without a configuration commit or trim, regardless of the idle record. With vector flags and no scalar flag update, a write to `frm` installs the requested result. Both that write and an accepted `mstatus` write accrue flags and set FS Dirty. From reset, change `frm` or MIE as a new flag arrives, and hold a nonzero `vl` beside an invalid record violating both length bounds. |
| `csr_file` | `pm_mode_bmc` checks the exact registered pointer-masking mode and both non-reserved PMM invariants to depth 20 with the standalone assumptions. AIA indirect-register legality, one-hot select storage, write-intent claims, virtual pending aliases and exact major-interrupt priority; CSR and privilege updates on traps, xRETs, and debug entry and exit, plus counters (including reset of the HPM profiling-valid register), `fflags`, and FS state (a pure FP CSR read preserves FS and a write sets it to Dirty), with the profiling counters present and absent (`bmc_perf_off`), and with the vector state present (`vector_bmc`, `vector_rmw_prove`, `vector_cover`): VS and SD, reset values, each vector CSR's write, the `vl`/`vtype`/`vstart` update of a committed `vsetvl*` (including the keep form), the `vl` a fault-only-first load installs at its retirement, a vector memory fault, interrupt, or debug halt's `vstart` write and VS Dirty on the edge after entry, with the value in place by the cycle the dispatch-side vtype tracker reads it (`p_vstart_at_tracker_reload`), the `vstart` clear of committed vector arithmetic, VS Dirty from a load's register write at the reorder buffer's head, read-only accesses that change nothing, the read value of every vector CSR, and the accrual of the vector unit's FP flags into `fflags` beside the scalar flags (`p_vec_fflags_accumulate`), with FS set Dirty. Assumes traps, xRETs, and CSR writes never coincide, scalar FP updates, `vsetvl*` commits and a head-executed load's register write never coincide with a CSR write, vector FP flag updates exclude only writes to `fflags` and `fcsr` (the core checks dependent accesses), a trimmed `vl` (at most VLEN) arrives only with a vector load's retirement, nothing retires or writes a CSR in the cycle after a vector memory fault's trap entry, privilege and debug transitions are legal, the entry enables match the trap inputs, and trap PCs are 2-byte aligned |
| `mispredict_capture` | The pending recovery payload matches a capture gated by a mispredicted commit. The frontend recovery copy matches the recovery pulse and the frontend flush matches the pipeline flush. The fetch flush comes from a register and matches the three independently registered causes under arbitrary inputs. Bounded and unbounded |
| `flush_controller_contract` | Under initial reset and six assumptions about CPU inputs, depth-6 induction proves 27 assertions about flush priority, registered copies, issued tags and checkpoint restore and release. The depth-6 cover reaches 15 goals, including simultaneous early and retiring recoveries with distinct tags. Both tasks use the [local observer](diagnostics/w3_flush_contract.sv). The connected `w3_flush_parent` check remains local. |
| `reorder_buffer` | Occupancy and pointers, allocation into free entries, commit only of a done head, serializer control of traps, fences, CSR writes, and translation drains, and flush and reset. Assumes legal dispatch and completion traffic, including no CDB completion for an entry allocated the previous cycle or for a head the serializer holds, no branch allocation of a serializing class, and a held-result mask (`i_result_held`) that marks at most one entry and a done one only if it is an unexceptional branch (simulation checks the same contract). Depth 12 does not reach a full buffer with pointer wraparound |
| `rob_wrap` | From reset, `bmc` and `cover` retire 29 entries before early recovery at tag 31 or 0. These 34-frame schedules drive the initial results one cycle after allocation to exercise bypass. They check the survivors, checkpoint, tag reuse and paired retirement at the redirect. The 45-frame `successor_bmc` and `successor_cover` schedules keep tag 27 pending across a cut at 30, 31 or 0. Older and younger results broadcast together on early recovery and partial flush. Two stale writes, one exceptional, coincide with reuse of the first two killed tags. The checks track completion, stored data, both retirement slots and all twelve successors from the symbolic redirect through drain. A cut at 30 allocates and retires tags 31 and 0 together. The CDB lanes may swap on each cycle. The 45-frame pair checks that no broadcast targets an entry one cycle after allocation. Producers must suppress stale results after reuse. |
| `rob_retire_successor` | Every commit is at the architectural next PC of the commit before it (the sequential PC, or the resolved target of a taken branch or jump), and a slot-2 commit at slot 1's next PC, across commit-time misprediction recovery. A full flush or an xRET commit ends the chain. The model uses the `reorder_buffer` target's assumptions and the contracts that `cpu_ooo`'s simulation next-PC block checks at the ROB ports. Each allocation is at the predicted next PC of the one before it (after a partial flush, at the resolved next PC of the flush's tag) until a barrier. An allocation may leave that order when the allocation before it has not completed without an exception, which then never completes without one while it is valid, and allocations behind it are free until a flush removes it, as behind an instruction that traps or a fetch fault in the core. Every link address is the fall-through PC. A branch update reaches a conditional branch or JALR once and resolves to the predicted next PC unless it flags a misprediction, and no CDB write or store completion reaches such a branch before the cycle after its update (the head+1 CDB bypass does not exclude branches). The recovery flush follows a commit-time misprediction in the next cycle, as `misprediction_flush_controller` checks. The `reorder_buffer` assumptions that no other check covered (the private CDB match tags equal the shared ones, and a memory-order replay never flags a serializing head) are checked in the same `cpu_ooo` block. This target holds early misprediction recovery off and every partial flush is a commit-time recovery, which empties the ROB. `rob_wrap` checks next-PC order for scheduled early recoveries. A barrier kept in force by the early recovery of a younger branch relies on simulation checks. `bmc` checks the two properties, and that no entry allocated behind a barrier retires, to depth 6, which includes a commit-time recovery and the checked commit after it. Each further step multiplies the solver time. `cover` (depth 14) reaches a two-wide commit behind a taken branch, a checked commit after a recovery, one after an exception at the head is flushed, a checked commit after the tracked barrier reaches the head and its trap flushes younger allocations, and a checked commit after slot 1's trap flushes a slot 2 that left slot 1's predicted next PC |
| `rob_alloc_lvt` | The packed allocation-payload memory and the separate per-field memories return equal head and head-plus-one data. ABC proves latch correspondence for the initialized RAM state before proving both read comparisons without a bound |
| `rob_bypass_control` | For arbitrary state and CDB inputs, each head bypass and the effective head completion bit match independent full-tag comparisons using each lane's own valid and exception bits and the head's bypass eligibility |
| `rob_alloc_legality` | Both allocation fault predicates match a combined reference with an independent RV64 CSR address map. One-step checks span all 4,096 addresses, both write intents and arbitrary privilege and CSR inputs with VECTOR off and on. No assumptions. The CSR file supplies the resolved enable and indirect-access gates |
| `dispatch_exception_classes` | The queued restart check and registered operation produce the original vector fault for arbitrary decoded packets, vtype and vstart; checks VECTOR off/on and registered restart permissions. Assumes the supplied restart check belongs to the current packet and, for registered restart, that the permissions match its instruction bits |
| `decoded_exception_classes` | Twelve-cycle composition of the production decoded queue, its producer register and restart-check function, with VECTOR off/on. Only the first edge is reset; arbitrary later reset, flush, stall, pop and producer data. The restart check equals the current valid output packet’s check, including bypass and full-queue pops. Covers reach a full pop, a flush with valid output, and a nonzero-vstart exception class |
| `rob_control_next` | Per-entry valid, done, exception, and replay next state equals the reference indexed writes, including allocation coinciding with completion or commit, and stale tags |
| `rob_retire_ready` | Per-entry retirement eligibility (completion, two-wide, misprediction) equals the selected-field expressions, and both head masks stay one-hot; unbounded, assuming an initial reset |
| `rob_empty_status` | The production registered empty output equals the binary pointer comparison after every accepted allocation and retirement width, full or partial recovery, and pointer wrap. The unbounded proof keeps the production pointer and status updates, cuts the accepted widths, and assumes only their slot-order and flush contracts plus an initial reset; occupancy is unconstrained. Two covers reach wrap to empty and simultaneous two-wide allocation and retirement. Both tasks have 60 seconds. The full `reorder_buffer` BMC also checks the output against the pointers. |
| `rob_serializer` | An independent record of accepted heads, WFI wakes, store drains and CSR responses checks both stalls, cache requests, SFENCE windows and retirement events. The ROB keeps a head stable during its handshake. Both stalls clear for a waiting WFI on a live or saved wake, and the serializer keeps that WFI owned until retirement is permitted. Native fences and translation CSRs also retain ownership through a blocked response. Plain FENCE, xRET and ordinary CSR can end their waits on a blocked response and retry from idle. Reset and full flush cancel ownership and discard any saved wake. PDR proves safety from reset. The depth-12 covers include WFI retirement after a blocked interrupt pulse, a fresh WFI waiting after a full flush discards a saved wake, a delayed SFENCE filter, FENCE.I after drain and cancellation on the sync completion edge. |
| `rob_retire_stall` | Retirement strobes and every performance event equal a reference built from the serializer's full commit stall |
| `rob_start_cofactor` | CSR and xRET start signals equal the reference equations, the head mask stays one-hot, and CSR and xRET entries never take the CDB bypass; unbounded. Assumes an initial reset |
| `stimecmp_irq_window` | A committed `stimecmp` write holds M/S interrupt entry while the CSR file compares the updated value and the trap unit samples priority. Checks the registered compare, both STCE selections, drain requests, release, target and cause. Covers timer assertion and arming, cancellation of an armed timer, STIP winning over an armed LCOFIP and delegated LCOFIP winning after STIP clears. |
| `rvy_trap_entry` | Proves the debug park decision against the complete exception take in both RVY builds. Repeats the trap entry enable and atomic shield properties with arbitrary inputs and state, including reset, interrupt retries and simultaneous debug requests. |
| `trap_unit` | Checks mutual exclusion of traps and returns, debug priority, sampled M priority over S, and the registered cause and vector offset for each target, including LCOFI. A withdrawing winner keeps the boundary closed for reselection. Each retry retains the survivors and removes the failed choice. Checks steady MTI progress, vectored entry, pipeline stalls, committed-store drain and agreement of the entry target and take outputs with their references. Assumes the start events are mutually exclusive. `prove` shows that `csr_file`'s entry enables equal the take and steering outputs, that the CSR entry enables and the assist start built with the re-entry inhibit at their last level equal their plain forms, and that a post-CSR selection refresh cannot consume an architectural interrupt, from arbitrary state. Once an exception has been latched, the trap value, which applies the pointer-masking transform after its registers, equals a reference that latches the transformed value on the same edges; unbounded in `prove`. The depth-20 check also verifies GO, M-target supervisor priority on the full sample and vector offsets 36, 4 and 20 on the registered selection, including retries. The `cover_d20` task reaches all 46 goals within the safety depth. The depth-25 covers include competing sources during vectored takes, debug stepping and a local WFI wakeup from a raw source with `mie` clear and neither interrupt class pending. The CPU ties the trap unit WFI start low. See `rob_serializer` and `rob_wfi_head_ready` for the retirement path. |
| `csr_file_twin` | The fetch-return privilege select (LUT6, LUT4) equals its portable form, with VECTOR=0 and with VECTOR=1 at VLEN 256. Both forms open undefined values, cut every register, verify matching compiled ports and prove every comparison point including the LUT cone, within a 60-second limit (see Primitive twins). This checks the primitive replacement, not vector CSR semantics |

Run `./scripts/frost.py formal --target stimecmp_irq_window` for the
depth-5 induction proof and depth-20 cover search. Both run in **Memory
management and interrupts** with a 60-second allowance each. The proof binds
to `cpu_ooo` at the registered commit bus. It leaves the ROB outputs and
the HPM overflow request free and makes no assumptions. The witnesses use
spaced CSR commits after reset and keep `mtime` fixed across the write.

For a write at T, `stimecmp_pending_q` captures the comparison at T+1.
The trap unit samples the resulting `stip_eff` at T+2. With no intervening
CSR commit, a live, armed winner can enter at T+3 subject to the usual
take gates. A timer that first arms at T+3 can enter at T+4. The check
compares both target classes against an independent priority scan.
Debug entry and synchronous exceptions have separate take rules.

### Execution units and CDB

| Target | Checks |
| --- | --- |
| `rvy_bounds_equiv` | RVY (`FROST_RVY=1`): for every 64-bit address, every 64-bit metadata word and both tag values, `riscv_pkg`'s capability value (`ymake`, `ydrv`), derived fields (`yderive`) and bounds decode (`ybounds`) equal `rvy_cap_reference`, a transcription of the riscv-cheri RV64Y decode and integrity check (malformed bounds, reserved bits including P, reserved permission combinations) written independently of the RTL; the zero and Infinite capability constants decode as the specification gives them. Both candidate bounds are checked before selection against a shifted prefix calculation for arbitrary derived fields. No assumptions. Built with `FROST_RVY_HYBRID=1` as well (`hybrid_bmc`), the reference and the RTL take Zyhybrid's rules instead: P is the pointer mode, legal only with X, and the Infinite capability has it set |
| `rvy_cap_equiv` | RVY: `riscv_pkg`'s capability helpers equal `rvy_cap_reference` for every input, one group for each task: `perm` the YPERMR bit field and permission reduction, as the YPERMC instruction (a source failing integrity loses its permissions and G) and as a load applies it, and built with `FROST_RVY_HYBRID=1` (`perm_hybrid`) Zyhybrid's YMODER and YMODEW; `setb` the bounds encode with its exactness, YAMASK and YBNDSWI's length; `subset` the subset test from decoded bounds (any base and 65-bit top for a capability passing integrity; `rvy_bounds_equiv` ties them to the decode); `ldst` the authority permissions, the load filter and the stored tag, where a loaded value that has its tag set while failing integrity, which no operation produces, is shown to gain nothing rather than to equal the reference; `rep_inc_*` and `rep_set_*` the Representable Range check for an address increment, in the forms with a sum, with a precomputed sum and without one, and for a new address, split by exponent so that the shifts are wiring: `_malformed` covers every capability failing integrity and shows a passing one has an exponent of at most 52, and `_eLO_HI` the capabilities passing integrity with an exponent in that range, so the tasks of each check cover every input. The address-set groups also check that representable trap vector endpoints imply a representable mode-bit address |
| `rvy_sail_ref`, `rvy_sail_ref_hybrid` | RVY: compares FROST's capability functions and unit with SystemVerilog generated from a merge of the upstream Sail RISC-V model and the CHERI Alliance's version of it. CI proves the three SMT helper groups and covers repeated fixed YPERMR and hybrid YMODER. The subset proof and unit BMC and proofs are local. |
| `rvy_cap_unit_pipe` | RVY: Pipeline BMC checks eight frames with consistent derived bits, malformed or E=0/52 operands and lengths below 8192 for YBNDSW, YBNDSRW and YAMASK. The covers record a hold and distinct completions, or a younger kill and a watched completion. History can span a flush, so adjacency and survival of the same pair require the directed bench (`verif/cocotb_tests/tomasulo/fu_shims/test_int_muldiv_shim.py`). `tests/test_rvy_cap_mutation.py::test_rvy_cap_unit_pipe_rejects_mutation` clears the output tag bit and zeroes the ROB tag |
| `rvy_access_equiv` | RVY: for every authority (address, metadata, tag), effective address and permission need, `riscv_pkg::yaccess_ok` for a data access of 1, 2, 4, 8 or 16 bytes, and `riscv_pkg::yaccess_block_ok` for the 64-byte block of a cache-block operation (one byte or every byte in bounds, with or without R; always W), equal a plain transcription of the Sail's `ext_data_get_addr` (`cheri_addr_checks.sail`, with `inCapBounds` and `anyByteInCapBounds`) over `rvy_cap_reference`'s bounds and integrity, with the specification's invalid-address rule under translation (every byte at a Sv39-canonical address unless the bounds are infinite; an access may end at 2^64). Task `access_data_bmc` proves the data access, task `access_cbo_bmc` the block (one assertion each, so a mutant names the one it breaks); the range must also end at or below 2^64 for finite bounds (the Sail's `min(top, 2^64)`). The `cover` task reaches an access ending at the top of the address space, a one-byte-only block, empty bounds and a block at the top. Only the data length is assumed. The registered-address form, `riscv_pkg::yspan_ok` of `yspan_decode`, equals the same reference for every range of 1 to 512 bytes given by its first and last byte (`span_range_bmc`), and a range it passes passes for every part of it (`span_part_bmc`) |
| `mem_auth_boundary` | RVY: Depth-3 BMC checks the range verdict, SQ gates, completion, bare store fault, LQ fault fields and DMMU refusal in purecap at 1/2/128 GiB and hybrid at 1 GiB. The boundary assumes the bounds request matches src1. The station proof establishes this after the first payload load. A staged packet after reset satisfies that condition. Instantiates the production `tomasulo_wrapper` with child modules blackboxed (keeping `coherent_store_pm_select` and `coherent_store_pma` live); `tests/test_mem_auth_boundary.py` checks `cap_region_denied` against `dmmu.sv` and checks the real submodule port bindings; operand hold across `!mem_rs_fu_ready_base` is checked in `verif/cocotb_tests/tomasulo/tomasulo_wrapper/test_tomasulo_wrapper.py`; under translation, the data MMU's refusal guarantee is proved in `mmu_rvy`. `tests/test_rvy_cap_mutation.py` mutates output gates directly in `tomasulo_wrapper.sv` |
| `vec_head_rvy` | RVY: by induction from reset, with every input of `vec_head_mmu` free and `STRIDE_SPAN=1`, at VLEN 128, 256 and 512 on the purecap and on the hybrid build, there with every pointer-masking mode (off on the purecap build, as `csr_file_rvy` proves): no page walk, VMT range, descriptor or uncached beat leaves the head unless the authorising capability allows its bytes, recomputed for any active element from the base register, element and field, transformed and checked alone; a tile without gaps and a strided load whose elements are eight bytes apart may be spans, a refused tile span starts again by element, and every element of another tile has its own check (`zvvm_tile_equiv` relates a tile element's address and register to its number); the pages of an access are those of the checked addresses, and without translation its physical address is the checked one; the authority is the read port's `rs1` or, in Integer Pointer Mode, `ddc`; a translation reuse hit on either page is taken only for bytes this instruction's authority allows, whatever an earlier instruction left in the table; a CHERI fault names an active element whose field at `xtval` is refused and whose earlier fields are allowed, with the access's cause, and a refused element reports nothing else; a segment that only the end of the masked address space refuses raises the access fault at its first byte, which no memory region holds. The check itself is `riscv_pkg::yspan_ok`, proved in `rvy_access_equiv`, and on the hybrid build `yspan_pm_ok`, in `pointer_masking`. The covers reach every path: the one-page shortcut, masked, prepared, partial and retired spans, a group and an element that leaves its group, an uncached beat and a trim. `tile_cover` reaches a tile and a strided load as one span, each refused as a span, and a tile element whose register differs from its number. For unit-stride loads of 32-bit elements and segments from an idle vector unit, `fault_cover` and `hybrid_fault_cover` reach a fault after completed elements and one at a segment's third field, and on the hybrid build a masked pointer and segments across the end of the masked space. With translation on, `translated_cover` and `hybrid_translated_cover` reach an element on a translation that an earlier element walked, a span on one that an earlier instruction walked, and a refused element whose page is in the table. `run_hold_prove` and `hybrid_run_hold_prove` are `vec_head_mmu`'s run-hold proof on these builds, where a head mismatch also holds a started run in the search for a segment's refused field. `tests/test_rvy_vec_head_mutation.py` removes each check |
| `rvy_fetch_check` | Checks the first PC and both possible sequential partner PCs against `ypcc_fetch_fault` for all bounds, translations and addresses. Proves the registered verdict matches a direct check of the selected PC with parcel fault priority through stalls, bubbles and flushes. The sequential PC is the first PC plus its decoded length. Checks the first slot's validity and history target selection against the registered packet and redirect logic. Covers both lengths, a taken target, a held fault during flush, a refused partner beside a live control transfer, a cold return and a backing hit flushed during a stall. Runs in both RVY builds with no assumptions. |
| `rvy_inf_equiv` | RVY: for every 64-bit address and every 64-bit metadata word passing integrity, an exponent of 52 (CAP_MAX_E, the test `rvy_csr_caps` uses for infinite bounds) holds exactly when the bounds decode to base 0 and a top of at least 2^64, the exact definition `riscv_pkg::ypcc_chk` uses; this holds on `riscv_pkg`'s decode, equals `ypcc_chk`'s `infinite`, and holds on `rvy_cap_reference`'s decode. The `cover` task reaches infinite bounds with top above and at 2^64, E = 51 with base 0, a smaller exponent with top at least 2^64, and E = 52 on malformed metadata. No assumptions |
| `rvy_mem_bounds` | Proves the range check request stays with src1 across every load and hold of MEM_RS in both RVY builds, for arbitrary input values including simultaneous bypasses. Compares the predicate on every packed capability to the reference bounds and integrity check. Covers both CDB and ALU lanes, a held request and a flush. |
| `rvy_rs_shift` | Given the one-hot winner masks proved by `rs_age_branch_selector`, proves the primary barrel amount against the issued opcode, immediate and src2 on every load and hold of the 16-entry dual-issue integer station in both RVY builds, and compares both address preparation decisions to the selected opcodes. Checks the address preparation bit in every row against the shared opcode. Proves full payload hold for any occupied row and both free-row writes under the dispatch intent and distinct allocation conditions. Covers both ports preparing together, distinct immediate and register operands and a stalled nonzero shift on four rows. |
| `alu_shift_hint` | An ALU given the precomputed shift amount matches one without it, and both match an independent shift and rotate reference |
| `pointer_masking` | Ssnpm: the base transform at MEM_RS issue gives the Sv39 canonical check, every Bare PMA decode and xtval the ignore transformation's result for every 64-bit base, signed 12-bit immediate and offered PMLEN. The assist starts at the exact transformed address; after an accepted lower part, its upper sector matches the transformation of that constituent address. Checks DDR apertures of 1, 2, 64 and 128 GiB and senvcfg.PMM write legalization. The hybrid tasks prove the `ddc` check of an Integer Pointer Mode access, for any authority, access and masking mode: it decides as the unmasked check at the exact transformed address, refuses what runs past the end of the masked address space unless the bounds are infinite, and an access that it passes and the memory pipeline accepts is made at exactly the address checked, byte for byte, also when the offset carries into the masked bits; it agrees with a check of each transformed byte, except that it refuses an access past the end under finite bounds that hold the whole masked space, where no memory region reaches; the same for the vector head's range check |
| `pm_mode_select` | Ssnpm: for every 64-bit base and immediate, every mode including the never-produced 01, and every other input, `coherent_store_pm_select`'s store PMA verdict and untranslated store completion, which apply the mode to terms of the issued operands, equal the physical map on the transformed base page adjusted by the offset sign and carry, and the completion regions on the transformed sum, with error responses and write-through memory on and off and three cached ranges; the trap value latched before the transform, with its mode, gives the value with the transform first, and `riscv_pkg::exception_tval` equals a selection by cause written out in the harness. Checks DDR apertures of 1, 2, 64 and 128 GiB |
| `coherent_store_pma_twin` | The store page decoder's primitive form (the LUT6s that test seven groups of upper base bits for all zeros and all ones, and the final LUT5) equals its portable form at the 1 GiB and 2 GiB DDR sizes, where its bounded-map form holds those primitives. Both forms open undefined values, verify matching compiled ports and prove every comparison point including the LUT cone, within a 60-second limit (see Primitive twins) |
| `issue_lane_tag_bit` | Compare a generic pair of issue tags with the Xilinx LUT5 and LUT6 pair and a truth table for the first free CDB lane. Every data bit is free. All eight combinations of valid bits and load take have witnesses. |
| `issue_valid_pins` | Compares the wrapper's live-source OR and both INT issue valids, retaining the portable `mem_wakeup_merge` and the wrapper's eligibility logic. Checks tags and packet equality on valid lanes with early wakeup enabled and disabled. An eligible load takes the first free lane only when wakeup is enabled and no store completes. `prove` and `cover` check `CL_PRODUCT_WAKEUP=0` (`LUT4` `16'haaea`) across all 16 live masks, all 16 combinations of occupancy, load eligibility and store completion, and each blocker alone; `product_prove` and `product_cover` check `CL_PRODUCT_WAKEUP=1` (`LUT5` `32'hffff_aaea`) across all 32 combinations including the early multiply offer pin. Each task has a 90-second limit. |
| `cl_product_wakeup` | An early multiply product in INT_RS's lane 1 is the completion the arbiter grants on lane 0 in that cycle, with the same tag and value, unless a flush in that cycle drops it. A dropped product is not granted, and the same flush covers every younger reader of it. All issue tag copies hold that tag, both issue valids equal the data lanes' valids, the registered broadcast of a granted product follows on lane 0, consecutive early multiplies preserve lane 0's registered broadcast and issue tag while lane 1 is idle, a busy lane 1 or staged load keeps lane 1 unchanged, and dispatch's view of lane 1 omits the product. Any completing multiply (integer or carry-less) takes lane 1 exactly when registered lane 1 is idle, the load queue neither held nor took a result the cycle before and the FP admission guard is open, in recovery too. Flush, recovery and hold inputs reach the offer only through registers. This proof covers the packet and the dispatch view; `rs_dispatch_defer` covers the station's match and deferral equations on that view, and the `tomasulo_cl_product_wakeup` simulation covers issue cycles end to end. The shim's tracker, the MUL adapter, the arbiter and the lane merges are real; every other unit's outputs, the flushes and the operation stream are free. The only assumptions are reset in the first cycle and the load-queue contract that a cycle with no staged or captured load leaves no staged load on the next cycle. `prove` and `cover` use the Xilinx LUT cells, `portable_prove` and `portable_cover` the generic form. `prove_cl2` and `cover_cl2` use the LUT cells with two-stage carry-less multiplies. The other tasks use the core's one-cycle carry-less multiplier. |
| `cdb_live_value_restore` | Check independent grants and tree words on both lanes at widths 1, 7, 32, FLEN and 65 (154 in the RVY proof). Witness both tree fallbacks and both orders of distinct live ALU values. The arbiter's grant legality is checked separately. |
| `cdb_fp_progress` | Arbiter-input presentation under the ROB completion budget, not the latency of an FP operation: a result held on the FP_ADD, FP_MUL or FP_DIV input of `cdb_arbiter` is passed over only while both lanes carry results of higher priority. If at most 62 other results are delivered during the wait, that happens in at most 31 cycles before the arbiter grants the result a lane, unless a kill ends the wait first. The budget is an assumption: 31 other live instructions and 31 allocated later, each completing once, in an interval without recovery and with the vector input to slot 6 idle. `rob_occupancy` proves the two limits of 31. The proof does not check that each instruction completes once, and it does not cover the FP pipeline, its result FIFO, the adapters, the slot-6 multiplexer, competing vector results or recovery. Covers reach each slot waiting and a kill. |
| `cdb_arbiter` | The two-lane grant tree equals a reference priority scan. Grants are one-hot per lane, disjoint, at most two, and only to valid requesters, and a kill clears both CDB valid bits and the visible grants. Assumes the ALU value-source rule: a live value belongs to a valid completion and equals its value, and otherwise the fallback value does |
| `divider` | Results equal RISC-V division and remainder at 8 bits, including signed, unsigned, divide by zero, full-width and word overflow, power-of-two divisors, single-entry memo reuse and W forms (`bmc_width8`). At 64 bits, `prove_width64` proves setup, fast-path, power-of-two and recurrence control, held completion and cancellation, unbounded. Arithmetic values and a global latency bound at 64 bits are outside that proof. See below |
| `divider_reach` | At 64 bits, check the radix-16 digit identity, registered multiples, alignment preload, power-of-two shift and remainder bounds with reset free after startup. The depth-40 cover reaches all 21 goals, including maximum length, short quotients, full-width and word overflow, division by zero, unit and equal magnitudes, powers of two, memo hits, negative words, remainders, kills, held completion and restart. |
| `vec_ordered_add` | FP32/FP64 results, all five flags and the delayed valid schedule equal the reference `vec_fma` add operation at depth 20 (`add32_bmc`, `add64_bmc`). Every operand bit, all five legal rounding modes, input-valid gaps and reset are symbolic; neither arithmetic datapath is abstracted. Only the first reset is forced. `add32_cover` and `add64_cover` reach a result, NV, OF and negative zero under the same environment. The four-register result is delayed to match the fifteen-register reference. This checks a bounded pipeline history, not an unbounded induction result. |
| `fp_shim` | Busy exactly while the engine holds an operation, results only while busy and with the tag of the latest operation, a kill frees the engine on the next cycle, and no later result for an operation a flush squashed (a result in the flush cycle itself is the CDB adapter's to drop). `bmc`/`cover` and `bmc_launch_squash`/`cover_launch_squash` abstract the engine with arbitrary latency, results and flags; `real_bmc` and `real_cover` use the production `fp_engine` with `LAUNCH_SQUASH=1` and `PIPELINE=0`. The separate `fp_div_unit` is enabled in `fp_shim_pipe`. Assumes FP_RS issues only while the shim is not busy |
| `fp_shim_pipe` | FMA tracker, 2-stage fast-FP tracker, 8-entry write-port fast skid FIFO, and shared 16-entry result FIFO control by induction (`prove`) and a depth-32 cover. The unbounded `real_prove` checks all 52 assertions by induction with the production `fp_engine` and `fp_div_unit`. The `real_cover` task checks 25 goals with the same engines at depth 16. All four tasks use delayed launch squash and model the FMA and fast pipeline results and flags as arbitrary. A forward wake names the next FMA tail tag or, when no FMA offer is active and the fast skid FIFO stays empty through this edge, the next direct-path fast-pipe tail tag (`p_wake_then_tail` proves `fwd_from_fast_q`, tail tag, and direct FIFO entry for surviving fast offers). A squashed tag cannot complete or wake before reuse, a live tag completes at most once, fast skid occupancy stays at most 5 (`PipeDepth - FastDepth`, proved inductively via `fast_skid_count + sum(trk_valid[2..6]) <= 5`), and total occupancy stays within 16. Assumes a free engine, a pipeline credit and a fresh live tag for their respective issues, and the station's bubble after a squashed engine launch. |
| `fp_shim_fast_pipe_equiv` | Exhaustive depth-6 BMC (`bmc`) with zero assumptions and matching reachability witnesses (`cover`) comparing `fp_shim`'s inlined 2-stage fast scalar FP pipeline (`PIPELINE=1`) bit-for-bit against `fp_engine` across all 36 fast opcodes (`FSGNJ/N/X`, `FMIN/FMAX/FMINM/FMAXM`, `FEQ/FLT/FLE/FLTQ/FLEQ`, `FCLASS`, `FMV.X.*`, `FMV.*.X`, `FLI.*`, `VARITH_F`), half/single/double precision, arbitrary 64-bit operands (including NaN-boxing, sNaN/qNaN, and signed zeros), all 32 FLI indices, and all rounding modes, checking stage-1 forward wake tag, stage-2 `o_fwd_value` and tail outputs, and end-to-end `o_pipe_complete` while proving `o_fu_busy` stays low. |
| `vec_fp_stream` | At VLEN 128, with all three FP input widths and aligned register groups, representative streaming arithmetic, widening and narrowing conversions, broadcast, merge, both scalar slides, ordered and widening unordered sums, divide and mask-comparison encodings check that the production vector FP executor retains each accepted two-lane beat until its tagged packed write (or single final mask write for streamed compares) and accumulates exactly the active element flags. `prove`, `cover` and `ring_cover` use `VRF_REG_DATA=0`; `prove_reg`, `cover_reg` and `ring_cover_reg` use the production `VRF_REG_DATA=1`, including PRE2/READ2. One ownership assertion conjoins the properties, so the induction can use each as a supplement to the others: owned returns, drained idle, one flag notification with exactly the accumulated flags, a nondeterministically selected beat's exact destination, packed data and byte enables of its launched slots through the tag-head cache and write register (for non-compare beats), reset cancellation, one sum addition in flight, and an accumulator register and operand equal to the previous active element's rounded result. Its supporting conjuncts state the beat FIFO's count and pointer relations and the selected tag, and for one instruction at a time a single live context with its pending writes and flags, the instruction's ownership of every queued beat and pipelined write, its kind and registered decode, its registered end-of-instruction and ordered-sum operand choices, and the serial element in flight. Twenty covers include a split return with flags at relaunch, independent divider launches, a younger answer saved first, a saved-only retirement with flags, three iterative tags, waiting on a reservation, reset during reuse, tagged and two-slot writeback, narrowing, merge, both slides and accumulator forwarding. The ring tasks reach a full 32-entry destination ring. Fixed-latency beats return together with arbitrary data, flags, readiness and latency. Divide lanes finish independently after an arbitrary delay. Each predicts availability one clock before its output pulse. A shadow mask and live returns must cover the oldest tag exactly when the executor pops it. The proof checks the saved payloads and every flag update, including cycles with no update. A sum result returns no earlier than the second clock after its launch, since the executor registers its next-step decision in between (the adder itself has three to seven registers). The target does not prove arithmetic or VRF data latency. Instructions issue one at a time, so overlap between instruction contexts is left to `vec_fp_contexts` and the overlap benches. The separate differential suite checks both read latencies, arithmetic and ordered rounding. Both proofs are unbounded (k-induction of depth 4). The cover tasks drop the assertion and map the FIFO memories to registers; `cover`/`cover_reg` search 40 steps, and the ring tasks search to step 100 from just below the first step that can show a full ring (77 and 86), with one unmasked FP16 multiply over eight registers and lanes that hold every result. The six tasks run together in Core and vector serial 7. The proof, cover and ring tasks allow 600, 240 and 300 seconds respectively. The six allowances total 2,280 seconds. |
| `fp_launch_squash` | With the engine-only shim, both launch modes match a launch-gated reference on busy, completion valid and every field of a valid completion. The engines use the multiplier's registered reduction and valid pipelines. Each cycle the four combinational tile products are arbitrary and shared for equal operand pairs. After reset the proof also checks that the launched product is valid on the engine's capture cycle. Unbounded under equal initial data state, no issue while busy and, with `LAUNCH_SQUASH=1`, a bubble after a flushed issue |
| `fp_launch_squash_rs` | The six-entry FP station leaves a bubble after a flushed issue with the wrapper's forward wake, engine gate and pipeline credit. Induction has no environment assumptions. A cover issues a dependent three-source FMA while the engine is busy |
| `fu_cdb_adapter` | Pass-through, hold under back-pressure with a stable payload, a clear on a grant with no new result behind it, on a full flush, or on a partial flush that squashes the held result, and no stale output after a squash. Reset is free after the first cycle, so it also arrives while a result is held; full and partial flushes may coincide and are witnessed together. A completion is never offered for a held or incoming result that a partial flush kills in that cycle, and without grant refill a grant always empties the adapter. The tested one-entry settings include the defaults, `bmc_registered`/`cover_registered` (`REGISTER_OUTPUT=1`, `ALLOW_GRANT_REFILL=0`: the divider, FP and vector-configuration adapters; an idle adapter presents nothing and a captured result appears on the next cycle), `bmc_no_refill`/`cover_no_refill` (`ALLOW_GRANT_REFILL=0`: the FP pipe), `bmc_precomputed`/`cover_precomputed` (`ALLOW_GRANT_REFILL_PAYLOAD_WRITE=0`, `INPUT_YOUNGER_PRECOMPUTED=1`), and `bmc_always_granted`/`cover_always_granted` (`ALLOW_GRANT_REFILL=0`, `ALWAYS_GRANTED=1`, `INPUT_YOUNGER_PRECOMPUTED=1`: memory, keeping all assertions and adding `p_passthrough_exc`, `p_always_granted_held_value`, and mode-specific covers). The always-granted MUL adapter uses an internal age comparison, covered separately by `mul_adapter_grant`. All ten `fu_cdb_adapter` tasks run at depth 12. `fu_cdb_adapter_payload_no_refill` tests the first ALU adapter. Imported caller contracts: `p_input_younger_matches_tag` and `p_valid_result_is_granted` locally restate the standalone assumptions `a_input_younger_matches_tag` and `a_always_granted`, so they serve as imported contract checks rather than independent local proofs; the corresponding upstream obligations are verified in simulation / `coherent_local_atomic` (precomputed age compare) and `mul_adapter_grant` (always-granted valid output unless full-flushed) |
| `fu_cdb_adapter_2e` | Unbounded induction (`prove`, `prove_precomputed`, depth 3), depth-12 BMC (`bmc`, `bmc_precomputed`), and 15-goal reachability (`cover`, `cover_precomputed`) for `fu_cdb_adapter` with `DEPTH=2` against an independent FIFO reference using unsigned extended subtraction for partial-flush age checks. Proves `is_younger` equivalence, compacted valid invariant (`slot1_valid -> result_pending`), exact `o_result_pending`/`o_result_full`/output payload equivalence, live-capture `o_held_value` preservation after idle pass-through, strict drain on quiet grants, full-flush and reset clearing, and watch-tag non-reappearance across independent partial-flush kills of the front slot, back slot, and incoming arrivals. A killed back tag can return in the back entry, which must hold the entire replacement packet. Default tasks assume only an initial reset (`!i_rst_n` on frame 0); `*_precomputed` tasks additionally assume `a_input_younger_matches_tag` on valid inputs during partial flush |
| `fu_cdb_adapter_payload_no_refill` | The adapter with `ALLOW_GRANT_REFILL_PAYLOAD_WRITE=0`, as the first ALU adapter uses it, with both `bmc` and `cover` at depth 12 witnessing pass-through, backpressure hold, flush kill and reset clearing. Assumes no result arrives while one is held, which the wrapper guarantees |
| `cl_multiplier` | All three result slices equal a full polynomial product over GF(2), with reset-cleared valid bits, for the one-stage unit (`prove`, `cover`) and the two-stage unit (`prove2`, `cover2`). The covers include CLMUL, CLMULH and CLMULR completing in consecutive cycles |
| `int_muldiv_shim` | Every tracked integer or carry-less multiply aligns with its unit pipeline. In buffered mode (`DIRECT_MUL=0`), MUL FIFO credits hold under back-pressure and flushes (`<= 4`). In direct mode (`DIRECT_MUL=1`), no FIFO credit cap applies: live occupancy is bounded by `MulPipeDepth` (6), six-stage multiplies and non-colliding four-stage `MUL`s never stall, and full-depth occupancy always presents a valid tail completion. Carry-less tracker entries preserve the issue tag, and the FIFO input selects the carry-less result. `o_div_busy` is high while a divide or a held vector configuration occupies the port and low otherwise. At VLEN 256, `prove_vector` tracks a VSET issue and its tag until acceptance or flush. Both the configuration record and the completion must match this history. The station presents VSET only on a free port and the wrapper accepts only a valid completion. `cover_vector` reaches a VSETVL handoff and a configuration held through two stalled cycles with the divider idle and the port busy. A divide completion carries the tag of the latest divide, a kill frees it on the next cycle, and a squashed divide never completes. Runs with the word multiplier on and off (`*_fallback`) and direct completion enabled (`*_direct`). The base tasks use one cycle for carry-less products, three for MULW and six for `MUL`. The `*_mulw2` tasks use the core defaults of one cycle for MULW and carry-less products and four for low-half `MUL`. Their covers reach consecutive word and carry-less results in both orders. The `*_cl2` suffix selects two-cycle carry-less products in either configuration. Covers for unequal latencies reach a blocked short operation and consecutive completions. Every direct completion must match the preceding cycle's tag preview. Direct-mode covers additionally reach occupancy 5 admission, full-depth occupancy 6 admitting a seventh six-stage multiply on the tail-completion cycle, four consecutive four-stage `MUL`s admitting a fifth on the tail-completion cycle, overwriting flushed predecessor stages without stalling, and partial flushes across ROB tag wrap (`31 -> 0`) at occupancy `>= 5` with a surviving tail completion. Independent per-source live histories check exact surviving completions and tags through flushes and tag reuse. Direct output payloads select the aligned arithmetic result. Assumes a reset on the first cycle and divides presented only while the divider is idle. Arithmetic values, the FIFO output sequence, and liveness are out of scope |
| `mul_completion_tag` | Leaving the MUL result's tag unqualified on invalid cycles changes no adapter state, valid result, or arbiter input. Assumes one initial reset |
| `mul_adapter_grant` | With the real CDB arbiter, the MUL adapter's local grant and the always-granted MUL and MEM adapters produce the same completions and pending bits as stateful adapters, under arbitrary competing results, flushes, and tags; unbounded |
| `mul_low_half` | The single-cycle MULW multiplier returns the low 32 bits of the product one cycle after it takes the operands, for every operand pair. Operands and valid are free in every cycle, and reset is asserted in the first cycle and free after it. This covers back-to-back operations and shows that the latency depends on neither operand; the valid bit arrives with its product unless a reset clears it on the way. The proof writes each operand as `high * radix + low`, with a free `radix` assumed to be 2^17; the solver can then expand the product instead of comparing two multipliers bit by bit. Unbounded. The `*_mulw2` and `*_mulw2_cl2` tasks of `int_muldiv_shim` prove tag alignment, the busy rules and the sign-extended result around this unit |
| `fp_engine_twin` | Compare the normalisation any-bit and partial-select LUTs with their portable form in both the default engine and the specialized pipelined-shim engine. Both forms open undefined values, cut every register, verify matching compiled ports and prove every comparison point including the LUT cone, within a 60-second limit (see Primitive twins) |
| `fp_engine_half` | Half-precision comparisons, minimum and maximum, sign injection, FCLASS and conversions from integers in the specialized pipelined-shim engine equal a reference that works on the binary16 fields and the integer's value: result, flags and completion cycle, for all operands with or without a correct NaN box and every rounding mode. Each operation is launched from an arbitrary engine state that reads idle, so the fixed depth covers every one of them. `fp_leaf_ieee_equiv` covers half-precision division, `fp16_fma_fold_equiv` the multiply-add pipeline, and the SoftFloat comparison in simulation every other operation |

`divider` compares results with Verilog division at 8 bits, where division is
cheap for the solver; the divider uses the same RTL at both widths. A start
captures the operands and operation flags. Preparation and alignment initialize
the recurrence before it consumes them. The 14-cycle bound includes a complete
8-bit operation, with arbitrary operands, kills and accept delays inside that
window. The 64-bit `divider` simulation checks Python integer division and
cycle counts, including early termination and setup cancellation.
Alignment uses an upper bound on the quotient bit length. Each radix-16
step produces four bits, so the first digit can be zero. For example,
64 divided by 7 takes two steps, producing the digits 0 and 9.

Run `./scripts/frost.py formal --target divider_reach` for the 64-bit
invariant and its covers. CI runs all seven tasks in one job. The six
induction tasks use depth 6 so the base case includes a run step and its
registered result. The check of the latched digit first samples that result
immediately beyond the base window. Each query starts a fresh solver.
The five helper proofs each assume only initial reset.
For a running step with reduced remainder `R < D` and correct odd multiples,
`digit_select_prove` checks that exactly one of the 16 trials is selected.
`digits_0_3_prove`, `digits_4_7_prove`, `digits_8_11_prove` and
`digits_12_15_prove` check the actual digit `q` and next remainder `R'`
for each group of selections. With `n` the next four dividend bits, they
check `16R + n = qD + R'` in 68 bits and `R' < D`.

The `prove` task uses these five implications and checks all 30 inline
assertions. These cover the two preconditions on the remainder and multiples,
the initial and remaining steps, the registered quotient and remainder,
and memo capture, preservation across kills, key matching and readback.
Running `--task prove` alone gives a result conditional on the five
lemmas. The arithmetic reference at 64 bits covers each step, without
an end-to-end comparison of every result against division.

### Memory system and coherence

The bounded `coherent_local_atomic` and `lr_sc_retry` tasks follow the MEM
completion through the adapter and the actual CDB arbiter. A competing
multiply can put MEM on the second lane. The checks require a single MEM
broadcast with the complete adapter payload on each valid request, and no
MEM broadcast otherwise. The retry branch uses the broadcast SC value.
The reservation induction is independent of this path.

The `lr_sc_retry` controller advances the tags for LR, SC and the retry
branch, including wraparound. It issues another LR only after a failed SC
retires and its commit reaches the reservation logic. With reset at cycle
0, a cached attempt uses up to 16 cycles through retirement, plus two
blocked cycles at each of six points. These are LR issue and return, both
SC selection edges, and coherent request acceptance and response. The
registered commit adds one cycle. Three attempts therefore fit in 87
cycles through the final notification. A successful cached SC keeps its
reservation until the write installs, which can take three more cycles.
The guard releases within one more cycle. These bounds depend on the
controller and service guarantees in the table below. They exclude stalls
in the front end and repeated interference without a quiet attempt.

The store boundary comparison (`boundary_twin`, 60 seconds) starts at the
inputs to the SQ write stage. Its two production LUT5s decide write launch
and drain completion. The comparison follows the registered address, data,
byte enables and metadata through the wrapper to the five L0 store inputs.
The reference retains the portable selectors and the original LQ address
decode. Its witness records the write-through PMA of the sampled address,
including for SC. This comparison covers the launch port. The later SC
error response uses the separate L0 invalidation port.

Both forms open undefined values, check initialization before and after
flattening, and check all 12 registers on the rising edge of `i_clk`.
Reset and full flush are free inputs. The address and permission D inputs
are compared for every value of the cut state. Each edge therefore makes
the permission equal the predicate of the captured address, including an
idle, reset or flush edge. The strobe comparison also checks zero strobes
when the cut Q inputs pair an eligible address with low permission.
The runner checks both compiled port lists and the unused
function arguments and results. All 739 comparison points must prove,
including six reached from the two SQ selectors.

The four-burst AXI bridge proof checks B-channel stability in one partition and
the other 138 assertions in a second partition. If an edit changes that count,
review the changed assertions and update the count in the proof and its model test.
After a bridge edit makes the eight-burst assertion roster check fail, run
`./scripts/frost.py run python3 formal/update_axi_bridge_groups.py` from the
repository root. The assignment file `axi_coherent_bridge_groups.json` matches
labels or normalized assertion text and unroll order, preserving each recognized
assertion's partition. Regeneration drops absent assertions, assigns additions to
the least populated ordinary partition, and keeps B-channel stability alone.

| Target | Checks |
| --- | --- |
| `mmio_read_pins` | Depth-3 induction checks the 64 data FDREs against the portable word register and the last captured word. Before the first capture the data is unspecified. The separate valid bit becomes known on reset, capture or withdrawal of load valid. Depth-6 covers exercise capture, stall with changing data, replacement, withdrawal and both capture-enable values during reset. The SoC uses the common clock with cached tier and behavioral DDR disabled. The response mux, peripheral logic and reset generator are outside the comparison. Each task has a 90-second limit. |
| `mmio_shield_haltreq` | Unbounded PDR (`prove`) and depth-20 reachability (`cover`, `smtbmc boolector`), each with a 90-second limit and zero explicit formal assumptions. We compose the variable-latency router (`VARIABLE_UNCACHED=1`) and trap unit with a model of the core's read shield for one physical MMIO (`0x4000_0004`) or PBMT=IO (`0xC024_0000`, `LqReadDevice`) head load under arbitrary MTIP, MEIP and debug halt requests. For the two modeled device loads under MTIP, MEIP and haltreq, unbounded PDR proves shielded acceptance, no trap or repeat launch through modeled commit, and a peripheral pulse exactly on physical MMIO acceptance between resets. Five covers reach a Debug halt canceling a live parked read before launch, a sustained Debug halt deferred across modeled commit to Debug Mode entry for each load class, and a sustained MTIP timer interrupt deferred across modeled commit to M-mode timer trap entry (`IntMachineTimer`) for each load class. The modeled load may commit on the response cycle or later, with no progress guarantee. Separate `wfi_commit_guard` tasks check head ownership and conditional progress. |
| `cpu_axi_payload` | After either reset is sampled, an occupied R buffer equals a reference payload captured only on owned R acceptance. The channel select and its one-hot copy match arbitration from the buffered responses, including the winner held across a stall. Unbounded at 64-byte data width and six-bit IDs, with arbitrary initial hardware state and no input assumptions. Covers read stalls, replacement, B arbitration, unowned responses and reset with a buffered read; ownership and drain correctness are outside this payload proof |
| `rvy_fabric_drain` | Within 72 frames, after 56 reset-free cycles the model requires a fetch response on ID 0. It uses independent two-cycle stall limits and selects any eligible read ID. An RVY build's bus port asks for the clear of the low RAM's tags after a CPU reset once every older response has returned, and takes no new request before it is done; an old access to main memory's uncached alias can wait for a line fill through the same port, so that fill passes first. `prove` proves unboundedly by depth-2 induction that each epoch sends at most one fetch AR34 (`p_fetch_ar_once`) and delivers at most one fetch reply belonging to this epoch's AR34 and R34 (`p_fetch_reply_owned`). `cover` (depth 34) binds split beats, fill drain and tag clear to the same access and reaches a drained read, a split write with both beats before reset, a split write with reset rising between AW and W, and a reset during the fill. `mutant_cover` holds the fill back until the clear and reaches the hang; `tests/test_rvy_cap_mutation.py::test_rvy_fabric_drain_rejects_missing_fetch_reply` suppresses fetch R replies (`p_restarts`), and `test_rvy_fabric_drain_rejects_fetch_reply_ownership_mutation` checks the unmutated control and injects early/stale and duplicate fetch replies (`p_fetch_reply_owned`) |
| `frost_tag_controller` | Tiny PDR proves joint safety. Between resets the 153-cycle timer assumes immediate readiness and next-cycle memory service on three slots. No release bound is proved for larger configurations. CI checks the last tag, a data bit and exact error directly by BMC at depths 28, 18 and 16 on tiny, full and line64. The unbounded end-to-end tasks require local rIC3. Between resets each registered reply pulse comes from either a buffered release or a settled bypass on the preceding cycle. Covers reach set/cleared reads, fetch, eviction, fold, refused requests, two simultaneously ready release slots (`c_two_ready_slots`) and a successful settled bypass (`c_successful_bypass`). Six mutant covers break `frost_tag_decide`, `tests/test_rvy_cap_mutation.py::test_rvy_tagctl_release_rejects_mutation` masks slot 1 from `release_ready`, `tests/test_rvy_cap_mutation.py::test_rvy_tagctl_missed_read_reply_rejects_mutation` checks the good-read control (`c_tr_good_read`) and misses slot 1's good read capture, and `tests/test_rvy_cap_mutation.py::test_rvy_tagctl_spurious_error_rejects_mutation` injects a spurious read error on slot 0 (The slot-zero error test requires p_resp_data_passes.) |
| `axi_coherent_bridge` | Safety properties of the AXI4 slave against a reference built from the AXI4 burst rules: B, R and the line request low after a reset edge with arbitrary AXI requests and ingress replies, B and R held until accepted, at most one accepted B per AW, each presented B in AW order with its id and its code (the classification, or SLVERR after an ingress error on one of its lines), and only after its last W beat and every line write it sealed has been answered; R in AR order with its id and RLAST on beat ARLEN + 1, error bursts answering their code with zero data. Each line write carries exactly the bytes of its segment, each from the last beat that strobed it. For an arbitrary byte whose line every read response returns with one value and error bit, every R beat covering it returns that value or SLVERR. Line requests are aligned, inside the region, held until accepted, and use only ids not in flight. Unbounded: invariants tie the reference to the bridge's tables, W engine, assembly register, issue walker, segment queue, read buffer and ids, with induction depth 3. In formal builds the read buffer is a register array with `sdp_dist_ram`'s behavior, so the invariants can name its entries. `prove` and `cover` use 8-byte lines on a 16-bit bus with two bursts and two ids per direction, `prove_full_width` a 64-bit bus with one beat per line, and the `prove_soc`/`prove_soc_held` pair `soc_top`'s 256-bit bus and 32-byte lines with four bursts and ids per direction; all with 16-bit addresses. `prove_soc8_0` through `prove_soc8_8` check all assertions with `soc_top`'s eight bursts and eight line IDs per direction. `axi_coherent_bridge_groups.ys` records each lowered assertion in one partition and rejects missing, duplicate or unassigned cells. B-channel stability has its own partition in both configurations. Both four-burst proofs and all nine eight-burst proofs are required: each assumes only the preceding cycle's assertion results, so a first failure remains admissible in its owning partition. `bmc_soc` checks that capacity to depth 8. `cover_soc` reaches full read and write occupancy, pointer wrap, draining and reuse of every line ID. Its read traces hold RREADY low through full occupancy and a valid R response, return the last allocated line before the first, and reuse an ID while earlier requests remain live. The cover driver uses single-beat traffic; its restrictions apply only to covers. Assumes initial reset, an AXI master that holds its requests until accepted, and an ingress that outside reset answers only ids in flight, a cycle or more later. The reset covers present an outstanding read or write reply as reset asserts. Eventual completion and starvation freedom are not proved; the `axi_coherent_bridge`, `axi_coherent_bridge_64` and `axi_coherent_bridge_32` cocotb benches check completion with timeouts, including reads under sustained writes |
| `axil_reg_bridge` | Unbounded AXI4-Lite channel stability, independent AW/W capture, ARREADY two cycles after a B handshake with AR pending, response conservation, reset cancellation with nothing presented and no register write after a reset edge, aligned read pairs, and equivalence of write offsets, lane data, forwarded byte strobes (`o_wr_strb`) and wide-write enables to the buffered AXI request. `prove` uses the NIC bank, `prove_engine` the DMA bank, and `cover` exercises a pending read winning against another write after B, channel skew, partial wide writes, response stalls and reset. Assumes a master that holds each request until accepted |
| `axi_mux` | Unbounded with three narrow ports and with `soc_top`'s three and four full-width ports. Each incoming channel passes through or holds one accepted beat. Each downstream address handshake consumes exactly one port's offer with its full payload and the port index in the ID. W follows first AW presentations in order, including the same-cycle first beat on an empty queue. Downstream requests hold through stalls. B and R drain only to the named port. Masters hold stalled requests and the slave answers accepted bursts. Consecutive reset edges leave requests quiet. Covers include active offers on the reset edge, a full queue with a held AW, and a W transfer before AW acceptance. |
| `axi_register_slice` | Unbounded induction (`prove`, depth 4) and bounded reachability (`cover`, depth 12) over both `axi_register_slice` and `axil_register_slice` across all five channels (AW, W, B, AR, R): synchronous reset clears VALID and READY outputs, occupancy stays in `[0, 2]` with READY matching `occ < 2`, held-channel VALID and payload stability under arbitrary stalls, and a two-slot reference queue matching every popped beat in exact FIFO order without loss or duplication. Assumes only reset on cycle 0; upstream/downstream handshake and reset inputs are free. Covers full occupancy, simultaneous push-and-pop streaming, backpressure stall and mid-traffic reset clearing |
| `cdc_reset_hold` | The DMA boundary model connects both directions of the fabric and owner reset handshakes. It uses the five-stage reset pairs, two-stage samplers and registered reset wiring of the asynchronous SoC. The owner input combines the equal-length non-fabric request paths. All requests start asserted. Both clocks and all three reset requests are free thereafter. Each reset release requires a fresh hold and a peer sample of both reset pins during that hold. A local fabric reset keeps the owner in reset. After the last request, 14 successive intervals with at least one rising edge of each clock suffice to drain the local request samplers. Each hold clears within seven peer edges followed by three source edges, unless a power-on reset restarts the handshake. Stopped clocks earn no credit. The cover starts from a live link, stops each clock in turn during a reset, injects fabric loss while an acknowledgement returns and reaches release again. The AXI channel proofs check traffic separately. |
| `axi_cdc` | Five AXI4 channel proofs (`prove_aw`, `prove_w`, `prove_b`, `prove_ar`, `prove_r`) use unbounded induction at depth 4 with `DEPTH=4`, `READY_MARGIN=0`, `ADDR_WIDTH=2`, `DATA_WIDTH=8`, `ID_WIDTH=1` and `USER_WIDTH=1`. Clocks may stop independently. Safety assumes reset on tick zero and a fixed choice of reset wiring, with no AXI input assumptions. The source uses either the direct pair output or registered domain resets fed by two-stage `ASYNC_REG` samplers with power-on presets and symmetric two-phase toggle `cdc_reset_hold` handshakes. Each domain pairs with a five-stage `cdc_reset_pair` output and a free power-on reset input that may outlive `i_arst` or reassert independently. The separate fabric pair that can extend the core request is outside the harness. Each clock must sample both FIFO reset pins high before either side releases, including after repeated requests. Two monitors track that overlap. One restarts at every request and shows that a drained release follows a fresh overlap. The other follows the FIFO pins and restarts only when a pin rises with neither held, or on power-on reset. A registered pin follows a request by up to three local edges, so a release under way can still complete and accept beats before the pins rise again. The second monitor keeps the closing window's overlap through that interval, so the release check covers every falling edge and the capacity, order and payload checks run whenever both sides are live. Once a pin rises for the new request, those checks wait for the next overlap. Reset blocks READY and VALID from tick zero. Checks also cover asynchronous assertion of the early taps, lockstep reset copies, power-on clearing of the hold handshakes, absence of late hold reassertion, stable VALID and payload, capacity, and ordered delivery of a re-arming watched beat across unbounded RAM reuse. The proof uses ideal two-flop synchronizers and five-stage reset chains with 116 assertions per channel proof (with release-overlap and pair-copy lockstep checks evaluated in `always_comb` against `gclk`-registered previous values so `formalff -clk2ff` cannot gate them off). At target depth 80 the thirteen covers check delivery on every channel, full AW backpressure, staggered release, stopped clocks, recovery after a mid-transfer reset (requiring both registered resets to assert and a fresh post-release push to deliver) including the hold handshake, an address accepted while both registered pins complete a release after a new request, asymmetric slow-clock release without deadlock, recovery when power-on reset outlives `i_arst`, and RAM reuse after five or more pops on AW at 1:1, 2:1 and 1:2 and on R with free clocks. |
| `cdc_mailbox` | Two-phase toggle-handshake CDC mailbox under free clocks, staggered reset release, and runtime reset re-assertion after traffic, to 50 global ticks (`bmc` and `cover` both at depth 50, adding `c_skew_post_traffic_reset_recovery`, handshakes on source edges during destination reset, and stalled destination edges during assertion skew): destination `o_dst_valid` and `o_dst_data` stay steady across non-edge ticks and unready destination clock edges, at most one transfer is in flight, `o_src_idle` rises only after destination consumption, and every presented or consumed transfer carries the sent payload. Source requests may remain active during either side's reset; each domain's contract is checked under its own reset. Both modes use a three-stage `cdc_reset_pair`, directly or with a one-source-clock launch delay. The SoC debug path uses a five-stage pair and two local samples in each domain. That composition is outside this proof, as are `nic_mac_cdc`'s four mailboxes (`u_rx_limit`, `u_mac_rx_mbx`, `u_tx_cfg_mbx`, `u_pause_ev_mbx`, which use `nic_domain_reset` with `HOLD_CYCLES` release and soft per-domain resets) and `soc_top`'s `timer_snapshot` and `observations` mailboxes (the SoC side combines `rst_core` and `soc_axi_rst`, while the CPU side uses the core pair directly). Unexplored inputs: assumes reset on tick 0; ideal synchronizers omit payload settle time |
| `dc_fifo` | Dual-clock BRAM FIFO (`DEPTH=4`, `DATA_WIDTH=8`) elaborated through `read_slang` and coupled to `cdc_reset_pair`, with both FIFO clear inputs tied low, under free clocks (arbitrary phase, arbitrary ratio, and stopped clocks in reset) and runtime reset re-assertion after traffic, unbounded (`prove` with `ALMOST_FULL_MARGIN=1`, `prove_margin2` with `ALMOST_FULL_MARGIN=2`, depth 3 induction): total unconsumed words stay within `DEPTH`, RAM occupancy stays within `DEPTH - 1`, `o_ready`, `o_almost_full`, and `o_empty` stay conservative with respect to true RAM occupancy, `o_valid` and `o_data` remain stable until a ready read-clock edge, and a re-arming watched transaction proves FIFO ordering and payload integrity across unbounded RAM-entry reuse and the 1-cycle BRAM reload bubble. Reset model coverage: assumes `i_arst` on tick 0 into `cdc_reset_pair`, covering `frost`'s UART TX and RX `dc_fifo` instances when `ASYNC_CPU_CLOCK=1` (`external_reset`), while leaving open those two UART instances under the default `ASYNC_CPU_CLOCK=0` (independent shift-register synchronizers relying on external reset hold width) and `debug_slice_writer`'s `u_req_fifo` (`debug_soc_rst` paired with an independent 2-flop `i_clk_div4` synchronizer in `soc_top`), where `dc_fifo`'s reset-skew hazard is unproved. `cover` (depth 128) reaches RAM-entry reuse across 1:1, 2:1, 1:2, 4:1, and 1:4 divided-clock ratios, full capacity, cold startup before the first take, staggered reset release and post-traffic reset recovery. A separate reload witness requires a take with backlog visible to the reader, one invalid read edge and a valid word on the next read edge. Unexplored inputs: binary pointers are sampled atomically across 2-FF synchronizers (valid in hardware only for phase-related clocks), and depth and width are scaled |
| `sync_dist_ram_fifo` | Synchronous distributed-RAM FIFO at 8 entries to 20 cycles: `o_empty` and `o_full` match an exact occupancy count, both pointer registers follow reset and accepted operations, an empty read alone leaves both pointers and occupancy unchanged, simultaneous push and pop work at full capacity, mid-flight synchronous resets clear state, and a symbolically captured word advances to the head and appears on asynchronous `o_read_data` across pointer wraparound. Assumes an initial reset and assumes overflow (`o_full && i_write_enable && !i_read_enable`, software-paced in `frost`) away |
| [`sdp_dist_ram`](#distributed-ram-readback) | Unbounded last-write and asynchronous readback checks for a symbolic row in four RAM configurations. Each includes covers for an overwrite, a disabled write and a read returning to the row. |
| `mwp_dist_ram` | Multi-write-port LVT distributed RAM (`mwp_dist_ram`) and its one-hot read twin (`mwp_dist_ram_ohread`) elaborated through `read_slang` against an architectural watched-address model, with 4 write ports, 2 staged LVT ports, and 2 narrow ports at 8 entries (`bmc`, depth 12) and 2 entries (`bmc_addr1`, depth 10), plus 0 staged ports at 8 entries (`bmc_unstaged`, depth 10): binary reads match same-cycle staged-over-live priority, dual-narrow staged port priority, 1-cycle staged-LVT read forwarding, drain-cycle live-over-staged priority, and narrow-port zero extension; one-hot reads match binary reads and select bank 0 when `i_read_onehot` is zero. The drain cover reads back a distinct live value after port 0 drains, with both staged ports disabled on the replacing write. Unexplored inputs: `read_slang` two-state initial blocks zero-initialize the LVT and bank RAMs at startup, narrow-port inputs are assumed zero-extended, and `i_read_onehot` is assumed equal to zero or `1 << i_read_address` |
| `cache_mshr_payload` | Per-entry MSHR data and byte strobes equal the reference indexed fill and store merge, including fills that coincide with stores, on every byte that can be read, in a 256-byte cache with 8-byte lines |
| `coherence_store_buffer` | In the RVY tasks a capability store stages both halves of the 16-byte granule, and a partial scalar overwrite clears the granule tag. The mutant cover exercises incorrect tag merges. The word bits on every live record equal the reductions of the corresponding four byte enables. Eight ordered combining records (with sector data, byte masks and tags held in distributed RAM) conserve accepted scalar stores, byte masks and acknowledgements under address-independent delayed launch credit and `i_next_same` combining credit at seven and eight records. Unbounded induction checks immediate visibility of a watched byte at the head, its transfer to RAM on the following edge, sealed payload stability (including data twins sealed by `i_acquire_pair`), registered `o_full` and `o_upper` flags, and the 32-contributor limit; covers full occupancy, claimed combining at eight records, and simultaneous acceptance, pair sealing and installation. A 48-cycle case checks 33 writes to one younger byte behind a delayed head, saturation, successor allocation and complete ordered drain. A cbo.zero write's lower record and its twin hold the block's zeros, sealed: the twin follows its lower record, readiness stays low while it waits for a record, and the write's done follows its allocation; covers reach a twin waiting on a full buffer, a twin allocated beside a pop and a twin at the head. These proofs assume an interface contract of the buffer's controller (credit before a push, claims, pops, seals and acquisitions; a pair acquisition's record shapes, only together with an acquisition, as the controller holds its pair flag afterwards); `coherence_l1d:coh_l1d_buffer_contract_bmc` checks the same conditions as assertions on the L1D that drives the buffer. The buffer's helper lemmas (`STORE_BUFFER_LEMMAS`), which the L1D's one-endpoint zero-line, full-line and withdrawn-put control BMCs and its zero stream line BMC assume, are proven on the L1D's models by `coherence_l1d:coh_l1d_buffer_lemma_prove`, `coh_l1d_buffer_lemma_withdraw_prove` and `coh_l1d_buffer_lemma_stream_prove` |
| `coherence_store_byte` | The ordinary eight-record configuration checks all 130 assertions in `prove` (depth 4) and `cover` (depth 16). Track a nonzero partially merged byte with nonzero tag at the head through seal, an unrelated write, a held cycle and pop. The nonzero tag stresses the standalone buffer. |
| `coherence_read_stream` | Inductive three-miss confirmation, cancellation and cursor bounds across four independent ascending streams (with tree pseudo-LRU replacement and round-robin emission) at 56-bit physical addresses, with demands and second-input hits arbitrary; covers concurrent advance/consume, a second-input advance, page-end saturation and all four streams confirmed simultaneously |
| `coherence_store_boundary` | Reduced ordered stores, loads and atomics with production SQ, router, LQ and L1D; two LQ entries, eight L0 words, core preissue/forwarding controls and an externally supplied SC reservation. Checks acknowledgement routing, launch credit, drain and complete load values through 80 cycles, intervening-load values through 140 cycles, and atomic exclusion through retirement and release through 140 cycles. Deep tasks run on four store records under assumption-free store-count envelopes (`bmc_envelope_four` at depth 114, and `bmc_envelope_intervening`, `bmc_envelope_amo` and `bmc_envelope_sc` at depth 140); in `coherence_store_record_equiv.sby` live store-buffer contents and control are compared unboundedly under the push and access restrictions above while the whole-L1D miter is a 14-frame BMC, and eight records are checked directly to 70 (`bmc_four_8rec`), 80 (`bmc_probe_kept_other_{flow,value}`) and 85 (`bmc_amo_same_8rec`) frames and covered to 120 (`cover_four`). The four-store configuration uses three request endpoints and checks completion identities through 114 cycles on four records, split without cross-partition assumptions into `bmc_four_control` (22 assertions over all four watched stores), `bmc_four_value_0_w0` through `bmc_four_value_0_w3` (`p_load_value` for `WATCHED_STORE=0` across four disjoint, exhaustive post-reset normal-load issue windows with identical frame-0 reset behavior and zero assumptions), `bmc_four_value_1_w0` and `bmc_four_value_1_w1` (`WATCHED_STORE=1` split at `<70` and `>=70`), and `bmc_four_value_2_w0` through `bmc_four_value_2_w3` (the same four windows for store 2), and `bmc_four_value_3` (all cycles for store 3); its eight-record direct check `bmc_four_8rec` checks all 23 assertions to depth 70, and its eight-record depth-120 covers (`cover_four`) require a younger store grant before the head grant, followed by load completion or store and endpoint drain. The depth-140 intervening-load checks run on four records and split without cross-partition assumptions into same-sector flow (`bmc_intervening_same_flow`, 17 assertions), other-sector flow windows (`bmc_intervening_other_flow_w0a`/`w0b`/`w0c`/`w1`, 17 assertions across `<26`, `26..47`, `48..69`, `>=70`), same-sector load-value windows (`bmc_intervening_same_value_w0a`/`w0b`/`w0c`/`w1`, `p_load_value` across `<26`, `26..47`, `48..69`, `>=70`), other-sector load-value windows (`bmc_intervening_other_value_w0a1a`/`w0a1b`/`w0a2`/`w0b`/`w1`, `p_load_value` across `<13`, `13..25`, `26..47`, `48..69`, `>=70`), and the combined frame-139 fatal check (`bmc_intervening_fatal`) paired with `prove_intervening_fatal_sticky`. Same-sector AMO checks require four tasks on four records without cross-partition assumptions (flow, ownership, fatal persistence induction and a fatal-status check at frame 139) plus the eight-record depth-85 direct check `bmc_amo_same_8rec`. Different-sector AMOs use `bmc_amo_other` (14 assertions), `bmc_amo_other_c2b` (2), `bmc_amo_other_home_state` (1), and the two home completion checks described above, together with fatal persistence and frame-139 tasks. The model resets once and has no environment assumptions. An earlier fatal sample persists to the final checked sample. Run the fatal checks through `test_run_formal.py`, which requires a completed frame-139 evaluation. Fast tests require all partition obligations in the registry, exact union coverage, and one CI shard per formal case. The same-sector prefix installs Modified data and covers local AMO release; it cannot reach the home write lookup without a probe or replacement. The different-sector prefix permits the second older store on either sector, covering both a resident target and a home acquisition. Its home cover reaches the AtomicWriteOp lookup and release. Covers also reach load staging at capture, acknowledgement, promotion and drain; the fence target checks maintenance ordering. The harness also wires C2b `l1_write_busy = l1_write_inflight && !l1_write_done` (asserting `p_c2b_write_busy_atomic` and `p_c2b_store_ack_unbusy`) and runs `PROBE_LAUNCH=1` composed tasks: `bmc_load_same_probe_launch` (dropped probe launches beside an overlapping store), `bmc_probe_kept_other_flow` and `bmc_probe_kept_other_value` (independent flow and load-value assertions on the eight-record other-sector model), and `bmc_probe_kept_same` (load reads store 0 while store 1 targets another dword in the same sector), and `cover_probe_kept_{other,same}` (witnessing kept probe-cycle launch, verdict keep, kept-read completion, `store_ack`-cycle probe launch, and `push_prev_q` sector hold on `store_ack`) |
| `coherent_local_atomic` | Reduced production SQ, router, LQ, L1D, atomic guard and MEM completion path check local installation, reservation lifetime and bounded service through 100 cycles. LR creates the SC reservation; SC installation clears it. An unrelated same-set grant and invalidating probe compete with the local owner while a control-entry request is pending. The reduced program supplies translated, nonfaulting operands, ready prefix-store home channels and up to eight finite competing MEM completions, with no reset or fatal stop. Retirement eligibility is modeled with production hold equations; this is not a whole-CPU liveness proof. Covers local release, SC retirement before installation and control requests in each phase. Retirement and completion excerpts have source-equality checks |
| `lr_sc_retry` | The 94-step check retires SC by cycle 86, installs the cached write by 90 and releases the guard by 92. It uses a two-entry load queue, SC table, atomic guard and the reservation and completion logic from `coherent_local_atomic`. Model dispatch, retirement, the retry branch and service of aligned, translated word or doubleword accesses to one fixed local or cached address. Either of the first two attempts can lose its reservation between instructions, on a cached LR response or at protected SC selection. The third has a quiet line. Each service can stall twice in succession. Queue drain and release of the SC hold must coincide at least once in three cycles. No faults, flushes or unrelated memory completions occur. Six covers use prompt service, including two retries and tag wraparound. |
| `coherent_local_owners` | Abstract two-owner contract proves exclusive Modified permission, installation before peer observation, and invalidation cuts for reservations and observations surviving private eviction. A successful start must retain ownership through installation, including under a peer request. Probe and eviction exclusion during ownership is an assumption here and checked on a directed path in `coherent_local_owners_reach`. A failed SC must leave the byte unchanged and create no atomic owner. One witness follows an evicted reservation through peer service and a failed retry. Local installations and peer writes sample independent bytes on each update. Covers require different successive values from each writer and across an ownership transfer. Assumes the shared home routes cuts to all CPU holders before conflicting permission; it does not instantiate a second hart or its routing |
| `coherence_l1d_reuse` | A probe and two loads see the latest bytes after a store merges on promotion. Only invalidation requires an early GetS. See [L1D store way reuse and the next load](#l1d-store-way-reuse-and-the-next-load). |
| `coherence_l1d_progress` | Depth-160 bounded progress for a four-store, four-load scalar burst on the four-endpoint production L1D, with up to two endpoints lent to stores. Per-message environment service has a four-cycle deadline, including shared G/U arbitration and writebacks. Waiting load misses reach C within 100 cycles and borrowed stores within 64 cycles, every response names an issued three-bit ID, the burst completes by cycle 156, the load-priority gate clears by cycle 158, and an eligible lookahead takes Lookup in one cycle. One cover reaches completion, suppression followed by lookahead, and delayed U/W/WA service in one trace. Its driver uses deadline service and queries from frame 112 with every transition retained; the bounded assertion task keeps channel choices free. This scope excludes arbitrary ongoing traffic and unconditional lookahead liveness. Two controller-service mutations must fail their progress assertions. |
| `coherence_l1d_store_grant` | Unbounded induction (`prove`, depth 4, 180-second limit) and bounded reachability (`cover`, depth 20, 240-second limit), with zero explicit formal assumptions, over `coherence_l1d` (`CACHE_BYTES=256`, `WAYS=4`, `MISSES=4`, `STORE_RECORDS=8`, `GRANT_LAUNCH=1`, `PROBE_FILTER=0`, `i_maint_valid=0`). With initial reset, maintenance disabled and remaining traffic inputs free, induction proves that `store_grant_open` equals the conjunction of the live read-turn permission and absence of sampled demand hold, `!(store_read_turn_q && read_waiting_q) && !ref_demand_hold_q`, mirroring the simulation check. Covers reach closure by read turn alone, closure by demand-load hold alone, closure by both simultaneously, and reopening after closure. Separate local `coherence_l1d_filter_overlap` tasks exercise full capacity and probe filters for other properties. |
| `coherence_l1d_grant` | Phase-qualified per-sector ownership closes the unchanged `p_grant_keeps_modified` assertion by unbounded two-step induction, with eight endpoints, one way, stream prefetching enabled and zero/full-line stores disabled. The model uses `HOME_LINE_BYTES=64`, `PREFETCH_PORT=1`, `GRANT_LAUNCH=1`, `WITHDRAW_ABSORBED_W=0` and `TAG_BITS=2`. It holds `i_write_zero` at 0 because `ZERO_LINE=0` removes the store buffer's `cbo.zero` path and requires a configuration that issues no zero writes, although the controller still inspects the input. It consumes the matching independently proved read/local ownership and snapshot facts, with the actual array and endpoints connected. A paired finite schedule checks returned and installed bytes for load, LR, AMO and SC; a separate cover reaches prefetch installation. Directed four-way/home-line/link/withdrawal and dirty/probe/writeback histories are checked separately by `coherence_grant_history`, home grant routes by `coherence_grant_routes`, and private-data home grant classes by `coherence_home_grant`. `coherence_l1d_grant_line` proves the same assertion with stream, zero and full-line stores together. Home-side atomic/probe serialization is proved by `coherence_home_serial`; `coherence_l1d_home` proves the eight-endpoint home premises with direct links. `coherence_l1d_link` proves the home premises through one, two and three register stages and rechecks the grant assertion with writeback withdrawal. |
| `coherence_l1d_grant_line` | The unchanged `p_grant_keeps_modified` assertion holds by unbounded induction with stream prefetching, `cbo.zero` writes and full-line stores enabled together, on the scalar grant proof's geometry (eight endpoints, one way, two 32-byte sets, `TAG_BITS=2`) with both `HOME_LINE_BYTES=64` and `HOME_LINE_BYTES=32`, `PREFETCH_PORT=1`, `GRANT_LAUNCH=1` and `WITHDRAW_ABSORBED_W=0`. Every input, including the zero write and the store queue's hints, is free under the standalone interface assumptions; the array, store buffer and endpoints are the production modules, with no cutpoints. The 64-byte model runs six inductions and the 32-byte model four, each assuming only earlier results: `owned_prove` / `owned_prove_32` (8 steps) prove the 51 read, local ownership, array-progress and hit-path load-kind facts and five owed-twin facts alongside 35 extra checks for 64-byte lines or two for 32-byte lines, `match_prove` / `match_prove_32` (2 steps) independently prove the registered read/store sector match, `array_prove` (5 steps) proves 12 snapshot facts and two controller helpers, `records_prove` (3 steps) proves 43 store-record, endpoint, atomic and GetMZero pair-ownership facts plus two read-acquisition invariants and an overlapped read check, `snapshot_prove` (5 steps) checks the other 25 snapshot facts while `snapshot_prove_32` (5 steps) checks all 80, and `prove` / `prove_32` (2 steps) prove the scalar proof's 27 grant-ownership assertions, including the target and sector exclusion throughout a head store's Acquire phase. Four 64-byte cover tasks reach, from reset, the scalar load, LR, AMO and SC installations, a pending GetMZero pair beside another live endpoint, the stage-1 and stage-2 hit-path load witnesses, a twin installation, a non-store grant hitting its sector, all eight occupied records and a zero pair spanning slots 7 and 0; four 32-byte cover tasks reach the matching installations of that width. The standalone proof retains interface premises (grant classes, atomic/probe serialization, the SC/writeback premise and CPU contracts). `coherence_l1d_home` discharges its home premises at direct L1D inputs with 64-byte home lines; `coherence_l1d_link` extends the 64-byte home-premise discharge and grant assertion to one through three register stages with writeback withdrawal. CPU contracts, four-way replacement and 32-byte home-line composition remain open. |
| `coherence_grant_history` | Nineteen directed cover/BMC pairs compose the actual L1D, home, store buffer, arrays, endpoints and links with eight L1D endpoints and stream, zero and full-line stores enabled together. They check returned bytes, complete installation images and the original non-store-grant/Modified predicate without assumptions. Histories cover borrowed-pair completion under dirty-victim pressure, zero-store arrival and pending-record conflicts, older upper-sector demand, attached prefetch demand, snapshot/clean/flush/regrant, writeback ordering, LR/AMO and absorbed-write SC, including withdrawal and peer readback. The borrowed-pair matrix spans one/four L1D ways, 32/64-byte home lines and zero/two link stages; the home has one way, 512 bytes, four fills (one more than the three stores eight L1D endpoints can lend) and four completions (six for the pending or probe-race history), without the hart's completion reserve; the pending history gives the L1D four store records so that its cbo.zero twin waits for one. Basic histories check 400 frames with completion required by 380; replacement variants check 800 with completion by 780. Byte values come from two arbitrary bases and an arbitrary watched dword, not independent arbitrary values in every lane. These bounded histories do not generalize the scalar unbounded theorem |
| `coherence_grant_routes` | A directed 200-frame cover/BMC pair checks primary-fill forwarding, non-primary waiter wakeup, redispatch and a resident home-engine grant for two private reads to one cold 64-byte home line. The real L1D has eight endpoints, one way and stream, zero and full-line stores enabled; the home has one way, 512 bytes, four fills and four completions, with no link stages. Checks both returned reads, both complete installation images and the non-store-grant/Modified predicate against an arbitrary 512-bit memory image and watched dword, with zero assumptions. Requires all paths to complete by frame 180; this is bounded coverage of the scheduled history |
| `coherence_home_grant` | Unbounded grant-class proofs for the six private-data L1D request opcodes (`port_class == 0`): `GetS`, `LoadReserved`, `GetM`, `Atomic`, `GetMZero` and `StoreConditional`, on non-error results and grants. Other opcodes are outside `p_contract_*` because `allowed()` accepts them by default; the original home assertions remain active. Uses 32/64-byte home lines, three completions, two engines, two fills, one way and two resident lines, with full addresses and arbitrary data; `ULTRA = 0`, `PREFETCH_SLOTS = 0` and `FAST_TAG_LAUNCH = 0`. Separate three-step proofs establish twelve buffer/way-index bounds under the original reset, fatal-stop, Put-alignment and pending-memory-response assumptions. Four-step consumers assume only those proved bounds and retain all original home assertions while checking grant classes and four completion-selector bounds. Five covers per line size reach load, LR, AMO, successful SC and zero-store grants; they have no dedicated `GetM` or `GrantFail` witness. Separate four-step RVY inductions at both line sizes check memory-read, stalled-request and DMA tags under the original four external contracts. Home-side atomic/probe serialization is proved by `coherence_home_serial`; `coherence_l1d_home` proves the eight-endpoint home premises with direct links; `coherence_l1d_link` proves their transfer through one, two and three register stages |
| `coherence_home_serial` | Unbounded home-output atomic/probe serialization for all eight legal L1D request identities, using the identical 64-byte `coherence_home_grant` model (three concurrent completions, two engines, two fills, one way and two resident lines). After a successful atomic GrantM handshake, no same-address probe is offered until release; after CheckSC, every same-address ProbeRead retains the checked transaction identity until release. Four-step induction proves 46 assertions using only earlier `range64_prove` and `boundary64_prove` results and their four original environment assumptions. The 24 reset covers replay an AMO grant, SC grant and checked SC read probe for every identity; both grant covers require a blocked same-address successor. `coherence_l1d_home` proves the eight-endpoint SC/writeback exclusion and transfer to direct L1D inputs. `coherence_l1d_link` proves transfer through one, two and three register stages. |
| `coherence_l1d_home` | Unbounded eight-endpoint SC/writeback exclusion and all sixteen original home premises at directly connected L1D inputs, with stream prefetching, zero and full-line stores enabled together, one way and 64-byte home lines. The actual home has three concurrent completions, two engines, two fills and two resident lines. Staged induction proves the home input contracts, packet metadata, read/local ownership, request classes, read-slot facts, routing and the registered read/store sector match. Eleven three-step tasks check the joint snapshot and interface conclusions using previous-cycle peer checks. Nine supporting tasks prove the GetMZero record shape and the upper-sector conflict condition for each selected slot so the store lookup task can use these facts at the same clock sample. The 23 original CPU contracts are the external assumptions. A DMA requester and free-latency memory responder drive real channels. The direct-link driver leaves errored DMA requests pending; the linked model below covers completion and later traffic after a DMA error. Five reset-cover profiles reach SC GrantM and GrantFail, the checked SC read probe, ordinary and absorbed same-sector acknowledgements, other-sector writeback beside SC GrantM, and all eight live endpoints. Those 33 tasks use the scalar build. The hybrid `rvy_tags_prove` checks the read source, stalled read data and zero tags on memory reads by four-step induction under 24 CPU contracts. The 150-frame hybrid `rvy_endpoints_cover` checks reachability of all eight endpoints, both tag transfers and the first writeback of the prefix store with its exact address, tag and 128 data bits. `coherence_l1d_link` handles one through three register stages. CPU-side contract discharge, four-way replacement and 32-byte home-line composition remain open. |
| `coherence_l1d_link` | Unbounded eight-endpoint composition through the production shared D/C credit links and P/R/W/WA/G/U channels, with one, two and three register stages. Matched earlier stages prove the home input contracts and private ownership and metadata; the joint induction asserts all sixteen home premises at the L1D inputs, including atomic/probe serialization, checked-SC identity and same-sector SC/writeback exclusion. A final two-step induction proves the unchanged `p_grant_keeps_modified` with `WITHDRAW_ABSORBED_W=1`. One-way caches, 64-byte home lines, eight store records, stream prefetching, zero and full-line stores enabled together; the original 23 CPU contracts remain. Nine reset-cover profiles at each depth reach and replay all 66 checks, including both writeback paths, AMO/probe overlap, a non-store grant hitting its sector and grants for every endpoint. CPU-side contract discharge, four-way replacement and 32-byte home-line composition remain open. |
| `coherence_l1d_sc_acquire` | Single-endpoint EP0 read exclusion during atomic ownership, with independent credit and stall checks. Both phase decoders have an induction proof and six directed cover goals. |
| `coherence_l1d` | Control and store-data checks run through 40 cycles with one or three endpoints. The three-endpoint prefetch BMC and assertion-enable cover use a streaming model at depth 34. Each single-endpoint zero/full-line control model, with or without absorbed-put withdrawal, retains all 221 assertions in disjoint 163/42/16-check partitions, with unchanged histories, assumptions, covers and depth. Control checks also run with eight endpoints and look-ahead in these tasks: a 42-cycle task that issues the stream cover's scripted loads with stores off and no replies for 24 cycles and arbitrary replies afterwards; a matching 42-cycle task for its five wide payload identity and hold assertions; five disjoint 32-cycle tasks with free inputs and stores enabled (pairwise endpoint distinctness, store head/exclusion, store acquisitions/bounds, grant/probe/snapshot checks and the control complement) that leave out the five shared payload assertions; two matching 24-cycle tasks with arbitrary inputs and no stores, one for the five payload holds and one for every other assertion; an 8-step induction with arbitrary inputs and stores that proves the read ownership lemmas, a lookup's read staying valid and unready until the lookup or the hit path answers it, the registered kind of the selected read outside a shadow lookup the hit path answers, and that a lookup of a slot whose hit the hit path holds is a shadow; an 8-step induction proving 53 snapshot invariants from the read ownership, array-progress and hit-path load-kind lemmas; a 4-step word-level Boolector induction (`coh_l1d_stream_path_slots_prove`) proving the 22 `PATH_SLOTS_PROOF` hit-path slot and answer lemmas (`p_bounded_path_slots`, `p_bounded_path_answer_once`, and `p_ps_*`) on the identical full-array stream model using only the 45 ownership and local lemmas from `coh_l1d_stream_owned_prove`; a 3-step word-level Boolector induction (`coh_l1d_stream_read_status_prove`) proving 11 read-status, read-turn, grant-attribute, atomic-identity and `p_snapshot_put_owner` assertions on the full-array model using the prefetch-conflict identity and the upstream ownership, snapshot (excluding `p_snapshot_put_owner`) and path-slots lemmas; an independent PDR proof (`coh_l1d_stream_snapshot_hold_prove`) proving `p_snapshot_credit_image` and `p_snapshot_hold` on the full-array stream model with no lemma assumptions; three disjoint PDR partitions (`coh_l1d_stream_prove`, `coh_l1d_stream_store_prove` and narrowed `coh_l1d_stream_data_prove`) covering the remaining 138 control, 2 store and 8 array/shadow/lookup data assertions (completing the exact 161-assertion unbounded partition) using the prefetch-conflict identity, the read ownership and local lemmas, and 13 snapshot lemmas including `p_snapshot_absorbed_clean` and the 12 array-consistency lemmas; and the independent PDR `coh_l1d_stream_outlier_prove` checking the five shared payload assertions for the grant multiplexer, local image, load payload, reply holds and snapshot credit data (`p_snapshot_credit_data`). The induction lemma tasks use the full-array stream model and assume nothing from the PDR partitions or downstream consumers. The ownership induction also proves the five local stability facts, the captured prefetch class of a grant lookup, and the load kind of an unanswered shadow lookup. The 42- and 24-frame control BMCs retain 242 checks (after combining five bounded loop invariants into named universal reductions), the five 32-frame free-stream tasks check 226 of them and the stream inductions including `coh_l1d_stream_free_data_prove` cover the remaining 16, and the independent outlier proof covers their five complementary payload checks on a free-input, stores-enabled model that includes the scripted and no-store specializations. The matching 42- and 24-frame payload BMCs also check those five assertions at their original bounds. The BMCs assume no outlier facts. The five unbounded stream partitions leave out the pairwise distinctness of live endpoint lines, the store-record address and acquisition checks, the prefetch window and prefetch acquisition window checks, the atomic exclusion checks, the 32-cycle pending-probe bound and a few smaller ones, which only the bounded tasks check (while the hit path's slot and answer checks `p_bounded_path_slots` and `p_bounded_path_answer_once` are proved unboundedly by `coh_l1d_stream_path_slots_prove`, and `p_borrowed_store_limit` and `p_store_endpoint_limit` are proved unboundedly by `coh_l1d_stream_store_limit_prove`). The arbitrary-input tasks retain their shorter bounds; the eight-endpoint stream behavior is first reachable at cycles 28 to 37, so the scripted task is the one that reaches it. The 32-cycle pending-probe service bound is not reachable in the bounded eight-endpoint tasks; the one- and three-endpoint tasks check both through 40 cycles. The scripted task's optional fourth load falls at cycle 48, after its depth. The two scripted tasks have complementary assertion selections and assume nothing from each other. The read-status reference places a load endpoint's answer in its grant's first lookup cycle and a hit-path answer in its third stage when bypassed straight to the output register or its fourth stage otherwise. The control tasks check that the hit path holds valid, unanswered load slots, that its answer is the slot's only completion, and that a lookup of a slot whose hit it holds is a shadow; the bounded tasks also check that the shadow's tag result agrees with the hit path's. The answer checks enforce word exclusion on the initial hit-port offer and retain sector exclusion on controller reads. The store-data tasks check that a hit-path answer of the watched sector holds its byte as of the hit path's read edge, and a word-0 data task runs with four ways and three endpoints. The W-port selector samples the put slots before the edge, so it can select a slot that an absorbed acknowledgement cancels on that edge; a 2-step induction (`coh_l1d_put_select_prove`) with no input assumptions checks that a selection pointing at a slot without a put is released on the next edge. A 2-step induction (`coh_l1d_window_q_prove`, `MISSES=8`, `STREAM_PREFETCH=1`, `PREFETCH_PORT=1`, `ZERO_LINE=1`, `FULL_LINE=1`) with only initial reset and zero input assumptions proves `p_bounded_lookup_in_window_q_exact` (that registered `lookup_in_window_q` equals `lookup_in_window` on every `Lookup`, `LookupWait`, and `Acquire` cycle of a `PrefetchOp`). `coh_l1d_stream_answer_cover` (`MISSES=8`, `STREAM_PREFETCH=1`, `READ_ANSWER_PROOF`) uses a read-and-grant stimulus to reach `grant_attached_service` on a speculative grant (`grant_prefetch_q`) at depth 64 while retaining all 13 `p_answer_*` assertions. `p_store_yields_read` (which guards the narrowed `store_grant_head_waiting` read-turn clear) is removed by `coh_l1d_stream_prove`, checked without stream prefetching in `coh_l1d_multi_store_bmc`, checked with `i_write_mask` tied low in `coh_l1d_stream_bmc` and `coh_l1d_stream_free_nostore_bmc`, and checked to depth 32 with stores and streaming enabled in `coh_l1d_stream_free_store_bmc` (too shallow to reach two speculative endpoints behind a store hit and queued read, which simulation pins in `test_coherence_l1d_stream.py`). A 40-cycle free-input cover task (`coh_l1d_path_cover`, built with `PATH_CONF_BITS=3` so four store-miss-coincident hit-path misses release deferral within depth 40) reaches eight events: a hit-path answer, a shadow lookup that answers nothing, a shadow miss that acquires, the hit path's refusals for a sector holder, a probe and the array, a low-confidence shadow lookup during a pending store miss (`c_path_low_conf_shadow`), and confidence re-arm on a stage-3 hit while released (`c_path_conf_rearm`). Four narrow-counter tasks (`PATH_CONF_BITS=1`, where one store-miss-coincident hit-path miss releases deferral and the next hit re-arms it) verify the release and re-arm covers (`coh_l1d_conf1_cover`) and check the stores, paths, and three-endpoint store assertion BMCs through release and re-arm at depth 40 (`coh_l1d_conf1_stores_bmc`, `coh_l1d_conf1_paths_bmc`, and `coh_l1d_conf1_multi_store_bmc`). Checks that the answer goes to an eligible read, once per acquisition, run in simulation. Separate conflict proofs check both address-selector values against an independent reference with arbitrary controller state, and separate 2-step induction proofs (`coh_l1d_rd_match_prove`, `coh_l1d_rd_match_multi_prove`, `coh_l1d_rd_match_multi_stream_prove` and `coh_l1d_rd_match_stream_prove`, keeping only the initial reset assumption) check that `rd_store_match_q` matches every store record's sector address for every valid read slot; the control and upper-sector tasks that assume these identities use their matching proofs. The one-endpoint zero-line, full-line and withdrawn-put control BMCs and the zero stream line BMC also assume five store buffer lemmas (`STORE_BUFFER_LEMMAS`), because the buffer copies the youngest record's sector and contributor count into single registers for its combining compare and a bounded check otherwise rebuilds their agreement with the records from the write history at every frame: the head and next pointers agree with the record count, the copied contributor count equals the youngest record's, and, while since the last reset no write has allocated a record in a full buffer and no pop has found it empty (which `p_bounded_store_launch` and `p_bounded_store_pop_pending` assert), the count stays within the buffer, the valid flags mark exactly the counted records from the head and the copied sector equals the youngest record's. `coh_l1d_buffer_lemma_prove`, `coh_l1d_buffer_lemma_withdraw_prove` and `coh_l1d_buffer_lemma_stream_prove` prove them by 2-step induction on the zero-line, withdrawn-put and zero stream models with every other assertion, every assumption and every cover removed; the zero-line model's free zero write also covers the full-line models, whose other differences are covers. Fast tests pin the lemma reads and their counts beside the unchanged assertion counts. Planted bugs check both directions: a twin allocation that leaves its sector unrecorded fails the sector lemma, and an upper-sector flag set across blocks, which keeps every lemma, still fails `coh_l1d_zero_bmc` and `coh_l1d_zero_stream_line_bmc` with the lemmas assumed. Stream tasks check speculative endpoint isolation and cover demand attachment, two speculative endpoints, a resident hint followed by checking and acquiring its absent successor, LR/AMO admission beside hint acceptance, and used, empty or cancelled demand opportunities between buffered grants. Grant-turn covers use three endpoints and include a held probe reply. Local ownership induction leaves selected array response fields and `update_ready` arbitrary, keeps the [write completion pipeline](#overlapping-l1d-writes) connected and checks service exclusion, saved identity/image and installation before release, with one or four ways. Ownership induction also proves local and SC lookup address identities. Sector induction checks the registered conflict sample and admission beside live endpoints under those two unbounded facts. Each sector task requires its matching owner task; their parameters, inputs, cutpoints and interface assumptions match. Ownership induction assumes twelve facts that the `coh_l1d_local*_owned_prove` tasks prove by 8-step induction: a failed read's slot is still owned on the cycle after its grant; an atomic's pending write data, its write update, its grant and endpoint 0's AMO or SC acquisition belong to the atomic in service; the local phases serve a local atomic, which stays active and in service; a failed local SC holds no grant or write; and a read lookup's registered kind is its read's. Those tasks also prove endpoint 0's phase across a remote atomic, the read ownership lemmas and a lookup's read staying valid and unready, with the same cutpoints and interface assumptions, and assume nothing from the owner or sector tasks. Fast tests enforce the model match, task registration and CI membership. Three independent 80-cycle scheduled real-array tasks check arbitrary-byte preservation and deferred probe data, wide payload identities and holds, and every other assertion. They share the original schedule and interface assumptions, with no cross-partition assumptions; their assertion selections are complementary, so new assertions enter the control task. Covers reach local SC failure, completed installation and a probe reply after release. Selected-SC reservation stability is an interface assumption here; the local CPU composition derives it from LR and the production clear paths. Thirty-one tasks drive cbo.zero writes (`ZERO_WRITES`): the nineteen zero tasks, the four zero-line withdrawn-put tasks, the store buffer contract task, the three store buffer lemma tasks, the three zero-enabled read-match inductions and the wide cover. They build the L1D with full-line stores as well; the full-line tasks build the same checks with the zero write held low, and the others build without the zero path and full-line stores and hold the zero write low. With one and three endpoints, the zero BMCs check that a GetMZero starts from a lower zero record followed by its own same-block zero twin, or from a full pair's lower record followed by its unacquired full upper record, not a wrapped head twin, and whose upper sector no endpoint, frozen PutM or older record holds, so the registered sample still matches; that a twin, zero or data, never acquires through look-ahead; that a GrantMZero owes exactly the twin of its own lower record; that while the twin is owed it is the head, its endpoint is live without Done (endpoint 0 keeping its write-back reservation) and only `TwinOp` installs it; that the prepared acquisition-endpoint update keeps the endpoint while the twin is owed and through `TwinOp`; that `TwinOp` writes a zero twin's zeros, or a data twin's own bytes, Modified over the whole sector at the twin's address, once; and that its victim takes a slot that holds nothing. The depth-40 zero payload task checks the five store payload properties with zero writes, without repeating or assuming the zero-control properties. The zero-control task retains every zero-line property at depth 40 and additionally assumes three buffer-state invariants from the standalone, assumption-free `coh_l1d_zero_buffer_prove`. That component task uses the same four-record parameters and observes invalid occupancy changes without restricting any input. `coh_l1d_zero_buffer_cover` reaches four occupied records with the invariants active. CI requires both component tasks and the BMC to pass. A fast model check preserves the input model, property selections and depth. The covers reach a twin installation, a twin installation that freezes a Modified victim, a look-ahead GetMZero, a twin waiting on a full buffer and a lower record that falls back to GetM. The single-endpoint task checks all four covers with the SMT bounded cover engine and Yosys witness replay, to depth 80 within 14,400 seconds. Queries begin at frame 48 because the dirty-victim event requires several completed transactions; every initial state, input constraint and transition from reset remains in the model. Its cover-only public-input profile leaves scalar and zero writes, addresses and grant/release scheduling free, with loads, maintenance, probes and atomics idle and consumers ready. Each cover has a store-only scenario; the profile narrows only the existential search. The zero control and payload BMCs keep every input free. The tied ports lose only their input flags before the constants are connected, so the backend cannot alias a constant to a free input. The fast model check preserves reset and the interface assumptions, permits only the listed input bindings, and rejects hidden constraints, cutpoints, removed covers and changes to the query window. An independent guard pins the zero-safety models (the control, multi-endpoint control and payload BMCs with every input free, and the 31-frame stream tasks with the store queue's hints free) and their sources, scripts, engines and bounds, and rejects cover-only bindings, hint tie-offs, SMT constraints, reset changes, assumption removal and dropping the request assertion; a second guard pins the seven full-line and withdrawn-put safety models the same way. The zero stream tasks run 31 frames with three endpoints, enable stream prefetching alongside zero writes and full-line stores, leave the store queue's write-more hint and same-sector claim free, and assume no control property. `coh_l1d_zero_stream_line_bmc` checks that a `GetMZero` starts only when the record's own same-block twin follows it (`p_zero_acquire_line`), assuming the store buffer lemmas; `coh_l1d_zero_stream_hint_bmc` checks the two original stream properties, that no prefetch acquires a sector a twin or an acquired record holds and that no non-store grant installs over a Modified sector; and `coh_l1d_zero_stream_upper_ep0_bmc`, `coh_l1d_zero_stream_upper_ep2_bmc` and five `coh_l1d_zero_stream_upper_ep1_*_bmc` tasks check that no request for the upper sector is accepted while an endpoint holds GetMZero through Done (`p_zero_no_upper_request`), one holding endpoint at a time. Endpoint 1's case is split again by the operation in `operation_q` when the request is accepted (read, store, look-ahead, prefetch, and every other operation). The three endpoint cases together are that property, and the five parts together are endpoint 1's case. Earlier runs measured about 2.5 minutes for the two original stream properties, 23 minutes for the twin rule, 46 and 10 minutes for the endpoint 0 and 2 cases, and 846, 229, 27, 35 and 24 seconds for endpoint 1's parts (155 minutes as one task); the property as one task grew about 1.7 times per frame. Endpoint 0, endpoint 1's read and prefetch cases, and endpoint 2 use CaDiCaL; the remaining upper-sector cases use Glucose. The depth-230 `coh_l1d_zero_progress_cover` (queries from frame 192, with every transition from reset retained) uses a store-only public-input schedule to reach a full buffer with an older head twin and a youngest lower zero awaiting its twin, then installs both target sectors as Modified zeros and sends Done. It covers both different-block and same-block head twins; these are bounded reachability witnesses, not a liveness proof. The depth-250 `coh_l1d_zero_stream_bmc` occupies both load endpoints, leaves an unowned load of the target upper sector, then fills all eight records before releasing the load endpoints. It checks upper-sector request exclusion, Modified-sector grant preservation and completion of the target zero after the dropped load retries, using only public-input scheduling constraints. `coh_l1d_zero_request_cover` has a 2400-second allowance and queries from frame 241 and witnesses the same schedule after the retry and zero completion. Both scheduled covers keep word operations for BTOR2 unrolling and retain every transition from reset. So each of the four 31-frame stream properties is checked with the hints free. No 31-frame stream task holds the hints low: such a task would be subsumed, since with the hints free these tasks check every trace it would, and a fast test requires each of the four properties, or all of its cases, in a task of this model with both hints free at depth 31 or more. The longer named stream regression constrains public inputs to reach the eight-record history. The three scheduled zero tasks keep the store queue's write-more hint and same-sector claim low. Their scalar fillers use consecutive 64-byte lines within one page to retain deep store credit after the head miss. The fillers still compete for the same set in the one-way model. Five matching full-line tasks (`coh_l1d_full_*`, `FULL_LINE=1` with the zero write held low) check `GetMZero` pair acquisition from two adjacent fully masked scalar records, sealing of the upper record as a data twin, `TwinOp` installation of the data twin's bytes before `Done`, gather and pair windows, and store payload conservation at depth 40 (depth 30 for three endpoints), with covers at depth 80 reaching a sealed head pair, a data-twin `TwinOp` installation, a `GetM` fallback and a three-endpoint look-ahead pair. One more cover task reaches the gather and pair holds and claimed credit at seven and eight records with one endpoint (`coh_l1d_full_hold_cover`). The bounded control checks do not reach two full-line paths, so their properties about them are not exercised: a look-ahead pair's data twin completing on its borrowed endpoint (no free-input trace of 40 cycles or fewer does) and a data twin whose installation freezes a Modified victim (a store-only cover search found none within 40 cycles); the [roadmap](../ROADMAP.md#verification) lists the directed schedules that would reach them. `coh_l1d_buffer_contract_bmc` checks on the L1D, as assertions, the interface contract that the store buffer's own proofs assume of their controller (credit before a push, the claim and its sector, pops, seals, acquisitions and a pair acquisition's record shapes), with zero and full-line writes, the store queue's hints free and three endpoints at depth 30. The single-endpoint full-line, zero-line and withdrawn-put control BMCs run on the Glucose backend. The withdrawn-put control partitions (`coh_l1d_withdraw_{full,zero}_{bmc,stores_bmc,grants_bmc}`) and two payload tasks (`coh_l1d_withdraw_{full,zero}_payload_bmc`), all at depth 40, repeat the single-endpoint control and payload checks for full-line and zero-line stores with `WITHDRAW_ABSORBED_W=1`. Non-wide one- and three-endpoint tasks narrow `STORE_RECORDS=4` and `STREAM_COUNT=1` so they stay inside their CI allowances, while the eight-endpoint stream tasks keep `STORE_RECORDS=8` and `STREAM_COUNT=4` and the store-buffer contract, full-line hold cover, and scheduled eight-record zero tasks keep `STORE_RECORDS=8` with `STREAM_COUNT=1`. `coh_l1d_wide_cover` (eight endpoints, eight store records, four streams, zero and full-line stores) covers two and three live borrowed store endpoints, three and four live prefetch endpoints, a read held by a registered store match, and a read captured on a `cbo.zero` twin-allocation cycle |
| `coherent_hart_cache` | **Partly addressed:** unrestricted four-record maintenance remains unproved. The separate `coherent_hart_cache_production` tasks now check four-record drain and publication on production L1D/I-cache RTL; the original unbounded proofs below still concern the scoped behavioural composition and do not establish its refinement. The retained-snapshot schedule reads the first CPU store through instruction fetch and the walker, installs a second masked store, then checks a fenced instruction refill and another walk. Both values use the same Modified copy and one GetM. A second schedule installs the younger store between the older dirty R and its update acknowledgement, checking the older image through the result. The unbounded maintenance composition models one, two or four scalar stores using behavioral L1D/I-cache models and scoped home/PTW environments (a single modeled sector, fixed resident-home decisions, and scoped CMO/cut/PTW abstractions — compositional boundary with the production L1D/home proofs rather than a whole-production composition). It allows the private copy to retain Modified permission or be evicted. The installed version at R follows the read through its home update, grant and eventual response. An absorbed PutM keeps its frozen owner and sampled version through the writeback acknowledgement. `coh_hart_maint_owned_prove` checks 265 auxiliary invariants (one: the Zicbom requester stays idle, as the composition presents no request) and 21 original assertions by 8-step induction without assumptions. They cover image transfers, scalar provenance, request and fill identity, invalidation epochs and walker response/drain phases. `coh_hart_maint_prove` reads the same model, assumes those 286 facts and checks the remaining 89 original assertions by PDR (one is the per-port completion check of the Zicbom requester's port). The free-state PDR pair (`coh_hart_maint_free_owned_prove` and `coh_hart_maint_free_prove`) checks the same 286 facts and 89 residual assertions unboundedly with arbitrary per-cycle driver inputs and initial values preserved through memory mapping and optimization. Each consumer assumes only the facts its independent task proves. Fast tests enforce the model match, independent lemma selection, task registration and CI membership. A separate deterministic 240-cycle schedule supplies 67 scalars, alternates the parallel and row reads in John Goodacre's L2 latency design (`decision_spec`), holds installation until four of the eight records are occupied, and checks drain, fence completion and instruction/PTW publication of the distinct final scalar. Covers require four of the eight records, fence completion and both consumers (filling all eight records in the single-sector private-cache model with 32-contributor combining would require 194 stores and over 500 cycles, past the 240-cycle maintenance BMC budget; full eight-record occupancy and saturation are covered directly by `coherence_store_buffer` and `coherence_l1d`). `coh_hart_maint_owned_cover` (depth 46, `skip 34`) witnesses the ownership lemma paths on the composed model without `COVER_MODE`, while `coh_hart_maint_four_free_bmc` (depth 220) and `coh_hart_maint_four_free_cover` (depth 220, `skip 70`) extend the `COVER_MODE=1` four-record directed schedule to witness error/discard-drain, Put, and upper-sector IF paths (per-task limits live in `formal/coherent_hart_cache.sby`; unconstrained per-cycle deep BMC at depth 220 hit a SAT scaling wall at frame 25, so unbounded per-cycle freedom rests on the PDR pair above) |
| `coherent_hart_cache_production` | Four 200-frame BMC tasks and a matching cover instantiate the production L1D, I-cache, eight-record store buffer, maintenance sequencer, endpoints, bridges and walker; `coherent_hart_cache_models.sv` is absent. The original scoped home array/service environment remains. A directed driver sends 97 scalar stores, holds the external home grant until four actual records are occupied, drains them, fences, then fetches and walks. Each record can combine 32 scalars; the driver does not force internal eviction or installation. The BMC tasks exhaust all four final PTE RSW values; the global bit remains arbitrary. As in the original four-record program, additional DMA requesters remain idle (`COMPETING_DMA=0`). The publication cover uses RSW value one, distinct from reset data. An extension with competing DMA requests was stopped after rapid SAT growth; concurrent DMA and unrestricted control schedules remain outside this production task. The 98 active assertions comprise 45 in the harness, 33 in `coherent_hart_cache.sv` for C-channel arbitration, IF/PTW slot tracking and maintenance, 18 across six line bridges and two in the instruction cache. Each miss slot checks its registered response ID against the primary or first waiter. The publication and maintenance cross checks include both ID assertions as well. There are zero assumptions and one cover requiring four occupied records, fence completion, IF publication and PTW publication in the same execution. The observer records each completed publication. Cover queries start at frame 185 while retaining the complete reset prefix; the BMC checks every frame. The older model tasks have 15 assertions in the behavioural cache modules in place of the two miss slot checks. The production reference compares all 256 line bits against the updated word zero plus three untouched words from the initial home image; the behavioural model reference still expects four replicated words. Using the model image with production RTL produced a replayed failure at frame 172, which this reference correction fixes without masking any line bits. This is bounded production coverage of the maintenance scenario, not an unrestricted production-cache proof or an abstraction refinement. |
| `coherent_hart_cache_publication` | The hosted `bmc` holds grants until four store records fill. By frame 199 both neighboring DMA requests must have been accepted and IF, line and walk responses seen after the fence, including an access fault on an injected PTW error. The hosted `dma_bmc` checks and `dma_cover` witnesses a separate coherent read of the stored sector after a fence despite G, C and U stalls. See the publication checks below for the bounds and assumptions. |
| `coherence_store_home` | **Partly addressed:** independently varying per-cycle store, memory, mask and backpressure schedules remain unproved in this composition. Production L1D and home preserve a watched byte through sibling sectors, distinct rows and a conflicting hashed home set with the younger row resident. The conflicting addresses use different physical index bits that map to the same hashed row. The pressure schedule holds two dirty victims and endpoint releases before a load grant and probing DMA read complete. The wide schedule (`bmc_wide`, `bmc_wide_second`, `cover_wide`) composes six L1D endpoints and four home fills across four distinct rows, reaching all four concurrent live store endpoints (head plus three borrowed endpoints) before checking the DMA read of the watched borrowed row. The DMA consumer checks demand, grant, completion and release identities. Bounded safety and progress checks use deterministic delayed memory responses; covers require completed consumers. The `link_` tasks repeat the sibling and pressure schedules with one register stage between the L1D and the home (the cluster harness's `LINK_STAGES`). Their BMC tasks use 300 and 420 frames with 60 more cycles of progress bound. Each bounded schedule has first- and second-watched-byte tasks; together they cover both values of the one-bit watch choice with arbitrary byte values. The bounded checks canonicalize packed word selections before bit mapping. Both wide BMC watch choices also compact their combinational AIG with `dc2` before `bmc3 -g`; the transition relation, all 16 assertions and the 360-frame bound are unchanged. The conflict and pressure covers use Boolean optimization before BTOR export, with one cover and its byte-pattern assumption checked after optimization. The links' own checks (every always-taken message taken, every mirrored offer held until its handshake returns, credit counts) are assertions there. `bmc_free_siblings` (depth 260), `cover_free_siblings` (depth 260, `skip 105`), `bmc_free_pressure` and `bmc_free_pressure_hi` (depth 380, partitioning the one-bit `i_mem_order_low` choice exhaustively across both reply orders without assumptions), and `cover_free_pressure` (depth 380, `skip 225`) run directed staggered-ready regressions via `coherence_store_home_free_cover_wrapper` (per-task limits live in `formal/coherence_store_home.sby`) with four staggered backpressure phases (the pressure tasks stall the memory request port on phase 2 rather than 3, `MEM_STALL=2`, where one of their requests meets the stall and their memory pause then holds two requests), varying per-store byte masks, a reply-order bit chosen once per trace (`i_mem_order_low`), and a cover requiring both `mem_reordered_seen_q` and `mem_reordered_overlap_seen_q` (full per-cycle unconstrained 300-frame BMC hit a SAT scaling wall at frame 35 and remains deferred). The three staggered-ready BMCs optimize their combinational AIG with `dc2` before BMC3, with the same transition relation, inputs, assertions and depth: unoptimized, the 260-frame sibling check peaked at 20.5 GB and all three were stopped on the 16 GB hosted runners; optimized, the sibling and the two 380-frame pressure checks peak at 10.0, 11.6 and 12.7 GB and pass in 927, 830 and 839 seconds. A further unbounded `abc pdr` attempt on the direct sibling-sector `coherence_store_home_formal` top with `FREE_SCHEDULE=1`, all 15 assertions and no assumptions returned TIMEOUT at 900 seconds (903.10 seconds including invocation overhead). Every launch, response opportunity, mask and ready port was exposed; there was no counterexample or closure. A sound unbounded decomposition still needs proved invariants connecting private-buffer contents, home residency and outstanding memory identities to the watched byte; the existing directed witnesses do not supply those invariants |
| `coherence_home_select` | Combinational equivalence against serial reference selectors of encoded and one-hot circular priority with READY preference over twenty-one positions, the last of which picks a slot it is given, and of three-seat waiter admission over twenty-four slots |
| `coherence_home_completions` | Unbounded ownership checks for three identities and two result credits, including exclusion of waiters behind a live CMO predecessor, distinct live identities, same-sector predecessors (released at U, or at a DMA predecessor's result; prefetches neither wait nor order), grants that rotate among the result buffers, held G/U payloads, retry credit return and way pins through U. U valid equals the selected endpoint's live release offer. Parked work keeps its identity and predecessors while releasing image credit. READY work has priority over fresh eligible work. The registered selection mask is the one-hot decode of the selected slot, zero without a selection, and while a selection is held the parking groups hold that slot's parked bit in its group and zero elsewhere. The prefetch slots' place in the work rotation offers an eligible slot whenever it can be picked. `coh_completions_pairs_prove` keeps request addresses in an eight-bit window and checks that a prefetch's no-fill flag covers every live demand for its block. The partition tasks keep one of three slots for prefetches, or two of four, and assume the consumer takes a prefetch slot's G when it is presented; with two, the cover reaches the prefetch rotation passing over an offered prefetch slot. A forward gives a parked primary with no predecessors the forward buffer, its pin and its result on one edge. Assumes initial reset, legal worker pin/retry, park, wake and forward events, a forward's result carrying its slot's identity and address, no prefetch parked, and the home's result-take contract (`i_result_take == result_matches` on every presented result), as the composed home proves. Cover tasks reach a full result pool, independent completion while other work remains live, a prefetch dispatched with no fill, a prefetch slot's G, a forwarded G, and a forward beside an engine's result. The plain cover follows the same DMA read from suppression at the older cache-block operation's successful GrantAck through its release, renewed waiter eligibility, a successful data grant and the read's own release. The IF-pair cover tracks admission order and reaches a younger G before the older G and a younger U before the older U. `coh_completions_fast_prove`, `coh_completions_fast_partition_prove` and `coh_completions_fast_cover` check the same ownership and selection invariants and reachability with `FAST_TAG_LAUNCH=1`. `coh_completions_fast_late_prove` and `coh_completions_fast_late_cover` repeat the `FAST_TAG_LAUNCH=1` proof and cover with `D_DATA_LATE=1`, including the rule that a `DMAWrite` waits for its late write data and never selects on its admission edge |
| `coherence_home_forward_pins` | Per-fill forward choice equals the first ready fill in the preferred mask, else the first ready fill, for arbitrary ready/preference masks at one, three and eight fills; portable and primitive implementations |
| `home_capture_equiv` | Each write-back sector matches the original priority of reply over array return over retained data, with independent enables. Consumed memory, array, endpoint and arbiter payloads equal registers using handshake-only or reset-qualified capture rules. Registered fill install/invalidate flags equal their phase decodes. Unbounded induction keeps the DUT capture and control flops, cuts unrelated producer cones to arbitrary values, and permits arbitrary input changes, stalls and repeated resets. Comparison starts after the first reset with no input protocol assumptions. Array proofs check held response payloads and compare captured flags with the prior selection's tag matches and exclusions. Captured data is compared with the prior cycle's RAM output, indexed by the read stage's way in the banked array. The registered array read-valid bit equals a valid, resolved last pipeline stage. The response flags retain the tag selection while a reply is held. Array cover tasks reach a hit and a nonzero row read in each configuration and a nonzero kept parallel read in both banked configurations. The array configurations are one- and four-way BRAM, four-way 32- and 64-byte banked UltraRAM, and single-array UltraRAM. Other tasks cover two, three and eight fills, 32- and 56-bit endpoint addresses, and both arbiter payload modes. Completion tasks compare the parking table next-state function for arbitrary state and events without a reset qualifier, and compare the parking table, selected slot, selection validity, one-hot selected-slot mask, dispatch validity and waiter eligibility against table-indexed reference control, with two, three and all 24 slots. An otherwise eligible slot with a live clean, flush or invalidate on its home block at admission must leave the fill seat free until all its predecessors clear. The ordinary waiter rules apply immediately when its last predecessor clears and throughout a request admitted without such a match. Prefetches impose no order. A DMA predecessor hands off at its result, and other predecessors clear on release. The proof checks the recorded admission and predecessor histories even while no waiter is eligible. While selected, the selected slot's parking group equals its reference parked bit and every other group is clear. Eligibility, ready priority, buffer availability and forward events are free; the selector keeps legal slot encodings. No park, wake, retry or forwarding protocol is assumed |
| `home_forward_next_equiv` | The forward turn's next state, formed for both outcomes of the memory response and selected by the response and the forward's acceptance last, equals the form with one ready set that includes the response, for any register state and inputs at eight and three fills, portable (`bmc`, `bmc_fills3`) and primitive (`bmc_xilinx`) |
| `home_seat_next_equiv` | Each fill's waiter mask next state, its added seats and seat count, and the parked set, formed for both values of the decision's reader term and selected by it last, equal one seat selection given whether each fill joins followed by the original mask update, and each fill image's next state equals the memory response load and the registered zero clear (set on a zero fill's allocation edge), which takes priority, for any register state and input at two, three and eight fills, portable (`bmc_seat2`, `bmc_seat3`, `bmc`) and primitive (`bmc_xilinx`) |
| `coherence_home` | The control proofs track a management request on its own fill, exclude memory reads and installations, and wait for a dirty write-back response before GrantAck. `coh_home_cmo_cover` reaches grants for dirty clean/flush, clean resident, dirty invalidate and absent blocks. Within its 40-frame bound, a cover-only driver issues demands and acknowledges real home transactions. The runner validates the staged sources, Yosys headers and solver verdict, then replays the primary inputs from those witnesses against the undriven model. Each replay must reach the same grant predicate at the same frame within the cover's original time budget. Each accepted memory read produces exactly one demand or prefetch refill event on the next cycle, including a buffered read accepted after service stops. Unbounded control ownership checks cover three completions, two engines and two fill controls over eight sectors with 32-byte lines and sixteen sectors with 64-byte lines, using one way and zero payload data. An independent scoreboard tracks accepted memory IDs through responses. Assumes initial reset, persistent fatal stop and responses for owed IDs. `coh_home_wb_prove` checks four write-back slots with four ways, two fills and free inputs. It proves that no frozen slot has a pending reply. It also checks distinct recall reservations, frozen bytes, ownership of IDs 16 through 19, held memory requests, registered prefetch room and allocation headroom. `coh_home_wb_cover` uses the same geometry and drives an upper-sector forward, a zero fill, a stalled write and a frozen victim. A warm prefetch reserves the third slot, room drops, and a demand brings all four writes in flight together. The control proofs and delayed success and error covers retain two write-back slots. `coh_home_control_partition_prove` repeats the 32-byte control proof with one of the three completion slots kept for prefetches, and `coh_home_control_ultra_prove` repeats it with the UltraRAM array (`ULTRA=1`, banked parallel way reads and folded select from John Goodacre's L2 latency design) using a 900-second limit. Two bounded tasks check every assertion for 14 cycles from reset with four ways and three fill controls using `-keepdc`, one of them (`coh_home_control4_ultra_bmc`) with the UltraRAM array; `coh_home_control4_prove` (unbounded, 1,200 s), `coh_home_control_ways4_prove` (unbounded, 900 s), `coh_home_control4_ultra_prove` (unbounded, 1,800 s, 997 assertions), and `coh_home_control4_ultra_fast_prove` (unbounded, 1,800 s, 1,005 assertions) close portable, four-way UltraRAM, and direct-tag-launch four-way UltraRAM induction directly alongside companion covers (`coh_home_control4_depth_cover` at depth 21, `coh_home_control4_ultra_cover` and `coh_home_control4_ultra_fast_cover` at depth 30 with `skip 26` and 2,100 s each, witnessing resident hit, speculative-read wait, PutUpdate, fill installation and exclusion, `coh_home_control_ways4_cover`, `coh_home_control64_cover`, `coh_home_control_partition_cover`, `coh_home_control_ultra_cover` with `skip 24`, and `coh_home_wb_cover`). The four-way unbounded tasks also prove that the home presents no memory request for a line that has one outstanding, reads and writes in both orders, where a refused write stays outstanding until reset (`p_line_one_request`, with the facts under it proved in the same task). `coh_home_line64_prove` (unbounded, 3,600 s, 1,014 assertions) closes the same checks with 64-byte lines, the UltraRAM array and direct tag launch; like the others it covers two sets, three fill controls, two engines and three completions, with the fast D port off. All control tasks check that an engine whose offer the tag arbiter holds is in Lookup with its lookup unsent, and that `lookup_spec` and `array_req_spec` exclude `Prefetch`, `DMAWrite`, and Zicbom management operations; `coh_home_control_ultra_prove`, `coh_home_control4_ultra_bmc`, `coh_home_control4_ultra_prove`, and `coh_home_control4_ultra_fast_prove` check that a taken parallel read delivers its row within eight cycles (`SpecBound`), while the `ULTRA=0` control tasks check that no parallel read is taken. A clocked assertion excludes a keep while the open read is at the output stage of the composed home, checked unboundedly in `coh_home_control_ultra_prove`, `coh_home_control4_ultra_prove`, and `coh_home_control4_ultra_fast_prove` and to 14 cycles in `coh_home_control4_ultra_bmc`. `coh_home_dispatch_cover` reaches a dispatch-cycle lookup offer that loses the tag arbiter to another client and wins from Lookup while another client waits. In the four-way configuration, `coh_home_prefetch_cover` reaches a prefetch allocation, a prefetch that allocates nothing for a block a demand holds, a prefetch fill that gains a demand seat or fails, a prefetch held back by the fill reserve, and a prefetch fill that installs; the last two take more than the bounded tasks' 14 cycles. A cover task on the control harness reaches a successful memory response that moves its fill from FillMemory to installation on the next cycle, a waiter seated on the edge the array accepts the installation, two waiters woken before the installation completes, a primary forwarded while its fill is in FillInstall, and a forwarded G taken before the installation completes. Each successful fill wakes its seated waiters once, a seated waiter's decision takes its completion pin only from a ready fill, and a pending primary is a parked GetS, LoadReserved, GetM or management request for its fill's block in the recorded sector. Its identity matches the fill's record and it waits for the forwarded grant. Fill addresses are block aligned and live slot addresses are sector aligned, so a forward's result carries its primary's address. With zero payload data these proofs do not reach the forwarded bytes. `coh_home_wb_prove`, on free data, checks that a watched byte of a fill's memory response stays in its image and that a forward offers it at the same offset of the primary's sector; the home and cluster benches compare grants with memory. Array and engine byte-value properties have separate unbounded proofs. GetMZero is a legal hart request in every control task. With 64-byte lines it orders behind and ahead of requests to either sector of its line, and a GetMZero that allocates a fill makes a zero fill, which sends no memory read, clears its image on the edge after allocation before any reader can use it, holds that zero image until it installs Modified, is its GetMZero primary's fill, and forwards GrantMZero with 64-byte lines; `coh_home_wb_prove` tracks the zero image as the watched byte. `coh_home_control_fast_prove`, `coh_home_control64_fast_prove`, `coh_home_control_partition_fast_prove`, `coh_home_control_ultra_fast_prove`, `coh_home_control4_ultra_fast_bmc`, `coh_home_control4_ultra_fast_prove`, `coh_home_control4_ultra_fast_cover`, `coh_home_cmo_fast_cover` and `coh_home_fast_cover` repeat the block-RAM and UltraRAM control inductions, four-way UltraRAM BMC and unbounded closure, replayed Zicbom grant covers (plus a fifth cover reaching a dirty `CleanBlock` or `FlushBlock` that enters via direct admission selection and direct tag launch without a parallel read, writes back to memory and reaches `GrantAck`) and direct-launch reachability with `FAST_TAG_LAUNCH=1`. `coh_home_control_fast_d_bmc`, `coh_home_control_ultra_fast_d_bmc`, `coh_home_control64_fast_d_bmc` and `coh_home_control_partition_fast_d_bmc` check every assertion for 20 cycles from reset with `FAST_TAG_LAUNCH=1` and the fast D port (`FAST_D=1`, `D_DATA_LATE=1`) across the 32-byte (`ULTRA=0` and `ULTRA=1`), 64-byte (`LINE_BYTES=64`) and partitioned (`PREFETCH_SLOTS=1`) geometries: the environment presents each demand at either port, and a demand at the fast port meets that port's contract, a legal hart demand, never `DMAWrite`, whose identity no live slot holds; `coh_home_control64_fast_d_cover` and `coh_home_control_partition_fast_d_cover` witness fast-D admission, dispatch, deferral (`fast_cancel`), fast-port backpressure, and upper-sector or live-prefetch concurrency on the same 64-byte and partitioned models |
| `coherence_d_fast_path` | Unbounded `abc pdr` proof (`coh_d_fast_path_prove`, 420 s) and cover (`coh_d_fast_path_cover`, 180 s) of `coherence_d_fast_path` (`OTHERS=3`, completion reserve `OTHER_COMPLETIONS=7` with a prefetch partition, as in the cluster memory, unconstrained dynamic `i_hart_fast`, internal structural checks active under `FORMAL`). Proves mutual exclusion of the fast and registered D ports, transaction conservation (no loss or duplication for the hart or any registered source), D-port header stability under backpressure, exact one-cycle-late `mask` and `wdata` delivery (`D_DATA_LATE`) after any fast or D admission, and bounded wait across all sources while the reserve shows their offers. Under releases of any live identity, the reserve's count equals the demand completions that admitted requests of the other sources hold and never exceeds the limit, and a held selection that takes one was made below it, so it finds a free completion. While a source offers, including while the reserve holds its offer back, at most `OTHERS * OTHERS - 1` (eight) counted admissions of the other sources pass it. The releases are this wrapper's model of the home's U handshake: equality with the real home's completion table and whole-system progress are outside this proof. In simulation, the cluster test harness checks the count against the home's live completions, and the harness and the cluster memory check that a request presented on the home's D port finds a free completion. Covers reach simultaneous fast acceptance with other-source latching, fast-then-D and D-then-fast back-to-back handoffs, hart fallback to the registered D port, dynamic `i_hart_fast` enablement, a fast hart admission while the reserve holds back every other offer, and a claimant's admission while another counted offer waits |
| `coherence_home_late` | Induction at depth 4 on the four-way, 512-byte UltraRAM home with fast tag launch, `FAST_D` and `D_DATA_LATE`. An accepted DMA write retains its live completion slot, identity and address. Each of the four sample indices follows the dispatch index. The parallel slot and the dispatch port when reading that slot both get their mask and all 256 data bits from the ordinary port one cycle after the header. A cover reaches dispatch with a changed high data bit. Both D inputs are independent in the proof. The depth-12 covers use an aligned write from a cold start with a changed high byte, alone and beside a distinct stalled fast read offer. The order checks below cover arbitration separately. |
| `coherence_home_fast_d_order` | Bounded depth-18 `abc bmc3` checks (`coh_home_fast_d_order_fast_bmc` for `FAST_TAG_LAUNCH=1` and `coh_home_fast_d_order_bmc` for `FAST_TAG_LAUNCH=0`, 2,700 s each) and depth-22 `btormc` covers (`coh_home_fast_d_order_fast_cover` and `coh_home_fast_d_order_cover`, 300 s each) of `coherence_home` with `FAST_D=1`, `D_DATA_LATE=1`, `LINE_BYTES=64`, `PREFETCH_SLOTS=1`, `COMPLETIONS=4` and `RESULTS=2`. An independent admission-edge ordering oracle checks dispatch ordering, fill-forward ordering, CMO waiter-seat suppression and prefetch no-fill marking across both tag-launch modes alongside an independent per-engine result scoreboard checking arbiterless multi-engine result acceptance. Covers witness fast-port admission, fast-then-D same-block arrival, fast-path cancellation (`FAST_TAG_LAUNCH=1`) or unsettled blocking (`FAST_TAG_LAUNCH=0`), `GetMZero` cancellation and dual-engine simultaneous result offers inside the BMC depth |
| `coherence_home_engine` | Unbounded byte-value checks in both line geometries select dirty probe data over the resident snapshot and apply DMA byte enables last. Checks the local write-data enable against the Free phase, taken parallel reads (`o_take_spec`), quick result offers held into `Result`, and held probe, acknowledgement, update and result payloads. Assumes initial reset, legal dispatch and decision events, and responses to launched array operations. Covers coincident dirty reply/data and failed SC completion |
| `coherence_home_array` | Hashed physical-row addressing and inversion of victim addresses with unchanged tags. Unbounded watched-byte preservation across independent read and masked-update ports in both RAM forms, including kept and dropped parallel reads (`i_req_spec`, `o_resp_spec`, `i_resp_keep`) in one- and four-way UltraRAM configurations of John Goodacre's L2 latency design, and open-stage set-write exclusion in the four-way UltraRAM harness. Checks held tag decisions, final-tag-cycle way selection in UltraRAM, physical-row hazards and bounded service under continuous read/write contention without tag updates for a held contended row. An open read can reach the output stage only after a stalled Reply, and `o_resp_spec` excludes the output stage so a delayed response handshake cannot keep a dropped read. A held tag-only update has bounded service when the response receiver is ready. The per-token registered read valid (`o_read_valid_onehot`) is `o_read_valid` for `o_read_token`. The block RAM task watches an arbitrary byte with one way; the registered RAM tasks cover each of the 64 byte lanes with one way plus four byte lanes (`0`, `31`, `32` and `63`) with four ways (`CACHE_BYTES=512`, `LINE_BYTES=64`, 900-second limit). Assumes initial reset, legal ways and claims of available tag decisions. `coh_home_array_cover` covers overlap on all three ports in block RAM, `coh_home_array_uram_cover` covers overlap and a kept parallel read across four UltraRAM banks, and `coh_home_array_uram4_cover` (byte 0) plus `coh_home_array_uram4_byte31_cover`, `coh_home_array_uram4_byte32_cover`, and `coh_home_array_uram4_byte63_cover` witness four-way UltraRAM fills, reads, kept speculative nonzero data, refills and stalls across all four watched-byte proof configurations |
| `coherence_snapshot` | **Partly addressed:** independently varying control schedules, memory latency and channel backpressure remain unproved; the new live-PutM witness uses a directed schedule. A four-way L1D and the home service five ordered DMA requests. A second masked CPU store follows the first dirty R while its G waits. The checks compare both arbitrary byte values, each probe and grant, the single GetM, a data-free repeat, the invalidation cut, the partial DMA write and the final read. The 290-cycle BMC checks completion by cycle 280; the cover requires distinct values and a held first grant. `coh_snapshot_free_bmc` (depth 350) and `coh_snapshot_free_cover` (depth 350, `skip 210`) run a directed regression via `coherence_snapshot_free_cover_wrapper` (per-task limits live in `formal/coherence_snapshot.sby`) with staggered alternating ready strobes, a conflict-primed live PutM colliding with ProbeSnapshot, and delayed memory replies (full per-cycle unconstrained 350-frame BMC hit a SAT scaling wall at frame 50 and remains deferred). These free-schedule variants use a one-way, 64-byte L1D to create the conflict. A further direct-top `FREE_SCHEDULE=1` attempt using unbounded `abc pdr -r`, all 17 assertions and no assumptions returned TIMEOUT at 900 seconds (903.66 seconds including invocation overhead). Conflict priming and the two extra data values were arbitrary initial choices; launch, WA hold, ready, response and reply-order inputs were arbitrary each cycle. It produced neither a counterexample nor closure. Proved invariants relating the retained private image, absorbed PutM image, home-current credit and held grant are still needed before those data paths can be soundly decomposed |
| `coherence_array` | Bounded byte-value and held-response checks in block RAM and UltraRAM, with one and four ways, through 32 cycles except 24 for four ways in block RAM, including replies that need no data and leave in the first data-read cycle, with covers for such a reply held into Reply and followed by a lookup or by a data write to the read row. Separate data-selection tasks prove equality with the selected-way-state expression at one/four ways and 32/56-bit addresses. They cut state before sequential optimization and assume neither reset nor unique tags; duplicate matches, exclusions, both skip flags and visits are arbitrary. Each selected tag and its home-current bit must match the last update to that way and set. Four-way covers in both RAM geometries select dirty hits, current hits and misses beside another Modified tag with the opposite credit. With the hit port, one- and four-way tasks check its tag copy and returned bytes against the values written before its read edge, and that it never reads the banks beside a data-reading lookup or a write to its set; four-way covers reach a port hit beside a tags-only lookup and after a write to its set, and a port read beside both a buffered store hit and a store miss |
| `coherence_array_plru` | Unbounded equality of replacement state sampled by each lookup against a reference that writes hit touches at tag selection; a no-touch lookup's hit leaves it unchanged. Uses four ways and two sets in block RAM and UltraRAM configurations (tree pseudo-LRU), and with bimodal insertion (`BIMODAL_INSERT=1`), which uses 1-bit per-way NRU where an insertion promotes its way on an upgrade hit, `i_update_touch`, or one LFSR value in 128 and clears the other ways on a miss fill into an all-1 set or when an explicit `i_update_touch` promotion of way 0 would leave all bits set. Checks deferred hit address/data and exclusion from request/update acceptance. Assumes first-edge reset and legal ways; later resets, updates and reply stalls are arbitrary. Each tree-PLRU touch writes the bits on its way's path into the current state, and each per-way NRU write updates only its way's RAM (or all ways on a full-set clear), in the reference as in the per-bit RAMs. Covers hit touches during data service and replies, a following lookup in the same set, a no-touch hit, an insertion updated by `i_update_touch`, a full-set NRU clear, and a separate clear on explicit promotion of a last cold way 0. A task with the hit port adds its touches, which write whenever their target RAM is not written by the controller and are dropped otherwise; in the reference, a controller hit of the same set applies after the port's touch. Bimodal tasks also prove that no controller write-1 claims a way's NRU port when its lookup NRU bit is already 1 (`p_plru_no_noop_write`), and that the controller's copy of the bits does not select an explicitly promoted way as the next victim when every way is eligible (`p_plru_promoted_not_victim`). The property does not cover the RAM row: a hit-port touch written on the lookup's read edge, the tag-selection edge or the insertion edge is missing from the copy and can make the next miss replace a line promoted into way 0. The hit-port covers reach a port touch beside a controller hit, a dropped port touch, a port touch concurrent with a controller write to another way, and a port touch succeeding on the same way beside a no-op controller hit or promoted/upgrade insertion |
| `coherence_array_equiv` | **Addressed within the registered bounds:** four-way UltraRAM data and held-response paths have matching checks, and `coherence_array_reset_promote` now witnesses a bimodal promotion from the production reset with a matching safety check. `coherence_array` against `coherence_array_reference`, the same array with one data RAM of `{way, set}` rows read from an input register after the tag decision and a replacement RAM written whole from the lookup's copy (tree pseudo-LRU, or 1-bit per-way NRU with 1-in-128 bimodal insertion when `BIMODAL_INSERT && WAYS > 1`): control outputs equal on every cycle through 30 cycles in block RAM and 40 in UltraRAM with one way, and through 24 cycles in block RAM and 26 cycles in UltraRAM (`coh_array_equiv4_uram_bmc`, `coh_array_equiv4_uram_data0_bmc`, with `coh_array_equiv4_uram_cover`) with four ways, where each frame takes longer, also with bimodal insertion and phase-accelerated bimodal promotion (`coh_array_equiv4_bimodal_promote_bmc` and `coh_array_equiv4_bimodal_promote_cover`, which define `COHERENCE_ARRAY_BIMODAL_PROMOTE` nested inside `` `ifdef FORMAL `` to initialize the 16-bit LFSR in both DUT and reference at `16'h8780`, the first low-7-bit-zero sample reached after 614 accepted insertions from production seed `16'hACE1`; idle cycles do not advance the sample — distinguishing this accelerated promotion witness from the unmodified-reset depth-24 `coh_array_equiv4_bimodal_bmc`; per-task limits live in `formal/coherence_array_equiv.sby`). Snapshot and home-current inputs are zero for comparison to the earlier interface. The other inputs are arbitrary after a first-cycle reset, except that an insertion names the way of the last lookup response, which the L1D asserts for each grant installation. Separate tasks compare response data in one byte lane each (0 and 31 with one way, 0 and 17 with four, 5 in UltraRAM), in rows written since reset, since the data RAMs have no initial contents; every lane has the same logic, and a fixed lane keeps the proof's data to that lane. Two one-way tasks run arbitrary hit-port reads beside the lookups, comparing control outputs and byte lane 0. The no-bank input is arbitrary in each comparison. A cover reaches a compared data hit, an insertion and no-bank store hits and misses |
| `coherence_array_progress` | Two production arrays take identical controller inputs and independent hit-port streams. Every cycle they agree on request and update readiness, response validity, phase and count. Every response agrees on hit, state, home-current indication and address, and every hit on way. The one-way proof uses the two original replacement writers. The four-way 32- and 56-bit address inductions replay the first port's touches only at the other replacement writer, so a miss selects the same victim, and also check the controller registers, tag rows, per-way NRU replacement rows and registered metadata reads. Covers exercise distinct takes and touches, consecutive offers and bank-owning requests, a held reply, same-set writes and sibling sectors. Both resident and missing loads can read beside a Modified store hit and a store ownership miss |
| `coherence_array_reset_promote` | The four-way block-RAM array and reference retain the production `16'hACE1` reset seed and every transition through 4,950 frames. A directed driver completes 614 lookup/insertion pairs, then looks up a new row at cycle 4,920, inserts it without a touch at cycle 4,926, and reads it again at cycle 4,934. The cover at frame 4,936 requires an actual LFSR-selected replacement-bit write followed by a hit that reads that bit; it does not merely test the LFSR value. Both tasks retain all 25 array/equivalence assertions and the original legal-reset and insertion-way assumptions. `skip 4934` only delays cover queries; it does not skip the reset prefix. Byte zero is arbitrary. This witness closes the reset-reachability gap without claiming complete-state correspondence for the older accelerated-seed tasks. |
| `coherence_store_bank` | The bounded check tests the request class, sealed head, response and all seven scratch-byte consumers through 40 cycles (per-task limits live in `formal/coherence_store_bank.sby`). A symbolic byte tracks a scratch row from its physical capture into the L1D image, including masked overwrites. Its consumers are masked updates, frozen victims, data-bearing probe replies, array reads and local read answers. Covers reach a store miss that captures scratch data, a tainted image, a fast probe after a store, a look-ahead miss that captures scratch data, and load and prefetch-hint hit-port reads sharing the `Tags` cycle of a no-bank store or look-ahead lookup |
| `coherence_dma_ingress` | Four or eight independent request lifetimes preserve opaque IDs until the later of the response and U; each request responds once, a read after its G and a write after its U, and a U's slot that has not responded responds on the next cycle. Requests issue in acceptance order; reordered grants and releases match a slot by q (and U by the granted tid), every live slot's q has the ingress's source, class and epoch 0, and the q match equals a match of the full q. The tasks assume the home's contract that a G or U naming a slot carries its address and, for G, its grant opcode. The composed arbiters assert their sender hold contracts and captured-payload equality. Fatal stop blocks admission and new D offers. A stalled demand holds its payload through stop until acceptance or reset. All five cover tasks witness the held offer, its transfer during stop and D falling with another request queued. Reset clears all ownership. `coh_dma_ingress_soc_prove` proves eight credits at depth 6 with a 52-minute allowance. `coh_dma_ingress_soc_cover` fills the queue, wraps both pointers, drains every credit, and reuses an ID both with and without other requests in flight. The driver can instead assert stop when the full queue first gets D ready. It uses writes with matching G and U packets. The proof assumes initial reset and aligned requests. `coh_dma_ingress_soc_general_cover` (depth 16, `-keepdc`) witnesses general read/write traffic without the cover driver. `coh_line_client_prove` and `coh_line_client_eight_prove` repeat the proof for the hart's line client (a hart source, class 3, two and eight credits). The two-credit proof uses the Xilinx cell models and checks all eight packet write enables against the slot handshake. `coh_line_client_cover` and `coh_line_client_eight_cover` cover four and eight credits |
| `line_client_link` | The hart's line client with its D and C credit links and G and U always-taken links, at zero stages (`line_link0_bmc`) and one stage (`line_link1_bmc`, `line_link1_four_bmc` with four identities, and `line_link1_eight_bmc` with eight identities, all four preserving undefined bits via `-keepdc`), against an abstract home that may wait at any step of the D, G, C and U sequence. Every demand carries a legal hart line-client identity with a DMA opcode and is never one the home still holds, each C follows its G with that identity's tid and address, each G and U that names a slot carries that slot's address and the G its grant opcode, every G and U the always-taken links present is taken, and each accepted request gets at most one response within a reset interval. If a response is still due after the client takes U, the next cycle must carry the matching ID unless reset intervenes. The bounded checks make no eventual service guarantee. Companion covers (`line_link0_cover`, `line_link1_two_cover`, `line_link1_four_cover`, `line_link1_eight_cover`) match each BMC's configuration and depth, and `line_link1_cover`, with eight identities, reaches two live identities and a write's response. At one stage the D link has three credits. All staged covers exercise a held D at the home under stop. The client can stall with four identities and queue a successor with eight. The smaller configurations assert the corresponding capacity limits. The direct connection covers all three client events with two identities |
| `coherence_control` (`coh_reader_*`, `coh_ptw_reader_*`, `coh_ingress_*`) | IF slots 0 and 1 and PTW slots 0 and 1 register one data/error response per G and hold their identity through U. Default readers and source-2 line bridges respond after U. Payloads and reader IDs remain associated under D/C stalls; response debt forbids duplicates. Covers (`coh_reader_cover`, `coh_reader_slot1_cover`, `coh_ptw_reader_cover`, `coh_ptw_reader_slot1_cover`, `coh_reader_late_cover`, `coh_ingress_cover`) exercise errors, stalled completion tails, fatal stop and reset in each active phase. Assumes initial reset, aligned requests and read-only hart requests. Early readers assume a valid G for their waiting q carries the demand's address, as checked by the home completion target. The maintenance composition asserts this address contract at the bridge without that assumption |
| `coherence_control` (`coh_arbiter*`) | Check the one-hot selection, ready vector and payload on every offer, including direct transfers. A stalled winner keeps the port. Priority moves past the winner only on acceptance. Selection matches circular priority at three, eight and twenty-four inputs, including held-valid (`HOLD_VALID=1`) and idle pass-through (`BYPASS_IDLE=1`) modes; `coh_arbiter_result_prove` checks eight inputs with held-valid and idle pass-through together, with companion depth-20 covers (`coh_arbiter_cover`, `coh_arbiter24_cover`, `coh_arbiter_held_cover`, `coh_arbiter_bypass_cover` and `coh_arbiter_result_cover` in `coherence_control_cover`). Assumes initial reset and held input payloads until acceptance |
| `coherence_prefetch_agent` | Unbounded ownership proofs at 32- and 64-byte line sizes with the default three data identities and the instruction identity, plus one- and two-identity data tables beside it and a four-identity data table without it. Checks D and C stability, address and identity matching, Error completion, pause behavior, each table's identity bounds against its endpoints, free-slot admission against an occupancy count, no two live identities on one line, and identity retention until U. Successor detection and page-offset prediction are checked against full-width addition. Only initial reset is assumed; G/U inputs, training, room, pause and backpressure are arbitrary. Composed arbiters assert their producer hold contracts. Covers through 40 cycles reach four live identities, errors, dropped duplicates from both tables, release and reset. Fill semantics and full-home progress are checked by the integration benches |
| `coherence_link` | A link between the hart and the cluster memory. With no stages every output equals its input. Always-taken, one-credit and mirrored links at one and two stages, unbounded: the k-th message the receiver takes is the k-th the sender handed over, with its payload (an arbitrary k); an always-taken message appears exactly `STAGES` cycles after the sender's handshake; a mirrored sender's handshake follows the receiver's by exactly `STAGES` cycles, on the payload taken, and no copy is taken twice; the one-credit link holds at most one message. Credit links with three and five credits check the same order and payload and the credit count to 28 frames. Assumes initial reset, a sender that holds each offer until its handshake, and an always-taken link's receiver taking each message. Covers deliver four messages |
| `coherence_sc_wa` | Composed unbounded proof (`sc_wa_s0_prove` through `sc_wa_s3_prove`, depth-2 k-induction with zero assumptions) discharging the standalone `coherence_l1d` environment assumption that a StoreConditional receiving `GrantM` (`!error`) has no live same-sector `wb_live` slot, across `LINK_STAGES = 0, 1, 2, 3` (covering `gen_wires`, `gen_one_stage`, `gen_stages`, and `gen_middle` in `coherence_link`, with `WITHDRAW_ABSORBED_W = (LINK_STAGES != 0)`). Instantiates production `coherence_l1d` (`L1D_MISSES = 1`), production `coherence_home` (with its real `coherence_home_array`, `coherence_home_engine`, `coherence_home_completions`, `coherence_seat_select`, PutM/PutAck FSM, FillRecall/FillInstall FSM, writeback slot, forward path, and arbiters), a legal DMA requester, a free-latency memory responder, and all eight real `coherence_link` channels. The proof tasks read the RTL with `PAGE_FILTER_PROOF`: the L1D probe page filter's own invariants join the induction, and `gen_filter_ref` ties the filter's reference copy of the tag RAM to the array's tags in every set the reset walk has passed, so the filter's answers to snapshots and victim recalls stay inside the proven inclusion. In production `coherence_home`, `put_live[put] = put_busy_q[put] && !array_token_onehot[RESULTS+FILLS+put]` excludes self-blocking only on a put's own `PutDecision` lookup; on every engine decision `array_token_onehot[RESULTS+FILLS+put]` is zero (proven by `p_engine_put_token_excl`), so same-sector engine decisions remain blocked by `put_blocks` until `PutAck` hands `WA` to `o_wa`, and `p_inv_sc_no_put_busy` proves no same-sector put is busy while a StoreConditional `GrantM` is produced or in flight. This proof applies to the one-endpoint configuration. The eight-endpoint combined-feature exclusion is proved separately by `coherence_l1d_home` for direct links and `coherence_l1d_link` for one through three register stages, using production shared D/C links. Also asserts no fatal errors and that every always-taken link receiver (`WA`, `G`, `U`, `R`) takes every valid packet. Matching cover tasks (`sc_wa_s0_cover` through `sc_wa_s3_cover`, depth 200, `vcd_sim on`, primary-input-only `COVER_MODE = 1` with zero assumptions) reach all 14 witnesses: StoreConditional `GrantM` and `GrantFail`, ordinary and absorbed `PutM` writeback acknowledgements, same-sector ordinary and absorbed `WA` before StoreConditional `GrantM`, other-sector `wb_live` beside StoreConditional `GrantM`, dirty `ProbeSnapshot` replies before StoreConditional `GrantM`, a same-sector put holding `array_token` (`!put_live`) while SC is live at home, an SC engine decision blocked by `put_blocks`, a StoreConditional `GrantM` on the cycle a different-sector put holds `array_token`, a dirty-victim `FillRecall` before StoreConditional `GrantM`, and two additional store-conditional writeback-exclusion witnesses. `sc_wa_general_bmc` checks the same exclusion at depth 56 with two endpoints, four ways, two fills and free input traffic subject to the harness protocol. The eight goals of `sc_wa_general_cover` (depth 56, `skip 45`) use a directed input wrapper. They reach SC `GrantM` by itself, after a read with LR kind, after maintenance, after a memory error and a DMA write request, after a stall during that SC, and after the L1D accepts an invalidation from a still-active DMA writer during that SC. Earlier events need not coincide with the grant. Two separate multi-endpoint histories need no SC. One includes a read and a zero write, the other a full-line hint and a drained store path. This bounded two-endpoint check supplements the single-endpoint unbounded induction (`sc_wa_s0_prove`–`sc_wa_s3_prove`) and does not unboundedly discharge the standalone `coherence_l1d` contract for larger `L1D_MISSES=3/8` geometries beyond depth 56 |
| `coherence_prefetch_pause` | An independent bitmap of eight DMA identities and a seven-cycle activity history check the admission pause. Assumes responses name live identities and admissions use free identities or simultaneous release. Covers reach eight outstanding lines, simultaneous identity reuse and return to idle |
| `coherence_endpoints` | Unbounded held-payload, identity lifetime, completion ordering, keyed cancellation, and fatal-data retention properties for the request, home, PutM, and queue endpoints. Assumes initial reset, held service results under backpressure, and masked ordinary W selection after absorption. Cover tasks reach ordinary completion and absorbed cancellation. `layout32` and `layout56` check channel layout and active slot-1 put release to depth 10 alongside `layout32_cover` and `layout56_cover` (`c_put1_active_release`), and `put_slot1_prove`/`put_slot1_cover` prove and witness slot 1 directly. The wide home task uses 56-bit addresses and 16 fill identities. `home_late_prove` and `home_late_cover` repeat the home endpoint proof and cover with `D_DATA_LATE=1`, checking the late write-data capture enables and late-data assertion alongside the endpoint's existing safety properties. The pending-mask tasks prove equality with an admission-clear reference and an empty mask in Idle and SendU at both address widths, assuming only an initial reset. Their cover reaches release after an absorption. The request phase tasks compare encoded and local phase updates against an independent encoded reference under arbitrary binary inputs after initial reset. Equality includes all outputs during invalid and reset cycles, payload registers and phase occupancy. They prove one-hot occupancy for data slots 0 and 7 and PTW slot 0 at 32/56 bits, excluding internal state corruption, and cover a complete request lifecycle. These are endpoint safety proofs, not a proof of a cache coherence sequencer or arbitration progress |
| `coherence_control` (`coh_c_payload_prove`, `coh_c_payload_wide_prove`) | At 50 and 74 bits, arbitrary masks give the OR of the selected packets outside reset. Independent checks compare each one-hot result with its complete input and require zero for idle. The matching `coherence_control_cover` tasks reach idle with all input bits set and isolate each source against zero neighbors. |
| `coherence_control` (`coh_atomic_select_prove`, `coh_atomic_select_wide_prove`, `coh_atomic_pair_prove`, `coh_atomic_pair_wide_prove`) | Arbitrary-input atomic source qualification and unbounded equality of guard active state, retired state and active tags at five and nine tag bits. The paired guards assume first-edge reset. Invalid candidate tags are unqualified |
| `coherence_control` (`coh_grant_select*_prove`) | Grant validity, selected index, one-hot selection, read failure and packet attributes equal a credit-qualified priority scan for two, four and eight candidates, for arbitrary binary inputs; unbounded. Idle packet attributes come from endpoint zero. X/Z equivalence is outside this check |
| `coherence_control` (`coh_read_owners*_prove`) | The read ownership mask equals an indexed endpoint scan for one, three, four and eight endpoints, including duplicate slot indices. Endpoint zero excludes stores and SC; nonzero endpoints exclude stores and installed requests. Arbitrary binary inputs; unbounded |
| `coherence_control` (`coh_miss_credit*_prove`) | Shared writeback permission and retry credits equal the per-kind reference for one, three, four and eight endpoints. Arbitrary binary inputs; unbounded. Caller wiring and X/Z semantics are outside this helper proof |
| `coherence_control` (`coh_read_select*_prove`) | Circular read selection, selected address and eligible load-miss reduction equal a direct reference at 32-bit and 64-bit addresses, for portable and Xilinx-primitive (`*_xilinx_prove`) builds. Availability also equals the OR of qualified physical entries. The reference assumes each forwarded address matches the slot mask and stored or buffered-write address; binary inputs |
| `coherence_control` (`coh_atomic_guard_prove`, `coh_atomic_guard_sources_prove`) | Unbounded induction (`depth 12`) over `coherent_atomic_guard`, with one or seven independent entry causes: active state, retirement, tag retention, and release after retirement or own-fault once `i_home_live` drops match the next-state reference, and any `i_entry_wins` cause blocks arming from idle. Assumes initial reset |
| `coherence_control` (`coh_read_flags_prove`) | Combinational equivalence (`depth 12` prove) of `coherence_read_flags` next-state `o_valid`, `o_miss`, `o_ready`, and `o_error` masks against the procedural reference for all eight read slots under arbitrary inputs and no assumptions |
| [`coherence_l1d_return`](#l1d-read-returns) | Check actual L1D read returns against a resetful writer with and without write overlap. Prove qualified router and load queue effects and reach 19 scenarios per controller configuration. |
| `coherence_read_capture` | The eight read-data registers' next values equal the controller's procedural source priority for arbitrary binary register state and inputs, with one or eight endpoints and the registered endpoint-zero install class equal to the controller decode. Under the same conditions, `grant_attached_service` completes at least one valid, unready ordinary load slot through `coherence_read_flags` with its grant dword captured and leaves `read_fill` clear on a speculative grant. Separate inductions prove that class after reset. The serial configurations keep all inputs free, including stop and restart. With overlapping writes the check covers operation through fatal stop and resumes at reset, as required by the sticky stop interface. It also proves that the next load grant cannot replace an installing endpoint-zero read. The capture check takes the registered array response indication and the per-slot read kinds as inputs; the two inductions at the end of this row tie them to the allocation fields and to the phase and early-reply decode. The operation register's next value, reset included, and the phase that an active Idle cycle takes equal a reference in the controller's procedural assignment order, under the same conditions, and the controller's last phase assignment for a found read or a ready store head applies on no other cycle. After each active Idle cycle without reset the phase register holds that cycle's reference phase. The phase register and endpoint-zero install-class checks use four-step induction with unconstrained inputs. Per-slot read kinds equal their buffered allocation fields after reset by unbounded induction. The registered array response indication equals the phase and early-reply decode after a reset, by unbounded induction with one or four ways at block-RAM and UltraRAM latencies. Reset and request inputs are arbitrary. These checks cover capture, Idle selection and response control, not the surrounding coherence protocol or unknown-state semantics |
| `coherence_read_payload` | Unbounded equality of every read-slot payload and all buffered-write exports with independent reference storage, using eight slots with 42-bit and 74-bit payload vectors. The harness assumes first-edge reset. Later resets, allocation inputs and payloads are arbitrary, including consecutive same-slot writes and payload changes without allocation. Stored slots use the reference buffer's prior mask and payload. Field packing is outside this check |
| `coherent_debug_request_count` | Unbounded binary request-count equality at eight and four bits, including reset, holds and modulo wrap. Assumes initial reset. Writer request wiring and completion synchronization are outside this helper proof |
| `coherent_rs_control` | Combinational equality of allocation and repair target masks, the selected ready vectors with and without the back-to-back lanes and their nonbranch rows, primary opcode mask, second-issue outputs and the ready vector whose lowest entry port 1 excludes, port-1 B2B bypass selects and shift-immediate decode, immediate-use, ROB-tag and writeback-hint selection, clear mask, shift amount, next count and active flush count with direct reservation-station expressions. The configurations use eight entries with three sources and lane-1 bypass disabled, sixteen integer entries with an eight-entry window and back-to-back wakeup (`coh_rs_control_int_prove`, 300 s), sixteen integer entries with `AGE_BRANCH_SCHED=1`, `B2B_PORT1=1` and a full 16-entry window (`coh_rs_control_int_age_prove`, 420 s, assuming live-row age transitivity and selector validity proved by `rs_age_branch_selector`), eight entries with a five-entry window, five entries with a partial primary group, and four multiply-station entries with back-to-back wakeup from free lanes. The age task compares the primary grant with a live, split-rank selector. It checks the primary index and both halves of the back-to-back and CDB forwarding controls against a scan of that grant, including row zero when no entry wins. Local state is arbitrary without environment assumptions outside `coh_rs_control_int_age_prove`. In the integer configurations the second port takes its hint from presence, so the hint equality is checked whenever every valid nonbranch row in the window has its hint set; `rs_int_equiv` proves that row relation from reset for the eight-entry window with age scheduling disabled. Sequential station lifetime and X/Z equivalence are outside this check |
| `rs_age_branch_selector` | Compositional proof for the oldest-first, branch-first INT_RS dual-issue selector (`rs_age_branch_selector`) and its strict lower-triangular age matrix (`age_tri`). `age_order_d4_prove`, `age_order_d8_prove` and `age_order_d16_prove` (induction depth 2, 90 s) show that the harness's copy of the age-update rules preserves strict transitivity from reset across 0/1/2-wide allocations, arbitrary issue clears and partial or full flushes without clearing `age_tri`. `sel_equiv_d4_b2b0_prove`, `sel_equiv_d8_b2b0_prove`, `sel_equiv_d16_b2b0_prove`, `sel_equiv_d16_b2b1_prove` and `sel_equiv_d16_presplit_prove` (depth 1, 240 s) together with `sel_p1_d16_b2b0_prove`, `sel_p1_d16_b2b1_prove` and `sel_p1_d16_presplit_prove` (depth 1, 180 s) prove unbounded equivalence of the `USE_POP1=1`, `FAST_VALID=1` selector against a textbook golden reference. The equivalence tasks check depths 4, 8 and 16 with `B2B_PORT1=0` and `PRE_SPLIT=0`, and depth 16 with `B2B_PORT1=1` in both pre-split modes. The port-1 index tasks use those three depth-16 settings. All run under exhaustive all-triples transitivity on `i_ready_p0` using well-founded prefix induction (`0..DEPTH+1`). With `B2B_PORT1=0`, the second port's ready rows must also be a subset of the first port's. The checks cover one-hot selection, disjointness, no-branch port-1 eligibility, folded group pick/index, port-0/port-1 valid exactness, and port-1 index encoding. `cover` (depth 10, 90 s) reaches branch-first preemption with entry 0 on port 1, oldest-beats-lowest-index, two-wide allocation order and order across a partial flush. The last two witnesses require both tracked instructions to issue on the next cycle with no flush |
| `coherent_rs_issue2_selector` | Unrestricted valid, index and one-hot equality against tree and serial selection at two, three, five, eight and sixteen entries, and at eight and sixteen with a separate exclusion vector (`LOWER_READY`), where the tree and the serial scan take it too. Ready and branch inputs are arbitrary. Reservation-station readiness decoding is outside the helper proof |
| `coherent_rs_payload` | Unbounded binary payload equality with two-write banked storage for every row at four, eight and sixteen entries with seven-bit data. The sixteen-entry cases also check 125-bit payloads and 154-bit widths (RVY ValW, covering 127-bit RVY payloads). Writes are arbitrary, including same-row write collisions. Storage has zero initial contents. The station's winner-mask contract and general X/Z equivalence are outside the helper proof |
| `coherent_rs_capacity` | Unrestricted count and full-flag equality against modular issue/dispatch arithmetic at four, eight and sixteen entries. Counts, issue bits, dispatch bits and flush counts are arbitrary. Reservation-station event decoding is outside the helper proof |
| `debug_dirty_next` | Unrestricted equality of all sixteen dirty-word next-state bits against indexed clearing and set-mask priority. Reseeding, clear index, readiness and set masks are arbitrary. Debug-module event decoding is outside this helper proof |
| `debug_store_mirror_hold` | Unbounded validity and occupied-address equality against capture-on-push storage at 15, 16 and 32 address bits. Assumes initial reset; push, pop, address changes and later resets are arbitrary |
| `coherent_cpu` | Local SC ownership and LQ control invariants, including selected memory identity, staging permission and next state, launch, forwarding, SQ probes, cut holds, captured completion payloads and reservation clearing. Address-slot classification includes PMA permission, PBMT-alias membership and cache-region identity. The LQ tasks use eight entries and default preissue settings, with forwarding, Normal-cache, and `PROBE_LAUNCH=1` variants (`coh_lq_*_probe_launch_prove`), each paired with a companion cover task (`coh_lq_*_cover`), plus `coh_lq_reg_sector_prove` and `coh_lq_reg_sector_cover` checking `REGISTERED_SECTOR_MATCH=1`, exclusion of any requested byte in a held word, same-sector and same-edge store-push/invalidation L0 fill suppression, and reachability of disjoint-word bypass and same-edge push invalidation under pure hardware reset history (`reset_seen_q`) and exporting the slim `{high_zero, sector}` storage view from `coherent_lq_address_store` under `` `ifdef FORMAL `` + `` `ifdef COHERENT_LQ_REG_SECTOR_PROOF `` to prove exact address/sector/holder correspondence by k-induction. These eleven LQ proofs run at depth 4. Combined forwarding and Normal-cache tasks cover both settings of preparation while memory is busy. Standalone selector equality covers four, eight and sixteen entries at depth 1 after asserting the selector is register-free. SC classification also uses aligned, unaligned, non-power-of-two, empty and wrapping region configurations; six companion `coh_sc_*_cover` tasks (depth 10) witness coherent SC selection and completion on non-empty regions and non-coherent firing on empty and wrapping regions alongside `p_sc_empty_region_no_arm`. Per-task limits live in `formal/coherent_cpu.sby` and `tests/test_run_formal.py`. These are local invariants, not whole-CPU transaction proofs |
| `coherent_l0` | Unrestricted next valid-state equality for `coherent_l0_flags` across fills, store updates, and word, line, and block invalidations at 128 (`coh_l0_flags_prove`) and 256 (`coh_l0_flags256_prove`) entries, proved at depth 1 with no assumptions |
| `cache_way_choice` | In any register state of a 256-byte, 4-way `frost_cache` with 8-byte lines: an allocation that completes takes a way outside the tag stage's ownership mask (built from its registered set matches; simulation checks allocations against the miss slots themselves), the completion that one-cycle tags factor by the compare's outcome equals its reference form, a lone hit names its way, the way an access touches is never the next pseudo-LRU victim, and the victim walk restricted to the unowned ways picks one of them, the pseudo-LRU way whenever that one is unowned. Also runs direct-mapped, with delayed UltraRAM tags, and with the X3 L1I geometry of 512 sets and 18-bit tags (four ways, 8-byte lines, 30-bit addresses and flash invalidation). The checks are combinational, so the depth is one cycle |
| `cache_flash_valid` | A 256-byte flash-valid cache with 8-byte lines, two miss slots and two writeback slots, free inputs and arbitrary functional initial state. After each accepted invalidate-all, an ordinary read of a watched set and tag cannot hit until a matching installation. This includes lines already present at the start of the trace. A flat reference checks every valid bit after clears and writes, including other sets in the same row. Separate checks cover the registered read and last-set sweep entry; fast-mode RAM-valid agreement checks the duplicate representation. BMC runs 16 cycles; 24-cycle covers require a completed miss after invalidation without any observed installation, plus installation/hit, invalidation/miss and reinstallation/hit in four-way fast, direct-mapped fast and four-way hardware modes. The extra four-way hardware tasks use 24-bit addresses and 18-bit tags to check the separate valid gate used by the X3 L1I |
| `cache_dma_locks` | Three DMA locks, one owner per active line, ordered probe and invalidation, release and response ID, error and data through both reply stages |
| `cache_walk_order` | An accepted walk probes its aligned line and receives its acknowledgement before the tagged read. The response retains the walk ID, error and data |
| `coherence_observation` | The load queue's coherence port tracks one arbitrary ROB tag's observations through retirement, flush, and tag reuse, and replays it when DMA invalidates its line. See below |
| `coherence_replay_compare` | DMA-invalidation replay masks built from chunked compares equal full-width line equality at XLEN 32, 64, and 66. Assumes one initial reset. The depth-12 cover also targets the last row, including a match, one unequal chunk, replay in the next phase and reset during comparison. |
| `fvtri_cpu` | Connected cached CPU at X3 settings, VLEN 256 and depth 96. Each monitor has a BMC and a cover task. The only shared assumptions require initial reset, outstanding cached read IDs and held refused responses. External instruction and agent inputs remain symbolic. See the connected checks below. |
| `data_mem_request_router` | An unblocked uncached SQ write drives exactly its requested byte lanes when its address is in BRAM and none when it is not, whatever the MMIO bit says. A cover exercises a flagged word store at 0x1000. Physical device and PBMT=IO reads wait for arming and committed-store drain. A pending interrupt take holds arming until the hold has been off for two cycles. A flush cancels an unaccepted read. Blocked requests keep their address, kind and MMIO bit, read enables match acceptances, and only physical devices get peripheral strobes. Covers include PBMT=IO acceptance over the DDR alias and low BRAM, an NC load of low BRAM accepted with its MMIO bit after waiting for the write port, release after interrupt hold and flush cancellation. Assumes the load queue presents no new read while one is held. `bmc`/`cover` check `VARIABLE_UNCACHED=0` and `bmc_var_uncached`/`cover_var_uncached` check `VARIABLE_UNCACHED=1` as the core sets it |
| `data_mem_response_mux` | Load data selected among BRAM, MMIO, and cached DDR equals the reference selection at 32 and 64 bits for portable and Xilinx LUT5 builds. Each of the four tasks checks one combinational assertion in one frame with no state or assumptions |
| `dmmu_mmio` | One-step combinational checks of the DMMU's S1 MMIO classification, DTLB PBMT/device-window, atomic and permission verdicts, and candidate address split and fault selection against reference logic. For arbitrary DTLB contents, the S1 hit and walk-leaf permission verdicts use the live SUM, MXR and effective privilege |
| [`dmmu_transfer`](dmmu_transfer.sby) | Prove skid slip, hold, kill and transfer of the complete issue packet through S1. Check the S1 cache refill at the DTLB input, including VPN, extended PPN, PBMT, permissions, ASID qualification and invalidation. A 64-frame witness uses seventeen page walks and a retry to keep a mapping in S1 after eviction from the sixteen-entry DTLB. It reaches both refill and cancellation. |
| `dmmu_capture` | Bounded and inductive checks of the S2 packet, one-cycle bypass, refill and flush exclusion, and the preceding LQ tag/valid pair. Assumes initial reset and allows arbitrary issue order, flushes and exported entries. The S1 clean verdict is constrained to a fault-free hit. Covers LQ/SQ bypass, a bypass beside a killed S1 resolution and a load look-ahead followed by an S1 lookup without an S2 capture. A walk refusal resolves S1 only after S1's own request was accepted, and a walk request implies the registered hold that selects its VPN. Covers a refusal for S1's page that arrives before the accept and leaves the request asserted |
| `dmmu_bypass` | Inductive comparison of issue eligibility, address, fault, MMIO and the IO attribute against an ordinary level-masked, lowest-index lookup of arbitrary exported entries. An eight-step replay compares the registered result with the real S1 DTLB port under the same ASID and permission controls. Covers two overlapping installed leaves with distinguishable PPNs, consecutive hits on different pages and issue immediately after SUM, selective SFENCE.VMA and ASID changes |
| `dmmu_ppn_equiv` | Full-output induction against the complete DMMU from `6d8b088c5` with translation and PMA faults given priority over misalignment in both designs. The reference applies alignment after selecting the translation verdict. Both take a walk refusal only after S1's own request was accepted. The comparison includes the real three-port DTLB and 256-entry S1 cache. The reference also has the RVY ports of the live DMMU, with its RVY outputs tied as the live DMMU drives them without RVY. All 27 original outputs and every original state bit agree in the same cycle, including invalid payloads. A separate reference selects the IO attribute from the original DTLB entries, S1 cache or walk response and checks the new output on the same edge. Only the first reset and identical arbitrary initial payload/RAM contents are assumed; later inputs are free. Covers install real leaves before ordinary load/store bypasses (no atomic, SC or CMO flags), S1 load/store results, a superpage and each PPN group. The runner checks paired ports, original state coverage and fixed assertion/reference sources. `prove` uses depth 2 and a 1,800-second limit; `cover` uses depth 20 and 900 seconds, running in the parallel `test-formal` matrix. |
| `dmmu_va_next` | The lookup stage's next payload, with the skid choice selecting the VA in one LUT per bit after the issue address, and the result stage's next VA, with the lookup stage's advance selecting last, equal the whole-payload selects. Combinational equivalence for every register state and input, in the portable and Xilinx-primitive builds |
| `immu_bare` | With translation off, the IMMU's physical addresses and fault flags equal the reference for every PC, with the page-end input formed from the PC, and word 1's fault is the PMA check of the next page. Only a fault-free crossing between executable memory tiers selects a short window for a port change. Both early steering bits match their Bare outputs. Capacity tasks select 1, 64, and 128 GiB explicitly. The XLEN 32 and 72 variants check only Bare mode and width conversion |
| `immu_page_offset` | In both RVY builds the cached indication matches the physical address on hits, on misses and in Bare mode. The address selector agrees with the full tag match on every hit. A bank collision with both tags missing forces a reload. Both keys preserve the original resolver's pages, faults, privilege and ASID. Full and filtered invalidations drop both results. Covers include four consecutive alternating hits with a last-halfword crossing, a split primary that is not saved, a saved neighbor fault and an ASID change. The second key supplies a page only when it is populated and in the primary's PMA tier, and it never holds a split pair, so the presented tier and the split hint are always the primary's; a capture that misses keeps the primary page. Covers reach a cold miss in another bank, a valid second key of the other tier on a miss and on a refused hit, and an unresolved capture that keeps the page. Translation preserves the live page offset. Crossing windows use the captured second page, which equals a reference selecting its fault VA before capture. The captured and visible port-change decisions match the two translated addresses and fault flags. The early port-change and first-word fault bits agree with the reported bits whenever the physical pair is valid. Intra-page windows share word 0's translation and faults. The page-end input is assumed equal to `&i_pc[11:2]`, as `fetch_pc_decoupled` registers it. Word 1's address and the translated split term equal their earlier forms, which tested the PC's offset bits. Unbounded, with `-keepdc` `cover` witnessing crossing and intra-page paths and a crossing PC while the primary key stays in its page. The ITLB can give any answer allowed by its output contract. Its PPNs are its stored PPN parts with the lookup or next VPN's low bits joined for the hit's superpage size, the parts are zero where those bits go, and the gigapage and megapage flags are exclusive. Assumes one initial reset |
| `immu_memo` | Svvptc: the fault memo clears on every full flush and every 64-clock epoch. A completed registered refusal also expires within 64 clocks, including on a wrong path that never traps; a flush drops even a coincident response, and a known first-word fault completes a crossing window without waiting for its neighbor, including when its response coincides with expiry beside a warm faulting neighbor. An unknown neighbor stays marked faulting with the first word's cause and its own virtual page. Unbounded checks track memo and completed registered-fault ages independently and prove that each is bounded by the free-running epoch, alongside depth-68 `bmc` and `-keepdc` depth-68 `cover` witnessing epoch expiry, flush drop and memo fill. Memo fills require a walk accepted after the last full flush, and only such a walk's refusal resolves the live key; a cover drops a refusal from a walk accepted before the flush. ITLB and walker answers are arbitrary. Assumes one initial reset |
| `immu_successor` | Superpage successor eligibility, physical page and PMA verdict equal the selected-leaf reference for arbitrary ITLB contents and walk state. Combinational equivalence without environment assumptions |
| `immu_capture_next` | The next states of word 1's fault, its cause, its VA-placeholder select and the neighbor-miss flag, built with the first-word fault (or its cause) and the superpage successor entering one final LUT each, equal the reference that selects word 1's verdict in priority order and then clears, captures or holds; the capture's resolved verdict equals the reference too. Combinational equivalence for every register state and input, in the portable and Xilinx-primitive builds |
| `line_arbiter_grant` | Portable and Xilinx-primitive builds check priority, ready signals, the entire selected request and response routing by port prefix from arbitrary state. After reset the proof counts competing grants and checks service at the bound. The three-port task allows five competing grants at limit four in nine frames. The two-port task allows eight at limit eight in twelve frames |
| `line_port_axi_bridge` | At the 64-byte width used below the L2, AR, AW, and W hold steady until accepted, also through a CPU reset, and are low through the AXI side's reset, which drops them; read responses carry the right ID, stale read responses are dropped, and in-flight IDs are tracked. Against a reference that splits owed transactions at each reset, no request is accepted while one from before a reset is owed, so every forwarded read or write response answers a request made since the reset. AR and AW carry the accepted ID. W carries the accepted data and strobes. An independent reply queue checks readiness, output validity, ID, error and read data through simultaneous R and B, delayed B delivery and replacement on drain. Covers require two outstanding AR handshakes or a concurrent R and B for distinct IDs backed by AR and both AW and W. The safety inputs allow replies in either channel for an outstanding ID. BMC and cover tasks check the default, 64 GiB, and 128 GiB address widths. Assumes unique in-flight IDs |
| `line_size_adapter` | A request goes to its sector of the wider L2 line: aligned address, data copied into every sector, strobes only in its sector, id and kind unchanged. The response passes through its error and returns the sector computed from the accepted address of a watched ID. Assumes replies only for an outstanding watched ID and reuse only on or after its reply. Covers include a stalled offer, a reply beside another ID's acceptance and same-edge reuse for a different sector. |
| `lq_normal_fill_policy` | Classifying the uncached snapshot before response selection equals classifying the selected response address, for strict, Normal read-cache, and legacy policies; arbitrary state, no assumptions |
| `low_bram_presenter_tier` | `low_bram_fetch_presenter` presents the same low-BRAM fetch responses with and without separate address retargeting (`bmc`, unbounded `prove`, and depth-12 `cover`). See below |
| [`ptw_banks`](ptw_banks.sby) | Prove valid bits, replacement, distinct keys and hit-to-issue pointer and global-bit selection for the 16-entry level-1 and four-entry root walk caches. A free key sampled once in each bank checks every possible tag without limiting the walker. A 320-frame sequence reaches wrap, replacement of a live slot, the highest slots, both banks hitting together, discard and a fresh walk. PTE classification stays with `ptw`. |
| `ptw` | Bounded reference-PTE classification and independent root-to-leaf read-address checks, including cache hits. Shadow cache entries take their tag from the accepted request and their pointer from the independently selected response PTE. Cached pointers from an arbitrary stable watched line equal its valid non-leaf PTEs; discard clears both arrays, fills are valid and tags unique. Checks use two entries per array at depth 64 across all ten main BMC and cover tasks (default, wide, 2g, external and `bmc_resp_errors`/`cover_resp_errors` with memory response errors enabled, with the BMCs using `abc bmc3` and `-keepdc` memory mapping; per-task limits live in `formal/ptw.sby`), one entry at depth 40 for replacement, and no cache at depth 16; depth-64 covers reach replacement in both arrays and post-replacement L1 PWC hits (`c_pwc_l1_hit_after_replacement`), and `cover_resp_errors` reaches memory-error walk termination. Assumes responses only for outstanding reads and the port contract that a new root context requires a discard. N is valid only in level-0 leaves with PPN[3:0] = 1000, which answer the requested 4 KiB page with VPN[3:0] substituted into the PPN. `c_ok_napot` covers the supervisor read/write/execute leaf from [`svnapot_leaf.S`](../verif/testrig/traces/svnapot_leaf.S). The successful page response echoes VPN `0x13`, substitutes `0x3` for the encoded low PPN nibble to return PPN `0x80013`, and carries the leaf's R, W, X, U and D bits. PBMT, PBMTE and reserved PTE bits determine page faults; NC/IO DDR leaves return the alias PPN or an access fault when no alias exists, and NC/IO leaves that name the alias window itself (or, at 2 GiB, the addresses between DDR and the window) return an access fault; both faults retain the leaf permissions for page-fault precedence. `p_ok_not_window` checks accepted leaves against the window decode, independently of the walker's fault bound. Covers on the maps with an alias reach the NC and IO window faults. The wide tasks use a 64 GiB aperture, and the 2 GiB tasks the VCU118 window, whose alias is above 4 GiB. The non-FROST-map tasks check the no-alias DDR refusal with retained leaf payload, PTE-validation fault precedence and successful NC/IO device-leaf responses; covers reach both NC and IO refusals and device translations. |
| `ptw_pbmt_alias` | On the default and relocated 256 MiB DDR maps, every address misses the alias. Aligned 4 KiB, 2 MiB and 1 GiB NC and IO leaves keep their PPN and fault exactly when their byte range overlaps DDR. The relocated map starts 2 MiB plus 4 KiB above the default base. `cover_relocated` reaches a fault at each leaf size, with each superpage witness starting far enough below DDR that the next smaller leaf would miss it. At enabled power-of-two capacities from 1 through 128 GiB, the alias decode equals the full-address range check for every address. Each capacity has six witnesses for direct references to the alias window, one fault for each combination of leaf size and NC or IO type. Maps of 4 GiB and larger exclude their top 2 GiB. At 1 and 2 GiB the tag table ends the aliased DDR range. An NC or IO leaf faults if any byte lies between the end of aliased DDR and the end of the alias window, including the hole corresponding to the table. The first page alone determines the returned PPN. A superpage can therefore fault and still return an alias PPN. The `ptw` tasks check walker responses at 1, 2 and 64 GiB and on the external map. These tasks run alongside `ptw` in the parallel `test-formal` matrix |
| `sc_head_query` | The coherence match and cached/uncached classification for the store-conditional at the ROB head equal direct comparisons of its selected address, from arbitrary table state |
| `tlb` | Lookup, insert, and flush by page, ASID, both, or all: a watched entry (with its ASID and global bit) stays intact and every matching lookup under its ASID, or any ASID when global, hits it; a non-global entry never matches under another ASID; each flush form removes exactly the entries it names (an ASID flush spares global entries); no port hits while no entry is valid; and the one-hot lookup select returns the lowest matching entry's fields. Proved unboundedly by depth-3 induction (`prove`, `prove_itlb`) alongside depth-20 `bmc`/`bmc_itlb` and `cover`/`cover_itlb`. The watched lookup, gigapage, PBMT and global witnesses require port zero to select that entry even when translations overlap. The DTLB uses 16 entries and 3 ports; the ITLB uses 16 entries and 2 ports with fetch permission, PMA and superpage-successor checks, data verdicts disabled, and the PPN select tree, whose PPN parts (the output contract `immu_page_offset` assumes) equal the selected entry's |
| `dtlb_entry_verdict` | Inductive checks of entry validity, permissions, PMA and PPN against the data lookup for every offset. S1's PMA flags match each accessed page, including mixed leaves at the end of the uncached alias. On whole leaves they also equal the registered flags. The proofs use the default and 256 MiB DDR maps. Covers use 2 GiB and 256 MiB for U-mode hits, uniform 2 MiB leaves, mixed leaves, SUM, selective SFENCE.VMA and ASID changes. The 2 GiB map has a full atomic gigapage below the tag table. The small map also reaches a gigapage crossing the end of DDR and an NC load refused in the disabled alias window |
| [`tlb_csr`](tlb_csr.sby) | Prove every full TLB flush also requests translation cancellation at decode and at the registered outputs, including their cycle alignment. Check the committed state after each accepted write. A root PPN change under the same ASID requires a full flush. Changing both PPN and ASID cancels translations without clearing tagged entries. Status writes require a full flush on an MPRV change or an MPP change under MPRV. Witness all four cases. |
| [`l2tlb_filter`](l2tlb_filter.sby) | Prove exact validity changes for every set and way and all 32 superpage entries using the captured flush and the RAM outputs. A 531-frame trace fills three entries in set 511. After a complete ASID scan, the global and other-ASID entries return their own PPNs and the matching non-global page asks the walker again. |
| `l2tlb_scan` | Induction on the 512-set, four-way TLB checks an ASID-only scan from set zero through the last compare. Every uninterrupted step reads and advances to the next set. The last compare returns to idle. A second flush during a scan selects clear-all and returns to idle. Only the initial reset is assumed. Completion and interruption witnesses use eight sets with the same four ways and 32 superpage entries. Data invalidation is outside this control proof. |
| `l2tlb` | The second-level TLB, as a two-set, two-way array with a two-entry superpage side array: for a watched page and ASID, every hit is backed by a fill that no flush (page, ASID, both, or all) has removed and returns that fill's PPN, PBMT, permissions and level bit for bit, including a 2 MiB or 1 GiB fill whose region holds the page and a page flush that names another page of that region; no lookup runs or is accepted while a flush runs, only clean translations fill (4 KiB leaves the set-associative array, superpages the side array), a superpage hit never reaches the walker, no response leaves with a discard raised, and flush-all empties both arrays. Covers reach each flush form, a hit on a global entry, 2 MiB and global 1 GiB hits, and an ASID flush that spares a global superpage. The small array also checks the entire response selection against the hit pulse, including when the response is invalid. The miss witness needs a resident page, a hit, a matching flush and an accepted walk on retry. After cancellation without a flush, the port must be silent and ready on the next cycle unless discard remains asserted. At production size the hosted `cancel_prove` induction matches the pending walk to the wait state and checks that cancellation. Only initial reset and discard with each flush are assumed. The hosted `cancel_cover` task witnesses the silent walker. It also proves that the three data selectors agree with the hit pulse after every edge. Each cancellation task has a 120-second limit. The shared walk port retains the last accepted owner until reset, invalidation or another acceptance. An instruction request refused by the registered selection keeps priority through stalls until accepted, withdrawn or cancelled. Covers include a delayed owner and a contested retry. The fast `test_l2tlb_request_equiv.py` check compares all state and outputs with the original idle control at the same array sizes using Yosys equivalence, and requires a mutation that loses an ordinary lookup to fail. The flow wrapper connects both RVY ports. The registered RVY tasks in mmu_rvy check l2tlb directly. The separate 13-frame `rvy_hybrid_flow_bmc` task keeps the same walk history and checks three RVY response properties and equality of the copies of the hit pulse. A walk forwards the complete field, a hit clears the leaf A=0 marker and the output selects the correct source. |
| `uncached_read_capture` | Checks the uncached read equation and the actual registered pending bit against enqueue, downstream handoff and reset priority from arbitrary state over three frames, with no assumptions |
| `coherence_home_twin` | The home's probe-address match, registered writeback reply selection, forward turn selects, and the parking, waiter-mask and fill-image next-state selects equal their portable form, at one way with two fills, four ways with three fills, and 40-bit addresses. Both forms open undefined values, preserve matching compiled RAM initializers, cut every register, verify matching compiled ports and prove every comparison point including the LUT cone (see Primitive twins). Saved copies are released after transfer into the active comparison. Per-task SBY and runner limits live in `formal/coherence_home_twin.sby` and `tests/test_run_formal.py` |
| `coherence_home_engine_twin` | The engine's probe-reply match (LUT6) and per-doubleword sector write selects (LUT3) equal their portable forms at 32-byte and 64-byte lines and at 40-bit addresses, where all five address groups enter the match LUT. Both forms open undefined values, cut every register, verify matching compiled ports and prove every comparison point including the LUT cone, within a 240-second limit (see Primitive twins) |
| `coherence_l1d_zero_index` | Unbounded equivalence of the complete look-ahead blocking vector, whose zero rule names a lower zero record's twin by the next record's upper flag, with the same vector naming the twin by its block address and by a next-index versus head test; the full-line rules are copied unchanged. The same task shows that the upper-flag `GetMZero` choice implies both alternatives. The comparison abstracts all selector inputs and assumes the upper-flag line (an upper record follows the lower sector of its own block and is never the head), twin pairing (a zero twin follows its lower zero record, a data twin its acquired full lower record) and the registered same-block head conflict. The companion `zero_index_invariants` task proves these queue and sampled-conflict facts by induction on the production store buffer with 56-bit addresses. It keeps all buffer assertions and assumes its documented push/pop/seal/acquire/claim contract; the L1D controller's compliance with that contract is outside this task, and the zero-line and full-line control BMCs check the upper-flag line on the composed L1D. Endpoint and write-back conflicts can only add blockers to the sampled older-record contribution |
| `coherence_l1d_lookup` | The store head's readiness, with the gather hold, endpoint 0's write-back credit and the write-back address comparison applied in one final step, the SC readiness, with the grant selection applied last, and the Idle lookup address, formed for both values of the head's readiness and selected by it, equal a reference that forms each readiness as one conjunction and the address from one priority chain holding the head in its place. The combinational tag merges are inlined. All registers and the outputs of the other submodules are free, with no assumptions. The proof covers one, three and eight miss slots, the last with stream prefetching |
| `coherence_l1d_twin` | The L1D acquisition-endpoint select (LUT6 per bit for grant and adjacent-read arbitration), operation-register input selection (LUT6 per bit), phase-register input selection (LUT6 per bit) and per-(read slot, store record) blocking reduction (two LUT6s, one LUT4 and one LUT3 per read slot) equal their portable forms with one and three miss slots, with eight miss slots and stream prefetching (the configuration that sets the credited read turn and reaches the operation LUT6's other half of rows), and with eight miss slots, 32-byte home lines, stream prefetching, zero-line and full-line writes (`l1d_twin_line32`). Both forms open undefined values, preserve matching compiled RAM initializers, cut every register, verify matching compiled ports and prove every comparison point including the LUT cone. The four-way, 64-byte task `l1d_twin_four` has a 1,920-second limit. The one-way tasks have an 840-second limit (see Primitive twins). The read selector is compared by `coherence_control` |
| `cached_tier_adapter_twin` | The read-slot valid, live, sent and open next-state LUTs equal their portable form, with and without split read requests. Both forms open undefined values, cut every register, verify matching compiled ports and prove every comparison point including the LUT cone, within a 60-second limit (see Primitive twins) |
| `data_mem_request_router_twin` | The MMIO drain-accept gate (LUT4) equals its portable form. Both forms open undefined values, cut every register, verify matching compiled ports and prove every comparison point including the LUT cone, within a 60-second limit (see Primitive twins) |
| `dmmu_twin` | The lookup-stage and result-stage VA selects (LUT3 per bit) equal their portable forms. Both forms open undefined values, cut every register, verify matching compiled ports and prove every comparison point including the LUT cone, within a 810-second limit (see Primitive twins) |
| `immu_twin` | The physical-address-valid select (LUT6) and the next-state LUTs of word 1's fault, its cause, its VA-placeholder select and the neighbor-miss flag equal their portable form. Both forms open undefined values, cut every register, verify matching compiled ports and prove every comparison point including the LUT cone, within a 180-second limit (see Primitive twins) |
| `immu_twin` (`immu_twin_hold`) | The same at the fetch stage's four hold-polarity copies (`PA_VALID_COPIES=4`, `PA_COPY_HOLD=1`), where each copy LUT forms the fetch hold, within a 180-second limit (see Primitive twins) |

Run both induction and reachability for either component sequencer with

```sh
./scripts/frost.py formal --target cache_dma_locks
./scripts/frost.py formal --target cache_walk_order
```

Both harnesses use 32-bit addresses and 32-byte lines. They require initial
reset and constrain peer replies to outstanding handshakes. Ready signals
can stall indefinitely. The proofs establish safety without assuming
eventual progress. CI runs both pairs.

* `cache_dma_locks` uses fresh three-bit IDs on acceptance and nonempty
  write masks. The independent slot history distinguishes L2 acceptance
  and release from lock reuse on response. Induction uses depth 6. Nine
  depth-24 covers include all locks occupied, a same-line collision on
  release with a spare slot, independent probe, invalidation and issue
  stalls, and out-of-order replies. Each task has a 180-second limit.
* `cache_walk_order` checks the two-bit walk ID and probe ID 11. L2 must
  echo the fired read ID. Induction uses depth 10. Two depth-14 covers
  reach a successful read and an error after stalls at both interfaces.
  Each task has a 90-second limit.

`coherence_observation` follows an arbitrary ROB tag, so it covers all 32 at
XLEN 64: the pending observation, its table entry and line, cleanup on
retirement or flush, the registered replay mask, and table payloads that a
flush or reset should have discarded staying invisible. All three tasks start
in reset. The `prove` and `cover` tasks assume neither commit lane retires a
tag observed in the current or previous cycle. The `prove_unrestricted` task
checks the same table, replay and admission properties even for these
overlaps. Commit clears old table data, a pending write wins over commit,
and a new observation can enter the pipeline on that edge. A flush killing
the tag takes priority over all three. The port checks do not establish
which overlaps the CPU can produce. A clean admission sees no live or
pending observation of its line. Because the replay mask is
registered, it can name an observation cleared on the same edge.
Commit reaches the table one cycle after retirement. The registered mask
can therefore arrive two cycles after retirement. Under the dispatch rules,
`rob_occupancy:prove_requests` excludes tag reuse on the intervening cycle.
The ROB gates replay with the old live bit, so an allocation on the mask
edge cannot inherit that replay. These checks do not compose the full CPU.

`low_bram_presenter_tier` compares response validity, addresses, PC, faults,
and data, bounded and unbounded (ABC PDR), while PA0[31] is clear in the
current and previous cycles; when it is set, the DDR provider serves the
fetch and masks the low responses. It assumes a reset on the first two
cycles, which clears arbitrary memory history.

### Distributed RAM readback

Run `./scripts/frost.py formal --target sdp_dist_ram` for the full sweep.
Use `--task ram_min_prove`, for example, to select the two-row proof.
CI runs each proof by induction at depth 3 and each
cover search at depth 8, with a 60-second limit per task.

| Rows × bits | Proof | Reachability |
|---|---|---|
| 2 × 1 | `ram_min_prove` | `ram_min_cover` |
| 8 × 9 | `ram_odd_prove` | `ram_odd_cover` |
| 32 × 32 | `prove` | `cover` |
| 32 × 64 | `ram_xlen_prove` | `ram_xlen_cover` |

The first frame chooses an arbitrary address that the harness then holds.
Both RAM ports remain free. An independent word starts at zero and records
only enabled writes to that address. `p_storage` checks the stored word even
while the read port looks elsewhere. `p_read` compares the current port
output with the word whenever the read address selects that row. The
script requires both assertions, all three covers and no assumptions.
Each cover starts from a previously written nonzero value and uses
different write data. A colliding overwrite exposes the old word before
the edge and the new one after it. A disabled write and a write to
another address must preserve the word.

To check sensitivity in a scratch copy, connect the harness instance's
`i_read_address` to `i_write_address` and rerun the target. Each proof
must produce a `p_read` counterexample. The [image-backed RAM tests](../tests/README.md#test_run_cocotbpy)
exercise the separate `sdp_dist_ram_init` primitive.

### Standalone harnesses

The [standalone configurations](standalone/README.md) run outside CI.
A cover witness establishes reachability. Only a completed safety check
can exclude assertion failures throughout its checked frames.

| Target | Tasks outside CI |
| --- | --- |
| `fv118` | `fv118_bmc` |
| `fvtri_cpu` | `fv080_bmc`, `fv080_cover`, `fv082_bmc`, `fv082_cover`, `fv089_bmc`, `fv089_cover`, `fv100_bmc`, `fv100_cover` |
| `nic_dma_equal` | `equal_bmc` |
| `store_wbuf_claim` | `claim_bmc` |
| `vec_hold_reuse` | `vhold_lq_bmc`, `vhold_sq_bmc`, `vhold_sq_cursor_bmc` |
| `vec_int_exec_mask_pair` | `pair_bmc` |
| `vec_unit_prepare` | `admit_owner_reach`, `admit_queue_reach` |

Seven standalone safety tasks have matching reachability searches. The
[local diagnostic table](diagnostics/README.md#standalone-safety-and-reachability)
lists the exact pairs. In particular, the directed VMT and DMA examples
exercise narrower schedules than the free-input searches.

### Connected CPU checks

The `fvtri_cpu` pairs keep the CPU's internal producers and consumers
connected. The standalone component environments are disabled. The fetch
providers are outside the model, so instruction bits and sideband can
vary independently at the CPU pins.

`fv080_bmc` checks ownership on every restore. In one trace, slot 2
receives `0xd871` (C.BEQZ) with a symbolic expansion of `0xfff1e8ef`
(JAL x17) marked illegal. The illegal bit clears the branch class, so
dispatch saves no checkpoint. The separate JAL flag triggers early
recovery. At frame 6, with reset low and the live mask empty, the CPU
requests a restore of checkpoint 0. The registered checks for a live
checkpoint and a matching owner tag fail at frame 7.

The one-frame `rvc_predecode:bmc` check isolates sideband generation.
For either half of any 32-bit word, `imem_make_sideband` marks every
compressed JAL expansion legal and sets `rd` to x0. The
[delivery checks](#fetch-sideband-delivery) follow the data and metadata
through storage and selection to IF and PD. The raw CPU diagnostic keeps
its symbolic pins and checks every restore.

| Tasks | Scope |
| --- | --- |
| `fv080_bmc`, `fv080_cover` | Compare checkpoint save slots, live owners and restored next state, check stall stability and compare actual dispatch against independent vector exception classes. Cover goals include ID reuse with a changed type, a stalled redirect, widening overlap and nonzero restart. |
| `fv082_bmc`, `fv082_cover` | Check the binary and one-hot MSI pins on both IMSIC files against previous external inputs, and the one-hot CSR select against the actual selector. Exercise changes of ID and level and a claim beside an unrelated MSI. |
| `fv089_bmc`, `fv089_cover` | Check both commit ports against every current and previous observation. Watch a reset-sampled tag through retirement, slot-zero invalidation and clean reallocation. The age filter applies only to witnesses. |
| `fv100_bmc`, `fv100_cover` | A whole-packet FIFO and ownership scoreboard check the split queue, held descriptors, conflicts, grant-to-retirement handoff and completions. Line replies require a previously issued ID. Reply data, errors, order and backpressure are free. Follow a waiting scalar drain, denied grant and conflicting arithmetic reservation through a completed span. |

The [local recovery checks](diagnostics/README.md#recovery-and-fetch)
separate controller guarantees from CPU wiring. The nine-frame
`w3_fetch_contract` checks checkpoint ownership. It assumes both words
carry their generated sidebands whenever IF accepts a normal or collapsed
response, even for a short window. Using this check in an end-to-end
proof requires verifying that assumption across provider storage, word
selection, splits and stalls. IF must also deliver each compressed
parcel to PD with its own expansion and illegal bit.
Both ID equivalence modes still compare the original raw jump flags.

### Fetch sideband delivery

A clean word carries the complete `riscv_pkg::imem_make_sideband` result
for its own 32 bits. Three targets check this contract at successive points.

1. `fetch_sideband_store` watches an arbitrary row. A reference
   captures all eight words and recomputes their sidebands. Induction
   checks write enables, validity, stored pairs and bank reads, including
   bank 0 reading the next row when word 0 is odd. Both tasks assume
   initial reset. `prove` checks 64 cached rows and `prove_direct`
   checks 256 Normal rows.

   For the split Normal banks, the proof assumes line parity changes
   at a line crossing, as implied by consecutive IMMU word offsets
   even at a page wrap. A response must name an outstanding command.
   Neither latency nor order between IDs is constrained. The reference
   tracks each accepted physical line until its engine drains one clock
   after receipt. It checks candidate and engine parity, the saved packet,
   fault tag, discard state and both halves' write enables against the
   command and raw response. Written rows retain their data, sideband and
   tag through invalidation and reset. Covers include both reply orders,
   one fence cancelling two replies, reset while full and a demand fault.
   The direct shadow reference starts at installation. The acceptance
   monitor distinguishes bus receipt from release of the engine.
2. `fetch_sideband_delivery` leaves direct bank outputs and validity free
   at the storage boundary. It proves that each word IF requires, with its
   metadata, comes from one valid source, the provider registered as that
   word's owner. Each provider's reply is checked against its own storage:
   word 1 when it is ready, and word 0 when the provider leads the request
   it holds. Each held word uses the registered fill candidate of its line
   parity. Both words use the same candidate unless the request crosses a
   line boundary. The owner of word 0 leads whenever the owner is split or
   its request is not, so the storage result then applies to the selected
   pair.
   The companion target `fetch_owner_lead` separately proves in both hart
   configurations that every non-faulting F1 or collapsed IF accept takes
   word 0 from a provider that leads its held request, under six core-level
   assumptions about split hints, translation-context invalidation,
   redirects, debug fetch invalidation, and sticky fatal stops (checked
   against the RTL and asserted in simulation in `frost_hart.sv`). `prove`
   uses two direct ports.
   `prove_pair_uncached` checks the two 8-byte low-port slots against
   their own fill records. Both configurations keep the provider request,
   hold, retarget and fault logic, the fetch owner, the hart selectors and
   the real IF accept logic. Translation lookup results, memory service and
   selected back-end outputs are free. Both sideband configurations assume
   only initial reset. The sideband, owner and parcel checks all assert that
   the instruction MMU sees the fetch PC from the first reset edge onward,
   including during stalls.
3. `fetch_parcel_delivery` reads the CPU with the F1 owner bypass that
   `frost_hart` turns on. It assumes initial reset and the same word
   qualifications at normal or collapsed IF acceptance. It checks push
   width, flushes, parcel length, pair eligibility and slot selection.
   Pair eligibility is checked against the predecode of the delivered
   parcels. A non-control, non-serializing instruction can lead a pair.
   A conditional can lead its sequential successor. For a taken pair the
   transfer must be queued, end its window and select the start of the target
   window. Slot 2 must be a non-control instruction. At PD the check compares
   each live clean packet with the saved queue view and checks the second
   PC against the sequential address or full target. Safety runs for six
   frames. Twelve-frame cover reaches paired targets including JAL x0 and
   a return. The CPU retains early recovery and fault hold. The result
   through PD is bounded. These checks make no claim about checkpoint
   ownership.

[The shared predicate](fetch_window_contract.svh) uses the effective IF
width, including promotion of a predicted short window. An effective
word-0 fault ends the obligation. Otherwise word 0 must match. A short
window or span tail uses only that word. A full window also requires
word 1 ready and, unless word 1 faults, a matching second sideband.
A split reply requires word 1 ready even when IF uses only word 0.

The local `w3_fetch_contract` diagnostic still assumes matching metadata
for both words on every accept. It constrains unused and faulting data
and omits the full-window readiness check. Its premise is therefore
different from the qualified one proved at IF acceptance. Together,
`fetch_sideband_delivery` and `fetch_owner_lead` cover the word-0
storage match for every non-faulting IF accept under the core-level
assumptions listed for `fetch_owner_lead`.

### Peripherals

| Target | Checks |
| --- | --- |
| `imsic_priority` | Run `./scripts/frost.py formal --target imsic_priority` for `prove` and `cover`. The combinational proof checks the production selector at 63, 191, 511 and 2047 IDs in one frame. Identity zero is reserved. All other candidate bits are free, with no assumptions. The one-hot result must isolate the least set bit by subtraction, and the numeric ID must decode to that same bit or be zero on an empty mask. Eighteen covers witness empty, all-set and last-only masks at every width and competition across 63/64 in each multiword configuration. |
| `imsic_file` | The interrupt-file properties of `imsic` below, proved for one file in the CPU's configuration: 63 identities, APLIC delivery, and the select and identity decodes the CPU registers beside `*iselect` and its MSI ingress, which must match the binary select and identity. |
| `imsic` | In each interrupt file, `*topei` is the lowest identity that was pending, enabled and eligible a cycle earlier, or zero when there was none. A zero threshold admits all identities. A nonzero threshold admits lower identities only. After a cycle without a claim or register write it is still such an identity; the interrupt line is set exactly when `eidelivery` was 1 and such an identity existed a cycle earlier, or follows the APLIC's line with `0x40000000`; `*ireg` reads match the spec's register map and only the odd selects from `0x81` are illegal; and each pending and enable bit, `eithreshold` and `eidelivery` take exactly the update the cycle's claim, register write and MSI give, so an MSI sets only its bit and a claim clears only the reported one. Each file receives exactly the valid stores to its own page, with their identity. Reset is held in the first cycle; inputs are arbitrary afterwards. `bmc`, `prove` and `cover` use two harts and 63 identities, `prove_harts3` and `cover_harts3` three harts and 191 identities without APLIC delivery, `prove_ids511` one hart with 511 identities, and the 2047-ID suite checks one hart with 2047 identities: `bmc_ids2047` retains the original depth-3 check of all 16,397 scalar assertions (2,400 s), while a five-stage acyclic compositional induction chain (`prove_ids2047_prio_oh`, `prove_ids2047_prio_top`, `prove_ids2047_ctl`, `prove_ids2047_bits`, `prove_ids2047_cases`, 600–1,200 s each) proves all 51 vectorized word-level equivalents covering all 2047 identities unboundedly without circular assumptions, paired with an un-cut depth-6 `cover_ids2047` (1,500 s) witnessing all 18 covers. Delivery and threshold covers use the previous decision. In the claim and MSI race for 2047 the identity stays pending and the asserted local line accompanies a top of 2047 |
| `async_fifo` | The NIC's clock-crossing FIFO with two unrelated free-running clocks: occupancy bound, conservative credits, ready margin, no underflow, Gray-coded pointers, and in-order, intact delivery of a watched word, at 4 entries of 4 bits. The `limit_bmc` and `limit_cover` tasks add the runtime occupancy limit (`DYNAMIC_LIMIT = 1`) with a free limit above the one-word margin and at most the depth. Under any fixed ceiling on these settings, occupancy stays at or below that ceiling less the margin. Writer readiness tracks the last write-edge sample. Covers require refused writes at the full and reduced thresholds and immediately after a reduction below the queued word count. Formal register pre-zeroing is removed; the reset environment models the NIC's staggered-assertion overlapping-reset contract (`nic_mac_cdc` / `nic_domain_reset`, allowing either reset domain to assert first while requiring an overlapping window until both clocks sample reset and permitting staggered release), with `cover_staggered_assert_wr_first`, `cover_staggered_assert_rd_first`, staggered release, runtime reset recovery, wrap, and full-skid witnesses at the same depth as the BMCs |
| `nic_irq` | NIC interrupt controller and completion moderator elaborated through `read_slang`: unbounded (`prove`, depth 4) sticky W1C status with event-over-clear priority, direct, W1S, and W1C mask updates, registered `o_irq` gating, and relational equivalence against an unmasked shadow instance showing mask writes never alter `o_status`; plus bounded (`bmc`, depth 14, `TICK_DEFAULT=2`) RX and TX coalescing against an independent completion-count-since-ack and first-completion-timestamp specification (`delay * tick`) covering count thresholds, timer deadlines, mid-interval CSR write isolation, and lossless completion tracking. Assumes reset on cycle 0 and leaves reset unconstrained afterwards in both `prove` and `bmc`. Unexplored inputs: within `bmc` depth 14, timer deadlines are exercised only up to about 12 cycles and frame and delay counters never approach saturation |
| `nic_dma_front` | NIC two-engine coherent DMA arbiter and tracker (`ADDR_WIDTH=8`, `LINE_BYTES=4`, `NUM_ENTRIES=4`, `SIDE_CAP=3`, `STARVATION_LIMIT=2`, `HOLD_LIMIT=3`) across arbitrary synchronous resets and raw `i_stop` requests, to 10 cycles (`bmc`, depth 10; `cover`, depth 12): coherent port requests stay inside the configured RAM aperture and use only free DMA IDs, no presented request shares a cache line with an unresponded opposite-direction entry, returning DMA responses route to their owning engine with preserved kind, tag, and error, `i_stop` suppresses further port traffic and engine readiness after one cycle, per-engine outstanding counts obey `SIDE_CAP` without spurious responses, `HOLD_LIMIT` blocks the opposite engine's readiness on sustained same-line conflicts, `STARVATION_LIMIT` bounds TX priority deferral behind RX, and `o_idle` requires all entries and accepted requests drained. Only the formal build permits this scaled pair of limits below the usual minimum of 8 for `HOLD_LIMIT`. The DUT checks retry entry after two bypass grants, selection through the last suppressed handoff and the first growth step from one to two suppressed handoffs. A cover reaches a grant after a suppressed handoff. For the scaled hold witness, TX must have unused credit just before an in-range TX request is blocked by the RX conflict with both stop signals clear. Two reset-free histories follow RX requests by kind and tag. A successful RX return delays a local refusal by one cycle. An in-range load accepted with raw stop is withdrawn on the next edge, returns a local error and then reaches idle. The `nic_dma_front` simulation exercises saturation at 64. Assumes an initial reset and downstream responses only for live DMA IDs. Blind spot and unexplored inputs: once both engines buffer an identical `addr`/`write`/`kind` and one fires on the DMA port, owner-routing, `HOLD_LIMIT`, and `STARVATION_LIMIT` checks switch off (`f_buf_ambig`) until `o_idle` or registered `i_stop`; table sizes and widths are scaled relative to `nic_top` (`8` entries, side cap `6`) and checked to depth `10`. The `nic_dma_front` cocotb suite checks identical buffered reads in both grant orders with distinct tags and one error response. |
| `nic_dma_equal` | `equal_bmc` and `equal_cover` use X3 geometry at depth 96 with 32-byte lines, eight entries, cap six, limits 8 and 64, and the 1 GiB aperture at 0x80000000. When both engines offer the same key, sample the arbiter grant against the buffered request, retain its ID owner and check write data and strobes. Covers include colliding status writes, separated equal-key descriptor grants with distinct tags, ordered replies with different errors and a later hold in either direction. After both descriptor replies the conflict must persist for 64 consecutive cycles without new offers or replies. The peer then offers a request with room below its cap, no pending error and an empty buffer. `equal_cover` selects arbitrary traffic for the first 24 frames or a directed descriptor pair followed by a same-line conflict on either side for the 64-cycle hold. The standalone BMC allows either return order. Safety over all 96 frames is open. The local `nic_dma_equal_free:equal_free_cover` search uses those same free inputs. |
| `x3_ecc_consumer` | Checks staged count, capture validity and UE re-arming with a real MMIO sink. A successful terminal response pulses poll when the consumer accepts it outside reset and cancellation. A failure can report an error without a poll. Consumer reset may hold a response indefinitely and cancellation can discard it. A symbolic AXI-Lite peer may apply writes before B. Covers split maintenance, held reports, cancellation before delivery and the count sentinel. |
| `soc_fabric_reset` | Checks all five pins of the production hardware DDR boundary with a stoppable clock, repeated reset and a shadow late sample. Checks sampled overlap and a one-ID cancellation model that discards the peer state on reset. The cached DMA simulation exercises the platform owners. |
| `soc_async_reset_imsic` | Bounded (`bmc`, depth 30) and reachability (`cover`, depth 30) check of a copy of the split-clock `imsic_sel_q` logic in `soc_top` using `free_undefined.ys`, `riscv_pkg::pma_device_quadrant` with the production `11'h240` (`0x4800_0000`) window check, and the production `async_fifo` (`DEPTH=8`, `READY_MARGIN=0`). The two FIFO clocks are tied together. Three assertions check select clearing, absence of a stale CPU write and write readiness under an independently extended reset. One cover uses that synthetic extension to exercise a local store while the write-side reset holds msi_ready low. Two others require the write reset to equal `rst_core || soc_axi_rst` and AXI reset to imply core reset throughout the trace. They reach release after a local access during core-only reset and a subsequent CPU store accepted outside reset in separate traces. |
| `x3_nic_gty_supervisor`, `vcu118_nic_gty_supervisor` | Separate proofs of the production supervisors against a common [pin scoreboard](nic_gty_supervisor_formal.sv). Checks retry thresholds, pulse widths, reset priority, loopback, fresh completion, clock stretch and receive permission. See [GTY supervisors](#gty-supervisors). |
| `nic_reset_split_equiv` | Unbounded equivalence of `nic_core_reset_ctrl` and `nic_mac_reset_ctrl` in the structural `nic_reset_ctrl` against a monolithic controller, including the next-cycle reset prediction. Direct instances also check stop, busy, four reset clocks after DMA idle and one restart pulse. The MAC instance accepts additional arbitrary restarts. A two-sample reply history checks request, generation, ready and FIFO reset in both domains. Only initial reset is assumed. The 42 assertions use depth 8 for induction. Twelve covers at depth 24 include simultaneous resets, both domains ready, single-domain clock loss, a retrigger during drain with and without MAC replies, a queued reset, and restart with a stale reply through clock loss and recovery in each domain. |
| `nic_tx_beat_merge` | An independent byte queue proves the TX stream and end markers across arbitrary descriptor segments, FIFO stalls, frame boundaries and flushes. Only initial reset and legal valid beat lengths are assumed (1–8 bytes, eight on a non-final segment beat). Padding, segment boundaries, stalls and subsequent resets are free. Eighteen assertions use depth 4 for induction. Six covers at depth 8 reach poisoned padding, exact fill, a seven-byte tail, a stalled tail followed by a new frame, flush of held bytes before a one-byte frame and flush of a stalled tail. |
| `nic_axis_boundary` | Unbounded verification (`prove`, depth 4; `cover`, depth 8) of `nic_pkg::beat_code_to_tkeep` and `nic_pkg::tkeep_to_beat_code` across all 16 beat codes in both directions, contiguous 1..8-byte `TKEEP` encoding, non-collision of valid frame beats with `TxAbortCode`, and equivalence of two first-beat tracking models driven by the encoded and decoded TX streams under arbitrary backpressure and resets. See `nic_diag` for the MAC handshakes. Assumes reset on cycle 0 |
| `nic_rx_progress` | Independent clocks with the production reset, mailbox and PAUSE logic. Checks cancellation priority, arm and grant, enable gating, disabled timer and stalled output. The depth-1060 cover parks RX and core with pins high through TX expiry, returns the trip to core and delivers a fresh frame after configuration replay. |
| `eth10g_stop_fault` | Checks the production clock probe, startup and reconciliation with independent clocks, including a 135-edge stop bound, fresh low and high RX observations, fault priority, single-bit changes of the registered RX faults and an enabled idle. The depth-880 cover trains the link, stops RX, allows one stray edge and recovers. Both targets run `prove` and `cover`, with 360 seconds for this `prove` task and 180 seconds for each of the other three. |
| `nic_diag` | Unbounded verification (`prove`, depth 8; `cover`, depth 360) of the `nic_mac_cdc` diagnostic counter slots and their CSR offsets in 10G and GMII modes. Checks the event, clock, reset and rebase pins of each enabled counter, including descriptor-starved overflow. In both modes the proof also tracks the first beat of each packet at the TX data and checksum FIFO inputs. It checks both resets and the MAC ready signal. Outside reset the data FIFO must accept each transfer and the checksum FIFO must accept exactly the first transfer, including after an abort. Checks zeroed 10G diagnostic slots and compares the GMII PHY acknowledgement and five reads with a toggle-and-payload reference after four core reset edges. The `prove` task uses free clocks and assumes reset for the first four core edges. The `nic_mac_cdc` and `nic_top_unrelated_clocks` benches also exercise unrelated clock phases. After restart, the `cover` task runs both MAC clocks in phase with the core clock and supplies a complete PAUSE frame after reset release. It reaches a nonzero sample at a disabled PHY slot, an enabled read after two polls, live overflow totals including descriptor starvation, a PAUSE event and a separate authorized TX delivery in both modes |
| `nic_tx_hold` | Unbounded proof that the TX engine and segmenter hold FIFO VALID and all 84 payload bits through acceptance after a stall. Only core reset or loss of TX-domain readiness cancels the hold. The engine uses 32-bit addresses, 32-byte lines and 4-bit DMA tags. The proof assumes reset on cycle 0 and leaves all inputs free afterwards. The covers use a four-entry descriptor ring and tagged DMA replies, with free packet bytes and backpressure. They reach held first, middle and segmented final beats during descriptor rejection, held data and abort beats during the reset drain, and cancellation by each reset source |
| `aplic` | The APLIC's `topi` selects a pending, enabled candidate of its domain and hart below the threshold when set, and no candidate has a smaller priority number or the same one and a lower identity. Pending bits follow each source mode's rules, including the cycle of a mode change, with a set winning over a clear; `sourcecfg`, `target`, `domaincfg` and the IDC registers follow their write rules; delegation starts the child's configuration at zero; a write to the supervisor domain changes nothing the root holds; reset leaves the documented state; the interrupt pins follow the prior IE, `idelivery`, `iforce` and candidates. The cover tasks require a line asserted solely by `iforce` and a zero claim that clears a forced interrupt while delivery stays enabled. Every word of the window reads as the register map specifies. Reset is held in the first cycle; inputs are arbitrary afterwards. `bmc`, `prove` and `cover` use three sources, two harts and two priority bits, `prove_one_hart` one of each, `prove_wide` 33 sources, and `prove_three_harts` three harts with 8-bit priorities. MSI tasks check source eligibility, snapshot addresses and data, stable offers, selection retirement, pending conservation, cyclic arbitration, address WARL and locking, and generator writes and completion. `msi_bmc` (depth 12), `msi_prove` and `msi_cover` use three sources and two harts with 56-bit addresses; `msi_prove_32` uses three harts with 32-bit addresses; `msi_prove_locked` uses one source and one hart with locked reset addresses; `msi_prove_wide` uses 33 sources; and `msi_prove_four_harts` uses four harts with 56-bit addresses. Each MSI prove task uses depth 5 induction |

#### GTY supervisors

Run `./scripts/frost.py formal --target x3_nic_gty_supervisor` or
`./scripts/frost.py formal --target vcu118_nic_gty_supervisor`. Each has an
unbounded ABC PDR `prove` task (depth option 8) and a depth-64 `cover` task,
with a 120-second limit per task.

Both use four free-running edges per modeled millisecond, two-edge pulses,
a one-millisecond retry interval and a two-millisecond timeout. The third
consecutive retry resets the RX datapath. The scoreboard predicts the pin
values from sampled inputs and outstanding reset deadlines. The predictor uses only
pins. A separate assertion observes the registered RUN decision. All inputs are free. The production synchronizers use
their formal initial values. Both clocks tick together in this proof.
The [board fixtures](../tests/README.md#board-phy-interfaces) exercise the
default parameters with independent TX and recovered RX clocks.

Fourteen assertions check the three reset pins, applied loopback, both clock
permissions, status and signal suppression. Signal OK must follow receive
completion and permission with the delays of the inhibit synchronizers: it
falls on the third RX edge after a loss and rises on the fifth after a
return. RX clock-OK must be low whenever RX reset done is low, and stay low
until the captured loss is released and the whole stretch has run. Eighteen
witnesses include two PCS
pulses followed by a datapath pulse and another PCS attempt, PHY reset
preempting the last settle edge, and PLL loss competing with a due datapath
retry in RUN. In a stalled RX wait, PLL loss or timeout escalates to full
reset. The scoreboard also requires escalation on a collateral loss
during drain, settle or an active RX-only pulse. An active pulse finishes
first. Full completion requires synchronized PLL lock and ordered
TX and RX done observations. Unexpected loss preempts either narrower
completion, and a healthy completion wins on the timeout edge. A block
lock sample on either retry boundary cancels that retry. A loopback change queued in a stalled full reset produces one RX
restart on completion without permission in between. A timeout instead
lets the next full reset apply the pending mode.

### Sector proof scope

`vec_sector.sby` composes `vec_head_mmu` directly with `vec_vmu` at VLEN 128.
The base is `0x400ff0`, translated to cached DDR pages `0x83000` and `0x83100`
with PBMT zero. The FF mode uses 32 bytes and an m2 destination group; the
stride-two mode uses four 32-bit words at byte stride eight and m1.
Restart is symbolic zero or one. Masks are symbolic except elements 0, 1, 2
and 16, which are active. Walker and line-client service may stall arbitrarily;
page faults and response errors are independent. Pointer masking, interrupts
and TLB invalidation are disabled. Permission-before-publication is checked
for these cached translations, including a denied second page.

The cancellation expression is exactly
`abort && !cancelled && !cdb_seen && (pending || walk_pending)`.
It covers an outstanding accepted line-client request or walker request before
completion. It does not cover sector preparation (address, mask and allocation
stages), a queued request awaiting acceptance, writeback, descriptor handoff or the interval
between sectors. The 17 control and byte-enable assertions are unbounded
`abc pdr` proofs; their depth option is 80, which does not bound those proofs.
The BMC checks `p_write_value` over the same 90 frames as the five covers
per mode. The cover tasks use a directed subset of the safety inputs.
`VEC_SECTOR_COVER` requires immediate service, no abort, zero restart,
watched byte zero, all active elements and at most one fault source.
These goals exercise successful release and first and later page and
sector faults. They do not witness cancellation or a nonzero restart.

Every write must lie within the exact one- or two-register destination group.
A symbolic watched byte ranges over that whole group, independently of the
write-bound and mask checks. Completion, fault restart, FF trimming and a
single VMT release after successful retirement are checked. `p_oldest_fault`
checks the exception indication and `p_fault_restart` checks the element index;
this composition does not check the exact exception cause or `xtval`.

The supporting proofs are acyclic: two tasks prove all 57
configuration, address, request-ownership and data invariants together by
unbounded induction, with none assumed. The admitted-head invariant checks
that the registered scalar read address holds the base through wait and
decode, then selects the stride register during both stride-read states.
Two more tasks prove ten mask and write-conservation invariants assuming
only that certified set. The control
proof assumes 64 certified facts, omitting the three data facts; the value
BMC assumes only the independently proved output-value invariant. No original
safety assertion is assumed. The guard in `test_vec_sector_lemma_models_match`
requires the exact 17-plus-one union and identical harness, source files,
parameters and reads in every supporting proof and consumer. It compares
each cover with those models and pins the three cover-only assumptions,
the property selections and the 90-frame bound.

The memory unit receives independent reference descriptors. Assertions compare
all 12 substituted fields with the head's published descriptor at every handoff.
For these isolated loads its ready output is independent of the payload, so
agreement through every earlier handoff preserves the composition up to the
first possible violation. A separate assertion prevents overwriting a pending
request. The observational ports and headers are enabled only under
`VEC_SECTOR_PROOF`; the normal RTL projection is unchanged.

| Paths outside the fixed scenario | Directed coverage |
| --- | --- |
| Odd-word stride-eight gather (`odd_word_q == 1`); a sector writing more than one register | [`test_checked_sector_loads`](../verif/cocotb_tests/vector/test_vec_vmu.py) varies offsets, element positions and masks; [`test_cached_sector_runs`](../verif/cocotb_tests/vector/test_vec_head_mmu.py) checks both word parities at every VLEN. In this proof each sector writes only one register, even when the whole destination group is m2 |
| Uncached, device, PBMT NC/IO rejection of widening | [`test_sector_candidates_stay_exact_on_uncached`](../verif/cocotb_tests/vector/test_vec_head_mmu.py) checks exact access addresses and widths. `p_no_uncached_widening` sees only cached DDR in this proof |
| Exact page/access exception cause and `xtval` | [`test_cached_element_errors`, `test_cached_sector_runs`, `test_walk_fault_cause_and_latency`, `test_uncached_faults_svpbmt_and_irq`](../verif/cocotb_tests/vector/test_vec_head_mmu.py) and [`pm_unaligned_fault_bmc`](vec_head_mmu_pm.sby) for masked pointers and Sv39 page refusals |
| Masked element zero or page-boundary element; all restart indices | [`test_cached_sector_runs`](../verif/cocotb_tests/vector/test_vec_head_mmu.py) exhausts eight-element masks and every byte-group restart index |
| Queued, preparation, in-flight and writeback cancellation | [`test_checked_sector_loads`](../verif/cocotb_tests/vector/test_vec_vmu.py) and [`test_checked_sector_cancellation`](../verif/cocotb_tests/vector/test_vec_unit_memorder.py) |
| `vec_unit`'s registered descriptor queue and post-cancellation retired span | [`test_checked_sector_handoff`, `test_checked_sector_cancellation`, `test_retired_span_after_sector_cancel`](../verif/cocotb_tests/vector/test_vec_unit_memorder.py) |
| Pointer masking, interrupts between elements, TLB invalidation | [`test_strided_runs`, `test_run_interrupt_boundaries`, `test_reuse_invalidation_races`, `test_unit_stride_pm_span_and_straddle`, `test_ff_trim_with_pointer_masking`, `test_uncached_fallback_with_pointer_masking`, `test_pm_tagged_irq_resume`](../verif/cocotb_tests/vector/test_vec_head_mmu.py) cover tagged pointers under both PMLENs. [`vec_head_mmu_pm`](vec_head_mmu_pm.sby) checks aligned addresses to 20 frames and exact Sv39 page faults and trims to 34 frames |

A planted response-classification bug in
[`test_vec_sector_mutations.py`](../tests/test_vec_sector_mutations.py) must
fail `p_memory_capture` with a trace. It checks the 57 supporting invariants
without assuming any of them, using an 80-frame bounded search on the staged
proof. This guards certification of the facts the control proof consumes;
it does not expand the fixed scenario above.

### Uncached vector request ownership

`vec_head_uncached_hold` proves that every uncached vector request has bus
ownership after the first reset. The initial reset is the sole assumption.
Five assertions check the pre-launch and settle states, the saved preparation
state, the request register and the request output. The covers reach a request
from reset at VLEN 128 with stride spans disabled and VLEN 256 with them enabled.
Run all four local tasks with
`./scripts/frost.py formal --target vec_head_uncached_hold`.

### Stride-8 loads as spans

`vec_head_stride_span` checks `vec_head_mmu` at VLEN 128 with `STRIDE_SPAN = 1`,
the setting of [`FROST_VEC_STRIDE_SPAN`](../hw/rtl/cpu_and_mem/cpu/vector/README.md#stride-8-word-loads-as-spans).
All seven tasks run in CI and with
`./scripts/frost.py formal --target vec_head_stride_span`.

| Task | Depth | Scope |
| --- | --- | --- |
| `span_bare_bmc`, `span_sv39_bmc` | 26 | One `vlse32.v` at LMUL 8 whose base, stride and `vl` meet the conditions for a span. It retires as one descriptor with the base address, every element and the exact sectors of its range, or reports a page fault at element 0 and loads nothing. |
| `element_run_bmc` | 26 | The same load with any other base, stride or `vl`. Its descriptors name each element once and in order, and it publishes no valid range: an empty load publishes two invalid segments and no descriptor. |
| `cover` | 40 | The longest span, a span at the end of a page, a translated one and a faulting one, preparation and admission before older vector work finishes, three kinds of element run and a load of no elements. |
| `prepare_bmc`, `prepare_cover` | 40, 55 | The checks of `vec_head_prepare` with a stride-8 load at the head. They include flushes, TLB invalidations, late walk responses and an uncached page. The translation mode stays fixed. |
| `decode_prove` | 5 | The induction of `vec_head_admission` on decoded and captured addresses, for any instruction. |

The first four tasks share one harness with 18 assertions and ten covers.
Successful spans publish the range exactly once before completion. A faulting
span reports a valid `vstart` of zero and leaves the range unpublished. An
untranslated base lies in 16 MiB of cached memory and a translated one in the
low Sv39 half. The walker, the CDB, the store queue, older vector work, the
memory unit and retirement answer after any number of cycles. A bounded task
says nothing about later cycles. The harness has no flush, interrupt, pointer
masking, uncached page or nonzero `vstart`, and its memory unit only finishes
commands. `test_stride_span`, `test_stride_spans`, `vec_unit_memorder_v*` and
`vec_stride_test_v*` check loaded data and most of those cases in simulation.

### Vector proof configurations

The memory harnesses set the DUT parameters explicitly or through their
top-level parameters. Standalone `vec_vmu` and `vec_head_mmu` instances
default to zero for their memory switches. The production `vec_unit` passes
the values from `vec_pkg`. CI uses the production values for standalone
safety checks, including the head reuse tasks. The table-only
`vec_page_reuse` top has no span parameter. The short ordered issue proof
and the `vec_head_admission:decode_prove` induction check the disabled
settings. The corresponding enabled inductions are
`vec_issue_admission:early_prove` and `vec_head_stride_span:decode_prove`.
With spans disabled, `zvvm_off_equiv` checks VLEN 128 and 256 in CI and
VLEN 512 through its CLI tasks. `zvvm_tile_equiv` checks VLEN 256 in CI
and VLEN 512 through its CLI task. Separate stride tasks enable spans.

### Vector memory allowance audit

Every CI task whose source list reads `vec_head_mmu.sv`, `vec_vmu.sv` or
`vec_unit.sv` is recorded in `vec_memory_measurements.json`. The fast guard
requires its allowance to be at least 2.2 times its recorded duration and
agrees with the runner's backstop. The audit separately pins the eight local
BF16 retirement and port tasks and checks their backstops. The connected
port and allocation proofs are in the CI measurements. The
local tasks of `vec_fp_roll_unit`, `vec_fp_roll_csr`, `vec_pair_walk` and
the two BF16 pair orderings also read these files. The local tile covers,
the local VLEN 512 tile decode and walk proofs, and the head comparisons
selected by name have separate checks. The VLEN 512 tile decode with
stride spans runs in CI. The ordered context comparisons and
`vec_unit_prepare:arith_bmc` have separate local limits.
CI runs all 18 frames of `vec_vmu_ctx:early_bmc`, `ctx_fast_bmc`
and `err_fast_bmc` with ABC's `dc2` followed by `bmc3 -c`. The two
forwarding witnesses for the free-grant and error cases use the same
completion checks as their safety companions.
The shipped-switch records use user plus system CPU seconds from
individual runner invocations. Memory includes concurrent cases. For a
shared container whose peak counter still reflects a larger previous
run, the current cases record the largest sample taken at 50 ms
intervals during each run. Measurements for unchanged configurations
retain historical observations alongside fresh successful runs. The
elapsed-time floors from interrupted attempts do not establish a verdict.
A record restarts when its proof's encoding changes: `store_walk_bmc` and
`store_walk_inputs_prove` record the bound BMC and its input certificate,
and the unbound BMC's durations stay in the budget record's history.
Both the vector memory allowance audit and the CI measurements include all
eight admission checks. CI's per-case records and memory-aware shard planner also cover the
checked-sector tasks and their response-class mutation. All cases remain
selected exactly once.

## Memory and packet reachability diagnostics

Use an explicit target, for example
`./scripts/frost.py formal --target store_wbuf_responses --task cover`.
The CLI lists these jobs separately. They share the normal script, define,
model and solver checks. They are local because some deliberately ask for
a trace excluded by an interface premise, others can violate a conditional
deadline, and the larger unconstrained searches have no CI budget.
A failed cover gives a bound on reachability only if the solver completed
the search. A positive cover alone does not prove a safety property.

The two L1D CPU-boundary and cut-wait diagnostics use a 64-byte, one-way
cache with the zero and full-line interfaces disabled. Before selecting
covers, they check the flattened assertion inventories (200 boundary and
202 cut-wait assertions) and their named contract checks. The boundary
check pins both store exclusivity and single ownership of an atomic
operation. Counts alone cannot detect a replacement of an unnamed assertion.

| Target | Scope and reason to run it |
| --- | --- |
| `coherence_l1d_arbitration` | Four-step induction for grant, release and acknowledgement readiness with no channel assumptions. Combine with bounded 160-frame `coherence_l1d_progress:progress_bmc` for burst progress. The bounded depth-160 local cover (`skip 158`) keeps the opportunity counters and searches for two distinct pending replies, the first at the age limit, on each of G, U and WA through cycles 156 and 158; pair reachability remains open (hit 10 GiB OOM before frame 159). |
| `store_wbuf_responses` | Preserve the scalar next-cycle acknowledgement. Permit an unbounded wait for zero allocation or a serial pass reply, including a pass error. Launch a pass only after idle and empty. Allow two symbolic 128-byte windows. Check response routing, zero retention and byte ordering. The 31 assertions and 16 covers share the same response model and 14 frames from reset. |
| `tomasulo_memory_boundary` | The concrete wrapper with the coherent memory settings, a 512-entry deferred L0, real SQ and buffer, and the LQ's registered indices. The cut line holds through the cut. The LQ supplies both fill terms without the standalone cache assumption. Replies need outstanding owners, including dropped slots. Zero and pass replies can wait. Translation and CSR flush are free. A successful non-PMA walk response must place the entire 4 KiB, 2 MiB or 1 GiB leaf outside cached DDR. The PTW uses an uncached alias or faults on overlap. Allocation keeps the ROB's one-serializing-class contract, as the dedicated commit-bus target does through the ROB's own assumptions. Commit-time recovery arrives the cycle after a mispredicted branch retires, with the partial flush, as the controller raises it. The BMC keeps all wrapper, buffer and cache assertions, omits the per-frame assumption query and checks frames 0-4. At depth 11 the integrated BMC checks 18 buffer, cache-boundary and index assertions over frames 0-10, including the single-completion check at frame 9. [First legal buffered FENCE](#first-legal-buffered-fence) establishes step 12 as the earliest legal retirement of a watched plain FENCE under the buffer cover's input ties. Four cover tasks separate forwarding and delayed zero, fence drain, L0, and recovery. They drop the assertions and keep the cones of the goals and assumptions. |
| `coherence_l1d_boundary` | Single-endpoint CPU-side triggers, with the original protocol assumptions. The accepted SC plus simultaneous ordinary store is a negative control, also isolated in `cover_sc_pressure`. LocalCheck, ID reuse, delayed local SC write and checked probe are separate goals. This checks the consumer's scope only. |
| `coherence_l1d_cut_wait` | A single invalidating probe and a competing read, with both cut latencies free. Check owner and payload retention and keep the original bounded probe-age assertion. Cover release after exceeding both partner deadlines. |
| `coherence_l1d_filter_overlap` | Local joint jobs check real initialization, owner and tag shadows, page-filter decisions, write retirement, successor selection, stop and reset across production L1D geometries. For the active and observation modes, the base case and induction each check four slot assertions. The first index is free. The others check the written, prior and queried slots. Induction uses the conclusion indices throughout its window. The slot to owner and ticket to holder maps bound the population of each unsaturated bucket by its count. Each of the 24 configurations checks safety by two-step induction from reset, including the 1,024-set tag walk, under the original legal traffic assumptions. For eight misses, 64-byte home lines and serial writes, the observer proof runs an extra `opt -keepdc` after mapping the read slots. The `cover` tasks search for witnesses from reset through 16,384 steps and can reach their time limit during the walk. |
| `coherence_l1d_page_filter` | The L1D probe page filter. On a four-set, two-way filter with four buckets of two-bit counts, k-induction proves that a clear query has no valid tag and no live entry in its bucket, that no decrement underflows, that the block RAM read with forwarding returns the replaced way's entry and that saturation clears only when the filter is empty; a cover reaches a clear query with valid tags, saturation and its clearing. On the two-set, one-way L1D with its own environment assumptions, a depth-30 BMC, which has a 3,600 s budget, checks that filter answers come only from snapshots and ProbeReads with reason Replace, reply on the next cycle with ProbeAck and Invalid while the array sees no request, and leave ProbeInvalidate's cut intact; that after a reply accepted while local work is ready, local work gets an Idle selection P does not hold, or is already in the controller, before another such reply, including a filter reply that R accepts late while the next probe waits; and that a stopped controller gives no turn. Covers reach an accepted filter answer and a late one with a probe waiting. `tests/test_coherence_l1d_page_filter_mutations.py` removes the pending-write, saturation and decrement guards, admits ProbeInvalidate or any ProbeRead, lets the filter's Lookup cycle request the array, drops the turn after a late filter reply and lets a stopped controller give a turn, and requires each to fail. |
| `coherence_sc_wa_overlap` | The public `bmc` task uses two-step induction with no assumptions. It proves that only a store can reuse a way and bypass the lookup, so a read cannot take that path while an SC waits. It excludes engine decisions on fill tokens 2–3 and put tokens 4–7 and tracks each SC through the probe, acknowledgement, engine result and buffered grant to endpoint zero. The `cover` task reads the same model behind `coherence_sc_wa_overlap_cover`, because a search with every input free does not finish within the time limit. The wrapper drives only the model's input ports. It scripts five stores, the SC and two DMA reads, and leaves the put slot and a delay of 4 to 11 cycles to the solver. The delay sets how long after the SC is accepted the first read may enter DMA's C phase; the C and U handshakes can follow later. That script is the prefix that produces the witnesses. The SC request stays raised after it. The search runs to depth 272. Each slot must witness both an ordinary and an absorbed acknowledgement followed by GrantM on the same SC attempt. Both paths require a waiting SC with same-sector ownership while DMA is active and a DMA or memory link stalls. Ordinary writes also require a blocked home put decision. |
| `rs_payload_first_use` | Keep both sets of assumptions, common zero start, FMA abstraction, concrete integer arithmetic and 176 comparisons. At depth five check both CDB lanes, the first commit, FP and memory issue and a divergent idle memory payload followed by valid issue. At six check the second commit. On the same twins, `lr_sc_cover` reaches a reservation at step 7 and a cached SC request at step 8. Neither enable is reachable in the first six frames. |

### Publication after a fence

In `coherent_hart_cache_publication`, the finite driver gates the one-shot
requests with `!rst`. The local `cover` reaches every PTE RSW value with
both successful and faulting walks through frame 239. The local
`bmc_free_channels` gives all clients and channel permits independent
choices through frame 19. That bound precedes the fence after 97 stores.

The `dma_bmc` and `dma_cover` tasks use the same production caches with
one doubleword store and a byte correction. The first DMA requester
offers a read of that sector as soon as the fence completes. The second
requester, instruction fetch and page walks are idle. Lookup, data, update,
grant, completion, release and instruction maintenance can each stall on
any cycle. The safety task checks the reply ID, status, every byte
of the sector and the absence of duplicate replies for 56 frames. The
witness requires a successful reply with observed grant, completion and
release stalls. Neither task requires eventual service.

### First legal buffered FENCE

In `tomasulo_memory_boundary`, the earliest legal hit of `c_wbuf_fence` is
**solver step 12**. The observer records a first-slot FENCE accepted with
a nonempty write buffer. A flush clears the watch. The matching tag must
retire in lane one as a FENCE with the buffer empty. The clocked cover
reports that sample one step later.

Two opt-in tasks establish the minimum. Both start at reset and use the
buffer cover's ties on translation, recovery, interrupts and external FU
completions.

- `bmc_fence_prefix` rules out any first-lane retirement of the watched
  tag in frames 0-11. Both ROB allocation lanes stay open. A store, FP
  store or SC cannot also be a branch, jump or serializing instruction.
  A branch update must name a branch issuing from the integer station.
  These are necessary conditions for legal traffic. The proof allows
  other packet mismatches and does not prescribe the instruction sequence.
  The old step-10 trace combined an FP store with JAL, which marks an
  entry done at allocation.
- `cover_wbuf_fence` reaches step 12 with matching ROB and memory station
  packets for `CBO.ZERO (x1)` and `FENCE rw,rw`. The solver chooses the
  dispatch and reply cycles. In one trace the buffer absorbs the zero at
  cycle 7, the wrapper accepts the fence at count 1 during the drain at
  cycle 9, the reply arrives at 10 and tag 1 retires at count 0 at 11.

Neither task adds assumptions to `bmc_integrated`, which remains at depth 11
(frames 0-10). At depth 13 the unconstrained wrapper environment passes all 18
assertions through frame 11, then fails `p_wbuf_one_completion` at frame 12
when an unconstrained `i_flush_all` asserts during a committed uncached
pass-through store launch, resetting the store queue's in-flight count while
the router reply remains live. Because `cover_recovery:c_recovery_store`
exercises `i_flush_all` during a write-buffer drain, `tomasulo_memory_boundary`
retains the unconstrained flush input at depth 11 rather than adding a
full-flush drain assumption here. Replaying the 13-cycle `cover_wbuf_fence`
input sequence on the unconstrained `bmc_integrated` model satisfies all 71
assumptions and 18 assertions and activates `p_wbuf_fence_empty` at step 12.
This minimum concerns instruction classes at the wrapper boundary. It does not
measure full CPU execution latency.

The separate [buffered fence diagnostics](diagnostics/README.md#buffered-fence-retirement)
watch either allocation slot and prove `p_wbuf_fence_empty` over frames 0-13
(depth 14), including survival across partial flushes. `w3_fence_min_frame:cover`
reaches `c_fire` at step 10, sampling cycle 9. That model leaves unrelated
results free and asks only for a matching retirement.

### Local CPU diagnostics

These [CPU and wrapper checks](diagnostics/README.md#recovery-and-fetch)
run locally. The fence observer tracks either allocation lane across
a younger partial cut. The branch check follows the link and predicted
target through the side RAM. The recovery parent drives the controller
from its CPU producers and checks the hypotheses of the controller proof.

The tasks use one Yosys thread per process. Their full search limits are
2,100 seconds each. A timeout in model preparation gives no safety
result. A partial bounded run establishes only the completed frames.
A cover establishes only that its witness can occur.

| Local task | Frames | Goals |
| --- | ---: | ---: |
| `w3_fence:bmc` | 14 | 5 assertions |
| `w3_fence:cover` | 14 | 9 covers |
| `w3_branch_ram:bmc` | 8 | 6 assertions |
| `w3_branch_ram:cover` | 8 | 7 covers |
| `w3_flush_parent:bmc` | 12 | 13 assertions |
| `w3_flush_parent:cover` | 12 | 3 covers |

## Property Style

- Assert properties that can fail: input/output relations, ordering, and
  temporal behavior.
- Guard `$past()` with a past-valid bit and the relevant reset conditions.
- An assumption must describe something the real environment guarantees.
  Record it with the target's entry in this README.
- Assume an initial reset only when the property needs it; otherwise prove
  it from arbitrary state.
- Keep block properties under `ifdef FORMAL` in their module. Harnesses that
  span modules live here beside their `.sby` files and are never synthesized.
- Keep `$isunknown` out of what a proof compiles. Yosys turns
  `$isunknown(e)` into comparisons with x and z constants, which the solver
  reads as defined values, so `!$isunknown(e)` holds only when every bit of
  `e` is 1, and a check guarded by it is skipped in almost every state. A
  simulation check that waits for known operands puts that guard term under
  `ifndef FORMAL`; proofs have no unknown bits and check it unguarded.

## Adding a New Formal Target

1. Add `ifdef FORMAL` assertions to the RTL module, or create a formal-only
   integration harness when the property spans production modules.
2. Create an `.sby` file in `formal/` (see `trap_unit.sby` for a block-local
   target or `if_prediction_walk_past.sby` for an integration proof). Enable
   each source's `ifdef FORMAL` properties using `read -formal -sv` with the
   built-in frontend or `-DFORMAL` with `read_slang`. Enable any additional
   harness-specific guards. List every file the task reads in `[files]`, one
   path per line. SymbiYosys copies them into the task's source directory, and CI's
   reuse key holds these files, so a file the task reads without listing it
   is not in the key. Includes, `$readmemh` names and script reads name
   listed files without a directory. Fast Python tests check active quoted
   HDL includes recursively for every configuration under `formal/`. The
   store completion cofactor runner generates its cone header from the
   listed wrapper source. Also list and read each design module that a build
   switch can turn on, even if the default settings leave it out. For
   example, `fp_engine.sv` and `vec_fp_lane.sv` need `bf16_convert.sv`.
   `tests/test_sby_modules.py` checks this for each design that a script under
   `formal/` builds, with the headers that its files include. To leave out
   such a module on purpose, read a stand-in with the same name, set the
   switches in the read that holds their package so that the block is off, or
   remove its instances with `delete t:<module>` before the design is checked.
   `read` does not elaborate a module, so run `hierarchy` before that
   `delete`. `--blackboxed-module` is no substitute: `read_slang` needs the
   module that it blackboxes. SymbiYosys gives a register without an
   initial value a free starting value, and makes undefined constants and
   undriven nets free inputs, only after the whole script. Every command line
   of every task's `[script]`, every inline `[file <name>.ys]` script, and
   every included `.ys` file must parse completely (command, every option, and
   every argument) into one of the forms in `SCRIPT_FORMS` in
   `tests/sby_config.py`. Semicolons, labels, wrappers (`tee`, `trace`,
   `debug`), shell or interpreter escapes, and any unlisted command, option or
   argument shape are refused. Each form in `SCRIPT_FORMS` is classified with
   the reason from Yosys's source into `DONT_CARE_SAFE` or
   `DONT_CARE_REJECTED` in `tests/test_run_formal.py`. Among the safe forms
   are `opt` and `opt_expr` with `-keepdc`, argument-free
   `memory_collect`, `memory_map -keepdc`,
   `setundef -anyseq`, the default `techmap`, `prep -top`,
   `setenv YOSYS_MAX_THREADS 1` (the runner already sets this before
   launching SymbiYosys), and the listed
   commands that read sources, scope, select, edit properties or manage
   designs. Plain `opt`, `opt` with `-fast`, `-full` or `-purge`,
   `opt -keepdc -mux_bool -fine`,
   plain `memory_map`, `setundef -zero` (including the form that fixes
   undriven nets), `abc`, `peepopt`,
   `sim -clock ... -n 1 -w`, `chtype`, `techmap -max_iter 1 -map %<name>`,
   `sat`, `autoname t:$anyseq`, `autoname n:$*coherence_read_flags.sv*`,
   `equiv_simple` and `equiv_struct -icells` are in
   `DONT_CARE_REJECTED` and run only where pinned in `DONT_CARE_OPEN`.
   The pin check compares each task's rejected commands in execution order.
   Adding, removing or editing safe commands leaves the pins intact when
   the rejected list stays the same, as does moving a pinned command past
   safe commands. Without `-keepdc`,
   Yosys treats the unknown starting value of such a register as a
   don't-care: it may fix the register to the constant it loads, turn one
   that never loads into a constant x that each reader resolves separately,
   or fuse two that share an input, and `memory_map` turns the words of a
   memory that is never written into constant x. The proof then checks a
   model that can miss behaviors of the hardware or combine values that the
   hardware cannot produce. Apart from the edits a script names itself,
   such as `connect` and `delete`, the safe forms keep the unknown
   starting value of registers and memories and never merge two free
   inputs. No list of forms keeps undefined constants. Passes that the
   safe forms run fuse or fix them before SymbiYosys makes them free:

   - `opt_muxtree`, in `opt` without `-fast` and in `prep`, reads a
     constant-x multiplexer select as 0.
   - `opt_expr` reads constant-x bits at the same position of an `$eq` or
     `$ne` as equal (`$eqx` and `$nex` compare them exactly).
   - `opt_merge` makes one cell of identical cells whose inputs hold a
     constant x.
   - `opt_reduce`, in `opt` without `-fast` and in `prep`, merges equal
     output bits of a multiplexer that drives a memory write enable,
     constant x included, and repeated constant-x select bits of a `$bmux`
     or `$demux`.
   - `proc_rom`, in `proc` and `prep`, turns a case of constants into a
     ROM. After `memory_collect` (alone or in `prep`) or `memory_map -keepdc`, each
     x word, such as an x default, holds one value for the whole trace.
     Yosys's global-clock mode `memory_map -formal` implies `-keepdc`.
     FROST scripts accept only `memory_map -keepdc` and pinned plain
     `memory_map`.
   - `proc_dlatch` drops all-x cases, and replaces an all-x default with a
     defined case, in a latch's fan-in. When it decides in which cases a latch
     holds, it reads multiplexer inputs through connections, so an x that a
     wire carries to a multiplexer in the latch's feedback path counts too.
   - `proc_dff`, in `proc` and `prep`, keeps an undefined asynchronous reset
     value as a register parameter, which `setundef` does not reach, and
     `opt_merge` can then fuse two such registers.
   - The default `techmap`'s shift templates run `opt_muxtree` and
     `opt_expr -mux_undef` on the constant inputs of the cell they map.

   `opt_clean` is not among them: it drops the initial value of a wire that
   a constant x drives, which leaves the x free.

   So each task's script opens with these two lines, after the commands that
   read sources, set parameters and elaborate, and before any other that
   acts on the design, and lists `free_undefined.ys` in `[files]`:

   ```
   hierarchy -top <top>
   script free_undefined.ys
   ```

   `hierarchy` derives every module the top uses. `free_undefined.ys` starts
   with `select -clear` so it resets any selection or module scope to the
   whole design, then runs `proc` pass by pass, without `proc_rom`, and frees
   the undefined bits with `setundef -anyseq` in two steps: every multiplexer
   input and every connection before `proc_dlatch`, and everything else before
   `proc_dff`, so that an undefined asynchronous reset value becomes a free
   asynchronous load. An `opt_expr` on memory initializations alone writes
   their constants into the cells, which `setundef` needs, and `proc`'s own
   closing `opt_expr -keepdc` runs last, once nothing undefined is left, so
   that the commands after the opening see the netlist plain `proc` gives
   them, apart from case tables kept as multiplexers, the free values and
   the asynchronous loads. After the opening, no undefined constant of the
   sources is left in a cell port, a connection or a register, and none of
   the passes above finds one to act on. Commands that a script's open entry
   pins are the exception: a plain `memory_map`, for one, writes x for words
   that nothing writes, and a plain `opt` after it can read them before
   SymbiYosys frees them. What is left are memory parameters that no pass
   reads as values (the read-port reset and initial values of a port without
   a clock) or that are a memory's unknown contents, which
   `memory_map -keepdc` keeps free; the accepted forms of later passes write
   x only where nothing uses the value (`opt_dff` on the feedback path of a
   register it gives an enable, `wreduce` on bits nothing reads).

   If a script reads sources (`read`, `read_verilog`, `read_slang`), defines
   macros (`read -define`, `verilog_defines`), sets parameters (`chparam`,
   `hierarchy -chparam`), resets the design (`design -reset`) or copies a
   module (`design -copy-from`), it must run `hierarchy -top` and
   `script free_undefined.ys` on that design before any command acts on it,
   and the design handed to the solver at the end of `[script]` must be
   opened. `connect -set` accepts only signal expressions without `x`, `z` or
   `?` constant bits, later `hierarchy -top` and `prep -top` commands must
   keep the opened top, and `async2sync`, which writes x where an
   asynchronous set and clear are both active, must be followed immediately by
   `setundef -anyseq` on the whole design rather than another command or the
   end of `[script]`. No `select -module` or `cd <module>`, and no design that
   `design -load` brings back, may leave a narrower scope in place before
   `script free_undefined.ys`.

   Each task lists its explicit macro inputs in `tests/formal_define_inputs.json`.
   The input check resolves the task and its script includes, then compares
   macro names and replacement tokens in command order. Persistent definitions
   and read-local definitions are tied to their positions in the source reads
   and design scopes. Bare defines and defines with replacement tokens have
   distinct entries. The HDL sources supply any defaults. Because
   `tests/formal_define_inputs.json` records preprocessor macros rather than
   `-G` or `chparam` parameter overrides, parameter-only variants such as
   `coh_home_control_ultra_fast_d_bmc` (`-GULTRA=1`, `-GPREFETCH_RESERVE=0`,
   versus plain `coh_home_control_fast_d_bmc`) pin their `-G` parameters via
   fast tests in `tests/test_run_formal.py`.

   After an intentional change to a task's macro inputs, run the declaration
   update from the repository root.

   ```bash
   ./scripts/frost.py run python3 tests/test_run_formal.py --update-define-inputs pm_mode_select:bmc_ddr36
   ```

   Replace `pm_mode_select:bmc_ddr36` with the affected target and task.
   Review the declaration diff together with the proof script.

   Every registered task must elaborate its input sources and parameter
   overrides with `hierarchy -top` or the opening hierarchy of `prep -top`
   before a transformation can consume their values. A partition may remove
   properties or named modules and instances and import stashed modules
   before elaboration. The runner checks the compiled top and all instantiated
   modules at each boundary, including each form of an in-script comparison.
   It rejects a high-impedance
   constant bit in a connection, cell port or parameter, process, or wire
   initial/default value. It also rejects RTLIL tri-state buffers, which Slang
   can generate for a conditional z. Tasks using `read_slang` also treat the
   frontend warning about converting z into x as an error. The rule includes
   comparator operands. The native Verilog frontend lowers a variable
   `$isunknown` test into comparisons with x and z.
   Registered tasks require an empty `HIGH_IMPEDANCE_PENDING` tuple.
   An exemption identifies the exact source path in `[files]`, the full
   name of its enclosing check or block (for example, `top.guards.known`),
   the checked expression and the target/task pairs that elaborate it.
   The expression is the full sequence of SystemVerilog tokens with a space
   between tokens, including operators and operands. The source parser skips
   comments and layout. A property includes its clock and disable condition.
   A macro in the expression prevents a match because its expansion can change.
   Exactly one `$isunknown` call must match in the named scope. The runner
   checks the identity in the checkout, then resolves its current token span
   again in the staged HDL supplied to the compiler. The compiled check permits only the one-bit z on that call's `$eqx.B`
   operand and requires the operand to occur. In-script equivalence
   comparisons require the full check. The check uses the frontend's
   elaborated RTLIL.
   Inactive source branches, uninstantiated library models, and constants
   folded by the frontend before that boundary fall outside its view.

   The opening does not reach undefined values that a cell computes, such as
   a `$shiftx` read past its input, which the backends and the shift
   templates give a defined value. A memory initialized with x stops the next
   pass that reads it with "Non-constant data". A value free in every
   cycle can also satisfy a cover that no circuit reaches, such as the same
   inputs giving another output. In-script implementation comparisons open
   each form and the comparison design separately. The Primitive twins
   section describes how a task pairs corresponding free values. The
   fast Python tests check the opening of every registered script (both
   `UNDEFINED_OPENING_PENDING` and `UNDEFINED_OPENING_TWINS` are empty),
   including that the script runs this repository's `free_undefined.ys`
   itself: listed in `[files]` as that one name, never a changed copy,
   another path, a `[file]` section or the opening's commands written out.
   Before the opening a command runs only in a passive, scoping or source
   form from `SCRIPT_FORMS`. Every task of every script may write a file only
   with `write_json <file>` or `write_rtlil <file>` /
   `write_rtlil ../model/<file>` (`SCRIPT_FILE_WRITES`, derived from
   `SCRIPT_FORMS`), never overwriting a copied file, a `model/design*` file
   owned by SymbiYosys, or a path another command of the task names; the fast
   tests check every `SCRIPT_FORMS` entry against the installed Yosys's help
   so no non-writing form carries a file-writing option.
   The fast tests resolve every task with SymbiYosys and check its parsed
   commands and source files. They compare the single-grammar checkout reader
   (`read_source` in `tests/sby_config.py`, used by the reuse and frontend
   tools) with SymbiYosys on every checkout script, a fixed fixture corpus and
   a generated mutation corpus. Both readers must accept the supported fixtures
   and agree on their task names and contents. The checkout reader must reject
   every fixture and mutation that SymbiYosys rejects. It can also reject
   examples outside the checkout dialect.
   Configuration files, `.ys` scripts and `[files]` sources are read as
   raw bytes and may contain only printable ASCII (`0x20..0x7E`), horizontal tab
   (`0x09`) and line feed (`0x0A`), with lines split on LF only; carriage
   return (`0x0D`), NUL, other control bytes and non-ASCII bytes are refused.
   Section headers occupy a full line starting in column one. When present,
   `[tasks]` precedes other sections and names at least one task. Comments
   before or inside `[tasks]` start in column one, and task names and group
   tags use ASCII letters, digits and underscores. Once `[tasks]` names a task,
   no other line, comments included, may begin in column one with a word that
   ends in a colon and is not a tag. A tag can select a line or a `--`-closed block
   inside `[options]`, `[engines]` or `[script]`; section headers, `[tasks]`
   lines, `[files]` entries and `[file <name>.ys]` bodies take none.
   `[options]` keys and values (`OPTION_SPECS`) and `[engines]` entries
   (`ENGINE_FORMS` and `JOINT_SLOT_ENGINES`) are closed lists in
   `tests/sby_config.py`. The `mode` must be
   `bmc`, `prove` or `cover` matching the registered task's mode, `skip` is
   allowed only for pinned cover tasks, and `[files]` accepts
   only `.sv`, `.v`, `.svh`, `.vh`, pinned `.ys` files and the two exact
   joint slot assertion files, `joint_slot_base.smtc` and `joint_slot_step.smtc`, with
   one source path and a unique destination basename per entry.
   The registration test also checks engine coverage independently of those
   exact forms. It reads every `.sby` recursively under `formal/` and uses
   SymbiYosys to resolve every task, including task/group tags, negated tags,
   tagged blocks and configurations with no named task. It checks the common
   engines plus the `[engines <mode>]` section for each task's resolved mode,
   in the same order as SymbiYosys; inactive mode sections are excluded.
   The recursive audit validates task options itself, including in subdirectories
   outside the checkout reader's dialect. In-memory negative controls exercise
   each option and selector form and
   require diagnostics naming the file, task and rejected option. These are
   configuration checks; they prepare no models and run no solvers.

   Only the following task options and values used on main are reviewed.
   Other keys are refused, including `expect`, `smtc`, `skip_prep`,
   `assume_early`, `cover_assert`, `make_model`, `append` and `append_assume`;
   zero or negative depths and modes outside `bmc`/`prove`/`cover` are refused
   even in a standalone configuration. Cover `skip` values require the original
   top-level file, task and exact `SKIP_PINNED` value, a supported SMT/BTOR engine,
   and a window that begins before the declared depth.

   | Task option | Why it preserves checking |
   | --- | --- |
   | `mode bmc`, `prove`, `cover` | Selects bounded checking, complete induction or existential cover; an explicit mode is required |
   | `depth <positive integer>` | Declares the checked horizon or induction search bound; required except for unbounded ABC proofs |
   | `timeout <positive integer>` | Limits resources while the default PASS-only expectation still requires a successful result |
   | `aigsmt boolector` in BMC/prove | Reconstructs AIG witnesses with the reviewed solver |
   | `multiclock on` | Models the declared clock steps without removing checks |
   | `vcd off` | Suppresses waveform output without removing checks |
   | `vcd_sim on` | Replays witnesses without changing solver queries |
   | Pinned cover `skip <positive integer>` | Restricts existential queries while retaining every transition from reset to the witness |

   Engine and downstream solver arguments must preserve the mode and all
   checked frames. Unreviewed arguments fail, including arguments after
   smtbmc's `--`. Rejected shortcuts include unvalidated `-S`, `--start`, `--skip`, engine
   depth overrides (`-t`, `--depth`, ABC `-F`, BTORMC `-kmin`/`--bound-min`
   and `-kmax`/`--bound-max`), ABC frame jumps (`-J`) and resource/abstraction
   limits (`-T`, `-H`, `-G`, `-C`, `-D`, `-I`). Attached and `=` values cannot
   bypass the check. smtbmc's `--final-only`, `--assume-skipped`, ranged/strided
   `-t`, raw `-i`/`-c`, constraint/witness inputs and dummy solver are
   refused, as are BTORMC `--stop-first` and `--kind` overrides. The only
   batched `-t` forms allowed in prove mode are `0:5:5` and, with
   `--noincr`, `0:3:3`, `0:5:5` and `0:8:8`. Each starts at frame zero.
   A prove task
   must retain both base case and induction. The filtered joint proofs
   pair `--basecase` with `--induction` at depth two. Each half reads its
   own pinned assertion file with downstream `--smtc`. The runner checks
   both solver results and the exact assertion text. Outside this pair,
   `--basecase` is accepted only for BMC, where it is redundant, and
   `--induction` and downstream `--smtc` are refused. Downstream `-g` is pinned to
   `csr_file:vector_presat_bmc`, which must produce a 20-frame witness.

   The coverage allowlists were checked against the container's installed
   SBY option readers, engine adapters and `yosys-smtbmc --help`, `yosys-abc` command help and
   `btormc --help`. The separate `ENGINE_FORMS` and `JOINT_SLOT_ENGINES`
   syntax restrictions still apply to registered configurations.

   | Engine argument | Why it preserves checking |
   | --- | --- |
   | smtbmc solver choice: `boolector`, `z3`, `yices`, `bitwuzla`, `cvc4`, `cvc5`, `mathsat` (or the default) | Selects an SMT solver without changing the queries |
   | smtbmc/btor `--nomem` | Maps memories to logic without removing checks |
   | smtbmc/btor `--syn` | Synthesizes the model without removing checks |
   | smtbmc `--stbv`, `--stdt` | Changes the state encoding without removing checks |
   | smtbmc `--presat` (engine or downstream) | Adds an assumption-consistency query |
   | smtbmc `--nopresat` | Omits that extra query while retaining assertion checks |
   | smtbmc `--unroll` (engine or downstream), `--nounroll` (engine) | Changes function representation without changing the frame range |
   | smtbmc `--dumpsmt2` | Writes solver input for inspection |
   | smtbmc `--progress`; downstream `--noprogress` | Changes progress display |
   | smtbmc `--keep-going` (engine or downstream) | Continues checking after a failure |
   | smtbmc/btor `--seed <integer>` or `--seed=<integer>` | Changes search order without changing queries |
   | smtbmc `--basecase` in BMC | Repeats the mode's choice of base-case checking |
   | Paired smtbmc `--basecase` and `--induction` with `--smtc` for filtered joint proofs | Checks all design assertions plus four slot assertions in both phases |
   | smtbmc `--` | Introduces downstream arguments, each checked against its own allowlist |
   | downstream smtbmc `--noincr` | Restarts the solver for each query without removing queries |
   | downstream smtbmc `--noinfo` | Omits diagnostic property details |
   | downstream smtbmc `--nocomments` | Omits comments from solver input |
   | downstream smtbmc `--track-assumes` | Tracks existing assumptions without adding constraints |
   | downstream smtbmc `--minimize-assumes` | Minimizes reported assumption sets |
   | downstream smtbmc `-v` | Enables diagnostic output |
   | btor `btormc` | Checks BMC or cover at the depth supplied by SBY; no downstream overrides are allowed |
   | ABC `dc2;`, `lcorr;` | Optimizes combinational logic or merges latches with proven correspondence before checking |
   | ABC `bmc3 -c`, `-g`, `-s` | Selects a SAT solver without changing the frame range |
   | ABC `bmc3 -r` | Disables periodic restarts without removing checks |
   | ABC `pdr -r` | Increases generalization effort without removing checks |
   | ABC `bmc3 -v`, `pdr -v` | Enables diagnostic output |
   | ABC `bmc3 -c -S 139` with the final-frame evidence below | A sticky flag cannot have been set earlier if it is clear at the final checked frame |

   A start at `depth - 1` is allowed only for a single post-reset assertion with
   no assumptions, a registered companion selected by CI that proves the same
   flag sticky by induction on the same design, and the runner's selected-frame
   result validation covering the task and engine. The guard derives the
   assertion partition, reset, flag relationship, shared design and CI coverage
   from the resolved scripts, RTL and workflow, so the three existing
   `coherence_store_boundary.sby` fatal checks pass without a new task-name
   allowlist; negative controls remove each required condition.

   Designs saved (`design -save`), stashed (`design -stash`), loaded
   (`design -load`), copied from (`design -copy-from`) or used as mapping
   templates (`techmap -max_iter 1 -map %<name>`) must have their own opening.
   During formal runs, `FormalRunner` requires an explicit engine
   `DONE (PASS, rc=0)` solver verdict, the staged configuration, compiled base
   RTLIL (`model/design.il`), `model/design.log` and a structured Yosys
   `LogSink` header trace (`model/design.headers`). It checks contiguous
   top-level `LogSeverity::Header` numbers, script-include banners and
   end-of-script completion in `model/design.headers` against the task's parsed
   command list so output from `log -stderr` or RTL `$display` can neither
   satisfy or break the cross-check. The 31 headerless forms include
   `select`, `setattr`, `add -output`, `connect`, `delete`, `chformal`,
   `chtype`, `rename`, `design`, `cd`, `log`, `verilog_defines` and
   `read -define`. Commands such as `chparam` can omit a header when they
   skip derived AST elaboration. Individual files inside `read_slang` and
   pass flags also omit separate headers.
   The [roadmap](../ROADMAP.md#verification) says what is left.
3. Add a `FormalTarget` entry in `tests/test_run_formal.py`, listing `prove` in
   `tasks` when the `.sby` defines it. Register any new task names in
   `SBY_TASKS` so CLI and pytest runs include them; the fast Python tests fail
   if a declared task is missing from `SBY_TASKS`:

```python
FORMAL_TARGETS = [
    FormalTarget(
        "trap_unit.sby", "Trap unit", tasks=("bmc", "cover", "cover_d20", "prove")
    ),
    FormalTarget("new_module.sby", "Description of new module"),  # bmc + cover only
    FormalTarget("new_proof.sby", "Unbounded proof", tasks=("bmc", "cover", "prove")),
]
```

4. Add a row to the matching table above, with any assumptions or scope
   limits.
5. A new `ifdef FROST_XILINX_PRIMS` block in `hw/rtl` needs a primitive-twin
   task (see Primitive twins) or an entry in `NOT_COVERED` in
   `tests/test_prim_twins.py`, with the reason. For an in-script comparison,
   start from `decoded_bundle_queue_twin.sby` or `l0_store_boundary_twin.sby`.
   Declare the inputs of both forms, their cut register count and clock,
   their initial-value counts, their free-cell counts and all measured point
   floors in `TWIN_COMPARISONS`. Keep the per-form initialization and clock
   checks, compiled port dump and unrestricted point proof described in
   Primitive twins.

## Yosys SVA Limitations

Yosys supports a subset of SystemVerilog Assertions:

- Use immediate assertions inside `always_comb` or clocked `always` blocks.
- Use `!a || b` for implication. The concurrent form `a |-> b` is not
  available.
- Use `$past(signal)` for sequential properties.
- No hierarchical references (`u_sub.signal`): assertions must sit inside the
  module they check.

The registered early-lane admission target `rs_b2b_admission` proves both lane
copies equal raw producer validity qualified by the guard sampled on the same
edge, with no environment assumptions. Both station sizes cover closed admission,
reopening and port-1 issue. Two further histories require the same tag
across a stall and reopening, and replacement by a different tag when
port 1 accepts and refills on the same edge. The existing wakeup
checks retain their scope. `rs_mem_onehot:select_prove` checks that the
one-hot index winner matches a direct lowest-index scan.
`rs_lq_prematch:onehot_bmc` and `onehot_prove` compose the
`ONEHOT_INDEX_ISSUE=1` station with the LQ's direct one-hot reduction,
including no-winner fallback, repeated look-ahead during a stall, and
translation. Both the index-priority and one-hot tasks run without assumptions.

The wrapper inventories include four admission assertions (two lane-vector
identities inside INT_RS and two exported-copy identities in the wrapper) and
three MUL_RS early-load assertions (`p_mul_early_load_matches_mem` and two
issue-tag copy identities). MEM_RS checks the two allocation targets and,
for each of eight entries, both speculative tag writes and the slot 2
prefill selection. MUL_RS checks both speculative tag writes in each of
its four entries. The full depth-6 counts are 815 assertions (851
with dispatch repair). The concrete counts are 829 and 865. The assumption
counts are 63 and 69 in the depth-6 models. Three admission covers increase the
concrete inventory to 21, or 18 after the three separately checked ALU-result
covers are removed. Proof depths, assumptions and partitions stay the
same. The ordinary concrete cover search extends to depth 24 for
admission reopening.

### Fetch proof decomposition measurements

The original slot-source partitions passed with a 3,600-second allowance in
2,061 and 848 seconds (2,058 and 847 process seconds). Their mean five-minute
host loads were 74.8 and 76.1. Proving the stored-sideband invariant separately
took 798 seconds; its consumers took 52 and 63 seconds. A private arrival-sideband
mutation was rejected by that independent helper. Every original packet assertion
remains in its original slot partition; only the shared invariant moves to its
own proof. The dependency graph is acyclic.

The walk-past integration model checks false-BTB recovery, partner order and
PC arithmetic in `bmc` and checks the two exact-availability assertions in
`bmc_drain`. Both run for 12 frames with the initial reset and the independently
proved queue representation. The target proof follows the full predicted
address into the next F1 request and across adjacent metadata records.

- `prove_walk_requests` proves request shape, F1 target tracking and agreement
  of the translation PC and predictor word address with the fetch PC by induction.
- At depth 12, `bmc_queue_ports` checks headroom, metadata writes and metadata
  bank indices. `prove_queue_inputs` proves pushed-parcel positions and one-hot drain
  masks, and derives the safe drain count from the availability assertions.
- At depth 12, `bmc_pair_geometry` checks that a queued taken pair crosses a
  window boundary and selects metadata for its successor. The queue state proof
  tracks each parcel's metadata owner and its position at a window boundary.
  Separate reset and step checks admit arbitrary queue transactions subject
  to the proved interface statements. `prove_walk_queue_state` composes those
  checks, and `prove_pair_owner` derives metadata ownership from that invariant.
- `prove_target_links` establishes the address relationship of stored
  successors. `bmc_pair_target` checks the full emitted address from the
  proved geometry, ownership, and address statements for arbitrary current
  state. `bmc` uses that result at depth 12.

Each assertion-name wildcard in the queue proof has its own expected count.
`c:u_if_stage.p_false_btb_*` selects 4 assertions and `c:u_if_stage.p_wp_*`
selects 5 (9 in `@original`), `c:gen_walk_push*.p_walk_push_parcel` selects
4 (6 in `@inputs` with `p_walk_pop_mask` and `p_walk_safe_drain`), and
`c:gen_walk_meta*.p_walk_link_target` selects 8 (9 in `@links` with
`p_walk_latest_target`).

Only `prove_queue_source` and `prove_walk_requests` are unconditionally
unbounded; the downstream inductive lemmas inherit the 12-cycle bound from
`bmc_drain` and `bmc_queue_ports`.

### Retired FP effects across overlapping instructions

`vec_csr_pending` binds to the production `vec_unit` queue and CSR-effect
logic and composes it with the production `vec_fp_contexts`. Its boundary
is the staged retired-instruction offer: FP instructions and masks are free,
subject to the abstract queue capacity and an FP class matching the instruction encoding.
This interface permits a push into a full queue with a simultaneous pop.
The production commit path applies pressure before full and forbids that push.
These tasks leave the retirement source and its recovery logic outside the proof.
The engine interface follows the context store's readiness and remains busy
through its registered flag pulse. Reservations, writes, producer finishes,
exception values and synchronous reset vary independently under the context
store's event protocol. Numerical arithmetic is outside this control proof.

The proof checks circular tag ordering against age subtraction for every
entry tag, flush tag and ROB head. It compares FP instruction legality with the
case table (including BF16 encodings when enabled) and overlap classification
with the original expression for every instruction encoding. The legality groups
use constant function-code and subcode masks.
The 12-frame induction also checks that every live queue entry retains its
instruction's overlap classification. With the separate sum unit enabled,
the queue also permits overlap for ordinary FP32 and FP64 sums and
widening sums from FP16 and FP32. An independent case table checks
the queued instruction and SEW. The proof checks that no packed dot owns the
ports in this FP-only queue, that the current masks equal the head entry's
masks and that registered `conflict_q[k]` matches the live owner conflict.
With source release enabled, the read/write mask drops sources on
finish. The registered conflict check always omits owner sources.
It relies on the FP executor reading them before the next allocation.
Queued and active effects stay pending, including flags after the final
owner leaves. The pending bits clear after drain. Six covers within 24
frames reach two owners, younger completion first, flags with a new
admission, final flags without a live owner, full drain and reset with
two owners. Induction allows 600 seconds and cover allows 300 seconds.

## Vector and floating-point policy checks

- `vec_scalar_insert_vstart` — Check both scalar inserts from acceptance through idle over 34 frames at VLEN 128. The integer port presents a write two cycles after acceptance, the FP port after three. The model uses only the scalar at issue, normalizes malformed narrow NaN boxes, checks the exact enabled bytes and prevents writes on empty or restarted bodies.
- `vec_fp_ordered_more_xprop` — Check first WAIT_RESULT feedback after reset and accept, masked continuation, boundary, reset and replay.
- `vec_int_mask_vstart` — Check fresh mask suffix state on iota, scan, ID, inactive starts, empty bodies and register crossings.
- `restart_pkg` — Check insert restart classification and independent fetch and illegal overrides.
- `dispatch_vfp_frm` — Check admitted vector and scalar rounding at allocation and retirement for every frm.
- `restart_dispatch` — Check actual local, registered and queued restart faults through the ROB.
- `fp_leaf_ieee_equiv` — Independent normalized integer, ratio, root bracket and midpoint table checks for all production formats.
- `vec_opve_head_bounds` — Check OP-VE fast and waited bounds against the saved head, including stalls, flushes and retries.
- `vec_fixed_mul_div_equiv` checks widening products, packed byte dots, division and remainder through integer writeback and proves the divider service and result.
- `vec_fixed_packed` checks packed fixed point, carry, borrow and extension from issue through writeback, signed product assembly, rounding and per-byte saturation.
- `vec_fixed_owner` checks the queued integer handoff condition at the live executor inputs. Each width requires the named handoff assertion after elaboration.
- `vec_mixed_mac` — Check signed and unsigned widening multiply-accumulate operands, returns and masked writes for vwmaccus.vx and vwmaccsu.vv/vx.
- `vec_crypto_bypass` — Check dependent crypto issue timing, registered sources, youngest-wins WAW+RAW bypass and architectural byte retirement through drain.
  The two-command induction proves that the queue never acquires a packed dot
  or joined FP owner. The safety tasks model both the engine and crypto idle
  signals with the crypto executor's idle output. The integer and FP executors
  stay idle. The harness checks that the queue never issues to them.

The scalar-insert check treats its single-precision stimulus as an invalid
NaN box at half precision. The expected half result is the canonical NaN.

The OP-VE checker samples the legality response after reset has initialized
the dispatcher. Its grant remains independent of the saved head.

A multi-cycle symbolic transaction uses top-level inputs and an explicit
stability condition after its first sample. A grant can still change on every
cycle. The crypto shadow samples the VRF seed during reset only.

The three two-op crypto bypass safety tasks retain their historical `_bmc`
identifiers and prove every assertion by unbounded one-frame induction across
AES, GHASH, SHA-2 and carry-less multiply. AES forwards at distances
two and three from `ar` and `aes_mid_q`. The shadow overlays these early
writes per active half, youngest first in priority. The shared path sees
the same AES result two cycles later. All non-split results forward at
distance four from stage three (`aes_align_q`, `gr`, `sr` or `cr`), five
from `s4_align_q` and six through eight from the write taps.
The VLEN 128 split SHA-512 path uses only the write taps at distances eight
through ten. The 2/4-lane `vclmul` and `vclmulh` operations select each
64-bit lane independently. The data, seed, register choice and issue schedule are
symbolic. In safety mode,
the VRF tracks one universally quantified constant register alongside the
concrete `v0` mask register, leaving reads of other registers unconstrained;
any mismatch on any architectural register is preserved when the watched
register selects it. Each crypto core's valid chain, select and result
registers stay concrete while completed payloads are shared only after exact
launch pin checks, and non-crypto VIQ sub-units are proved never issued. The
shadow merges byte strobes within the selected register and checks the second
register of a split SHA write separately.
The two-op checks use equal lengths, zero start, integer LMUL and the
same instruction kind on both sides. The SHA case uses `vsha2ms`.
Simulation also checks compression rounds and direct four-clock
SHA-256 to AES or GHASH handoffs.

In the two-op broadcast case the key may occupy any register in the
producer group. A directed m2 cover uses v17 after a write to v16-v17.
The two- and three-op checks require a one-hot source selection for each
64-bit word of all three inputs on every launch. The paired executions
in `zvkt_exec` compare the read histories and the registered selectors
on occupied reads. That relation includes the tags which pass through
bubbles before the second write of a split instruction.

The 35-frame `v256_waw_bmc` task checks three committed m1 instructions
through the production VIQ and executor at VLEN 256. Where two writers
match, the reader takes the youngest active value per word. A shorter
second write may supply the low half while the older writer supplies the
high half. The cases include `vaeskf1` overwrites, a SHA-256 write followed
by a key step and another consumer, and carry-less writes of one to four
lanes. Two instructions separated by two clocks each can place the first
writer four clocks before the third instruction.
The direct family checks a separation of at least four clocks from
GHASH or GMUL to AES or SHA-256, including unequal lengths of four and
eight elements. The local `v256_waw_cover` task reaches the mixed-age
AES case, the distance-four hits on both halves and the low-only
producer case. The CI task checks assertions in BMC mode.

For the 100-frame covers a 5-bit reset-time selector chooses dependent GHASH,
AES, `vaeskf1.vi`, broadcast-key, SHA and carry-less operations with zero initial data.
The GHASH examples exercise all three source ports at issue separations
of four through nine cycles. AES pairs exercise distances two through five and
ten. SHA-256 pairs exercise four and five. SHA-512 pairs exercise four
through eight (VLEN 256 and 512) and eight through ten (VLEN 128).
Carry-less pairs exercise four through eight and non-destructive WAW
at separation two. The width covers map the memories to registers
and keep BTOR witnesses without generating VCD waveforms. The runner limits
concurrent replays to two. Only the safety and three-command WAW runs
substitute product payloads.

The AES examples check eleven goals at each width. VLEN 128 and 512
use one AES task. VLEN 256 checks six goals on the four short pairs
in `v256_aes_cover`. Two goals check the first broadcast key in
`v256_key_cover`. The long pair and non-destructive write have one
goal each in `v256_long_cover` and `v256_nondest_cover`. Only example
27 selects the second register for a broadcast. The interior key goal
runs on this example in `v256_interior_cover`.

The general task keeps the full selector for shared goals. It checks
42 goals at VLEN 128, 48 at VLEN 256 and 52 at VLEN 512, including
GHASH, both SHA widths, carry-less multiplication and all four LMUL
values. The 128-bit check includes an upper-half write and the 512-bit
check includes writes to a different lane. All these cover tasks run
to a depth of 100 frames.
Run `v512_aes_cover` locally. Its measured 15.94 GB peak leaves too
little memory for other processes on a hosted worker.

CPU time includes the runner and its children from elaboration through
witness processing. The VLEN 128 AES row uses an elapsed lower bound.
Two runs reached the old 5,160-second limit while looking for the
interior broadcast. Both spent more than 4,500 seconds on three goals in
frame 27. The recorded complete run took 2,129.813 CPU seconds. On
GitHub the proof passed three times in 1,997 to 2,298 elapsed seconds,
with an older design than in the two interrupted runs. For each
measurement the limits allow at least 2.2 times the recorded time with a
1.10 factor for two workers, rounded up to whole minutes.

| Bypass check | Budgeted seconds | SBY and runner limit (s) |
| --- | ---: | ---: |
| `v128_bmc` | 527.963 | 2,400 |
| `v256_bmc` | 763.966 | 3,120 |
| `v512_bmc` | 1,414.282 | 6,240 |
| `v256_waw_bmc` | 459.377 | 2,400 |
| `v128_cover` | 1,657.020 | 4,020 |
| `v128_aes_cover` | ≥5,165.380 | 12,540 |
| `v256_cover` | 1,839.645 | 4,500 |
| `v256_aes_cover` | 321.539 | 780 |
| `v256_key_cover` | 1,608.910 | 3,900 |
| `v256_long_cover` | 386.884 | 960 |
| `v256_nondest_cover` | 271.607 | 660 |
| `v256_interior_cover` | 1,437.610 | 3,480 |
| `v512_cover` | 2,593.505 | 6,300 |
| `v512_aes_cover` | 5,887.976 | 14,280 |

The ordered-reduction cover runs the interrupted transaction, records
each of its six events when it occurs, and queries the record at frame 121.
BMC checks all 122 frames with and without the interrupt.

The nine IEEE divide and root tasks retain their historical `_bmc`
identifiers (three vector divide/root, three scalar divide, and three scalar
root tasks). They use two-frame induction on every edge of the transaction,
including the cycle-70 completion check. For vector binary division and square
root, the integer oracle generates the leading significand and guard one bit at
a time, and the exact residual supplies sticky; each root step compares the
next pair of radicand bits and the scaled residual with the difference between
consecutive squares. For scalar division, the checker treats each radix-16
digit as a candidate, independently checks that subtracting its divisor
multiple leaves a residual in `[0, divisor)`, and models the power-of-2
divisor shortcut, registered zero-remainder early exit, and four-step
half-precision alignment. For scalar square root (`SCALAR_ROOT=1`), the
checker treats each radix-8 root digit `d` in `0..7` as a candidate. It
checks all seven trial signs against constant multiples of the reference
prefix and proves `0 <= rem_sh - (16*Q*d + d^2) <= 2*(8*Q + d)`.
The model seeds normal inputs in UNPACK and subnormal inputs in SETUP.
It checks the 4, 8 and 18 steps for half, single and double precision,
the power-of-4 shortcut and the registered zero-remainder exit. All three
checkers use the independent rounding, tininess and special-case oracle
at writeback. The 3,540-second limit for `scalar64_bmc` covers 2.2 times
its 1,244.025-second local pass scaled by 1.28 for three workers. All
nine covers retain 72 frames.

`vec_mixed_mac` checks three mixed-sign widening forms at SEW 8, 16 and
32. Function 62 (`vwmaccus.vx`) multiplies signed vs2 by an unsigned
scalar. Function 63 (`vwmaccsu.vv` and `vwmaccsu.vx`) multiplies unsigned
vs2 by signed vs1 or a signed scalar. Each BMC task drives one full
VLEN 128 source group at LMUL 1 and vstart zero. Both vectors, the scalar,
the two old destination registers, vm and every mask bit are independent.
The checks compare the extended multiplier inputs, multiply those checked
inputs, add each old destination element modulo `2^(2*SEW)`, and verify
both returns and registered writes including every byte enable.

Reset is cycle 0 and issue is cycle 1. Reads at 2 and 3 take two clocks
to reach the seven-stage multiplier. Returns at 11 and 12 reach the
registered write port at 12 and 13. The 24 frames include ten more idle
clocks, a full read-to-write latency, through cycle 23. The port must
hold the final address, enables and data with write disabled. Each
20-frame cover task witnesses both destination writes for all three forms.
Multiplying unsigned `vs2` elements of 2 by adjacent signed `vs1` elements
+1 and −1 must produce +2 and −2, so repeating a scalar cannot witness the
vector form. The six tasks run in Core and vector serial 1.
The 32-bit cover allows 240 seconds for a run of 75.86 CPU seconds.
The other five tasks allow 180 seconds each. These limits include the
2.2 × 1.10 margin on the complete runner command.

### Integer writeback and packed arithmetic

`vec_fixed_mul_div_equiv` retains 140 clocks for each executor transaction.
The 8-, 16- and 32-bit safety tasks select widening multiplies and MACs.
The 32-bit task also checks the four packed byte dots. Both mixed-sign
`vwmaccsu` forms and `vwmaccus.vx` are included. On the sampling edge
the checker compares the encoded `vwmaccsu` function and operand form
directly with the symbolic selection, independently of the concrete
cover inputs. Each instance samples the source registers, the operand
form, a single active bit repeated across the mask and one 128-bit
accumulator value for both old rows.
This check cannot distinguish a swap of the two old rows. The separate
`vec_mixed_mac` checks use independent mask bits and accumulator rows
for the mixed-sign forms. Check both writes and the byte positions
through the last frame.
BTORMC checks the disjunction of the violations at each frame. The four
concrete cover tasks search all 140 frames starting at reset. They can
record a witness as soon as it reaches the same persistent completion
condition. The instruction and inputs are sampled once. Done, sticky
saturation and the written mask are latched. A full widening write fixes
the signs of the neighboring products, since the safety check forbids
writing a byte twice. The examples include minimum signed products,
exceptional division operands and opposite-signed widening products.

The `w64_bmc` task checks 64-bit saturating add and subtract, rounding
shifts and signed fractional multiply from issue through the registered
write. The high-half product lies in the signed 32-bit product interval.
The other three partial products remain arbitrary.

At VLEN 128 the packed multiplier indexes 16 activity bits. For SEW 8,
widening uses slots 0 through 7 and ordinary products also use slots 8
through 15. The unsigned byte index keeps the upper slots in range. The
frozen `gold_vec_int_exec.sv` uses a three-bit index into eight activity
bits. Its widening path needs index 7 to be unsigned. Ordinary products
use the low eight byte enables.

The script checks the four multiplier signals before substituting
partial products in the width tasks. The product and division checks
each cut seven unrelated result signals. The division check also
verifies both lane outputs are present before supplying the response.

The `div_bmc` task selects **all four** dividend widths at the common
64-bit lane with free rounding inputs on every edge. The scalar and
vector second operands are independent. The request must select the
operand named by the instruction form at cycle 6. It checks launch,
argument extension, quotient/remainder selection, return, enabled
bytes and idle with an arbitrary response word for every latency
from two through 36 edges. In `div_prove` the
uncut lane accepts arbitrary traffic including reset while busy. Check
both magnitudes, early exits, the alignment identity and every radix-4
digit against two binary restoring steps, then sign, remainder and
zero-divisor rules. A launch enters preparation, then at most one
alignment, 32 digit steps and sign restoration precede the response.
`div_cover` exercises the long path.

`vec_fixed_packed` composes three checks at named data interfaces.

1. At VLEN 128, 256 and 512, one-step induction observes the production
   streaming executor. At 512, `v512_prove` covers eight lanes and
   `v512_half_prove` covers four. Both check exclusive dispatch of
   fractional multiply to the product or packed fixed-point stream. A
   saved issue predicts the first register, last beat, captured source
   width and every read. Two clocks later the checker compares the operand
   buses against the returning read ports, the saved low-beat snapshot
   for upper halves, and the architecturally extended scalar or immediate.
   The read tags carry independently calculated byte masks and positions.
   Arithmetic result bits, carry outputs and overflow inputs are free.
   For carry and borrow, the checker uses v0 as data and checks each
   boundary input, including the no-carry forms. For extension it checks
   the narrow register number and the portion index on both read stages.
   For mask destinations it accumulates an independent bit vector in
   element order from old vd and checks the final dirty bytes and data.
   Every registered write, including its data, destination register, half
   and saturation pulse, must follow this calendar through idle. Empty
   intervals, masked beats, any restart, arbitrary resets and back-to-back
   handoff are included.
2. `product_bmc` checks every signed multiplier input at stage two and the
   complete result at stage seven. Partial products are free. For 64 bits,
   write each input as its unsigned low half plus its signed high half
   times 2^32. Weight the two cross products by 2^32 and the high product
   by 2^64. For all product tasks the concrete certificate in
   `vec_fixed_digits.svh` checks the signed partial multipliers with
   independent uninitialized inputs on the first edge.
3. The four width tasks sample arbitrary beat data in arbitrary initial
   state at each vector length. With the instruction, SEW, captured source
   width and rounding mode held as proved by the transaction checker,
   compare every output and every saturation bit four clocks later. The
   reference uses extended
   signed integers, a single arithmetic shift, discarded bits, rounding
   and a range comparison. On two or four lanes fractional multiply uses
   the product arriving one edge before this comparison. Signed W-bit products lie between
   −2^(2W−2) and +2^(2W−2) inclusive. The checker spans the entire interval.
   For carry and borrow the checker uses unsigned arithmetic one bit
   wider than each element. It checks the extra bit at age two and the
   data at age four. For each legal extension width and ratio it indexes
   the narrow element by position modulo the source register size and
   compares the signed or unsigned result. Neither family may saturate.
   These five- and eight-frame windows cover the full dependency of a
   beat, with fresh surrounding inputs. They can start at any clock.

The streaming executor has no write backpressure. Pair requests and grants
are free on every clock. `vec_fixed_owner` checks the issue rule through
the queue and engine for every history since reset within the queue
capacity checked by `vec_unit`. `vec_int_idle` proves that no old read or
write tag remains on idle or finishing. The idle induction allows
arbitrary unrelated byte masks and divider
readiness. Its covers retain the concrete decisions. Neither check
requires a gap.
See [operand independence](operand_independence.md) for the timing scope.

## Full-register multiply checks

At VLEN 512, `vec_mul512` checks the eight-lane product datapath.
The 19 tasks cover low and high products, signed fractional products
and multiply-add or subtract at SEW 8, 16, 32 and 64, widening multiply
and MAC at SEW 8, 16 and 32, and the four packed dot signedness pairs
at SEW 32. A symbolic choice selects the operation and vector or scalar
source within each task. The decoder comparison checks these choices
against legal group-multiply dispatch. The mask, source registers,
old destination registers and rounding mode are independent inputs.

Each task issues one instruction at cycle 1 with LMUL 1, a full source
register, disjoint groups and `vstart` zero. It checks all eight lanes
or both halves of the source on the four widening lanes. The write
occurs at cycle 12 with a second write at cycle 13 for widening. The
check includes the write addresses, every byte enable, all enabled
data, the saturation pulse and return to idle by the last of 16 frames.

The harness checks the signed multiplier inputs before replacing the
combinational products with independent digits. An uncut instance of
the same lane checks the digit equations even before the first clock,
when its operand registers are arbitrary. The reference reassembles
64-bit products modulo 2^128. The low unsigned halves multiply to
less than 2^64. The high product contributes its low 64 bits. Bits
above the low 96 of the signed cross sum shift past the result. The
four-byte dot pairs adjacent products before adding the accumulator.
A signed 129-bit value holds the product for fractional rounding.
There is no assumption on a digit's range. This arithmetic
check does not cover dependence between successive instructions.
`vec_dot_exec` checks restart and register crossings on distinguishable
words. The standalone executor proof checks variable lengths and group
control with symbolic products.

Each VLEN 512 product task has its own limit in `vec_mul512.sby`.
The matching runner limits are in `tests/test_run_formal.py`. The 25-frame
VLEN 512 dot BMC and cover allow 960 and 360 seconds. The VLEN 256
tasks allow 480 and 180 seconds. The ten-frame lane proof and cover
allow 180 and 60 seconds. The product limits allow at least 2.42 times
the measured cost, rounded up to whole minutes. Each measurement source
records whether the cost uses processor or elapsed time.

## Vector and floating-point area checks

The frozen `gold_*` modules preserve the pre-area-reduction reference RTL
(with distinct module names for all changed descendants, plus the same-source
packed-mask `ml_same_src_q` fix and the one-line `int unsigned b` widening
byte-index fix in `gold_vec_int_exec.sv`, and the one-line `int unsigned b`
write-enable byte-index fix in `gold_vec_engine.sv`, pinned by SHA-256 in
`tests/test_fp_area_references.py`). Common packages, unmodified leaves
and clocks are shared. The per-format converters, estimate, divide and misc
units remain available as standalone references. Fixed-depth checks delay
width and valid with each input. Estimate checks use the reference idle
signals for admission, project all three ready bits, and track the remaining
edges to completion. The full vector comparison seeds the architectural VRF
through its write port before checking byte-enabled writes and readback.

The estimate proof uses three induction frames with phase, owner and
remaining-time invariants linking `vec_fp_estimate_multi` to the native bank,
maps the two shared estimate tables before induction, and uses a 140-frame
cover horizon. The midpoint test in `tests/test_fp_area_references.py` checks
every table entry against an independent integer calculation.
`vec_fdivsqrt_multi_equiv` is a unit proof of the shared radix-4
divider against an independent arithmetic and 65-bit rounding oracle rather
than a native per-format bank (the legacy `vec_fdivsqrt.sv` stays on the SBY
read list for input stability but is not instantiated in the harness). It uses
five induction frames (`depth 5`) and 90-frame cover searches (`depth 90`),
verifying exact variable-latency schedules (3 unit cycles for specials, 7 for
power-of-2/power-of-4 operands, exact-remainder early-out, and 13/20/34 maximum),
per-format `o_ready` and
`o_ready_next` prediction (including a valid on one format while reset cancels
a different format), and reset/restart behavior. A same-format request can
enter with an older valid result. Neither of the next two clocks can carry
a result from that request. For ordinary non-special
operations (`!sp_hit`), an algebraic radix-4 digit-certificate invariant
checks each step's subtraction and residual bound; for special cases such as
zero divisors (`sp_hit`), the harness checks the special return value, flags
and 3-cycle early-out schedule while skipping the ordinary remainder certificate.

For cover tasks only, the mask checker offers an uninterrupted VLEN-long
stream of ID or IOTA operations and leaves subsequent reseeding free. The
divider offers operand pairs covering specials, unequal significands, exact
and inexact roots, gradual underflow and a tie rounding to the smallest
normal. The scalar double-precision divide cover uses exact, inexact and
tiny inexact quotients. GHASH uses a zero group and the carry-less lane
uses high bits to reach bit 126. Each witness must still traverse the
production RTL. These stimulus choices apply only to the cover tasks.

The local `vec_fdivsqrt_digit` proof checks binary restoring division
and square root at H, S and D. Even special results take all P + 1
steps, where P is the significand precision. A zero divisor must
belong to a special result. Otherwise each division trial leaves less
than one divisor before the next shift. Each root trial leaves at most
twice the new partial root. The proof uses the unit's `SETUP` and
`ITER` labels to select these checks. The induction depth is six and the time
limit is 600 seconds.

The scalar divider and AES proofs use two induction frames. The divider
proof compares single- and double-precision division against the frozen
reference, excluding `FSQRT`, half precision, `S_SETUP` power-of-2 divisor
early-out (`pow2_div_hit`), and `S_DIV` registered zero-remainder early-out
(`rem_zero_exit`), all of which are proved directly in `fp_leaf_ieee_equiv`.
It checks the phase-specific age and quotient countdown, all stored multiples,
the captured biased exponent and the rounding inputs. AES compares every
populated stage through bubbles, with constant lookup tables mapped before
induction.

The standalone engine observer treats kill as cancellation only while
busy. A launch on an idle kill edge still starts an operation. The zero
FMA product bypass can leave its exponent unwritten. The checker compares
the result register, zero markers and completed data and flags on that path.
The standalone and shim miters use two-frame induction. Their invariants
compare live state and bound the remaining work, including normalization,
iteration and kill. Because `PIPE=1` routes `FSQRT` to `fp_div_unit` and omits
the radix-2 square-root state machine from the slim engine, `PIPE=1` excludes
valid `FSQRT` issues (including during reset), and `SHIM=1, PIPE=1` also
excludes `pow2_div_hit` and `rem_zero_exit` on `u_div`. The serialized engine
retains the DSP reduction registers. Only identical partial multiplications
with equal inputs share a symbolic result, with zero and width bounds for the
serialized tiles. The pipelined shim checks all occupied FMA stages, tags,
flush bits and live FIFO payloads. Its dividers keep the actual state machines
(with `memory_map -keepdc` on `shim10_cover` and `shim11_cover` so BTOR
witness replay handles `mult[1:15]`). The checker establishes the start,
reset, kill and pin conditions for `fp_div_unit_opt_equiv` before sharing
completed divider payloads. Covers use the concrete arithmetic.

The two standalone engine cover tasks issue a sequence of operations
within 512 frames. They exercise every supported class, negative zero,
modular conversion and cancellation followed by a new issue. The full engine
also covers normal and subnormal square roots. To reach the iterative right
shift in the slim engine, example 19 converts 1.5 with `FCVTMOD_W_D` and
rounding toward zero. Both copies cancel the shift and accept `FCLASS_D`
on the next clock. The engine proofs and all shim tasks retain symbolic
stimulus.

Before qualifying either primitive twin, run
`./scripts/frost.py run python3 tests/measure_fp_engine_twin.py` and review
the two sets of counts. The `--write` option updates the matching SBY and
runner pins together after validating the compiled ports. Then rerun both
twin tasks. The command never changes the CI guard at proof time.

The carry-less multiplication proof checks uncut copies of the byte-row
reference and the two-level Karatsuba lane against shifted multiplicands.
It checks the captured operands, each partial product and its register.
For the assembly check, sixteen independent 16-by-16 products represent
all pairs of quarters of the two inputs. Four independent odd byte rows
and the corresponding columns of quarter products determine the even
rows. Distributivity over XOR gives each split product from the same
sixteen terms. The proof connects these two expansions at the partial
register inputs and checks both joins, the full product, the selected
half and the valid pipeline.

The group proof shares four arbitrary schoolbook products only after
matching the sampling pins and accounting for the lane delay. Their
XOR gives the middle Karatsuba product. Both folds, owner selection
and return delays remain concrete. The direct path uses the standalone
carry result after checking the launch inputs.

The two standalone lane inductions check the complete current return
calendar and follow one arbitrary operation. On any accepted launch a
free bit may start a comparison if the observer is idle. It can stay
low for any prefix, so every launch is eligible, including either
member of an adjacent pair. Selection never stalls the current lane.
Only the selected request enters the frozen lane. Its old return date
does not constrain other launches. Reset cancels work that has yet to
return. Once the current result is visible, the observer retains all
64 result bits and five flags through the later reference edge, even
across reset. The current lane can accept fresh work in that interval.

The comparison checks the actual unit inputs, valid pipelines, formats,
FMA bypasses, conversion invalid flags, result selection and registered
output. It substitutes arbitrary numerical answers at the arithmetic
leaves, matching the selected transaction at its two service dates.
The unit proofs supply the numerical contracts below. For divide and
square root the arithmetic specification comes from the independent
oracle. The lane checks the owner and progress of the real controller,
then one output register after its completion. A BF16 conversion has
no frozen counterpart. Its input, service time and output are checked
directly against `bf16_convert`. A wrong operation shared by both
decoders or an error in a substituted function requires a separate
arithmetic or architectural check.

The only lane stream premises after initial reset are below.
`vec_fp_lane_caller` checks each one on the actual launch pins of both
full lanes of `vec_fp_exec`.

| Lane premise | Enforcing RTL | Caller assertion |
| --- | --- | --- |
| Legal widths. FP formats are H/S/D. Integer endpoints also admit 8 bits. Conversions span at most one width step, and FP-to-FP changes width. A widening FMA can bypass A or B in the general lane. The executor always widens B. | `vec_fp_exec` sets `dw_d = sew_q + 2'(wide_d)` and `bw_d = reduce_op_d ? dw_d : sew_q`. The `bf_mac_d` and `expand_q` controls select BF16 expansion before launch. | `p_shape` checks the more restrictive executor form of `lane_shape`. |
| A fixed launch returns strictly after all older fixed launches on that lane. | `stream_launch` gates issue with `order_ok_q` using `lane_latency >= remaining_next`. The tag update sets `return_remaining_q <= lane_latency` on launch and counts down otherwise. Serial and min/max operations arbitrate separately at `lane_launch`. | `p_order` checks for an empty calendar at and beyond the proposed latency. |
| Divide or square root can enter only once earlier fixed work has at most one cycle left. A busy divider blocks other launches up to its unit response, one clock before the lane response. | `vec_pkg.sv:245–250`, `vec_fp_contexts.sv:94–108,158–167` and the `vec_fp_exec` launch logic enforce ownership with `o_ready = &(~owner_blocked \| owner_retiring)` and sample `lane_ready_q <= lane_readies_next`. `vec_fp_lane.sv:164–172,314–331` selects `div_ready[i_dw] && !entry_valid_q`. | `p_empty`, `p_exclusive` and `p_ready` check the calendar, owner and actual launch. |

In particular, a direct FMA two clocks after a widening FMA would collide.
The lane proves readiness on legal launches, prediction on stable controls,
collision freedom and every valid return, including unselected traffic.
It allows arbitrary operands, modes, bubbles and later resets. The first
edge resets the entry and reservations (`vec_fp_lane.sv:67,127`). Both
instances receive executor reset through `i_rst`.

Six `vec_fp_lane_caller` inductions use two full lanes at VLEN
128/256/512 with both VRF read timings. A seventh, `caller256_lanes4_prove`,
adds the two reduced lanes at VLEN 256 with registered reads. It checks
that their launches use only the fixed FMA and miscellaneous calendars.
All seven have BF16 conversion and MAC enabled and the separate sum
unit, pairing and read-ahead disabled. They take arbitrary legal FP
requests at ready, compute overlap from the instruction, and require
the prepared instruction and SEW to agree at registered issue. They model fixed lane service with
the checked calendar, use the actual divider controller and leave
payloads and ordered-sum responses free. Each divide or square root
beat keeps its tag until the last active lane returns, even if a
younger beat has already entered.
Default 256-bit FPGA builds enable `FROST_VEC_SUM_UNIT=1`,
`FROST_VEC_FP_ROLLING=1`, `FROST_VECTOR_BF16_ROLLING=1` and
`FROST_DOT_FP_PAIR=1`, which do not introduce new lane launch orders.
Tag counts, outstanding writes
and the two context owners link these checks through drain and reuse.
While a divide or root is live, remove a fully answered head from the
queue. The remaining zero to two masks must be disjoint and account for
every lane working or holding an answer. Only an entry can reuse a lane
of the retiring head. The proof reconstructs reservations from tags and
real controller state, including a younger saved answer. Covers reach
disjoint launches, a younger beat finishing first, retirement from saved
slots alone and a launch with three tags. The lane comparison checks that the output
data and flags on that clock belong to the older unit response. Both
lane covers reissue on the unit response and observe the earlier answer
beside the next entry.
This proves admissible launches, including estimates and iterative work.
It does not prove issue completeness, writeback values or eventual issue.

The following caller and engine comparisons in `vec_fp_lane_dead_ff_equiv`
exclude estimates, divide and square root. On their common domain,
matching launch pins and the lane contract justify sharing the payload
on a matching return, even if two reference results would have collided.
The engine checks routing given common child responses. These results
do not establish architectural equivalence of an entire instruction or
of a sequence of instructions to the frozen executor.

The six caller inductions instantiate the current `vec_fp_exec` twice.
With registered VRF data they enable predecoded overlap and registered
hazards. Next masks must match the subsequent head. A prepared head
stays stable through issue or withdrawal. The unregistered case computes
hazards locally. Reductions start at element zero. Both use two lanes
with the separate sum unit, read-ahead, dot pairing and BF16 disabled.

A reset-latched bit selects the comparison. In ordinary mode both copies
run the same schedule. They see independent data in early registered
read phases. The proof checks control and launch pins and shares
completed payloads on matching returns. At a masked SNAP the proof
independently computes the active pairs and checks for any live element
from the input mask and saved range. Errors shared by both copies
outside these checks can escape.

In streamed compare and min/max mode the instance named `gold` stays
in reset. The assertions check DUT state, readiness, occupancy and
addresses. A four-cycle history of each lane's launches predicts its
returns. The proof matches this history to the entry, both miscellaneous
stages and output, then to the comparison tags or min/max count in
flight. For min/max it checks the launch bit of each lane against
the active reduction's lane selection. Swapping lanes would preserve
the count but fail this check. The proof also checks the initial
source rows, the seed, the mask and the first two active bits. If one
element launches immediately, it checks that the lane takes the seed
as its other operand.
Later reads, collapse operands, launch completeness, enabled data and
accrued flags still need an independent transaction reference. Separate
hosted VLEN 128 tasks select the FP16 sum control path at both VRF latencies.

CI groups the VLEN 256 and 512 caller proofs and covers in
`Core and vector serial 5` with two workers. The one-frame induction
limit for both `caller512_r0_prove` and `caller512_r1_prove` is 3,720
seconds. This covers a 1,525.497-second run with the two-worker factor
of 1.10 and the required 2.2 margin, rounded up to a whole minute.

Each of the six caller covers checks 24 goals in 256 frames. The driver
starts with prepared adds, an overlapping broadcast and FMA write, all
four widening forms, a masked beat and a full tag wrap. It waits for idle
and resets before issuing an unmasked comparison and an 18-element
minimum reduction. It waits for idle and resets again before issuing an
ordered FP16 sum. The three engine covers seed all 32 registers, then
issue scan, packed mask, narrowing shift, GHASH, carry-less multiply,
AES and FP operations at idle boundaries. All nine use mapped memories
and replay at most two witnesses at once. The 164-frame engine cover at
VLEN 512 retains the 2,760-second allowance for its earlier
1,243.396-second run. A combinational optimization after memory mapping
preserves undefined bits and removes unused logic before preparation.
The repeat run reached all eight goals in 660.329 seconds. Yosys
reported 8,579.88 MiB at elaboration and 2,591.96 MiB during preparation.
The caller and engine proofs retain symbolic instructions, data and timing.
The three full-engine proofs (`engine{128,256,512}_prove`, 2,400-second
allowance) instantiate `gold_vec_engine` and `vec_engine` with
`SPLIT_ISSUE=0`, `FP_PREDECODED_OVERLAP=1`, `FP_REGISTERED_HAZARD=1`, and
predecoded `i_fp_overlap`, and use compositional one-frame lockstep induction
(`vec_engine_lockstep.svh`). They keep all `vec_engine` control, mutual
exclusion, VRF routing, registered read data and group-ALU pipeline state
machines concrete. The proof checks the inputs and launch conditions
around shared storage and child interfaces. It substitutes common
completion and enabled writes for FP and integer instructions, and
common FP flags. The reference engine contains
`gold_vec_fp_exec` with the same masked-beat scan. The caller checks
cannot establish equivalence to the earlier control. Engine admission
also excludes the shortened FP schedules, compares and min/max
reductions. Only the concrete engine covers can select the mask
transaction exception.

The engine and caller harnesses select two FP lanes at every VLEN and
check the lane count at both executors. The engine inductions assume
the same FP completion times, readiness, register masks, busy read
addresses, valid flags and enabled writes on both sides.
`caller256_r1_prove` and `caller512_r1_prove` check two lanes with
registered reads. No caller row proves lockstep for the complete
production configuration or for a four-lane executor at these widths.
At VLEN 256 and 512 the default executor uses four lanes, while these
caller checks keep two.

The `u_int_exec` checks (`int_exec{128,256,512}_prove`, `STREAM_ISSUE=0`,
`vec_int_exec_lockstep.svh`) retain `dut.u_mask` and all slide, gather and
compress data paths. `vec_mask_bit_equiv` checks standalone packed
`vec_mask_unit` arithmetic across all SEWs and carries.
`vec_int_mask_vstart` exercises concrete restart and reseed sequences.
`vec_int_red_equiv` discharges the shared `u_red.o_acc` reduction cut.
The integer limits cover at least 2.2 times the larger recorded cost,
including a factor of 1.10 for two workers. For tasks near the limit,
allow three times that cost, rounded up to a minute. The integer checker
compares matching schedules cycle by cycle. For packed multiply, fixed point, carry, borrow and extension it
checks beat scheduling, pipeline occupancy and write qualification
separately from arithmetic. Mask payload and byte accumulation are
checked by the streaming transaction proof.
For division the serial executor and the four-lane pool may sample
different data. Either can finish first. The comparison checks both
ranges through joint release with abstract divider results, masks and
nonzero element enables. `vec_fixed_mul_div_equiv` separately checks
one-element arithmetic and retirement. These checks do not establish
data equivalence for every lane of a multi-register divide.

At age two (`SNAP`) the integer checker captures `vs2`, `v0` and old
`vd` independently from `dut_rdata`. It checks the concrete mask
pipeline and its carry state for `vmsbf`, `vmsof`, `vmsif`, `viota.m`
and `vid.v`. The per-element RVV 1.0 reference predicts both missing
and spurious `o_we`, registered `o_waddr`, shifted `o_wbe`, enabled
`o_wdata` and strictly earlier completion than the frozen executor.
It checks `o_idle` every cycle against completion of all beats and the
absence of a pending write. CPU dispatch traps `vid.v` with nonzero
`vstart`. On that direct input the production executor reports index
`i` and the frozen executor reports `i - vstart`.
Stage-by-stage checks for `vslide*`, `vrgather*` and `vcompress.vm`
use independent age-two capture of `v0`, `vs1` and `vs2`, two-stage
barrel shifter and staging buffer invariants, the same writeback
checks and strictly earlier completion. The reference independently
decodes slide direction, one-element slides, scalar and immediate
gathers and the 16-bit indices of `vrgatherei16.vv` at acceptance.

Group products (including MACs, dots and widening forms)
check decode, beat bounds, register addressing, active elements, occupancy,
progress and absence of false forwarding. They do not compare final
enabled data. The product check covers a full 64-byte beat at VLEN 512.
With eight lanes the reference uses `vmulh` to schedule the signed
inputs of `vsmul`. A separate tracker checks the original instruction,
the fractional tag and the write cycle for saturation.

For integer reductions the checker verifies control, addressing,
byte enables, destination tags and local `vec_red_unit` arithmetic.
`vec_int_red_equiv` (`{gold,dut}{128,256,512}_prove` and
`v{128,256,512}_cover`, 600 seconds except 780 for `dut512_prove` and
840 for `v512_cover`,
`vec_int_red_equiv_formal.sv`)
keeps `gold.u_red`, `dut.u_red`, `gold.o_wdata`, and `dut.o_wdata` completely
concrete and uncut over the same legal integer reduction input domain and a
common architectural VRF snapshot indexed by the two-cycle registered
`o_raddr`. The VLEN 512 DUT induction admits arbitrary source data at
each return. It checks the register address, beat number and half
independently, saves the even response in the reference, checks the
whole saved register and takes its upper half on the odd beat with
unrelated data on the live port. This includes responses from any fixed
snapshot. The joint covers retain the common snapshot.
The harness checks the reducer input word and activity on every valid
beat and the seed on the first beat. The DUT uses up to four reduction
lanes even when it has eight multiply lanes. The proof and covers give
the idle multipliers independent arbitrary results through their packed
return buses. The reduction feed, accumulator and writeback use the
executor logic throughout.
Both sides independently track the seed, mask, active elements, tree
stages, early exit, accumulator and truncation. The checks include
width extension and associativity over identical active elements, mask
retention under noise, and comparison of `u_red.o_acc`, `o_wdata` and
enabled bytes against the RVV 1.0 reference at return.
The other executor checks cover `u_crypto_exec` (`crypto_exec{128,256,512}_prove`,
600-second allowance, `vec_crypto_exec_lockstep.svh`, discharging `u_aes` /
`g_aes_hi.u_aes_hi`, `u_ghash` / `g_ghash_hi.u_ghash_hi`, and `u_sha` via
`vec_aes_group_equiv`, `vec_ghash_karatsuba_equiv`, and
`vec_sha2_dual32_equiv`), and `gen_lanes[*].u_lane`
(`vec_int_lane_opt_equiv`). The standalone integer and crypto checks
drive independent read data before age two. The subsequent shared data
can vary between cycles. The crypto monitor delays the symbolic AES result by two
cycles for gold, checks both intermediate registers and compares the launch
pins directly. It computes aliases on unused AES ports from gold tags.
The standalone AES proof aligns the two-stage core with the four-stage
reference by registering the monitor input and output once each.
Because `engine*_prove` leaves the abstracted `u_int_exec`
completion schedule symbolic on a shared done strobe, it verifies
`vec_engine`'s VRF routing, mutual exclusion, and writeback forwarding for any
common symbolic completion latency. Unreachable compare-mask accumulator `mres_q` takes
independent unconstrained inputs on gold and DUT. Production instantiates
`vec_engine` with `SPLIT_ISSUE=1`. The `caller*_r1_prove` tasks cover the
two-lane option at all three widths. Four-lane execution has separate
[FP checks](#local-fp-lane-checks). The `vec_crypto_bypass` proof
covers streamed crypto pairs through the production queue, and
the separate `vec_fixed_packed` induction checks the `STREAM_ISSUE=1`
packed arithmetic transaction boundary.

The 164-frame lane covers use concrete arithmetic. One program fills
the widening slots, resets, exercises signaling NaNs and wide B,
then launches direct FP16 arithmetic at 36 and widening conversion
at 44. For both of these launches, the cover compares the earlier result
and its flags with the reference return. The general cover has a 2640 s
limit. A second program covers consecutive actual returns for every
ordered pair of fixed latencies A and B in {4, 6, 8, 9, 10, 11} with
A ≥ B. The second launch must be A − B + 1 clocks after the first.
These 21 pairs describe the standalone interface. The executor imposes
additional instruction and ownership constraints. The covers include
an e16 add at 6 returning `4200/00` at 15 and a widening conversion
at 12 returning `7fc00000/10` at 16. Both would return at 23 in the
frozen lane. Other witnesses put NV on the first result, reset after
the current return and reach each divider width. There are 58 general
and 57 specialized goals. The separate 48-frame executor cover reaches
20 goals at VLEN 256. These include both lanes for all eight kinds,
divider reuse on each lane at the unit response, a saved peer at
two-tag retirement and the held add-to-conversion transition.

Run `python3 tests/fp_area_mutations.py` to check the negative control
inventory. After the positive proofs and covers, run
`./scripts/frost.py run python3 tests/fp_area_mutations.py --run all --out fp-area-traces`
in a clean checkout. Each case stages a private copy, requires a passing
baseline BMC and applies a single mutation. Integer replays use the
single-transaction checker with concrete products. The high-half carry
replay continues past the first selector mismatch to require the original
delayed-output failure as well. The mutant must fail the named
assertion and produce a nonempty Yosys witness. Both runs use the same
depth, inputs and solver. The short replays include reset, launch and the
observation edge. The two scalar divider probes check exponent-bias capture in
`UNPACK` and the zero-trial digit selector. The ordered reduction checks the first feedback sample.
The iterative vector tests use half precision for the shortest witness,
including an exact 1/1 quotient for the mixed-format ready check. The scalar engine, divider, GHASH,
integer writeback and crypto probes use directed inputs. In addition to
the AES issue interlock, `aes-early-data` checks the selected operand
by suppressing a live match on the two-clock path. Widening probes
reuse the lane cover sequence. CI runs all six lane replays, including
`wide-b` and `wide-nv`, through `test_vec_fp_lane_mutations.py`. The `adjacent-flags`, `adjacent-merge`,
`adjacent-width` and `adjacent-hold` replays require the same two live
selector entries. They move invalid in either direction, use the next
width to box the add or hold stale data through the add. Each checks
the isolated result and flags with concrete arithmetic. Lane, insert,
scan and ordered replays use BTOR for witness capture. The FP16 integer conversion probe uses RNE
`FCVT.H.W(65584)` to trigger the value comparison at overflow. These
stimulus choices apply to the private diagnostic copies.
Review the trace for the intended trigger. Use a fresh directory for each run.

- `vec_f2i_multi_equiv` — vec_f2i native reference bank, delayed width ownership, mixed formats and all flags.
- `vec_i2f_multi_equiv` — vec_i2f native reference bank, delayed width ownership, mixed formats and all flags.
- `vec_fp_misc_multi_equiv` — vec_fp_misc native reference bank, delayed width ownership, mixed formats and all flags.
- `vec_fdivsqrt_multi_equiv` — Decoupled radix-4 `vec_fdivsqrt_multi` unit proof against an arithmetic oracle (3/7/exact-rem/13-20-34 schedules, flags and per-format ready prediction).
- `vec_fp_estimate_multi_equiv` — Four-stage pipelined vec_fp_estimate_multi IEEE-754/RVV equivalence, o_fmt pipeline and ready contract.
- `vec_int_lane_opt_equiv` — All three integer lane output ports after fill, including default rotate and narrow packing.
- `vec_mask_bit_equiv` — Scalar `vec_mask_bit` versus SEW64 `vec_mask_unit`, plus full 64-bit packed `vec_mask_unit` across `SEW8/16/32/64`, all five mask operations, reseeds, and multi-beat carries against a per-element RVV 1.0 reference.
- `vec_int_red_equiv` — Wide integer reduction equivalence for every VRF snapshot, including early exit and VLEN 512 halves with arbitrary source returns.
- `vec_aes_group_equiv` — AES substitution, schedule, column transforms and two-stage ownership for every round encoding.
- `vec_ghash_karatsuba_equiv` — Full carry-less products, Karatsuba before folding and both four- and five-stage return streams.
- `vec_sha2_dual32_equiv` — Dual-128b packed SHA-256 carry-cut arithmetic and SHA-512 equivalence across both input-register modes.
- `fp_div_unit_opt_equiv` — Scalar radix-16 divider digit zero, exponent capture, kills and completed results in single and double precision, excluding `FSQRT`, half precision, `pow2_div_hit` and `rem_zero_exit`.
- `fp_engine_area_equiv` — Real FP engine and shims, both pipeline and launch-squash settings, kills, wake and FIFO, excluding half-precision arithmetic, fast-path FP-to-integer / normal FP-to-FP conversions, `PIPE=1` `FSQRT`, `SHIM=1, PIPE=1` fast scalar FP operations (verified bit-exact in `fp_shim_fast_pipe_equiv`), and `SHIM=1, PIPE=1` divider early-out exits (`pow2_div_hit` and `rem_zero_exit`).
- `vec_fp_lane_caller` — Executor lane widths, disjoint divide and root reservations and ordered retirement.
- `vec_fp_lane_dead_ff_equiv` — Widener invalid lemma, isolated FP transactions in mixed streams, two-lane caller checks at both VRF latencies, integer and crypto control, and engine routing with shared completion and enabled writes. Caller and engine comparisons exclude estimates, divide and square root.
- `fp16_fma_fold_equiv` — FP16 through the shared multiply-add pipeline versus `vec_fma`, FP16 in its scalar configuration versus the vector one, and unchanged FP32 and FP64 results in both.
- `vec_f2f_widen_equiv` — One-stage FP16-to-FP32 and FP32-to-FP64 widening versus the `vec_f2f` converters.
- `vec_ordered_sum_equiv` checks the shared ordered-sum conversion, request timing and invalid flag against one converter per format. For each of FP16, FP32 and FP64, two adders with unrelated initial state share reset and the first request. The result, flags and valid at its return age must agree even with independent later operands, rounding modes and valid inputs. The FP16 ordered-adder tasks (`add16_*`, `fp16_pipe_*`) are local-only; FP32 and FP64 run in CI.

The half FMA and widening comparisons rely on `fp16_fma_fold_equiv` and
`vec_f2f_widen_equiv`. The frozen reference lane
keeps a separate 15-stage FP16 `vec_fma` and nine-register widening converters.
Direct FP16 multiply-add launches into the shared seven-stage pipeline on the
same accept edge as the reference unit and returns eight cycles earlier.
Widening arithmetic and widening `vfwcvt.f.f` read the entry register directly
into `vec_f2f_widen` beside stage 0 and return seven cycles earlier than the
frozen reference. The lane checks align these skewed results and flags
on the accepted domain described above. `vec_ordered_sum_equiv` checks
one request over 16 frames, with held inputs during widening.
The reference uses the original five-register FP64 adder. The comparison saves the earlier result and flags,
including any invalid exception raised during conversion.

`fp16_fma_fold_equiv` has five parts. `half` follows one FP16 operation of any
kind, rounding mode and operands through both units. It replaces the significand
products with arbitrary values, equal on both sides, that satisfy the bounds
`product` proves for the real multipliers. `wide` and `scalar` start from an
arbitrary state and show that each of the seven stages, given equal inputs,
leaves FP32 and FP64 in the vector pipeline and in the scalar one as they were
before FP16. `scalar_fp16` shows in the same way that each stage of the scalar
pipeline treats an FP16 operation on register values, boxed or not, as the
vector configuration treats it on the lane's elements.

Each stage check has its own reference and implementation registers. The
first check constrains the launch format. The other six check the format
of the operation in the selected register, with a free half selector and
scalar opcode at the input. The `half-tail-format` and `wide-tail-format`
negative controls flip a result bit when the incoming format differs from
the one in the last arithmetic stage. Both must fail the result comparison.

The FP engine, widener and KIND 3 and 4 comparisons pin the four BF16
switches to zero. The standalone lanes and `vec_fp_lane_caller` enable
scalar and vector BF16 conversion and BF16 MAC, with rolling disabled.
The scalar reference predates half-precision arithmetic and uses an
iterative shifter for finite FP-to-integer and normal FP-to-FP
conversions. `fp_engine_area_equiv` excludes those launches while
retaining special operands, `FCVTMOD.W.D` and subnormal conversions.
The standalone vector lanes use an earlier lane reference. The caller
and engine checks have the different scopes described above.

Scalar `cpu_ooo` proofs that disable the vector unit also pin the three vector
BF16 switches to `0` and leave `FROST_ZFBFMIN` at the package default (`1`).

These are qualification targets. Collect passing time and peak-memory records before enabling result reuse or parallel workers.

## Optional BF16 configurations

Core and vector serial 3 runs `bf16_walk_v256` and both `vec_pair_bf16`
covers. Vector and floating-point 5 runs `bf16_owners_v256`. Both the
walk and owner checks have `rolling` and `stress` profiles with a bounded
check, an induction and a real-lane cover. CI also runs the connected
`bf16_ports_prove` and `bf16_alloc_prove` tasks. The connected startup
and cover searches stay local.

At VLEN 256, `bf16_ports_bmc` checks all 30 allocation, retirement and
port assertions for 6 frames from initial reset with the cache response
rules in force. This tests startup. It does not establish that a BF16
operation reaches retirement. `bf16_ports_prove` uses PDR to prove three
of these properties at all depths. At most one client reads the shared
port, each read has its grant, and the registered queue push matches
the preceding arithmetic commit. The proof keeps the port arbiter, the
reset flag, the push register and the two sampling registers. Other flops
can change arbitrarily and the two cache response assumptions are removed.
`bf16_alloc_prove` uses PDR for three more assertions. A BF16
arithmetic allocation requires both a ready legality result and a valid
type tracker. A fetch fault excludes arithmetic allocation. This proof
keeps the initial reset, the decode and queue registers in the selected
logic, and the two decoded-queue memories. Before memory mapping, it
lets the other flip-flop outputs vary each cycle. Neither cache response
assumption is used. The remaining 24 assertions have a six-frame
formal bound in this configuration. The local Cocotb program
`vec_bf16_test_rolling_v256` also checks all 30 assertions in simulation,
including eight pairs of MACs interleaved with loads and stores.
`bf16_ports_cover` searches for retirement and trap witnesses through
192 frames.

CI runs three fast BF16 tasks in Vector and floating-point 4,
`bf16_mac_pipe` (`prove`, `cover`) and `bf16_mac_arith` (`sum_bmc`).
The specialized lane induction checks the nine-clock BF16 service
including both ready signals, bubbles, arbitrary conversion widths
and reset. Its covers include a full pipeline and a switch from a
single-precision operation to conversion. `bf16_lane_timing` retains
the focused proof and cover for local use.
The full decode matrix and baseline-executor comparison are local targets.
Each of the twelve decoder profiles uses four-step induction and an
eight-frame cover on the same inputs. Local and registered dispatch
retain their separate one-frame checks.
Run them with `./scripts/frost.py formal --target bf16_decode_equiv` and
`./scripts/frost.py formal --target bf16_off_equiv`. Each task list gives
the profiles, engines and depths. SBY has
2,400 seconds per BF16 task by default. The stress cover of
`bf16_walk_v256` allows 2,640 seconds in SBY. The local CPU port BMC
allows 1,080 seconds. The port and allocation proofs allow 900 and
1,200 seconds respectively. The runner allows 30 more seconds for
engine shutdown and the final status and timing summary (`bf16_lane_timing`
uses 600 seconds for both limits, and `vec_pair_bf16` uses 7,200 seconds for
both limits). A timeout leaves the task unresolved.

| Target | Scope |
| --- | --- |
| `bf16_decode_equiv` | Both decoders, all words, independent intervals at three vector lengths, local and registered dispatch, CPU allocation through trap or retirement |
| `bf16_off_equiv` | Baseline instruction and restart tables, scalar engine and two-lane executor. A list of legal scalar format-H encodings excludes the Zfh and Zfa words that the frozen decoder rejects. Reserved H words and disabled BF16 conversions remain in the decoder legality comparison. For `xperm4` and `xperm8` the decoder check requires the frozen copy to reject the word and the current copy to select the matching XPERM operation. Scalar engine starts exclude XPERM and the accelerated finite FP-to-integer and normal-range FP-to-FP conversions, while retaining special operands, `FCVTMOD.W.D` and subnormal conversions. Each enabled profile excludes its legal BF16 additions on offers, prepared candidates and starts. The explicit off profile sets all four BF16 switches to zero. The `absent` profile uses the default-on BF16 extensions and excludes their encodings like the explicit enabled profiles. The one-frame checks compare combinational behavior. The sequential comparison uses paired registers in induction. The frozen executor comparison excludes divide and square root because the reference consumes the first returning lane. The inductions pair shared registers and check the baseline return stage against the preceding lane return. |
| `bf16_off_control` | Registered two-lane tag head, queue pointers and empty split-return buffer under non-iterative offers |
| `bf16_convert_equiv` | Exact widening, independent precision and tininess rounding, low-bit residue classes, default (`EXTRA_PIPE = 4`) and zero-pad (`EXTRA_PIPE = 0`) standalone converters, scalar boxing, 4-cycle scalar latency and cancellation on kill with both scalar engine specializations |
| `bf16_mac_equiv` | BF16 multiply-adds on the lane's direct path: operands, result, flags, fixed latency and contention with the older widening path |
| `bf16_mac_pipe` | A single-precision multiply-add's answer from the lane's pipeline depends only on its own operands and rounding mode, whatever single- and double-precision operations surround it |
| `bf16_mac_arith` | The lane's multiply-add pipeline against an exact integer sum, for all BF16 factors and all single-precision addends |
| `bf16_lane_timing` | The lane accepts a conversion or single-precision multiply-add every clock and returns it nine clocks later unless reset. The mixed cover requires nine consecutive launches ending in a multiply-add and an accepted conversion on the next edge |
| `bf16_walk_v256` | Registered reads, alias snapshots, active pairs, byte scatter and ordinary or rolling group changes at m4 |
| `bf16_owners_v256` | Registered queue lookahead, write debt, FIFO, both owners, flags, recycling and the connected CPU port checks |
| `vec_fp_modes` | FP executor with shared read ports and read-ahead enabled: at most one mode (`dot_pair`, `roll`, `bf_roll`) redirects the register addresses |
| `vec_pair_bf16` | The harness of `vec_pair_walk` with BF16, port sharing, and read-ahead enabled. An FP instruction that shares the read ports comes before (`pair_first_bmc`) or after (`pair_last_bmc`) BF16 and non-BF16 FP instructions that read ahead. |

The execution harness uses an uninitialized byte image with synchronous
old-data reads and applies W0 even at reset. The stress safety checks permit
an arbitrary stalled beat or missing rolling token. The ordinary and rolling
partitions retain production control. The CPU partitions constrain external
cached read responses to requested IDs and require stability while stalled.
No fairness or eventual completion is assumed. Inspect assertion, assumption
and cover counts and review counterexamples separately for each partition.
A bounded result or a reached cover alone does not establish induction.
The integer model uses 524-bit terms in units of 2^-266. It is independent
of the sampled C library comparison.

The `bmc` and `prove` tasks of `bf16_mac_equiv` take the lane's own
pipeline as their reference. They show that every direct operation enters
it with its operands and rounding mode unchanged, and that the lane returns
the pipeline's answer nine clocks after it accepts the operation. `bmc1` and
`cover` build a second pipeline and the integer model beside the lane, but
neither proves a returned result against the model. `bmc1` runs only the
first step, in reset, so it checks the reported latency and the range of the
product exponent, not a result. `cover` looks for twelve cases, and its
result checks hold only along the traces that reach them.

`bf16_mac_pipe` shows that the answer to a single-precision fused
multiply-add depends only on its own operands and rounding mode, whatever
single- and double-precision operations surround it. `bf16_mac_arith`
compares the pipeline with the integer model. Both build the pipeline with
FP16 (`ENABLE_FP16`), as the lanes do, and hold `i_half` low. Neither covers
FP16 operations beside a multiply-add, and `bf16_mac_equiv` offers its lane
none: it asserts that no FP16 operation is in flight.

`bf16_mac_arith` splits the comparison by exponent. The `place`, `sum`,
`round` and `tail` tasks show that a 66-bit sum gives the same answers as the
524-bit one. The `align` tasks compare the pipeline with the 66-bit sum at
each of the 257 alignments of the addend.

`bf16_walk_v256` and `bf16_owners_v256` select two lanes explicitly to
exercise the dedicated BF16 read-ahead. This includes the rolling and
stress tasks. Both harnesses prove that the general read-ahead stays
inactive, including its retry bit. A stale retry could restart general
reads on the next address cycle.
At the four-lane default, the general read-ahead can handle
BF16 widening and multiply-accumulate. The BF16 pair witnesses distinguish
these swaps from the non-BF16 swaps by the instruction in flight.

The safety tasks of both walk targets keep one 32-bit
word of the register file, at an arbitrary place, and the mask bits in `v0`.
Every other read returns arbitrary data. `bf16_lane_stub.sv` stands in for
the lanes: its results are arbitrary, nine clocks after each launch.
`specialized_prove` checks this timing for the real lane. The walk harness starts
with a reset and queues only legal commands, so these tasks assume nothing.
The invariants in `bf16_walk_state.svh` make the checks inductive in two
steps, and the same tasks prove them. The covers use the real lanes and the
whole register file, and assume that their driver offers only legal commands.

The `ordinary`, `rolling`, `stress` and `unregistered` `bmc` tasks of the two
targets search only the first six clocks, from reset, to keep them short; the
matching `prove` tasks check the same assertions on every clock.
Ordinary tests explicitly disable both read-aheads. The general one
can handle widening when only the BF16 one is off. The rolling and
stress tasks leave general FP read-ahead enabled. Prove the phase
registers agree and the general enables cannot overwrite a BF16
snapshot. The sum instruction bit is meaningful while busy. Check
the sum request and accumulator even between commands.

The inductions of `bf16_off_equiv` compare the paired registers of both
copies. For the baseline executor's extra return stage they compare its
valid bit and captured payload with the preceding lane return and tag.
The output checks compare both executors on the same clock. A register
without a reset has no defined value after one, so these tasks compare
runs in which both copies leave the first reset
with the same such values. They also assume that neither lane's `kind_q`
holds 7, the BF16 conversions, in that first state. `kind_q` has no reset and
is written only when a lane accepts an operation, so a lane can leave reset
holding 7, and these proofs do not cover such a run. It is not a lane fault:
the result mux marks a kind 7 result valid only when the BF16 converter
returns one, and a build without the converter never does.

The single-frame tasks leave the registers without a reset independent. They
check only combinational outputs at the first step, in reset, so they give no
guarantee about later clocks from independent power-up values.

The reference lanes of the inductions are a copy of the current lane without
its BF16 additions, `bf16_reference/current_vec_fp_lane.sv`. The other tasks
keep the frozen lane, whose separate FP16 unit answers a widening operation
at SEW=8 differently from the shared pipeline. Dispatch rejects that reserved
form, but this harness offers it.

`vec_fp_modes` leaves every input free, including the lane results and the
grants, and assumes two facts about the caller. An instruction arrives only
when the executor is ready, and only the forms that `vec_unit` allows share
the ports. The address checks keep the same restrictions on the
instruction while it waits to rebuild a stalled read. `vec_pair_bf16`
checks both assumptions for its programs.

The `vec_pair_bf16` covers use fixed six-instruction programs in the two
orders. `pair_first_cover` has 104 frames and `pair_last_cover` has 156.
Each task must reach all nine covers. Its original program must show
a join with a packed dot and both kinds of read-ahead. The additional program exercises write contention.

Both tasks can select the same second sequence at reset. Two more dots
after a paired FMA force a deferred FP write (`c_deferred`), which
neither original program reaches. Another FMA reads ahead after the
pair releases the ports (`c_ahead_after_join`), which the last-pair
program also misses. A BF16 MAC runs last. Undefined values remain
free. The two BMC tasks vary the programs within the original
families and check 104 frames. The lane model uses 9 cycles for BF16
and FMA, 10 for integer conversion and 11 for widening multiply.

The script sets one Yosys thread for every task. With multiple threads, `opt_clean` of Yosys 0.70 can remove write ports
that are in use, changing the design under test.

```bash
./scripts/frost.py formal --target vec_pair_bf16
```

The single-owner driver can reset on cycle 18, or also on cycle 17
with unregistered reads. Removing a read stage advances the first
four-beat burst and its last return by one cycle. The reset cover
requires a write and a return on that same edge.

The three executor owner covers use a 192-frame witness driver. Short MACs
exercise both owners, a blocked destination and slot reuse on W0.
For the flag witness the first MAC starts with 1 in v8 and 0 in v0.
The scalar signaling NaN must raise invalid with both owners occupied.
This is part of that cover goal. The initial register file stays free.
After reset a full group fills the tag ring and a disjoint successor wraps it.
The last reset overlaps a return and a write. Only the stress cover schedules
the two free stress inputs at the first rolling swap of the full group.
It checks that both sources are `$anyseq` before driving them. Separate
scenario bits allow a stall, a missing token or uninterrupted progress.
The owner safety checks use the original free inputs throughout.

The frozen executor in `bf16_off_equiv` pops a beat on the first return.
Its comparison excludes iterative divide and square root because these
operations permit split returns. The shared assertions in
`bf16_tag_checks.svh` follow this exclusion through decode, check the
empty iterative return buffer and relate the registered head to the
tag array while the FIFO is nonempty. Check the registered presence and
room bits against the count, and forwarding against both presence and
context availability.

The local `bf16_off_control:prove` checks these eleven assertions on the
two-lane executor with the same default feature settings. It requires
only the first reset. Every non-iterative offer can enter, even while
busy. The 24-frame `cover` asks for a launch into an empty queue and a
return with more than one tag present. Induction took 48.629 CPU seconds.
The two witnesses fired at steps 6 and 10 in 203.391 CPU seconds. They
concern the executor interface and give no guarantee of an issue by the CPU.

The full comparison also excludes scalar FP inserts. The frozen executor
snapshots vector registers for them. The direct schedule has its own
`vec_scalar_insert_vstart` transaction check.

The full comparison still requires a matching reference schedule.
An unmasked FP32 add can issue directly from the snapshot while the
frozen executor still needs a separate extraction clock. The frozen
executor also registers the lane results for an extra clock before
packing them. The same-clock comparison of launches and writes is
therefore not a valid equivalence claim for this pair of executors.
The original checks remain available for diagnosis.

Other offers enter whenever the baseline is ready, bypassing CPU restart legality. For example, a reduction with
nonzero `vstart` can skip the initial accumulator load and expose independent
uninitialized values at the serial lane comparison. Consider the dispatch
contract when interpreting failures of this standalone check.

`vec_fp_cmp_stream` is a local 26-frame bounded check with 28-frame
covers at VLEN 128. It tests one compare with a four-clock lane model.
Each element carries a NaN bit, a signaling bit and two magnitude bits.
The bound is six elements at SEW 16 and 32 and four at SEW 64, with
`vstart` at most six. It checks operand swap, active-bit inversion,
mask preservation, NV flags and writeback. It excludes min/max
reductions and does not model full floating-point operands.

## Matrix transfers

`zvvm_decode_equiv` checks instruction acceptance and vector state.
`zvvm_off_equiv` checks disabled logic against frozen references, including
the vector head MMU. With tiles enabled,
`zvvm_vhead_on_v128_stride_prove` and `zvvm_vhead_on_v256_stride_prove`
compare all head outputs for ordinary operations. The only additional input
restriction excludes tile instructions. The induction also proves that the
held instruction, decode entries and active walk stay on ordinary paths.

`zvvm_tile_equiv` compares the controller with the tile coordinate model at
VLEN 128, 256 and 512, including stride spans. The regular selection
includes the VLEN 512 stride decoder. At that width, run
`tile_decode_v512_prove` and `tile_walk_v512_prove` separately for the
other decoder and the walk. Use `tile_cover_redirects` and
`tile_cover_run` for witnesses with the vector length bounded by VLMAX.

`zvvm_v512_matrix` is a local target for VLEN 512 matrix sequencing and
inductive reservation checks. For four VLEN 512 opcodes, the local
56-frame check (`zvvm_mx_v512_bmc`) examines idle outputs after reset,
write bounds and byte enables, write totals and exact cycle latency
independently of accepting a new operation on the same cycle, progress
bounds, flag isolation and accumulator read spacing inferred from
pipeline tags. The 56-frame check allows either accumulator half, LMUL 1, 2, 4 or 8 and
vl = N × LMUL for N from 0 through 16. It checks progress and, on
completion, elapsed cycles and write totals even on immediate reissue.
Short LMUL 8 int8 and int16 operations can finish in time. Full-width
LMUL 8 completion and arithmetic values remain unproved.
Separate covers (`zvvm_mx_v512_cover`) witness 16-column integer and
LMUL 1 BF16 completions, BF16 flags, empty completion, immediate
nonempty reissue, two nonempty completions and reset during work. With
the execution engine blackboxed, depth-2 induction with no assumptions
(`zvvm_unit_v512_hazard_prove`) checks individual reservation conflicts
and exclusions, staged write masks, selected allocation bits and
pending flag reservation from commit through `cpush`, VIQ capture and
retention, pop transfer (including simultaneous push and pop) and busy
ownership while the engine is not idle. The unit induction abstracts the execution engine. The depth-28 cover
task starts at reset with the matrix engine and executor connected. It
allows arbitrary dispatch and retirement inputs and abstracts register
data, memory and other execution units. The solver reaches conflicts on
a tracked tag, wraparound, an unblocked opposite half, simultaneous push
and pop, and a BF16 flag pulse with pending set. This establishes
neither a legal program nor the identity of the instruction that raised
the flags. Simulation exercises the integrated engine. Run
`./scripts/frost.py formal --target zvvm_v512_matrix`.
