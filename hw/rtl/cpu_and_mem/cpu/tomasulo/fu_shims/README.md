# Functional Unit Shims

A shim connects a reservation station's issue port to a functional unit (FU).
It turns the RS's `rs_issue_t` into the unit's native ports, tracks the ROB
tags of operations in flight, applies flushes and back-pressure, and packs each
result into a `fu_complete_t` for the slot's
[`fu_cdb_adapter`](../fu_cdb_adapter/README.md). Most arithmetic units live
in [`ex_stage/`](../../ex_stage/). The FP shim implements the fast scalar FP
pipeline directly. How much a shim tracks
depends on how many operations its unit can have in flight.

| Shim | RS | Units | Unit latency (cycles) | In flight |
|------|----|-------|-----------------------|-----------|
| `int_alu_shim` (two copies) | INT_RS | ALU | 0, plus 1 for RVY address changes | one per port |
| `int_muldiv_shim` | MUL_RS | Pipelined multiplier plus a 32-bit word multiplier and a 64-bit carry-less multiplier; radix-16 divider; optional `vec_cfg_unit` (`VECTOR=1`) | MUL 4 (6 with `MUL_LOW_EARLY=0`), MULH/MULHSU/MULHU 6, MULW 1 (3 with `MULW_TWO_STAGE=0`), CLMUL/CLMULH/CLMULR 1 (2 with `CL_TWO_STAGE=1`), DIV/REM 2 to 19, word DIV/REM 2 to 11, `vset*` 1 | Up to 6 multiplies (`DIRECT_MUL=1`; 4 with `DIRECT_MUL=0`), 1 divide or `vset*` |
| `fp_shim` | FP_RS | `fp_fma_pipe` (FADD, FSUB, FMUL, FMA), inlined 2-stage fast scalar FP pipeline (FSGNJ, FMIN/FMAX/FMINM/FMAXM, FEQ/FLT/FLE/FLTQ/FLEQ, FCLASS, FMV, FLI, VARITH_F), `fp_div_unit` (FDIV, FSQRT) and `fp_engine` (conversions and FROUND) | 7 FMA pipelined; 2 fast pipelined (plus 1 shared-FIFO write cycle, 0 skid cycles when idle); 9 / 12 / 19 for FDIV.H/S/D and 8 / 12 / 22 for FSQRT.H/S/D (5 for power-of-2 divisors, 4 for power-of-4 radicands); operand-dependent on the slim engine (see below) | Up to 16 across both trackers, the 8-entry fast skid FIFO and the result FIFO, plus one on the engine or divider |

The wrapper sets `int_muldiv_shim.DIRECT_MUL=1`. Each multiply result reaches
the adapter in the cycle its arithmetic unit produces it. The registered CDB
and consumer issue stage add two cycles: dependent MUL issues are six cycles
apart (eight with `MUL_LOW_EARLY=0`), dependent MULH/MULHSU/MULHU issues eight,
dependent MULW operations three (five with `MULW_TWO_STAGE=0`), and dependent
carry-less operations three. Early multiply wakeup can let an eligible
`INT_RS` consumer issue one cycle sooner for any multiply. With the default
pipelines that is two cycles after `MULW` or a carry-less multiply, five
after `MUL`, and seven after `MULH*`. The shim supplies the next result's tag
a cycle early (`o_mul_next_tag`). See
[early multiply wakeup](../tomasulo_wrapper/README.md#early-carry-less-products).
With `CL_TWO_STAGE=1` both carry-less distances are one cycle longer.
The standalone default, `DIRECT_MUL=0`, stores results in a four-entry FIFO,
which adds at least one cycle and supports downstream back-pressure.

## int_alu_shim

The wrapper instantiates two copies on the dual-issue INT RS: `u_alu_shim` on
issue port 0 (CDB slot `FU_ALU`) and `u_alu2_shim` on port 1 (`FU_ALU2`). The
ALU handles ordinary integer operations and YMV in one cycle. M-extension
operations go to `int_muldiv_shim`, and the shim asserts in simulation that none arrive
here. The tag travels with the data and `o_fu_busy` is tied low. A full
ALU2 adapter blocks staged port-1 issue. When the ALU adapter is pending,
port 0 can send a non-`JALR` result to ALU2 if that adapter has space and
port 1 has no result ready. Empty slots can refill and port 0 can resolve non-writing
conditional branches even with both adapters full. Each shim's result
also goes to INT_RS, MEM_RS and MUL_RS. While early wakeup is admitted, an
operation can issue on that result in the same cycle (reservation station
README, back-to-back wakeup). The result remains exported while the wrapper defers consuming these lanes
for overlapping FP activity and memory-station occupancy.

With RVY, YADD, YADDI, YADDRW and YSH1ADD through YSH4ADD (including
the .UW forms) take two cycles. On the first edge the shim captures the
source capability and the new address. The second cycle checks whether
the new address is representable and clears the tag for sealed, malformed
or unrepresentable inputs. INT_RS keeps the packet and its ROB tag on
that port and suppresses wakeup and adapter admission during the first
cycle. A flush can discard the packet in either cycle.

The RS sends conditional branches and JALR only to port 0, so only
`u_alu_shim` sees them. Conditional branches do not write the CDB:
`o_fu_complete.valid` follows the RS's predecoded `i_issue_writes_cdb_hint`,
and the branch itself resolves in `cpu_ooo`'s `branch_resolution` wrapper
around `branch_jump_unit`. JALR does complete here with its link address. ID
precomputes that address, AUIPC's result, and the fetch-fault `xtval`, and
dispatch places them in the immediate word. In capability builds AUIPC
uses the dispatched capability in rs1 and JALR takes its link from rs2.
The ALU receives their low bits at its U-immediate and link inputs,
respectively. JAL completes in the ROB at allocation.

The shim also completes ECALL, EBREAK, illegal instructions, and fetch faults
as exceptions, and sends a CSR instruction's write operand to the CDB; the CSR
itself is read and written at commit. The CSR operand and the fetch-fault
`xtval` reach the CDB value through the ALU's `i_side_result` input, which
the ALU ORs into its early result bus. RVY moves and address changes use
the same input for the address. No ALU group selects these operations.
Metadata, derived fields and tag are selected in parallel. Integer results
can go directly from the ALU to the bypass network.

`u_alu2_shim` sets `USE_SHIFT_AMOUNT_HINT`, as does `u_alu_shim` in
capability builds. The station supplies the shift amount with the
operands. It must equal the amount the ALU would have selected.

## int_muldiv_shim

One MUL_RS issue port drives the multipliers and the divider. The full-width
multiplier accepts one operation per cycle and takes `riscv_pkg::MulPipeDepth`
cycles (6 at XLEN=64). With `MUL_LOW_EARLY=1` (the default), 64-bit `MUL` taps
`u_multiplier.o_product_low_early` (the tiled core's registered low XLEN bits)
two cycles before `S_final`, completing in 4 cycles. Four 32×32 partial
products need two registered reduction levels. A register delays the full
product to meet the high correction at its original edge. The shim retains
the parameter name `MULW_TWO_STAGE` for compatibility. Its default value of
1 selects the single-cycle `mul_low_half`. A 17×17 product and the low 15 bits
of two cross terms suffice modulo 2^32. A carry-save reduction and two
parallel seven-bit sums with carry selection feed the output register.
With `MULW_TWO_STAGE=0`, MULW uses a 3-cycle unsigned tiled core
whose first stage registers the operands (`INPUT_REGISTER`). `MULW_TWO_STAGE`
has no effect with `SHORT_WORD_OPS=0`. The carry-less multiplier computes
CLMUL, CLMULH, and CLMULR in one cycle. It XORs shifted AND rows in
triples, combines six triples per group, then XORs the four groups. The
result register takes bits 63:0, 127:64, or 126:63 of the polynomial product,
respectively. `CL_TWO_STAGE=1` registers the groups and their
slice controls for a two-cycle result. The parameter defaults to
`riscv_pkg::ClMulTwoStage`, which is 0.

The multiply path has one tag tracker, a shift register as deep as the
full-width unit. MULW and carry-less operations enter the tracker partway
down to align their data with the shared tail, and with `MUL_LOW_EARLY=1`
64-bit `MUL` enters at stage 2. In the default configuration, high products
enter at 0 and both word and carry-less products enter at 5. An operation
entering stage N > 0 waits if stage N−1 holds a live operation. For example,
a high product blocks a low product two cycles later and a word or carry-less
product five cycles later. Word and carry-less issues can alternate every cycle.
A previously flushed entry can be overwritten. The RS presents the registered
opcode independently of `ready`. The next-tag preview uses the tag at stage 4
if live, otherwise the incoming issue tag. Only a valid completion uses
this preview.

With `DIRECT_MUL=0`, multiply back-pressure (`o_fu_busy`) limits live
operations plus result-FIFO occupancy to four so the four-entry FIFO cannot
overflow; the FIFO pops when its adapter takes the head or when the head is
flushed. With `DIRECT_MUL=1`, the tracker tail drives the completion directly
without a result FIFO and every unsquashed completion must be accepted that
cycle. A slot collision can block issue, but FIFO credits play no role. Up to
`MulPipeDepth` operations can be live, with one start per cycle for a
homogeneous stream. An empty stage 2 retains the last opcode, so a short
operation's collision check can delay refill even while the stage is empty.
The wrapper provides
this contract through its always-granted MUL adapter and the highest-priority
CDB slot. Same-cycle flush filtering belongs to the adapter and arbiter.

The divider runs one operation at a time on operand magnitudes. Three setup
cycles capture the operands, count leading zeros on both dividend and divisor
magnitudes, and align the dividend for the quotient's bit length.
Each radix-16 recurrence produces four quotient bits. Counted from issue, a
normal non-power-of-two result takes
`3 + floor((bit_length(dividend) - bit_length(divisor)) / 4) + 1`
cycles: at most 19 cycles for full-width operands and 11 for W forms. Divide by
zero, full-width and W-form signed overflow (`MIN64 / -1` and `MIN32 / -1`), a
dividend magnitude below the divisor, `|divisor| == 1`, equal magnitudes, and a
hit in the single-entry magnitude-keyed memo cache (which shares results across
consecutive `DIV`/`REM` pairs) take two cycles. Power-of-two divisors reuse the
alignment shifter and take three cycles. W operands use their low words, sign-
or zero-extended according to the operation. The result stays in the divider
until the DIV adapter takes it; every W result is sign-extended. `o_div_busy`
is high from the start until then. It does not feed `o_fu_busy`: MUL_RS holds
waiting divides back itself (see its
[divide gate](../reservation_station/README.md#divide-gate-mul_rs)), so the
multiplies in the station issue past them, and every divide the station
presents starts at once unless a flush in the same cycle squashes it. A
station full of waiting divides does stop dispatch.

The first clock edge in DONE records a computed quotient and remainder
even if the adapter has to wait. Killing the divide on that edge blocks
the write. A later kill discards the held completion and preserves the
memo entry for a matching divide or remainder.

With `VECTOR` set (and vector register width `VLEN`, default 256), the shim also runs `vsetvli`, `vsetivli` and `vsetvl`
through `vec_cfg_unit`: their result (`vl` for rd, plus the new `vtype` and
VLMAX for the commit) is registered the cycle after issue and held until the
vector-config adapter (CDB slot 5) takes it. They share the divide gate:
`o_div_busy` is also high while a vector-config result is held, and a flush
covering the held operation drops it.

The MUL completion's tag is unspecified while `valid` is low, and so are the
DIV completion's tag and value, so each adapter must use them only with
`valid`. `SHORT_WORD_OPS=0` sends MULW through the full-width multiplier
instead; only the tests and formal proofs use it.

## fp_shim

With `PIPELINE=1` (the wrapper's setting) `fp_shim` routes each FP_RS issue to
one of four paths:

- [`fp_fma_pipe`](../../ex_stage/fpu/fp_fma_pipe.sv): FADD, FSUB, FMUL and the
  four FMA forms in all three precisions, one per cycle, a fixed
  `riscv_pkg::FpPipeDepth` (7) cycles from issue to its result register. Every
  operation is one fused multiply-add with one rounding. A tracker as deep as
  the pipeline carries each operation's valid bit, ROB tag and flushed bit;
  unflushed results write into the shared 16-entry FIFO whose head goes to its
  own CDB adapter on slot 6 (`FU_FP_DIV`), which outranks slot 5 and the
  engine's slot 4.
- Inlined 2-stage fast scalar FP pipeline (`FastDepth = 2`): FSGNJ/N/X,
  FMIN/FMAX/FMINM/FMAXM, FEQ/FLT/FLE/FLTQ/FLEQ, FCLASS, FMV.X.*, FMV.*.X,
  FLI.* and VARITH_F across half, single and double precision, one per cycle
  without blocking behind FDIV, FSQRT or FCVT. A 2-entry tracker carries its
  valid, tag and flushed state. When the FMA tail is not live and the 8-entry
  fast skid FIFO (LUTRAM payload) is empty, unflushed fast results write
  directly into the shared 16-entry result FIFO write port (zero extra muxes
  on `o_pipe_complete`); otherwise they enter the fast skid FIFO and drain
  into the result FIFO write port on any cycle without a live FMA tail.
  Because at most one pipelined operation launches per cycle, skid occupancy
  is bounded by `PipeDepth - FastDepth = 5`.
  `o_pipe_active` reports any operation in either tracker, the fast skid FIFO
  or the result FIFO, including a squashed operation still draining. The
  wrapper uses it to detect FP activity for the early-integer-wakeup guard
  when at least two MEM_RS rows are occupied.
  `o_pipe_busy` limits both trackers, the fast skid FIFO and the result FIFO
  to 16 entries combined (computed from next-state occupancy), so neither FIFO
  can overflow. The adapter can hold one more completed result.
- [`fp_div_unit`](../../ex_stage/fpu/fp_div_unit.sv): FDIV.H, FDIV.S and FDIV.D
  in radix 16 (four quotient bits per cycle against fifteen precomputed
  multiples of the divisor; 9 cycles half, 12 single and 19 double for general
  normal operands) and FSQRT.H, FSQRT.S and FSQRT.D in radix 8 (three root
  bits per cycle, 8 cycles half, 12 single and 22 double for general normal
  operands). Power-of-2 divisors take 5 cycles and power-of-4 radicands
  take 4. A registered zero remainder with no nonzero input bits left
  completes exact quotients such as `x/x` in 7 or more cycles and exact
  roots such as `sqrt(9)` in 6 or more. Subnormal inputs add one cycle to
  division and two to square root. Special cases take 3 cycles.
  See the [arithmetic and alignment details](../../ex_stage/fpu/README.md).
- `fp_engine` with `ENABLE_FMA_DIV=0` for the remaining multi-cycle
  conversions and rounding (`FCVT*`, `FCVTMOD.W.D`, `FROUND/FROUNDNX`). This
  specialization omits the DSP multiplier, radix-4 divider and radix-2
  square-root state machine. The default engine keeps the full datapath
  (including fast operations and radix-2 square root) for `PIPELINE=0`.

The divider and the engine share one tag register, the kill and the completion
on slot 4. FP_RS uses `DIVIDE_ISSUE_GATE` with `FP_ENGINE_GATE` to hold back
engine and divider operations until both units and their shared adapter are
idle. Both FMA and fast pipelined operations can issue during a divide,
square root or conversion.

The shim also drives a forward wake: in the cycle before an operation's result
reaches its pipeline tail register it presents the operation's tag
(`o_fwd_wake_*`), and in the next cycle the selected tail register
(`o_fwd_value`). An unflushed FMA entry at `PipeDepth - 2` has priority; when
none is present, an unflushed fast-pipe entry at `FastDepth - 2` is offered
whenever the fast skid FIFO is empty and no live FMA/fast tail collision will
push into it on that edge, ensuring every surviving fast offer enters the
result FIFO directly on the next cycle. FP_RS (`FWD_WAKE`) issues a dependent
on the wake and reads the operand from the tail register, so an eligible
resident dependent FP chain costs 7 cycles for FMA operations and 2 cycles for
direct-path fast operations rather than waiting on the result FIFO, CDB
register and re-issue. The CDB broadcast still follows through the FIFO, and a
missed or skid-deferred wake falls back to it.

With `PIPELINE=0`, `fp_shim` starts every FP_RS issue on one
[`fp_engine`](../../ex_stage/fpu/fp_engine.sv), which runs every F, D and Zfh
compute instruction one at a time. Iterative arithmetic, `FCVTMOD.W.D`,
`FROUND`/`FROUNDNX`, and subnormal FP-to-FP conversions share an iterative
adder. Multiplies and FMAs take their significand product from a pipelined
DSP-tiled multiplier, and divides run a radix-4 recurrence (two quotient bits
per cycle). Moves, comparisons, min/max, classification, sign injection,
integer-to-FP conversions, finite FP-to-integer conversions (other than
`FCVTMOD.W.D`), and normal-range FP-to-FP conversions have dedicated paths. One
tag register tracks the operation in the engine. `o_fu_busy` is high while a
nonsquashed operation occupies the engine, its result cycle included.

The engine's latency, from issue to the result cycle, depends on the operation
and its operands. Moves, sign injection, FCLASS, comparisons and min/max take
two cycles. Integer-to-FP conversion takes four cycles for a nonzero integer:
operand capture, magnitude, leading-zero count and normalization, then rounding
and packing. Zero integer conversions take two cycles. Arithmetic special results resolved during decode take three cycles. For
FP-to-integer conversion, zero, NaN, infinity and inputs rejected by the
exponent and sign check take three cycles. The five-cycle path handles all
other inputs, including saturation after rounding. `FCVTMOD.W.D` uses the
iterative path for nonzero finite inputs.
Normal FP-to-FP widening (`FCVT.D.S`, `FCVT.S.H`, `FCVT.D.H`) completes in
three cycles and normal-range narrowing (`FCVT.S.D`, `FCVT.H.S`, `FCVT.H.D`
with unbiased exponent at or above destination minimum normal) completes in
four cycles; subnormal FP-to-FP sources and destinations remain on the
iterative normalization and rounding path. Half-precision iterative operations
use the single-precision iteration counts. For normal operands, with
nonzero exact results in the normal range for the arithmetic rows:

| Operation | Single | Double |
|-----------|--------|--------|
| FADD, FSUB | 12 to 35 | 12 to 35 |
| FMUL | 11 | 11 |
| FMADD, FMSUB, FNMADD, FNMSUB | 14 to 37 | 14 to 37 |
| FDIV | 27 to 28 | 41 to 42 |
| FSQRT | 58 to 59 | 79 to 80 |
| FP-to-integer conversions (excl. FCVTMOD.W.D) | 3 or 5 | 3 or 5 |
| Integer-to-FP conversions | 2 or 4 | 2 or 4 |
| FCVT.S.D, FCVT.D.S (by destination, normal range) | 4 | 3 |
| FCVT.S.H, FCVT.D.H (normal source) | 3 | 3 |
| FCVT.H.S, FCVT.H.D (by source, normal range) | 4 | 4 |
| Compares, FMIN, FMAX | 2 | 2 |
| FCLASS, sign injection | 2 | 2 |
| FMV.X.*, FMV.*.X | 2 | 2 |

Subtracting 2^-126 from 2 takes 35 cycles. The 127-bit alignment takes
22 cycles, and the difference needs a left shift before rounding.
An exact cancellation (a zero sum from normal operands) finishes a few cycles
sooner than these ranges. Iterative operations can take extra cycles to
normalize subnormal operands or handle an exact magnitude below the minimum
normal, even when rounding produces a normal result. For example,
`FNMSUB.D(2^-1022, 2^-127, 2^-1022)` takes 38 cycles and rounds back to
the minimum normal under RNE. The FP-to-integer conversion
latencies apply to subnormal inputs as well.

For binary64, let `s` be the smallest positive subnormal and `t` the
largest. With round-to-nearest, ties-to-even, `FMADD.D(t, t, t)` takes
16 cycles and `FNMSUB.D(s, s, s)` takes 77. A subnormal addend can take
longer with two normal factors. In `FNMSUB.D(2^-1022, 2^-179, s)`, the
engine shifts the addend left 52 places, aligns the product across a
127-bit gap, then shifts back to the subnormal range. The result is
`s` with UF and NX after 98 cycles. At a gap of 128 the aligner folds
the product into a sticky bit in one cycle.

## Flushes

Every multi-cycle shim takes the full and partial flush inputs. A full flush
squashes everything in flight; a partial flush squashes operations younger
than the flush point, using the same age comparison as the rest of the back
end (`is_younger`, measured from the ROB head).

`int_muldiv_shim` marks squashed multiplies in its tracker and optional FIFO
and drops their results when they emerge. The pipelined multipliers have no
mid-pipeline kill, so a squashed multiply rides to the end of its pipeline and
is dropped there. A squashed divide is killed in the divider, which is idle
again on the next cycle, and a divide issue that the same cycle's flush covers
never starts. As with `fp_shim`, a flush in the cycle the divider presents its
result is left to the DIV adapter, which sees the same flush.

`fp_shim` marks squashed pipelined operations in its tracker and FIFO, as
`int_muldiv_shim` does, and drops them at the tail or the FIFO head. A previously
marked tracker entry cannot wake a consumer. A flush coincident with a wake
blocks selection and deferred capture in FP_RS. Before trap recovery, younger
instructions can use a speculative producer value. Recovery discards their
results and stores. The shim kills an engine or divider operation inside the
unit (`i_kill`), which is idle again on the next cycle. With the default `LAUNCH_SQUASH=0`, an issue the same flush
covers never starts. The wrapper sets `LAUNCH_SQUASH=1`: the issue starts, and
a registered squash kills it in the first decode cycle, with busy low and no
result. This mode requires no issue in the cycle after a flushed issue, which
FP_RS guarantees because a flush keeps its stage-2 register from refilling. A
flush on the result cycle itself is left to the FP adapter, which sees the
same flush and does not keep a squashed result.

## NaN boxing

FP registers are 64 bits wide. `fp_engine` returns single- and half-precision
results NaN-boxed, with the upper 32 or 48 bits all ones. Integer results
(compares, FCLASS, conversions to integer and FMV.X.H/W/D) are not boxed.
An improperly boxed single- or half-precision operand reads as the canonical
NaN. FMV.X.H and FMV.X.W transfer the raw low bits with sign extension.

Half-precision arithmetic, comparisons, classification, sign injection,
rounding and integer conversions carry the operation of their single-precision
form. `fp_shim` takes the format from bit `riscv_pkg::FpHalfFmtBit` of the
issue's `jalr_imm`, which is instruction bit 26, and passes it to each unit as
`i_half`. The units use it only with those operations. FMV.X.H, FMV.H.X, FLI.H
and the conversions between formats have operations of their own.

Widening H to S or D and S to D preserves every significand bit. Once
normalized, even a source subnormal fits in the destination exponent range.
The engine packs the result directly after rounding preparation, skipping
the increment and carry check. Special values still finish in decode.
Zfa supplies FLI, FMINM/FMAXM, FROUND/FROUNDNX and FLEQ/FLTQ in all three
precisions, and FCVTMOD.W.D. FLI reads its constant index from the RS immediate
and captures the constant with its operands. FROUND suppresses inexact; FROUNDNX
reports it. FCVTMOD.W.D truncates, returns the sign-extended low 32 integer
bits, and reports the flags of FCVT.W.D with RTZ.

## Result FIFO pops

The buffered `int_muldiv_shim` MUL FIFO advances the read pointer on a pop but
leaves the slot's `valid` and `flushed` bits set. The FIFO count is the true
occupancy. The next push to the slot overwrites the stale bits, so any logic
that reads those bits must also check the count.

## Verification

Each shim has a cocotb target of the same name. `int_alu_shim_shift_hint` and
`int_muldiv_shim_full_width` rerun the ALU and MUL/DIV tests with
`USE_SHIFT_AMOUNT_HINT=1` and `SHORT_WORD_OPS=0`. Both ALU targets check
consecutive exception and ordinary completions, including the fault address,
cause, CSR operands and vector scalar operand. Both buffered MUL/DIV
configurations check the unsigned tiled reduction and its valid bits on
every cycle of a `MULHU` stream. The `int_muldiv_shim` formal
target checks tracker alignment with the integer and carry-less multiplier
pipelines under arbitrary flushes and back-pressure. It also checks carry-less
tracker tags and FIFO input data, credit bounds, and divide cancellation.
The direct-mode tasks check each source's complete surviving issue history,
output tags and result selection. The `*_cl2` tasks repeat the buffered and
direct checks with `CL_TWO_STAGE=1`, `MULW_TWO_STAGE=0`, and `MUL_LOW_EARLY=0`.
The `*_mulw2` tasks run with `MULW_TWO_STAGE=1`, `CL_TWO_STAGE=0`, and
`MUL_LOW_EARLY=1`, matching the core defaults. The `*_mulw2_cl2` tasks set
all three. Both sets cover the 6-stage-to-4-stage `MUL` collision guard.
The base tasks clear all three switches. `mul_low_half` proves the one-cycle
MULW product for every operand pair.
`int_muldiv_shim_direct` checks exact result cycles, mixed operations, flushes,
and tag reuse against integer models. Both direct benches check the tag
preview one cycle before each result, the carry-less classification on
valid results, and a held divide or remainder beside six high products
through reset and partial flush. They also retry short products on either
side of a killed reservation, checking which cycle is free and which
results need their slots. The standalone benches use the elaborated
shim parameters to predict MUL, MULW and carry-less latencies. For example,
`FROST_VERILATOR_EXTRA_ARGS='-GCL_TWO_STAGE=1 -GMULW_TWO_STAGE=0'` selects
two cycles for carry-less products and three for short MULW.
`int_muldiv_shim_direct_full_width` exercises direct delivery with the
full-width MULW fallback. Both direct benches reset six live products
alongside a running divide or a held remainder, then immediately reuse
the same seven tags with a different divide width and mixed products.
`mul_adapter_grant` proves the integrated acceptance
and same-cycle flush contract with the arbiter.

The `fp_shim` cocotb bench exercises the engine alone, including latency
and underflow flags on both sides of the 128-bit alignment cutoff.
`fp_shim_pipe` enables
the arithmetic pipeline and checks ROB tags, forward wake, values and FIFO
completion against the issue history. It stalls acceptance across all 16
credits with a divide in flight, checks mixed half and single results and
flags across a partial flush and tag reuse, and resets with five skid
entries (the maximum reachable) or a full result FIFO.

The `fp_shim` formal target replaces the engine with a model of arbitrary
latency and result. The `fp_shim_pipe` proof checks that the tracker matches a ghost
issue history, a wake precedes its tail entry, and tracker and FIFO occupancy
stay within the credit limit. `fp_engine_op_class` proves that `fp_shim`'s
pipelined opcode classification and FP_RS's engine-gate classification agree
for every opcode. The wrapper checks the shim's fresh-tag and
credit requirements at issue. After a squash the tag cannot complete or wake
until reuse, and each live issue completes at most once.
`fp_launch_squash` checks both launch modes of the engine-only shim against a
launch-gated reference. It uses arbitrary combinational tile products and the
RTL multiplier pipeline and checks the valid bit when the engine captures a
product. The launch-squash mode assumes a bubble after a flushed issue.
`fp_launch_squash_rs` checks the reservation station's bubble after a flush.
The `divider` targets check the divider against
integer division, and the `fp_engine_equiv` bench checks the FP engine against
Berkeley SoftFloat, results and flags bit for bit. `fp_div_equiv` runs the same
bench with FDIV and FSQRT on `fp_div_unit`, and `fp_fma_pipe_equiv` streams one vector per
cycle through `fp_fma_pipe` against SoftFloat.

See the [test runner](../../../../../../tests/README.md) for commands and the
[formal guide](../../../../../../formal/README.md) for proof scope and assumptions.
