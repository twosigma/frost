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
(`VARITH_F`) captures its scalar through FP_RS and completes on CDB slot 4.
Of the `RS_NONE` arithmetic and scalar-result classes, crypto element
groups (`VARITH_C`) retain head service, and integer or FP scalar results
(`VTOX`, `VTOF`) retain off-head operand read and CDB completion.
The ROB takes that exception only after completion; clearing those paths
would leave the entry unfinished. The recorded exception prevents
architectural retirement, `vstart` updates and insertion into the VIQ.

A shielded device access is scalar, so its head consumer flag is clear and
queue pressure does not stop its retirement. When its registered commit
keeps the shield up for one more cycle, the next ROB head's own consumer
flag still determines whether queue space is required. The core passes the
vector unit's qualified hold directly to the ordinary ROB commit gate.

Only `VARITH`, `VARITH_X`, `VARITH_F` and `VARITH_C` enter this queue.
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
[tomasulo_wrapper.sv:2814](../hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv#L2814)
through [reorder_buffer.sv:2497](../hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/reorder_buffer.sv#L2497)
to the [serializer](../hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/rob_serializer.sv#L109-L111).
When the backend is idle, a safe head in bare mode can keep preparing
a memory address across a branch redirect at a younger ROB tag. A full
flush, a change to the vector configuration or a change of head cancels
unpublished preparation. Translated preparation restarts on any partial
flush. The range, retirement and memory ordering checks are unchanged.

The VMU captures the translated page numbers from the command payload in
[vec_vmu.sv:725–728](../hw/rtl/cpu_and_mem/cpu/vector/vec_vmu.sv#L725-L728).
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

The production writers are listed below. Line references identify the
update or its source, including retirement-time writers that do not need
to drain the engine.

<!-- writer-table -->
| State | Writer and ordering | RTL locations |
| --- | --- | --- |
| `vxsat`, alias `vcsr[0]` | Saturating add/subtract, fractional multiply and narrowing clip produce an active-element pulse that sets the sticky bit. Software writes `vxsat` through either CSR. | [vec_fixed_lane.sv:175](../hw/rtl/cpu_and_mem/cpu/vector/vec_fixed_lane.sv#L175), [vec_int_exec.sv:676](../hw/rtl/cpu_and_mem/cpu/vector/vec_int_exec.sv#L676), [812](../hw/rtl/cpu_and_mem/cpu/vector/vec_int_exec.sv#L812), [828](../hw/rtl/cpu_and_mem/cpu/vector/vec_int_exec.sv#L828), [vec_engine.sv:187](../hw/rtl/cpu_and_mem/cpu/vector/vec_engine.sv#L187), [vec_unit.sv:1151](../hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv#L1151), [csr_file.sv:1894](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1894), [1916–1923](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1916-L1923) |
| `fflags`, alias `fcsr[4:0]` | Active FP element flags accumulate and pulse at instruction completion. The CSR file ORs them with existing and scalar flags. Software writes `fflags` through either CSR. | [vec_fp_contexts.sv:173–177](../hw/rtl/cpu_and_mem/cpu/vector/vec_fp_contexts.sv#L173-L177), [vec_fp_exec.sv:491–492](../hw/rtl/cpu_and_mem/cpu/vector/vec_fp_exec.sv#L491-L492), [vec_unit.sv:1153–1154](../hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv#L1153-L1154), [csr_file.sv:1555–1559](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1555-L1559), [1567–1589](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1567-L1589) |
| FS in `mstatus`/`sstatus` | FP flag commits, FP destination writes, and FP CSR writes dirty FS. Scalar FP destination retirement, including VTOF, is ordered before a following CSR. | [csr_file.sv:1717–1726](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1717-L1726) |
| VS in `mstatus`/`sstatus` | Saturation, configuration, arithmetic/load retirement, clearing a nonzero `vstart` on scalar-result/store retirement, head-executed load writes and trap-entry `vstart` writes dirty VS. Vector CSR writes also dirty VS. Software can write the VS field in either status CSR. | [csr_file.sv:1939–1949](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1939-L1949), [vec_unit.sv:1693–1694](../hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv#L1693-L1694), [vec_head_mmu.sv:2347–2349](../hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv#L2347-L2349) |
| SD in `mstatus`/`sstatus` | Derived from FS Dirty or VS Dirty. | [csr_file.sv:639–652](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L639-L652) |
| `vstart` | Configuration, arithmetic/load, scalar-result and store retirement clear it. A vector memory fault, partial interrupt or debug halt writes the restart element on the edge after entry. Software can write `vstart` directly. | [csr_file.sv:1877–1884](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1877-L1884), [1895–1910](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1895-L1910), [vec_head_mmu.sv:2335–2345](../hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv#L2335-L2345) |
| `vl` | Configuration retirement writes `vl`. Fault-only-first load retirement can trim it. Both precede the next CSR window. | [csr_file.sv:1895–1902](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1895-L1902), [1911–1913](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1911-L1913), [vec_head_mmu.sv:2350–2351](../hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv#L2350-L2351) |
| `vtype` | Configuration retirement writes `vill` and the low `vtype` bits. | [csr_file.sv:1895–1902](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1895-L1902) |
| `vxrm`, `frm` | Software writes these fields, and older VIQ entries keep snapshots. Independent `frm` accesses retain simultaneous flag accumulation. | [csr_file.sv:1916–1923](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1916-L1923), [1570–1579](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1570-L1579) |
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
results. In each phase its monitor counts seven dependent divides entering
the queue, issuing and completing. FIFO retirement and the first handler
and handler CSR retirements must see six queued divides and a busy engine.
Six waiting entries reach the pressure threshold because the commit pipeline
reserves two slots. The monitor reports cycles from interrupt arming to
trap, first handler retirement and first handler CSR retirement, and
requires both retirements within 256 cycles.
`EXTRA_CFLAGS=-DVDS_LONG_DIVIDES=7` selects seven long divides; the default
uses one long divide and six short ones. The branch at each resume label
keeps the before/after measurement at the same instruction even when
scalar retirement proceeds during vector execution.
