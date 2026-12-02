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
Zkt constrains implemented instructions on its list; it does not require
implementation of every listed extension. Vector AES, SHA-2 and GHASH carry
their own operand-independent latency requirement and are included here.

## Proof boundaries

| Target | Observations and scope |
| --- | --- |
| `zkt_scalar` | Both ALU shift-hint settings and their production adapter parameters, including ALU2's precomputed flush-age input; scalar multiply with direct/buffered output and short/full-width MULW. Compares FU busy, FU completion valid/tag, CDB completion valid/tag and adapter pending. Full/partial flushes, tags, write hints, age hints and grants vary freely but equally. The ALU operation code is unrestricted, also covering Zicond and the other implemented ALU operations. |
| `zkt_products` | Actual 64-bit signed-correction multiplier, 32-bit word multiplier and carry-less multiplier. Compares result-valid and completion preview between copies and against the exact pipeline delay, including resets and consecutive launches. |
| `zvkt_lane` | All 32 integer lane operation selectors and SEW 8/16/32/64. Compares valid and proves the three-cycle pipeline delay with independent operands and merge-mask bits. |
| `zvkt_exec` | Production integer, crypto and floating-point slide-one executors, including their arithmetic children, at VLEN 128/256/512. Compares idle/completion and the register-file write strobe; result values, register addresses and byte masks are outside this latency contract. Uses the registered VRF-read setting used by `vec_engine`. |
| `zvkt_group` | Production group sequencer, dependency masks and integer lanes, at VLEN 128/256/512. Compares idle, group-ready, pending destination register masks, VRF write strobes and unsupported indication, including overlapping group instructions. Registered VRF read responses are cut to independent unconstrained values, overapproximating all stored data. Auxiliary execution units are quiescent; their active contracts are checked separately. |

The scalar copies have independent source registers, immediate payload words
(including the precomputed AUIPC address), and shift-amount hints. Multiply
streams include MUL, MULH, MULHSU, MULHU, MULW, CLMUL, CLMULH and CLMULR, with
arbitrary interleaving. The product proof separately checks the validity of
the actual arithmetic pipelines, rather than relying only on the shim's
completion tracker. Buffered adapters admit arbitrary shared grants; direct
multiply uses its production always-accepted contract.

Vector instruction words, SEW, LMUL, VL, VSTART, rounding mode and launch/reset
controls are equal. The executor proofs leave all operand read-data bits free,
including inactive elements and old destination values, except for these
explicit architectural control exemptions:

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

On 2026-12-02, all 20 unbounded proof tasks and all 20 cover tasks passed
through `tests/test_run_formal.py` in the pinned image. No operand-dependent
completion or handshake was found for the covered instructions. No RTL was
changed.

Elapsed wall seconds below are reported by SymbiYosys, including elaboration.
Both the SBY timeout and the runner allowance exceed 2.2 times the measured
runtime for every task. The scalar proofs use PDR; the other proofs use
k-induction. An induction depth is not a bound on the proved execution trace.
Covers are separate bounded reachability checks.

| Target / task prefix | Prove (s) | Cover (s) | Prove / cover allowance (s) |
| --- | ---: | ---: | ---: |
| `zkt_scalar` `alu` | 9 | 7 | 120 / 120 |
| `zkt_scalar` `alu_hint` | 6 | 7 | 120 / 120 |
| `zkt_scalar` `mul` | 58 | 16 | 180 / 120 |
| `zkt_scalar` `mul_direct` | 3 | 7 | 120 / 120 |
| `zkt_scalar` `mul_full` | 23 | 13 | 120 / 120 |
| `zkt_scalar` `mul_direct_full` | 2 | 4 | 120 / 120 |
| `zkt_products` | 1 | 2 | 60 / 60 |
| `zvkt_lane` `lane` | 2 | 3 | 60 / 60 |
| `zvkt_exec` `int128` | 7 | 298 | 180 / 1200 |
| `zvkt_exec` `int256` | 7 | 304 | 180 / 1200 |
| `zvkt_exec` `int512` | 10 | 500 | 180 / 1200 |
| `zvkt_exec` `crypto128` | 8 | 23 | 180 / 600 |
| `zvkt_exec` `crypto256` | 10 | 32 | 180 / 600 |
| `zvkt_exec` `crypto512` | 14 | 35 | 180 / 600 |
| `zvkt_exec` `slide128` | 26 | 118 | 180 / 600 |
| `zvkt_exec` `slide256` | 28 | 111 | 180 / 600 |
| `zvkt_exec` `slide512` | 25 | 115 | 180 / 600 |
| `zvkt_group` `group128` | 33 | 66 | 600 / 300 |
| `zvkt_group` `group256` | 41 | 80 | 600 / 300 |
| `zvkt_group` `group512` | 58 | 87 | 600 / 300 |

The `Operand independence` CI shard selects exactly 40 cases. The sum of
all task allowances is 221 minutes; adding ten minutes for setup gives
231 minutes, below 80% of the 300-minute job limit. Fast tests enforce
that selection, matching SBY/runner limits, and the per-task 2.2-times margin.

These proofs cover execution-unit completion and the stated local scheduling
interfaces under equal public control streams. They do not establish a
whole-core retirement/dependent-use noninterference theorem across the ROB,
reservation stations, interrupts or unrelated memory traffic. That integration
part of route T10 remains open. They also do not prove functional instruction
results, analog leakage or whole-program constant-time behavior.

Run the targets through the pinned image:

```bash
./scripts/frost.py formal --target zkt_scalar
./scripts/frost.py formal --target zkt_products
./scripts/frost.py formal --target zvkt_lane
./scripts/frost.py formal --target zvkt_exec
./scripts/frost.py formal --target zvkt_group
```
