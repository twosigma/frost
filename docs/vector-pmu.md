# Vector HPM events

With `VECTOR=1`, write a selector below to bits 55:0 of any
`mhpmevent3..10`. No profiling counter bank is required. With `VECTOR=0`
these selectors read back as zero and disable counting. Bits 63:60 retain
the ordinary Sscofpmf overflow and privilege controls. A high bit anywhere
in 55:6 cannot alias this range. At reset no event is selected.

Each event adds **at most one per cycle**. All values in the first column
are hexadecimal. The Linux [raw event mapping](../linux/README.md#vector-events-through-perf)
uses the same numbers.

| Code | Event | One count |
| --- | --- | --- |
| 020 | VEC_ACTIVE_CYC | Non-idle arithmetic backend (including queue, push or issue), memory descriptor or busy VMU, active memory head, head check or off-head operation |
| 021 | VEC_USEFUL_GRP_BEAT | Valid group E2 with a nonempty active mask. Also covers the disjoint non-product integer paths, one active reduction input beat (up to 256 bits; 128 bits at VLEN 128), 64-bit mask logic write, active 64-bit mask-unit beat (prefix scans, `viota.m`, `vid.v`), active full-`VLEN` slide or scalar-gather beat, active pipelined vector-gather or `vcompress.vm` element, active packed fixed-point (including fractional multiply on two or four lanes), carry, borrow or extension beat, collected integer divide element, or active integer scalar insert in PRE |
| 022 | VEC_USEFUL_MUL_BEAT | First product stage with any active element, including packed dots, widening products and eight-lane `vsmul`. A full VLEN 512 destination takes one beat with eight lanes and two with four. |
| 023 | VEC_USEFUL_DOT4_BEAT | Subset of 022 with a packed dot tag and an active e32 accumulator |
| 024 | VEC_USEFUL_FP_BEAT | Active stream return, active serial launch, FP scalar insert write, active ordered feedback launch, addition in the sum unit, active min/max reduction stream beat, or granted register broadcast. Simultaneous ones count once |
| 025 | VEC_USEFUL_CRYPTO_BEAT | Active first-stage beat for carry-less multiply, AES, GHASH or SHA-2 |
| 026 | VEC_USEFUL_VMU_LD_BEAT | Enabled VMU write to the VRF with at least one byte enabled |
| 027 | VEC_USEFUL_VMU_ST_BEAT | Accepted coherent store sector at the line client, regardless of response time |
| 028 | VEC_STALL_ISSUE_FE | Queue pressure holding commit, head X_WAIT, or an empty queue with a previously live arithmetic ROB head and no pending push |
| 029 | VEC_STALL_RAW_DEP | Stalled arithmetic queue with blocked group read, uncleared eligible integer or crypto stream, or conflicting FP owner |
| 02a | VEC_STALL_W0_PORT_CONFLICT | Stalled queue with a different class occupying the engine, a compare blocking a group, a non-group issue interlock, or a denied port 4 request (even without a queued instruction) |
| 02b | VEC_STALL_MEM_HAZARD_DESC | Stalled queue with a VMU register conflict or an older waiting descriptor without a group bypass |
| 02c | VEC_STALL_MEM_STARVE_VMU | Outstanding load sector without a writeback candidate, head waiting for span admission, or page 0/1 walk request or wait |
| 02d | VEC_STALL_EXEC_REFILL_ITER | Streaming FP address/read/capture/extract, integer divide pool (DIV_ADDR through DIV_WRITE), or head memory HM_RUN state |
| 02e | VEC_VRF_W0_W1_CONCURRENT | Both VRF write strobes on the same edge |
| 02f | VEC_VS_CFG_OR_TRAP_EVENT | Configuration commit, explicit vstart write, VS Off to Initial or transition into Dirty, or M/S illegal instruction trap with OP-V, OP-VE or vector memory encoding in tval |

For 02a a compare blocks group setup through E0 of its final group.
A new group can enter in E1. If it needs the old result, the blocked
read can contribute to 029 through the mask write, subject to queue
occupancy and the priorities below.

For 02c an unblocked load reply that can start writeback on arrival
counts as a candidate on that edge. If an older reader or writer holds
that load, a reply alone does not end the wait. Store acknowledgements
never count as candidates.

A stalled queue is nonempty with no dequeue on that edge. Within 029–02b
the priority is memory, port, then dependency. These are observed conditions.
For example a denied early reservation need not delay a read. They are
neither exhaustive nor exclusive of other events. An older instruction can
be producing results while a younger one waits. An FP instruction that waits
behind one sharing its ports with packed dots counts in 029 only when their
registers conflict. 02e measures actual writes and generally occurs at a
different stage from the useful pulses. Do not subtract it from the sum of
the issue and return events. Multiple reasons for 02f on the same edge
produce one pulse.

## Sampling and utilization

The observer samples at edge e, registers the event vector at e+1 and
crosses to the CPU transport register at e+2. The CSR file generates 02f
locally on the same schedule. It qualifies the pulse at e+3 with the
privilege sampled at e and the selector and inhibit controls in force at
qualification. The ordinary staged increment adds at e+4. A counter write
discards a pending increment. The observer has no output to the scheduler,
VRF or memory controls. The counter width, adders and overflow path are
unchanged.

Program selectors with counting inhibited. Drain before opening a window and
before inhibiting it again. A zero-vl vector load followed by a memory fence
orders older vector work. Allow at least four further edges after the last
observation and one after inhibiting before reading. Use counter 9 selector
9 for elapsed cycles and 020 for active cycles. These denominators answer
different questions.

For a full homogeneous train, each useful beat occupies K slots. The
four-number entries give the element counts for e8, e16, e32 and e64 in
that order. For mixed-width group ALU operations, use the larger element
width. Packed fixed-point operations use the destination width even when
a narrowing instruction reads two source registers in one beat.

| Operation | Slot unit | K at VLEN 256 | K at VLEN 512 |
| --- | --- | ---: | ---: |
| Group ALU, slides and scalar-index gathers | Elements | 32/16/8/4 | 64/32/16/8 |
| Packed fixed point, carry, borrow and extension | Elements | 32/16/8/4 | 64/32/16/8 |
| Integer reductions | Input elements | 32/16/8/4 | 32/16/8/4 |
| Ordinary multiply | Elements | 32/16/8/4 | 64/32/16/8 |
| Widening multiply | Input elements at e8/e16/e32 | 16/8/4 | 32/16/8 |
| Packed dot products | Byte products | 32 | 64 |
| FP arithmetic, comparisons and min/max reductions | Elements | 2 or 4 | 2 or 4 |
| FP conversions, divides, square roots and estimates | Elements | 2 | 2 |
| FP register broadcasts | Elements at e16/e32/e64 | 16/8/4 | 32/16/8 |
| Scalar insert, serial FP, ordered FP feedback, vector-index gathers and compress | Elements | 1 | 1 |
| Integer divide and remainder | Collected elements | 1 | 1 |
| Crypto AES, GHASH and SHA-256 | 128-bit groups | 2 | 2 |
| SHA-512 | 256-bit groups | 1 | 1 |
| Carry-less multiply | 64-bit elements | 4 | 4 |
| Mask logic and prefix scans | Mask bits | 64 | 64 |
| `viota.m` and `vid.v` | Elements | 8/4/2/1 | 8/4/2/1 |
| Aligned full vector memory sectors | Bytes | 32 | 32 |

The table uses the default integer lane counts. With four multiplier lanes
at VLEN 512 use the VLEN 256 column for multiply, packed dot, fixed point,
carry, borrow and extension. Count destination bits for fixed point and
extensions and input bits for carry and borrow, including mask results.
A packed dot produces two e32 accumulators per lane. Fractional multiply
contributes to event `022` with eight lanes and `021` otherwise.
Group beats can span
a full destination register for `vslideup`, `vslidedown`,
`vslide1up`, `vslide1down` and `vrgather.vx` or `vrgather.vi`.
A vector-index gather (`vrgather.vv` or `vrgatherei16.vv`) processes an
element per beat.
For integer divides, event `021` counts at most one collected element per
cycle even if all four lanes return together. An integer reduction with any
active input counts a partial beat once.

Report 100 × useful slots / (K × elapsed cycles). Test 80% with integer
cross multiplication. For a known mask or tail, weight beats by the actual
active slots. For arbitrary mixtures the events measure beat duty only.
An all-inactive beat contributes zero. The bus provides no per-element
population count, uncached head traffic count or committed-instruction
attribution. Off-head work and canceled memory operations can contribute
activity. Profile one instruction class at a time for attribution.
