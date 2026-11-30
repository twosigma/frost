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

Only `VARITH`, `VARITH_X`, `VARITH_F` and `VARITH_C` enter this queue.
Vector configuration updates architectural state on registered retirement.
Each queued instruction captures `vl`, `vtype`, `vstart`, `vxrm` and `frm`
before a younger CSR or configuration instruction can change them.
Vector-to-scalar operations complete through CDB after their register and
configuration hazards clear. Vector memory uses the VMT and head MMU,
not the VIQ. The head MMU's backend-idle and committed-store checks remain;
scalar load/store hazards still use VMT ranges, and fences, SC and the
misaligned engine still wait for retired vector memory. The queue hold is
not a memory-ordering barrier. Traps flush speculative work while retired
VIQ entries survive. No instruction bypasses an older unretired ROB entry.

Translation-changing CSRs retain the serializer's separate retired-memory
drain: [rob_serializer.sv:100](../hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/rob_serializer.sv#L100)
receives the scalar store drain combined with VMT quiet at
[tomasulo_wrapper.sv:2656](../hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv#L2656).
Retired VMU commands already carry the physical page numbers, latched at
[vec_vmu.sv:376](../hw/rtl/cpu_and_mem/cpu/vector/vec_vmu.sv#L376);
element-by-element translation finishes before that instruction retires.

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
| `vxsat`, alias `vcsr[0]` | Saturating add/subtract, fractional multiply and narrowing clip produce an active-element pulse. The CSR file sets the sticky bit. | [vec_fixed_lane.sv:157](../hw/rtl/cpu_and_mem/cpu/vector/vec_fixed_lane.sv#L157), [vec_int_exec.sv:666](../hw/rtl/cpu_and_mem/cpu/vector/vec_int_exec.sv#L666), [vec_engine.sv:143](../hw/rtl/cpu_and_mem/cpu/vector/vec_engine.sv#L143), [vec_unit.sv:769](../hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv#L769), [csr_file.sv:1795](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1795) |
| `fflags`, alias `fcsr[4:0]` | Active FP element flags accumulate and pulse at instruction completion. The CSR file ORs them with existing and scalar flags. | [vec_fp_exec.sv:327](../hw/rtl/cpu_and_mem/cpu/vector/vec_fp_exec.sv#L327), [vec_fp_exec.sv:237](../hw/rtl/cpu_and_mem/cpu/vector/vec_fp_exec.sv#L237), [vec_engine.sv:171](../hw/rtl/cpu_and_mem/cpu/vector/vec_engine.sv#L171), [vec_unit.sv:771](../hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv#L771), [csr_file.sv:1458](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1458), [csr_file.sv:1475](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1475) |
| FS in `mstatus`/`sstatus` | Vector FP flags dirty FS. Scalar FP destination retirement, including VTOF, also dirties FS; it is ordered before a following CSR. | [csr_file.sv:1625](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1625), [csr_file.sv:1661](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1661) |
| VS in `mstatus`/`sstatus` | Saturation dirties VS after retirement. Configuration, arithmetic/load retirement, clearing vstart on scalar-result/store retirement, head-executed load writes and trap-entry vstart writes also dirty VS. | [csr_file.sv:1846](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1846), [vec_unit.sv:535](../hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv#L535), [vec_unit.sv:530](../hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv#L530), [vec_head_mmu.sv:1809](../hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv#L1809) |
| SD in `mstatus`/`sstatus` | Derived from FS Dirty or VS Dirty; no independent storage. | [csr_file.sv:599](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L599), [csr_file.sv:612](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L612) |
| `vstart` | Configuration, arithmetic/load, scalar-result and store retirement clear it. A vector memory fault, partial interrupt or debug halt writes the restart element on the edge after entry. No arithmetic completion writer exists. | [csr_file.sv:1804](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1804), [csr_file.sv:1805](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1805), [csr_file.sv:1808](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1808), [csr_file.sv:1781](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1781), [vec_head_mmu.sv:1801](../hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv#L1801) |
| `vl` | Configuration retirement writes VL; fault-only-first load retirement can trim it. Both precede the next CSR window. | [csr_file.sv:1801](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1801), [csr_file.sv:1814](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1814), [vec_head_mmu.sv:1810](../hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv#L1810) |
| `vtype` | Configuration retirement writes vill and the low vtype bits. | [csr_file.sv:1799](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1799), [csr_file.sv:1800](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1800) |
| `vxrm`, `frm` | Software writes only; older VIQ entries keep snapshots. Independent frm accesses retain simultaneous flag accumulation. | [csr_file.sv:1820](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1820), [csr_file.sv:1823](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1823), [csr_file.sv:1473](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1473), [csr_file.sv:1479](../hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv#L1479) |
<!-- /writer-table -->

`vstart`, `vl` and `vtype` change at registered retirement or trap entry,
before the following CSR's execution window. A vector load dirties VS at
its head write or retirement; its later memory transfer does not add a CSR
writer. `vxrm` and `frm` have only software writers, and their old values
are already captured for older queued instructions. An `frm` access must
still allow simultaneous vector flag accumulation. `mcause`, `mepc`,
`mtval`, trap setup, interrupt enable and scratch CSRs have no vector
completion writer. Cycle, time and performance counters keep their normal
live-counter semantics; `minstret` follows retirement rather than vector
completion.

## Directed checks

`vec_csr_order_test_v128`, `_v256` and `_v512` each check 14 expected values.
Saturating addition follows a long queued integer divide and must set
`vxsat`/`vcsr`. Vector 1.0f divided by +0.0f must set only DZ in
`fflags`/`fcsr` and dirty FS/VS/SD in both status aliases. Restart-capable
scalar insertion must clear `vstart` at retirement. Immediate configuration
reads check `vl`/`vtype`, and independent rounding-mode and status accesses
must preserve the pending results. The CSR formal model also covers flags
arriving with an `frm` access and saturation with an unrelated status-bit
write, and checks their accumulation without excluding those collisions.

`vec_device_shield_test_v*` checks exactly-once FIFO accesses and vector
results, with two interrupts while the queue is full. Its monitor reports
cycles from interrupt arming to trap, first handler retirement and first
handler CSR retirement, and requires both retirements within 256 cycles.
`EXTRA_CFLAGS=-DVDS_LONG_DIVIDES=7` selects seven long divides; the default
uses one long divide and six short ones. The branch at each resume label
keeps the before/after measurement at the same instruction even when
scalar retirement proceeds during vector execution.
