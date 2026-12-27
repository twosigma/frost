# Vector floating-point lane expansion

Design checkpoint based on `60f01300b22d0d765a7c31e78ba6da857feb6cdb`.
The original two-lane design is recorded below. At VLEN 256 and 512 the
executor now has two full lanes and two reduced lanes for arithmetic and
comparisons. Divide, square root, conversion and estimate instructions
use the two full lanes. VLEN 128 keeps two lanes. The separate sum unit
can take four source positions per beat and uses a fixed tree for
unordered sums.

## Data movement

Keep the executor's four existing VRF read addresses and registered register
snapshots. Read three operand registers and the instruction mask, then extract
several elements from each snapshot into separate operand registers. No extra
VRF read or write ports are needed. A beat uses at most 128 source or destination
bits: two FP64, four FP32, or eight FP16 elements with Zvfh. Widening and
narrowing use the greater source/destination width to choose the element count.
The implemented stage caps this count at two. The proposed wider stage would
raise it to eight.

Align beats to their element count. An unaligned `vstart` suppresses the earlier
slots in the first beat; `vl` and the saved mask suppress the remaining inactive
slots. A beat cannot cross an operand register boundary. The executor captures
each needed source word before a destination write can overwrite its input
bytes. This preserves supported same-register, widening-high-part and
narrowing-low-part aliases.

Launch the active slots together when their lanes and the destination-tag FIFO
can accept them. All lanes see one instruction's fixed operation and widths.
Fixed-latency operations return all active slots together. For divide and
square root, only one iterative beat may be outstanding. Each full lane can
finish early. Save its result and flags until the last active slot returns.
The union of saved and current returns then equals the oldest tag's active
mask. The tag also holds the aligned element index. Empty beats do not
allocate tags.

Register returning data, flags and the destination tag. Pack each lane into a
disjoint part of a 128-bit result and byte-enable beat, then register its shift
into the existing VLEN-wide write port. This avoids result arbitration and
multiple writes to the same register. Register every operand, arithmetic,
returned-result and write-format boundary. Instruction completion waits for
all tags, returned data, writes and the final flags pulse.

## Arithmetic and reductions

Retain the existing per-format `vec_fp_lane` arithmetic for the first step.
Its seven-stage scalar F/D alternative shares a double-width significand
datapath even for FP32 and does not implement FP16. Replicating that whole unit
for the single-only and half-only positions would waste resources. Instead,
specialize extra lane positions by their maximum width: positions 0–1 support
FP64, 2–3 FP32, and 4–7 FP16. Conversion logic must retain both widths of every
supported widening or narrowing pair. A scalar-arithmetic adapter is a separate
candidate if the measured cost of the existing lanes warrants it; no latency
benefit is assumed from replication alone.

The two-lane checkpoint expands independent element arithmetic and conversions.
It retains the serial path for reductions, comparisons that update packed mask
bytes, scalar moves, merges and slides. FP reductions use lane 0 sequentially,
with the existing rounding order and seed handling. The dedicated FP32/FP64
ordered-sum adders came later. See the
[ordered accumulation notes](../hw/rtl/cpu_and_mem/cpu/vector/README.md).

A future full-width checkpoint would extend unordered reductions to the lane bank.
Use a fixed tree of adjacent element positions within each beat, followed by
accumulation into the instruction seed. Do not compact active operands: the
tree layout is independent of the mask. An absent operand is bypassed,
never replaced by an arithmetic zero. Widen operands exactly before summing,
retain each node's flags, and return the seed unchanged when no element is
active. The reference must model this tree explicitly and retain the sequential
reference for ordered sums. Tree reassociation is permitted only for unordered
sums; min/max retain the architectural signed-zero and NaN rules. These rules
follow the [RVV 1.0 reduction specification](https://github.com/riscvarchive/riscv-v-spec/blob/v1.0/v-spec.adoc#vector-single-width-floating-point-reduction-instructions).

Each launched element uses the captured rounding mode. Masked, prestart and
tail slots launch no arithmetic and contribute no flags. OR the returned active
flags, then OR into the instruction accumulator exactly once per beat. Preserve
the existing one-pulse, nonzero-only flag publication and idle ordering. Reset
clears valid bits and ownership; wide operand registers need no reset.

## Acceptance sequence

1. Freeze the gate executable and record base results at all three VLENs.
2. Implement two lanes, then pass the SoftFloat differential and both VRF
   register-latency variants at VLEN 128/256/512. Cover every rounding mode,
   exceptional class, flags, aliases, masks, tails, unaligned starts and reset.
   Check simultaneous lane launch and packed writeback as well as values.
3. Run vector FP programs and paired measurements at every VLEN. CoreMark and
   `csr_test` must match the base exactly; every non-FP pair must keep its count
   and no FP pair may regress. Preserve raw results and executable hashes.
4. The proposed wider stage would repeat these checks after expanding unordered
   reductions and beat width. That stage is deferred; measure the remaining
   instruction and memory costs before adding more arithmetic lanes.
5. Compare physical results with same-day main using the supplied touched-block
   limit and weighted endpoint growth policy. Stop at the widest passing version
   if the larger implementation cannot satisfy those limits. The exception
   roster may only lose entries, and final checks must consume the final source.

The principal physical risks are register-to-lane extraction, replicated
arithmetic resources, operation/mask fanout, and packed write formatting. The
unchanged VRF port count, bounded beat width, specialized lane formats and
registered boundaries bound those risks; they are not substitutes for measured
results.

## Two-lane result and follow-up plan

The [two-lane profile summary](vector_fp_profile.md) records the profiling
method, scalar control checks, and ranked follow-up priorities. Memory
admission/service and sequential reduction chains account for more time than
element launch width. Full beat expansion remains deferred; the committed RTL
retains two lanes.

## Later work

The [shared arithmetic and instruction overlap work](vector_fp_next.md) kept two
lanes. The
[inference roadmap](../ROADMAP.md#vector-unit-for-language-model-inference)
calls for a choice of two or four floating-point lanes on each board. The full
eight-element design remains a separate proposal.
