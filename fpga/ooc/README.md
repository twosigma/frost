# Coupled out-of-context fixtures

These views isolate timing paths through real FROST modules with registered
input and output banks. They are for comparing two frozen source trees.
Each result covers only its cut, case, stage, constraints and rate. The
regular build, board sources and production file lists never use these
templates. Keep all generated files outside the repository.

## Start with inexpensive checks

Run from the repository root with Python 3.12 or later and Tcl 8.6.

```bash
./scripts/frost.py doctor
./scripts/frost.py run python3 -B -m pytest -q fpga/ooc/tests
./scripts/frost.py run python3 -B fpga/ooc/views.py lint --root .
./scripts/frost.py run python3 -B fpga/ooc/views.py lint --root . --all
python3 -B fpga/ooc/views.py matrix
python3 -B fpga/ooc/views.py edges
```

The short lint command covers eight primary views and the two focused views
at divisor 1. The full sweep covers 33 shapes at divisor 2 followed by the
same 33 at divisor 1, then the focused views at both rates.
Each comparison therefore needs 132 side builds and at least 264 native
invocations before adding feature controls, calibration or further reopens.
The periods are 6.206060606 ns and 3.103030303 ns respectively. Each rate
requires its own synthesis, optimization, checkpoints and independent
verification. Never change the clock on an existing checkpoint to infer
the result at another rate.

| ID | Boundary and principal controls | Historical families / pins |
|---|---|---:|
| 1 | IMMU and two fetch providers, modeled PC, registered or `--trap`, DDR 30 or 31 | 5 / 111 |
| 2 | CPU with external fetch peers, IF, PD, dispatch and retirement | 26 / 363 |
| 3 | Hart with real fetch return and memory feedback, DDR 30 or 31, optional `--strict` | 42 / 584 |
| 4 | CPU and cache hierarchy, `--misses` 1, 2, 3, 4 or 8 and `--beat` 32 or 64 | 43 / 600 |
| 5 | CPU, vector memory, modeled line reset and cluster, `--width` 128, 256 or 512 | 27 / 379 |
| 6 | Vector execution, issue, FP and VRF, same widths, `--cached-tier` 0 or 1, floating-point options | 7 / 71 |
| 7 | Platform, interconnect, memories and peripherals, independent `--split`, `--dual` and `--por` switches | 43 / 600 per mode |
| 8 | Fetch tier with its PC: IF, fetch owner and both fetch providers, DDR 30 or 31 | none, discovery only |
| 9 | Data request router and L1D, DDR 30 or 31 | none, discovery only |

h1 has 110 modeled PC routes and a destination-only Normal ready pin.
The other 179 fetch references lie outside this cut. The full 290 require
the enclosing hart. IF drain, PD packet enable and RAS checkpointing
are parallel consumers of control. Follow the actual queue push and
registered stop signal for the return path. Open claims earn no credit.

The two h1 next-valid outputs each capture their own provider expression
on every rising edge, including clear edges. PC enable, PC data and stall
come from independent input banks. With 80-bit metadata the registered
shell at DDR 30 has 31/40 data ports and 735/1033 bits in/out. The trap shape
has 32/39 and 736/1029. Both 86-bit variants add 12 output bits. DDR 31 adds
one bit to each fetch-request address on receivers with the 2 GiB Svpbmt
alias. h1 exercises steering. Branch pairing itself requires an enclosing
consumer.

Receivers with per-engine probe reply keys expose one extra registered
output on h3 and h9 and one extra registered input on h5. Each bank carries
eight copies of the transaction ID and sector address. The bank has 264
bits at DDR 30 and 272 at DDR 31 with the 2 GiB alias. Earlier receivers
keep their original ports.

## Focused views

h8 and h9 cover cuts that the paired matrix does not isolate. `edges` and
`matrix` without `--id` leave them out. They have no historical families, and
`bind` refuses their discovery directories, so their results are diagnostic.

* `--id 8` (`h8_fetch_pc`) joins the real `if_stage`, with its PC controller,
  IMMU, branch predictors (the fast BTB at its default 256 entries) and parcel
  queue, to the fetch owner and both fetch providers. A path from the
  translation key or the address space ID through the providers into the PC
  registers stays inside one design. The page-table walker, the back end and the
  line memories are registered banks. It renders only a receiver whose `if_stage`
  has the Debug Mode input (`i_debug_mode`). It accepts `--keys` and `--pairing`.
  With the 2 GiB alias, four backing targets and two fetch requests each gain
  one output bit. The indirect predictor keeps the same target width for
  both memory maps.
* `--id 9` (`h9_l1d`) joins the data request router to the L1D with the
  default geometry of `frost.sv`, so a store reaches the lookup through the
  router's strobe and address selects. The queue, atomic, load and coherence
  sides are registered banks, and neither the core nor the L2 is built. It
  accepts `--probe` and `--overlap`. The L1D's read ready is the router's.
  `cpu_ooo` also holds it during a fixed-latency vector read, which cannot
  occur with `VARIABLE_UNCACHED`.

Both templates repeat wiring and parameter values that `frost_hart` and
`cpu_ooo` state inline. `lint` and `plan` check these against the sources and
stop with `differs from its source` until the template is updated. The
sources' conditionals are read as the view's synthesis reads them, with
`SYNTHESIS` and the view's defines set.

* h8: the fetch selection block and assignments in `frost_hart`, its two
  provider instances, the signals `frost_hart` and `cpu_ooo` wire to
  `if_stage`, the parameters of `if_stage` and the F1 bypass setting, and the
  fetch read-cache settings from `frost.sv` down to `frost_hart`.
* h9: the request-side statements in `frost_hart` and `cpu_ooo`, and the
  parameters of the router and the L1D through each instance from `frost.sv`.

Nothing else is compared. In particular, the signal path from the router's
ports to the L1D's is not, so review the h9 template when that wiring changes.

Comments and strings are read as such, so a directive or statement written
inside one does not count. Macros are not expanded, definitions in other `.sv`
files are not seen, and the headers under `hw/rtl` are only searched for the
macros they define or undefine. The check also stops at text that it cannot
read reliably, in the sources and in those headers:

* a conditional on one of those header macros, and `undefineall`
* a macro name that is not a simple identifier, text after a conditional
  directive or `undef` on its line, and an `else` or `elsif` after a
  conditional's `else`
* a directive inside a definition, and parentheses inside its formal arguments
* a `translate_off`, `synthesis_off` or `synthesis off` comment, since synthesis
  skips the code after it
* an unterminated string or block comment, a string in three quotes, macro
  quotes, and a backslash outside a comment or string that does not end its
  line, as in an escaped identifier

`fetch_pc_paths.tcl` reports how `u_immu/key_va_q[14:12]` reaches the PC
register and the registers loaded beside it, with logic levels and timing
margin. It reads a checkpoint of h8 or of the full design without changing
it, and writes only the report, which must not exist yet. Run as the script
of a batch session, it needs a `.dcp` argument and fails without one. In a Tcl
or GUI session, or sourced by another script, it only defines
`fetch_pc_paths::report`.

```bash
vivado -mode batch -source fpga/ooc/fetch_pc_paths.tcl \
    -tclargs mapped.dcp report.txt
```

## Select and freeze a receiver

`matrix` emits one JSON object per base shape. Use `--id N` and the same
flags with `lint` or `matrix` to select a single case. Add `--controls`
to an individual shape to expand the supported feature combinations.
`edges` emits the required parent/candidate role pairs and both shapes
in rate order. Resolve roles to actual full Git revisions before dispatch.
Keep admitted source changes, tests-only revisions, port, recovery
experiments, selected recovery and subsequent landing deltas distinct.

* Omitted settings select the source defaults. Unsupported settings fail.
  A fixed single-key implementation accepts no override. On supporting
  sources compare `--keys 1`, `--keys 2` and the default. Use
  `ignored-option` on a supporting tree for the deliberate missing override.
* Three physical data identities and one instruction identity remain fixed.
  Cross `--fill 0|3|6` with `--cross 0|1` on h4, h5 and h7. Zero selects
  the previous room test. Exercise `--any-free 0|1` separately.
* Compare `--overlap 0` with the default on each supporting cache shape.
  One miss serializes naturally. Both `--pairing 0|1` use 86-bit metadata.
  On h3, h4, h7 and h9 compare `--probe 0|1|2` (off, observe, answer) and the
  untouched supported default. A missing feature is a separate state.
* On h2 through h7, `--zvvm-state 0|1`, `--zvvm-tile 0|1`,
  `--zvvm-int 0|1` and `--zvvm-bf16 0|1` select the upper fields and three
  datapaths on sources that implement them. By default the three datapaths
  are enabled at widths 128, 256 and 512. The plan
  records both the request and the resolved values. Any enabled datapath
  enables state. Set all four to zero to compare against base vector state.
* h6 selects vector floating-point options. Omitted options use the source defaults.
  `--rolling 0|1`, `--dot-pair 0|1`, `--bf16 0|1|2` (off, vector conversions,
  conversions with multiply-accumulate) and `--bf16-rolling 0|1`. FP rolling
  and pairing accept widths 256 and 512. BF16 rolling accepts those widths
  with `--bf16 1` or `2`.
  A source that does not read an option's macros rejects it: `--dot-pair`
  needs RTL that reads `FROST_DOT_FP_PAIR`. The lint stage checks that a
  requested option takes effect in the executor. `--controls` does not cross
  these options, but it can be combined with them. A stage records an option
  only when the case requests it, so earlier stages stay valid.
* `--rvy 0|2` selects the capability build on current sources. The default
  OOC projection (0) omits both RVY defines. Value 2 sets `FROST_RVY=1`
  and `FROST_RVY_HYBRID=1`. RVY-enabled views h2–h5 and h9 expose
  capability data and tag-clear ports. In h1 and h8, fetch steering uses the
  IMMU's cacheability output. The cacheability outputs in h2 and h5 and the CPU
  AXI idle output in h7 are outside those cuts. Hybrid builds expose extra
  inputs in h6 and h8. Package-sized debug, register and coherence ports widen
  when RVY is enabled. When omitted or 0, those new
  unconditional module ports are tied off or left open at the shell boundary.
* `interfaces.lock` binds normalized declarations, packages, includes,
  list order and the templates. Use `headers` to inspect a new receiver.
  Normalization treats comments as whitespace and preserves comment markers
  inside quoted strings. The staged package supplies the return-stack depth
  used to validate the plan's packed port widths.
  Review new declarations, ties, fields and changed consumers before
  accepting a separate `--lock`. Never update the lock from a failed run.
  h1 reads five files, h2–6, h8 and h9 expand `cpu_top.f`, and h7 expands
  `frost.f`.
  Preserve first occurrence and the cache include directory. The reset
  hold dependency adds one file to h7. The page filter enters through
  `coherence_home.f` between the read stream and L1D. When `vec_unit`
  has the vector event output, h6 samples it as the CPU transport
  register does, so synthesis keeps the observer.
* The lint stage alone uses the repository Slang frontend, Xilinx stubs,
  the additional clock declaration and elaboration checks on active owners.
  It checks the sampled bit totals against the selected DDR aperture and
  the staged package. The projection recognizes literal enables and the
  default PMA address comparisons, including the capacity condition that
  selects bit 32. Slang checks the effective widths independently.
  An enabled 2 GiB Svpbmt alias adds one bit per physical
  address, including those in coherence packets and predictor targets. The DDR AXI
  addresses in h7 grow by one bit for DDR 31 on every receiver.
  The native stage uses the actual primitives. The only source edits are
  explicit staged overrides in `Case.edit`. Each requires a unique anchor
  and records the diff and both hashes.

For example, prepare a discovery directory without invoking Vivado.

```bash
base=$(mktemp -d)
out="$base/h3-div1"
python3 -B fpga/ooc/views.py plan --id 3 --div 1 --root . \
    --revision "$(git rev-parse HEAD)" --role main --side parent \
    --comparison observer --out "$out"
```

Use clean receiver inputs and a new absolute output path containing
`hN-divD`. Record the printed SHA-256 independently after reviewing the
manifest. Select `--mem DIR` for h7. It must contain the matching
`sw.elf`, `sw.mem`, `sw64.mem` and even/odd images for all eleven
predecode stems. Set `RISCV_PREFIX` for the receiver's GNU objcopy
(default `riscv64-linux-`). The planner rebuilds the low memory words,
pairs little-endian dwords and regenerates each parity image, checking
depth, padding and 20/22-digit sideband words. Only the two width-dependent
sideband files may differ on an approved width change.

The receipt test compares all 24 copied files with the inputs and
reconstructs the first 32,768 instruction words from the even and odd
cold and frontend hot banks. Its sparse program includes the last
instruction row and data-only rows that must stay out of these banks.

Each 32-bit program word must contain eight hex digits, including the last
word of a section. If the final compressed instruction leaves a half-word
such as `BF7D`, supply an ELF with zero padding in the unoccupied upper
two bytes and regenerate the matching images (`0000BF7D`). Preserve the
addresses of subsequent sections. The planner checks the ELF and memory
files independently and never fills partial tokens or gaps.

## Native workflow

Use a licensed host with Vivado 2025.2 SW build 6299465. Each invocation
uses the thread count its plan records, two unless `plan --threads N`
(1 to 8) asked for another. Keep it equal on both sides of a comparison.
It also uses `xcux35-vsva1365-3-e`, rebuilt hierarchy,
AlternateRoutability and Explore. Obtain regular compute admission for
each foreground job separately. Where a shared broker is used, reserve
the first two slots, respect priority, poll every 15 seconds and require
60 GiB plus 20 GiB per start in the previous 30 minutes. Keep the 40 GiB
preflight with a 300-second limit. Apply the 10,800-second tool timeout
and 60-second kill grace after admission. A timeout leaves incomplete
evidence. Keep the broker and launcher outside this tree.

Run the following payload from the fresh stage after admission. Set
`approval` to the independently reviewed **manifest** digest.

```bash
cd "$out"
python3 -B fpga/ooc/views.py inventory --out "$PWD" --approved "$approval"
timeout -k 60s 10800s vivado -mode batch -source flow.tcl -tclargs "$approval"
```

The launcher must capture `console.txt`, `command.txt`, `usage.txt`
and the original integer statuses in `exits.json` under `plan`,
`launcher`, `tool` and `extraction`. Preserve nonzero exits through the
caller, including comparison failures. Never manufacture a zero from a
marker. CLI validation errors exit nonzero. Native Tcl errors exit 1 and
include the Tcl stack. Use fresh stages for every attempt.

Before either action the eight settings lines are format 2, ID, top,
split, dual, POR, divisor and reset-hold capability. All flags, sources
and projections must agree with the typed case. Discovery promotes only
exact bracketed message IDs (`[Synth 8-11241]`, `[Synth 8-6901]`,
`[Synth 8-605]`, and `[Synth 8-324]`) to errors so longer IDs such as
`[Synth 8-6057]` or `[Synth 8-3240]` keep their default severity. Discovery
writes the shell XDC once. All data ports have explicit zero minimum and maximum
delays. Packed structs cross the shell boundary as flat `$bits` vectors,
including their sample registers. The connection to each typed input and
the assignment from each typed output preserve packed bit order. This
keeps the port and sampler names stable when Vivado splits struct fields.

Each snapshot checks the design's `TOP` and exact part. A primary clock
must identify the expected source port and be the only clock on that
port and its net. The I/O audit groups up to 256 paths per query and
matches each endpoint to its own launch, clock, zero delay and edges in
both analyses. Vivado can omit `IS_C_INVERTED` on inferred flip-flops.
The timing report must confirm both edges even when the property is
absent. An explicit inversion value must agree with the expected edge.

h7 derives prog by four from sys, keeps separate tx, rx, free
and tck domains and adds core for split and pcs for dual. The two TDO
outputs use falling edges. Split uses independent equal-period inputs.
The boundary library installs only reviewed crossings, checks effective
bounds, and inventories the four Gray group/bit populations of 16/140,
38/208, 40/344 and 62/412. The two fault and startup request synchronizers
have depth two and startup reply has depth three. The 1G lock path has
a 3 ns bound from the free-clock sample.

Discovery saves synth and mapped checkpoints and reopens the mapped
one before writing `DISCOVERED`. From the repository root run
`views.py seal --out DIR --approved HASH` with the stage manifest digest.
Preserve the returned **receipt** digest. Independently review the literal
maps for each stage before issuing any restricted queries. Prepare a
second empty stage with the following command.

```bash
python3 -B fpga/ooc/views.py bind --discovery "$out" --approved "$receipt" \
    --map "$maps" --dictionary "$dictionary" --archive "$export" \
    --out "$base/verify-h3-div1"
```

Review the new manifest and run the same native payload with its own
approval. Verification opens the two hashed checkpoints separately,
checks saved inventories and maps and writes `COMPLETE` only at the end.
It never installs XDC or invokes optimization. Supply reviewed evidence
before sealing verification. No artifacts may be added after sealing.


## External pin and review records

Keep the historical data, discovered identities and all approvals outside
the source tree. Run the historical checks independently of the tool.

```bash
python3 -B -m fpga.ooc.population "$dictionary" "$export" --controls
```

The frozen dictionary contains headered UTF-8 TSV files `launch.tsv`
(launch ID, relative startpoint) and `capture.tsv` (line, family, launch
ID, relative endpoint, margin, logic delay, net delay, levels, routes,
fanout). Their byte digests are in `population.py`. The 12-field native
export is the separate observation. The join preserves 600 distinct
captures in 43 source/destination families, including two distinct sources
for one destination family. Every line, replica, terminal and printed
field matters. The checker exercises 2,400 row faults, 43 family omissions
and the shared-destination reversal. Do not derive expectations from the
observed winners.

Supply one directory each for `synth` and `mapped`. Each file below is
headerless TSV with a final newline. Use literal object names, zero-based
segment numbers and comma lists without spaces. Use `-` for an empty
through list. An empty file is valid only for an inapplicable table.

| File | Ordered columns |
|---|---|
| history.tsv | Fnn, original line, original clock pin, original capture, claim, max role keys, proof, witness, case ID, stage |
| objects.tsv | binding key, type P/C/N (pin/cell/net), literal name |
| routes.tsv | watch, segment, from binding, ordered through bindings, to binding, launch clock, capture clock |
| roles.tsv | role key, clock pin, driven output, ordered points, sink, launch clock, capture clock, group, max/min, edge pair such as rise-rise, requirement in ns |
| blocks.tsv | block, DUT/IN/OUT/MODEL/RESET |
| pins.tsv | block, S/D (start/destination), clock, P/T (pin/port), literal name, logical bit or replica fold |
| uses.tsv | captured pin, its output, functional branch output, required downstream terminal |
| geometry.tsv | check key, singleton binding, property, expected value |
| issue.tsv | field, index or dash, terminal, live/constant |
| absence.tsv | watch, NO_PATH/PRUNED, proof |
| review.tsv | case ID, stage, role key, logical bit, update, originating request, proof, witness, accepted |
| cache_history.tsv | identity, misses, beat, original/successor/constant/eliminated, evidence (h3/4/7 only) |

Use `same`, `successor`, `merged`, `eliminated` or h1's `outside_cut`
for the history claim. Preserve each new physical copy, its control and
data alternatives and actual next loads. Supply both analyses on related
clocks. Cover every connected pin-to-pin copy in the role map even if it
loses to another source in the same bank. The separate per-source export
must match the exact copy set. Include adjacent live consumers for removed functions. A retained
cell with a dead continuation fails. Cache histories of 137 and 75 pins
retain their own namespaces and shared members. Area bindings use
`area.glue` and disjoint `area.NAME` groups. Named watch keys, active
geometry and mandatory neighbors are defined in the per-view Tcl files.
The verifier times each connected copy, bank, clock pair and unrestricted
destination. It keeps losing alternatives, exact paths, per-pin threshold
sets and ten worst distinct inter-block destinations per launch block.

## Calibration and comparison

Use `calibration --driver FILE --wrapper FILE --revision SHA --role ROLE
--out DIR` for the pinned external reproduction. The roles are `parent`,
`negative` and `corrected`. Use the arguments in `calibration.json` with
the staged driver. Only the negative fixture receives the analysis hook.
It requires both ordered rising-edge PC[50] paths, one ending at cached
tag CE and one at Normal ready D, with finite negative setup margins.
Changed mapping is inconclusive. Preserve the passing parent and corrected
direction separately. Execute `exception_control` only in an isolated
native session on a disposable, digest-checked copy with a proven
competitor. Never save the mutated checkpoint.

Each verification stage root also needs `evidence.json`. Its keys are
`PROOFS` in `pair.py`. Each entry binds a local file by `path` and
`sha256`. The file contains `case`, `check`, `result` equal to `pass`
and nonempty `witnesses`. Supply independently reviewed functional,
cycle, formal, four-state, constraint, storage and diagnostic evidence
for the same immutable inputs. The mutation receipt also carries
`trials` as checked by `check_controls`. Keep baseline, one-change mutant
and exact restoration with the target, surviving competitors, evidence
digests, exits and specific diagnostics. Retain detailed raw records
with their witnesses. A synthetic check alone cannot calibrate a build.

Use `python3 -B -m fpga.ooc.pair schedule.json --full` to check a
predeclared JSON array. Start with the output of `edges`. Retain
`comparison`, `parent_shape` and `shape`. Resolve the role names to
`parent`, `reference` and `candidate` case IDs and assign a unique `id`.
Include `budget` from `policy.LIMITS`, a `changes` object mapping affected
watch prefixes to applicable policies, and `allowed` with two lists of
exact differing field paths relative to the parent and frozen reference.
For a changed physical watch, supply a reviewed `successors` object keyed
by stage, then by parent or reference. Each list entry gives a `candidate`
key (watch, launch clock, capture clock, pin), `predecessors` and an
independently approved `proof` digest. An empty predecessor list denotes
a new watch. Every old alternative must be accounted for. Merged copies
retain the tightest prior margin. Include additional trials and their
attribution controls before launching.

Every view with a vector unit times the executor's two event registers
(`fp.pmu`) when the source has the vector event output. When rolling or
pairing is built, it also times the registers that the option adds
(`rolling.due`, `vector.pair.grant`). The run fails when a requested option's
registers are missing, or when an option that the case turns off still has
them. If only one side of a comparison has these watches, list them in
`successors`. The event registers have no fixed floor. A comparison can add
one in `changes`.

Pass a second JSON file to compare results. Each row has the same `id`
and each of the three sides gives its `root` and receipt `sha256`.
Use the original pricing parent as the reference for active recovery.

Review costs per scope, stage and mode. Keep observations, proposed
exceptions and repair budgets separate. Positive margins must survive
the corresponding watch floors. No storage growth is approved by default.
Record the four-way interaction with `policy.interaction` and the
independent savings check with `policy.recovery`. A passed screen is
limited to the supplied evidence. Missing bindings or receipts leave
the comparison incomplete. A diagnostic repair or a clean OOC result
cannot authorize a hardware release.

## Reset and 1G status constraint scope

In `h7_bus`, `fpga/ooc/reset.tcl` checks connectivity and eight MAC preset pins
per MAC (`u_tx_reset` and `u_rx_reset`, `sync_core` and `sync_req`, two stages
each). When inactive (`oq::install == 0`) it checks connectivity only; when
installed (`oq::install == 1`) it installs `set_false_path -to` across all
eight presets, including `u_tx_reset`. Neither mode establishes TX reset
transport delay, so OOC `h7_bus` results do not certify TX reset timing.

In `fpga/ooc/levels.tcl`, the dual-MAC 1G checks attribute `u_clk_ok_sync`
(two bits) and `u_phy_status_sync` bit 1 to `pcs -> sys`, matching the
PCS-clocked `i_nic_1g_clk_ok_q` input bank in `templates/h7_bus.sv.in`. On
VCU118, `boards/vcu118/vcu118_eth1g.sv` registers `clk_ok_q` on `i_clk_div4`
rather than the PCS clock; reconcile that OOC attribution with endpoint-level
physical evidence before relying on OOC timing for those signals.
