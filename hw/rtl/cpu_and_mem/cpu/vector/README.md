# Ordered floating-point accumulation

`vec_ordered_add` adds a pair of raw FP16, FP32 or FP64 values with one
rounding. FP16 uses three registers for magnitude sorting, alignment and
addition, and combined normalization and rounding/packing. FP32 and FP64 use a separate
normalization register. After alignment, the FP64 adder computes both
carry cases for each of four 14-bit sections and selects the next carry
and sum together. A dependent operation can use the result after three
clocks for FP16 and four for FP32 or FP64. Independent pairs can arrive
each clock. Reset clears the valid pipeline.
Magnitude ordering selects the significands, sign and maximum exponent.
FP64 subtracts the effective exponents in both directions with an extra
bit. A negative difference or one above 63 contributes six ones. The
bitwise AND of the two bounded differences gives the absolute distance
limited to 63. The first register holds that distance. Shifts of 56 or
more collect the entire smaller significand in the sticky bit.
FP16 and FP32 bound both directional distances before selecting with
an effective-exponent comparison and capturing the result in the first
register. Equal effective exponents give zero distance regardless of
the significands' order.

The arithmetic keeps a precision-wide significand plus guard, round and
sticky bits. Opposite-sign cancellation with exponent distance zero or one
has exact alignment. Larger distances permit at most one normalizing left
shift, keeping the jammed bit below the guard. Normalization stops at the
smallest normal exponent: a barrier bit, registered beside the sum, limits the
leading-zero count. Rounding forms the incremented significand, the
incremented exponent and both overflow verdicts beside the rounding decision,
which selects among them. Addition of same-format finite operands cannot
produce an inexact subnormal: both inputs are integer multiples of the least
subnormal. Thus UF and DZ are always clear, while NV, OF and NX follow the
RISC-V rules. Results use the canonical NaN; exact cancellation and signed
zero honor the rounding mode.

`vec_ordered_sum` is the integration boundary: request valid, source width,
accumulator width, rounding mode, source and accumulator enter; result valid,
result bits and flags leave. Widths remain fixed from the cycle before a
request until its completion. A widening request holds its operands and
rounding mode from the request through the return. One `vec_f2f_widen` serves
both source formats. The exact conversion takes two stages, `u_widen`
and `converted_q`/`signaling_q`. The add starts two cycles after the
request. The conversion's NV flag follows the result. This gives
six clocks through the widening unit before executor state
overhead. Same-width operations bypass conversion. Min/max reductions use
`vec_fp_lane` and, in four-lane builds, `vec_fp_fma_lite_lane`.

With `FROST_VEC_SUM_UNIT=0`, `vec_fp_exec` evaluates both sum
forms in element order through `vec_ordered_sum`. This applies to native FP16,
FP32 and FP64 sums and to widening sums. It forwards each rounded result
directly to the next same-width step within the current source-register
snapshot. A non-final reduction advances the source index on the edge that
accepts the rounded result. At a register boundary it goes directly to the
read sequence. Within a snapshot a serial reduction goes directly to operand
extraction. The next source and continuation decision are registered while the
current add is in flight, which needs at least two adder clocks. The adder has
three clocks for native FP16, four for native FP32 and FP64 and six when
widening. Masked elements retain the previous accumulator and contribute no
flags. Operand and result selection use the stable width and continuation
state, and the adder's operand choices and width comparison are registered a
cycle ahead. Result valid qualifies the next launch. Widening steps use the
serial launch sequence. No reduction step moves ahead of its predecessor. A
serial sum occupies the executor exclusively. It starts after older FP
instructions complete their writes, and younger FP instructions wait for its
single write, so no parallel lane runs beside it. The executor
requests one-hot synthesis encoding for its control state, preserving its
transition schedule. The VIQ stores FP overlap eligibility
with each instruction, using
the same classification as the standalone executor, so admission reads a stored
bit. The current head's read and write masks are also registered. They
advance with a queue pop, with a bypass for insertion into an empty queue or
simultaneous replacement of its last entry, preserving the issue edge. The
queue states that choice to `vec_fp_contexts`, which registers each owner's
conflict with the head on the edges that change the head or allocate the
owner, so admission reads two registered verdicts.
The reduction finishes its owner with that write and supplies its
complete accumulated flags at the same edge. The context releases only after
the write drains, and keeps its final exception pulse visible before idle.

With two or four lanes, `FROST_VEC_SUM_UNIT=1` routes FP16, FP32 and FP64 sums and
the widening sums to `vec_fp_sum`. This is the default. After the last operand
beat, a sum with an FP32 or FP64 result can accumulate beside a younger FP
instruction. A same-width FP16 sum keeps exclusive FP context ownership. A
second sum waits for the unit. An eligible same-width FP32 or FP64 sum of one
register can take elements and its seed from a prepared producer. The sum's
own result writes through the serial write port.

The executor reserves the write when it captures the first beat. Each
beat carries two or four source positions in index order. The last beat releases
the source registers. The sum result itself is never forwarded.
The source queue stores each beat as one packed word in distributed RAM.
The head read is asynchronous, so the unit can select the next lane in
the same cycle. An arriving beat bypasses the array when the queue is empty.

For `vfredosum` and `vfwredosum`, the unit skips inactive elements.
With active elements waiting, same-width additions start three clocks
apart for FP16 or four for FP32 and FP64, including across register
boundaries. An empty beat can delay the next launch. A widening addition
holds its element, running sum and rounding mode until its result returns.
The next addition starts one clock later, giving seven clocks between
launches at either widening precision.

For `vfredusum` and `vfwredusum`, the seed starts a FIFO of partial sums.
The unit takes source positions 0 through `vl - 1` in order, one per clock
when available. At open, the low `log2(LANES)` bits of `i_active` carry
the last lane index, `(vl - 1) % LANES`. Later beat masks cannot turn a
tail slot into a position or remove a masked position from the tree.
Widening adds two clocks before a source enters the tree. Each clock the
arriving position pairs with the oldest waiting partial, or waits if the
FIFO is empty. Without an arrival, two waiting partials pair. A result
returning on that clock joins the FIFO after the choice.

An inactive position occupies its usual place. A node adds two live inputs,
copies a lone input bit for bit, or carries an empty slot. All three take
three, four or five clocks at FP16, FP32 or FP64 respectively. The FP
executor delays unordered FP64 results and flags one clock so that the
adder and the copy path return together. A change to that schedule could
change which values get paired and how the sum rounds. Only active
conversions and actual additions supply flags. Thus masks, values and rounding modes
cannot change the tree or its completion schedule. With `vl > 0` an empty
mask copies even a signaling NaN seed unchanged with no flags. With `vl = 0`
there is no write. A completed sum takes the serial write registers and
flag port when no lane beat returns and no broadcast is in progress. Its
write follows on the next edge and releases the sum's context.

Once the sum has sent its last operand beat, its context holds only the
destination registers. An eligible younger vector load can write a source-only
register while the sum accumulates. A younger FP instruction can do so when the
sum has an FP32 or FP64 result and the register checks pass. A same-width FP16
sum holds exclusive FP context ownership through completion. Before operand
capture finishes, the owner keeps all its reservations, including while it
waits for the sum unit.
Younger integer, group and crypto instructions wait until the FP executor is
idle, or check the saved masks of an owner that shares its ports. By default
a retired load can enter the memory unit with older arithmetic still queued.
Its writes wait until all older arithmetic has issued and released the
load's registers. With `FROST_VEC_EARLY_LOAD=0` the load waits before
entering the memory unit.
With `SUM_UNIT=0`, FP16 sums use the exclusive serial `vec_ordered_sum` path
(with `SUM_UNIT=1`, FP16 sums execute in `vec_fp_sum` while still keeping
FP-context issue exclusivity). FP compares (`vmfeq`..`vmfge`)
stream up to `LANES` elements per cycle into a snapshot of old `vd` and emit one final mask write
if any element is active.
With two or four lanes, `vfredmin.vs` and `vfredmax.vs` stream up to `LANES`
elements per cycle across all miscellaneous lanes using a bounded
partial-accumulator pool (`LANES + 1` entries) seeded with `vs1[0]`, collapse
remaining partials, and emit one final write when `vstart < vl`. The four-lane
reducer prepares candidate pairs and both sets of return positions
while waiting for lane availability.
Only a granted launch takes the pairs and any leftover element. Results
already in flight can still return during a stall. Masking every element
preserves raw `vs1[0]` with zero flags. Both remain exclusive among FP
contexts.

The [FP lane guide](../../../../../docs/vector_fp_lanes.md) lists the
`VECTOR_FP_LANES` choices and defaults. The two full lanes handle every
operation. The optional `vec_fp_fma_lite_lane` instances handle FMA and
miscellaneous operations.

The numeric build option `FROST_VEC_FP_ROLLING` defaults to `1` at VLEN 256 or 512. Set it
to `0` to disable general FP read-ahead. The dedicated BF16 reader has a
separate switch. The production engine also
requires split issue, predecoded overlap, registered hazards, two or four
lanes, VLEN 256 or 512 and registered VRF data.
An explicit `FROST_VEC_FP_ROLLING=1` requires a vector build at VLEN 256 or 512.
The register file keeps its five reads and two writes. A nonempty stream
must start at element zero. This applies to same-width
streaming arithmetic (`vfadd`, `vfsub`, `vfmin`, `vfmax`, `vfsgnj`/`jn`/`jx`,
`vfmul`, `vfrsub.vf` and all eight FMA forms `vfmadd` through `vfnmsac`),
same-width `vfcvt` and `vfclass` at FP16, FP32 and FP64, widening arithmetic
(`vfwadd`, `vfwsub`, `vfwadd.w`, `vfwsub.w`, `vfwmul` and `vfwmacc` through
`vfwnmsac`) and widening `vfwcvt` at FP16 and FP32, and FP16 `vfwcvtbf16.f.f.v`
and `vfwmaccbf16.{vv,vf}` when `Zvfbfmin`/`Zvfbfwma` is enabled and
`Bf16Rolling` is `0` (including four lanes at VLEN 256 and 512), whenever
overlap is allowed, the widest operand spans multiple registers and neither
side uses forwarding. Four-lane builds also admit BF16 narrowing under
these conditions. Operations outside FMA/misc (`vfdiv`, `vfsqrt`, `vfcvt`,
`vfrec7`, `vfrsqrt7`, and BF16 conversions) dynamically step at `beat_width=2`
on the two full lanes. Other narrowing conversions (`vfncvt.*`) and non-streaming or
iterative operations remain excluded. The executor keeps the entire mask and
uses absolute element offsets. For multi-beat register groups, the penultimate
beat saves the last beat and replaces the operand snapshot. At VLEN 512,
FP16, FP32 and FP64 span 16, 8 and 4 beats on two lanes or 8, 4 and 2
beats on four. The wider operand sets the boundary. A two-beat row uses
`roll_short`. Longer rows request the next group at the first snapshot
and at each swap. A full e16 m8 conversion can take 128 beats.
At VLEN 256, for effective four-wide streams (`beat_width=4`) whose widest operand is FP64 (4-lane FP64
FMA/misc and FP32-to-FP64 widening FMA/add/sub/mul, giving `last_pair == 0`,
one beat per 256-bit register), `roll_single` reads ahead by three words and
extracts each arriving word directly. Conversions producing FP64 step at
`beat_width=2` on the two full lanes and therefore take two beats per 256-bit
register (`roll_short`). A masked beat can step without launching a lane.
A one- or two-beat group that stalls when a word is due refills the first
missing row and restarts read-ahead. A capture checks the arriving owner,
word, route and used physical rows. If they mismatch, the remaining rows
of the instruction use ordinary refills. See the
[read-ahead schedule](../../../../../docs/vector_fp_forward.md#read-ahead-within-an-instruction)
for the response and refill timing. Ordered sums keep their boundary reads.

Admission waits for the producer's final step and context permission.
With `FROST_VEC_SUM_UNIT=1`, each FP owner releases source-only registers
on producer finish. Otherwise both masks remain reserved until completion.
Every configuration registers the strobe
of a serial write in the format step that precedes it. The enabled
configuration adds separate phase registers that qualify idle and broadcast
writes. All of them preserve current-edge readiness and writeback. The queue
compares memory masks for both a held and an advancing head before selecting
on issue. Only the advancing path takes a simultaneous push into a singleton
queue. Issuing the current head also discards its integer stream permission.
See the [FP read and forwarding
rules](../../../../../docs/vector_fp_forward.md) for the schedules and tests.

Initial and subsequent streamed beats share the operand extraction logic,
whose byte offsets for the next capture are registered on the edge before it.
The current instruction prepares the lane enables alongside the next phase.
A newly accepted instruction overrides both decisions. A prefetched stream
starts in extraction with all lanes enabled for capture. Otherwise the
executor prepares the register read with those enables clear.
Before the first mask read returns, the executor records which elements lie
between the restart index and the exclusive limit. With mask skipping enabled,
an empty first beat can select the next active beat's offsets in the same group.
Forwarding disables mask skipping. A beat waiting for a forwarded operand
keeps its own offsets for the retry.
Each slice of the three source rows selects between the live read ports
and the saved snapshot once for all lanes. The lanes then use their own
registered offsets. Each element starts at a multiple of its size, so the
selected 64-bit word contains the entire element.
A stream launch reads each lane's readiness and the in-order return check from
registers set a cycle ahead (`o_ready_next`); the lane controls change only
before the read sequence. The end-of-instruction comparison of the element
index with its limit and the merge and slide operand choice are also registered.
Broadcasts register their remaining-data and
last-word decisions with the starting position and each accepted advance.
These decisions preserve the format, write and next-instruction admission
edges while keeping progress comparisons out of completion and write enables.
The stream proof checks the broadcast decisions against the byte positions and
the end-of-instruction verdict against the index; simulation assertions
compare every other registered verdict with the decision it replaces.

The cocotb `vec_ordered_add32/64` benches compare the dedicated adder and the
reference `vec_fma` add operation with SoftFloat, including odd-LSB halfway ties, both alignment operand orders and
both cancellation sign orders. `vec_fp_exec_v*` and `vec_fp_exec_reg_v*` check
instruction semantics, masked and unmasked dependent launch intervals, and
reset during ordered and unordered accumulation. The tests build the
unordered tree from position, length, widths and register read schedule
before evaluating it with SoftFloat. They check the operands, write cycle,
result and flags. `vec_fp_exec_sum_v*` and `vec_fp_overlap_sum_v*` explicitly
select the default sum unit. The overlap
benches then also check hazards, operand forwarding, waits for the shared
ports and reset beside a sum in progress. `formal/vec_ordered_add.sby`
compares the arithmetic and valid schedule with the reference `vec_fma` add
operation over all operand encodings and legal rounding modes within its stated
bound. `formal/vec_fp_stream.sby` checks serial feedback with the separate unit disabled.
`formal/vec_ordered_sum_equiv.sby` checks the shared conversion and its request
timing against one nine-register `vec_f2f` per format.
`formal/vec_fp_sum.sby` checks ordered operand order and holds, and compares
two unordered units with independent masks. It follows source positions
and partials to each node, including copies, and checks completion and flags.
The four local four-lane tasks use a four-beat queue. The two-lane tasks
also check the full queue in six parts for each mode.
`formal/vec_fp_release.sby` proves that the executor reads no register for an
instruction that has released its sources, also with read-ahead or shared
ports, and checks within its bound that `vec_unit` lets no load write a
register before an accepted FP instruction has read it.

Retired CSR effects stay pending through every queued and active FP owner,
including the registered exception pulse after the last owner releases its
writes. A younger independent FP instruction preserves the active effect
bits. The pending status clears on the first edge that observes an idle
executor with no new admission; register-write ownership still comes from
the FP contexts, so a completed destination does not wait for unrelated work.
`vec_fp_vmu_v*` checks an exceptional FMA, a flag-free broadcast and a second
exceptional FMA in sequence with two live owners. `vec_csr_pending` composes
the production retired queue and effect tracking with `vec_fp_contexts` and
proves pending coverage through overlap, final flags, drain and reset.

# Vector memory identities

`vec_vmu` has six sector slots for line-client IDs 2 through 7. With
`ANY_FREE=1` the registered allocator prefers the following ID in rotation
and skips busy IDs. If all six are occupied, it checks for a free slot
each cycle. A store gather keeps its choice until the last capture, and
a simultaneous hand-off needs a second free slot. The two-entry queue
keeps request order. Responses select the saved destination, byte mask
and context by ID, including when a later sector finishes first. Clearing
`ANY_FREE` selects strict rotation.

The line client can return one sector every clock. The VMU accepts each
reply without backpressure and records the sector, ID and stride selection
together. Errors, cancellation and slot ownership take effect on that
edge. A successful load writes its slot's data one clock later. An idle
writeback can use the registered sector directly, and a read of the slot
on the delayed write edge also sees that sector. This preserves the first
writeback cycle and the priority of an older buffered load. Reset discards
the live slots and pending write without exposing stale data.

A retired contiguous load of exactly 16 or 32 bytes may start at the
allocation stage (L). Its first element must be zero, its address must be
16-byte aligned and the bytes must fit in one sector. These conditions
fix the address and register range at acceptance. The unit expands the
element mask in parallel. It skips an empty sector in L. From idle, with
a nonempty mask, it offers the first request two cycles after acceptance.
Loads outside this case still start at the address stage (A), as do stores
and checked sector runs. Allocation, backpressure, context ordering and
writeback are shared by both paths.

For each sector that starts in A, the unit selects two adjacent blocks
of 32 register bytes and expands the element mask to one bit per byte.
The byte index wraps at 1024 before division by the element size. The
element index then wraps at VLEN. Stage M holds both blocks with the
sector base during stalls. Its low five address bits align the mask
before the first and last byte bounds and the stride limit apply.

Load writeback rotates the sector data and byte enables together into
register order. Bytes below the starting offset belong to the next
32-byte block. This includes the first bytes of register zero when
the sector base is negative.

# Segment accesses to devices

The vector unit checks translation, permissions and alignment for the
whole segment before issuing any field. It then accesses device registers
one field at a time. An error response on a later field leaves earlier
accesses in effect. Restarting at `vstart` repeats those accesses. So does
continuing after a fault-only-first load shortens `vl`. Use segment instructions on
device registers only when every register in the segment accepts the access.

# Faster memory context turnaround

The numeric build option `FROST_VEC_FAST_TURN` defaults to `1`. When enabled
it changes three steps when a memory instruction finishes.

* A load frees its registers in the cycle of its last register write. With `0`
  it frees them one cycle later. An instruction that waits for the
  loaded data therefore issues one cycle sooner. When both contexts finish in
  the same cycle, one of them completes a cycle after the other. A load that
  has to wait for this no longer keeps its registers.
* A retired load can request completion on its final register write edge.
  Its last sector must already have left the aligner. If it wins arbitration,
  the unit reports completion and releases the VMT entry in the next cycle.
  With `0` the request waits until after the write. Checked sector runs and
  loads without a VMT entry to free always wait until after the write.
* A context takes its next command in the cycle in which it reports its
  completion. With `0` it takes the command one cycle later.

The register file is written at the end of the cycle, so a reader in the next
cycle sees the new data. Memory requests still leave in program order, and
instructions that depend on each other still wait for each other. Independent
instructions may complete in a different order than without the option. A
command that must run alone still waits until the unit is idle.

`vec_vmu` has a parameter of its own, `FAST_TURN`, which `vec_unit` sets. The
cocotb runner and the FPGA build accept only an explicit `0` or `1`. The
[test notes](../../../../../tests/README.md#vector-memory-context-turnaround)
list the benches for both settings.

# Early retired loads

The numeric build option `FROST_VEC_EARLY_LOAD` defaults to `1`. With `0`, a
retired load starts once all older vector arithmetic has issued and none of
it still reserves the load's registers. With `1`, the load reads memory at
once and delays only its register write:

* Each memory instruction counts the queued arithmetic that is older than it.
  Older arithmetic issues past a waiting descriptor and does not wait for the
  registers of a younger load. Younger arithmetic waits as before.
* The load may enter `vec_vmu` beside an older load into the same registers.
  Its data wait in the sector buffers until the older load has freed its
  registers, all older arithmetic has issued and none of it reserves the
  load's registers. When a new load takes a completing context, it waits
  for an overlapping load in the other context. The old destination of the
  context it takes has already been released.
* Stores, and loads that run at the ROB head, keep ordered admission.

`vec_vmu` has a parameter of its own, `EARLY_LOAD`, which `vec_unit` sets.

# Load reply to register write

When writeback is idle, an eligible buffered sector goes first. Otherwise a
successful reply to a load outside a checked sector run can start alignment
as it arrives, provided that older writers and readers have released the
destination. Its first enabled beat can reach the VRF two cycles later.
The slot remains live for forwarding and for any subsequent beats. Replies
that cannot start immediately wait in their slots. A checked sector run
waits for every response so a fault on a second sector can still suppress
the first write.

# Stride-8 word loads as spans

The numeric build option `FROST_VEC_STRIDE_SPAN` defaults to `1`. With `1`,
a stride-8 word load that stays inside one page runs as one span. With
`0` such a load runs at the ROB head, one checked 32-byte sector at a time.
The cocotb runner and the FPGA build accept only an explicit `0` or `1`.

A load becomes a span when all of these hold:

- It is an unmasked `vlse32.v` with one field, a nonzero `vl` and a zero
  `vstart`.
- `rs2` holds 8 and the base address is a multiple of 4.
- All its bytes, from the first element to the last, lie in one 4 KiB page
  of cached DDR.

`vec_head_mmu` prepares a strided word load while older vector work drains, as
it does a unit-stride load, when it is unmasked, has one field, a nonzero `vl`
and a zero `vstart`. It cannot wait for the stride, which is not known before
`rs2` has been read. It registers the first and last byte address during decode
and compares the stride later. With `FROST_RVY` the last address follows one
cycle later, while the capability is decoded. A strided load that fails a
condition waits for the backend to drain and then runs element by element or
sector by sector, as with `0`. An empty load has no run: it publishes two
invalid segments and no descriptor, as with `0`. A load whose page turns out to
be uncached falls back to its run after the translation.

A span needs one translation and no search for active elements. It records
its sectors in the vector memory table and retires before its data arrive. A
younger ordinary access — including cached DDR and plain uncached Normal
memory such as low BRAM (where `is_mmio` is 0) — can proceed once its
comparison with those sectors shows no overlap. LR, AMO, SC, accesses
classified as MMIO (including Svpbmt NC and IO), and accesses whose address
or range is not yet known keep the stronger ordering and wait for every
older live row. The element run never publishes a range, so it holds every
younger scalar access until it retires. `vec_vmu` requests up to one sector
per cycle. Its four word selectors compact each sector into 16 consecutive
bytes of the register group, as they do for a checked sector.

Results, page faults and access faults found before memory is read match the
element run. Two events differ, and both follow the rules for unit-stride
spans:

- A failed memory response arrives after retirement and raises the hart's
  fatal error. The element run reports it as a load access fault, with the
  first active element of the failing sector in `vstart`.
- An interrupt or debug halt is taken before the span is armed or after it
  retires. The element run can also stop between two sectors.

The [formal notes](../../../../../formal/README.md#stride-8-loads-as-spans)
describe the proof of the head's decisions and its limits. The unit benches
and `vec_stride_test` run with either value. CI also runs tile MMU tests with
both settings.

# Vector register file read port 4

`vec_vrf_read_arbiter` registers the highest request on each edge without
a read. In priority order the users are the VMU store gather, head memory
service and off-head scalar extraction. A read keeps its owner through the
next clock for synchronous capture, even if the request drops. A new read
can extend ownership. The first edge without a read or a higher request
grants a waiting reader for the next clock.

The three inputs cannot all compete indefinitely in `vec_unit`.

- `vec_vmu` issues one command at a time. Each store read advances through
  the registers of a sector. A legal contiguous vector store spans at most
  eight registers, or 512 bytes at VLEN 512. Even with a partial first
  sector this takes at most 17 sectors of 32 bytes, each with at most three
  reads. The issue state must return to `VMU_IDLE` between commands, even
  if responses overlap. That edge has neither a gather request nor a read
  from the VMU.
- `vec_head_mmu` waits for backend idle before admitting a masked or indexed
  operation. At zero `vstart` and nonzero `vl`, early preparation accepts
  unmasked single-field unit-stride operations, unmasked tiles and, with
  `FROST_VEC_STRIDE_SPAN=1`, unmasked single-field strided word loads.
  It performs no port 4 read. Serial runs wait for the VMU to
  finish before advancing to the next index or field.
- `ov_port4_req` reserves early. The scalar extraction cannot read while
  `vmu_busy_q`, `vhead_port_claim_q` or a source hazard blocks it, even
  with a grant. Only older instructions can retire stores or reach the head
  ahead of the extraction. Once it reaches the head, retirement stops until
  it completes. Younger traffic cannot replenish those older operations.

These limits count competing reads. Elapsed time also depends on memory
responses, operand readiness and completion acceptance. The standalone
`vec_vrf_read_arbiter` test keeps all requests high for 1,024 artificial
gather reads and checks release through the last capture. The
`vec_unit_offhead_v*` tests run an eight-register store followed by a masked
store and a scalar extraction at each supported VLEN.

## Lane return ownership

Each full lane shares conversion, miscellaneous, estimate and divide/square-root
units across FP16, FP32 and FP64. The two reduced lanes implement only
arithmetic and miscellaneous operations. A fixed result carries its accepted width
through one of nine return-selection slots. The latency includes the input
and output registers and counts from input sampling to return consumption.

| Fixed-latency operation | Lane clocks |
| --- | ---: |
| Miscellaneous | 4 |
| Reciprocal and reciprocal-square-root estimate | 6 |
| FP to integer | 8 |
| Integer to FP | 10 |
| Native FP16, FP32 or FP64 multiply-add | 9 |
| Widening multiply-add | 11 |
| Widening FP-to-FP conversion | 4 |
| Narrowing FP-to-FP conversion | 11 |
| BF16 conversion and BF16 multiply-accumulate | 9 |

Divide and square root report zero fixed latency to reserve the lane.
`vec_fdivsqrt_multi` has
separate radix-4 divide and square-root subtractors. Special cases take three
unit clocks. Power-of-two divisors and power-of-four radicands take seven.
An exact remainder can end iteration early if no radicand bits remain.
FP16, FP32 and FP64 take at most 13, 20 and 34 unit clocks respectively,
plus two lane clocks. With operands ready, each divider can start a full
iteration every 14, 21 or 35 clocks. Beats of the same instruction with
disjoint active masks can start on consecutive clocks.

Each full lane has one saved result and one set of flags. A short younger
beat can finish first and wait in its own lane. The oldest tag retires
when all its answers are saved or arriving. Only its active lanes supply
flags and release saved slots. A second tag can retire on the next clock
without another result pulse. The scheduler tracks the reserved lanes and
the oldest reservation separately. It releases one mask per clock in order
as soon as all its dividers predict idle. This allows an entry to overlap
the previous answer crossing the lane output register. Three tags can
coexist for that clock, including the retiring head. A new instruction
still waits for the owner to drain.

The standalone lane accepts an already-wide operand on either input.
In the executor, B
requires conversion on a widening FMA and A can already be wide. A
single invalid bit follows the converted operands through the seven
shared arithmetic stages.

## Crypto groups

`vec_ghash_shared` uses three 64-bit carry-less multipliers. It shares both
the low (`u_ll`) and middle (`u_mid`) lanes with raw `vclmul` and `vclmulh`
to retire two aligned 64-bit elements per cycle (`128` bits per beat, matching
GHASH). At VLEN 256 and 512, `vec_crypto_exec` instantiates a second
`vec_ghash_shared` (`g_ghash_hi.u_ghash_hi`) driven by the upper 128-bit half
to retire 256 bits (two GHASH/GMUL element groups or four aligned 64-bit
`vclmul`/`vclmulh` elements) per beat while preserving single-group / 2-lane
operation at VLEN 128. GHASH and GMUL reverse the bits
of each byte before and after the field operation. The raw operations skip
both reversals and the polynomial fold. Separate valid bits track the two
uses through the three product registers and the output register; when
`REG_INPUT=1` (standalone default), an input preparation register precedes
the multipliers, while `vec_crypto_exec` sets `REG_INPUT=0` on `vec_ghash_shared`
and launches it directly from extraction so GHASH, GMUL and carry-less results
return at stage three. The first AES stage registers the substitution,
taking the top four forward S-box inputs from the key for KF1 and KF2.
The second stage permutes bytes and produces the round or key schedule
result. At VLEN 256 and 512, `vec_crypto_exec`
instantiates a second `vec_aes_group` (`u_aes_hi`) driven by the upper 128-bit
half (sharing the broadcast key on `.vs` forms) to retire 256 bits (two AES
element groups) per beat while preserving single-group operation at VLEN 128.
`vec_sha2_group` packs two independent
128-bit SHA-256 element groups (`[127:0]` in `[31:0]` and `[255:128]` in
`[63:32]` of each 64-bit word) inside the existing 256-bit SHA-512 datapath
using lane-split rotations and carry-select addition. Each adder computes both
upper sums in parallel with the lower sum. Only SHA-512 selects the upper sum
with carry when the lower sum overflows. SHA-256 processes two independent
groups per beat at VLEN 256 and 512, and one at VLEN 128.

The production VRF registers read data before that edge's writes. Two cycles
later `vec_crypto_exec` selects the operand slices. AES, GHASH, carry-less
multiply and SHA-2 launch directly from extraction. Both `vec_ghash_shared`
and `vec_sha2_group` use `REG_INPUT=0`. AES returns `ar` at stage one.
Two registers (`aes_mid_q` and `aes_align_q`) line it up with `gr`, `cr`
and `sr` at stage three. The selected result passes through
`s4_align_q` at stage four and a common write register. Non-split transfers
write eight cycles after the read address. At VLEN 128, `split_align_q`
carries the upper half of SHA-512 beside the 128-bit alignment register.
With low and high read addresses at cycles 0 and 2, the two halves write
at cycles 10 and 12. Each write is ten cycles after its own address.
The low write is eight cycles after the high address.

Consecutive addresses can name different slices of one register. The first
response supplies the mask and, for AES `.vs`, the low key group. Masked
carry-less multiplies keep their slots and suppress only the write. Dual-group
AES, SHA-256 and GHASH/GMUL align to eight-element (256-bit) boundaries at
VLEN 256 and 512 and gate the lower and upper 16-byte write-enable halves
independently for odd four-element `vstart` or `vl`; 64-bit carry-less
multiplies align to four-element (256-bit) boundaries at VLEN 256 and 512
(two-element at VLEN 128) and gate each 8-byte lane independently via 4-bit
`active`.

The issue queue can replace the instruction on its last address (for non-split
streams) or as its writes drain (including split SHA-512 at VLEN 128 when the
next instruction is also split SHA-512). Both streams must be unmasked,
nonempty, start at zero and match in LMUL, SEW and carry-less multiply
classification. AES, SHA-256 and GHASH can follow each other at SEW 32
at all three vector lengths.
Aligned overlapping groups then visit the same slices at the
same relative cycles, even if their lengths differ.
The queue starts a dependency counter only for a streamable instruction.
An empty body (`vstart >= vl`) leaves no pending write to delay a later stream.
For dependent issues with a read-after-write or destructive write-after-write
dependency, each producer sets its own minimum issue distance. AES needs
two cycles, other non-split operations need four and split SHA-512 needs
eight at VLEN 128. A younger AES write cannot shorten the wait for an
older GHASH result. The queue checks the remaining distance independently
for all outstanding crypto producers. Non-destructive forms
(`vclmul`/`vclmulh` and `vaeskf1.vi`) do not consume their old destination, so
only explicit sources conflict and pure WAW pairs issue without stall. The
executor compares each read independently across all four 64-bit lanes (two
128-bit halves for SEW32/SHA-512, four independent 64-bit lanes for carry-less
multiplies at VLEN 256 and 512 via `bypass`, `bypass_l1`, `bypass_hi`, and
`bypass_l3`). AES has two early taps, `ar` at distance two and
`aes_mid_q` at three. All non-split operations can forward at distance
four from stage three and five from `s4_align_q`. The write taps
(`o_wdata`, `prev_q` and `older_q`) cover distances six through eight
for non-split streams and eight through ten for split SHA-512. A registered
one-hot select chooses the youngest matching writer for each word before
the VRF response. A short key expansion can therefore replace the low half
while the upper half still comes from an older write.
A scalar key can name an interior register, so it waits
for all writes to that register to drain.

Only a crypto instruction eligible for streaming can release its source
and active destination masks on the last read, moving destination ownership
atomically into a `tail_wr_q` reservation slot through its final write
(`tail_wr_q[2..9]` for non-split streams, `tail_wr_q[0..9]` for VLEN 128 split
SHA-512). Other crypto instructions keep their source and destination
reservations until the engine is idle.

## Integer fixed point, carry, borrow and extension

After setup, the executor reads one destination beat each cycle for
saturating add/subtract, averaging add/subtract, scaling shifts, narrowing
clips, fractional multiply, carry, borrow and extension. Each beat holds
64 bits per multiply lane.
Four lanes at VLEN 512 write disjoint halves of a register in two beats.
Other configurations write a full register per beat. The executor retains
the instruction until the last result drains. These instructions do not use
the early stream handoff.

For `vnclip[u]`, ports 0 and 2 read adjacent wide source registers at
all widths with full-register beats. With four lanes at VLEN 512,
port 0 supplies a whole wide register per beat. The executor captures
the source width at issue and uses it throughout the shift pipeline.
Ascending reads consume each source before a low-part overlapping
destination can overwrite it. Shift stages preserve the guard bit and
accumulate discarded low bits for all four `vxrm` modes. `vsmul` reuses the
packed multiply lanes. With eight lanes its results enter the MAC
forwarding history and its useful beats count as multiply beats. With
two or four lanes its useful beats count as group beats. Only enabled
bytes contribute to the saturation pulse, so prestart, masked and tail
elements retain their old values and cannot set `vxsat`. The integer PMU
counts a beat with any active element.

`vadc` and `vsbc` take carry or borrow from v0 as data. The mask-producing
`vmadc` and `vmsbc` forms can also omit this input. All body elements
participate. Each element starts with its own carry or inverted borrow.
The mask forms update a snapshot of old vd and write once after the last
source read. This preserves partial bytes across restart and tail boundaries,
even if vd is v0 or the low register of a source group. CPU dispatch traps a
nonzero `vstart` for these instructions, so only the standalone executor sees
a restart.

`vzext` and `vsext` consume one source register for every two, four or eight
destination registers. Low destination beat bits select the source portion.
Ascending reads consume the source before writing an overlapping high part
of vd. Fully masked beats retain their write slot with zero byte enables.

## Scalar insert

`vmv.s.x` and `vfmv.s.f` write only element zero. Both capture the
scalar, destination, SEW, `vl` and `vstart` at issue. They ignore the
vector read ports. A zero length or nonzero start suppresses the write.
The CPU traps a nonzero start before it can reach the executor.

The integer executor registers a one-cycle write request at issue for an
active scalar insert. It registers the low bytes and byte
enables in PRE and presents its single write two clocks after issue. Its
active PRE counts as integer work. Only division uses the iterative
counter.
The FP executor unboxes the scalar in PRE, reserves its port in FORMAT
and writes three clocks after issue. The write counts as one useful FP
beat. A suppressed FP insert completes through ADDRESS. Neither
operation launches an arithmetic lane.

The `vec_fixed_bench` application checks results and saturation with a
scalar reference and reports cycles for each operation and element width.
It also measures ordinary multiply, reduction and slide controls.

## Integer multiply and reduction

`vec_int_exec.MUL_LANES` selects the number of 64-bit multiply lanes.
The default writes one destination register per beat for ordinary
multiplies, MACs, packed dots and widening products. Widening consumes
half as many source bits as the destination width.
Each lane shares eight signed byte multipliers between SEW 8 operations
and packed dots. The RTL requests DSPs for these products to save LUTs.
The dot reduction still reads the second product stage.

| VLEN | MUL_LANES | Destination bits per beat | 128-bit widening results per beat | Reduction bits per beat |
| --- | --- | --- | --- | --- |
| 128 | 2 | 128 | 1 | 128 |
| 256 | 4 | 256 | 2 | 256 |
| 512 | 8 (default) | 512 | 4 | 256 |
| 512 | 4 | 256 | 2 | 256 |

Define `FROST_VEC_MUL_LANES=4` at VLEN 512 to use two beats per
destination register. Explicit lane counts require the vector unit at
VLEN 512. In simulation pass the define with
`FROST_VERILATOR_EXTRA_ARGS=-DFROST_VEC_MUL_LANES=4`.
The eight-lane configuration also streams `vsmul.vv` and `vsmul.vx`.
Each `vec_mul_lane` with `FRAC_ROUND` enabled rounds and clamps the
signed product according to `vxrm` in parallel with the final accumulate.
The writeback stage checks the overflow bit at the first byte of each
enabled element to set `vxsat`. The instruction retains the executor until
the last write. With two or four lanes the packed fixed-point path rounds
the full products from the same multipliers.

`vec_red_unit` accepts one reduction beat per cycle at a fixed SEW. At two
or four lanes, the caller spaces steps that change SEW so their exit cycles
increase strictly. Each reduction node computes at its own width. The same
selector passes a lone active operand through the node and picks the winner
of a minimum or maximum comparison. An empty pair stays inactive.
`vec_mask_unit` handles 64-bit beats for `vmsbf.m`, `vmsof.m`, `vmsif.m`
(64 mask bits/cycle) and `viota.m`/`vid.v` (`64/SEW` elements/cycle).
Mask-unit operations snapshot `vs2`, `v0`, and (for scans) old `vd` once before
their first writeback, preserving prestart, masked-off and tail bits/bytes.
For the integer performance event, each feed captures the low eight activity
bits alongside a single flag for the remaining scan bits. Their OR counts
one beat if any element was active, including scans that used only high bits.
Vector slides (`vslideup`, `vslidedown`, `vslide1up`, `vslide1down`) stream one
full `VLEN`-bit destination register per cycle across adjacent source register
pairs through a two-stage registered coarse-then-fine byte barrel shifter
(descending order for slide-up, ascending order for slide-down, keeping
overlapping `vd == vs2` groups hazard-free and preserving undisturbed elements
via byte enables). Scalar gathers (`vrgather.vx`, `vrgather.vi`) fetch the
indexed element once from port zero and broadcast one full `VLEN`-bit
register per cycle. Vector gathers (`vrgather.vv`, `vrgatherei16.vv`)
pipeline index extraction and source reads at one element per cycle.
The short path uses a saved `vs2` register at `LMUL <= 1`. The longer
path reads the indexed register. Each path selects a 64-bit lane in
parallel with decoding the source byte of every byte of the repeated
element. The gather mode and index validity then choose among the finished
words, and the permute data takes the last select in front of the write
data register.
Slides and gathers keep operand-independent latency. A slide delivers
its destination group to the mask lookup in the extract stage. A scalar
gather initializes the same group register before the first write and
steps it at each nonfinal write slot, including a fully masked slot.
Both operations use the registered index directly to select mask bytes.

`vcompress.vm` captures `vs1` once and scans one `vs2`
element per cycle into a `VLEN`-bit staging buffer, flushing each full or final
partial destination register with exact non-zero byte enables. The selection
bit travels with the source index. The first lookup uses the incoming mask
and later lookups use the snapshot. A rotating byte mask tracks the next
slot, while the selection count supplies the destination register number.

The VRF output register holds the incoming word while the executor holds
the current word. The first beat uses that incoming word directly. A
widening MAC fetches the next old destination at the halfway point of the
narrow source word. The mask is captured on the first beat. Each product
carries its destination register, slice, active bytes and any wide addend
through the multiplier. A reduction starts from the scalar seed, completes
wider SEWs early in the reduction tree (3/4/5/6 stages for SEW 64/32/16/8 at
VLEN 128; 4/5/6/6 stages for SEW 64/32/16/8 at VLEN 256/512), and writes
only the low element on the final return. The standalone
executor skips whole input registers on a multiply restart. CPU dispatch
traps nonzero `vstart` for standard multiplies, MACs and reductions.
Packed dots accept an element restart and use the MAC reservations below.

The vector issue queue records source and destination groups and stream
eligibility at insertion. A registered check on the waiting head lets a
nonempty stream starting at zero follow another such stream on the same
edge as the older instruction's last read. The integer executor records
whether the next product or reduction beat is the last one. When a paired
read pauses a multiply, the address and last-beat flag both hold.
Explicit sources, including the reduction seed and `v0` when masked,
must be clear of earlier writes.
When an instruction needs its old destination, that input must also be
clear, except for in-place late-`z` MACs (`vmacc`, `vnmsac`, `vdot4*`, and
`vwmacc*`; never `vmadd`/`vnmsub` or non-MAC widening products). The Stage-5
non-widening accumulator and the addend entering the Stage-6 widening
accumulator both take the newest matching write per byte. The current
Stage-6 result supplies distance `1`. The first nine entries of the
multiplier bypass ring supply distances `2..10`. Every multiply beat
refreshes `old_vd` directly from VRF port 2 so
distances `>= 11` read committed VRF even across `VLEN=512` upper halves. Active
overlap requires matching destination base and widening width, and draining
non-multiplier writes (`tail_wr_non_mul`), explicit sources, and `v0` retain
full interlocks.

From the last VRF address, a product takes ten cycles to write and a
reduction takes at most nine (6..9 cycles depending on VLEN and SEW). The
queue tracks all draining destinations for those intervals, even after another
instruction takes over the read ports. Inside `vec_int_exec`, an incoming
reduction holds in `PRE` if its first beat would catch a longer in-flight
reduction at the accumulator or if its final write would reach writeback on or
before an older draining product. This prevents writeback collisions and keeps
writes to the same destination in program order. A MAC keeps its combined read
and write
reservation until another owner replaces it or it completes. Other streams
release source-only registers after the last read. Draining destinations
remain protected. Loads, store gathers and vector-to-scalar reads observe
the outstanding destination reservations. Retired work survives a flush.

## Packed dots beside FP

The numeric build option `FROST_DOT_FP_PAIR` defaults to `1`, letting one FP
instruction execute beside packed dots at VLEN 256 and 512 (set it to `0` to disable
port sharing). The register file keeps its five reads and two writes, and the
FP executor uses the ports in clocks the integer side leaves free. The cocotb
runner and the FPGA build accept only an explicit `0` or `1`. On cores without
the vector unit or packed dots, or at VLEN 128, the default gates port
sharing off while an explicit `FROST_DOT_FP_PAIR=1` fails elaboration of
`cpu_ooo`.

These unmasked forms share the ports when they start at zero and fill their
register groups:

| Role | Instructions |
| --- | --- |
| Dot | `vdot4a.vx`, `vdot4aus.vx` at e32, m4 |
| FP | `vfcvt.f.x.v`, `vfmacc.vv` at e32, m4 and `vfwmul.vf` at e16, m2 |
| Group | `vand.vi`, `vsra.vi` at e8, m4 and `vmv.v.x` at e32, m4 |

A full m4 group produces 32 e32 results at VLEN 256 and 64 at 512.
At 512 the same forms also accept a complete 32-result panel. Use m2
for e32 and e8 and m1 for e16 in this case. A pair reads and writes
two or four complete destination registers. The queue uses four 64-bit
banks per register at 256 and eight at 512. A conversion fills one bank
per return. A four-lane FP multiply fills two adjacent banks.

An FP instruction joins a running dot when it neither reads nor writes a
register that the outstanding dots write, and writes none that they read.
Until it has drained, the arithmetic queue issues only dots and group forms
with no register in conflict with it. A group form reads through the same
ports, so it also waits until the integer executor is idle and the FP
instruction has sampled its last operand. All other arithmetic waits for the
FP instruction to drain. Each decision for the queue head is registered, and
a pop clears it. Port sharing preserves the
[early load rules](#early-retired-loads).
A retired load may request data before older arithmetic issues. Register
conflicts delay its writes. A store waits until older arithmetic issues
and releases any pending writes to the store's source registers.

The dot reads the VRF once per beat and announces each read a clock
ahead on `o_rd_slot_next`. An e32 m4 dot takes four beats by default.
At VLEN 512 it takes eight with four multiplier lanes. A 32-result panel
takes two beats with eight lanes and four with four lanes. When a paired FP
instruction requests the read ports on `o_rd_req_next`, `vec_engine` asserts
`i_pair_yield` to suppress `o_rd_slot_next` for that clock, grants FP on the
next edge (`fp_rd_grant_q`), and asserts `i_pair_grant` to pause the integer
multiplier read for that single clock (re-announcing the paused beat once it
resumes). Read-ahead within an instruction is off for an FP instruction that
shares the ports. The request predicts PRE or READ from acceptance, a
denied read, a live ADDRESS or a register crossing that needs fresh data.
A scalar insert leaves PRE even without a read grant. The executor
detects the crossing from the low bits of the last element in the aligned
beat, including on a restart.

The integer executor and the group pipeline also keep write port 0. A sharing
FP instruction collects each result register in `vec_fp_pair_queue`, which
writes it whole in a clock when neither of them writes. The direct queue
records availability from the next release and completion counts. A final
beat can replace a departing register without leaving a gap. An instruction
writes at most four registers and the queue holds four, so it never applies
backpressure. Each granted register write removes one pending write. The
FP context keeps the destination mask reserved until it retires.
The arbiter uses the integer executor's read reservation and the two
integer write enables directly. Matrix execution takes the ports only
when both executors have drained and no pair is active. Its write enable
therefore steers the physical port without feeding the FP queue grant.

Each 32-bit group of port 0 selects its data and four byte enables together.
The first mux chooses the crypto, integer executor or group result. The
second selects FP or matrix only when crypto is idle, giving FP priority.
Both muxes use the same ownership rules as the write address, including a
granted paired write. Port 1 remains available for a load or scalar move
on the same edge. It wins if both ports write the same byte.

After the paired queue has requested port 0 for 32 consecutive clocks
without a grant, `vec_unit` stops granting issue to dots and group forms.
The grant is registered, so an instruction that received it one clock
earlier can still issue. Each granted write or empty cycle clears the wait
count. The limit does not apply to loads and stores.

Register results, FP flags and `vxsat` match the exclusive schedule. The gain
depends on the program. A dot followed by an independent FP instruction runs
faster if that instruction arrives early. A joined instruction keeps the next
FP instruction out until it has drained, while two FP instructions that run by
themselves can overlap. An e32 m4 dot accepts a join in 13 successive
clocks (offsets 2 through 14) by default. Four multiplier lanes at VLEN
512 allow 17 clocks (offsets 2 through 18). With read-ahead enabled, a multiply does
not join in the last ten of them if an FP instruction is next in the queue. The
table gives clocks from the first FP issue to the next at VLEN 256. The
first two columns of times apply when the first FP instruction runs alone.
After a join the next FP instruction waits for the first to drain. Dot reads
can add one clock to the joined time. The table assumes a flag pulse for
conversion and multiply-accumulate and exact results for widening multiply.

| First instruction | Dependent | Independent | Joined |
| --- | ---: | ---: | ---: |
| `vfcvt.f.x.v` | 39 | 29 | 42 |
| `vfmacc.vv` | 30 | 21 | 33 |
| `vfwmul.vf` | 35 | 24 | 37 |
| `vfcvt.f.x.v`, read-ahead enabled | 30 | 20 | 42 |
| `vfmacc.vv`, read-ahead enabled | 22 | 13 | 33 |
| `vfwmul.vf`, read-ahead enabled | 24 | 13 | 37 |

At VLEN 512 and m4, four registers require 32 beats for conversion or
16 for multiply. With read-ahead, independent issue is at +36 or +20
respectively. Without it, add nine clocks for three same-width refills
or twelve for widening. A dependent operation also waits for the same
lane latency as at 256. Joining disables read-ahead, adds two clocks to
the dependent schedule for release, and can add one each for a lost
first read grant and accrued flags.

A joined instruction does not read ahead, so enabling both options makes it more
expensive for an instruction that would otherwise read ahead to join. For a
multiply, a join in the last ten clocks would always delay the next FP
instruction by more than waiting for the dot does, so the multiply waits. A load
or another dot issues sooner behind a join. The queue does not show a waiting
load, so the multiply still joins unless it sees an FP instruction next.
Late-join suppression still excludes conversions, so `vfcvt.f.x.v` keeps every
join even when unpaired same-width and widening conversions read ahead.

Conversions can join in all thirteen clocks. Read-ahead reduces unpaired e32,
m4 conversion spacing from 39 to 30 clocks for a dependent follower and from
29 to 20 clocks for an independent follower. Joined conversion spacing is 42
clocks with either setting. A dot-read conflict can add one clock.

`vec_dot_fp_pair` tests shared register-file ports. `vec_dot_fp_serial`
uses exclusive ports. Both inherit the separate sum unit setting, enabled
by default. `vec_dot_fp_pair_sum` explicitly enables it with shared ports.
All three disable FP read-ahead and BF16.
`vec_dot_fp_all` enables sharing, ordinary FP read-ahead and BF16 together.
CI runs the pair and all-options tests and the `vec_fp_exclusive` proof. The
[formal notes](../../../../../formal/README.md#packed-dots-beside-fp) list the
proofs and their limits.

## Optional bfloat16 operations

These numeric compilation switches apply to the entire RTL build. The minima
can be used independently. F and the half-width transfers they need are always present.

| Switch | Default | Effect |
| --- | --- | --- |
| `FROST_ZFBFMIN` | 1 | `fcvt.s.bf16` and `fcvt.bf16.s` through the scalar FP engine |
| `FROST_VECTOR_ZVFBFMIN` | 1 | `vfwcvtbf16.f.f.v` and `vfncvtbf16.f.f.w` with VECTOR |
| `FROST_VECTOR_ZVFBFWMA` | 1 | `vfwmaccbf16.vv` and `vfwmaccbf16.vf` with both minima |
| `FROST_VECTOR_BF16_ROLLING` | build profiles follow `FROST_VECTOR_ZVFBFMIN` at VLEN 256 and 512 with vectors and disable it elsewhere | Look ahead one group with Zvfbfmin on two-lane builds |
| `FROST_VECTOR_ZVFH` | 1 | Vector binary16 arithmetic, independent of BF16 and Zvfhmin |

Elaboration of `cpu_ooo` fails if a switch is not `0` or `1`, if
`FROST_VECTOR_BF16_ROLLING=1` is requested outside a vector core at VLEN 256 or 512,
or if a vector build enables a switch without its prerequisites in the table.
When `VECTOR=0`, vector BF16 instructions trap in decode and dispatch and only
scalar `FROST_ZFBFMIN` takes effect.

Use e16 with mf4, mf2, m1, m2 or m4. Both MACs accumulate into old FP32
vd with a single rounding. Neither narrow source may overlap vd. A conversion
can narrow in place or widen from the high end of an integral destination
group with a nonfractional source. Masked operations reserve v0 exclusively
for the mask. Each vector form checks frm and vstart even with no active
elements. A restart below VLMAX is legal. Successful retirement clears
vstart. Only active elements write bytes or contribute flags.

All configured FMA lanes expand raw multiplicands at the direct FP32 FMA input. The executor retains
16-bit source strides. A separate converter on the two full lanes rounds from
the original input for both the stored result and tininess (BF16 conversions
step at `beat_width=2`). Both paths return nine clocks after lane acceptance.
The dedicated `Bf16Rolling` path serves two lanes with registered reads
at VLEN 256 and 512. A stream must start at zero and use more than one
register of 32-bit elements (more than eight or sixteen elements,
respectively). The penultimate pair starts at element 4 or 12 of the row.
It saves the final operands and installs the next row if the owner and
group match. When the dedicated path is disabled, the general
`FROST_VEC_FP_ROLLING` path covers widening and both MAC forms. It also
covers narrowing on four-lane builds. Narrowing consumes four
or eight pairs per FP32 source register. The source address advances
every group and the BF16 destination address advances every second
group. The executor checks both strides before installing the data.
A missing read token falls back to the ordinary register read
sequence. Restarts, shorter streams and other configurations use the ordinary
sequence throughout.

`fpga/common/bf16.py` supplies verification profiles and guards device-tree
publication. Every BF16 profile publishes its enabled tokens in both ISA
properties. BF16 read-ahead needs VLEN 256 or 512 and does not change the list.
These extensions use the existing FP and vector CSRs and have no separate
misa bit.

## Integrated Matrix Extension switches and `vtype` state

Four numeric compilation switches control the Integrated Matrix Extension
(`Zvvm` 0.9.0) across the RTL build. Each switch accepts only the literal `0`
or `1`. The three datapaths default to `1` when the vector unit is present
at VLEN 128, 256 or 512. They default to `0` in scalar builds.
The state switch adds the upper fields independently. Any enabled datapath
also needs those fields, even with the state switch at zero.

| Switch | Default | Effect |
| --- | --- | --- |
| `FROST_VECTOR_ZVVM_STATE` | 0 | Requests the upper `vtype` fields (`lambda`, `bs`, `altfmt_A`, `altfmt_B`) even with all datapaths disabled |
| `FROST_VECTOR_ZVVM_TILE` | 1 with vectors | Tile load and store instructions (`Zvvmtls` and `Zvvmttls`) through the vector memory path |
| `FROST_VECTOR_ZVVM_INT` | 1 with vectors | Enables integer matrix multiply-accumulate (`Zvvi16i32mm`, `Zvvi8i32mm`, `Zvvi4i32mm`: `vwmmacc.vv`, `vqmmacc.vv`, `v8wmmacc.vv`) on `vec_matrix_exec` |
| `FROST_VECTOR_ZVVM_BF16` | 1 with vectors | Enables BF16-to-FP32 matrix multiply-accumulate (`Zvvbf16fp32mm`: `vfwmmacc.vv`) on `vec_matrix_exec` and `vec_matrix_bf16_pair` |

Elaboration of `cpu_ooo` fails if a switch is neither `0` nor `1`, if any
switch is `1` with `VECTOR=0` or an unsupported `VLEN`, or if a
datapath switch is `1` while its `riscv_pkg::ZvvmLanded` bit is `0`. Set
all four switches to `0` to restore ordinary vector state and reject all
eight instruction forms. Set only STATE to `1` in that configuration to
exercise the fields alone. The selection is independent of packed dots,
scalar and vector BF16 and the number of FP lanes. VLEN 128 uses two
lanes. Both two and four lanes support Zvvm at VLEN 256 and 512. `misa` has no separate matrix bit. See
[Linux discovery](../../../../../linux/README.md#integrated-matrix-extension)
for the device tree names and the execution probe.

With matrix state enabled, `vsetvl` accepts bits `62:57` of `rs2`,
while bit `63` and bits `56:8` (including bit `8`) set `vill`. `csr_file`
stores `bs` (`vtype[59]`), `altfmt_A` (`vtype[58]`), and `altfmt_B`
(`vtype[57]`): reset and `vill` clear them, legal `vsetvl` loads them, and
legal `vsetvli`/`vsetivli` keep them. `vtype[62:60]` decodes the single
supported `lambda` per legal SEW (`4`, `2`, `1`, `1` for SEW `8`, `16`, `32`,
`64`, encoded as `3`, `2`, `1`, `1`, or `0` when `vill` is set). `csr_file`
exports `{altfmt_B, altfmt_A}` on `o_vec_altfmt`. `vec_vtype_tracker` tracks
only `{vill, vtype[7:0]}`. `fpga/common/zvvm.py` and `verif/models/zvvm_ref.py`
provide the shared settings, option oracle, and bit-exact reference.

### Tile load and store datapath (`Zvvmtls` and `Zvvmttls`)

With tile transfers enabled, `instr_decoder` accepts `vmtl.v`, `vmts.v`,
`vmttl.v`, and `vmtts.v` as `VLOAD`/`VSTORE` operations. The vector head
coordinates the memory tracker and register file. It computes ordinary
segment bounds in parallel with tile legality. Tile descriptors take their
data group size directly from LMUL. At VLEN 512 the 16 rows of an e8
tile still occupy at most eight transfer registers. The separate matrix
product reserves sixteen destination registers. Simulation checks that
tile decode bypasses ordinary segment and cached span bounds and that
the transfer group matches LMUL. Cached transfers use
`vec_vmu`. Uncached beats use the head's own port. `vec_head_mmu` checks tile
legality (`riscv_pkg::vector_tile_illegal`), captures `rs1` and unsigned `rs2`
(testing raw 64-bit `rs2` for zero before scaling to bytes, substituting the
natural leading dimension `linesize = lambda * LMUL` for order-preserving tiles
or `M = (VLEN / SEW) / lambda` for transposing tiles), and classifies each
non-empty tile. At VLEN 512, e8 with LMUL 8 can address all 512
elements of v8–v15 in one instruction. The element index needs nine
bits while the length needs ten. The resulting vector memory requests
still transfer 32-byte sectors.

- Unmasked, `vstart = 0`, non-wrapping cached-DDR
  transfers whose memory-to-register mapping is an exact linear bijection
  (order-preserving with `LMUL = 1, LD = lambda`; transposing with `lambda = 1,
  LMUL = 1` and any `LD`; or transposing with `lambda = 1, LMUL > 1, LD = M,
  VL = VLMAX`, including full `8x8` and `4x4` 32-bit tiles) execute as a single
  contiguous `vec_vmu` span. On an uncached page or failed span check,
  the next state redirects the unpublished tile to `HM_TILE_RESTART`.
  This adds one cycle on fallback. The head issues no partial descriptor
  or fault before retrying element by element. A late bus response error on an
  already-retired linear tile span raises the hart's fatal error, matching the
  policy for unit-stride spans.
- All other active tiles, including masked or restarted transfers, enter `HM_TILE_RESTART` and run in ascending
  sequential index `i`. At VLEN 512 the walk computes the next line and
  element addresses in parallel and selects the result at the line boundary.
  VLEN 128 and 256 share one adder. Each element maps directly to its
  register-flat coordinate `{e_hi, line, e_lo}`
  with no staging transpose buffer. Translation, permission, PMA, alignment,
  and checked element bus errors report exact `vstart = i`; tail, prestart, and
  masked-off bytes remain undisturbed. Stride-8 span and sector shortcuts are
  disabled for tiles. With tile transfers disabled, all tile registers and
  their `always_ff` are omitted via `gen_zvvm_tile`.
- With `FROST_RVY`, the capability in `rs1` (`ddc` in Integer Pointer Mode)
  authorizes the bytes a tile accesses, not the gaps between its lines. A
  linear span is compared with the bounds as one range before translation; a
  refused span restarts through `HM_TILE_RESTART`. In the element walk each
  active element is compared alone, ahead of its translation and of any reused
  one, so the elements before a refused element complete, and the CHERI fault
  reports that element's index in `vstart` and its address in `xtval`. No
  access is made for it or for a later element.

### Integer matrix multiply-accumulate

With integer products enabled, unmasked
(`vm = 1`) integer matrix multiply-accumulate instructions (`vwmmacc.vv`,
`vqmmacc.vv`, `v8wmmacc.vv`) decode as `VARITH_M`, check `vtype`, alignment,
overlap, and `vstart == 0` at dispatch, check `vl % LMUL == 0` and capture
`o_vec_altfmt` at the ROB head (sole completion owner, no scalar reservation
station), and execute after retirement in `vec_matrix_exec` using existing VRF
read ports `0..2` (`vs2` B, `vs1` A, `vd + j` C) and write port `0`. All four
signedness combinations (`altfmt_A`, `altfmt_B` in `{0, 1}` for
signed/unsigned) are supported across `LMUL` 1, 2, 4, and 8 at `VLEN` 128
(`M = 4`), 256 (`M = 8`) and 512 (`M = 16`). Tail columns `j >= vl / LMUL` remain undisturbed,
and `vl = 0` consumes no operands and writes no VRF bytes. The synchronous
read ports still sample their default addresses in the empty state.

At VLEN 512 the accumulator group occupies v0–v15 or v16–v31.
A and B must fit in the opposite half of the file. They may overlap each
other. A full int4 tile at LMUL 8 uses eight nibbles per word, 16 rows,
64 products per output and up to 16 output columns. Two passes per
source register consume the low and high four nibbles. The group mask
covers all sixteen destination registers even for one active column.
The off-head scalar reader keeps the half-file dependency through
commit, when the arithmetic queue takes over the same mask.

At issue the matrix operation waits for all older execution owners to drain,
including a paired dot and FP instruction. The arithmetic queue reserves both
input groups and all `VLEN / 32` accumulators, even at LMUL 1. These masks
block conflicting load writes, store gathers and scalar reads until the
last write. The matrix executor owns the auxiliary ports exclusively and never
accepts a streaming successor. An interrupt or debug entry discards
unretired operations. Retired work keeps its original configuration and
finishes before a dependent context save.

Each row pair has four DSP results. `vec_matrix_int_reduce` splits packed
products and corrects borrows before forming the two 32-bit dot sums.
The executor registers the pair sums and the dot sums separately.

### Handoffs between matrix and vector work

| Shared resource | Invariant | Directed sequence |
|---|---|---|
| Register reads | Matrix issue requires an idle engine, including both FP contexts and any paired dot. While busy, the matrix unit selects ports 0 through 2. FP read-ahead cannot install the next group across this boundary. | Narrow two FP32 registers into each BF16 input, multiply, then narrow two result columns. |
| Writeback and flags | Only the matrix owner writes arithmetic port 0 during its grant. An integer beat replaces a column. Two BF16 beats write disjoint halves. FP flags and saturation retain their respective CSR reservations through their last pulses. | Divide exact and inexact lanes, consume the result in BF16, then add. Run saturating addition between two integer products. |
| Operand lifetime | Keep both inputs and every accumulator reserved to drain, even after the last input read. Port 1 can write unrelated loads. A subsequent scalar read or store of C must see the final bytes. | Reload A and B and store the last column immediately after a product. |
| Multipliers | The vector and matrix multipliers are separate. They share the auxiliary register ports. A streaming dot or packed fixed-point operation cannot join the matrix owner. | Feed a multiply into a matrix product, reuse its last column in a vector multiply-add, then feed a dot back into the next product. |
| Element groups | AES, GHASH and SHA forwarding applies only within the crypto stream. A matrix grant starts after that stream drains and does not release operands to a forwarding tap. | Queue dependent AES, GHASH and SHA groups between products. Check the two- and four-cycle handoffs. |
| Scalar results | The second ALU holds up to two scalar results on CDB input 7. Matrix head service competes for broadcast via input 6. Matrix execution writes the VRF after retirement. | Produce tile base and stride in adjacent integer operations under multiply pressure. Check the scalar results and the entire stored tile. |

The dual-unit simulation checks issue, ownership, byte enables, return
spacing and a full register dump. The CPU simulation checks tile
addresses and values through real scalar dispatch and retirement.

### BF16 matrix multiply-accumulate

With BF16 products enabled, unmasked (`vm = 1`) `vfwmmacc.vv`
(`Zvvbf16fp32mm`, independent of `Zfbfmin`/`Zvfbfmin`/`Zvfbfwma`) decodes as
`VARITH_M`, requires `mstatus.FS != Off`, `mstatus.VS != Off`, valid dynamic
`frm`, and `altfmt_A == altfmt_B == 1` at the ROB head (otherwise raising an
illegal-instruction exception), and executes under `(G=1, psm=0, RTO)`: each
`LMUL` step `s = 0 .. LMUL - 1` computes `S, s_fl = rnd_RTO_FP32(a0 * b0 + a1 * b1)`
in `vec_matrix_bf16_pair` (shared-B unsigned DSP pairing, 17 guard bits,
zero-loses exponent swap, and separate alignment-loss tracking) followed by
`C_next, a_fl = rnd_frm_FP32(C + S)` in `vec_ordered_add` (`EXP=8, FRAC=23`).

The BF16 execution parameters are independent of block size (`bs`).

| SEW | W | lambda | G | psm | rnd |
| --- | --- | --- | --- | --- | --- |
| 32 | 2 | 1 | 1 | 0 | rto |

| BF16 corner case | `S` / `C` result | `fflags` |
| --- | --- | --- |
| Absolute value of the finite two-product sum `>= 2^128` (RTO overflow) | `±0x7F7FFFFF` (`±MAXF`) | `OF \| NX` |
| Zero finite two-product sum (`a0*b0 + a1*b1 == 0`, including `-0 + -0`) | `S = +0.0` (`C = -0.0` preserved only under `RDN`) | `0` |
| Subnormal `S` | Exact when `inexact == 0`; bit-0 jammed when `inexact == 1` | `0` if exact, `UF \| NX` if inexact |
| `sNaN`, `0 * inf`, or `inf - inf` (including after `C` is already `NaN`) | Canonical `qNaN` (`0x7FC00000`); no early exit | `NV` |
| Flag-free `vfwmmacc.vv` or `vl = 0` | `o_flags_valid` stays `0` (`mstatus.FS` untouched) | `0` |

`vec_matrix_exec` processes BF16 at one half-column per cycle (`M/2` lanes,
disjoint half-register byte enables `o_wbe`, C read at `t6`, `vec_ordered_add`
`t8..t11`, write at `t12`, nonzero flag pulse at `t13`, `o_idle` at `t14`,
`CBf16Interval = 7`). A pass takes at least seven issue slots. With two
passes and one active column, slots 0 and 1 carry the first pass and
slots 7 and 8 carry the next. All four `(FROST_VECTOR_ZVVM_INT, FROST_VECTOR_ZVVM_BF16)`
combinations work at each supported `VLEN`. When both are `0`,
`vec_matrix_exec` is absent and all four compute instructions trap. Tile transfers
remain independently selectable.

### Simulated matrix throughput

[vec_matrix_bench](../../../../../sw/apps/vec_matrix_bench) multiplies M
× K by K × 8. Entries give **useful multiply-adds per simulated cycle**
with total cycles in parentheses. Each call clears accumulators, reads
both panels, computes and stores M × 8 words, and drains the stores.
Packing, warming and checks are outside the timer. Every output is
compared with a scalar sum computed before packing. Small integer BF16
inputs make both accumulation orders exact. Count M × K × 8 products
even when a loop reloads operands.

The choice of kernel depends on where the inputs and output are cached.
With VLEN 256, L1D-warmed inputs, vector-written output and 4 KiB
padding, the 32 × 128 int8 tile takes 1,600 cycles against 1,623 for
packed dots. Setting the output with scalar stores changes those counts
to 1,731 and 1,653. With vector-written output and K = 512 the counts
are 5,632 and 5,423.

With equal input storage the tile led at all four spacings in every
reported int4 and BF16 row. Compare int4 tiles with unpack + dot.
Widened int4 uses twice as many bytes. The BF16 `.vf` loop also matches
the tile's input size. For eight rows the additional `.vv` loop
replicates the inputs. The ordinary integer vector comparison below uses
compact inputs.

Each input pair has 4, 8, 12 or 20 KiB of padding before page alignment.
Compare unrounded counts at matching placements. A difference below 2%
of the slower time is a tie there. The result column names a winner only
when its lead reaches 2% at all four placements. For short int8 streams
(K = 128), small changes in execution order and placement can change the
result. We report **no stable winner** for these streams even when one
side leads in this sample.

For DDR, and warm rows where any schedule has more than 1% spread
relative to its minimum, brackets show the observed range and
parentheses the median of the four counts. The rate uses that median.
Other spacings can fall outside these ranges. In those rows, **Varies**
includes close results that fail the four-placement win rule. Other warm
rows give the 4 KiB count. All warm rows use the 80-cycle model. Unless
marked otherwise, vector stores prepared the output.

With vector-written output the 32 × 512 int8 stream has gaps below 2% at
DDR80. Packed dots lead at all four DDR160 placements. These comparisons
cover only the sampled addresses and initialization.

**Int8**

| VLEN | M × K | Inputs | Tile | Packed dot | Result |
| ---: | ---: | --- | ---: | ---: | --- |
| 256 | 32 × 128 | L1D | 20.48 (1,600) | 20.19 (1,623) | Tie |
| 256 | 32 × 128 | L1D, output from scalar stores | 18.93 (1,731) | 19.82 (1,653) | Dots |
| 256 | 32 × 128 | L2 | 20.49 (1,599) | 19.17 (1,709) | Tiles |
| 256 | 32 × 128 | DDR80 | 15.63 (2,096) [2,093–2,096] | 14.53 (2,255) [2,184–2,326] | No stable winner |
| 256 | 32 × 128 | DDR160 | 10.32 (3,176) [3,173–3,176] | 10.86 (3,018) [3,008–3,130] | No stable winner |
| 256 | 32 × 512 | L1D | 23.27 (5,632) | 24.17 (5,423) | Dots |
| 256 | 32 × 512 | L2 | 23.28 (5,631) | 23.01 (5,697) | Tie |
| 256 | 32 × 512 | DDR80 | 18.85 (6,953) [6,953–6,953] | 18.89 (6,940) [6,915–6,940] | Varies |
| 256 | 32 × 512 | DDR160 | 12.00 (10,921) [10,921–10,921] | 12.63 (10,376) [10,358–10,507] | Dots |
| 256 | 8 × 128 | L1D | 16.00 (512) | 11.38 (720) | Tiles |
| 256 | 8 × 128 | L2 | 15.97 (513) | 9.98 (821) | Tiles |
| 256 | 8 × 128 | DDR80 | 8.73 (938) [938–938] | 7.98 (1,027) [1,019–1,027] | No stable winner |
| 256 | 8 × 128 | DDR160 | 5.29 (1,549) [1,549–1,549] | 5.93 (1,382) [1,382–1,382] | No stable winner |
| 128 | 32 × 128 | L1D | 9.17 (3,575) | 11.70 (2,800) | Dots |

**Int4**

| VLEN | M × K | Inputs | Tile | Unpack + dot | Widened dot |
| ---: | ---: | --- | ---: | ---: | ---: |
| 256 | 32 × 128 | L1D | 23.76 (1,379) | 16.92 (1,937) | 20.24 (1,619) |
| 256 | 32 × 128 | L2 | 23.54 (1,392) | 16.21 (2,022) | 18.68 (1,754) |
| 256 | 32 × 128 | DDR80 | 20.39 (1,607) [1,607–1,607] | 14.76 (2,220) [2,220–2,220] | 15.41 (2,126) [2,126–2,129] |
| 256 | 32 × 128 | DDR160 | 16.94 (1,934) [1,934–1,934] | 13.20 (2,483) [2,483–2,483] | 10.90 (3,005.5) [3,004–3,050] |
| 256 | 32 × 512 | L1D | 26.53 (4,941) | 18.80 (6,972) | 24.29 (5,397) |
| 256 | 32 × 512 | L2 | 26.51 (4,944) [4,944–4,944] | 18.67 (7,019) [7,019–7,019] | 22.75 (5,761.5) [5,709–5,794] |
| 256 | 32 × 512 | DDR80 | 25.37 (5,166) [5,165–5,216] | 18.19 (7,205) [7,192–7,205] | 18.76 (6,986) [6,980–6,986] |
| 256 | 32 × 512 | DDR160 | 20.71 (6,328) [6,220–6,328] | 16.49 (7,947) [7,947–7,947] | 12.74 (10,288) [10,265–10,514] |
| 256 | 8 × 128 | L1D | 17.50 (468) | 8.62 (950) | 11.22 (730) |
| 256 | 8 × 128 | L2 | 17.25 (475) | 8.16 (1,004) | 9.89 (828) |
| 256 | 8 × 128 | DDR80 | 11.24 (729) [729–729] | 6.88 (1,190) [1,189–1,190] | 7.96 (1,029) [1,029–1,029] |
| 256 | 8 × 128 | DDR160 | 8.41 (974) [974–974] | 6.02 (1,361) [1,361–1,361] | 5.70 (1,438) [1,438–1,438] |
| 128 | 32 × 128 | L1D | 11.25 (2,913) | 9.04 (3,624) | 11.64 (2,814) |

**BF16**

| VLEN | M × K | Inputs | Tile | Widening `.vf` | Widening `.vv` |
| ---: | ---: | --- | ---: | ---: | ---: |
| 256 | 32 × 128 | L1D | 6.15 (5,327) | 2.40 (13,662) | — |
| 256 | 32 × 128 | L2 | 6.16 (5,322) | 2.40 (13,672) | — |
| 256 | 32 × 128 | DDR80 | 5.92 (5,535) [5,530–5,535] | 2.37 (13,842) [13,842–13,842] | — |
| 256 | 32 × 128 | DDR160 | 5.09 (6,432) [6,301–6,432] | 2.30 (14,248) [14,248–14,248] | — |
| 256 | 32 × 512 | L1D | 6.34 (20,687) | 2.44 (53,641) | — |
| 256 | 32 × 512 | L2 | 6.34 (20,682) | 2.44 (53,655) | — |
| 256 | 32 × 512 | DDR80 | 6.25 (20,968) [20,968–20,968] | 2.43 (53,843) [53,842–53,846] | — |
| 256 | 32 × 512 | DDR160 | 5.65 (23,193) [23,067–23,319] | 2.41 (54,410.5) [54,318–54,566] | — |
| 256 | 8 × 128 | L1D | 5.63 (1,455) | 1.04 (7,873) | 1.59 (5,158) |
| 256 | 8 × 128 | L2 | 5.64 (1,453) | 1.04 (7,885) | 1.63 (5,031) |
| 256 | 8 × 128 | DDR80 | 4.67 (1,756) [1,756–1,771] | 1.02 (8,036) [8,004–8,036] | 0.83 (9,924.5) [9,866–9,973] |
| 256 | 8 × 128 | DDR160 | 3.25 (2,517) [2,517–2,517] | 1.00 (8,164) [8,164–8,164] | 0.51 (16,042.5) [15,922–16,163] |
| 128 | 32 × 128 | L1D | 2.85 (11,509) | 0.66 (49,444) | — |

#### Input and output storage

Both compact int4 factors hold signed nibbles. The dot kernel moves each
nibble to the upper half of a signed byte and shifts the accumulated sum
right by eight before storing. Widened dots start with sign-extended
bytes in memory. Compact layouts take (M + 8) × K × bits / 8 bytes.
Output C takes 32M bytes. The following sizes exclude padding.

| M × K | Int4 | Int8 or widened int4 | BF16 | Output |
| --- | ---: | ---: | ---: | ---: |
| 32 × 128 | 2,560 | 5,120 | 10,240 | 1,024 |
| 32 × 512 | 10,240 | 20,480 | 40,960 | 1,024 |
| 8 × 128 | 1,024 | 2,048 | 4,096 | 256 |

The small BF16 `.vv` case uses 32,768 bytes, eight copies of each
factor. The BF16 pair datapath is internal to Zvvm. There is no separate
pair instruction to time. These products exclude block scales,
conversion and inference. Q4_0 weights with Q8_0 activations would
require splitting each activation for the four-bit matrix instruction.

#### Ordinary vector arithmetic

Each row compares the fastest ordinary vector schedule measured for that
shape and preparation with tiles and compact packed dots. All three use
identical logical matrices, the same hardware, 4 KiB padding and the
80-cycle model. The ordinary vector program has its own binary and data
layout, so these are individual measurements. Packing matches the
instructions. Each schedule stores 32-bit results and passes the same
scalar check.

The number in each schedule name gives the output group size per column.
`word` extends signed bytes to 32 bits and uses `vmacc.vx`. `widen`
extends to 16 bits and uses `vwmacc.vx`. The byte loops and the `nib`
loops try m1, m2, m4 and m8 wherever the height permits. The m4 and m8
byte loops split the columns into groups of four and two respectively
and load the corresponding A rows again for each group. The m8 `nib`
loop handles four columns per group. The `nib` loops unpack signed
nibbles in the timed region and accumulate into signed 16-bit lanes.
With K ≤ 512, a single product is between −56 and 64. Starting at −1
keeps every partial sum in range, including a row of 512 products of 64.
Sign extension and a final addition restore the exact sum.

| VLEN | M × K | Format | Inputs | Best RVV | Tile | Packed dot |
| ---: | ---: | --- | --- | ---: | ---: | ---: |
| 256 | 8 × 128 | Int4 | DDR80 | `nib1` 1.68 (4,879) | 11.24 (729) | 6.88 (1,190) |
| 256 | 8 × 128 | Int4 | L1D | `nib1` 1.79 (4,574) | 17.50 (468) | 8.62 (950) |
| 256 | 8 × 128 | Int4 | L2 | `nib1` 1.78 (4,600) | 17.25 (475) | 8.16 (1,004) |
| 256 | 8 × 128 | Int8 | DDR80 | `word1` 1.44 (5,690) | 8.73 (938) | 7.98 (1,027) |
| 256 | 8 × 128 | Int8 | L1D | `widen1` 1.56 (5,252) | 16.00 (512) | 11.38 (720) |
| 256 | 8 × 128 | Int8 | L2 | `word1` 1.53 (5,364) | 15.97 (513) | 9.98 (821) |
| 256 | 32 × 128 | Int4 | DDR80 | `nib4` 6.60 (4,967) | 20.39 (1,607) | 14.76 (2,220) |
| 256 | 32 × 128 | Int4 | L1D | `nib4` 7.01 (4,674) | 23.76 (1,379) | 16.92 (1,937) |
| 256 | 32 × 128 | Int4 | L2 | `nib4` 6.97 (4,699) | 23.54 (1,392) | 16.21 (2,022) |
| 256 | 32 × 128 | Int8 | DDR80 | `widen4` 3.32 (9,873) | 15.63 (2,096) | 15.00 (2,184) |
| 256 | 32 × 128 | Int8 | L1D | `widen4` 3.41 (9,601) | 20.48 (1,600) | 20.19 (1,623) |
| 256 | 32 × 128 | Int8 | L1D, output from scalar stores | `widen4` 3.39 (9,665) | 18.93 (1,731) | 19.82 (1,653) |
| 256 | 32 × 128 | Int8 | L2 | `widen4` 3.41 (9,610) | 20.49 (1,599) | 19.17 (1,709) |
| 256 | 32 × 512 | Int4 | DDR80 | `nib4` 7.50 (17,467) | 25.13 (5,216) | 18.19 (7,205) |
| 256 | 32 × 512 | Int4 | L1D | `nib4` 7.46 (17,577) | 26.53 (4,941) | 18.80 (6,972) |
| 256 | 32 × 512 | Int4 | L2 | `nib4` 7.67 (17,087) | 26.51 (4,944) | 18.67 (7,019) |
| 256 | 32 × 512 | Int8 | DDR80 | `widen4` 3.45 (37,938) | 18.85 (6,953) | 18.89 (6,940) |
| 256 | 32 × 512 | Int8 | L1D | `widen4` 3.51 (37,307) | 23.27 (5,632) | 24.17 (5,423) |
| 256 | 32 × 512 | Int8 | L2 | `widen4` 3.51 (37,316) | 23.28 (5,631) | 23.01 (5,697) |
| 128 | 32 × 128 | Int4 | L1D | `nib8` 4.19 (7,815) | 11.25 (2,913) | 9.04 (3,624) |
| 128 | 32 × 128 | Int8 | L1D | `widen4` 1.74 (18,877) | 9.17 (3,575) | 11.70 (2,800) |

#### Input placement and output preparation

A dry run on zero data exercises all kernel paths with the cycle event
disabled. For L2 a vector sweep warms the panels and the next 1,024
bytes for speculative reads. L1D adds two scalar sweeps over the inputs,
up to cache capacity. Only scalar loads can hit L1D directly. The vector
memory unit (VMU) uses the coherent line client. DDR80 and DDR160 start
with untouched copies at fixed model latencies of 80 and 160 cycles.
Later accesses in the same call can hit cache.

The main sweep initializes C before each call. Vector stores write the
complement of the reference and vector loads check it. A separate
control repeats the warm 32 × 128 int8 calls after the sweep, using
scalar stores to initialize C to the same words. If scalar code has
cached C, the VMU must reclaim the lines. Scalar reads alone can affect
the comparison. With VLEN 256, L1D-warmed 32 × 128 int8 inputs and 4 KiB
padding, reading each sector of the vector-written output with scalar
code just before timing gave 1,731 cycles for tiles and 1,677 for dots.
This control changes the code leading into the timed call as well as
cache state.

Order also matters. In a separate VLEN 256 check at 4 KiB padding the
eight-row int8 tile, widened int4 dots and int8 dots ran first in that
order and then in reverse in another run. The two int8 calls at DDR160
took 1,419 and 1,382 cycles in the first run and 1,426 and 1,428 in the
second, listing tiles first each time.

In the sixteen standard runs no timed call fetched code from DDR. No
warm call issued or received a DDR read of an operand line. The table
counts DDR read requests and returns during the warm calls, summed
across the four placements. Some earlier requests returned inside a
timed call. Padding belongs to a panel allocation. Gaps follow the
reference answers before page alignment. L1D misses are event counts and
can occur even after warming.

| VLEN / latency | Warm calls | Padding reads | Padding returns | Gap reads | Gap returns | L1D misses |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 256 / 80 | 184 | 0 | 0 | 0 | 1 | 2818 |
| 256 / 160 | 184 | 8 | 8 | 0 | 4 | 2840 |
| 128 / 80 | 28 | 0 | 0 | 0 | 0 | 4 |
| 128 / 160 | 28 | 0 | 0 | 0 | 0 | 4 |

For example, at 4 KiB padding the eight-row BF16 `.vv` loop took 5,158
cycles after scalar warming and 5,031 after vector warming. The filter
forced 1,024 probes in the first case and skipped 1,023 in the second.

#### What limits each loop

The int4, int8 and BF16 tile loops use `v8wmmacc.vv`, `vqmmacc.vv` and
`vfwmmacc.vv`. With VLEN 256 and 32 rows two eight-row tiles share each
m4 group of B. Each tile holds results in eight registers. At a row
change the loop starts the next input loads, stores the first result and
starts a new tile with the second result still live. The small
single-tile case spends a larger fraction of time starting loads and
draining stores.

The byte dots use `vdot4a.vx` at m2 for 16 rows (eight at VLEN 128),
leaving two m8 banks for A. The eight-row case at VLEN 256 uses m1. Both
interleave scalar loads of column pairs with dots. The m2 loop starts
refilling the other bank after four dots. At a row change it starts
storing columns 0–3 before finishing 4–7. Dense int4 also needs scalar
and vector instructions to unpack nibbles in two m4 banks.

Compact BF16 uses `vfwmaccbf16.vf` at m2 to update four columns at a
time. The loop loads the next A group during the current updates. The
small `.vf` case uses mf2. Replicating inputs for `vfwmaccbf16.vv` at m4
raises VMU and DDR traffic.

At VLEN 256 a dot beat updates eight words with four byte products each.
Single-beat m1 dots start at least two cycles apart, limiting them to 16
products per cycle. An m2 dot can use both cycles. Each integer matrix
beat updates one column, with 32 products per active cycle. Int4 makes
two passes over the nibbles in each register. BF16 updates half a column
for eight products per beat. Active-cycle peaks halve at VLEN 128.

`vec_matrix_exec` reads B and A through two registered stages on ports 0
and 1. Port 2 reads the accumulator and write port 0 updates it. Integer
read, write and earliest reread are at t4, t7 and t8. The BF16
equivalents are t6, t12 and t13. For N columns, consecutive passes
require max(N, 4) integer or max(2N, 7) BF16 slots. The last pass needs
no padding.

In `vec_unit`, `pop_mx_exec` requires an idle arithmetic engine and no
conflicting load. The `non_grp_rw_mask_q` and `non_grp_wr_mask_q` masks
reserve sources and destination until the engine is idle. Loads into
other registers can overlap. At VLEN 256, the shortest interval between
full m4 tiles includes one acceptance cycle, two preparation cycles, 32
or 64 active beats and a drain of seven integer or thirteen BF16 cycles.

#### Measured issue costs

The following counts are for 32 × 128 inputs at VLEN 256, warmed in L1D,
with vector-written output and 4 KiB padding. The load column counts
register writes from the VMU while the matrix unit was busy, followed by
all register writes from the VMU. The interval is the shortest measured
gap between issues.

| Format | Cycles | Issues | Interval | Active cycles | Overlapping / total loads |
| --- | ---: | ---: | ---: | ---: | ---: |
| Int4 | 1,379 | 16 | 74 | 1,024 | 88 / 96 |
| Int8 | 1,600 | 32 | 42 | 1,024 | 180 / 192 |
| BF16 | 5,327 | 64 | 80 | 4,096 | 376 / 384 |

The int8 tile spends 88 cycles before the first issue, 1,024 cycles on
useful products, 320 on acceptance, preparation and drain, and 89 after
the last nominal interval. Of 31 issue gaps, 28 are at the 42-cycle
minimum. The rest cost 79 extra cycles. Packed dots have 1,024 useful
beats, with 467 of 511 gaps at the two-cycle minimum.

At VLEN 128 four 4 × 4 integer tiles share operands. On the warm 32 ×
128 product with 4 KiB padding, 117 of 127 int8 gaps are at the 26-cycle
minimum. The BF16 loop reuses each m8 group of A across two sets of four
columns. It reaches its 80-cycle minimum in 64 of 127 gaps.

#### Estimates with the same memory path

Each column changes one thing for the VLEN 256, L1D-warmed 32 × 128 case
above. Entries are estimated cycles saved. The last column also gives
estimated useful products per cycle in parentheses. The savings cannot
be added together.

| Format | Earlier loads (within blocks + around stores) | Shorter pass | Less setup | Overlap drains | 2× arithmetic |
| --- | ---: | ---: | ---: | ---: | ---: |
| Int4 | 0 + 0 | 0 | 26 | 91 | 416 (34.03) |
| Int8 | 0 + 42 | 0 | 56 | 192 | 368 (26.60) |
| BF16 | 0 + 0 | 0 | 122 | 793 | 1,952 (9.71) |

For each issue gap, let R be the cycles from issue until the last
required input register of the next instruction is ready. Let I be the
minimum issue interval. Earlier loads could save max(0, R − I) per gap,
assuming earlier delivery is possible and all other delays stay fixed.
With DDR80 and the same padding, this gives 289 cycles within blocks and
53 around stores for int8. Store order can change these gaps.

Shorter accumulator spacing alone saves zero. Full passes already
satisfy both spacing rules. The other columns remove two preparation
cycles, start independent work during the previous drain, or halve the
number of active beats. For an interval reduction d, replay each gap
with R fixed relative to issue. The saving is max(I, R) − max(I − d, R).
Keep startup, the last drain and gaps crossing stores or a row change
fixed. Closer requests can increase contention, so these estimates are
optimistic.

Doubling multipliers alone leaves the schedule unchanged. The last
column assumes that reductions keep up. Int4 can use both halves of the
same A and B registers. Int8 needs the next operand pair buffered. BF16
would need a full column of ordered additions each cycle.

#### Reproduction

CI skips these two benchmarks. Run them manually. Use fixed DDR latency,
zero jitter, no reordering and no randomized DDR profile. This runs all
sixteen placement cases and the ordinary vector comparison at both
widths. The default padding is 4 KiB.

```sh
export FROST_COCOTB_MEM_CONFIG=ddr
unset FROST_MATRIX_COMPARE
for v in 256 128; do
    for p in 4 8 12 20; do
        for l in 80 160; do
            FROST_MATRIX_PAD_KIB=$p DDR_MODEL_LATENCY=$l \
                ./scripts/frost.py cocotb vec_matrix_bench_v$v || exit 1
        done
    done
    FROST_MATRIX_COMPARE=rvv FROST_MATRIX_PAD_KIB=4 DDR_MODEL_LATENCY=80 \
        ./scripts/frost.py cocotb vec_matrix_bench_v$v || exit 1
done
```

Read cycles from the program output. The issue and traffic counts use
additional simulation observations of arithmetic grants, memory
responses and register writes between the event-9 counter boundaries.
The separate output-read and order checks require edits to the
preparation sequence.

## Packed byte dot products

The vector build enables the packed 4x8-bit dot products by default.
`Zvdot4a8i` (formerly `Zvqdotq`) uses the `vdot4a*` mnemonics in
[draft 0.7](https://github.com/riscv/riscv-isa-manual/blob/df736009d09ccf8f7dfebf8eabefa7de9261efdf/src/unpriv/vector-dot.adoc),
with the same encodings as the earlier `vqdot*` mnemonics. Define
`FROST_VECTOR_DOT4=0` when compiling the RTL to make all seven encodings
illegal. A build with `VECTOR=0` also rejects them.
The draft is unratified. Its OP-V decode in `riscv_pkg::vector_dot4`
uses opcode `0x57`, funct3 `010` (vv) or `110` (vx) and either mask
setting. It has no `misa` bit. A generated vector device tree lists both names
for software that checks either spelling. `FROST_VECTOR_DOT4=0` and the boot
packer's `--no-zvdot4a8i` each omit both.

| funct6 | OPMVV | OPMVX | Byte signs in vs2 and vs1/rs1 |
| --- | --- | --- | --- |
| 101000 | `vdot4au.vv` | `vdot4au.vx` | unsigned, unsigned |
| 101010 | `vdot4asu.vv` | `vdot4asu.vx` | signed, unsigned |
| 101100 | `vdot4a.vv` | `vdot4a.vx` | signed, signed |
| 101110 | reserved | `vdot4aus.vx` | unsigned, signed |

The earlier mnemonics are `vqdotu`, `vqdotsu` and `vqdot` for the first
three rows and `vqdotus.vx` for the last. For unsigned by signed vector
operands, exchange the sources of `vdot4asu.vv`. Each active e32 element
adds four corresponding byte products to its old value modulo 2^32. The
scalar forms broadcast the low word of rs1. The operation leaves `vxsat`
unchanged. FROST preserves masked, tail and prestart elements under all
policy settings. A legal e32 group uses mf2, m1, m2, m4 or m8 and ordinary
same-width overlap rules. The bytes are packed inside 32-bit elements, so
every other SEW traps. A masked instruction with v0 as a vector source or
destination traps, as does every encoding while `mstatus.VS` is Off.
Configuration clamps `vl`. A restart at or above VLMAX traps. A restart in
the tail leaves the destination unchanged. A successful instruction clears
`vstart` even when the body is empty.

The lane registers the two signedness controls with the operands.
Each 64-bit multiply lane reuses eight signed
9×9 multipliers. Two registered
addition levels form four 17-bit pairs and two 18-bit sums alongside
the last multiplier stage and product assembly. The existing e32
accumulators add the sign- or zero-extended sums to the old destination
with the same six-cycle lane latency.

## Integer division

`vec_div_lane` implements radix-4 restoring division with leading-zero
quotient-length skipping and early exits over the 64-bit extended operand
interface driven by a four-lane pool in `vec_int_exec`.

Before checking a group, the divider records which slice of `v0` to use and
which elements are in range. It uses the incoming mask for the first group and
a saved copy for later groups. It skips empty groups in the check cycle.

The pool snapshots active elements into a pending mask. Groups of four
find their first pending element in parallel. The lowest nonempty group
supplies a one-hot selection for both operands. A launch clears that bit
and records the binary index for writeback. When all lanes are occupied,
the selection waits with the pending mask. Masked elements take no
launch slots.

- Divide by zero, `|a| < |b|`, `|b| == 1` (including `INT_MIN / -1` at every
  SEW), and `|a| == |b|` finish in two cycles (`ST_PREP`).
- Power-of-two divisors (`|b| = 2^k`, `k >= 1`) reuse the 128-bit alignment
  shifter and mask with `|b| - 1` to finish in three cycles (`ST_ALIGN`).
- General divisions run `floor((clz(|b|) - clz(|a|)) / 2) + 1` radix-4 steps
  (`1..32`, producing two quotient bits per cycle via three parallel 67-bit
  trial subtractions) followed by a registered sign stage (`ST_SIGN`), giving
  worst-case lane latencies of 8/12/20/36 cycles for SEW 8/16/32/64.
