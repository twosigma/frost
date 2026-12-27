# Ordered floating-point accumulation

`vec_ordered_add` adds a pair of raw FP16, FP32 or FP64 values with one
rounding. FP16 uses three registers for magnitude sorting, alignment and
addition, and combined normalization and rounding/packing. FP32 separates
normalization into a fourth register. FP64 separates alignment from addition
for five registers. A dependent operation may consume the output on the next
edge, giving three, four or five clocks per step. Independent pairs can
arrive each clock. Reset clears the valid pipeline.
Magnitude ordering selects the significands, sign and maximum exponent.
FP64 registers both directional exponent distances, each saturated to the
alignment width, alongside the magnitude ordering. Its alignment stage chooses
the registered distance, so subtraction precedes that choice. FP32 bounds both
directional distances before selecting with an effective-exponent comparison
and capturing the result in the first register. Equal effective exponents give
zero distance regardless of the significands' order.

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
request until its completion. A widening request also holds its operands and
rounding mode that long. One `vec_f2f_widen` serves both source formats: the
exact conversion passes through two register stages (`u_widen` plus
`converted_q`/`signaling_q`), the add starts two cycles after
the request, and the conversion's NV flag follows the result. This gives
six or seven clocks through the widening unit before executor state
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
three, four or five clocks for native operations and six or seven when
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

For `vfredosum` and `vfwredosum`, the unit skips inactive elements.
A beat that finds the queue empty goes straight to the operand register.
With active elements waiting, same-width additions start three, four or
five clocks apart for FP16, FP32 or FP64, including across register
boundaries. An empty beat can delay the next launch. A widening addition
holds its element, running sum and rounding mode until its result returns.
The next addition starts one clock later, giving seven clocks between
FP16 to FP32 launches and eight between FP32 to FP64 launches.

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
the destination adder's three, four or five clocks. Only active conversions
and actual additions supply flags. Thus masks, values and rounding modes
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
idle, or check the saved masks of an owner that shares its ports. A load's
descriptor launches only once the issue queue is empty, so every older FP
instruction then has an owner whose registers the load is checked against. With
early loads a retired load may launch sooner, but it writes no register before
every older instruction has issued and released the load's registers.
With `SUM_UNIT=0`, FP16 sums use the exclusive serial `vec_ordered_sum` path
(with `SUM_UNIT=1`, FP16 sums execute in `vec_fp_sum` while still keeping
FP-context issue exclusivity). FP compares (`vmfeq`..`vmfge`)
stream up to `LANES` elements per cycle into a snapshot of old `vd` and emit one final mask write
if any element is active.
With two or four lanes, `vfredmin.vs` and `vfredmax.vs` stream up to `LANES`
elements per cycle across all miscellaneous lanes using a bounded
partial-accumulator pool (`LANES + 1` entries) seeded with `vs1[0]`, collapse
remaining partials, and emit one final write when `vstart < vl`. Masking every
element preserves raw `vs1[0]` with zero flags. Both remain exclusive among FP
contexts.

`VECTOR_FP_LANES` selects the executor's `LANES` at elaboration. VLEN 128
requires two. VLEN 256 and 512 allow two or four. X3 defaults to four
and VCU118 to two with vectors enabled. Simulation defaults to four at the
larger widths. Both full lanes handle every operation. The optional two
`vec_fp_fma_lite_lane` instances handle FMA and miscellaneous operations.
See [lane selection and resource use](../../../../../docs/vector_fp_lanes.md).

The numeric build option `FROST_VEC_FP_ROLLING` defaults to `1` at VLEN 256. Set it
to `0` to disable read-ahead within one instruction. The production engine also
requires split issue, predecoded overlap, registered hazards, two or four
lanes, VLEN 256 and registered VRF data.
Elaboration of `cpu_ooo` fails if the option is set without the vector unit or
at another VLEN. The register file keeps its five reads and two writes. A
nonempty stream must start at element zero. This applies to same-width
streaming arithmetic (`vfadd`, `vfsub`, `vfmin`, `vfmax`, `vfsgnj`/`jn`/`jx`,
`vfmul`, `vfrsub.vf` and all eight FMA forms `vfmadd` through `vfnmsac`),
same-width `vfcvt` and `vfclass` at FP16, FP32 and FP64, widening arithmetic
(`vfwadd`, `vfwsub`, `vfwadd.w`, `vfwsub.w`, `vfwmul` and `vfwmacc` through
`vfwnmsac`) and widening `vfwcvt` at FP16 and FP32, and FP16 `vfwcvtbf16.f.f.v`
and `vfwmaccbf16.{vv,vf}` when `Zvfbfmin`/`Zvfbfwma` is enabled and
`Bf16Rolling` is `0` (including four lanes at VLEN 256), whenever
overlap is allowed, the widest operand spans multiple registers and neither
side uses forwarding. Four-lane builds also admit BF16 narrowing under
these conditions. Operations outside FMA/misc (`vfdiv`, `vfsqrt`, `vfcvt`,
`vfrec7`, `vfrsqrt7`, and BF16 conversions) dynamically step at `beat_width=2`
on the two full lanes. Other narrowing conversions (`vfncvt.*`), non-streaming
operations and iterative operations remain excluded. The executor keeps
the entire mask and uses absolute element offsets. For multi-beat register
groups, the penultimate beat saves the last beat and replaces the operand
snapshot. For effective four-wide streams (`beat_width=4`) whose widest
operand is FP64 (4-lane FP64 FMA/misc and FP32-to-FP64 widening
FMA/add/sub/mul, giving `last_pair == 0`, one beat per 256-bit register),
`roll_single` reads ahead by three words and
extracts each arriving word directly. Conversions producing FP64 step at
`beat_width=2` on the two full lanes and therefore take two beats per 256-bit
register (`roll_short`). A masked beat can step without launching any lane. A
stall holds the beat and snapshot. In a one-beat or two-beat row, a
stall when a new word is due can let later responses pass it. Discard
outstanding read tags, finish the current row and rebuild the next address
from the element index. This refill restarts read-ahead. The leading tag
bounds further requests by the last used row.

Each optional capture checks the arriving owner, word, route and used
physical rows on the step itself. A mismatch also discards the tags and
rebuilds the address. After a mismatch the remaining rows of this
instruction use ordinary refills. Ordered sums keep their boundary reads.

Admission retains the complete register masks and waits for the producer's
final step and context permission. Every configuration registers the strobe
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

# Segment accesses to devices

The vector unit checks translation, permissions and alignment for the
whole segment before issuing any field. It then accesses device registers
one field at a time. An error response on a later field leaves earlier
accesses in effect. Restarting at `vstart` repeats those accesses. So does
continuing after a fault-only-first load shortens `vl`. Use segment instructions on
device registers only when every register in the segment accepts the access.

# Faster memory context turnaround

The numeric build option `FROST_VEC_FAST_TURN` defaults to `1`. When enabled
it saves a cycle at two points when a memory instruction finishes:

* A load frees its registers in the cycle of its last register write. With `0`
  it frees them one cycle later. An instruction that waits for the
  loaded data therefore issues one cycle sooner. When both contexts finish in
  the same cycle, one of them completes a cycle after the other. A load that
  has to wait for this no longer keeps its registers.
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
  load's registers.
* Stores, and loads that run at the ROB head, keep ordered admission.

`vec_vmu` has a parameter of its own, `EARLY_LOAD`, which `vec_unit` sets.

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
and compares the stride later. A strided load that fails a condition waits for
the backend to drain and then runs element by element or sector by sector, as
with `0`. An empty load has no run: it publishes two invalid segments and no
descriptor, as with `0`. A load whose page turns out to be uncached falls back
to its run after the translation.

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
and `vec_stride_test` run with either value. CI builds only the default.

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
  operation. Early preparation is restricted to unmasked unit-stride
  operations and, with `FROST_VEC_STRIDE_SPAN=1`, unmasked single-field
  strided word loads. It performs no port 4 read. Serial runs wait for the VMU to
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
nonempty, start at zero and match in LMUL and transfer size (with cross-width
streaming allowed across SEW32 AES, SHA-256 and GHASH at VLEN 256 and 512).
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
128 bits at VLEN 128 and 256 bits at VLEN 256 or 512. At VLEN 512 the two
data beats write disjoint halves of a register. The executor retains the
instruction until the last result drains. These instructions do not use
the early stream handoff.

For `vnclip[u]`, ports 0 and 2 read adjacent wide source registers at
VLEN 128 and 256. At VLEN 512 port 0 supplies a whole wide register per
beat. Ascending reads consume each source before a low-part overlapping
destination can overwrite it. Shift stages preserve the guard bit and
accumulate discarded low bits for all four `vxrm` modes. `vsmul` reuses the
packed multiply lanes and bypasses the MAC forwarding ring. Only enabled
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
Only scalar insert still takes the single-element path.

The `vec_fixed_bench` application checks results and saturation with a
scalar reference and reports cycles for each operation and element width.
It also measures ordinary multiply, reduction and slide controls.

## Integer multiply and reduction

`vec_int_exec` sends up to four 64-bit multiply lanes (`128` bits/beat at VLEN
128, `256` bits/beat at VLEN 256/512; widening up to two lanes = `128` dest
bits/beat at VLEN 128, `256` dest bits/beat at VLEN 256/512) each cycle across
register boundaries, a 128-bit (VLEN 128) or 256-bit (VLEN 256/512) reduction
beat each cycle into the parameterized `vec_red_unit` tree, and (via
`vec_mask_unit`) 64-bit mask-unit beats for `vmsbf.m`, `vmsof.m`, `vmsif.m`
(64 mask bits/cycle) and `viota.m`/`vid.v` (`64/SEW` elements/cycle).
Mask-unit operations snapshot `vs2`, `v0`, and (for scans) old `vd` once before
their first writeback, preserving prestart, masked-off and tail bits/bytes.
Vector slides (`vslideup`, `vslidedown`, `vslide1up`, `vslide1down`) stream one
full `VLEN`-bit destination register per cycle across adjacent source register
pairs through a two-stage registered coarse-then-fine byte barrel shifter
(descending order for slide-up, ascending order for slide-down, keeping
overlapping `vd == vs2` groups hazard-free and preserving undisturbed elements
via byte enables). Scalar gathers (`vrgather.vx`, `vrgather.vi`) fetch the
indexed element once and broadcast one full `VLEN`-bit register per cycle;
vector gathers (`vrgather.vv`, `vrgatherei16.vv`) pipeline index extraction
with source gather reads at one element per cycle (using a snapshotted single
`vs2` register at `LMUL <= 1`), with constant operand-independent latency across
slides and gathers. `vcompress.vm` captures `vs1` once and scans one `vs2`
element per cycle into a `VLEN`-bit staging buffer, flushing each full or final
partial destination register with exact non-zero byte enables.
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
edge as the older instruction's last read. Explicit sources, including
the reduction seed and `v0` when masked, must be clear of earlier writes.
When an instruction needs its old destination, that input must also be
clear, except for in-place late-`z` MACs (`vmacc`, `vnmsac`, `vdot4*`, and
`vwmacc*`; never `vmadd`/`vnmsub` or non-MAC widening products). A dedicated
10-deep multiplier bypass ring forwards Stage-6 multiplier writes per byte into
Stage-5 non-widening and Stage-6 widening accumulators across distances `1..10`,
while every multiply beat refreshes `old_vd` directly from VRF port 2 so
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
instruction execute beside packed dots at VLEN 256 (set it to `0` to disable
port sharing). The register file keeps its five reads and two writes, and the
FP executor uses the ports in clocks the integer side leaves free. The cocotb
runner and the FPGA build accept only an explicit `0` or `1`. On cores without
the vector unit, packed dots or VLEN 256, the default cleanly gates port
sharing off while an explicit `FROST_DOT_FP_PAIR=1` fails elaboration of
`cpu_ooo`.

These unmasked forms share the ports when they start at zero and fill their
register groups:

| Role | Instructions |
| --- | --- |
| Dot | `vdot4a.vx`, `vdot4aus.vx` at e32, m4 |
| FP | `vfcvt.f.x.v`, `vfmacc.vv` at e32, m4 and `vfwmul.vf` at e16, m2 |
| Group | `vand.vi`, `vsra.vi` at e8, m4 and `vmv.v.x` at e32, m4 |

An FP instruction joins a running dot when it neither reads nor writes a
register that the outstanding dots write, and writes none that they read.
Until it has drained, the arithmetic queue issues only dots and group forms
with no register in conflict with it. A group form reads through the same
ports, so it also waits until the integer executor is idle and the FP
instruction has sampled its last operand. All other arithmetic waits for the
FP instruction to drain. Each decision for the queue head is registered, and
a pop clears it. Loads and stores follow the same rules as without sharing:
they start after all older arithmetic has issued, when no register is in
conflict.

A 4-lane dot reads the VRF on every beat (`4` beats per e32, m4 instruction)
and announces each read a clock ahead on `o_rd_slot_next`. When a paired FP
instruction requests the read ports on `o_rd_req_next`, `vec_engine` asserts
`i_pair_yield` to suppress `o_rd_slot_next` for that clock, grants FP on the
next edge (`fp_rd_grant_q`), and asserts `i_pair_grant` to pause the integer
multiplier read for that single clock (re-announcing the paused beat once it
resumes). Read-ahead within an instruction is off for an FP instruction that
shares the ports.

The integer executor and the group pipeline also keep write port 0. A sharing
FP instruction collects each result register in `vec_fp_pair_queue`, which
writes it whole in a clock when neither of them writes. An instruction writes
at most four registers and the queue holds four, so it never applies
backpressure. The FP context releases a register with the actual write.

Once a register has waited 32 clocks, `vec_unit` grants issue to no more dots
or group forms until it is written. The grant is a register, so an
instruction that received it one clock earlier can still issue. After that
the FP register waits only for the writes of instructions that have issued.
The limit does not apply to loads and stores.

Register results, FP flags and `vxsat` match the exclusive schedule. The gain
depends on the program. A dot followed by an independent FP instruction runs
faster if that instruction arrives early. A joined instruction keeps the next
FP instruction out until it has drained, while two FP instructions that run by
themselves can overlap. A 4-lane e32, m4 dot accepts a join in 13 successive
clocks (`ALONE = 15`, `JOINS = 13`). With read-ahead enabled, a multiply does
not join in the last ten of them if an FP instruction is next in the queue. The
table gives the clocks from the first FP issue to the next FP issue. The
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
uses exclusive ports and `vec_dot_fp_pair_sum` adds a separate sum unit to
the shared ports. All three disable FP read-ahead and BF16.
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
| `FROST_VECTOR_BF16_ROLLING` | follows `FROST_VECTOR_ZVFBFMIN` | Look ahead one group with Zvfbfmin on two-lane VLEN 256 builds only |
| `FROST_VECTOR_ZVFH` | 1 | Vector binary16 arithmetic, independent of BF16 and Zvfhmin |

Elaboration of `cpu_ooo` fails if a switch is not `0` or `1`, if
`FROST_VECTOR_BF16_ROLLING=1` is requested outside `VECTOR=1` with `VLEN=256`,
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
The dedicated `Bf16Rolling` path applies to registered two-lane VLEN 256
streams starting at zero with more than eight elements. With four lanes
at VLEN 256, `Bf16Rolling` is disabled. The general `FROST_VEC_FP_ROLLING`
path covers both BF16 conversions and the MACs when enabled. Narrowing
consumes four pairs from each FP32 source register. The source advances
every group and the BF16 destination advances every second group. The
executor checks both addresses against these strides before installing
the data. A missing read token falls back to the ordinary register read
sequence. Restarts, shorter streams and other configurations use the ordinary
sequence throughout.

`fpga/common/bf16.py` supplies verification profiles and guards device-tree
publication. Every BF16 profile publishes its enabled tokens in both ISA
properties. BF16 read-ahead needs VLEN 256 and does not change the list.
These extensions use the existing FP and vector CSRs and have no separate
misa bit.

## Integrated Matrix Extension switches and `vtype` state

Four numeric compilation switches control the Integrated Matrix Extension
(`Zvvm` 0.9.0) across the RTL build. Each switch accepts only the literal `0`
or `1`. The three datapaths default to `1` when the vector unit is present
and VLEN is 128 or 256. They default to `0` in scalar builds and at VLEN 512.
The state switch adds the upper fields independently. Any enabled datapath
also needs those fields, even with the state switch at zero.

| Switch | Default | Effect |
| --- | --- | --- |
| `FROST_VECTOR_ZVVM_STATE` | 0 | Requests the upper `vtype` fields (`lambda`, `bs`, `altfmt_A`, `altfmt_B`) even with all datapaths disabled |
| `FROST_VECTOR_ZVVM_TILE` | By geometry | Tile load and store instructions (`Zvvmtls` and `Zvvmttls`) through the vector memory path |
| `FROST_VECTOR_ZVVM_INT` | By geometry | Enables integer matrix multiply-accumulate (`Zvvi16i32mm`, `Zvvi8i32mm`, `Zvvi4i32mm`: `vwmmacc.vv`, `vqmmacc.vv`, `v8wmmacc.vv`) on `vec_matrix_exec` |
| `FROST_VECTOR_ZVVM_BF16` | By geometry | Enables BF16-to-FP32 matrix multiply-accumulate (`Zvvbf16fp32mm`: `vfwmmacc.vv`) on `vec_matrix_exec` and `vec_matrix_bf16_pair` |

Elaboration of `cpu_ooo` fails if a switch is neither `0` nor `1`, if any
switch is `1` with `VECTOR=0` or a `VLEN` other than `128` or `256`, or if a
datapath switch is `1` while its `riscv_pkg::ZvvmLanded` bit is `0`. Set
all four switches to `0` to restore ordinary vector state and reject all
eight instruction forms. Set only STATE to `1` in that configuration to
exercise the fields alone. The selection is independent of packed dots,
scalar and vector BF16 and the number of FP lanes. VLEN 128 uses two
lanes. Both two and four lanes support Zvvm at VLEN 256. Neither lane
count enables it at VLEN 512. `misa` has no separate matrix bit. See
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
coordinates the memory tracker and register file. Cached transfers use
`vec_vmu`. Uncached beats use the head's own port. `vec_head_mmu` checks tile
legality (`riscv_pkg::vector_tile_illegal`), captures `rs1` and unsigned `rs2`
(testing raw 64-bit `rs2` for zero before scaling to bytes, substituting the
natural leading dimension `linesize = lambda * LMUL` for order-preserving tiles
or `M = (VLEN / SEW) / lambda` for transposing tiles), and classifies each
non-empty tile.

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
  sequential index `i` using a single shared 64-bit walk adder while mapping
  each element directly to its register-flat coordinate `{e_hi, line, e_lo}`
  with no staging transpose buffer. Translation, permission, PMA, alignment,
  and checked element bus errors report exact `vstart = i`; tail, prestart, and
  masked-off bytes remain undisturbed. Stride-8 span and sector shortcuts are
  disabled for tiles. With tile transfers disabled, all tile registers and
  their `always_ff` are omitted via `gen_zvvm_tile`.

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
(`M = 4`) and 256 (`M = 8`). Tail columns `j >= vl / LMUL` remain undisturbed,
and `vl = 0` consumes no operands and writes no VRF bytes. The synchronous
read ports still sample their default addresses in the empty state.

At issue the matrix operation waits for all older execution owners to drain,
including a paired dot and FP instruction. The arithmetic queue reserves both
input groups and all `VLEN / 32` accumulators, even at LMUL 1. These masks
block conflicting early loads, store gathers and scalar reads until the last
write. The matrix executor owns the auxiliary ports exclusively and never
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
combinations elaborate cleanly at `VLEN` 128 and 256; when both are `0`,
`vec_matrix_exec` is absent and all four compute instructions trap. Tile transfers
remain independently selectable.

### Simulated matrix throughput

[vec_matrix_bench](../../../../../sw/apps/vec_matrix_bench) compares an
8 × 128 × 8 product at VLEN 256 with packed byte dots and widening BF16
multiply-adds. Each timed call loads the panels and stores 64 results.
Packing and scalar validation are outside the timer. The dot kernels
use sign-extended bytes for int4, which doubles input storage. The
benchmark measures prepacked panels and excludes block scales.

Reproduce the simulation with
`FROST_COCOTB_MEM_CONFIG=ddr FROST_DDR_MODEL_SEED=20261226 FROST_RANDOM_START_SEED=20261226 ./scripts/frost.py cocotb vec_matrix_bench_v256`.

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
Each of the four 64-bit multiply lanes (`2` at VLEN 128) reuses eight signed
9×9 multipliers. Two registered
addition levels form four 17-bit pairs and two 18-bit sums alongside
the last multiplier stage and product assembly. The existing e32
accumulators add the sign- or zero-extended sums to the old destination
with the same six-cycle lane latency.

## Integer division

`vec_div_lane` implements radix-4 restoring division with leading-zero
quotient-length skipping and early exits over the 64-bit extended operand
interface driven by a four-lane pool in `vec_int_exec`:

- Divide by zero, `|a| < |b|`, `|b| == 1` (including `INT_MIN / -1` at every
  SEW), and `|a| == |b|` finish in two cycles (`ST_PREP`).
- Power-of-two divisors (`|b| = 2^k`, `k >= 1`) reuse the 128-bit alignment
  shifter and mask with `|b| - 1` to finish in three cycles (`ST_ALIGN`).
- General divisions run `floor((clz(|b|) - clz(|a|)) / 2) + 1` radix-4 steps
  (`1..32`, producing two quotient bits per cycle via three parallel 67-bit
  trial subtractions) followed by a registered sign stage (`ST_SIGN`), giving
  worst-case lane latencies of 8/12/20/36 cycles for SEW 8/16/32/64.
