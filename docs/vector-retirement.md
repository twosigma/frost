# Vector retirement and CSR ordering

Vector arithmetic retires in order into the eight-entry vector issue queue
(VIQ). Scalar instructions continue retiring while that queue is full.
The queue's registered pressure calculation reserves room for both the
registered commit bus and the commit staging register. Its hold applies
only when the current ROB head enters the VIQ. A separate allocation-time
consumer flag supplies this decision before raw retirement; the existing
`is_varith_q` table becomes valid for the later registered commit bus.
The ROB's `is_varith` allocation flag is broader: it also excludes vector
memory and scalar-result operations from two-wide commit, so it is not a
VIQ-consumer classification.

An allocation fault clears the queue-consumer flag (`head_uses_viq_q`) and
keeps the completion path active. FP scalar-operand arithmetic
(`VARITH_F`) captures its scalar through FP_RS and completes on CDB slot 6 through the
fast scalar FP path.
Of the `RS_NONE` arithmetic and scalar-result classes, crypto element
groups (`VARITH_C`) and matrix products (`VARITH_M`) retain head service.
Integer or FP scalar results
(`VTOX`, `VTOF`) retain off-head operand read and CDB completion.
The ROB takes that exception only after completion; clearing those paths
would leave the entry unfinished. The recorded exception prevents
architectural retirement, `vstart` updates and insertion into the VIQ.

A shielded device access is scalar, so its head consumer flag is clear and
queue pressure does not stop its retirement. When its registered commit
keeps the shield up for one more cycle, the next ROB head's own consumer
flag still determines whether queue space is required. The core passes the
vector unit's qualified hold directly to the ordinary ROB commit gate.

`VARITH`, `VARITH_X`, `VARITH_F`, `VARITH_C` and enabled `VARITH_M`
instructions enter this queue. A matrix product captures both alternate
formats at the head. It waits for exclusive access to the arithmetic
ports and reserves both input groups and the entire accumulator tile.
Vector configuration updates architectural state on registered retirement.
Each queued instruction captures `vl`, `vtype`, `vstart`, `vxrm` and `frm`
before a younger CSR or configuration instruction can change them.
[Integer streams](../hw/rtl/cpu_and_mem/cpu/vector/README.md#integer-multiply-and-reduction)
can admit a younger retired multiply or reduction while earlier results
are in flight. A MAC retains its complete reservation until replacement
or completion. Other streams release sources at the final VRF read.
Every destination remains reserved through its last write.
Vector-to-scalar operations complete through CDB after their register and
configuration hazards clear. A granted scalar result can admit the next
pending scalar-result tag on the same edge. The unit prepares local result
priority and next-tag eligibility in parallel with CDB arbitration. Only
replacement of a pending output needs the grant. The new tag's operand check
and synchronous VRF read still precede completion. CDB backpressure retains
the current tag and value. A partial flush pauses completion and admission.
Vector memory uses the VMT and head MMU. Once a span has retired, a younger
VIQ group may issue beside it when the registered mask check finds no shared
load destination or overwritten store source. A second queued descriptor or
an active head reservation keeps the group waiting. The head MMU's backend-idle and committed-store checks remain;
scalar load/store hazards still use VMT ranges, and fences, SC and the
misaligned engine still wait for retired vector memory. The queue hold is
not a memory-ordering barrier. Traps flush speculative work while retired
VIQ entries survive. No instruction bypasses an older unretired ROB entry.

Translation-changing CSRs wait for the scalar store drain and the registered
vector-memory quiet signal. The combined signal goes from
[`tomasulo_wrapper.sv`](../hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv)
(`i_vmem_quiet` combined with `sq_committed_empty` / `sq_committed_empty_rob`)
through [`reorder_buffer.sv`](../hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/reorder_buffer.sv)
(`i_sq_committed_empty`) to the
[serializer](../hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/rob_serializer.sv)
(`translation_csr_commit_event` in `SERIAL_CSR_TRANSLATION_DRAIN`).
When the backend is idle, a safe head in bare mode can keep preparing
a memory address across a branch redirect at a younger ROB tag. A full
flush, a change to the vector configuration or a change of head cancels
unpublished preparation. Translated preparation restarts on any partial
flush. The range, retirement and memory ordering checks are unchanged.

The VMU receives the translated page numbers from the head MMU
([`vec_head_mmu.sv`](../hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv)
`o_desc_ppn0`/`o_desc_ppn1` into
[`vec_vmu.sv`](../hw/rtl/cpu_and_mem/cpu/vector/vec_vmu.sv)).
Element-by-element translation finishes before the instruction retires.

## CSR writer audit

There are two effects that retired vector arithmetic can still produce:
saturation (`vxsat`, and VS Dirty) and floating-point exceptions (`fflags`,
and FS Dirty). `mstatus` and `sstatus` alias FS/VS, and SD is their derived
dirty summary. The VIQ carries these two effect classes through its commit
staging, occupied entries and active auxiliary executor. The pending bits
remain set through the last write pulse; younger speculative operations do
not hold an older CSR. Reads and writes of `vxsat`/`vcsr` wait for pending
saturation; `fflags`/`fcsr` wait for pending FP effects. They need not wait
for unrelated arithmetic or vector memory.

[Rolling FP snapshots](vector_fp_forward.md) advance only the operand
read position within an instruction. The owner keeps its complete register
masks and captured rounding mode through the last step. Its pending flag
effects remain visible through ordered completion, including when the last
pair has no active elements.

A read of `mstatus` or `sstatus` returns the entire CSR, including FS, VS
and SD, so it waits for either pending effect. The ISA has no masked CSR
read: an AND after `csrr mstatus` does not change what that CSR instruction
must observe. A CSR set/clear with destination x0 and a mask confined to
unrelated fields, such as MIE or SIE, proceeds without that wait. A full
status write or a mask touching FS/VS waits for the corresponding effects.
The CSR file preserves concurrent dirty updates when an unrelated status
field is written.

The production writers are listed below by RTL file and owning symbol,
separating delayed execution pulses from architectural sticky CSR state and
including retirement-time writers that do not need to drain the engine.

<!-- writer-table -->
| State | Writer and ordering | RTL owners (file and symbols) |
| --- | --- | --- |
| `vxsat`, alias `vcsr[0]` | Saturating add/subtract, fractional multiply and narrowing clip produce a delayed active-element pulse (`o_sat` / `o_vxsat_set`) that accumulates into the sticky CSR flop (`vxsat_q`); pending VIQ/executor ownership clears only after the final pulse while architectural retirement may precede execution. Software writes `vxsat` through either CSR. | [`vec_int_exec.sv`](../hw/rtl/cpu_and_mem/cpu/vector/vec_int_exec.sv) (`fx_sat`, `fx_be_q`, `o_sat`), [`vec_engine.sv`](../hw/rtl/cpu_and_mem/cpu/vector/vec_engine.sv) (`o_sat`), [`vec_unit.sv`](../hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv) (`o_vxsat_set`), [`csr_file.sv`](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv) (`i_vec_vxsat_set`, `vxsat_q`) |
| `fflags`, alias `fcsr[4:0]` | Active FP element flags accumulate per context (`flags_q`) and pulse at instruction completion (`o_flags_valid` / `o_fp_flags_valid`, `o_fp_flags`). The BF16 matrix executor reports nonzero flags after its last write. It keeps the FP status reservation through this report. The CSR file ORs either report into sticky `fflags` alongside scalar flags. Software writes `fflags` through either CSR. | [`vec_matrix_exec.sv`](../hw/rtl/cpu_and_mem/cpu/vector/vec_matrix_exec.sv) (`o_flags_valid`), [`vec_fp_contexts.sv`](../hw/rtl/cpu_and_mem/cpu/vector/vec_fp_contexts.sv) (`flags_q`, `o_flags_valid`), [`vec_fp_exec.sv`](../hw/rtl/cpu_and_mem/cpu/vector/vec_fp_exec.sv) (`o_flags_valid`), [`vec_unit.sv`](../hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv) (`o_fp_flags_valid`, `o_fp_flags`), [`csr_file.sv`](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv) (`fflags`, `accumulated_flags`) |
| FS in `mstatus`/`sstatus` | FP flag commits, FP destination writes, and FP CSR writes dirty `mstatus_fs`. Scalar FP destination retirement, including VTOF, is ordered before a following CSR. | [`csr_file.sv`](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv) (`mstatus_fs`, `next_mstatus_fs`) |
| VS in `mstatus`/`sstatus` | Saturation, configuration, arithmetic/load retirement, clearing a nonzero `vstart` on scalar-result/store retirement, head-executed load writes (`o_vmem_vs_dirty`) and trap-entry `vstart` writes dirty `mstatus_vs`. Vector CSR writes also dirty VS. Software can write the VS field in either status CSR. | [`csr_file.sv`](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv) (`mstatus_vs`, `vs_dirty`), [`vec_head_mmu.sv`](../hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv) (`vs_dirty_q`, `o_vmem_vs_dirty`) |
| SD in `mstatus`/`sstatus` | Derived from FS Dirty or VS Dirty. | [`csr_file.sv`](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv) (`fs_dirty`, `vs_dirty`) |
| `vstart` | Configuration, arithmetic/load, scalar-result and store retirement clear `vstart_q`. A vector memory fault, partial interrupt or debug halt writes the restart element on the edge after entry. Software can write `vstart` directly. | [`csr_file.sv`](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv) (`vstart_q`, `o_vec_vstart`), [`vec_head_mmu.sv`](../hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv) (`o_vmem_fault_vstart_valid`, `o_vmem_fault_vstart`) |
| `vl` | Configuration retirement writes `vl_q`. Fault-only-first load retirement can trim it (`o_vl_trim_valid`, `o_vl_trim`). Both precede the next CSR window. | [`csr_file.sv`](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv) (`vl_q`, `o_vec_vl`), [`vec_head_mmu.sv`](../hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv) (`o_vl_trim_valid`, `o_vl_trim`) |
| `vtype` | Configuration retirement writes `vill_q` and `vtype_low_q`. With Zvvm state, `vsetvl` also writes the three format bits. A legal immediate configuration preserves them and `vill` clears them. The CSR derives the lambda code from SEW. | [`csr_file.sv`](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv) (`vill_q`, `vtype_low_q`, `o_vec_vtype`) |
| `vxrm`, `frm` | Software writes `vxrm_q` and `frm`, and older VIQ entries keep snapshots. Independent `frm` accesses retain simultaneous flag accumulation. | [`csr_file.sv`](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv) (`vxrm_q`, `o_vec_vxrm`, `frm`) |
<!-- /writer-table -->

Vector execution updates `vstart` at registered retirement or from saved
restart state. Software can also write `vstart` directly and set VS through
either status CSR. Configuration retirement updates `vl` and `vtype`, and
fault-only-first load retirement can trim `vl`. A vector load dirties VS at
its head write or retirement. `vxrm` and `frm` have only software writers,
and their old values are already captured for older queued instructions.
An `frm` access must still allow simultaneous vector flag accumulation.
`mcause`, `mepc`, `mtval`, trap setup, interrupt enable and scratch CSRs have no vector
completion writer. Cycle, time and performance counters keep their normal
live-counter semantics; `minstret` follows retirement rather than vector
completion.

## Directed checks

`vec_csr_order_test_v128`, `_v256` and `_v512` check results and CSR state
after queued operations at each vector length.
Saturating addition follows a long queued integer divide and must set
`vxsat`/`vcsr`. Vector 1.0f divided by +0.0f must set only DZ in
`fflags`/`fcsr` and dirty FS/VS/SD in both status aliases. Restart-capable
scalar insertion must clear `vstart` at retirement. Immediate configuration
reads check `vl`/`vtype`, and independent rounding-mode and status accesses
must preserve the pending results. The CSR formal model also covers flags
arriving with an `frm` access and saturation with an unrelated status-bit
write, and checks their accumulation without excluding those collisions.

Write-after-write checks clear `vxsat`, `fflags`, VS or FS immediately after
queuing their vector writer. Each then drains through `vmv.x.s` before
checking that the cleared value survives completion. The status clears use
`CSRRC` with destination x0, exercising the mask-dependent wait. Saturating
`vsmul`, `vnclipu` and `vnclip` check both the sticky bit and result. A queued
`vssrl` must use RNU even after a later RDN write; a queued FP addition at a
half-ULP tie must use RNE even after a later RUP write.
An e8, m8 add at VLMAX saturates only on its final element. The program
reads and clears the sticky flag, observes it at ecall entry, and checks
that the flag stays clear when a misprediction discards the add.
A masked FP narrowing conversion raises NX at its last active element.
An immediate `csrrw` returns NX together with the seeded flag and clears
`fflags` for the next read. `vec_fp_test_v*` checks that raising NV again
dirties Clean FS when NV is already sticky. An exact addition with the
same seed preserves Clean FS and NV.

The independent-status check first verifies FS and VS are Clean, queues FP
work, and uses only MIE set/clear instructions until completion. It avoids
`frm` writes in that loop because those writes themselves dirty FS.
Arithmetic retirement already dirties VS, and a software VS clear behind
pending saturation must wait, so a software-only test cannot isolate the
later VS dirty pulse. The CSR formal cover starts VS Clean with `vxsat=0`
and disables every other VS writer: saturation arriving with an unrelated
status write must set both Dirty and `vxsat`. A matching FS cover starts
Clean with zero flags and excludes scalar FP writers. These covers require
the delayed completion alone to cause the transition; the software WAW
checks verify that completion cannot cross a later architectural clear.

`vec_device_shield_test_v*` checks exactly-once FIFO accesses and vector
results. Each phase drains the operand loads, warms the trap entry and sets
the timer in the instruction sequence that queues the divides. Its monitor
counts seven dependent divides entering the queue, issuing and completing.
FIFO retirement, first handler retirement and first handler CSR retirement
must see six queued divides and a busy engine.
Six waiting entries reach the pressure threshold because the commit pipeline
reserves two slots. The monitor reports cycles from interrupt arming to
trap, first handler retirement and first handler CSR retirement, and
requires both retirements within 256 cycles.
`EXTRA_CFLAGS=-DVDS_LONG_DIVIDES=7` selects seven long divides; the default
uses one VLMAX divide and six short ones. The branch immediately after
each FIFO access holds the resume PC until the handler advances it.
