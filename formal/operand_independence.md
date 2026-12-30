# Operand-independent execution

The Zkt and Zvkt targets compare pairs of production execution units
from reset. Each pair shares instruction and external control streams
and receives independent symbolic operands. Unbounded safety proofs
compare completions, backpressure and write handshakes on every cycle.
Separate covers demonstrate reachable executions.

The instruction inventory follows the ratified ISA manual, version 20260120:
[Zkt, scalar cryptography 1.0.1, section 31.1.5](https://docs.riscv.org/reference/isa/v20260120/unpriv/scalar-crypto.html)
and [Zvkt, vector cryptography 1.0, section 32.1.2.15](https://docs.riscv.org/reference/isa/v20260120/unpriv/vector-crypto.html).
The copy inventory also applies the merged [Zvkt erratum #3118](https://github.com/riscv/riscv-isa-manual/pull/3118).
The [current manual source](https://github.com/riscv/riscv-isa-manual/blob/665815afbb78715e1cd51d560a7006bdad53be31/src/unpriv/zvk.adoc#L996-L1005)
explicitly lists VMV.X.S: the older `vmv.v.s` spelling in `vmv.v.[ivxs]`
was a typo for VMV.X.S.
Zkt constrains implemented instructions on its list; it does not require
implementation of every listed extension. Vector AES, SHA-2 and GHASH carry
their own operand-independent latency requirement and are included here.

## Proof boundaries

| Target | Observations and scope |
| --- | --- |
| `zkt_scalar` | Both ALU shift-hint settings and their production adapter parameters, including ALU2's two-entry buffer (`DEPTH=2`) and precomputed flush-age input; scalar multiply with vectors disabled and at VLEN 128/256/512, direct/buffered output and short/full-width MULW. Compares FU busy, FU completion valid/tag, CDB completion valid/tag, adapter pending, and adapter full. Full/partial flushes, tags, write hints, age hints and grants vary freely but equally. The ALU operation code is unrestricted, also covering Zicond and the other implemented ALU operations. |
| `zkt_products` | Actual 64-bit signed-correction multiplier, 32-bit word multiplier and carry-less multiplier, the last with one stage and, in the `*_cl2` tasks, with two. Compares result-valid and completion preview between copies and against the exact pipeline delay, including resets and consecutive launches. |
| `zvkt_lane` | All 32 integer lane operation selectors and SEW 8/16/32/64. Compares valid and proves the three-cycle pipeline delay with independent operands and merge-mask bits. |
| `zvkt_exec` | Production integer, crypto and floating-point slide-one executors, at VLEN 128/256/512. Compares idle/completion, the register-file write strobe, all four read rows after the first accepted instruction and the destination on enabled writes. Result data are free. Compares active byte enables under the predicate conditions below. Uses the registered VRF-read setting used by `vec_engine`. The FP slide tasks issue an instruction only while the executor is ready, as `vec_engine` does. The proof tracks a single slide context in each copy and excludes the lane-result and broadcast states. It checks entry, selection and return strobes on both full lanes and, at VLEN 256 and 512, both reduced lanes. It proves that every FP lane, the beat FIFO and the separate sum unit stay empty from reset. No sum can reserve a write or return flags, and the ordered adder remains idle. Slide covers use idle stand-ins for the lanes and adder (`zvkt_fp_idle_units.sv`). The slide proofs use the real units. |
| `zvkt_group` | Production group sequencer, dependency masks and integer lanes, at VLEN 128/256/512. Compares idle, group-ready, pending destination register masks, VRF write strobes and unsupported indication, including overlapping group instructions. Checks the read rows on group issue and the destination on every active group write. Checks byte enables under the conditions below. Also checks compare ownership, the mask write port and the merge of an arbitrary bit. Registered VRF read responses are cut to independent unconstrained values, overapproximating all stored data. Auxiliary execution units are quiescent; their active contracts are checked separately. The proofs also keep the idle FP executor's contexts, beats and lane entries empty, so the cover tasks replace the FP lanes and the ordered-sum adder with the same idle stand-ins. |
| `zvkt_vtox` | Off-head VMV.X.S at VLEN 128/256/512: oldest-tag selection, older-ROB/backend hazards, the production port-4 arbiter, data capture and CDB grant. Compares state, acceptance, port-4 request/grant, read enable, active read address, completion valid/tag, grant completion and local idle. Independent port-4 data can change every cycle. |

The integer executor uses the split-issue engine's `STREAM_ISSUE=1`.
Both copies receive the same issue pulse. A fresh instruction may arrive
on idle, stream readiness or the finishing write, as determined by the first
copy. Equality of those three signals is a property. The paired FP grant
and yield controls can vary independently each clock but are shared across
the copies. This includes pauses of the final product read.
The proof compares acceptance, the next read reservation, product read,
final read and write-slot selection as well as completion and write strobes.
It compares both copies in the current frame and proves the relation
across one arbitrary step.
The relation includes the first-read flag, widening selector, predicate
capture, beat index, product strobes and final-read history. Carry, borrow
and extension occupy the short packed pipe. The proof pairs every read and
last tag through the final write. Carry data cannot disable an element.
For extensions even an entirely masked beat retains its write slot.
A scalar insert leaves PRE directly. Its write depends on zero vstart
and nonzero vl. The proof relates this predicate across the two copies
and excludes the old element loop. Mask logic still needs its snapshot.
The proof frees write data, unused byte enables, divider completion
decisions and compression results independently in each copy. All
selected operations must preserve the observed timing for every value
on those wires. Three covers require a legal product handoff on the last
read, a legal successor on a finishing write and a product read resuming
after a paired grant. A replacement clears eligibility for the isolated
instruction covers so an older write cannot satisfy a successor's witness.

On acceptance each executor initializes its four read selectors.
`zvkt_exec` compares their outputs on every subsequent clock until reset,
including any later idle clocks. A write destination is compared only
while the write strobe is high. In the integer executor an older multiply
can write after its successor changes the decoded destination. The proof
therefore tracks the destination through both read stages and every live
product tag. Carry and extension share the first three tag stages before
their shorter return path. The relation also preserves the saved slide
offset's zero test and the gather index width. Vector gather indices and
variable slide distances remain public.

The slide proof uses registered hazards, predecoded overlap and external
read selection. FP rolling and dot pairing are enabled at VLEN 256 and
512. The selection, preparation request and dependency masks are shared
symbolic inputs. Slides issue singly with pairing and overlap inactive.
The copies must also agree on the outstanding read/write and destination
masks. A slide cannot request a paired read port or leave a paired read
outstanding. The address check relates all three registered element
widths to their decodes. It proves that a slide cannot obtain reads
through rolling or prefetch and that its active context cannot forward
a beat. Unallocated contexts can hold stale state.

The group proof keeps four induction frames. It checks that the idle
auxiliary pipelines cannot produce a write, including after an arbitrary
history of group operations. It frees arithmetic results below those
idle sequencers, along with VRF contents and inactive write enables.
The comparison keeps the production group lanes, issue logic and the
assertions on control, occupancy and write strobes. Integer and group
covers keep the arithmetic connected and emit Yosys witnesses without
formatting the whole executor as waveforms.

The off-head target includes a source projection of `vec_unit.sv`'s complete
`OV_*` region and its two helper functions. The formal runner and a fast test
require identical executable tokens; the projection retains the actual state
transitions and data formatting, including the `OV_IDLE -> OV_CHK -> OV_CAP_MV -> OV_OUT` path
and a granted `OV_OUT -> OV_CHK` handoff to the next pending tag.
All six off-head task reuse keys include both `vec_unit.sv` and
`tests/zvkt_vtox_projection.py`, in addition to the SBY inputs. Private proof
fixtures also stage both files, so changes to either invalidate those keys.
Pending tags, per-tag VMV.X.S metadata, older-ROB metadata, backend write masks,
memory and head-service requests and read strobes, head-service state, CDB grants
and flush controls are equal symbolic boundary inputs. The arithmetic
write mask includes all draining integer destinations. Each copy instantiates
the production port-4 arbiter, including retained read ownership. The four
metadata flags are zero for VMV.X.S; SEW and vs2
remain symbolic. VRF port-4 data are free independently. An address comparison
is qualified by a read request or another port owner because inactive addresses
can contain uninitialized metadata. This boundary proves the local off-head
path and shared VRF read arbitration. Upstream allocation, VIQ, memory and
CDB arbitration remain outside it.
The target also proves that a partial flush suppresses completion and retains
an older pending result and its tag. Its covers include offering a grant during
that pause and completing the retained result afterward. Additional assertions
retain an ungranted result and check the next tag immediately after a granted
handoff; covers reach that handoff and completion of the following result.

The scalar copies have independent source registers, immediate payload words
(including the precomputed AUIPC address), and shift-amount hints. Multiply
streams include MUL, MULH, MULHSU, MULHU, MULW, CLMUL, CLMULH and CLMULR, with
arbitrary interleaving. The product proof separately checks the validity of
the actual arithmetic pipelines. The direct shim compares the tag preview every cycle,
checks it against the next valid return one edge later, and compares
carry-less classification on valid returns. Buffered adapters admit
arbitrary shared grants. Direct multiply uses its production
always-accepted contract.

Each product proof compares a VLEN 256 reference with a second VLEN
256 shim, VLEN 128 and 512 shims and a shim with vectors disabled.
These four share one operand stream independent of the reference.
For any two streams at one width, both must match the same reference
under equal controls. All five instances must keep the divider idle
and its result invalid. Neither a configuration completion nor a
configuration record may be valid on any cycle of a product stream.
The grant covers use the two VLEN 256 copies.

Vector instruction words, SEW, LMUL, VL, VSTART and launch/reset controls are
equal. Integer-executor VXRM is equal and symbolic. The FP slide-one executor's
FRM is tied to zero, as are group-sequencer VXRM and FRM; those paths do not use
the rounding inputs for the covered operations. The executor proofs leave all
operand read-data bits free, including inactive elements and old destination
values, except for these explicit architectural control exemptions:

- Execution masks match in the executor proofs except for integer
  extensions and eight-lane products, including packed dots and
  fractional multiply. The scheduling and whole-port write checks
  allow different predicates for these operations. Carry and borrow
  inputs vary independently. The integer lane and group scheduling
  proofs also allow independent masks used by merge.
- Vector gather indices in the vs1 read port are equal for VRGATHER.VV and
  VRGATHEREI16.VV. Their source vector data remain independent.
- The scalar operand is equal for VRGATHER.VX and VSLIDEUP/DOWN.VX. It remains
  independent for VSLIDE1UP/DOWN.VX and VFSLIDE1UP/DOWN.VF.

### Byte enables

Byte enables select the bytes that an active write can change. They
can depend on an execution predicate. The extra checks leave every
handshake assertion in force even when those predicates differ.

* In the integer executor the proof compares write enables per byte
  until the first differing execution predicate captured since reset.
  It tracks the instruction's mask role through the two read stages,
  even if a successor issues before the response. Only the first packed
  read captures v0. Carry and borrow use v0 as data, so differing carry
  bits cannot disable this check. The proof checks that the base of
  each live beat is aligned to its element count, including widening
  beats and restarts at nonzero VSTART. It compares the destination of
  each live multiply forwarding slot unconditionally. It compares the
  slot's byte enables under the same predicate condition as the write.
* The group proof checks the execution predicate per beat at E0. It
  proves group alignment at the lane SEW and follows the predicate
  comparison through E1 and E2 to the write port. It always compares
  byte enables for unmasked beats, merges and mask-destination writes.
  For merge, v0 selects result data.
* Crypto and FP slide writes compare all byte enables on every write.

### Vector performance events

The [vector performance counters](../docs/vector-pmu.md) can expose
a change in useful work even at equal elapsed time. The paired checks
compare each executor's event outputs on every clock.

* Integer multiply, dot and other useful beats have the same predicate
  condition as the byte enables. The iteration event always agrees.
  The proof checks the dot selector in both multiply read stages.
* Crypto useful beats and FP slide useful beats, refills and conflicts
  must agree. The crypto and slide mask rules are unchanged.
* The group proof compares busy, compare ownership, FP conflict, RAW,
  iteration and simultaneous write events. It compares useful group
  work on each valid beat with equal execution predicates and on
  every bubble. No idle auxiliary may report useful work. In particular,
  the proof keeps the FP sum queue empty and excludes adder launches.

### Reset and legal inputs

Reset is required initially and remains free afterward. Vector configuration
is symbolic across its full port widths; the proofs do not fix VL=2, LMUL=1,
a particular mask or a particular operand distribution. Covers qualify
completed executor operations with the production legality predicate and VL
capacity. Additional assertions establish equality of control state and
counters to support induction; none assumes equality of internal DUT state.
Production `FORMAL` assumptions are disabled, and the normal undefined-value
handling is retained. Payload cuts leave the scheduling and completion checks in place.

The integer executor's packed mask-logical path uses `ML_WRITE` (state 29),
after the pipelined slide/gather states 22..23, grouped multiply states 24..25,
compress state 26, and excluded reduction states 27..28.
The older harness rejected every state above 25 and classified every state
at or above 22 as grouped multiply. On the packed executor, its induction
trace for VMXOR.MM (`0x6e48abd7`) reached state 29 in both copies, with equal
idle and write strobes; those two auxiliary state assertions failed.
This was a harness mismatch, not a data-dependent handshake difference.
The corrected state classification admits packed mask writes only for mask
logic and still excludes reductions. New assertions prove equality of the
current, first and last beat controls and the last active bit after PRE has
initialized them. Completion, write-strobe and state equality remain
unchanged, with no new assumptions or operand restrictions.

## Scalar instruction inventory

The 72 implemented RV64 Zkt table entries comprise 30 base instructions,
five products, 16 compressed forms, three Zcb forms and 18 bit operations.
Zicond adds two separate obligations. These paths are common to all vector
widths. The multiply proof includes the idle configuration unit
at each width and also checks the scalar-only configuration.
Compressed instructions expand to their ordinary scalar operation before
execution; decompression has no data-register inputs.

| Instructions | Evidence |
| --- | --- |
| LUI, AUIPC; ADDI, SLTI, SLTIU, XORI, ORI, ANDI; SLLI, SRLI, SRAI | `zkt_scalar:alu*` |
| ADD, SUB, SLL, SLT, SLTU, XOR, SRL, SRA, OR, AND | `zkt_scalar:alu*` |
| ADDIW, SLLIW, SRLIW, SRAIW; ADDW, SUBW, SLLW, SRLW, SRAW | `zkt_scalar:alu*` |
| MUL, MULH, MULHSU, MULHU, MULW | `zkt_scalar:mul*`, `zkt_products` |
| C.NOP, C.ADDI, C.ADDIW, C.LUI, C.SRLI, C.SRAI, C.ANDI, C.SUB, C.XOR, C.OR, C.AND, C.SUBW, C.ADDW, C.SLLI, C.MV, C.ADD | Expansion to the covered ALU operations; HINT forms are exempt but do not require a different proof |
| C.MUL, C.NOT, C.ZEXT.B | Expansion to MUL, XORI and ANDI respectively |
| ROL, ROR, RORI, ROLW, RORW, RORIW; ANDN, ORN, XNOR; PACK, PACKH, PACKW; BREV8, REV8; XPERM4, XPERM8 | `zkt_scalar:alu*` |
| CZERO.EQZ, CZERO.NEZ | `zkt_scalar:alu*` covers both input values under the separate Zicond rule below |
| CLMUL, CLMULH | `zkt_scalar:mul*`, `zkt_products`; CLMULR is additionally checked |
| Scalar AES, SHA-256, SHA-512, SM3, SM4; entropy-source CSR | Not implemented by this core; no passing execution claim |
| RV32-only AES/SHA forms, ZIP and UNZIP | Outside this RV64 implementation |

`int_muldiv_shim`'s `MULW_TWO_STAGE=1` replaces the 32-bit word multiplier with
`mul_low_half`. Its proof leaves both operands free in every cycle and shows a
valid result one cycle after every launch unless reset cancels it.
`zkt_products` checks both the single-cycle word result and the four-cycle
low-64 tap against launch history. Only the arithmetic datapath sees
the partial products and carry. The completion-slot guard and next-tag
selection use the operation and tracker state.

Division/remainder, memory, conditional branches, ordinary CSR accesses and
general floating-point arithmetic are outside the scalar Zkt list; the seed
CSR exception is listed above. In particular,
the scalar divider's leading-zero skipping is operand-dependent and is not
covered by a Zkt guarantee. The unrestricted ALU selector also includes
implemented bit operations outside the Zkt list.

[Zicond 1.0.0, sections 10.1.1.1 and 10.1.1.2](https://docs.riscv.org/reference/isa/v20260120/unpriv/zicond.html)
requires the timing of CZERO.EQZ and CZERO.NEZ to be independent of the
values of both rs1 and rs2 when Zkt is implemented. This requirement
appears in the instruction descriptions, outside the scalar crypto tables.

## Vector instruction inventory

Braces below denote all implemented forms of the named family. Legality and
result correctness remain the responsibility of the existing ISA and RTL
functional tests.

| Instructions | Evidence |
| --- | --- |
| VANDN.{VV,VX}; VBREV.V, VBREV8.V, VREV8.V, VCLZ.V, VCTZ.V, VCPOP.V; VROL.{VV,VX}, VROR.{VV,VX,VI} | `zvkt_lane`, `zvkt_group` |
| VWSLL.{VV,VX,VI} | `zvkt_lane`, `zvkt_group` |
| VCLMUL.{VV,VX}, VCLMULH.{VV,VX} | `zvkt_exec:crypto*` with the real shared 2/4-lane carry-less units (`u_ghash` and, at VLEN 256/512, `g_ghash_hi.u_ghash_hi`) |
| VADD.{VV,VX,VI}, VSUB.{VV,VX}, VRSUB.{VX,VI}; VWADD/U and VWSUB/U in .VV/.VX/.WV/.WX forms | `zvkt_lane`, `zvkt_group` |
| VADC, VMADC, VSBC, VMSBC in their supported vector/scalar/immediate carry forms | `int*`, with independent carry mask data |
| VMSEQ, VMSNE, VMSLT/U, VMSLE/U, VMSGT/U in their supported vector/scalar/immediate forms | `zvkt_lane`, `zvkt_group` |
| VMV.V.{V,X,I}, VMV.S.X, VMV1R.V, VMV2R.V, VMV4R.V, VMV8R.V | Group/lane for broadcasts and whole-register moves, `int*` for scalar-element moves |
| VMV.X.S | `zvkt_vtox:move*`, including signed element-zero extraction at every SEW |
| VSEXT.VF{2,4,8}, VZEXT.VF{2,4,8} | `int*` |
| VAND, VOR, VXOR in .VV/.VX/.VI forms | `zvkt_lane`, `zvkt_group` |
| VMAND.MM, VMNAND.MM, VMANDN.MM, VMXOR.MM, VMOR.MM, VMNOR.MM, VMORN.MM, VMXNOR.MM | `int*`, including packed 64-bit mask writes with independent mask-register operands |
| VMUL, VMULH, VMULHU, VMULHSU, VWMUL, VWMULU, VWMULSU in .VV/.VX forms | `int*`, including the production multiply lane |
| VMACC, VMADD, VNMSAC, VNMSUB, VWMACC, VWMACCU, VWMACCSU in .VV/.VX forms; VWMACCUS.VX | `int*`, including independent accumulator operands |
| VMERGE.{VVM,VXM,VIM} | `zvkt_lane`, `zvkt_group` |
| VRGATHER.{VV,VX,VI}, VRGATHEREI16.VV | `int*`; index operands are public controls |
| VSLL, VSRL, VSRA in .VV/.VX/.VI forms; VNSRL/VNSRA in .WV/.WX/.WI forms | `zvkt_lane`, `zvkt_group` |
| VSLIDEUP/DOWN.{VX,VI}, VSLIDE1UP/DOWN.VX | `int*`; only the variable slide amount is public |
| VFSLIDE1UP/DOWN.VF | FP station, `fp_shim` fast result, CDB and ROB controls (scheduling check), then `zvkt_exec:slide*` (executor). Scalar FP bits including NaNs remain free. The core wiring check follows all 64 bits from commit to the vector unit. |
| VAESDF/DM/EF/EM.{VV,VS}, VAESZ.VS, VAESKF1/2.VI; VSHA2MS.VV, VSHA2CH/CL.VV at SEW32/64; VGHSH.VV, VGMUL.VV | `crypto*`, including real AES, SHA-2 and GHASH groups |

Vector SM3/SM4 are not implemented. Storage, divide/remainder, saturating and
averaging operations, clip, compress, mask scans/population-count-to-scalar,
min/max, reductions, rounded shifts and vector configuration are excluded by
Zvkt. FP slide-one is explicitly included despite the general FP exclusion.
The eight-lane integer timing proof additionally compares completion and
write strobes for `vsmul` and all enabled `vdot4a*` forms. This extra
coverage does not change the instructions required by Zvkt.

The `vec_fixed_packed` checks cover the packed fixed-point schedule at
VLEN 128, 256 and 512, including fractional multiply on two or four lanes. The
first read follows issue and preparation. Nonempty instructions read
one destination beat per clock, starting at the register containing
`vstart`. The registered write slot follows each read by seven clocks
(eleven for the packed `vsmul`). Predication controls byte enables and
may suppress the entire packed write. The final slot allows handoff whether it writes or
not. Empty bodies release after preparation. These predictions use
the instruction, SEW, length, restart and mask. The same check covers carry,
borrow and extension. A mask result writes once, on the last beat. Neither
v0 nor any other data changes those three families' timing. Scalar and vector data,
including shift amounts and saturation, cannot move any slot. The
proof allows both pair controls to change on every edge. It covers
executor timing, without fixing stalls upstream of acceptance.

With eight lanes, `vsmul` uses the product pipeline. Every returned
beat asserts the write strobe, even when the byte enables are all
zero. The two-copy timing check varies the mask as well as the data
on this path. The instruction holds the executor until its final write.

## Checking the inventory

The [form inventory](../verif/cocotb_tests/integration/operand_forms.py)
is independent of the program's assembly loops. It requires 72 Zkt
forms, both Zicond instructions, 169 Zvkt forms and 16 additional vector
crypto forms. Different element widths of the same mnemonic count once.
The [input checks](../tests/test_operand_forms.py) use the assembled
instruction words and check their offsets against the binary.

For the scalar shims and the three auxiliary vector executors, the input
checks read the safety task's Slang command and turn the elaborated
assumptions into assertions. On one issue clock after reset, they ask
whether those assertions hold with these inputs.

* For each ALU configuration the entire issue packet is free. For each
  multiply configuration only the operation field is fixed, in turn,
  to the eight products including CLMULR. C.MUL uses MUL.
* For integer, crypto and FP slide executors at all three default widths,
  fix the opcode, function and any subopcode or required mask bit.
  Leave register numbers and other operand bits free. The FP slide
  check requires idle. The other two leave idle free, so the check
  includes stream replacement.

The checks require at least one rejected assignment for DIVU on each
multiply task and for the all-zero word on each vector executor task.
These checks catch a missing selector in the formal assumptions. They
do not establish reachability from reset. The group
and off-head move proofs have no comparable opcode filter in their
assumptions. Their dispatch is checked in simulation.

## Proof and cover matrix

CI selects 24 safety proofs and 24 separate reachability tasks. Each
pair below has one unbounded proof and one bounded cover. The scalar
proofs use PDR. The integer executor uses one-step induction and the
other vector proofs and product proofs use induction over several frames.

| Target | Independent of VLEN | VLEN 128 | VLEN 256 | VLEN 512 |
| --- | --- | --- | --- | --- |
| `zkt_scalar` | 2 ALU pairs | 4 shared multiply proofs | 4 multiply pairs | 4 shared multiply proofs |
| `zkt_products` | 2 pairs | | | |
| `zvkt_lane` | 1 pair | | | |
| `zvkt_exec` | | integer, crypto, slide | integer, crypto, slide | integer, crypto, slide |
| `zvkt_group` | | group | group | group |
| `zvkt_vtox` | | move | move | move |

Each multiply proof includes all three widths and the scalar-only
configuration in the same task. The four covers use the VLEN 256 pair.
Slide and group proofs use two FP lanes at VLEN 128 and four at VLEN
256 and 512. Four additional local proofs repeat the same checks with
two FP lanes at VLEN 256 and 512. The corresponding covers substitute
idle FP units. Integer covers allow 90 frames. The VLEN 512 integer
tasks include independent product masks, packed dots and fractional
multiplies on eight lanes.

The [registered tasks](../tests/test_run_formal.py) and SBY files specify
the limits. The [measurement records](../tests/fixtures/ci_formal_budgets/)
give the elapsed or CPU cost and source per CI task. Fast tests check
unique shard selection, matching limits and the 2.2 times budget margin
including parallel contention. Both buffered multiply covers budget
for checking the product bit through the queue and adapter.

## What the witnesses exercise

The scalar completion covers require an unflushed grant tied to differing
operands. The ALU uses ADD with both sources differing and a valid write
hint. The multiply witness follows the first accepted operation after reset,
a MUL whose two source low bits each differ between copies. Both
grants must carry its saved tag and different result bits at bit zero. A flush or
another launch before its FU return disqualifies this witness. These
conditions apply only to covers. The timing assertions still compare
arbitrary interleavings. CZERO.EQZ and CZERO.NEZ each have a grant with
different first operands, opposite zero tests and different payloads.
A separate cover stalls a buffered result and
requires differing payloads at grant, checking bit zero for MUL and the
full value for ADD. An ALU payload overwrite clears the
buffered witness and stall markers. FU valid remains unconstrained while
pending in the proof. Group covers allow only legal, supported, nonempty Zvkt
group instructions in the witness history and observe actual VRF write
strobes. They separately reach ordinary writes, compare-mask writes, active
overlap, RAW stalls and recovery, multiple register groups, and four accepted
instructions completing. The recovery cover follows the stalled sequencer
entry through issue and the pipeline to that entry's own final writeback,
including the extra compare-mask write cycle. Three more covers reach
an independent issue at the old compare's final E2, a dependent read
blocked there and a new compare seed while the old result is written.
The seed witness requires a different value at the watched bit. That
bit's index is sampled at reset and held fixed. Its reference starts
with the VRF response, takes the lane bit for each active write and
keeps the previous bit elsewhere. This checks the merge and timing
given the lane results. Additional covers track the final writes of whole moves, widening arithmetic, narrowing shifts and
widening shifts. The witness requires differing register operands at E0
after half selection and a nonzero byte enable at writeback. Register
moves use operand B and arithmetic uses operand A.

The RAW recovery witnesses require different lane inputs at E0
and at least one enabled byte on the final write. The ALU buffer
covers capture a result, stall and then drain on a grant with the
original differing payload.

The crypto proof compares the read and destination tags, valid bits,
write strobes, addresses, enables and handoff controls across both copies.
It allows replacement on the final read and during drain. Completion
witnesses track an isolated instruction from idle through a write and
return to idle. Replacement clears that witness. On the first valid
VRF response, the first element must be active and the low 64 bits of
the vs2 group being captured must differ between copies. Both copies
must select the VRF. Scalar keys select lane zero even on restart.
This comparison uses bits consumed by every form, including the first
half of a split SHA-512 group. Every nonempty crypto completion cover
requires this difference, including VCLMUL/H, VAESKF1/2 and VGHSH.
The empty-length cover first completes a nonempty operation with differing
captured operands, then completes the empty operation without a write.

In each copy the proof also shows that exactly one of the AES, SHA-2, GHASH
and carry-less units holds each launched slot, from the unit's input through
core return and the separate write register. All four units launch from
extraction. AES returns at age one and forwards at distance two. The
next two registers provide distance-three forwarding and align the result
with GHASH, SHA-2 and carry-less multiply at age three. Each non-split
producer supports a four-cycle bypass. Age four realigns the result in `s4_align_q` and tracks
its owner with `aes_valid_q`, `sv_q`, `gv_q` and `cv4_q`. At VLEN 128,
`split_align_q` holds the upper half of a split SHA-512 result.
The proof checks the owner at each age so induction excludes returns
for empty slots.

At VLEN 128, 256 and 512, streaming witnesses issue a legal producer first
after reset and accept a legal same-width consumer on stream-ready.
The witnesses exercise AES, GHASH, SHA-2 and carry-less multiply.
`stream_bypass_aes_s2` requires the first AES return to reach a dependent
read at distance two. The proof compares both early match histories
and their validity across copies with independent operand data.
`stream_bypass_ghash_s4` selects a differing GHASH or GMUL result for an
AES or SHA-256 consumer. `stream_bypass_sha_s4` exercises a non-split SHA
producer with differing first-source data and a SHA consumer.
Both covers select the distance-four VS2 tap and require the upper half
to be active and forwarded at VLEN 256 and 512. The split SHA-512 witness
at VLEN 128 selects the distance-eight write tap.
Both start at zero with the same LMUL, and the consumer's vector VS2 names
the producer's destination. Each witness follows the consumer's first response
through the registered VRF read pipeline, verifies the active VS2 bypass tap
on the extraction edge, and launches that active group.

For the GHASH witness, a common nonzero multiplier, equal VS1 values
and different destination operands imply different products. Each
witness establishes reachability for one opcode pair per width.

Crypto covers distinguish all AES round subencodings in both .VV and .VS,
VAESZ.VS, VGMUL.VV, and each SHA-2 opcode at both SEW32 and SEW64. The VLEN128
SHA-512 covers require an actual write through `split_group`. Off-head covers
complete VMV.X.S with differing captured results at each SEW, including hazard,
port-ownership and CDB-grant stalls before completion.

The first VRF response initializes the broadcast key and mask. In the
split case the low half is captured before the high half triggers launch.

The other cover operands were checked for the same use of uninitialized
state. The integer executor captures the entire carry-mask register before
using it; group witnesses use the live VRF read word and reset pipeline
markers. The product and lane witnesses qualify pipeline data with valid
outputs after filling the pipeline. Off-head witnesses observe the fully
assigned scalar result after capture. The scalar buffer witness now discards
its association when a later input overwrites the held result.

At each of VLEN 128, 256 and 512, every packed mask-logical opcode has a
completed witness with at least two 64-bit writes, a nonzero start within
the first beat and a partial final beat.
Both captured source operands must differ in active bits of a consumed beat;
unused scalar inputs, inactive bits and reset-free dead state cannot satisfy
these witnesses.

## Shared scheduling logic

[`test_operand_scheduling.py`](../tests/test_operand_scheduling.py) checks
the connections around the paired units. Slang and Yosys elaborate the
production scheduling paths at VLEN 128, 256 and 512. The standalone
scalar register files are common to all widths. These checks map RAMs
to registers except in the dedicated vector register-file check, which
keeps the memory ports visible. Each observed control bit has a cone of possible
drivers. The check walks back through every data choice and select,
including register inputs, enables and resets, until it reaches a fixed
point. It preserves bit positions through storage and multiplexers. For
operations without a bit-level rule it includes all inputs. An
unaccounted driver or a single marked data bit in a control cone fails
the test.

This gives an induction over clocks. Start with the same state on the bits
in that cone. Equal boundary controls imply equal observations **and** equal
next values of all its registers. Thus no sequence of independent operand
values can change those observations. Separate checks require paths from
dispatch to issue, from completions to both result lanes, through the
vector queue, from crypto results to the VRF and from a VRF read to scalar
completion. These checks establish connectivity. Separate covers exercise
the handshakes.

* The dispatch check lets all integer and FP lookup values and raw
  integer reads differ. It checks **every** output on both slots except
  the operand words in the station packets. This includes allocation,
  rename requests, pair blocking, stalls, tags and operand readiness.
* The scalar register-file check keeps both write ports, the reads for
  both dispatch slots and the extra read per file. It traces selection
  of same-cycle writes, addresses, physical bank enables and all 32
  last-writer entries in each of the twelve read copies. Write data,
  bank outputs and register values are private.
* The scalar scheduler elaborates `tomasulo_wrapper` with split dispatch,
  repair, back-to-back wakeups, early product injection and vector support.
  It marks dispatch operands and immediates, repair values, issue data,
  result words and broadcasts. It checks both integer issue slots and the
  multiply, memory and FP issue controls, station capacity, wakeup tags,
  adapter occupancy, early product offer and injection, live bypass
  selections, both CDB packets' metadata and the FU grants. The two
  address operands of the memory issue packet must agree. Store
  misalignment can otherwise change a completion request.
  It follows product admission and completion and divider start and
  kill. It includes the real vector configuration unit sharing the
  multiplier station. Configuration results may differ. Start, kill, occupancy,
  arbitration, acceptance and completion tags must agree. Two checks
  trace data from issue to the configuration result and from there
  to the arbiter.
* For VFSLIDE1UP/DOWN.VF the FP station issues `VARITH_F`. The fast
  path in `fp_shim` passes the scalar operand through `FAST_MVXF`.
  The check includes its tracker, forwarding, contention with FMA,
  skid queue and FIFO through result arbitration. Result bits and
  FP flags are private. It checks connectivity from issue to the
  fast result and on to forwarding and completion.
* Both rename slots use the actual alias table. Register-file values
  vary independently. Renamed bits, source tags and checkpoint
  availability must agree. The ROB checks include allocation, occupancy,
  done bits, early write signals, the live commit packets and the two
  registered commit buses. Connectivity checks follow both CDB lanes to
  retirement and a result back to dispatch repair. Store-conditional
  failure controls store retirement. Before taking the registered
  outcome as public, the check requires `commit_q_sc_failed` to sample
  exactly `is_sc && value[0]` on each rising edge. This excludes
  every non-SC result. The check follows store commit and discard
  decisions under equal outcomes.
* The core check elaborates `cpu_ooo` with real dispatch, commit actions
  and scalar register files. It checks the scheduler's allocation, hold,
  readiness, bypass and source-address inputs and the vector unit's
  allocation, configuration, head safety, flush, commit and grant
  controls **at the instance pins**. It checks the wiring of both slots'
  eight station packets, register values and rename lookups, all 64
  bits from the first registered commit to `vec_unit.i_commit_value`,
  and the complete vector-to-scalar response to completion port 6.
* The vector model elaborates `vec_unit` and `vec_engine` at VLEN 128,
  256 and 512. Scalar queue values, VRF responses, executor write data
  and the off-head result are private. Observations include admission,
  hazards and queue pops, group pipeline occupancy, draining masks, read
  and write owners, port 4, register selectors, write strobes and
  vector-to-scalar result control. These checks include arbitration with
  busy peers whose control signals are equal across copies. They
  reject even a single producer byte enable in a scheduling decision.
  A second pass checks the byte enables selected at the VRF ports
  given equal producer enables. It treats the group's registered
  write mask as an input only for this second check.
* The vector event check follows useful beats, stalls and conflicts
  through `vec_unit` to its registered event word. It takes the group's
  E2 active elements and peer events as equal inputs. The paired
  group check above covers inactive cycles when E2 data can be stale.
  The check rejects paths from the group write byte mask and the
  marked payload bits to this word. The core check follows the
  event word to the CSR file input.
  This boundary excludes event selector programming, CSR-local
  events and the contents of the counters themselves.
* A standalone check of `vec_vrf` follows all five readers and both
  writers at each width. Write data and every storage read may differ.
  Given equal addresses, write strobes and byte enables, the check
  traces the control pins of both writer memories, including their
  per-byte write enables and all five read ports on each memory.
  The proof allows even reads of the same address to vary independently.
  It checks the complete last-writer table per byte, including each
  table's write data and the registered writer selection at each read
  port.

### Limits

The structural checks have explicit boundaries. Each takes the
control outputs of the listed peer modules as equal inputs. These include
load and store queues, translation, divider and
unrelated FP arithmetic units (`fp_engine`, `fp_div_unit`, `fp_fma_pipe`)
in the scalar model and the auxiliary vector executors, VRF and
memory peers in the vector model. The paired proofs above justify the
stated handshake equalities for their instruction subsets. The core
check treats the two schedulers as peers. It makes commit values, issue
operands, lookup and register data, broadcasts and the vector-to-scalar
response value private. It assumes equal control from decode, recovery,
branch, CSR, trap and memory peers. The lists of peers and the observed
pins in the test define the scope of each check. Register
selectors from the auxiliary units are inputs to the arbitration check.
The executor proofs justify equal selectors for the cases above. They
exclude uninitialized rows before the first acceptance and disabled
write destinations. The byte-enable comparisons require the public
predicates described above. Result values remain free.

There is no unbounded proof here of the whole path from fetch to retirement.
Secret-dependent control flow, memory addresses, exceptions or control
inputs to other operations can change execution time. The checks do not
establish functional correctness, power or electromagnetic leakage bounds,
or whole-program constant time.

### Negative controls

To exercise the structural checks in a disposable copy, gate just one
control with a low operand bit. For example, gate the product offer with
`mul_shim_out.value[0]`, the back-to-back guard with `bypass_value_1[2]`,
the multiply grant with its result bit zero or `pop_int_exec` with
`e_scalar[0]`. Each change must expose a data path to the named control.
Gating `fast_direct_push` with `fast_result[0]` tests the FP handoff.
For rename and retirement, gate the first source's renamed bit with a
register-file bit, the ROB's raw commit with a head value bit, or the
second registered commit strobe with an incoming result bit.
In dispatch and the scalar register files, gate dispatch valid with a raw
integer operand or a bank write or bypass hit with the incoming word.
In the core, gate vector allocation with a commit value bit, or invert
one bit on the scalar path into the vector unit.
In the vector register file, gate one byte write or last-writer update
with a bit of write data, or let the address on the fifth read port
depend on one of the stored bits.
At VLEN 256, gate the paired FP grant with an integer byte enable,
or invert a selected VRF byte enable with a crypto result bit.
For the vector events, gate an active multiply, slide, AES or group
beat with a data bit, perturb the event sample with a queued scalar
bit or change the CSR-bound pulse with a bit of the commit value.
For the shared scalar station, let a product set the configuration
record valid bit at just one width, gate a configuration grant with its
value or remove `is_sc` from the store-conditional failure test.
For the paired checks, gating a lane's valid strobe with an operand bit
in both copies must break the equality. A bounded failure from reset
demonstrates reachability. An induction failure alone may start in an
unreachable state.

## Whole-core finite simulation comparison

`./scripts/frost.py cocotb cpu_top_operand_timing` checks a single VLEN 256
binary on `cpu_top`. One load supplies a private word. Its address,
all instructions, configuration, gather indices and variable slide distances
stay fixed. The program uses v0 as carry and merge data, never as a secret
execution predicate. It ends with a vector-to-scalar round trip and a fixed
MMIO success store. The test requires the complete sequence
of retired PCs before WFI, different multiply results and different
enabled vector write bytes.

Only the first integer issue port carries a PC. The test records the
last integer or multiply issue for each ROB tag, then checks the port
class and operation against the retiring PC and the disassembled form.
This includes the operation after compressed expansion. The vector
comparison counts the instruction words observed at each queue pop
and at off-head move acceptance, preserving multiplicity. Each schedule's
reference trace must match the inventory. The other inputs must reproduce
that trace cycle for cycle.

The four input words run once with periodic backpressure and delayed reads
and once with always-ready request channels and short reads. Within each
schedule the cycle counts and sampled records must match. Each record
includes both integer issue ports, multiply, memory and FP issue,
early wakeups, CDB grants and destinations, vector queue activity,
retirement and AXI ready and valid. It compares both registered copies
of the vector event word and requires observations of backend activity,
integer activity, multiplies, FP slides and crypto work. It compares
read ownership on every clock, all four engine row addresses while
selected, the port-4 address while enabled, and write destinations
and byte strobes on each enabled write. Idle VRF selectors can retain
prior state across resets.

Valid AXI packets include addresses, IDs, sidebands,
byte strobes and data even when stalled. The test identifies the one
input response by accepted address and ID, verifies the entire beat and
normalizes just that word. Coherence requests stay disabled. This is
a finite integration regression with interrupts and debug inactive.

Run the formal targets and integration checks through the pinned image.

```bash
./scripts/frost.py formal --target zkt_scalar
./scripts/frost.py formal --target zkt_products
./scripts/frost.py formal --target zvkt_lane
./scripts/frost.py formal --target zvkt_exec
./scripts/frost.py formal --target zvkt_group
./scripts/frost.py formal --target zvkt_vtox
./scripts/frost.py run python3 -m pytest -q tests/test_operand_scheduling.py
./scripts/frost.py run python3 -m pytest -q tests/test_operand_forms.py
./scripts/frost.py cocotb cpu_top_operand_timing
```
