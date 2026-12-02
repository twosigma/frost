# Operand-independent execution

The Zkt and Zvkt targets compare two copies of the production execution RTL
from reset. Instruction and external control streams are equal; data operands
are independent symbolic values. The properties compare completion cycles,
backpressure and write handshakes on every cycle. These are unbounded safety
proofs, with separate reachable covers; they do not infer latency from
instruction-result equivalence or a few chosen operand pairs.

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
| `zkt_scalar` | Both ALU shift-hint settings and their production adapter parameters, including ALU2's precomputed flush-age input; scalar multiply with production `VECTOR=1`, direct/buffered output and short/full-width MULW. Compares FU busy, FU completion valid/tag, CDB completion valid/tag and adapter pending. Full/partial flushes, tags, write hints, age hints and grants vary freely but equally. The ALU operation code is unrestricted, also covering Zicond and the other implemented ALU operations. |
| `zkt_products` | Actual 64-bit signed-correction multiplier, 32-bit word multiplier and carry-less multiplier. Compares result-valid and completion preview between copies and against the exact pipeline delay, including resets and consecutive launches. |
| `zvkt_lane` | All 32 integer lane operation selectors and SEW 8/16/32/64. Compares valid and proves the three-cycle pipeline delay with independent operands and merge-mask bits. |
| `zvkt_exec` | Production integer, crypto and floating-point slide-one executors, including their arithmetic children, at VLEN 128/256/512. Compares idle/completion and the register-file write strobe; result values, register addresses and byte masks are outside this latency contract. Uses the registered VRF-read setting used by `vec_engine`. |
| `zvkt_group` | Production group sequencer, dependency masks and integer lanes, at VLEN 128/256/512. Compares idle, group-ready, pending destination register masks, VRF write strobes and unsupported indication, including overlapping group instructions. Registered VRF read responses are cut to independent unconstrained values, overapproximating all stored data. Auxiliary execution units are quiescent; their active contracts are checked separately. |
| `zvkt_vtox` | Off-head VMV.X.S at VLEN 128/256/512: oldest-tag selection, older-ROB/backend hazards, port-4 ownership, data capture and CDB grant. Compares state, acceptance, read enable, active read address, completion valid/tag, grant completion and local idle. Independent port-4 data can change every cycle. |

The off-head target includes a source projection of `vec_unit.sv`'s complete
`OV_*` region and its two helper functions. The formal runner and a fast test
require identical executable tokens; the projection retains the actual state
transitions and data formatting, including the `OV_IDLE -> OV_CHK -> OV_CAP_MV -> OV_OUT` path.
Pending tags, per-tag VMV.X.S metadata, older-ROB metadata, backend write masks,
port ownership, head-service state, grants and flush controls are equal symbolic
boundary inputs. The four metadata flags are zero for VMV.X.S; SEW and vs2
remain symbolic. VRF port-4 data are free independently. An address comparison
is qualified by a read request or another port owner because inactive addresses
can contain uninitialized metadata. This boundary proves the local off-head
path. Upstream allocation, VIQ, memory and arbitration remain outside it.

The scalar copies have independent source registers, immediate payload words
(including the precomputed AUIPC address), and shift-amount hints. Multiply
streams include MUL, MULH, MULHSU, MULHU, MULW, CLMUL, CLMULH and CLMULR, with
arbitrary interleaving. The product proof separately checks the validity of
the actual arithmetic pipelines, rather than relying only on the shim's
completion tracker. Buffered adapters admit arbitrary shared grants; direct
multiply uses its production always-accepted contract.

Vector instruction words, SEW, LMUL, VL, VSTART and launch/reset controls are
equal. Integer-executor VXRM is equal and symbolic. The FP slide-one executor's
FRM is tied to zero, as are group-sequencer VXRM and FRM; those paths do not use
the rounding inputs for the covered operations. The executor proofs leave all
operand read-data bits free, including inactive elements and old destination
values, except for these explicit architectural control exemptions:

- A mask used to enable execution is equal between copies. Carry/borrow input
  masks remain independent data. The integer lane and group scheduling proofs
  also allow independent masks used by merge.
- Vector gather indices in the vs1 read port are equal for VRGATHER.VV and
  VRGATHEREI16.VV. Their source vector data remain independent.
- The scalar operand is equal for VRGATHER.VX and VSLIDEUP/DOWN.VX. It remains
  independent for VSLIDE1UP/DOWN.VX and VFSLIDE1UP/DOWN.VF.

Reset is required initially and remains free afterward. Vector configuration
is symbolic across its full port widths; the proofs do not fix VL=2, LMUL=1,
a particular mask or a particular operand distribution. Covers qualify
completed executor operations with the production legality predicate and VL
capacity. Additional assertions establish equality of control state and
counters to support induction; none assumes equality of internal DUT state.
Production `FORMAL` assumptions are disabled, and the normal undefined-value
handling is retained. No arithmetic module is replaced by a latency stub.

## Scalar instruction inventory

Every implemented member of the Zkt list reaches one of the paths below.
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
| ROL, ROR, RORI, ROLW, RORW, RORIW; ANDN, ORN, XNOR; PACK, PACKH, PACKW; BREV8, REV8 | `zkt_scalar:alu*` |
| CLMUL, CLMULH | `zkt_scalar:mul*`, `zkt_products`; CLMULR is additionally checked |
| XPERM4, XPERM8; scalar AES, SHA-256, SHA-512, SM3, SM4; entropy-source CSR | Not implemented by this core; no passing execution claim |
| RV32-only AES/SHA forms, ZIP and UNZIP | Outside this RV64 implementation |

Division/remainder, memory, conditional branches, ordinary CSR accesses and
general floating-point arithmetic are outside the scalar Zkt list; the seed
CSR exception is listed above. In particular,
the scalar divider's leading-zero skipping is operand-dependent and is not
covered by a Zkt guarantee. CZERO.EQZ/NEZ and implemented bit operations outside
the Zkt list are included by the unrestricted ALU-selector proof.

## Vector instruction inventory

Braces below denote all implemented forms of the named family. Legality and
result correctness remain the responsibility of the existing ISA and RTL
functional tests.

| Instructions | Evidence |
| --- | --- |
| VANDN.{VV,VX}; VBREV.V, VBREV8.V, VREV8.V, VCLZ.V, VCTZ.V, VCPOP.V; VROL.{VV,VX}, VROR.{VV,VX,VI} | `zvkt_lane`, `zvkt_group` |
| VWSLL.{VV,VX,VI} | `zvkt_exec:int*` |
| VCLMUL.{VV,VX}, VCLMULH.{VV,VX} | `zvkt_exec:crypto*` with the real carry-less lane |
| VADD.{VV,VX,VI}, VSUB.{VV,VX}, VRSUB.{VX,VI}; VWADD/U and VWSUB/U in .VV/.VX/.WV/.WX forms | Group/lane for single-width, `int*` for widening |
| VADC, VMADC, VSBC, VMSBC in their supported vector/scalar/immediate carry forms | `int*`, with independent carry mask data |
| VMSEQ, VMSNE, VMSLT/U, VMSLE/U, VMSGT/U in their supported vector/scalar/immediate forms | `zvkt_lane`, `zvkt_group` |
| VMV.V.{V,X,I}, VMV.S.X, VMV1R.V, VMV2R.V, VMV4R.V, VMV8R.V | Group/lane for broadcasts; `int*` for scalar-element and whole-register moves |
| VMV.X.S | `zvkt_vtox:move*`, including signed element-zero extraction at every SEW |
| VSEXT.VF{2,4,8}, VZEXT.VF{2,4,8} | `int*` |
| VAND, VOR, VXOR in .VV/.VX/.VI forms | `zvkt_lane`, `zvkt_group` |
| VMAND.MM, VMNAND.MM, VMANDN.MM, VMXOR.MM, VMOR.MM, VMNOR.MM, VMORN.MM, VMXNOR.MM | `int*`, with independent mask-register operands |
| VMUL, VMULH, VMULHU, VMULHSU, VWMUL, VWMULU, VWMULSU in .VV/.VX forms | `int*`, including the production multiply lane |
| VMACC, VMADD, VNMSAC, VNMSUB, VWMACC, VWMACCU, VWMACCSU in .VV/.VX forms; VWMACCUS.VX | `int*`, including independent accumulator operands |
| VMERGE.{VVM,VXM,VIM} | `zvkt_lane`, `zvkt_group` |
| VRGATHER.{VV,VX,VI}, VRGATHEREI16.VV | `int*`; index operands are public controls |
| VSLL, VSRL, VSRA in .VV/.VX/.VI forms; VNSRL/VNSRA in .WV/.WX/.WI forms | Group/lane for single-width, `int*` for narrowing |
| VSLIDEUP/DOWN.{VX,VI}, VSLIDE1UP/DOWN.VX | `int*`; only the variable slide amount is public |
| VFSLIDE1UP/DOWN.VF | `zvkt_exec:slide*`; scalar FP bits, including NaNs, remain free |
| VAESDF/DM/EF/EM.{VV,VS}, VAESZ.VS, VAESKF1/2.VI; VSHA2MS.VV, VSHA2CH/CL.VV at SEW32/64; VGHSH.VV, VGMUL.VV | `crypto*`, including real AES, SHA-2 and GHASH groups |

Vector SM3/SM4 are not implemented. Storage, divide/remainder, saturating and
averaging operations, clip, compress, mask scans/population-count-to-scalar,
min/max, reductions, rounded shifts and vector configuration are excluded by
Zvkt. FP slide-one is explicitly included despite the general FP exclusion.

## Results and limits

On 2026-12-02, all 23 unbounded proof tasks and all 23 cover tasks passed
through the registered formal runner in the pinned image. No operand-dependent
completion or handshake was found for the covered instructions. No production
RTL was changed.

Elapsed wall seconds below include elaboration. They use the larger of the
registered runner's wall measurement and SymbiYosys's elapsed report, rounded
up; repeated tasks use the larger measurement.
Both the SBY timeout and the runner allowance exceed 2.2 times the measured
runtime for every task. The scalar proofs use PDR; the other proofs use
k-induction. An induction depth is not a bound on the proved execution trace.
Covers are separate bounded reachability checks.

| Target / task prefix | Prove (s) | Cover (s) | Prove / cover allowance (s) |
| --- | ---: | ---: | ---: |
| `zkt_scalar` `alu` | 6 | 12 | 120 / 120 |
| `zkt_scalar` `alu_hint` | 7 | 10 | 120 / 120 |
| `zkt_scalar` `mul` | 25 | 28 | 180 / 120 |
| `zkt_scalar` `mul_direct` | 4 | 6 | 120 / 120 |
| `zkt_scalar` `mul_full` | 33 | 18 | 120 / 120 |
| `zkt_scalar` `mul_direct_full` | 4 | 6 | 120 / 120 |
| `zkt_products` | 2 | 3 | 60 / 60 |
| `zvkt_lane` `lane` | 3 | 4 | 60 / 60 |
| `zvkt_exec` `int128` | 6 | 324 | 180 / 1200 |
| `zvkt_exec` `int256` | 10 | 362 | 180 / 1200 |
| `zvkt_exec` `int512` | 14 | 509 | 180 / 1800 |
| `zvkt_exec` `crypto128` | 9 | 56 | 180 / 600 |
| `zvkt_exec` `crypto256` | 10 | 48 | 180 / 600 |
| `zvkt_exec` `crypto512` | 18 | 57 | 180 / 600 |
| `zvkt_exec` `slide128` | 26 | 114 | 180 / 600 |
| `zvkt_exec` `slide256` | 24 | 102 | 180 / 600 |
| `zvkt_exec` `slide512` | 26 | 119 | 180 / 600 |
| `zvkt_group` `group128` | 38 | 127 | 600 / 600 |
| `zvkt_group` `group256` | 48 | 127 | 600 / 600 |
| `zvkt_group` `group512` | 53 | 207 | 600 / 600 |
| `zvkt_vtox` `move128` | 8 | 7 | 120 / 120 |
| `zvkt_vtox` `move256` | 7 | 11 | 120 / 120 |
| `zvkt_vtox` `move512` | 7 | 21 | 120 / 120 |

The `int512_cover` remeasurement took 509 seconds through the registered
runner and 481 seconds in a repeat in the same pinned image. The table keeps
509 seconds; the 1,800-second allowance provides 3.54 times that measurement.
The smallest allowance-to-measurement ratio across all tasks is about 2.90 times
(`group512_cover`, 207 seconds against 600 seconds).

The `Operand independence` CI shard selects exactly 46 cases. The sum of
all task allowances is 258 minutes; adding ten minutes for setup gives
268 minutes (74.4%) of the 360-minute job limit, below its 80% cap. Fast tests
enforce that selection, matching SBY/runner limits, and the per-task
2.2-times margin.

The scalar covers require an unflushed, granted completion associated with
differing operands; ALU witnesses use ADD so both differing source registers
are consumed, with a valid write hint and result on that same operation. A
separate cover stalls a buffered differing result and drains it with a later
grant. Group covers allow only legal, supported, nonempty Zvkt group
instructions in the witness history and observe actual VRF write strobes. They separately reach ordinary writes, compare-mask writes,
active overlap, RAW stalls and subsequent writes, multiple register groups,
and four accepted instructions completing. Differing active vs2 data are
tracked from E0 to writeback and require a nonzero byte enable, so an unused scalar input
cannot satisfy the witness. Crypto witnesses likewise compare captured vs2
operands at actual writeback.

Crypto covers distinguish all AES round subencodings in both .VV and .VS,
VAESZ.VS, VGMUL.VV, and each SHA-2 opcode at both SEW32 and SEW64. The VLEN128
SHA-512 covers require an actual write through `split_group`. Off-head covers
complete VMV.X.S with differing captured results at each SEW, including hazard,
port-ownership and CDB-grant stalls before completion.

These proofs cover execution-unit completion and the stated local scheduling
interfaces under equal public control streams. They do not establish a
whole-core retirement/dependent-use noninterference theorem across the ROB,
reservation stations, interrupts or unrelated memory traffic. Vector integration
also remains open: VIQ admission, head-service draining for crypto and FP
slide-one, VMU serialization, and the off-head path's upstream hazards and CDB
arbitration can interact with variable-latency peers. That integration
part of route T10 remains open. They also do not prove functional instruction
results, analog leakage or whole-program constant-time behavior.

Run the targets through the pinned image:

```bash
./scripts/frost.py formal --target zkt_scalar
./scripts/frost.py formal --target zkt_products
./scripts/frost.py formal --target zvkt_lane
./scripts/frost.py formal --target zvkt_exec
./scripts/frost.py formal --target zvkt_group
./scripts/frost.py formal --target zvkt_vtox
```
