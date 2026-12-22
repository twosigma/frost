/*
 *    Copyright 2026 Two Sigma Open Source, LLC
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

/*
  CSR storage for Zicsr, Zicntr, Zihpm, Sscofpmf, Sstc, Smaia, Ssaia, M/S/U privilege,
  Smstateen/Ssstateen, Debug Mode, FP state, and FROST profiling. cpu_ooo serializes CSR instructions on the registered
  commit bus (see "CSR writes" in the CPU README). The ROB checks access
  legality at allocation; this module exports the required state.

  sstatus, sie, and sip are views of M-mode storage. sie/sip expose only
  delegated supervisor bits at every privilege; sip permits writes to
  delegated SSIP and LCOFIP. medeleg/mideleg use the package WARL masks:
  M-mode ECALL and the machine software, timer and external interrupt classes
  cannot delegate. menvcfg implements FIOM, CBIE, CBCFE, CBZE, PBMTE and STCE;
  senvcfg, required for S/U support, implements FIOM, CBIE, CBCFE, CBZE and PMM.
  PMM selects U-mode pointer masking, WARL {00, 10, 11} (o_mmu_pm_mode).
  FIOM is stored only (see riscv_pkg::EnvcfgFiomBit); CBZE gates cbo.zero
  below M, and CBCFE and CBIE gate cbo.clean/cbo.flush and cbo.inval. CBIE is
  WARL {00, 01, 11}: a write of the reserved 10 stores 00. With
  CBO_INVAL_AS_FLUSH, 11 also stores 01 and cbo.inval executes as cbo.flush at
  every privilege. PBMTE goes to the page-table walker (o_menvcfg_pbmte),
  which accepts Svpbmt PTE encodings only while it is set.

  mstateen0 implements SE0 (63), ENVCFG (62), CSRIND (60), AIA (59) and
  IMSIC (58), and with RVY TIDC (3). mstateen1..3 implement their SE bits
  (63). All reset to zero; other bits and every sstateen0..3 bit are
  read-only zero, except sstateen0.TIDC with RVY. Each SE bit gates
  its matching S CSR; ENVCFG gates senvcfg. CSRIND gates siselect/sireg;
  sireg also needs AIA for 0x30..0x3F or IMSIC for 0x70..0xFF. AIA gates
  stopi and IMSIC gates stopei. TIDC gates stidc and utidc, which in U-mode
  also need sstateen0.TIDC. Gates apply only below M. FS/VS control
  F/V state. The CPU README lists absent state and the CSR addresses.

  mstatus.MPRV makes data accesses use MPP. MPP and dcsr.prv fold reserved
  2'b10 to U. FS resets to Initial and becomes Dirty on FP state writes;
  SD is set while FS or VS is Dirty. Read-only misa reports RV64 IMAFDC+B+S+U,
  plus X for the custom profiling counters and V when advertised.

  VECTOR=1 adds the vector state: mstatus.VS and its sstatus view, vstart,
  vxsat, vxrm, vcsr, and the read-only vl, vtype and vlenb. VS resets to Off,
  and vector CSR accesses and instructions are illegal while it is Off.
  Writes to vstart, vxsat, vxrm and vcsr set VS to
  Dirty. vl resets to 0 and vtype to vill. With VECTOR=0 the vector CSRs do
  not exist and VS reads zero. VECTOR && VECTOR_ADVERTISE sets misa.V.
  VECTOR_ADVERTISE requires VECTOR=1. Zfbfmin, Zvfbfmin and Zvfbfwma
  use the existing FS/VS, frm, fflags and vstart state. They have no
  dedicated misa bits. Qualified builds list them in the device tree.

  Debug CSRs follow RISC-V Debug Spec 0.13.2 and require Debug Mode.
  dcsr implements ebreakm/ebreaks/ebreaku, step, and prv as writable fields;
  cause records entry, xdebugver=4, and mprven=1. stepie, stopcount,
  stoptime, and nmip read zero. dpc is 2-byte aligned. Custom ddata (0x7B4)
  forwards the debug module's {data1, data0}, with hartinfo dataaccess=0.

  cycle/time/instret are read-only Zicntr counters. mcycle/minstret are
  writable aliases; writes replace the coincident increment. The instret
  input also counts xRET, WFI taken over by a trap, FENCE.I, and SFENCE.VMA,
  whose retirements bypass the registered commit bus. See the counter
  logic for the staging and CSR-serialization timing.

  mcountinhibit implements CY, IR and HPM3..10 and resets to zero.
  mhpmcounter3..10 have writable 64-bit machine storage and read-only user
  aliases. Each mhpmeventN selects its counter's fixed event when its event
  field (bits 55:0) equals N. Unsupported values select zero, which disables
  counting. Counter enables gate S/U reads independently of event counting.
  Selected, uninhibited event inputs are sampled and added on the following
  cycle. Counter writes replace the count and discard the pending increment.
  Machine counters and selectors 11..31 read zero and ignore writes; their
  user aliases read zero in M-mode and trap below M-mode. RV32 high-half
  counter addresses are illegal at every privilege. mcounteren/scounteren
  implement CY/TM/IR/HPM3..10 and reset to 0x7ff.

  Three counters also accept a translation event, selected by a value above
  the counter numbers so that "event N selects counter N" stays unambiguous
  for the DT's raw-event map: mhpmevent8=16 counts page-walker busy cycles,
  mhpmevent7=17 counts SFENCE.VMA and SINVAL.VMA TLB invalidates, and
  mhpmevent4=18 counts
  CSR-requested translation-state flushes (a satp access, or an MPRV/MPP
  change), including those that preserve ASID-tagged TLB entries.
  Three more count cache refills: mhpmevent3=19 counts L1I refills (one per
  line the L1I requests from the L2, for fetch misses including the fetch
  provider's next-line prefetches), mhpmevent6=20 counts the home's demand
  line reads from memory (L2 misses that read DRAM: CPU and DMA requests,
  without prefetches) and mhpmevent5=21 counts the home's prefetch line
  reads from memory.

  VECTOR enables selectors 0x020..0x02f on every counter, independently
  of PERF_COUNTERS. See docs/vector-pmu.md for event and sampling semantics.

  With PERF_COUNTERS, every mhpmevent3..10 also accepts a profiling event:
  an event field of riscv_pkg::MhpmeventPerfBase (0x100) + i selects
  profiling counter i's per-cycle event (cpu_ooo/perf/README.md, "Profiling
  events on the HPM counters"), for the indices in
  riscv_pkg::PerfHpmEventSelectable. o_hpm_perf_event_select gives the
  aggregator each counter's index, and i_hpm_perf_event returns the selected
  pulse, registered there. The pulse must still match the selected
  profiling event at sampling. Without PERF_COUNTERS these codes, like other
  unsupported values, read zero and count nothing. A profiling event takes
  the hart's privilege when csr_file samples it.

  Sscofpmf: mhpmevent3..10 implement OF (63), MINH (62), SINH (61) and
  UINH (60); VSINH, VUINH and the WPRI bits 57:56 read zero (no H
  extension). An xINH bit stops counting while the event's privilege is x.
  Retirement events (3 branches, 4 mispredictions, 10 instructions) take the
  privilege the instruction retired in; the others (5 L1 ITLB misses, 6 DMMU
  walk requests, 7 L1D misses, 8 SQ-full cycles, 9 cycles, and the refill events
  19, 20 and 21) take the hart's privilege when csr_file samples the event.
  A refill passes through the cache's observer and cpu_ooo's register before
  this sample, so a privilege transition can attribute it to the later mode.
  The registered CSR-requested translation event uses its committing
  instruction's saved privilege. Debug Mode counts as M. A carry out of bit
  63 sets OF on the wrapping edge; when OF was clear it also raises a count
  overflow request, which sets mip.LCOFIP (bit 13) one cycle later. CSR
  writes never cause overflow. LCOFIP is read-write in mip, and in sip when
  mideleg.LCOFI is set; a hardware set wins over a coincident software
  clear. scountovf (0xDA0) shadows the OF bits; below M it masks them with
  mcounteren. LCOFI has the lowest default priority in mtopi and stopi.
  mvien bit 13 is read-only zero, so mvip bit 13 reads zero.

  Profiling CSR layout (see "CSR interface" in cpu_ooo/perf/README.md):
    mperfsel (0x7C0): counter index.
    mperfctl (0x7C1): bit 0 captures a snapshot; bit 1 selects the preceding
      cache snapshot for readback. Reads zero.
    mperfdata/mperfdatah (0xFC0/0xFC1): low/high 32-bit counter halves.
    mperfcount (0xFC2): counter count.
  PERF_COUNTERS=0 makes all profiling CSRs read zero and ignore writable
  accesses. Writes to read-only profiling CSRs still trap.
*/
// Keep local CSR decoding separate from commit and serializer logic, for timing.
(* keep_hierarchy = "yes" *)
module csr_file #(
    parameter int unsigned XLEN = riscv_pkg::XLEN,
    // Requires CSR commits to exclude trap and xRET takes, as cpu_ooo does.
    // This removes redundant trap priority from write paths. The default
    // retains trap-over-write priority.
    parameter bit COMMIT_EXCLUDES_CONTROL_TAKE = 1'b0,
    // Zicbom: execute cbo.inval as cbo.flush at every privilege, so it never
    // discards dirty data (the CHERI recommendation). CBIE then stores 01
    // for a write of 11.
    parameter bit CBO_INVAL_AS_FLUSH = 1'b0,
    // 1: i_perf_counter_csr_half already holds the counter half that the
    // current i_csr_address reads (cpu_ooo's aggregator selects it on the
    // edge that registers the address), and mperfdata/mperfdatah return it.
    parameter bit UsePerfCsrHalf = 1'b0,
    // 0 removes profiling state: mperf* reads return zero, writes have no
    // effect, and o_perf_* stays constant. cpu_ooo passes its build option.
    parameter int unsigned PERF_COUNTERS = 1,
    // 1 adds the vector state (mstatus.VS and the vector CSRs).
    parameter bit VECTOR = 1'b0,
    // Vector register width in bits: 128, 256 or 512. Sets vlenb and the
    // vstart width.
    parameter int unsigned VLEN = 256,
    // 1 sets misa.V when VECTOR=1. Software enables the vector state
    // through mstatus.VS.
    parameter bit VECTOR_ADVERTISE = 1'b0
) (
    input logic i_clk,
    input logic i_rst,

    // CSR access interface, driven from the ROB commit port in cpu_ooo.
    input  logic            i_csr_read_enable,    // A CSR access is committing
    input  logic [    11:0] i_csr_address,        // CSR address
    input  logic [     2:0] i_csr_op,             // funct3; [1:0] = 0 marks a pure read
    input  logic [XLEN-1:0] i_csr_write_data,     // rs1 value or zero-extended immediate
    // RVY: the whole rs1 value, for a CSRRW of a capability CSR, which
    // writes the metadata and the capability tag as well. Its address is
    // i_csr_write_data.
    input  logic [riscv_pkg::ValW-1:0] i_csr_write_yval = '0,
    // RVY: the CSR instruction at the ROB head, every cycle (address, op and
    // whole value). The capability CSRs decide their write from it two
    // cycles before commit (rvy_csr_caps).
    input  logic [    11:0] i_rvy_head_csr_address = '0,
    input  logic [     2:0] i_rvy_head_csr_op = '0,
    input  logic [riscv_pkg::ValW-1:0] i_rvy_head_csr_yval = '0,
    input  logic            i_csr_write_enable,   // Commit the write (not stalled/flushed)
    // CSR read value (registered, 1-cycle latency). With RVY a capability
    // CSR reads as a capability; every other CSR reads with zero metadata
    // and no capability tag.
    output logic [riscv_pkg::ValW-1:0] o_csr_read_data,
    output logic [XLEN-1:0] o_csr_read_data_comb, // CSR read value (combinational, same cycle)

    // Number of instructions retired this cycle: 0, 1, or 2.
    input logic [1:0] i_instruction_retired_count,
    input logic [1:0] i_branch_retired_count = '0,
    input logic [1:0] i_branch_mispredict_count = '0,
    // L1 TLB misses: a walk request accepted by the second-level TLB, whether
    // that array answers it or the walker does. For the data side these are
    // DMMU walk requests, so L1 DTLB misses answered by the DMMU's S1 4 KiB
    // cache are not counted.
    input logic       i_itlb_miss = '0,
    input logic       i_dtlb_miss = '0,
    input logic       i_l1d_miss = '0,
    input logic       i_sq_full_stall = '0,
    // Translation events: the page walker is busy this cycle, and an
    // SFENCE.VMA or SINVAL.VMA TLB invalidate begins (one pulse per invalidate window).
    // CSR-requested invalidates are counted from o_csr_translation_flush_req.
    input logic       i_walk_busy = '0,
    input logic       i_sfence_tlb_flush = '0,
    // Cache refill events, registered by the caller: an L1I refill request,
    // and the home's demand and prefetch line reads from memory.
    input logic       i_l1i_refill = '0,
    input logic       i_l2_demand_miss = '0,
    input logic       i_l2_prefetch_miss = '0,
    // Vector observer after the CPU transport register. Bit 15 is local.
    input logic [15:0] i_vec_pmu_pulse = '0,
    // Profiling events for the HPM counters (PERF_COUNTERS): element k
    // serves mhpmcounter k+3. The select names the profiling counter index
    // stored by an mhpmevent code of MhpmeventPerfBase + index; the event
    // is that counter's registered pulse.
    input logic [riscv_pkg::HpmCounterLast-3:0] i_hpm_perf_event = '0,
    output logic [riscv_pkg::HpmCounterLast-3:0][7:0] o_hpm_perf_event_select,

    // Pending inputs: registered IMSIC MEIP, registered timer, and software IRQ
    input riscv_pkg::interrupt_t i_interrupts,

    // mtime input (from memory-mapped timer)
    input logic [63:0] i_mtime,

    // Supervisor external-interrupt line: ORed into the SEIP readback and
    // o_s_pending; mip.SEIP writes change only the software-injection bit.
    input logic i_seip_line,

    // Local IMSIC files. Select decodes are registered with *iselect.
    output logic [7:0] o_m_iselect,
    o_s_iselect,
    output logic [3:0] o_m_select_onehot,
    o_s_select_onehot,
    input logic [63:0] i_m_ireg = '0,
    input logic [63:0] i_s_ireg = '0,
    input logic [31:0] i_m_topei = '0,
    input logic [31:0] i_s_topei = '0,
    output logic o_m_ireg_we,
    o_s_ireg_we,
    output logic o_m_topei_claim,
    o_s_topei_claim,
    output logic [63:0] o_ireg_keep,
    o_ireg_set,
    // Less-privileged state access blocks: [7:4] sstateen3..0,
    // [3] senvcfg, [2] siselect/sireg, [1] AIA, [0] IMSIC.
    output logic [7:0] o_stateen_blocked,
    // RVY: TIDC access blocks below M: [1] utidc, [0] stidc. Zero without RVY.
    output logic [1:0] o_rvy_tidc_blocked,
    output logic o_mireg_illegal,
    o_sireg_illegal,
    o_stopei_illegal,

    // Trap entry signals (from trap unit)
    input logic            i_trap_taken,  // Trap is being taken
    input logic            i_trap_to_s,   // Entry targets S-mode CSRs
    input logic [XLEN-1:0] i_trap_pc,     // PC to save to mepc, sepc, or dpc
    input logic [XLEN-1:0] i_trap_cause,  // Cause to save to mcause/scause
    input logic [XLEN-1:0] i_trap_value,  // Value to save to mtval/stval
    // RVY: the PCC of the trapping instruction without its address, and an
    // address its bounds decode at (the address it was installed with).
    // mepc, sepc or dpc takes this capability with its address set to
    // i_trap_pc.
    input logic [riscv_pkg::YPccW-1:0] i_rvy_pcc = '0,
    input logic [XLEN-1:0] i_rvy_pcc_addr = '0,
    // RVY: the code-pointer CSRs without their addresses, which the PCC
    // takes on trap entry (mtvec, stvec) and xRET (mepc, sepc, dpc). Zero
    // without RVY.
    output logic [riscv_pkg::YPccW-1:0] o_rvy_mtvec_cap,
    output logic [riscv_pkg::YPccW-1:0] o_rvy_stvec_cap,
    output logic [riscv_pkg::YPccW-1:0] o_rvy_mepc_cap,
    output logic [riscv_pkg::YPccW-1:0] o_rvy_sepc_cap,
    output logic [riscv_pkg::YPccW-1:0] o_rvy_dpc_cap,
`ifdef FROST_RVY_HYBRID
    // Zyhybrid: the effective Y enable of the current privilege (always set
    // in M-mode and Debug Mode), and Integer Pointer Mode (rvy_pcc), in which
    // the capability CSRs RVY widens are accessed at XLEN.
    output logic o_rvy_y_enabled,
    input logic i_rvy_int_mode = 1'b0,
    // The value i_rvy_int_mode takes in the next cycle: pointer masking
    // applies in Integer Pointer Mode only (o_mmu_pm_mode).
    input logic i_rvy_int_mode_next = 1'b0,
    // ddc decoded for the integer-pointer-mode data access check, a cycle after
    // it changes (rvy_csr_caps), and the cycle in which it settles.
    output riscv_pkg::yacc_t o_rvy_ddc_acc,
    output riscv_pkg::yauth_t o_rvy_ddc_yauth,
    output logic o_rvy_ddc_settling,
    // Debug Mode: the registered commit of a YMODESW and the mode it names,
    // and drootc's P bit, the mode Debug Mode runs in from its entry.
    input logic i_rvy_modesw_commit = 1'b0,
    input logic i_rvy_modesw_int = 1'b0,
    output logic o_rvy_drootc_int,
`endif

    // Entry enables from the trap unit, at most one set, built for timing.
    // They equal i_trap_taken && !i_trap_to_d with !i_trap_to_s (M-side save)
    // or i_trap_to_s (S-side save), and i_trap_taken && i_trap_to_d (Debug
    // Mode entry). State updates use them; the checks use the other inputs.
    input logic i_trap_save_m,
    input logic i_trap_save_s,
    input logic i_trap_enter_d,

    // xRET signals (from trap unit); mutually exclusive pulses
    input  logic        i_mret_taken,      // MRET is being executed
    input  logic        i_sret_taken,      // SRET is being executed
    // i_trap_taken && i_trap_to_d enters Debug Mode. cpu_ooo withholds
    // i_trap_taken for CSR-free redirects, including memory replays.
    // i_trap_dbg_cause supplies dcsr.cause.
    input  logic        i_trap_to_d,
    input  logic [ 2:0] i_trap_dbg_cause,
    input  logic        i_dret_taken,      // DRET is being executed
    // ddata (0x7B4): the debug module's data0/data1 pair, forwarded. The
    // write data is valid while o_dbg_data_we is set. With RVY both carry a
    // capability: {capability tag, metadata, address}.
    input  logic [riscv_pkg::DbgDataW-1:0] i_dbg_data,
    output logic        o_dbg_data_we,
    output logic [riscv_pkg::DbgDataW-1:0] o_dbg_data_wdata,

    // CSR outputs for trap/interrupt handling
    output logic [XLEN-1:0] o_mstatus,
    output logic [XLEN-1:0] o_mie,
    output logic [XLEN-1:0] o_mtvec,
    // Registered |mtvec[XLEN-1:2] for the legacy local-memory test profile.
    // cpu_top always traps misaligned accesses, independent of this bit.
    output logic o_mtvec_traps_misaligned,
    output logic [XLEN-1:0] o_mepc,
    output logic [XLEN-1:0] o_stvec,
    output logic [XLEN-1:0] o_sepc,

    // Direct output of mstatus MIE bit for timing and simpler consumers.
    output logic o_mstatus_mie_direct,
    // Direct output of mstatus SIE bit (S-target interrupt global enable).
    output logic o_sstatus_sie_direct,

    // Delegation registers for the trap unit's routing decisions.
    // o_mideleg_s packs the supervisor classes as {SEI, STI, SSI}.
    output logic [riscv_pkg::MedelegW-1:0] o_medeleg,
    output logic [ 2:0] o_mideleg_s,

    // Effective supervisor interrupt-pending bits {SEIP, STIP, SSIP}, as mip
    // reads them: SEIP includes the external SEIP line, and STIP is the Sstc
    // compare while menvcfg.STCE is set. Consumed by the trap unit and the
    // WFI wake OR.
    output logic [2:0] o_s_pending,

    // Sscofpmf local counter-overflow interrupt (LCOFI, cause 13): the
    // mip.LCOFIP storage bit and mideleg bit 13, for the trap unit and the
    // WFI wake OR. mie.LCOFIE is o_mie[13].
    output logic o_lcof_pending,
    output logic o_mideleg_lcof,

    // Current privilege mode (PrivM/PrivS/PrivU): consumed by trap_unit
    // (per-target interrupt enables), the commit-time ECALL cause select,
    // and the reorder buffer's allocation legality snapshot. Changes only
    // on trap entry and xRET.
    output logic [1:0] o_priv,

    // mcounteren bits: [0]=CY, [1]=TM, [2]=IR, [3..10]=HPM3..10. Updated on committed CSR
    // writes; o_counter_blocked resolves access restrictions at allocation.
    output logic [riscv_pkg::CounterMaskBits-1:0] o_mcounteren,
    // scounteren uses the same bit layout and gates U-mode access.
    output logic [riscv_pkg::CounterMaskBits-1:0] o_scounteren,

    // Legality bits sampled by the ROB at allocation. CSR writes stop younger
    // allocation, and privilege changes flush the pipeline, so each sample
    // remains valid until retirement.
    //   o_counter_blocked[10:0]: CY/TM/IR/HPM3..10 access is illegal (U needs both
    //     mcounteren and scounteren; S needs mcounteren; M is never blocked).
    //   o_sret_illegal: U, or S with TSR set.
    //   o_sfence_illegal: SFENCE.VMA/satp in U, or S with TVM set.
    //   o_wfi_illegal: U, or S with TW set.
    //   o_priv_is_u: current privilege is U, for CSRs requiring S.
    output logic [riscv_pkg::CounterMaskBits-1:0] o_counter_blocked,
    // Sstc: stimecmp access in S requires menvcfg.STCE and mcounteren.TM. M is
    // never blocked; U fails the generic needs-S check. Sampled at allocation.
    output logic o_stimecmp_blocked,
    output logic o_sret_illegal,
    output logic o_sfence_illegal,
    output logic o_wfi_illegal,
    output logic o_priv_is_u,

    // One-cycle translation-change pulse for any enabled committed satp
    // access, or an mstatus commit whose computed result changes MPRV (or
    // MPP while MPRV=1). It discards the walk in flight and the walk cache and
    // suppresses direct data hits and clears the fetch result and fault
    // memo. The TLBs retain their ASID-tagged entries. SUM and
    // MXR changes do not raise it: lookups apply them live. The ROB serializer
    // separately drains committed stores and flushes the pipeline.
    output logic o_csr_translation_flush_req,
    // One-cycle pulse, the cycle after o_csr_translation_flush_req's cause,
    // that also empties every TLB entry: an MPRV or MPP-under-MPRV change, or
    // a satp write that names another root under the same ASID.
    output logic o_csr_tlb_flush_all_req,

    // Data-translation state, delayed one cycle. Every input change (satp,
    // status, privilege) is followed by a full flush whose refetch outlasts
    // the delay, so memory operations cannot mix old and new state.
    output logic o_translation_active,  // satp Sv39 && effective data priv < M
    output logic o_mmu_sum,
    output logic o_mmu_mxr,
    output logic o_mmu_eff_priv_u,  // effective data privilege == U
    // RVY (Svyrg): mstatus.YRGE, UYRG and SYRG, registered with SUM and MXR.
    // Zero without RVY.
    output logic o_mmu_yrge,
    output logic o_mmu_uyrg,
    output logic o_mmu_syrg,
    // Ssnpm: the pointer-masking mode of data accesses (riscv_pkg "Pointer
    // masking"): senvcfg.PMM at effective data privilege U with mstatus.MXR
    // clear, else off. A senvcfg write forwards its legalized PMM on the
    // commit edge, before a younger store can allocate an early address.
    // The write holds ID until it commits. MXR, MPRV and privilege changes
    // end in a full flush. RVY: off in Capability Pointer Mode; the pointer
    // mode too changes only at a full flush.
    output riscv_pkg::pm_mode_t o_mmu_pm_mode,
    output logic [riscv_pkg::AsidBits-1:0] o_mmu_asid,  // satp.ASID
    // Fetch uses current privilege; MPRV affects data only. These outputs
    // decode from fetch_priv_q, which equals priv_q on every cycle. There
    // is no extra delay: a privilege or mode change immediately hides old
    // tagged fetch results. The redirect resolves under the new state.
    // With translation off, the IMMU is combinational.
    output logic o_fetch_translation_active,  // satp Sv39 && priv != M
    output logic o_fetch_priv_u,  // current privilege == U
    output logic [riscv_pkg::AsidBits-1:0] o_fetch_asid,  // satp.ASID, no delay
    // Root PPN for the walker (satp.PPN, registered storage). A satp write
    // also raises o_csr_translation_flush_req, which discards any walk in
    // flight.
    output logic [43:0] o_satp_root_ppn,
    // menvcfg.PBMTE for the walker (registered storage). Software executes
    // sfence.vma after changing it (Svpbmt), which discards the walk in
    // flight and the translations the TLBs hold.
    output logic o_menvcfg_pbmte,

    // mstatus.FS == Off. id_stage decodes every F/D instruction as illegal
    // while it is set, and the reorder buffer's allocation check traps them
    // and fflags/frm/fcsr accesses. Changes only on a committed CSR write
    // (hardware only sets Dirty, never Off).
    output logic o_mstatus_fs_off,
    // mstatus.VS == Off (always 1 without the vector unit).
    output logic o_mstatus_vs_off,
    // vl/vtype update of a committed vsetvli/vsetivli/vsetvl, from the
    // registered commit bus (VECTOR). It also clears vstart and sets VS Dirty.
    input riscv_pkg::vcfg_commit_t i_vcfg_commit = '0,
    // A vector arithmetic or non-faulting vector load instruction retired
    // (registered commit bus): it clears vstart and sets VS Dirty.
    input logic i_varith_commit = 1'b0,
    input logic i_vtox_commit = 1'b0,
    input logic i_vec_vxsat_set = 1'b0,
    // Flags from active committed vector elements. Dependent CSR accesses wait.
    input logic i_vec_fp_flags_valid = 1'b0,
    input logic [4:0] i_vec_fp_flags = 5'b0,
    output logic [1:0] o_vec_vxrm,
    // A non-faulting vector store retired (registered commit bus): clears
    // vstart, and sets VS Dirty only when vstart was non-zero.
    input logic i_vstore_commit = 1'b0,
    // Synchronous vector load/store fault vstart update, held by the head unit
    // until the synchronous exception trap takes.
    input logic i_vmem_fault_vstart_valid = 1'b0,
    input logic [15:0] i_vmem_fault_vstart = '0,
    // A vector load wrote vector registers before it retired or trapped (its
    // head-executed part): sets VS Dirty whatever follows, including a fault
    // that re-parks in Debug Mode.
    input logic i_vmem_vs_dirty = 1'b0,
    // A fault-only-first load retired with vl trimmed (registered commit bus,
    // with i_varith_commit)
    input logic i_vl_trim_valid = 1'b0,
    input logic [15:0] i_vl_trim = '0,
    // The architectural vl, vtype ({vill, vtype[7:0]}), Zvvm input formats
    // ({altfmt_B, altfmt_A}) and vstart, for the vector unit (zero without it)
    output logic [15:0] o_vec_vl,
    output logic [8:0] o_vec_vtype,
    output logic [1:0] o_vec_altfmt,
    output logic [15:0] o_vec_vstart,

    // Zicboz: cbo.zero is illegal in S without menvcfg.CBZE and in U without
    // both menvcfg.CBZE and senvcfg.CBZE. id_stage decodes it as illegal while
    // set. A legal envcfg write affects only lower privilege. Traps, xRETs
    // and debug transitions change the executing privilege and flush decode.
    output logic o_cbo_zero_illegal,
    // Zicbom, with the same change rule: cbo.clean and cbo.flush are illegal
    // in S without menvcfg.CBCFE and in U without both CBCFE bits; cbo.inval
    // is illegal in S with menvcfg.CBIE = 00 and in U with either CBIE = 00;
    // o_cbo_inval_flush selects a flush for cbo.inval below M when a CBIE
    // that applies is 01 (always, with CBO_INVAL_AS_FLUSH).
    output logic o_cbo_cf_illegal,
    output logic o_cbo_inval_illegal,
    output logic o_cbo_inval_flush,

    // Zawrs: wrs.nto is illegal below M while mstatus.TW is set (FROST's
    // bounded time limit is zero, as for WFI). id_stage decodes it as
    // illegal while set. Changes only on an mstatus write (a translation-class
    // CSR), a trap or an xRET, each followed by a full flush.
    output logic o_wrs_nto_illegal,

    // Debug Mode state for allocation legality, trap routing, halt reporting,
    // and single stepping. Changes require a flushing trap/DRET or a
    // head-serialized CSR write.
    output logic            o_debug_mode,
    output logic            o_dcsr_step,
    output logic [     2:0] o_dcsr_ebreak,  // {ebreakm, ebreaks, ebreaku}
    output logic [XLEN-1:0] o_dpc,

    // F extension: FP exception flags from FPU (to accumulate in fflags)
    input riscv_pkg::fp_flags_t i_fp_flags,
    input logic i_fp_flags_valid,  // Valid when a committing FP instruction has flags

    // A committing instruction writes the FP regfile this cycle (either
    // commit slot). Together with i_fp_flags_valid and the internal
    // fflags/frm/fcsr write decode this drives hardware FS=Dirty setting.
    input logic i_fp_dest_write,

    // Forward flags into same-cycle fflags/fcsr reads. cpu_ooo drives this
    // from the same ROB-commit signal as i_fp_flags_valid.
    input logic i_fp_flags_wb_valid,

    // F extension: FP flags from an in-order pipeline's MA stage, for read
    // forwarding; cpu_ooo ties them off.
    input riscv_pkg::fp_flags_t i_fp_flags_ma,
    input logic                 i_fp_flags_ma_valid, // Valid when FP instruction in MA stage

    // F extension: Rounding mode output for FPU
    output logic [2:0] o_frm,

    // Profiling counters
    output logic [ 7:0] o_perf_counter_select,
    output logic        o_perf_snapshot_capture,
    output logic        o_perf_cache_previous_select,
    input  logic [63:0] i_perf_counter_data,
    input  logic [31:0] i_perf_counter_csr_half,
    input  logic [31:0] i_perf_counter_count
);

  // ==========================================================================
  // CSR Registers
  // ==========================================================================

  // 64-bit counters for Zicntr and HPM
  logic [63:0] cycle_counter;
  logic [63:0] instret_counter;
  // HPM counters 3..HpmLast and their mhpmevent fields, indexed by counter
  // number. hpm_select records any supported event.
  localparam int unsigned HpmFirst = 3;
  localparam int unsigned HpmLast = riscv_pkg::HpmCounterLast;
  localparam int unsigned CounterMaskBits = riscv_pkg::CounterMaskBits;
  // Per-counter arrays are zero-based: element n-HpmFirst holds counter n.
  localparam int unsigned NumHpm = HpmLast - HpmFirst + 1;
  logic [NumHpm-1:0][63:0] mhpmcounter;
  // hpm_alt selects the counter-specific alternate event.
  logic [NumHpm-1:0] hpm_select, hpm_alt, hpm_of, hpm_minh, hpm_sinh, hpm_uinh;
  // hpm_perf: the selected event is profiling counter hpm_perf_idx's pulse
  // (an event field of MhpmeventPerfBase + index, PERF_COUNTERS only).
  logic [NumHpm-1:0] hpm_perf;
  logic [NumHpm-1:0][7:0] hpm_perf_idx;
  assign o_hpm_perf_event_select = hpm_perf_idx;
  // An event field that names a selectable profiling event.
  function automatic logic hpm_perf_code(input logic [riscv_pkg::MhpmeventSelectBits-1:0] v);
    hpm_perf_code = (PERF_COUNTERS != 0) &&
        ((v >> 8) == riscv_pkg::MhpmeventSelectBits'(riscv_pkg::MhpmeventPerfBase >> 8)) &&
        riscv_pkg::PerfHpmEventSelectable[v[7:0]];
  endfunction
  // Match the entire WARL field. Keep the index separate from the
  // profiling mux so a vector selection still drives index zero there.
  logic [NumHpm-1:0] hpm_vec;
  logic [NumHpm-1:0][3:0] hpm_vec_idx;
  function automatic logic hpm_vec_code(input logic [riscv_pkg::MhpmeventSelectBits-1:0] v);
    hpm_vec_code = VECTOR && (v[55:4] == 52'h2);
  endfunction

  // Alternate event selectors: translation events (counters 8, 7 and 4) and
  // cache refill events (counters 3, 6 and 5); zero elsewhere.
  localparam int unsigned HpmSelWalkBusy = 16;
  localparam int unsigned HpmSelSfenceFlush = 17;
  localparam int unsigned HpmSelCsrFlush = 18;
  localparam int unsigned HpmSelL1iRefill = 19;
  localparam int unsigned HpmSelL2DemandMiss = 20;
  localparam int unsigned HpmSelL2PrefetchMiss = 21;
  // Per counter, MSB first (counter 10 down to 3).
  localparam logic [8*NumHpm-1:0] HpmAltSelectors = {
    8'd0,  // 10
    8'd0,  // 9
    8'(HpmSelWalkBusy),  // 8
    8'(HpmSelSfenceFlush),  // 7
    8'(HpmSelL2DemandMiss),  // 6
    8'(HpmSelL2PrefetchMiss),  // 5
    8'(HpmSelCsrFlush),  // 4
    8'(HpmSelL1iRefill)  // 3
  };
  // The registered translation invalidate request (driven with the CSR
  // translation logic below), counted by mhpmevent4=18.
  logic csr_translation_flush_req_q;
  // Readback of mhpmevent3..HpmLast; VSINH, VUINH and WPRI read zero.
  logic [NumHpm-1:0][63:0] mhpmevent;
  always_comb begin
    for (int k = 0; k < int'(NumHpm); k++) begin
      mhpmevent[k] = '0;
      mhpmevent[k][riscv_pkg::MhpmeventOfBit] = hpm_of[k];
      mhpmevent[k][riscv_pkg::MhpmeventMinhBit] = hpm_minh[k];
      mhpmevent[k][riscv_pkg::MhpmeventSinhBit] = hpm_sinh[k];
      mhpmevent[k][riscv_pkg::MhpmeventUinhBit] = hpm_uinh[k];
      mhpmevent[k][8:0] = hpm_perf[k] ? {1'b1, hpm_perf_idx[k]} :
          hpm_vec[k] ? {5'h02, hpm_vec_idx[k]} :
          {1'b0, hpm_alt[k] ? HpmAltSelectors[8*k+:8] : hpm_select[k] ? 8'(k + HpmFirst) : 8'd0};
    end
  end
  // mcountinhibit: implemented inhibit bits.
  logic              mcountinhibit_cy;
  logic              mcountinhibit_ir;
  logic [NumHpm-1:0] mcountinhibit_hpm;
  logic [  XLEN-1:0] mcountinhibit_value;  // {HPM10..HPM3, IR, 0, CY}
  assign mcountinhibit_value = XLEN'({mcountinhibit_hpm, mcountinhibit_ir, 1'b0, mcountinhibit_cy});

  // F extension CSRs
  logic [     4:0] fflags;  // FP exception flags: {NV, DZ, OF, UF, NX}
  logic [     2:0] frm;  // FP rounding mode

  // fcsr is a composite view: {24'b0, frm[2:0], fflags[4:0]}
  logic [XLEN-1:0] fcsr;
  assign fcsr  = XLEN'({24'b0, frm, fflags});

  assign o_frm = frm;

  // Machine-mode CSRs
  // Separate mstatus fields allow local bit updates.
  logic       mstatus_mie;  // Machine Interrupt Enable (bit 3)
  logic       mstatus_mpie;  // Machine Previous Interrupt Enable (bit 7)
  logic [1:0] mstatus_mpp;  // Previous Privilege [12:11]; WARL {PrivM,PrivS,PrivU}
  logic       mstatus_mprv;  // Modify PRiV (bit 17); consumed by the D-side
                             // effective data privilege
  // Supervisor trap-stack fields: live in the mstatus storage and
  // are exposed through both mstatus and the sstatus view.
  logic       mstatus_sie;  // Supervisor Interrupt Enable (bit 1)
  logic       mstatus_spie;  // Supervisor Previous Interrupt Enable (bit 5)
  logic       mstatus_spp;  // Supervisor Previous Privilege (bit 8; 0=U 1=S)
  // Virtualization/translation control fields.
  logic       mstatus_sum;  // permit Supervisor User-Memory access (bit 18)
  logic       mstatus_mxr;  // Make eXecutable Readable (bit 19)
  logic       mstatus_tvm;  // Trap Virtual Memory (bit 20)
  logic       mstatus_tw;  // Timeout Wait (bit 21)
  logic       mstatus_tsr;  // Trap SRET (bit 22)
  // FS [14:13] stores all four status values. Hardware sets Dirty on FP
  // state writes; Off makes F/D instructions and FP CSR accesses illegal.
  // Reset uses Initial so FP works without OS setup.
  logic [1:0] mstatus_fs;
  localparam logic [1:0] FsOff = 2'b00;
  localparam logic [1:0] FsInitial = 2'b01;
  localparam logic [1:0] FsDirty = 2'b11;
  logic fs_dirty;
  assign fs_dirty = (mstatus_fs == FsDirty);
  // VS [10:9] uses the FS encoding. It is storage only with VECTOR=1 and
  // reads zero otherwise.
  logic [1:0] mstatus_vs;
  logic vs_dirty;
  assign vs_dirty = (mstatus_vs == FsDirty);
  logic [1:0] priv_q;  // Current privilege mode (resets to PrivM)
  // Duplicate of priv_q for fanout, with the same reset and enable.
  // It must equal priv_q every cycle.
  (* keep = "true", equivalent_register_removal = "no", max_fanout = 16 *)
  logic [1:0] fetch_priv_q;
  // Debug Mode state. dcsr's writable fields are stored
  // individually; the read value is composed below.
  logic       debug_mode_q;
  logic dcsr_ebreakm, dcsr_ebreaks, dcsr_ebreaku;
  logic            dcsr_step;
  logic [     2:0] dcsr_cause;
  logic [     1:0] dcsr_prv;
  logic [XLEN-1:0] dpc;
  logic [XLEN-1:0] dscratch0, dscratch1;
  logic [XLEN-1:0] dcsr;
  always_comb begin
    dcsr = '0;
    dcsr[31:28] = 4'd4;  // xdebugver: 0.13
    dcsr[riscv_pkg::DcsrEbreakMBit] = dcsr_ebreakm;
    dcsr[riscv_pkg::DcsrEbreakSBit] = dcsr_ebreaks;
    dcsr[riscv_pkg::DcsrEbreakUBit] = dcsr_ebreaku;
    dcsr[riscv_pkg::DcsrCauseLo+:3] = dcsr_cause;
    dcsr[4] = 1'b1;  // mprven
    dcsr[riscv_pkg::DcsrStepBit] = dcsr_step;
    dcsr[riscv_pkg::DcsrPrvLo+:2] = dcsr_prv;
  end
  assign o_debug_mode = debug_mode_q;
  assign o_dcsr_step = dcsr_step;
  assign o_dcsr_ebreak = {dcsr_ebreakm, dcsr_ebreaks, dcsr_ebreaku};
  assign o_dpc = dpc;
  logic [XLEN-1:0] mstatus;  // Constructed from the fields above
  logic [XLEN-1:0] sstatus;  // Restricted view of the same fields
  // RVY (Svyrg): YRGE, SYRG and UYRG at bits 59 to 61 of both views; zero
  // without RVY. The fields and their writes are with the translation
  // requests below. Each use is chosen by the preprocessor, so that the build
  // without RVY keeps its expressions as they were.
  logic [XLEN-1:0] rvy_xstatus_bits;
  logic [    31:0] mstatus_low;
  // Low-word field map (bit 31 stays 0 here; SD is bit 63, applied below).
  always_comb begin
    mstatus_low = '0;
    mstatus_low[riscv_pkg::MstatusSieBit] = mstatus_sie;
    mstatus_low[riscv_pkg::MstatusMieBit] = mstatus_mie;
    mstatus_low[riscv_pkg::MstatusSpieBit] = mstatus_spie;
    mstatus_low[riscv_pkg::MstatusMpieBit] = mstatus_mpie;
    mstatus_low[riscv_pkg::MstatusSppBit] = mstatus_spp;
    mstatus_low[14:13] = mstatus_fs;
    mstatus_low[12:11] = mstatus_mpp;
    mstatus_low[riscv_pkg::MstatusVsLo+:2] = mstatus_vs;
    mstatus_low[riscv_pkg::MstatusMprvBit] = mstatus_mprv;
    mstatus_low[riscv_pkg::MstatusSumBit] = mstatus_sum;
    mstatus_low[riscv_pkg::MstatusMxrBit] = mstatus_mxr;
    mstatus_low[riscv_pkg::MstatusTvmBit] = mstatus_tvm;
    mstatus_low[riscv_pkg::MstatusTwBit] = mstatus_tw;
    mstatus_low[riscv_pkg::MstatusTsrBit] = mstatus_tsr;
  end
  // SD (FS or VS Dirty) at 63, SXL/UXL hardwired to 2 (64-bit) at
  // [35:34]/[33:32]; the low word keeps the base field map with bit 31
  // reserved-0.
`ifdef FROST_RVY
  assign mstatus = {fs_dirty || vs_dirty, 27'b0, 2'd2, 2'd2, mstatus_low} | rvy_xstatus_bits;
`else
  assign mstatus = {fs_dirty || vs_dirty, 27'b0, 2'd2, 2'd2, mstatus_low};
`endif
  // sstatus view: SD, UXL, MXR, SUM, FS, VS, SPP, SPIE, SIE (UBE/XS zero).
  logic [31:0] sstatus_low;
  always_comb begin
    sstatus_low = '0;
    sstatus_low[riscv_pkg::MstatusSieBit] = mstatus_sie;
    sstatus_low[riscv_pkg::MstatusSpieBit] = mstatus_spie;
    sstatus_low[riscv_pkg::MstatusSppBit] = mstatus_spp;
    sstatus_low[14:13] = mstatus_fs;
    sstatus_low[riscv_pkg::MstatusVsLo+:2] = mstatus_vs;
    sstatus_low[riscv_pkg::MstatusSumBit] = mstatus_sum;
    sstatus_low[riscv_pkg::MstatusMxrBit] = mstatus_mxr;
  end
`ifdef FROST_RVY
  assign sstatus = {fs_dirty || vs_dirty, 29'b0, 2'd2, sstatus_low} | rvy_xstatus_bits;
`else
  assign sstatus = {fs_dirty || vs_dirty, 29'b0, 2'd2, sstatus_low};
`endif
  assign o_priv = priv_q;
  assign o_mstatus_fs_off = (mstatus_fs == FsOff);
  assign o_sstatus_sie_direct = mstatus_sie;
  // Allocation legality, stable between serialized state changes.
  logic gate_priv_is_u, gate_priv_is_s;
  assign gate_priv_is_u = (priv_q == riscv_pkg::PrivU);
  assign gate_priv_is_s = (priv_q == riscv_pkg::PrivS);
  assign o_priv_is_u = gate_priv_is_u;
  assign o_sret_illegal = gate_priv_is_u || (gate_priv_is_s && mstatus_tsr);
  assign o_sfence_illegal = gate_priv_is_u || (gate_priv_is_s && mstatus_tvm);
  assign o_wfi_illegal = gate_priv_is_u || (gate_priv_is_s && mstatus_tw);

  // mie CSR: each interrupt enable is a separate register.
  // The supervisor enables exist regardless of delegation (an undelegated
  // supervisor-class interrupt is a machine-target interrupt); mideleg only
  // gates their visibility through the sie view.
  logic mie_msie;  // Machine Software Interrupt Enable (bit 3)
  logic mie_mtie;  // Machine Timer Interrupt Enable (bit 7)
  logic mie_meie;  // Machine External Interrupt Enable (bit 11)
  logic mie_ssie;  // Supervisor Software Interrupt Enable (bit 1)
  logic mie_stie;  // Supervisor Timer Interrupt Enable (bit 5)
  logic mie_seie;  // Supervisor External Interrupt Enable (bit 9)
  logic mie_lcofie;  // Local Counter Overflow Interrupt Enable (bit 13, Sscofpmf)
  logic [XLEN-1:0] mie;  // Constructed from individual enables
  always_comb begin
    mie = '0;
    mie[riscv_pkg::MieSsiBit] = mie_ssie;
    mie[riscv_pkg::MieMsiBit] = mie_msie;
    mie[riscv_pkg::MieStiBit] = mie_stie;
    mie[riscv_pkg::MieMtiBit] = mie_mtie;
    mie[riscv_pkg::MieSeiBit] = mie_seie;
    mie[riscv_pkg::MieMeiBit] = mie_meie;
    mie[riscv_pkg::MieLcofBit] = mie_lcofie;
  end

  // Delegation registers (WARL to the package masks).
  logic [riscv_pkg::MedelegW-1:0] medeleg_q;
  logic mideleg_ssi, mideleg_sti, mideleg_sei, mideleg_lcofi;
  logic [XLEN-1:0] mideleg;
  always_comb begin
    mideleg = '0;
    mideleg[riscv_pkg::MieSsiBit] = mideleg_ssi;
    mideleg[riscv_pkg::MieStiBit] = mideleg_sti;
    mideleg[riscv_pkg::MieSeiBit] = mideleg_sei;
    mideleg[riscv_pkg::MieLcofBit] = mideleg_lcofi;
  end
  assign o_medeleg = medeleg_q;
  assign o_mideleg_s = {mideleg_sei, mideleg_sti, mideleg_ssi};
  assign o_mideleg_lcof = mideleg_lcofi;

  // sie view: supervisor enables where delegated; everything else reads 0.
  logic [XLEN-1:0] sie_view;
  always_comb begin
    sie_view = '0;
    sie_view[riscv_pkg::MieSsiBit] = mie_ssie && mideleg_ssi;
    sie_view[riscv_pkg::MieStiBit] = mie_stie && mideleg_sti;
    sie_view[riscv_pkg::MieSeiBit] = mie_seie && mideleg_sei;
    sie_view[riscv_pkg::MieLcofBit] = mie_lcofie && mideleg_lcofi;
  end

  // Next-state signals for mstatus bits (computed combinationally)
  logic next_mstatus_mie;
  logic next_mstatus_mpie;
  logic [1:0] next_mstatus_mpp;
  logic next_mstatus_mprv;
  logic mprv_next;
  logic [1:0] next_mstatus_fs;
  logic next_mstatus_sie;
  logic next_mstatus_spie;
  logic next_mstatus_spp;
  logic next_mstatus_sum;
  logic next_mstatus_mxr;
  logic next_mstatus_tvm;
  logic next_mstatus_tw;
  logic next_mstatus_tsr;
  logic [1:0] next_priv;
  // Next-state signals for mie bits
  logic next_mie_msie;
  logic next_mie_mtie;
  logic next_mie_meie;
  logic next_mie_ssie;
  logic next_mie_stie;
  logic next_mie_seie;
  logic next_mie_lcofie;

  logic [XLEN-1:0] mtvec;  // Trap vector (MODE in bits [1:0], BASE in [XLEN-1:2])
  // mcounteren implements CY/TM/IR/HPM3..10; other bits read zero and ignore
  // writes. Reset to all ones permits counter access below M.
  logic [CounterMaskBits-1:0] mcounteren_q;
  assign o_mcounteren = mcounteren_q;
  logic [XLEN-1:0] mscratch;  // Scratch register for trap handlers
  logic [XLEN-1:0] mepc;  // Exception PC
  logic [XLEN-1:0] mcause;  // Trap cause
  logic [XLEN-1:0] mtval;  // Trap value
  logic [XLEN-1:0] perf_counter_select;
  logic perf_cache_previous_select;
  localparam bit PerfCountersPresent = (PERF_COUNTERS != 0);

  logic menvcfg_stce, menvcfg_fiom, senvcfg_fiom;
  logic menvcfg_cbze, senvcfg_cbze;
  logic menvcfg_cbcfe, senvcfg_cbcfe;
  logic [1:0] menvcfg_cbie, senvcfg_cbie;
  logic menvcfg_pbmte;
  logic [1:0] senvcfg_pmm;
  // The Y bits: read-only one with RVY alone; with Zyhybrid (Smyhybrid and
  // Ssyhybrid) writable, reset to zero (gen_rvy_hybrid_envcfg_y).
  logic menvcfg_y, senvcfg_y;
  logic [XLEN-1:0] menvcfg, senvcfg;  // Readback views of the stored fields
  assign menvcfg = (XLEN'(menvcfg_stce) << riscv_pkg::MenvcfgStceBit) |
      (XLEN'(menvcfg_pbmte) << riscv_pkg::MenvcfgPbmteBit) |
      (XLEN'(menvcfg_cbze) << riscv_pkg::EnvcfgCbzeBit) |
      (XLEN'(menvcfg_cbcfe) << riscv_pkg::EnvcfgCbcfeBit) |
      (XLEN'(menvcfg_cbie) << riscv_pkg::EnvcfgCbieLsb) |
      (XLEN'(menvcfg_fiom) << riscv_pkg::EnvcfgFiomBit) |
      (XLEN'(menvcfg_y) << riscv_pkg::EnvcfgYBit);
  assign senvcfg = (XLEN'(senvcfg_pmm) << riscv_pkg::EnvcfgPmmLsb) |
      (XLEN'(senvcfg_cbze) << riscv_pkg::EnvcfgCbzeBit) |
      (XLEN'(senvcfg_cbcfe) << riscv_pkg::EnvcfgCbcfeBit) |
      (XLEN'(senvcfg_cbie) << riscv_pkg::EnvcfgCbieLsb) |
      (XLEN'(senvcfg_fiom) << riscv_pkg::EnvcfgFiomBit) |
      (XLEN'(senvcfg_y) << riscv_pkg::EnvcfgYBit);
  // CBIE WARL: the reserved 10 stores 00; with CBO_INVAL_AS_FLUSH, 11 stores
  // 01, so the field never selects an invalidate.
  function automatic logic [1:0] cbie_warl(input logic [1:0] written);
    if (written == 2'b10) cbie_warl = riscv_pkg::EnvcfgCbieIllegal;
    else if (CBO_INVAL_AS_FLUSH && written == riscv_pkg::EnvcfgCbieInval)
      cbie_warl = riscv_pkg::EnvcfgCbieFlush;
    else cbie_warl = written;
  endfunction

  // Supervisor trap CSRs.
  logic [XLEN-1:0] stvec;  // Supervisor trap vector (MODE bit 1 forced 0, like mtvec)
  logic [CounterMaskBits-1:0] scounteren_q;  // WARL CY/TM/IR/HPM3..10 like mcounteren
  assign o_scounteren = scounteren_q;
  assign o_counter_blocked = gate_priv_is_u ? ~(mcounteren_q & scounteren_q) :
      gate_priv_is_s ? ~mcounteren_q : '0;
  assign o_stimecmp_blocked = gate_priv_is_s && (!menvcfg_stce || !mcounteren_q[1]);
  assign o_cbo_zero_illegal = (gate_priv_is_s && !menvcfg_cbze) ||
      (gate_priv_is_u && !(menvcfg_cbze && senvcfg_cbze));
  assign o_cbo_cf_illegal = (gate_priv_is_s && !menvcfg_cbcfe) ||
      (gate_priv_is_u && !(menvcfg_cbcfe && senvcfg_cbcfe));
  assign o_cbo_inval_illegal =
      (gate_priv_is_s && (menvcfg_cbie == riscv_pkg::EnvcfgCbieIllegal)) ||
      (gate_priv_is_u && ((menvcfg_cbie == riscv_pkg::EnvcfgCbieIllegal) ||
                          (senvcfg_cbie == riscv_pkg::EnvcfgCbieIllegal)));
  // An illegal cbo.inval never reaches the decode that reads this, so 00 and
  // 01 need not be told apart: below M, an inval executes as a flush unless
  // every CBIE that applies is 11.
  assign o_cbo_inval_flush = CBO_INVAL_AS_FLUSH ||
      (gate_priv_is_s && (menvcfg_cbie != riscv_pkg::EnvcfgCbieInval)) ||
      (gate_priv_is_u && ((menvcfg_cbie != riscv_pkg::EnvcfgCbieInval) ||
                          (senvcfg_cbie != riscv_pkg::EnvcfgCbieInval)));
  assign o_wrs_nto_illegal = (gate_priv_is_s || gate_priv_is_u) && mstatus_tw;
  logic [XLEN-1:0] sscratch;
  logic [XLEN-1:0] sepc;  // bit 0 forced 0, like mepc
  logic [XLEN-1:0] scause;
  logic [XLEN-1:0] stval;
  // satp supports Bare and Sv39; an unsupported MODE leaves the whole
  // register unchanged (privileged spec). ASID is WARL with ASIDLEN = 9: bits
  // [52:44] store what is written and [59:53] read zero, in Bare mode too (Linux
  // sizes its allocator by writing all ones to the ASID field of a Bare satp
  // and reading back). All 44 PPN bits are stored so the walker can fault on
  // roots outside cached DDR.
  localparam bit SatpSv39Supported = 1'b1;
  localparam logic [3:0] SatpModeBare = 4'd0;
  localparam logic [3:0] SatpModeSv39 = 4'd8;
  localparam int unsigned SatpPpnBits = 44;
  localparam int unsigned SatpAsidBits = riscv_pkg::AsidBits;
  logic satp_mode_sv39;  // 0 = Bare, 1 = Sv39
  logic [SatpAsidBits-1:0] satp_asid;
  logic [SatpPpnBits-1:0] satp_ppn;
  logic [XLEN-1:0] satp;
  assign satp = {
    satp_mode_sv39 ? SatpModeSv39 : SatpModeBare,  // MODE [63:60]
    7'b0,  // ASID [59:53] (above ASIDLEN)
    satp_asid,  // ASID [52:44]
    satp_ppn  // PPN [43:0]
  };

  // mip: the machine bits are read-only reflections of the interrupt inputs.
  // The supervisor bits SSIP/STIP/SEIP are software-writable state that
  // M-mode uses to inject supervisor interrupts; the external SEIP line ORs
  // into the SEIP readback.
  logic mip_ssip, mip_stip, mip_seip;
  // With STCE=1, STIP uses registered mtime >= stimecmp in every consumer.
  // With STCE=0, it uses the software bit. Registration adds one cycle to
  // the compare, for timing.
  logic [63:0] stimecmp;
  logic stimecmp_pending_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) stimecmp_pending_q <= 1'b0;
    else stimecmp_pending_q <= (i_mtime >= stimecmp);
  end
  logic stip_eff, seip_eff;
  assign stip_eff = menvcfg_stce ? stimecmp_pending_q : mip_stip;
  assign seip_eff = mip_seip || i_seip_line;
  // LCOFIP (Sscofpmf): software-writable storage that count overflow
  // requests set (see the HPM counters).
  logic mip_lcofip;
  assign o_lcof_pending = mip_lcofip;
  logic [XLEN-1:0] mip;
  always_comb begin
    mip = '0;
    mip[riscv_pkg::MieSsiBit] = mip_ssip;
    mip[riscv_pkg::MieMsiBit] = i_interrupts.msip;
    mip[riscv_pkg::MieStiBit] = stip_eff;
    mip[riscv_pkg::MieMtiBit] = i_interrupts.mtip;
    mip[riscv_pkg::MieSeiBit] = seip_eff;
    mip[riscv_pkg::MieMeiBit] = i_interrupts.meip;
    mip[riscv_pkg::MieLcofBit] = mip_lcofip;
  end
  assign o_s_pending = {seip_eff, stip_eff, mip_ssip};

  // sip view: supervisor pending bits where delegated; everything else 0.
  logic [XLEN-1:0] sip_view;
  always_comb begin
    sip_view = '0;
    sip_view[riscv_pkg::MieSsiBit] = mip_ssip && mideleg_ssi;
    sip_view[riscv_pkg::MieStiBit] = stip_eff && mideleg_sti;
    sip_view[riscv_pkg::MieSeiBit] = seip_eff && mideleg_sei;
    sip_view[riscv_pkg::MieLcofBit] = mip_lcofip && mideleg_lcofi;
  end

  // AIA major priorities are read-only zero. The default order is the
  // trap unit's MEI, MSI, MTI, SEI, SSI, STI, LCOFI (AIA default priority
  // table; privileged spec mip/sip priority); global enables do not mask topi.
  logic [XLEN-1:0] mtopi, stopi, mvip;
  logic [XLEN-1:0] m_top_pending, s_top_pending;
  assign m_top_pending = mip & mie & ~mideleg;
  assign s_top_pending = sip_view & sie_view;
  always_comb begin
    mtopi = '0;
    if (m_top_pending[13]) mtopi = XLEN'(32'h000D_0001);
    if (m_top_pending[5]) mtopi = XLEN'(32'h0005_0001);
    if (m_top_pending[1]) mtopi = XLEN'(32'h0001_0001);
    if (m_top_pending[9]) mtopi = XLEN'(32'h0009_0001);
    if (m_top_pending[7]) mtopi = XLEN'(32'h0007_0001);
    if (m_top_pending[3]) mtopi = XLEN'(32'h0003_0001);
    if (m_top_pending[11]) mtopi = XLEN'(32'h000B_0001);
    stopi = '0;
    if (s_top_pending[13]) stopi = XLEN'(32'h000D_0001);
    if (s_top_pending[5]) stopi = XLEN'(32'h0005_0001);
    if (s_top_pending[1]) stopi = XLEN'(32'h0001_0001);
    if (s_top_pending[9]) stopi = XLEN'(32'h0009_0001);
    mvip = '0;
    mvip[1] = mip_ssip;
    mvip[5] = !menvcfg_stce && mip_stip;
    mvip[9] = mip_seip;
  end

  logic [3:0][XLEN-1:0] mstateen, mstateen_new_value;
  // Each register has its own SE bit, including the zero-only S views.
  // The lower-privilege gates are used only by CSR allocation legality.
  assign o_stateen_blocked = {8{gate_priv_is_s || gate_priv_is_u}} &
      ~{mstateen[3][63], mstateen[2][63], mstateen[1][63], mstateen[0][63],
        mstateen[0][62], mstateen[0][60], mstateen[0][59], mstateen[0][58]};

  logic [8:0] miselect_q, siselect_q;
  logic [XLEN-1:0] miselect_new, siselect_new, mvip_new;
  logic [8:0] miselect_warl, siselect_warl;
  function automatic logic [3:0] imsic_select(input logic [8:0] sel);
    imsic_select = {sel == 9'h0C0, sel == 9'h080, sel == 9'h072, sel == 9'h070};
  endfunction
  function automatic logic ireg_illegal(input logic [8:0] sel);
    ireg_illegal = !(((sel >= 9'h030) && (sel <= 9'h03F) && !sel[0]) ||
        ((sel >= 9'h070) && (sel <= 9'h07F)) ||
        ((sel >= 9'h080) && (sel <= 9'h0FF) && !sel[0]));
  endfunction
  assign o_m_iselect = miselect_q[8] ? 8'b0 : miselect_q[7:0];
  assign o_s_iselect = siselect_q[8] ? 8'b0 : siselect_q[7:0];
  assign o_mireg_illegal = ireg_illegal(miselect_q);
  assign o_sireg_illegal = ireg_illegal(siselect_q) || o_stateen_blocked[2] ||
      (o_stateen_blocked[1] && (siselect_q >= 9'h030) && (siselect_q <= 9'h03F)) ||
      (o_stateen_blocked[0] && (siselect_q >= 9'h070) && (siselect_q <= 9'h0FF));
  // mvien is read-only zero; Smstateen controls S-mode file access.
  assign o_stopei_illegal = o_stateen_blocked[0];

  // RV64 IMAFDC + B + S + U, with independent V and X bits. The custom
  // mperf* extension is present only when the profiling state is built.
  // The zero-only CSR stubs and standard HPM counters do not set X.
  // With RVY the base ISA is RVY, and misa.Y (bit 24) reads one.
  localparam logic [XLEN-1:0] MisaValue =
      XLEN'(64'h8000_0000_0014_112F) | (XLEN'(VECTOR && VECTOR_ADVERTISE) << 21) |
      (XLEN'(PerfCountersPresent) << 23) | (XLEN'(riscv_pkg::RVY) << 24);

  // Output CSRs for trap unit
  assign o_mstatus = mstatus;
  assign o_mie = mie;
  assign o_mtvec = mtvec;
  logic mtvec_traps_misaligned_q;
  assign o_mtvec_traps_misaligned = mtvec_traps_misaligned_q;
  assign o_mepc = mepc;
  assign o_stvec = stvec;
  assign o_sepc = sepc;

  assign o_mstatus_mie_direct = mstatus_mie;

  // ==========================================================================
  // CSR Write Data Calculation
  // ==========================================================================

  logic [XLEN-1:0] csr_current_value;
  logic [XLEN-1:0] csr_new_value;

  // Use the sstatus/sie/sip views as RMW bases so set/clear operations see
  // exactly the architecturally visible bits.
  always_comb begin
    csr_current_value = '0;
    unique case (i_csr_address)
      // F extension CSRs
      riscv_pkg::CsrFflags: csr_current_value = XLEN'({27'b0, fflags});
      riscv_pkg::CsrFrm: csr_current_value = XLEN'({29'b0, frm});
      riscv_pkg::CsrFcsr: csr_current_value = fcsr;
      // Machine-mode CSRs
      riscv_pkg::CsrMstatus: csr_current_value = mstatus;
      riscv_pkg::CsrMedeleg: csr_current_value = XLEN'(medeleg_q);
      riscv_pkg::CsrMideleg: csr_current_value = mideleg;
      riscv_pkg::CsrMie: csr_current_value = mie;
      riscv_pkg::CsrMtvec: csr_current_value = mtvec;
      riscv_pkg::CsrMcounteren: csr_current_value = XLEN'(mcounteren_q);
      riscv_pkg::CsrMcountinhibit: csr_current_value = mcountinhibit_value;
      // The machine counter aliases are writable: their RMW base is the
      // live counter so csrrs/csrrc compose over the current value.
      riscv_pkg::CsrMcycle: csr_current_value = cycle_counter[XLEN-1:0];
      riscv_pkg::CsrMinstret: csr_current_value = instret_counter[XLEN-1:0];
      riscv_pkg::CsrMhpmcounter3: csr_current_value = mhpmcounter[3-HpmFirst][XLEN-1:0];
      riscv_pkg::CsrMhpmcounter4: csr_current_value = mhpmcounter[4-HpmFirst][XLEN-1:0];
      riscv_pkg::CsrMhpmcounter5: csr_current_value = mhpmcounter[5-HpmFirst][XLEN-1:0];
      riscv_pkg::CsrMhpmcounter6: csr_current_value = mhpmcounter[6-HpmFirst][XLEN-1:0];
      riscv_pkg::CsrMhpmcounter7: csr_current_value = mhpmcounter[7-HpmFirst][XLEN-1:0];
      riscv_pkg::CsrMhpmcounter8: csr_current_value = mhpmcounter[8-HpmFirst][XLEN-1:0];
      riscv_pkg::CsrMhpmcounter9: csr_current_value = mhpmcounter[9-HpmFirst][XLEN-1:0];
      riscv_pkg::CsrMhpmcounter10: csr_current_value = mhpmcounter[10-HpmFirst][XLEN-1:0];
      riscv_pkg::CsrMhpmevent3: csr_current_value = mhpmevent[3-HpmFirst][XLEN-1:0];
      riscv_pkg::CsrMhpmevent4: csr_current_value = mhpmevent[4-HpmFirst][XLEN-1:0];
      riscv_pkg::CsrMhpmevent5: csr_current_value = mhpmevent[5-HpmFirst][XLEN-1:0];
      riscv_pkg::CsrMhpmevent6: csr_current_value = mhpmevent[6-HpmFirst][XLEN-1:0];
      riscv_pkg::CsrMhpmevent7: csr_current_value = mhpmevent[7-HpmFirst][XLEN-1:0];
      riscv_pkg::CsrMhpmevent8: csr_current_value = mhpmevent[8-HpmFirst][XLEN-1:0];
      riscv_pkg::CsrMhpmevent9: csr_current_value = mhpmevent[9-HpmFirst][XLEN-1:0];
      riscv_pkg::CsrMhpmevent10: csr_current_value = mhpmevent[10-HpmFirst][XLEN-1:0];
      riscv_pkg::CsrMscratch: csr_current_value = mscratch;
      riscv_pkg::CsrMepc: csr_current_value = mepc;
      riscv_pkg::CsrMcause: csr_current_value = mcause;
      riscv_pkg::CsrMtval: csr_current_value = mtval;
      riscv_pkg::CsrMip: csr_current_value = mip;
      riscv_pkg::CsrMiselect: csr_current_value = XLEN'(miselect_q);
      riscv_pkg::CsrSiselect: csr_current_value = XLEN'(siselect_q);
      riscv_pkg::CsrMvip: csr_current_value = mvip;
      // Supervisor CSRs (views and dedicated registers)
      riscv_pkg::CsrSstatus: csr_current_value = sstatus;
      riscv_pkg::CsrSie: csr_current_value = sie_view;
      riscv_pkg::CsrSip: csr_current_value = sip_view;
      riscv_pkg::CsrStvec: csr_current_value = stvec;
      riscv_pkg::CsrScounteren: csr_current_value = XLEN'(scounteren_q);
      riscv_pkg::CsrSenvcfg: csr_current_value = senvcfg;
      riscv_pkg::CsrSscratch: csr_current_value = sscratch;
      riscv_pkg::CsrSepc: csr_current_value = sepc;
      riscv_pkg::CsrScause: csr_current_value = scause;
      riscv_pkg::CsrStval: csr_current_value = stval;
      riscv_pkg::CsrSatp: csr_current_value = satp;
      riscv_pkg::CsrMenvcfg: csr_current_value = menvcfg;
      riscv_pkg::CsrMstateen0: csr_current_value = mstateen[0];
      riscv_pkg::CsrMstateen1: csr_current_value = mstateen[1];
      riscv_pkg::CsrMstateen2: csr_current_value = mstateen[2];
      riscv_pkg::CsrMstateen3: csr_current_value = mstateen[3];
      riscv_pkg::CsrStimecmp: csr_current_value = stimecmp;
      riscv_pkg::CsrMperfSel: csr_current_value = perf_counter_select;
      // Debug Mode CSRs
      riscv_pkg::CsrDcsr: csr_current_value = dcsr;
      riscv_pkg::CsrDpc: csr_current_value = dpc;
      riscv_pkg::CsrDscratch0: csr_current_value = dscratch0;
      riscv_pkg::CsrDscratch1: csr_current_value = dscratch1;
      riscv_pkg::CsrDdata: csr_current_value = XLEN'(i_dbg_data);
      default: csr_current_value = '0;
    endcase
  end

  // Dispatch sets op[1:0]=0 for set/clear with rs1/uimm field zero. These
  // pure reads still reach most write paths with the unchanged RMW base.
  // Counter writes and mperfctl separately require write intent.
  //
  // For mip RMW (privileged spec, mip.SEIP note), use the software SEIP/STIP
  // bits alone. Readback also includes the external SEIP line or Sstc compare; using
  // that readback would latch a transient pending signal into software state.
  logic [XLEN-1:0] csr_rmw_base;
  always_comb begin
    csr_rmw_base = csr_current_value;
    if (i_csr_address == riscv_pkg::CsrMip) begin
      csr_rmw_base[riscv_pkg::MieSeiBit] = mip_seip;
      csr_rmw_base[riscv_pkg::MieStiBit] = mip_stip;
    end
  end
  always_comb begin
    csr_new_value = csr_rmw_base;
    unique case (i_csr_op)
      riscv_pkg::CSR_RW, riscv_pkg::CSR_RWI: csr_new_value = i_csr_write_data;
      riscv_pkg::CSR_RS, riscv_pkg::CSR_RSI: csr_new_value = csr_rmw_base | i_csr_write_data;
      riscv_pkg::CSR_RC, riscv_pkg::CSR_RCI: csr_new_value = csr_rmw_base & ~i_csr_write_data;
      default:                               csr_new_value = csr_rmw_base;
    endcase
  end

  // Local mtvec RMW, for timing. On an mtvec access, both generic bases
  // equal mtvec; only mip substitutes software pending bits.
  logic [XLEN-1:0] mtvec_new_value;
  always_comb begin
    unique case (i_csr_op)
      riscv_pkg::CSR_RW, riscv_pkg::CSR_RWI: mtvec_new_value = i_csr_write_data;
      riscv_pkg::CSR_RS, riscv_pkg::CSR_RSI: mtvec_new_value = mtvec | i_csr_write_data;
      riscv_pkg::CSR_RC, riscv_pkg::CSR_RCI: mtvec_new_value = mtvec & ~i_csr_write_data;
      default:                               mtvec_new_value = mtvec;
    endcase
  end

  // Local RMW copies use each CSR's register or masked view, for timing.
  // They must equal csr_new_value when their address is selected.
  // Shared masks implement new = (base & keep) | set from funct3[1:0]:
  //   01 writes data; 10 sets data bits; 11 clears data bits; 00 retains all.
  (* keep = "true" *) logic [XLEN-1:0] csr_rmw_keep, csr_rmw_set;
  always_comb begin
    unique case (i_csr_op[1:0])
      2'b01: begin
        csr_rmw_keep = '0;
        csr_rmw_set  = i_csr_write_data;
      end
      2'b10: begin
        csr_rmw_keep = '1;
        csr_rmw_set  = i_csr_write_data;
      end
      2'b11: begin
        csr_rmw_keep = ~i_csr_write_data;
        csr_rmw_set  = '0;
      end
      default: begin
        csr_rmw_keep = '1;
        csr_rmw_set  = '0;
      end
    endcase
  end
  // Separate copies for the HPM counters and selectors: their sixteen writers
  // would otherwise add to the fanout of the shared masks, which the AIA select
  // registers also read. p_csr_local_rmw_matches_generic checks every HPM result.
  (* keep = "true" *) logic [XLEN-1:0] hpm_rmw_keep, hpm_rmw_set;
  always_comb begin
    unique case (i_csr_op[1:0])
      2'b01: begin
        hpm_rmw_keep = '0;
        hpm_rmw_set  = i_csr_write_data;
      end
      2'b10: begin
        hpm_rmw_keep = '1;
        hpm_rmw_set  = i_csr_write_data;
      end
      2'b11: begin
        hpm_rmw_keep = ~i_csr_write_data;
        hpm_rmw_set  = '0;
      end
      default: begin
        hpm_rmw_keep = '1;
        hpm_rmw_set  = '0;
      end
    endcase
  end
  function automatic logic [XLEN-1:0] zicsr_rmw(
      input logic [XLEN-1:0] keep, input logic [XLEN-1:0] set, input logic [XLEN-1:0] base);
    zicsr_rmw = (base & keep) | set;
  endfunction
  logic [XLEN-1:0] mip_rmw_base;
  always_comb begin
    mip_rmw_base = mip;
    mip_rmw_base[riscv_pkg::MieSeiBit] = mip_seip;
    mip_rmw_base[riscv_pkg::MieStiBit] = mip_stip;
  end
  logic [XLEN-1:0] fflags_new_value, frm_new_value, fcsr_new_value;
  logic [XLEN-1:0] mstatus_new_value, sstatus_new_value, mie_new_value, sie_new_value;
  logic [XLEN-1:0] mcounteren_new_value, mcountinhibit_new_value;
  logic [XLEN-1:0] mcycle_new_value, minstret_new_value;
  logic [NumHpm-1:0][XLEN-1:0] mhpmcounter_new_value, mhpmevent_new_value;
  logic [XLEN-1:0] mscratch_new_value, mepc_new_value, mcause_new_value, mtval_new_value;
  logic [XLEN-1:0] medeleg_new_value, mideleg_new_value, mip_new_value, sip_new_value;
  logic [XLEN-1:0] stvec_new_value, scounteren_new_value, sscratch_new_value;
  logic [XLEN-1:0] sepc_new_value, scause_new_value, stval_new_value, satp_new_value;
  logic [XLEN-1:0] menvcfg_new_value, senvcfg_new_value, stimecmp_new_value;
  logic [XLEN-1:0] mperfsel_new_value, mperfctl_new_value;
  logic [XLEN-1:0] dcsr_new_value, dpc_new_value, dscratch0_new_value, dscratch1_new_value;
  logic [XLEN-1:0] ddata_new_value;
  logic storage_csr_write;
  for (genvar se = 0; se < 4; se++) begin : gen_mstateen
    localparam logic [XLEN-1:0] Mask =
        se == 0 ? XLEN'(riscv_pkg::Mstateen0Mask) |
            (XLEN'(riscv_pkg::RVY) << riscv_pkg::StateenTidcBit) : XLEN'(riscv_pkg::MstateenMask);
    assign mstateen_new_value[se] = zicsr_rmw(csr_rmw_keep, csr_rmw_set, mstateen[se]);
    always_ff @(posedge i_clk) begin
      if (i_rst) mstateen[se] <= '0;
      else if (storage_csr_write && (i_csr_address == (riscv_pkg::CsrMstateen0 + 12'(se))))
        mstateen[se] <= mstateen_new_value[se] & Mask;
    end
  end
  // RVY: mstateen0.TIDC is in the mask above; sstateen0.TIDC, the only
  // sstateen bit with storage, is here. While mstateen0.TIDC is zero it
  // reads zero and a write stores zero. Below M, stidc and utidc need
  // mstateen0.TIDC, and utidc in U-mode also needs sstateen0.TIDC.
  logic rvy_sstateen0_tidc;
  if (riscv_pkg::RVY) begin : gen_rvy_tidc_stateen
    logic sstateen0_tidc_q;
    logic [XLEN-1:0] sstateen0_new_value;
    assign sstateen0_new_value = zicsr_rmw(
        csr_rmw_keep, csr_rmw_set, XLEN'(rvy_sstateen0_tidc) << riscv_pkg::StateenTidcBit);
    always_ff @(posedge i_clk) begin
      if (i_rst) sstateen0_tidc_q <= 1'b0;
      else if (storage_csr_write && (i_csr_address == riscv_pkg::CsrSstateen0))
        sstateen0_tidc_q <= sstateen0_new_value[riscv_pkg::StateenTidcBit] &&
            mstateen[0][riscv_pkg::StateenTidcBit];
    end
    assign rvy_sstateen0_tidc = sstateen0_tidc_q && mstateen[0][riscv_pkg::StateenTidcBit];
    assign o_rvy_tidc_blocked[0] = (gate_priv_is_s || gate_priv_is_u) &&
        !mstateen[0][riscv_pkg::StateenTidcBit];
    assign o_rvy_tidc_blocked[1] = o_rvy_tidc_blocked[0] ||
        (gate_priv_is_u && !rvy_sstateen0_tidc);
  end else begin : gen_no_rvy_tidc_stateen
    assign rvy_sstateen0_tidc = 1'b0;
    assign o_rvy_tidc_blocked = '0;
  end
  assign miselect_new = zicsr_rmw(csr_rmw_keep, csr_rmw_set, XLEN'(miselect_q));
  assign siselect_new = zicsr_rmw(csr_rmw_keep, csr_rmw_set, XLEN'(siselect_q));
  assign miselect_warl = (|miselect_new[XLEN-1:9]) ? 9'h1FF : miselect_new[8:0];
  assign siselect_warl = (|siselect_new[XLEN-1:9]) ? 9'h1FF : siselect_new[8:0];
  assign mvip_new = zicsr_rmw(csr_rmw_keep, csr_rmw_set, mvip);
  assign o_ireg_keep = csr_rmw_keep;
  assign o_ireg_set = csr_rmw_set;
  logic csr_write_intent;
  logic vec_csr_write;
  assign o_m_ireg_we = storage_csr_write && csr_write_intent &&
      (i_csr_address == riscv_pkg::CsrMireg) && !o_mireg_illegal;
  assign o_s_ireg_we = storage_csr_write && csr_write_intent &&
      (i_csr_address == riscv_pkg::CsrSireg) && !o_sireg_illegal;
  assign o_m_topei_claim = storage_csr_write && csr_write_intent &&
      (i_csr_address == riscv_pkg::CsrMtopei);
  assign o_s_topei_claim = storage_csr_write && csr_write_intent &&
      (i_csr_address == riscv_pkg::CsrStopei);

  assign fflags_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, XLEN'({27'b0, fflags}));
  assign frm_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, XLEN'({29'b0, frm}));
  assign fcsr_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, fcsr);
  assign mstatus_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, mstatus);
  assign sstatus_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, sstatus);
  assign mie_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, mie);
  assign sie_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, sie_view);
  assign mcounteren_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, XLEN'(mcounteren_q));
  assign mcountinhibit_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, mcountinhibit_value);
  assign mcycle_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, cycle_counter[XLEN-1:0]);
  assign minstret_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, instret_counter[XLEN-1:0]);
  always_comb begin
    for (int k = 0; k < int'(NumHpm); k++) begin
      mhpmcounter_new_value[k] = zicsr_rmw(hpm_rmw_keep, hpm_rmw_set, mhpmcounter[k][XLEN-1:0]);
      mhpmevent_new_value[k]   = zicsr_rmw(hpm_rmw_keep, hpm_rmw_set, mhpmevent[k][XLEN-1:0]);
    end
  end
  assign mscratch_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, mscratch);
  assign mepc_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, mepc);
  assign mcause_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, mcause);
  assign mtval_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, mtval);
  assign medeleg_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, XLEN'(medeleg_q));
  assign mideleg_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, mideleg);
  assign mip_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, mip_rmw_base);
  assign sip_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, sip_view);
  assign stvec_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, stvec);
  assign scounteren_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, XLEN'(scounteren_q));
  assign sscratch_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, sscratch);
  assign sepc_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, sepc);
  assign scause_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, scause);
  assign stval_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, stval);
  assign satp_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, satp);
  assign menvcfg_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, menvcfg);
  assign senvcfg_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, senvcfg);

  // Zyhybrid: menvcfg.Y and senvcfg.Y are stored and reset to zero, and
  // the effective Y enable follows from them (riscv-priv-integration.adoc,
  // "Y Enable"): M-mode and Debug Mode always, S-mode with menvcfg.Y, U-mode
  // with both. A write never changes the enable of the privilege it runs
  // at: menvcfg is written in M-mode and senvcfg in S-mode or above, and
  // neither bit gates its own writer's privilege. So the enable changes only
  // with the privilege or Debug Mode, at a trap, an xRET or a Debug Mode
  // transition, each of which flushes.
  if (riscv_pkg::RVYHybrid) begin : gen_rvy_hybrid_envcfg_y
    logic menvcfg_y_q, senvcfg_y_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        menvcfg_y_q <= 1'b0;
        senvcfg_y_q <= 1'b0;
      end else if (storage_csr_write && (i_csr_address == riscv_pkg::CsrMenvcfg)) begin
        menvcfg_y_q <= menvcfg_new_value[riscv_pkg::EnvcfgYBit];
      end else if (storage_csr_write && (i_csr_address == riscv_pkg::CsrSenvcfg)) begin
        senvcfg_y_q <= senvcfg_new_value[riscv_pkg::EnvcfgYBit];
      end
    end
    assign menvcfg_y = menvcfg_y_q;
    assign senvcfg_y = senvcfg_y_q;
`ifdef FROST_RVY_HYBRID
    assign o_rvy_y_enabled = debug_mode_q || (priv_q == riscv_pkg::PrivM) ||
        (gate_priv_is_s && menvcfg_y_q) || (gate_priv_is_u && menvcfg_y_q && senvcfg_y_q);
`endif
  end else begin : gen_rvy_envcfg_y
    assign menvcfg_y = riscv_pkg::RVY;
    assign senvcfg_y = riscv_pkg::RVY;
  end
  assign stimecmp_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, stimecmp);
  assign mperfsel_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, perf_counter_select);
  // mperfctl reads 0, so its base is 0.
  assign mperfctl_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, '0);
  assign dcsr_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, dcsr);
  assign dpc_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, dpc);
  assign dscratch0_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, dscratch0);
  assign dscratch1_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, dscratch1);
  assign ddata_new_value = zicsr_rmw(csr_rmw_keep, csr_rmw_set, XLEN'(i_dbg_data));

`ifndef SYNTHESIS
  // The local mtvec RMW must equal the generic result when mtvec is
  // addressed, even without a commit. Simulation excludes unknown inputs;
  // the two-state formal check needs only the address condition.
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
`ifdef FORMAL
    if (i_csr_address == riscv_pkg::CsrMtvec) begin
      p_mtvec_local_rmw_matches_generic : assert (mtvec_new_value == csr_new_value);
    end
`else
    if (!$isunknown(
            {i_csr_address, i_csr_op, i_csr_write_data, mtvec, csr_new_value, mtvec_new_value}
        ) && (i_csr_address == riscv_pkg::CsrMtvec)) begin
      p_mtvec_local_rmw_matches_generic : assert (mtvec_new_value == csr_new_value);
    end
`endif
  end

  // The same check for every other local copy: under each CSR's address its
  // copy equals csr_new_value.
  logic [XLEN-1:0] csr_local_new_value;
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    case (i_csr_address)
      riscv_pkg::CsrFflags: csr_local_new_value = fflags_new_value;
      riscv_pkg::CsrFrm: csr_local_new_value = frm_new_value;
      riscv_pkg::CsrFcsr: csr_local_new_value = fcsr_new_value;
      riscv_pkg::CsrMstatus: csr_local_new_value = mstatus_new_value;
      riscv_pkg::CsrSstatus: csr_local_new_value = sstatus_new_value;
      riscv_pkg::CsrMie: csr_local_new_value = mie_new_value;
      riscv_pkg::CsrSie: csr_local_new_value = sie_new_value;
      riscv_pkg::CsrMcounteren: csr_local_new_value = mcounteren_new_value;
      riscv_pkg::CsrMcountinhibit: csr_local_new_value = mcountinhibit_new_value;
      riscv_pkg::CsrMcycle: csr_local_new_value = mcycle_new_value;
      riscv_pkg::CsrMinstret: csr_local_new_value = minstret_new_value;
      riscv_pkg::CsrMhpmcounter3: csr_local_new_value = mhpmcounter_new_value[3-HpmFirst];
      riscv_pkg::CsrMhpmcounter4: csr_local_new_value = mhpmcounter_new_value[4-HpmFirst];
      riscv_pkg::CsrMhpmcounter5: csr_local_new_value = mhpmcounter_new_value[5-HpmFirst];
      riscv_pkg::CsrMhpmcounter6: csr_local_new_value = mhpmcounter_new_value[6-HpmFirst];
      riscv_pkg::CsrMhpmcounter7: csr_local_new_value = mhpmcounter_new_value[7-HpmFirst];
      riscv_pkg::CsrMhpmcounter8: csr_local_new_value = mhpmcounter_new_value[8-HpmFirst];
      riscv_pkg::CsrMhpmcounter9: csr_local_new_value = mhpmcounter_new_value[9-HpmFirst];
      riscv_pkg::CsrMhpmcounter10: csr_local_new_value = mhpmcounter_new_value[10-HpmFirst];
      riscv_pkg::CsrMhpmevent3: csr_local_new_value = mhpmevent_new_value[3-HpmFirst];
      riscv_pkg::CsrMhpmevent4: csr_local_new_value = mhpmevent_new_value[4-HpmFirst];
      riscv_pkg::CsrMhpmevent5: csr_local_new_value = mhpmevent_new_value[5-HpmFirst];
      riscv_pkg::CsrMhpmevent6: csr_local_new_value = mhpmevent_new_value[6-HpmFirst];
      riscv_pkg::CsrMhpmevent7: csr_local_new_value = mhpmevent_new_value[7-HpmFirst];
      riscv_pkg::CsrMhpmevent8: csr_local_new_value = mhpmevent_new_value[8-HpmFirst];
      riscv_pkg::CsrMhpmevent9: csr_local_new_value = mhpmevent_new_value[9-HpmFirst];
      riscv_pkg::CsrMhpmevent10: csr_local_new_value = mhpmevent_new_value[10-HpmFirst];
      riscv_pkg::CsrMscratch: csr_local_new_value = mscratch_new_value;
      riscv_pkg::CsrMepc: csr_local_new_value = mepc_new_value;
      riscv_pkg::CsrMcause: csr_local_new_value = mcause_new_value;
      riscv_pkg::CsrMtval: csr_local_new_value = mtval_new_value;
      riscv_pkg::CsrMedeleg: csr_local_new_value = medeleg_new_value;
      riscv_pkg::CsrMideleg: csr_local_new_value = mideleg_new_value;
      riscv_pkg::CsrMip: csr_local_new_value = mip_new_value;
      riscv_pkg::CsrMvip: csr_local_new_value = mvip_new;
      riscv_pkg::CsrMiselect: csr_local_new_value = miselect_new;
      riscv_pkg::CsrSiselect: csr_local_new_value = siselect_new;
      riscv_pkg::CsrSip: csr_local_new_value = sip_new_value;
      riscv_pkg::CsrStvec: csr_local_new_value = stvec_new_value;
      riscv_pkg::CsrScounteren: csr_local_new_value = scounteren_new_value;
      riscv_pkg::CsrSenvcfg: csr_local_new_value = senvcfg_new_value;
      riscv_pkg::CsrSscratch: csr_local_new_value = sscratch_new_value;
      riscv_pkg::CsrSepc: csr_local_new_value = sepc_new_value;
      riscv_pkg::CsrScause: csr_local_new_value = scause_new_value;
      riscv_pkg::CsrStval: csr_local_new_value = stval_new_value;
      riscv_pkg::CsrSatp: csr_local_new_value = satp_new_value;
      riscv_pkg::CsrMenvcfg: csr_local_new_value = menvcfg_new_value;
      riscv_pkg::CsrMstateen0: csr_local_new_value = mstateen_new_value[0];
      riscv_pkg::CsrMstateen1: csr_local_new_value = mstateen_new_value[1];
      riscv_pkg::CsrMstateen2: csr_local_new_value = mstateen_new_value[2];
      riscv_pkg::CsrMstateen3: csr_local_new_value = mstateen_new_value[3];
      riscv_pkg::CsrStimecmp: csr_local_new_value = stimecmp_new_value;
      riscv_pkg::CsrMperfSel: csr_local_new_value = mperfsel_new_value;
      riscv_pkg::CsrMperfCtl: csr_local_new_value = mperfctl_new_value;
      riscv_pkg::CsrDcsr: csr_local_new_value = dcsr_new_value;
      riscv_pkg::CsrDpc: csr_local_new_value = dpc_new_value;
      riscv_pkg::CsrDscratch0: csr_local_new_value = dscratch0_new_value;
      riscv_pkg::CsrDscratch1: csr_local_new_value = dscratch1_new_value;
      riscv_pkg::CsrDdata: csr_local_new_value = ddata_new_value;
      default: csr_local_new_value = csr_new_value;
    endcase
`ifdef FORMAL
    p_csr_local_rmw_matches_generic : assert (csr_local_new_value == csr_new_value);
`else
    if (!$isunknown(
            {i_csr_address, i_csr_op, i_csr_write_data, csr_new_value, csr_local_new_value}
        )) begin
      p_csr_local_rmw_matches_generic : assert (csr_local_new_value == csr_new_value);
    end
`endif
  end
`endif

  // ==========================================================================
  // Cycle Counter
  // ==========================================================================
  // Counter writes require CSR commit enables and Zicsr write intent.
  // A pure read must not overwrite the counter and swallow its increment.
  // Intent comes from the rs1/uimm encoding, even when its value is zero:
  // dispatch clears op[1:0] only for set/clear with a zero register/immediate
  // field. Generic M/S trap entry takes priority unless the parameter
  // guarantees exclusion.
  logic csr_counter_write;
  logic mcycle_write;
  logic minstret_write;
  assign csr_write_intent = (i_csr_op[1:0] != 2'b00);
  assign csr_counter_write = i_csr_write_enable && i_csr_read_enable &&
      csr_write_intent &&
      (COMMIT_EXCLUDES_CONTROL_TAKE || !(i_trap_save_m || i_trap_save_s));
  assign mcycle_write = csr_counter_write && (i_csr_address == riscv_pkg::CsrMcycle);
  assign minstret_write = csr_counter_write && (i_csr_address == riscv_pkg::CsrMinstret);

  // mcountinhibit.CY stops cycle increments; writes replace the increment.
  // Keep the increment separate from write selection, for timing.
  (* keep = "true" *) logic [63:0] cycle_counter_incremented;
  assign cycle_counter_incremented = cycle_counter + 64'd1;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      cycle_counter <= 64'd0;
    end else if (mcycle_write) begin
      cycle_counter <= mcycle_new_value;
    end else if (!mcountinhibit_cy) begin
      cycle_counter <= cycle_counter_incremented;
    end
  end

  // ==========================================================================
  // Instructions Retired Counter
  // ==========================================================================
  // Stage the retire count for timing. At cycle T, instret_counter includes
  // input counts through T-2. Serialized CSR reads cannot observe the delay:
  //   C:   the last older instruction commits on the ROB's commit_en.
  //   C+1: commit_actions computes its count from the registered commit bus;
  //        the CSR reaches the head and starts its serialized handshake.
  //   C+2: the count is staged; the earliest csr_done_ack permits CSR commit.
  //   C+3: the count reaches instret_counter as the registered CSR commit
  //        reads it.
  // Stalls add margin. The reading instruction is not included. xRET, WFI
  // taken over by a trap, FENCE.I, and SFENCE.VMA supply their counts one
  // cycle after retirement; refetch keeps later readers beyond this delay.
  //
  // mcountinhibit.IR stages zero. The write setting IR still counts itself:
  // its count stages before IR changes and accumulates one edge later.
  // A minstret write replaces the accumulator and stages zero for its own
  // retirement, as Zicsr requires. CSR commits are single-wide, and the
  // handshake leaves the previous staged count zero at the write edge.
  // Thus the next instruction after csrw minstret, V reads exactly V.
  logic [ 1:0] instruction_retired_count_q;
  // Select writes after the addition, for timing. This preserves
  // (w ? V : C) + (w ? 0 : Q) == w ? V : C + Q.
  (* keep = "true" *)logic [63:0] instret_counter_accumulated;
  assign instret_counter_accumulated = instret_counter + 64'(instruction_retired_count_q);

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      instruction_retired_count_q <= 2'd0;
      instret_counter <= 64'd0;
    end else begin
      instruction_retired_count_q <= (mcountinhibit_ir || minstret_write) ? 2'd0 :
                                     i_instruction_retired_count;
      instret_counter <= minstret_write ? minstret_new_value : instret_counter_accumulated;
    end
  end

  // ==========================================================================
  // Hardware Performance Counters (mhpmcounter3..10, Sscofpmf)
  // ==========================================================================
  // Event inputs by counter number: 3 retired branches, 4 retired
  // mispredictions, 5 L1 ITLB misses, 6 DMMU walk requests (L1 DTLB misses the S1
  // cache did not answer), 7 L1D misses, 8 SQ-full
  // stall cycles, 9 cycles, 10 retired instructions (the minstret count).
  // Counters 4, 7 and 8 switch to their translation event and counters 3, 5
  // and 6 to their cache refill event when hpm_alt is set. hpm_perf selects
  // the registered profiling event pulse instead, on any counter.
  // Event 0x2f observes the architectural update locally. Use the saved
  // cause and instruction, never the ROB decode or its combinational trap
  // value. Detect the VS edge against the old value on that same update.
  function automatic logic vector_trap(input logic [XLEN-1:0] cause,
                                       input logic [XLEN-1:0] tval);
    vector_trap = cause == riscv_pkg::ExcIllegalInstr &&
        (tval[6:0] == riscv_pkg::OPC_OP_V || tval[6:0] == riscv_pkg::OPC_OP_VE ||
         riscv_pkg::is_vector_mem(tval[6:0], tval[14:12]));
  endfunction
  logic [15:0] vec_events;
  if (VECTOR) begin : gen_vec_events
    logic save_m_q, save_s_q, config_q, context_q, event_q;
    logic [1:0] vs_q;
    always_ff @(posedge i_clk) begin
      save_m_q <= !i_rst && i_trap_save_m;
      save_s_q <= !i_rst && i_trap_save_s;
      config_q <= !i_rst && (i_vcfg_commit.valid ||
          (vec_csr_write && i_csr_address == riscv_pkg::CsrVstart));
      vs_q <= i_rst ? FsOff : mstatus_vs;
      context_q <= !i_rst && (config_q || (save_m_q && vector_trap(mcause, mtval)) ||
          (save_s_q && vector_trap(scause, stval)) ||
          (vs_q == FsOff && mstatus_vs == FsInitial) || (vs_q != FsDirty && vs_dirty));
      event_q <= !i_rst && context_q;
    end
    assign vec_events = {event_q, i_vec_pmu_pulse[14:0]};
`ifdef CSR_SSCOFPMF_PROOF
    logic f_context_valid = 1'b0;
    logic f_context_expected;
    // Decode both saved instructions independently of vector_trap.
    wire f_m_vec = mtval[6:0] == 7'h57 || mtval[6:0] == 7'h77 ||
        ((mtval[6:0] == 7'h07 || mtval[6:0] == 7'h27) &&
         (mtval[14:12] == 0 || mtval[14:12] >= 5));
    wire f_s_vec = stval[6:0] == 7'h57 || stval[6:0] == 7'h77 ||
        ((stval[6:0] == 7'h07 || stval[6:0] == 7'h27) &&
         (stval[14:12] == 0 || stval[14:12] >= 5));
    always @(posedge i_clk) begin
      f_context_valid <= !i_rst;
      f_context_expected <= config_q || (save_m_q && mcause == 2 && f_m_vec) ||
          (save_s_q && scause == 2 && f_s_vec) || (vs_q == FsOff && mstatus_vs == FsInitial) ||
          (vs_q != FsDirty && mstatus_vs == FsDirty);
      if (f_context_valid && !i_rst) begin
        assert (vec_events[14:0] == i_vec_pmu_pulse[14:0]);
        assert ({save_m_q, save_s_q} == $past({i_trap_save_m, i_trap_save_s}));
        assert (vs_q == $past(mstatus_vs));
        assert (config_q == $past(i_vcfg_commit.valid ||
            (vec_csr_write && i_csr_address == riscv_pkg::CsrVstart)));
        assert (context_q == f_context_expected);
        assert (vec_events[15] == $past(context_q));
      end
    end
`endif
  end else begin : gen_no_vec_events
    assign vec_events = '0;
  end
  logic [NumHpm-1:0] hpm_perf_valid_q;
  logic [NumHpm-1:0][1:0] hpm_event_count, hpm_fixed_count;
  always_comb begin
    for (int k = 0; k < int'(NumHpm); k++) begin
      hpm_event_count[k] = hpm_perf[k] ?
          {1'b0, hpm_perf_valid_q[k] && i_hpm_perf_event[k]} :
          hpm_vec[k] ? {1'b0, vec_events[hpm_vec_idx[k]]} : hpm_fixed_count[k];
    end
  end
  assign hpm_fixed_count[3-HpmFirst] = hpm_alt[3-HpmFirst] ?
      {1'b0, i_l1i_refill} : i_branch_retired_count;
  assign hpm_fixed_count[4-HpmFirst]  = hpm_alt[4-HpmFirst] ?
      {1'b0, csr_translation_flush_req_q} : i_branch_mispredict_count;
  assign hpm_fixed_count[5-HpmFirst] = {
    1'b0, hpm_alt[5-HpmFirst] ? i_l2_prefetch_miss : i_itlb_miss
  };
  assign hpm_fixed_count[6-HpmFirst] = {1'b0, hpm_alt[6-HpmFirst] ? i_l2_demand_miss : i_dtlb_miss};
  assign hpm_fixed_count[7-HpmFirst] = {
    1'b0, hpm_alt[7-HpmFirst] ? i_sfence_tlb_flush : i_l1d_miss
  };
  assign hpm_fixed_count[8-HpmFirst] = {1'b0, hpm_alt[8-HpmFirst] ? i_walk_busy : i_sq_full_stall};
  assign hpm_fixed_count[9-HpmFirst] = 2'd1;
  assign hpm_fixed_count[10-HpmFirst] = i_instruction_retired_count;

  // Privilege attribution for the xINH bits. Retirement counts (3, 4, 10)
  // arrive one cycle after retirement: from the registered commit bus, and
  // for xRET, taken-over WFI, FENCE.I and SFENCE.VMA one cycle after their
  // retirement. retire_priv_q holds the privilege of that retirement cycle.
  // Privilege changes only on a trap or xRET take, which flushes younger
  // instructions, so every instruction retires in the privilege it executed
  // in. Non-vector cycle events take the privilege when this module samples them,
  // including counter 3's L1I refill event; counter 4's registered
  // CSR-requested invalidate keeps the retirement timing.
  localparam logic [NumHpm-1:0] HpmRetireEvent = 8'b1000_0011;
  // Counters 9 and 10 have no alternate; 10 keeps the retirement timing.
  localparam logic [NumHpm-1:0] HpmAltRetireEvent = 8'b1000_0010;
  logic [1:0] retire_priv_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) retire_priv_q <= riscv_pkg::PrivM;
    else retire_priv_q <= priv_q;
  end

  // Edge e samples both the observation and priv_q (retire_priv_q).
  // Match the pulse register at e+1 and transport at e+2. Qualification
  // at e+3 thus always uses e's privilege, even across traps and xRET.
  logic [1:0] vec_priv_d2_q, vec_priv_d3_q;
  always_ff @(posedge i_clk) begin
    vec_priv_d2_q <= i_rst ? riscv_pkg::PrivM : retire_priv_q;
    vec_priv_d3_q <= i_rst ? riscv_pkg::PrivM : vec_priv_d2_q;
  end

  logic [NumHpm-1:0] mhpmcounter_write, mhpmevent_write, hpm_mode_inhibit;
  logic [NumHpm-1:0][1:0] hpm_event_priv;
  always_comb begin
    for (int k = 0; k < int'(NumHpm); k++) begin
      mhpmcounter_write[k] = csr_counter_write &&
          (i_csr_address == 12'(riscv_pkg::CsrMcycle + 12'(k + HpmFirst)));
      mhpmevent_write[k] = csr_counter_write &&
          (i_csr_address == 12'(riscv_pkg::CsrMcountinhibit + 12'(k + HpmFirst)));
      hpm_event_priv[k] = hpm_vec[k] ? vec_priv_d3_q : (!hpm_perf[k] &&
                           (hpm_alt[k] ? HpmAltRetireEvent[k] : HpmRetireEvent[k])) ?
          retire_priv_q : priv_q;
      hpm_mode_inhibit[k] =
          (hpm_minh[k] && (hpm_event_priv[k] == riscv_pkg::PrivM)) ||
          (hpm_sinh[k] && (hpm_event_priv[k] == riscv_pkg::PrivS)) ||
          (hpm_uinh[k] && (hpm_event_priv[k] == riscv_pkg::PrivU));
    end
  end

  // Selected, uninhibited event counts stage for one cycle, then add. A
  // counter write replaces the count and discards the staged increment.
  // Overflow is the carry out of the implemented 64 bits; it sets OF on the
  // wrapping edge, and with OF clear before that edge it raises a count
  // overflow request. The request registers once before it sets LCOFIP.
  // An mhpmevent write on the wrapping edge installs the written OF, while
  // the request still follows the OF value before the write.
  logic [NumHpm-1:0][ 1:0] hpm_count_q;
  (* keep = "true" *)logic [NumHpm-1:0][64:0] mhpmcounter_accumulated;
  logic [NumHpm-1:0] hpm_overflow, hpm_lcof_request;
  always_comb begin
    for (int k = 0; k < int'(NumHpm); k++) begin
      mhpmcounter_accumulated[k] = {1'b0, mhpmcounter[k]} + 65'(hpm_count_q[k]);
      hpm_overflow[k] = mhpmcounter_accumulated[k][64] && !mhpmcounter_write[k];
      hpm_lcof_request[k] = hpm_overflow[k] && !hpm_of[k];
    end
  end
  logic hpm_lcof_request_q;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      hpm_count_q <= '0;
      mhpmcounter <= '0;
      hpm_select <= '0;
      hpm_alt <= '0;
      hpm_vec <= '0;
      hpm_vec_idx <= '0;
      hpm_perf <= '0;
      hpm_perf_idx <= '0;
      hpm_perf_valid_q <= '0;
      hpm_of <= '0;
      hpm_minh <= '0;
      hpm_sinh <= '0;
      hpm_uinh <= '0;
      hpm_lcof_request_q <= 1'b0;
    end else begin
      for (int k = 0; k < int'(NumHpm); k++) begin
        // The aggregator registers a pulse using the pre-write index. Accept
        // it next cycle only if this counter already selected that profiling
        // event. Index zero also drives the mux while profiling is deselected.
        hpm_perf_valid_q[k] <= hpm_perf[k] &&
            (!mhpmevent_write[k] || (mhpmevent_new_value[k][7:0] == hpm_perf_idx[k]));
        hpm_count_q[k] <= (mcountinhibit_hpm[k] || mhpmcounter_write[k] || !hpm_select[k] ||
                           hpm_mode_inhibit[k]) ? 2'd0 : hpm_event_count[k];
        mhpmcounter[k] <= mhpmcounter_write[k] ? mhpmcounter_new_value[k] :
                                                 mhpmcounter_accumulated[k][63:0];
        if (mhpmevent_write[k]) begin
          hpm_select[k] <= (mhpmevent_new_value[k][riscv_pkg::MhpmeventSelectBits-1:0] ==
                            riscv_pkg::MhpmeventSelectBits'(k + HpmFirst)) ||
              ((HpmAltSelectors[8*k+:8] != 8'd0) &&
               (mhpmevent_new_value[k][riscv_pkg::MhpmeventSelectBits-1:0] ==
                riscv_pkg::MhpmeventSelectBits'(HpmAltSelectors[8*k+:8]))) ||
              hpm_vec_code(mhpmevent_new_value[k][55:0]) ||
              hpm_perf_code(mhpmevent_new_value[k][riscv_pkg::MhpmeventSelectBits-1:0]);
          hpm_vec[k] <= hpm_vec_code(mhpmevent_new_value[k][55:0]);
          hpm_vec_idx[k] <= mhpmevent_new_value[k][3:0];
          hpm_perf[k] <= hpm_perf_code(mhpmevent_new_value[k][riscv_pkg::MhpmeventSelectBits-1:0]);
          hpm_perf_idx[k] <=
              hpm_perf_code(mhpmevent_new_value[k][riscv_pkg::MhpmeventSelectBits-1:0]) ?
              mhpmevent_new_value[k][7:0] : 8'd0;
          hpm_alt[k] <= (HpmAltSelectors[8*k+:8] != 8'd0) &&
              (mhpmevent_new_value[k][riscv_pkg::MhpmeventSelectBits-1:0] ==
               riscv_pkg::MhpmeventSelectBits'(HpmAltSelectors[8*k+:8]));
          hpm_of[k] <= mhpmevent_new_value[k][riscv_pkg::MhpmeventOfBit];
          hpm_minh[k] <= mhpmevent_new_value[k][riscv_pkg::MhpmeventMinhBit];
          hpm_sinh[k] <= mhpmevent_new_value[k][riscv_pkg::MhpmeventSinhBit];
          hpm_uinh[k] <= mhpmevent_new_value[k][riscv_pkg::MhpmeventUinhBit];
        end else if (hpm_overflow[k]) begin
          hpm_of[k] <= 1'b1;
        end
      end
      hpm_lcof_request_q <= |hpm_lcof_request;
    end
  end

  // scountovf: OF bits 3..10 at their counter positions. M reads all of
  // them; S reads those enabled in mcounteren (U access is illegal, as the
  // ROB's S-level address check enforces).
  logic [XLEN-1:0] scountovf;
  logic [CounterMaskBits-1:0] scountovf_mask;
  assign scountovf_mask = (priv_q == riscv_pkg::PrivM) ? '1 : mcounteren_q;
  assign scountovf = XLEN'({hpm_of, 3'b000} & scountovf_mask);

  // ==========================================================================
  // F Extension CSR Updates (fflags, frm)
  // ==========================================================================
  // fflags accumulates flags; only fflags/fcsr CSR writes can clear them.
  // After a CSR write forwards pending FP flags, suppress the following
  // WB cycle so those flags are not replayed. A write without forwarding
  // leaves later FP flag accumulation enabled.

  logic fflags_suppress_forwarded_wb;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      fflags_suppress_forwarded_wb <= 1'b0;
    end else begin
      fflags_suppress_forwarded_wb <= i_csr_write_enable && i_csr_read_enable &&
                                      (i_csr_address == riscv_pkg::CsrFflags ||
                                       i_csr_address == riscv_pkg::CsrFcsr) &&
                                      (i_fp_flags_ma_valid || i_fp_flags_wb_valid);
    end
  end

  // Effective FP flags valid: accumulation is suppressed for one cycle after
  // a CSR write to fflags/fcsr whose read forwarded pending flags.
  logic fp_flags_valid_eff;
  logic vec_fp_flags_active;
  logic [4:0] accumulated_flags;
  assign vec_fp_flags_active = VECTOR && i_vec_fp_flags_valid;
  assign accumulated_flags = fflags |
      (fp_flags_valid_eff ? 5'(i_fp_flags) : 5'b0) |
      (vec_fp_flags_active ? i_vec_fp_flags : 5'b0);
  assign fp_flags_valid_eff = i_fp_flags_valid && ~fflags_suppress_forwarded_wb;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      fflags <= 5'b0;
      frm    <= 3'b0;  // Default: RNE (round to nearest, ties to even)
    end else begin
      // Priority: CSR write > FP flag accumulation
      if (i_csr_write_enable && i_csr_read_enable) begin
        unique case (i_csr_address)
          riscv_pkg::CsrFflags: fflags <= fflags_new_value[4:0];
          riscv_pkg::CsrFrm: begin
            frm <= frm_new_value[2:0];
            // frm is independent of flags and can meet vector completion.
            // Scalar FP flag completion is serialized before a CSR write.
            if (vec_fp_flags_active) fflags <= accumulated_flags;
          end
          riscv_pkg::CsrFcsr: begin
            fflags <= fcsr_new_value[4:0];
            frm    <= fcsr_new_value[7:5];
          end
          default: begin
            // The write targets a non-FP CSR, so flags still accumulate.
            if (fp_flags_valid_eff || vec_fp_flags_active) begin
              fflags <= accumulated_flags;
            end
          end
        endcase
      end else if (fp_flags_valid_eff || vec_fp_flags_active) begin
        fflags <= accumulated_flags;
      end
    end
  end

  // ==========================================================================
  // Machine-Mode CSR Updates - Next-State Logic
  // ==========================================================================

  // The CSR write arm comes first. With COMMIT_EXCLUDES_CONTROL_TAKE it wins
  // over a coincident take, so the write path carries no take; otherwise a
  // take suppresses the write. Among the takes, debug entry wins, then trap
  // entry, MRET, SRET, and DRET.
  logic status_csr_write;
  assign status_csr_write = i_csr_write_enable && i_csr_read_enable &&
      (COMMIT_EXCLUDES_CONTROL_TAKE ||
       !(i_trap_save_m || i_trap_save_s || i_trap_enter_d || i_mret_taken || i_sret_taken ||
         i_dret_taken));

  always_comb begin
    next_mstatus_mie = mstatus_mie;
    next_mstatus_mpie = mstatus_mpie;
    next_mstatus_mpp = mstatus_mpp;
    next_mstatus_mprv = mstatus_mprv;
    next_mstatus_fs = mstatus_fs;
    next_mstatus_sie = mstatus_sie;
    next_mstatus_spie = mstatus_spie;
    next_mstatus_spp = mstatus_spp;
    next_mstatus_sum = mstatus_sum;
    next_mstatus_mxr = mstatus_mxr;
    next_mstatus_tvm = mstatus_tvm;
    next_mstatus_tw = mstatus_tw;
    next_mstatus_tsr = mstatus_tsr;
    next_priv = priv_q;
    next_mie_msie = mie_msie;
    next_mie_mtie = mie_mtie;
    next_mie_meie = mie_meie;
    next_mie_ssie = mie_ssie;
    next_mie_stie = mie_stie;
    next_mie_seie = mie_seie;
    next_mie_lcofie = mie_lcofie;

    if (status_csr_write) begin
      if (i_csr_address == riscv_pkg::CsrMstatus) begin
        next_mstatus_sie = mstatus_new_value[riscv_pkg::MstatusSieBit];
        next_mstatus_mie = mstatus_new_value[3];
        next_mstatus_spie = mstatus_new_value[riscv_pkg::MstatusSpieBit];
        next_mstatus_mpie = mstatus_new_value[7];
        next_mstatus_spp = mstatus_new_value[riscv_pkg::MstatusSppBit];
        // MPP is WARL over {U, S, M}; reserved 2'b10 folds to U, as in Spike.
        next_mstatus_mpp = (mstatus_new_value[12:11] == 2'b10) ? riscv_pkg::PrivU
                                                               : mstatus_new_value[12:11];
        next_mstatus_mprv = mstatus_new_value[riscv_pkg::MstatusMprvBit];
        next_mstatus_sum = mstatus_new_value[riscv_pkg::MstatusSumBit];
        next_mstatus_mxr = mstatus_new_value[riscv_pkg::MstatusMxrBit];
        next_mstatus_tvm = mstatus_new_value[riscv_pkg::MstatusTvmBit];
        next_mstatus_tw = mstatus_new_value[riscv_pkg::MstatusTwBit];
        next_mstatus_tsr = mstatus_new_value[riscv_pkg::MstatusTsrBit];
        // FS is WARL with all four values storable (Off/Initial/Clean/Dirty).
        next_mstatus_fs = mstatus_new_value[14:13];
      end else if (i_csr_address == riscv_pkg::CsrSstatus) begin
        // sstatus writes only the S-visible fields.
        next_mstatus_sie  = sstatus_new_value[riscv_pkg::MstatusSieBit];
        next_mstatus_spie = sstatus_new_value[riscv_pkg::MstatusSpieBit];
        next_mstatus_spp  = sstatus_new_value[riscv_pkg::MstatusSppBit];
        next_mstatus_sum  = sstatus_new_value[riscv_pkg::MstatusSumBit];
        next_mstatus_mxr  = sstatus_new_value[riscv_pkg::MstatusMxrBit];
        next_mstatus_fs   = sstatus_new_value[14:13];
      end else if (i_csr_address == riscv_pkg::CsrMie) begin
        next_mie_ssie   = mie_new_value[riscv_pkg::MieSsiBit];
        next_mie_msie   = mie_new_value[3];
        next_mie_stie   = mie_new_value[riscv_pkg::MieStiBit];
        next_mie_mtie   = mie_new_value[7];
        next_mie_seie   = mie_new_value[riscv_pkg::MieSeiBit];
        next_mie_meie   = mie_new_value[11];
        next_mie_lcofie = mie_new_value[riscv_pkg::MieLcofBit];
      end else if (i_csr_address == riscv_pkg::CsrSie) begin
        // Only delegated bits write through to mie. The masked RMW base and
        // write guards prevent set/clear operations from changing other bits.
        if (mideleg_ssi) next_mie_ssie = sie_new_value[riscv_pkg::MieSsiBit];
        if (mideleg_sti) next_mie_stie = sie_new_value[riscv_pkg::MieStiBit];
        if (mideleg_sei) next_mie_seie = sie_new_value[riscv_pkg::MieSeiBit];
        if (mideleg_lcofi) next_mie_lcofie = sie_new_value[riscv_pkg::MieLcofBit];
      end
    end else if (i_trap_enter_d) begin
      // Debug Mode entry: the hart runs with M privilege; the
      // M/S trap stacks are untouched (dpc/dcsr record the resume state).
      next_priv = riscv_pkg::PrivM;
    end else if (i_trap_save_s) begin
      // Trap entry leaves FS alone on either side: the trap-time image is
      // exactly what the OS reads to decide whether FP state needs saving.
      // Delegated trap entry: save SIE->SPIE, clear SIE, save priv->SPP,
      // enter S-mode. The trap unit only steers to S from priv <= S
      // (delegation never applies to M-mode traps), so SPP's 1-bit encoding
      // (0=U, 1=S) covers every reachable priv.
      next_mstatus_spie = mstatus_sie;
      next_mstatus_sie  = 1'b0;
      next_mstatus_spp  = (priv_q == riscv_pkg::PrivS);
      next_priv         = riscv_pkg::PrivS;
    end else if (i_trap_save_m) begin
      // Machine trap entry: save MIE->MPIE, clear MIE, save priv->MPP
      // (U, S, or M), enter M-mode.
      next_mstatus_mpie = mstatus_mie;
      next_mstatus_mie  = 1'b0;
      next_mstatus_mpp  = priv_q;
      next_priv         = riscv_pkg::PrivM;
    end else if (i_mret_taken) begin
      // MRET: restore MIE<-MPIE, MPIE=1, return to MPP's privilege, set MPP=U,
      // and clear MPRV if returning below M (per the privileged spec).
      next_mstatus_mie  = mstatus_mpie;
      next_mstatus_mpie = 1'b1;
      next_priv         = mstatus_mpp;
      if (mstatus_mpp != riscv_pkg::PrivM) next_mstatus_mprv = 1'b0;
      next_mstatus_mpp = riscv_pkg::PrivU;
    end else if (i_sret_taken) begin
      // SRET: restore SIE<-SPIE, SPIE=1, return to SPP's privilege, set
      // SPP=U. SRET always lands at or below S, so MPRV clears
      // unconditionally (per the privileged spec's xRET rule).
      next_mstatus_sie  = mstatus_spie;
      next_mstatus_spie = 1'b1;
      next_priv         = mstatus_spp ? riscv_pkg::PrivS : riscv_pkg::PrivU;
      next_mstatus_spp  = 1'b0;
      next_mstatus_mprv = 1'b0;
    end else if (i_dret_taken) begin
      // DRET: return to dcsr.prv; MPRV clears when leaving M (Spike's dret).
      next_priv = dcsr_prv;
      if (dcsr_prv != riscv_pkg::PrivM) next_mstatus_mprv = 1'b0;
    end

    // FP register writes, flag commits, and FP CSR writes set FS=Dirty,
    // even when the value is unchanged. A pure FP CSR read preserves FS.
    // Status writes affecting FS wait for pending vector flags; unrelated
    // fields may change concurrently. FS=Off blocks F/D and FP CSR commits.
    if ((i_csr_write_enable && i_csr_read_enable && csr_write_intent &&
         (i_csr_address == riscv_pkg::CsrFflags || i_csr_address == riscv_pkg::CsrFrm ||
          i_csr_address == riscv_pkg::CsrFcsr)) ||
        i_fp_dest_write || i_fp_flags_valid || vec_fp_flags_active) begin
      next_mstatus_fs = FsDirty;
    end
  end

  // mstatus/mie/priv registers.
  always @(posedge i_clk) begin
    if (i_rst) begin
      mstatus_mie <= 1'b0;
      mstatus_mpie <= 1'b0;
      mstatus_mpp <= riscv_pkg::PrivU;
      mstatus_mprv <= 1'b0;
      // Initial permits FP execution without OS/crt0 setup.
      mstatus_fs <= FsInitial;
      mstatus_sie <= 1'b0;
      mstatus_spie <= 1'b0;
      mstatus_spp <= 1'b0;
      mstatus_sum <= 1'b0;
      mstatus_mxr <= 1'b0;
      mstatus_tvm <= 1'b0;
      mstatus_tw <= 1'b0;
      mstatus_tsr <= 1'b0;
      priv_q <= riscv_pkg::PrivM;
      fetch_priv_q <= riscv_pkg::PrivM;
      mie_msie <= 1'b0;
      mie_mtie <= 1'b0;
      mie_meie <= 1'b0;
      mie_ssie <= 1'b0;
      mie_stie <= 1'b0;
      mie_seie <= 1'b0;
      mie_lcofie <= 1'b0;
    end else begin
      mstatus_mie <= next_mstatus_mie;
      mstatus_mpie <= next_mstatus_mpie;
      mstatus_mpp <= next_mstatus_mpp;
      mstatus_mprv <= mprv_next;
      mstatus_fs <= next_mstatus_fs;
      mstatus_sie <= next_mstatus_sie;
      mstatus_spie <= next_mstatus_spie;
      mstatus_spp <= next_mstatus_spp;
      mstatus_sum <= next_mstatus_sum;
      mstatus_mxr <= next_mstatus_mxr;
      mstatus_tvm <= next_mstatus_tvm;
      mstatus_tw <= next_mstatus_tw;
      mstatus_tsr <= next_mstatus_tsr;
      priv_q <= next_priv;
      fetch_priv_q <= next_priv;
      mie_msie <= next_mie_msie;
      mie_mtie <= next_mie_mtie;
      mie_meie <= next_mie_meie;
      mie_ssie <= next_mie_ssie;
      mie_stie <= next_mie_stie;
      mie_seie <= next_mie_seie;
      mie_lcofie <= next_mie_lcofie;
    end
  end

  // ==========================================================================
  // Other Machine-Mode CSR Updates
  // ==========================================================================
  // The CSR write arm comes first. With COMMIT_EXCLUDES_CONTROL_TAKE it wins
  // over a coincident trap entry, so the write path carries no take;
  // otherwise an entry suppresses the write.
  assign storage_csr_write = i_csr_write_enable && i_csr_read_enable &&
      (COMMIT_EXCLUDES_CONTROL_TAKE || !(i_trap_save_m || i_trap_save_s));

  // ==========================================================================
  // Vector state (VECTOR=1)
  // ==========================================================================
  // vstart holds an element index below VLMAX, at most VLEN (SEW 8, LMUL 8),
  // so it keeps log2(VLEN) bits; writes keep those low bits (WARL). vl holds
  // up to VLEN, vtype is {vill, 55'b0, vma, vta, vsew[2:0], vlmul[2:0]}.
  localparam int unsigned VstartBits = $clog2(VLEN);
  localparam int unsigned VlBits = $clog2(VLEN) + 1;
  logic [XLEN-1:0] vec_read_value;
`ifdef FORMAL
  // The vector registers as module-level signals for the properties, zero
  // without the unit.
  logic [VstartBits-1:0] vec_vstart;
  logic vec_vxsat;
  logic [1:0] vec_vxrm;
  logic [VlBits-1:0] vec_vl;
  logic [XLEN-1:0] vec_vtype;
`endif
  if (VECTOR) begin : gen_vector_csrs
    initial begin
      if (VLEN != 128 && VLEN != 256 && VLEN != 512)
        $fatal(1, "csr_file: VLEN must be 128, 256 or 512");
    end
    logic [VstartBits-1:0] vstart_q;
    logic vxsat_q;
    logic [1:0] vxrm_q;
    logic [VlBits-1:0] vl_q;
    logic vill_q;
    logic [7:0] vtype_low_q;
    logic [XLEN-1:0] vec_current_value, vec_new_value, vtype_value;
    logic vec_addr_writable;
    if (riscv_pkg::ZvvmState) begin : gen_zvvm_vtype
      logic vtype_bs_q;
      logic vtype_altfmt_a_q;
      logic vtype_altfmt_b_q;
      logic [2:0] vtype_lambda;
      always_ff @(posedge i_clk) begin
        if (i_rst) begin
          vtype_bs_q       <= 1'b0;
          vtype_altfmt_a_q <= 1'b0;
          vtype_altfmt_b_q <= 1'b0;
        end else if (i_vcfg_commit.valid) begin
          if (i_vcfg_commit.vill) begin
            vtype_bs_q       <= 1'b0;
            vtype_altfmt_a_q <= 1'b0;
            vtype_altfmt_b_q <= 1'b0;
          end else if (i_vcfg_commit.written) begin
            vtype_bs_q       <= i_vcfg_commit.bs;
            vtype_altfmt_a_q <= i_vcfg_commit.altfmt_a;
            vtype_altfmt_b_q <= i_vcfg_commit.altfmt_b;
          end
        end
      end
      assign vtype_lambda = vill_q ? 3'd0 : riscv_pkg::zvvm_lambda_code(vtype_low_q[5:3]);
      assign vtype_value = vill_q ? {1'b1, {(XLEN - 1) {1'b0}}} :
          {1'b0, vtype_lambda, vtype_bs_q, vtype_altfmt_a_q, vtype_altfmt_b_q, 49'b0, vtype_low_q};
      assign o_vec_altfmt = vill_q ? 2'b00 : {vtype_altfmt_b_q, vtype_altfmt_a_q};
    end else begin : gen_no_zvvm_vtype
      assign vtype_value  = {vill_q, 55'b0, vtype_low_q};
      assign o_vec_altfmt = 2'b00;
    end
    assign o_vec_vl = 16'(vl_q);
    assign o_vec_vtype = {vill_q, vtype_low_q};
    assign o_vec_vstart = 16'(vstart_q);
    assign o_vec_vxrm = vxrm_q;
`ifdef FORMAL
    assign vec_vstart = vstart_q;
    assign vec_vxsat = vxsat_q;
    assign vec_vxrm = vxrm_q;
    assign vec_vl = vl_q;
    assign vec_vtype = vtype_value;
`endif
    always_comb begin
      vec_current_value = '0;
      vec_addr_writable = 1'b1;
      unique case (i_csr_address)
        riscv_pkg::CsrVstart: vec_current_value = XLEN'(vstart_q);
        riscv_pkg::CsrVxsat: vec_current_value = XLEN'(vxsat_q);
        riscv_pkg::CsrVxrm: vec_current_value = XLEN'(vxrm_q);
        riscv_pkg::CsrVcsr: vec_current_value = XLEN'({vxrm_q, vxsat_q});
        riscv_pkg::CsrVl: begin
          vec_current_value = XLEN'(vl_q);
          vec_addr_writable = 1'b0;
        end
        riscv_pkg::CsrVtype: begin
          vec_current_value = vtype_value;
          vec_addr_writable = 1'b0;
        end
        riscv_pkg::CsrVlenb: begin
          vec_current_value = XLEN'(VLEN / 8);
          vec_addr_writable = 1'b0;
        end
        default: vec_addr_writable = 1'b0;
      endcase
    end
    assign vec_new_value  = zicsr_rmw(csr_rmw_keep, csr_rmw_set, vec_current_value);
    // The registered read port answers only on a read of a vector CSR.
    assign vec_read_value = i_csr_read_enable ? vec_current_value : '0;
    // A write to vstart, vxsat, vxrm or vcsr. Dispatch clears csr_op[1:0] for
    // a read-only access (set/clear with x0 or a zero immediate), so such an
    // access neither writes nor dirties VS. The reorder buffer makes writes
    // to the read-only vl, vtype and vlenb illegal at allocation.
    logic vmem_fault_vstart_write;
    assign vec_csr_write = storage_csr_write && vec_addr_writable && (i_csr_op[1:0] != 2'b00);
    // An M/S trap (synchronous fault or interrupt) or Debug Mode halt entry
    // writes a vector memory op's vstart and dirties VS. Debug Mode re-park
    // exceptions do not assert an entry enable and leave vstart unchanged.
    // Both happen on the edge after the entry, so the late take terms reach
    // one register here; nothing retires or writes a CSR in the cycle after a
    // trap entry. The earliest reader is the dispatch-side vtype tracker,
    // which reloads |vstart in the second cycle after the entry (its flush_all
    // is the entry registered once, and it holds its state while that is
    // high): the write lands on the edge before that read, with no cycle to
    // spare.
    logic vmem_fault_write_q;
    logic [VstartBits-1:0] vmem_fault_vstart_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) vmem_fault_write_q <= 1'b0;
      else
        vmem_fault_write_q <= i_vmem_fault_vstart_valid &&
            (i_trap_save_m || i_trap_save_s || i_trap_enter_d);
      vmem_fault_vstart_q <= i_vmem_fault_vstart[VstartBits-1:0];
    end
    assign vmem_fault_vstart_write = vmem_fault_write_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        vstart_q <= '0;
        vxsat_q <= 1'b0;
        vxrm_q <= 2'b00;
        vl_q <= '0;
        vill_q <= 1'b1;
        vtype_low_q <= '0;
      end else begin
        if (i_vec_vxsat_set) vxsat_q <= 1'b1;
        if (i_vcfg_commit.valid) begin
          // A vector-config instruction never commits beside a CSR
          // instruction, so this never meets a CSR write.
          vill_q <= i_vcfg_commit.vill;
          vtype_low_q <= i_vcfg_commit.vtype;
          vl_q <= i_vcfg_commit.keep ?
            ((vl_q > VlBits'(i_vcfg_commit.vlmax)) ? VlBits'(i_vcfg_commit.vlmax) : vl_q) :
            VlBits'(i_vcfg_commit.vl);
          vstart_q <= '0;
        end else if (i_varith_commit || i_vtox_commit || i_vstore_commit) begin
          vstart_q <= '0;
        end else if (vmem_fault_vstart_write) begin
          vstart_q <= vmem_fault_vstart_q;
        end else if (vec_csr_write && (i_csr_address == riscv_pkg::CsrVstart)) begin
          vstart_q <= vec_new_value[VstartBits-1:0];
        end
        // A trimmed vl comes only with a vector load's retirement, never with
        // a configuration commit.
        if (i_vl_trim_valid) vl_q <= VlBits'(i_vl_trim);
        // A CSR write never meets a vector retirement, a configuration commit
        // or a fault's vstart write, so vxsat and vxrm take it directly.
        if (vec_csr_write) begin
          unique case (i_csr_address)
            riscv_pkg::CsrVxsat: vxsat_q <= vec_new_value[0];
            riscv_pkg::CsrVxrm: vxrm_q <= vec_new_value[1:0];
            riscv_pkg::CsrVcsr: begin
              vxsat_q <= vec_new_value[0];
              vxrm_q  <= vec_new_value[2:1];
            end
            default: ;
          endcase
        end
      end
    end
    logic status_writes_vs;
    assign status_writes_vs = (i_csr_op[1:0] == 2'b01) ||
        ((i_csr_op[1:0] != 2'b00) && |i_csr_write_data[riscv_pkg::MstatusVsLo+:2]);
    // VS is WARL with all four values storable. An mstatus or sstatus write
    // that touches VS sets it; an unrelated set/clear preserves a concurrent
    // vector dirty event; a vector CSR write sets Dirty. Both cannot happen together,
    // because CSR instructions commit one at a time. A retiring vector store
    // dirties VS only when it clears a non-zero vstart. A vector load that
    // writes registers at the ROB head dirties VS when it does, so a later
    // fault leaves VS Dirty also when it does not trap (Debug Mode).
    always_ff @(posedge i_clk) begin
      if (i_rst) mstatus_vs <= FsOff;
      else if (status_csr_write && status_writes_vs && (i_csr_address == riscv_pkg::CsrMstatus))
        mstatus_vs <= mstatus_new_value[riscv_pkg::MstatusVsLo+:2];
      else if (status_csr_write && status_writes_vs && (i_csr_address == riscv_pkg::CsrSstatus))
        mstatus_vs <= sstatus_new_value[riscv_pkg::MstatusVsLo+:2];
      else if (vec_csr_write || i_vcfg_commit.valid || i_varith_commit ||
               i_vec_vxsat_set || ((i_vtox_commit || i_vstore_commit) && vstart_q != '0) ||
               vmem_fault_vstart_write || i_vmem_vs_dirty)
        mstatus_vs <= FsDirty;
    end
  end else begin : gen_no_vector_csrs
    initial begin
      if (VECTOR_ADVERTISE) $fatal(1, "csr_file: VECTOR_ADVERTISE requires VECTOR=1");
    end
    assign vec_read_value = '0;
    assign o_vec_vl = '0;
    assign o_vec_vtype = '0;
    assign o_vec_altfmt = '0;
    assign o_vec_vstart = '0;
    assign o_vec_vxrm = '0;
    assign vec_csr_write = 1'b0;
`ifdef FORMAL
    assign vec_vstart = '0;
    assign vec_vxsat = 1'b0;
    assign vec_vxrm = 2'b00;
    assign vec_vl = '0;
    assign vec_vtype = '0;
`endif
    assign mstatus_vs = FsOff;
  end
  assign o_mstatus_vs_off = (mstatus_vs == FsOff);

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      miselect_q                 <= '0;
      siselect_q                 <= '0;
      o_m_select_onehot          <= '0;
      o_s_select_onehot          <= '0;
      mtvec                      <= '0;
      mtvec_traps_misaligned_q   <= 1'b0;
      mcounteren_q               <= '1;
      mcountinhibit_cy           <= 1'b0;
      mcountinhibit_ir           <= 1'b0;
      mcountinhibit_hpm          <= '0;
      mscratch                   <= '0;
      mepc                       <= '0;
      mcause                     <= '0;
      mtval                      <= '0;
      stvec                      <= '0;
      scounteren_q               <= '1;
      sscratch                   <= '0;
      sepc                       <= '0;
      scause                     <= '0;
      stval                      <= '0;
      medeleg_q                  <= '0;
      mideleg_ssi                <= 1'b0;
      mideleg_sti                <= 1'b0;
      mideleg_sei                <= 1'b0;
      mideleg_lcofi              <= 1'b0;
      mip_ssip                   <= 1'b0;
      mip_stip                   <= 1'b0;
      mip_seip                   <= 1'b0;
      satp_mode_sv39             <= 1'b0;
      satp_asid                  <= '0;
      satp_ppn                   <= '0;
      menvcfg_stce               <= 1'b0;
      menvcfg_cbze               <= 1'b0;
      menvcfg_cbcfe              <= 1'b0;
      menvcfg_cbie               <= 2'b00;
      menvcfg_pbmte              <= 1'b0;
      menvcfg_fiom               <= 1'b0;
      senvcfg_cbze               <= 1'b0;
      senvcfg_cbcfe              <= 1'b0;
      senvcfg_cbie               <= 2'b00;
      senvcfg_fiom               <= 1'b0;
      senvcfg_pmm                <= riscv_pkg::EnvcfgPmmOff;
      stimecmp                   <= 64'hFFFF_FFFF_FFFF_FFFF;
      perf_counter_select        <= '0;
      perf_cache_previous_select <= 1'b0;
    end else if (storage_csr_write) begin
      unique case (i_csr_address)
        riscv_pkg::CsrMiselect: begin
          miselect_q <= miselect_warl;
          o_m_select_onehot <= imsic_select(miselect_warl);
        end
        riscv_pkg::CsrSiselect: begin
          siselect_q <= siselect_warl;
          o_s_select_onehot <= imsic_select(siselect_warl);
        end
        riscv_pkg::CsrMvip: begin
          mip_ssip <= mvip_new[1];
          if (!menvcfg_stce) mip_stip <= mvip_new[5];
          mip_seip <= mvip_new[9];
        end
        riscv_pkg::CsrMtvec: begin
          mtvec                    <= {mtvec_new_value[XLEN-1:2], 1'b0, mtvec_new_value[0]};
          mtvec_traps_misaligned_q <= |mtvec_new_value[XLEN-1:2];
        end
        riscv_pkg::CsrMcounteren:
        mcounteren_q <= mcounteren_new_value[CounterMaskBits-1:0];  // WARL: CY/TM/IR/HPM3..10
        riscv_pkg::CsrMcountinhibit: begin  // WARL: CY, IR, HPM3..10
          mcountinhibit_cy  <= mcountinhibit_new_value[0];
          mcountinhibit_ir  <= mcountinhibit_new_value[2];
          mcountinhibit_hpm <= mcountinhibit_new_value[HpmLast:HpmFirst];
        end
        riscv_pkg::CsrMscratch: mscratch <= mscratch_new_value;
        riscv_pkg::CsrMepc: mepc <= {mepc_new_value[XLEN-1:1], 1'b0};  // 2-byte aligned for C ext
        riscv_pkg::CsrMcause: mcause <= mcause_new_value;
        riscv_pkg::CsrMtval: mtval <= mtval_new_value;
        riscv_pkg::CsrMedeleg:
        medeleg_q <= medeleg_new_value[riscv_pkg::MedelegW-1:0] &
            riscv_pkg::MedelegMaskFull[riscv_pkg::MedelegW-1:0];
        riscv_pkg::CsrMideleg: begin
          mideleg_ssi   <= mideleg_new_value[riscv_pkg::MieSsiBit];
          mideleg_sti   <= mideleg_new_value[riscv_pkg::MieStiBit];
          mideleg_sei   <= mideleg_new_value[riscv_pkg::MieSeiBit];
          mideleg_lcofi <= mideleg_new_value[riscv_pkg::MieLcofBit];
        end
        // mip: the machine bits are read-only (input reflections); the
        // supervisor pending bits are the M-mode software-injection state,
        // except STIP is read-only while menvcfg.STCE selects stimecmp.
        riscv_pkg::CsrMip: begin
          mip_ssip <= mip_new_value[riscv_pkg::MieSsiBit];
          if (!menvcfg_stce) mip_stip <= mip_new_value[riscv_pkg::MieStiBit];
          mip_seip <= mip_new_value[riscv_pkg::MieSeiBit];
        end
        // sip: SSIP is the only S-writable pending bit, and only where
        // delegated (the RMW base was the masked view, so set/clear forms
        // cannot leak through a non-delegated bit either).
        riscv_pkg::CsrSip: begin
          if (mideleg_ssi) mip_ssip <= sip_new_value[riscv_pkg::MieSsiBit];
        end
        riscv_pkg::CsrStvec: stvec <= {stvec_new_value[XLEN-1:2], 1'b0, stvec_new_value[0]};
        riscv_pkg::CsrScounteren:
        scounteren_q <= scounteren_new_value[CounterMaskBits-1:0];  // WARL: CY/TM/IR/HPM3..10
        riscv_pkg::CsrSscratch: sscratch <= sscratch_new_value;
        riscv_pkg::CsrSepc: sepc <= {sepc_new_value[XLEN-1:1], 1'b0};  // 2-byte aligned for C
        riscv_pkg::CsrScause: scause <= scause_new_value;
        riscv_pkg::CsrStval: stval <= stval_new_value;
        // satp: a write carrying an unsupported MODE leaves the whole
        // register unchanged (privileged-spec rule). The ASID field keeps its
        // low 9 bits; the PPN field stores all written bits.
        riscv_pkg::CsrSatp: begin
          if (satp_new_value[63:60] == SatpModeBare) begin
            satp_mode_sv39 <= 1'b0;
            satp_asid <= satp_new_value[SatpPpnBits+:SatpAsidBits];
            satp_ppn <= satp_new_value[SatpPpnBits-1:0];
          end else if (SatpSv39Supported && (satp_new_value[63:60] == SatpModeSv39)) begin
            satp_mode_sv39 <= 1'b1;
            satp_asid <= satp_new_value[SatpPpnBits+:SatpAsidBits];
            satp_ppn <= satp_new_value[SatpPpnBits-1:0];
          end
        end
        // menvcfg implements FIOM, CBIE, CBCFE, CBZE, PBMTE and STCE, senvcfg
        // FIOM, CBIE, CBCFE, CBZE and PMM (the rest stays WARL-0); stimecmp is the
        // full 64-bit compare value.
        riscv_pkg::CsrMenvcfg: begin
          menvcfg_stce  <= menvcfg_new_value[riscv_pkg::MenvcfgStceBit];
          menvcfg_cbze  <= menvcfg_new_value[riscv_pkg::EnvcfgCbzeBit];
          menvcfg_cbcfe <= menvcfg_new_value[riscv_pkg::EnvcfgCbcfeBit];
          menvcfg_cbie  <= cbie_warl(menvcfg_new_value[riscv_pkg::EnvcfgCbieLsb+:2]);
          menvcfg_pbmte <= menvcfg_new_value[riscv_pkg::MenvcfgPbmteBit];
          menvcfg_fiom  <= menvcfg_new_value[riscv_pkg::EnvcfgFiomBit];
        end
        riscv_pkg::CsrSenvcfg: begin
          senvcfg_cbze <= senvcfg_new_value[riscv_pkg::EnvcfgCbzeBit];
          senvcfg_cbcfe <= senvcfg_new_value[riscv_pkg::EnvcfgCbcfeBit];
          senvcfg_cbie <= cbie_warl(senvcfg_new_value[riscv_pkg::EnvcfgCbieLsb+:2]);
          senvcfg_fiom <= senvcfg_new_value[riscv_pkg::EnvcfgFiomBit];
          senvcfg_pmm <= riscv_pkg::pmm_warl(
              senvcfg_new_value[riscv_pkg::EnvcfgPmmLsb+:2], senvcfg_pmm
          );
        end
        riscv_pkg::CsrStimecmp: stimecmp <= stimecmp_new_value;
        // Without counters the profiling state keeps its reset value.
        // mperfctl reads 0, so a pure read's write-back would clear the bank
        // select; only a write with intent sets it.
        riscv_pkg::CsrMperfSel: if (PerfCountersPresent) perf_counter_select <= mperfsel_new_value;
        riscv_pkg::CsrMperfCtl:
        if (PerfCountersPresent && csr_write_intent)
          perf_cache_previous_select <= mperfctl_new_value[1];
        default: ;
      endcase
    end else if (i_trap_save_s) begin
      // Trap entry: save state on the target-mode side only. A Debug Mode
      // entry saves dpc/dcsr instead (see the debug block below).
      sepc   <= i_trap_pc;
      scause <= i_trap_cause;
      stval  <= i_trap_value;
    end else if (i_trap_save_m) begin
      mepc   <= i_trap_pc;
      mcause <= i_trap_cause;
      mtval  <= i_trap_value;
    end
  end

  // LCOFIP: mip writes install bit 13, sip writes install it while LCOFI is
  // delegated, and a registered count overflow request sets it. The set wins
  // over a coincident clear, so no request is lost. mvip bit 13 is read-only
  // zero (mvien bit 13 is read-only zero), so mvip writes leave LCOFIP alone.
  logic next_mip_lcofip;
  always_comb begin
    next_mip_lcofip = mip_lcofip;
    if (storage_csr_write && (i_csr_address == riscv_pkg::CsrMip))
      next_mip_lcofip = mip_new_value[riscv_pkg::MieLcofBit];
    else if (storage_csr_write && (i_csr_address == riscv_pkg::CsrSip) && mideleg_lcofi)
      next_mip_lcofip = sip_new_value[riscv_pkg::MieLcofBit];
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) mip_lcofip <= 1'b0;
    else mip_lcofip <= next_mip_lcofip || hpm_lcof_request_q;
  end

  // ==========================================================================
  // Debug Mode registers
  // ==========================================================================
  // Entry records the resume state; DRET clears the mode; committed CSR
  // writes install the writable dcsr fields, dpc and the scratch registers.
  // Those writes are only reachable in Debug Mode (ROB allocation legality).
  // dcsr.prv is WARL over {U, S, M}; 2'b10 folds to U, like MPP. The CSR
  // write arm comes first. With COMMIT_EXCLUDES_CONTROL_TAKE it wins over a
  // coincident entry or DRET, so the write path carries no take; otherwise
  // those suppress the write.
  logic debug_csr_write;
  assign debug_csr_write = i_csr_write_enable && i_csr_read_enable &&
      (COMMIT_EXCLUDES_CONTROL_TAKE || !(i_trap_enter_d || i_dret_taken));
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      debug_mode_q <= 1'b0;
      dcsr_ebreakm <= 1'b0;
      dcsr_ebreaks <= 1'b0;
      dcsr_ebreaku <= 1'b0;
      dcsr_step    <= 1'b0;
      dcsr_cause   <= 3'd0;
      dcsr_prv     <= riscv_pkg::PrivM;
      dpc          <= '0;
      dscratch0    <= '0;
      dscratch1    <= '0;
    end else if (debug_csr_write) begin
      unique case (i_csr_address)
        riscv_pkg::CsrDcsr: begin
          dcsr_ebreakm <= dcsr_new_value[riscv_pkg::DcsrEbreakMBit];
          dcsr_ebreaks <= dcsr_new_value[riscv_pkg::DcsrEbreakSBit];
          dcsr_ebreaku <= dcsr_new_value[riscv_pkg::DcsrEbreakUBit];
          dcsr_step    <= dcsr_new_value[riscv_pkg::DcsrStepBit];
          dcsr_prv     <= (dcsr_new_value[1:0] == 2'b10) ? riscv_pkg::PrivU : dcsr_new_value[1:0];
        end
        riscv_pkg::CsrDpc: dpc <= {dpc_new_value[XLEN-1:1], 1'b0};
        riscv_pkg::CsrDscratch0: dscratch0 <= dscratch0_new_value;
        riscv_pkg::CsrDscratch1: dscratch1 <= dscratch1_new_value;
        default: ;
      endcase
    end else if (i_trap_enter_d) begin
      debug_mode_q <= 1'b1;
      dpc          <= {i_trap_pc[XLEN-1:1], 1'b0};
      dcsr_cause   <= i_trap_dbg_cause;
      dcsr_prv     <= priv_q;
    end else if (i_dret_taken) begin
      debug_mode_q <= 1'b0;
    end
  end
  // ddata: the write lands in the debug module's data0/data1 storage.
  // With RVY ddata moves a capability (riscv_pkg::DbgDataW). A CSRRW with a
  // register operand writes the whole of rs1: address, metadata and
  // capability tag. Every other writing form writes the Zicsr result as an
  // address with zero metadata and no tag. An access that does not write
  // (the csrrs xN, ddata, x0 of an abstract register write) leaves the debug
  // module's data registers alone, so that the words above data1 survive it.
  if (riscv_pkg::RVY) begin : gen_rvy_dbg_data
    // The capability tag and the metadata of rs1 (riscv_pkg::yval_t: they sit
    // above the address, in the order ddata carries them).
    logic [riscv_pkg::YMetaW:0] dbg_write_cap;
    assign dbg_write_cap = (i_csr_op == riscv_pkg::CSR_RW) ?
        i_csr_write_yval[XLEN+riscv_pkg::YMetaW:XLEN] : '0;
    assign o_dbg_data_we = i_csr_write_enable && i_csr_read_enable && csr_write_intent &&
        (i_csr_address == riscv_pkg::CsrDdata);
    assign o_dbg_data_wdata = {dbg_write_cap, ddata_new_value[63:0]};
  end else begin : gen_no_rvy_dbg_data
    assign o_dbg_data_we = i_csr_write_enable && i_csr_read_enable &&
        (i_csr_address == riscv_pkg::CsrDdata);
    assign o_dbg_data_wdata = ddata_new_value[63:0];
  end

  // Invalidate one cycle after every enabled satp access, including pure
  // reads and Bare-to-Bare writes. For mstatus, invalidate on a change to
  // MPRV, or to MPP while MPRV is set.
  //
  // SUM and MXR changes keep the TLBs and the walk in flight. They change
  // permissions only. S1 and the walk-response check use the live values.
  // Direct data hits require a matching permission context and the DTLB
  // refreshes its registered verdicts on the edge. Walks return raw permissions
  // and never read SUM or MXR, and fetch checks use neither. The ROB still
  // drains committed stores and flushes the pipeline after every mstatus or
  // sstatus write, so no operation translated under the old bits survives.
  // sstatus has no MPRV or MPP view, so an sstatus write alone never
  // invalidates.
  // COMMIT_EXCLUDES_CONTROL_TAKE permits comparing the CSR result directly;
  // otherwise compare next state, where traps and xRET take priority.
  logic csr_translation_flush_req_d;
  logic csr_status_write_changes_translation;
  logic [1:0] csr_written_mpp;
  assign csr_written_mpp = (mstatus_new_value[12:11] == 2'b10) ? riscv_pkg::PrivU :
      mstatus_new_value[12:11];
  // With control takes excluded, compare the complete CSR result before
  // commit qualification, including MPP's WARL mapping and old MPRV.
  assign csr_status_write_changes_translation =
      (i_csr_address == riscv_pkg::CsrMstatus) &&
      ((mstatus_new_value[riscv_pkg::MstatusMprvBit] != mstatus_mprv) ||
       (mstatus_mprv && (csr_written_mpp != mstatus_mpp)));
  // Without excluded control takes, an xRET that coincides with an sstatus
  // write can still change MPRV, so the next-state compare covers both CSRs.
  assign csr_translation_flush_req_d = i_csr_write_enable && i_csr_read_enable &&
      ((i_csr_address == riscv_pkg::CsrSatp) ||
       (((i_csr_address == riscv_pkg::CsrMstatus) ||
         (i_csr_address == riscv_pkg::CsrSstatus)) &&
        (COMMIT_EXCLUDES_CONTROL_TAKE ? csr_status_write_changes_translation :
         ((next_mstatus_mprv != mstatus_mprv) ||
          (mstatus_mprv && (next_mstatus_mpp != mstatus_mpp))))));

  // RVY (Svyrg): a write that changes mstatus.YRGE raises both requests, as
  // an MPRV change does. Zero without RVY.
  logic rvy_yrge_flush_d;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      csr_translation_flush_req_q <= 1'b0;
    end else begin
`ifdef FROST_RVY
      csr_translation_flush_req_q <= csr_translation_flush_req_d || rvy_yrge_flush_d;
`else
      csr_translation_flush_req_q <= csr_translation_flush_req_d;
`endif
    end
  end
  assign o_csr_translation_flush_req = csr_translation_flush_req_q;

  // Entries are tagged with the ASID that installed them, so a satp write
  // that changes the ASID, or keeps address space and root, leaves the TLBs
  // alone: the new ASID simply hits different entries. Two events clear every
  // entry (o_csr_tlb_flush_all_req):
  //   - an MPRV change, or an MPP change under MPRV (as before), and
  //   - a satp write that names a different root under the same ASID. Software
  //     that reuses an ASID for another root owes an SFENCE.VMA; flushing here
  //     keeps software that never uses ASIDs (every ASID zero) working, since
  //     it switches roots without one.
  logic csr_satp_root_switch;
  assign csr_satp_root_switch = storage_csr_write && (i_csr_address == riscv_pkg::CsrSatp) &&
      ((satp_new_value[63:60] == SatpModeBare) ||
       (SatpSv39Supported && (satp_new_value[63:60] == SatpModeSv39))) &&
      (satp_new_value[SatpPpnBits-1:0] != satp_ppn) &&
      (satp_new_value[SatpPpnBits+:SatpAsidBits] == satp_asid);
  logic csr_tlb_flush_all_req_d, csr_tlb_flush_all_req_q;
  assign csr_tlb_flush_all_req_d = i_csr_write_enable && i_csr_read_enable &&
      (csr_satp_root_switch ||
       (((i_csr_address == riscv_pkg::CsrMstatus) ||
         (i_csr_address == riscv_pkg::CsrSstatus)) &&
        (COMMIT_EXCLUDES_CONTROL_TAKE ? csr_status_write_changes_translation :
         ((next_mstatus_mprv != mstatus_mprv) ||
          (mstatus_mprv && (next_mstatus_mpp != mstatus_mpp))))));
  always_ff @(posedge i_clk) begin
    if (i_rst) csr_tlb_flush_all_req_q <= 1'b0;
`ifdef FROST_RVY
    else csr_tlb_flush_all_req_q <= csr_tlb_flush_all_req_d || rvy_yrge_flush_d;
`else
    else csr_tlb_flush_all_req_q <= csr_tlb_flush_all_req_d;
`endif
  end
  assign o_csr_tlb_flush_all_req = csr_tlb_flush_all_req_q;

  // RVY: Svyrg's three mstatus fields (riscv-cheri "Svyrg", the mstatus
  // fields and their reset). YRGE (bit 59) redefines the capability field of the
  // PTE; SYRG (60) and UYRG (61) are the capability read generations of
  // supervisor and user pages. All three are read/write, reset to zero, held
  // once, and read and written through mstatus and sstatus alike. Trap entry
  // and the returns leave them alone.
  //
  // The walker decides the PTE's reserved bits with YRGE, and a cached leaf
  // holds bits that mean something else under the other value, so a write
  // that changes YRGE discards the walk in flight and empties every TLB. The
  // generations are compared live at each lookup, like SUM and MXR, and need
  // no flush. The ROB drains and flushes after every mstatus or sstatus
  // write.
  logic mmu_yrge_q, mmu_uyrg_q, mmu_syrg_q;
  if (riscv_pkg::RVYSvyrg) begin : gen_rvy_svyrg
    logic status_yrge_q, status_syrg_q, status_uyrg_q;
    logic xstatus_write;
    logic [XLEN-1:0] xstatus_new_value;
    assign xstatus_write = (i_csr_address == riscv_pkg::CsrMstatus) ||
        (i_csr_address == riscv_pkg::CsrSstatus);
    assign xstatus_new_value = (i_csr_address == riscv_pkg::CsrMstatus) ? mstatus_new_value :
        sstatus_new_value;
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        status_yrge_q <= 1'b0;
        status_syrg_q <= 1'b0;
        status_uyrg_q <= 1'b0;
        mmu_yrge_q <= 1'b0;
        mmu_uyrg_q <= 1'b0;
        mmu_syrg_q <= 1'b0;
      end else begin
        if (status_csr_write && xstatus_write) begin
          status_yrge_q <= xstatus_new_value[riscv_pkg::MstatusYrgeBit];
          status_syrg_q <= xstatus_new_value[riscv_pkg::MstatusSyrgBit];
          status_uyrg_q <= xstatus_new_value[riscv_pkg::MstatusUyrgBit];
        end
        mmu_yrge_q <= status_yrge_q;
        mmu_uyrg_q <= status_uyrg_q;
        mmu_syrg_q <= status_syrg_q;
      end
    end
    always_comb begin
      rvy_xstatus_bits = '0;
      rvy_xstatus_bits[riscv_pkg::MstatusYrgeBit] = status_yrge_q;
      rvy_xstatus_bits[riscv_pkg::MstatusSyrgBit] = status_syrg_q;
      rvy_xstatus_bits[riscv_pkg::MstatusUyrgBit] = status_uyrg_q;
    end
    assign rvy_yrge_flush_d = i_csr_write_enable && i_csr_read_enable && xstatus_write &&
        (xstatus_new_value[riscv_pkg::MstatusYrgeBit] != status_yrge_q);
`ifdef FORMAL
    // formal/csr_file_rvy.sby: both views show the three fields, a write of
    // either view stores what it wrote, nothing else changes them, and a
    // YRGE change is followed by both translation requests.
    logic f_y_past_valid = 1'b0;
    always_ff @(posedge i_clk) begin
      f_y_past_valid <= 1'b1;
      if (f_y_past_valid && !i_rst) begin
        p_rvy_svyrg_views :
        assert (mstatus[61:59] == {status_uyrg_q, status_syrg_q, status_yrge_q} &&
                sstatus[61:59] == mstatus[61:59]);
        if (!$past(i_rst)) begin
          if ($past(status_csr_write && xstatus_write)) begin
            p_rvy_svyrg_write : assert (mstatus[61:59] == $past(xstatus_new_value[61:59]));
          end else begin
            p_rvy_svyrg_hold : assert ($stable(mstatus[61:59]));
          end
          if (mstatus[59] != $past(mstatus[59])) begin
            p_rvy_yrge_change_flushes :
            assert (o_csr_translation_flush_req && o_csr_tlb_flush_all_req);
          end
          p_rvy_mmu_copy :
          assert ({o_mmu_uyrg, o_mmu_syrg, o_mmu_yrge} == $past(mstatus[61:59]));
          c_rvy_yrge_set : cover (mstatus[59] && !$past(mstatus[59]));
          c_rvy_generations : cover (mstatus[61:59] == 3'b111);
          c_rvy_sstatus_write :
          cover ($past(status_csr_write && (i_csr_address == riscv_pkg::CsrSstatus)) &&
                 mstatus[60] && !$past(mstatus[60]));
        end
      end
    end
`endif
  end else begin : gen_no_rvy_svyrg
    assign rvy_xstatus_bits = '0;
    assign rvy_yrge_flush_d = 1'b0;
    assign mmu_yrge_q = 1'b0;
    assign mmu_uyrg_q = 1'b0;
    assign mmu_syrg_q = 1'b0;
  end
  assign o_mmu_yrge = mmu_yrge_q;
  assign o_mmu_uyrg = mmu_uyrg_q;
  assign o_mmu_syrg = mmu_syrg_q;

  // The data-translation state bundle (see the port comment for why its
  // one-cycle delay is safe). Effective data privilege honors MPRV.
  logic [1:0] eff_data_priv;
  assign eff_data_priv = mstatus_mprv ? mstatus_mpp : priv_q;

  logic translation_active_q, mmu_sum_q, mmu_mxr_q, mmu_eff_priv_u_q;
  riscv_pkg::pm_mode_t mmu_pm_mode_q;
  // RVY: Capability Pointer Mode ignores PMM. The mode registered here meets
  // the pointer mode's own register (rvy_pcc), so the two change together.
  logic pm_pointer_mode;
`ifdef FROST_RVY_HYBRID
  assign pm_pointer_mode = i_rvy_int_mode_next;
`else
  assign pm_pointer_mode = 1'b1;
`endif
  logic [SatpAsidBits-1:0] mmu_asid_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      translation_active_q <= 1'b0;
      mmu_sum_q <= 1'b0;
      mmu_mxr_q <= 1'b0;
      mmu_eff_priv_u_q <= 1'b0;
      mmu_pm_mode_q <= riscv_pkg::EnvcfgPmmOff;
      mmu_asid_q <= '0;
    end else begin
      translation_active_q <= satp_mode_sv39 && (eff_data_priv != riscv_pkg::PrivM);
      mmu_sum_q <= mstatus_sum;
      mmu_mxr_q <= mstatus_mxr;
      mmu_eff_priv_u_q <= (eff_data_priv == riscv_pkg::PrivU);
      // Ordinary CSR serialization can release store allocation on this
      // edge. Capture a written PMM together with its architectural field.
      mmu_pm_mode_q <= ((eff_data_priv == riscv_pkg::PrivU) && !mstatus_mxr && pm_pointer_mode) ?
          ((storage_csr_write && (i_csr_address == riscv_pkg::CsrSenvcfg)) ?
            riscv_pkg::pmm_warl(
          senvcfg_new_value[riscv_pkg::EnvcfgPmmLsb+:2], senvcfg_pmm
      ) : senvcfg_pmm) : riscv_pkg::EnvcfgPmmOff;
      mmu_asid_q <= satp_asid;
    end
  end
  assign o_translation_active = translation_active_q;
  assign o_mmu_sum = mmu_sum_q;
  assign o_mmu_mxr = mmu_mxr_q;
  assign o_mmu_eff_priv_u = mmu_eff_priv_u_q;
  assign o_mmu_pm_mode = mmu_pm_mode_q;
  assign o_mmu_asid = mmu_asid_q;
  // Fetch uses the ASID register itself: the refetch after a satp write
  // starts after the register has updated, like fetch_translation_active_q.
  assign o_fetch_asid = satp_asid;
  // Fetch reads translation from a register written with the next satp
  // mode and privilege, so it always equals satp_mode_sv39 && fetch_priv_q
  // != M without a decode after the registers. satp's mode changes only
  // through the storage write below, under the same rules.
  logic next_satp_mode_sv39;
  always_comb begin
    next_satp_mode_sv39 = satp_mode_sv39;
    if (storage_csr_write && (i_csr_address == riscv_pkg::CsrSatp)) begin
      if (satp_new_value[63:60] == SatpModeBare) next_satp_mode_sv39 = 1'b0;
      else if (SatpSv39Supported && (satp_new_value[63:60] == SatpModeSv39))
        next_satp_mode_sv39 = 1'b1;
    end
  end
  // Prepare the privilege predicate before the return controls arrive. CSR
  // writes hold privilege; with excluded control takes they win over a take,
  // while the default write guard lets the take win. Keep that priority here
  // without selecting a two-bit privilege and decoding it afterward.
  wire fetch_priv_not_m = priv_q != riscv_pkg::PrivM;
  wire fetch_mpp_not_m = mstatus_mpp != riscv_pkg::PrivM;
  wire fetch_dcsr_not_m = dcsr_prv != riscv_pkg::PrivM;
  wire fetch_write_holds_priv = COMMIT_EXCLUDES_CONTROL_TAKE &&
      i_csr_write_enable && i_csr_read_enable;
  (* keep = "true" *) wire fetch_returns_enabled;
  assign fetch_returns_enabled =
      !(fetch_write_holds_priv || i_trap_enter_d || i_trap_save_s || i_trap_save_m);
  (* keep = "true" *) wire fetch_override_not_m;
  assign fetch_override_not_m = fetch_write_holds_priv ?
      fetch_priv_not_m : (!i_trap_enter_d && i_trap_save_s);
  wire fetch_return_not_m;
  wire fetch_translation_next;
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *) LUT6 #(
      .INIT(64'hccffccf0ccffccaa)
  ) u_fetch_return_priv (
      .I0(fetch_priv_not_m),
      .I1(fetch_mpp_not_m),
      .I2(fetch_dcsr_not_m),
      .I3(i_mret_taken),
      .I4(i_sret_taken),
      .I5(i_dret_taken),
      .O (fetch_return_not_m)
  );
  (* dont_touch = "true" *) LUT4 #(
      .INIT(16'hac00)
  ) u_fetch_translation (
      .I0(fetch_return_not_m),
      .I1(fetch_override_not_m),
      .I2(fetch_returns_enabled),
      .I3(next_satp_mode_sv39),
      .O (fetch_translation_next)
  );
`else
  assign fetch_return_not_m = i_mret_taken ? fetch_mpp_not_m : i_sret_taken ? 1'b1 :
      i_dret_taken ? fetch_dcsr_not_m : fetch_priv_not_m;
  assign fetch_translation_next = next_satp_mode_sv39 &&
      (fetch_returns_enabled ? fetch_return_not_m : fetch_override_not_m);
`endif
  // Factor MPRV's CSR write path from the xRET clear select so return controls
  // combine directly with the prepared CSR next value.
  (* keep = "true", dont_touch = "true" *) wire mprv_csr_next;
  assign mprv_csr_next = (status_csr_write && (i_csr_address == riscv_pkg::CsrMstatus)) ?
      mstatus_new_value[riscv_pkg::MstatusMprvBit] : mstatus_mprv;
  (* keep = "true", dont_touch = "true" *) wire mprv_return_clear;
  assign mprv_return_clear = i_mret_taken ? fetch_mpp_not_m :
      i_sret_taken ? 1'b1 :
      i_dret_taken ? fetch_dcsr_not_m : 1'b0;
  assign mprv_next = mprv_csr_next && !(fetch_returns_enabled && mprv_return_clear);
  (* max_fanout = 16 *) logic fetch_translation_active_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) fetch_translation_active_q <= 1'b0;
    else fetch_translation_active_q <= fetch_translation_next;
  end
  assign o_fetch_translation_active = fetch_translation_active_q;
`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) reset_seen_q <= 1'b1;
    if (reset_seen_q && !i_rst) begin
      p_fetch_translation_active_exact :
      assert (fetch_translation_active_q == (satp_mode_sv39 && (fetch_priv_q != riscv_pkg::PrivM)));
    end
  end
`endif
  assign o_fetch_priv_u  = (fetch_priv_q == riscv_pkg::PrivU);
  assign o_satp_root_ppn = satp_ppn;
  assign o_menvcfg_pbmte = menvcfg_pbmte;

  // ==========================================================================
  // CSR Read Multiplexer
  // ==========================================================================
  // fflags/fcsr reads include pending FP flags. Read data is registered
  // with one-cycle latency for commit_actions' delayed CSR writeback.

  // cpu_ooo ties MA inputs low and drives both FP-valid inputs from commit.
  logic [4:0] fflags_forwarded;
  logic [4:0] ma_flags_packed;
  logic [4:0] wb_flags_packed;
  assign ma_flags_packed = {
    i_fp_flags_ma.nv, i_fp_flags_ma.dz, i_fp_flags_ma.of, i_fp_flags_ma.uf, i_fp_flags_ma.nx
  };
  assign wb_flags_packed = {
    i_fp_flags.nv, i_fp_flags.dz, i_fp_flags.of, i_fp_flags.uf, i_fp_flags.nx
  };
  assign fflags_forwarded = fflags |
      (i_fp_flags_ma_valid ? ma_flags_packed : 5'b0) |
      (i_fp_flags_wb_valid ? wb_flags_packed : 5'b0);

  // Reads return zero when disabled or when no listed address matches.
  // For timing, decode each address nibble one-hot, then combine the
  // selects with read enable. Addresses must be distinct so the masked
  // OR equals an address mux. ReadCsrAddrs[k] corresponds to read_csr_value[k].
  logic [XLEN-1:0] csr_read_data_comb;
  localparam int unsigned NumReadCsrs = 82;
  localparam logic [12*NumReadCsrs-1:0] ReadCsrAddrs = {
    riscv_pkg::CsrMstateen3,  // 81
    riscv_pkg::CsrMstateen2,  // 80
    riscv_pkg::CsrMstateen1,  // 79
    riscv_pkg::CsrMstateen0,  // 78
    riscv_pkg::CsrScountovf,  // 77
    riscv_pkg::CsrMhpmevent10,  // 76
    riscv_pkg::CsrMhpmevent9,  // 75
    riscv_pkg::CsrHpmcounter10,  // 74
    riscv_pkg::CsrHpmcounter9,  // 73
    riscv_pkg::CsrMhpmcounter10,  // 72
    riscv_pkg::CsrMhpmcounter9,  // 71
    riscv_pkg::CsrMhpmevent8,  // 70
    riscv_pkg::CsrMhpmevent7,  // 69
    riscv_pkg::CsrMhpmevent6,  // 68
    riscv_pkg::CsrMhpmevent5,  // 67
    riscv_pkg::CsrHpmcounter8,  // 66
    riscv_pkg::CsrHpmcounter7,  // 65
    riscv_pkg::CsrHpmcounter6,  // 64
    riscv_pkg::CsrHpmcounter5,  // 63
    riscv_pkg::CsrMhpmcounter8,  // 62
    riscv_pkg::CsrMhpmcounter7,  // 61
    riscv_pkg::CsrMhpmcounter6,  // 60
    riscv_pkg::CsrMhpmcounter5,  // 59
    riscv_pkg::CsrMhpmevent4,  // 58
    riscv_pkg::CsrMhpmevent3,  // 57
    riscv_pkg::CsrHpmcounter4,  // 56
    riscv_pkg::CsrHpmcounter3,  // 55
    riscv_pkg::CsrMhpmcounter4,  // 54
    riscv_pkg::CsrMhpmcounter3,  // 53
    riscv_pkg::CsrStopi,  // 52
    riscv_pkg::CsrStopei,  // 51
    riscv_pkg::CsrSireg,  // 50
    riscv_pkg::CsrSiselect,  // 49
    riscv_pkg::CsrMvip,  // 48
    riscv_pkg::CsrMvien,  // 47
    riscv_pkg::CsrMtopi,  // 46
    riscv_pkg::CsrMtopei,  // 45
    riscv_pkg::CsrMireg,  // 44
    riscv_pkg::CsrMiselect,  // 43
    riscv_pkg::CsrSenvcfg,  // 42
    riscv_pkg::CsrDdata,  // 41
    riscv_pkg::CsrDscratch1,  // 40
    riscv_pkg::CsrDscratch0,  // 39
    riscv_pkg::CsrDpc,  // 38
    riscv_pkg::CsrDcsr,  // 37
    riscv_pkg::CsrMperfCount,  // 36
    riscv_pkg::CsrMperfDataH,  // 35
    riscv_pkg::CsrMperfData,  // 34
    riscv_pkg::CsrMperfSel,  // 33
    riscv_pkg::CsrStimecmp,  // 32
    riscv_pkg::CsrMenvcfg,  // 31
    riscv_pkg::CsrSatp,  // 30
    riscv_pkg::CsrStval,  // 29
    riscv_pkg::CsrScause,  // 28
    riscv_pkg::CsrSepc,  // 27
    riscv_pkg::CsrSscratch,  // 26
    riscv_pkg::CsrScounteren,  // 25
    riscv_pkg::CsrStvec,  // 24
    riscv_pkg::CsrSip,  // 23
    riscv_pkg::CsrSie,  // 22
    riscv_pkg::CsrSstatus,  // 21
    riscv_pkg::CsrMip,  // 20
    riscv_pkg::CsrMtval,  // 19
    riscv_pkg::CsrMcause,  // 18
    riscv_pkg::CsrMepc,  // 17
    riscv_pkg::CsrMscratch,  // 16
    riscv_pkg::CsrMcountinhibit,  // 15
    riscv_pkg::CsrMcounteren,  // 14
    riscv_pkg::CsrMtvec,  // 13
    riscv_pkg::CsrMie,  // 12
    riscv_pkg::CsrMideleg,  // 11
    riscv_pkg::CsrMedeleg,  // 10
    riscv_pkg::CsrMisa,  // 9
    riscv_pkg::CsrMstatus,  // 8
    riscv_pkg::CsrMinstret,  // 7
    riscv_pkg::CsrInstret,  // 6
    riscv_pkg::CsrTime,  // 5
    riscv_pkg::CsrMcycle,  // 4
    riscv_pkg::CsrCycle,  // 3
    riscv_pkg::CsrFcsr,  // 2
    riscv_pkg::CsrFrm,  // 1
    riscv_pkg::CsrFflags  // 0
  };
  (* keep = "true" *) logic [15:0] read_addr_hi_onehot, read_addr_mid_onehot, read_addr_lo_onehot;
  assign read_addr_hi_onehot  = 16'(1) << i_csr_address[11:8];
  assign read_addr_mid_onehot = 16'(1) << i_csr_address[7:4];
  assign read_addr_lo_onehot  = 16'(1) << i_csr_address[3:0];
  // Each machine counter entry (0xB0n: mcycle, minstret, mhpmcounter3..10)
  // also answers its read-only user alias (0xC0n), which differs only in the
  // high nibble, so one select and one OR term serve both addresses. The
  // user-alias entries keep their place and read value with a zero select.
  localparam logic [NumReadCsrs-1:0] One = NumReadCsrs'(1);
  localparam logic [NumReadCsrs-1:0] ReadAnswersUserAlias =
      (One << 4) | (One << 7) | (One << 53) | (One << 54) | (One << 59) |
      (One << 60) | (One << 61) | (One << 62) | (One << 71) | (One << 72);
  localparam logic [NumReadCsrs-1:0] ReadUserAliasEntry =
      (One << 3) | (One << 6) | (One << 55) | (One << 56) | (One << 63) |
      (One << 64) | (One << 65) | (One << 66) | (One << 73) | (One << 74);
  (* keep = "true" *) logic [NumReadCsrs-1:0] read_csr_select;
  for (genvar k = 0; k < int'(NumReadCsrs); k++) begin : gen_read_select
    localparam logic [11:0] Addr = ReadCsrAddrs[12*k+:12];
    if (ReadUserAliasEntry[k]) begin : gen_alias_entry
      assign read_csr_select[k] = 1'b0;
    end else if (ReadAnswersUserAlias[k]) begin : gen_counter_entry
      assign read_csr_select[k] = i_csr_read_enable &&
          (read_addr_hi_onehot[Addr[11:8]] || read_addr_hi_onehot[4'hC]) &&
          read_addr_mid_onehot[Addr[7:4]] && read_addr_lo_onehot[Addr[3:0]];
    end else begin : gen_entry
      assign read_csr_select[k] = i_csr_read_enable && read_addr_hi_onehot[Addr[11:8]] &&
          read_addr_mid_onehot[Addr[7:4]] && read_addr_lo_onehot[Addr[3:0]];
    end
  end
  logic [XLEN-1:0] read_csr_value[NumReadCsrs];
  always_comb begin
    // F extension CSRs (with forwarding for pending flags).
    read_csr_value[0] = XLEN'({27'b0, fflags_forwarded});  // CsrFflags
    read_csr_value[1] = XLEN'({29'b0, frm});  // CsrFrm
    read_csr_value[2] = XLEN'({24'b0, frm, fflags_forwarded});  // CsrFcsr
    // Zicntr uses one 64-bit CSR per counter. ROB allocation rejects RV32
    // high-half addresses.
    read_csr_value[3] = XLEN'(cycle_counter[XLEN-1:0]);  // CsrCycle
    read_csr_value[4] = XLEN'(cycle_counter[XLEN-1:0]);  // CsrMcycle
    read_csr_value[5] = XLEN'(i_mtime[XLEN-1:0]);  // CsrTime
    read_csr_value[6] = XLEN'(instret_counter[XLEN-1:0]);  // CsrInstret
    read_csr_value[7] = XLEN'(instret_counter[XLEN-1:0]);  // CsrMinstret
    // Machine-mode CSRs.
    read_csr_value[8] = mstatus;  // CsrMstatus
    read_csr_value[9] = MisaValue;  // CsrMisa
    read_csr_value[10] = XLEN'(medeleg_q);  // CsrMedeleg
    read_csr_value[11] = mideleg;  // CsrMideleg
    read_csr_value[12] = mie;  // CsrMie
    read_csr_value[13] = mtvec;  // CsrMtvec
    read_csr_value[14] = XLEN'(mcounteren_q);  // CsrMcounteren
    read_csr_value[15] = mcountinhibit_value;  // CsrMcountinhibit
    read_csr_value[16] = mscratch;  // CsrMscratch
    read_csr_value[17] = mepc;  // CsrMepc
    read_csr_value[18] = mcause;  // CsrMcause
    read_csr_value[19] = mtval;  // CsrMtval
    read_csr_value[20] = mip;  // CsrMip
    // Supervisor CSRs (views and dedicated registers).
    read_csr_value[21] = sstatus;  // CsrSstatus
    read_csr_value[22] = sie_view;  // CsrSie
    read_csr_value[23] = sip_view;  // CsrSip
    read_csr_value[24] = stvec;  // CsrStvec
    read_csr_value[25] = XLEN'(scounteren_q);  // CsrScounteren
    read_csr_value[26] = sscratch;  // CsrSscratch
    read_csr_value[27] = sepc;  // CsrSepc
    read_csr_value[28] = scause;  // CsrScause
    read_csr_value[29] = stval;  // CsrStval
    read_csr_value[30] = satp;  // CsrSatp
    read_csr_value[31] = menvcfg;  // CsrMenvcfg
    read_csr_value[32] = stimecmp;  // CsrStimecmp
    // The profiling data CSRs are 32-bit halves even at RV64 (software
    // reads them in pairs), zero-extended to the bus. With UsePerfCsrHalf
    // the half was selected upstream when the commit address was
    // registered. Without counters (PERF_COUNTERS = 0) these read zero.
    read_csr_value[33] = perf_counter_select;  // CsrMperfSel
    // CsrMperfData
    read_csr_value[34] = !PerfCountersPresent ? '0 :
        XLEN'(UsePerfCsrHalf ? i_perf_counter_csr_half : i_perf_counter_data[31:0]);
    // CsrMperfDataH
    read_csr_value[35] = !PerfCountersPresent ? '0 :
        XLEN'(UsePerfCsrHalf ? i_perf_counter_csr_half : i_perf_counter_data[63:32]);
    read_csr_value[36] = !PerfCountersPresent ? '0 : XLEN'(i_perf_counter_count);  // CsrMperfCount
    // Debug Mode CSRs.
    read_csr_value[37] = dcsr;  // CsrDcsr
    read_csr_value[38] = dpc;  // CsrDpc
    read_csr_value[39] = dscratch0;  // CsrDscratch0
    read_csr_value[40] = dscratch1;  // CsrDscratch1
    read_csr_value[41] = XLEN'(i_dbg_data);  // CsrDdata
    read_csr_value[42] = senvcfg;  // CsrSenvcfg
    read_csr_value[43] = XLEN'(miselect_q);  // CsrMiselect
    read_csr_value[44] = i_m_ireg;  // CsrMireg
    read_csr_value[45] = XLEN'(i_m_topei);  // CsrMtopei
    read_csr_value[46] = mtopi;  // CsrMtopi
    read_csr_value[47] = '0;  // CsrMvien
    read_csr_value[48] = mvip;  // CsrMvip
    read_csr_value[49] = XLEN'(siselect_q);  // CsrSiselect
    read_csr_value[50] = i_s_ireg;  // CsrSireg
    read_csr_value[51] = XLEN'(i_s_topei);  // CsrStopei
    read_csr_value[52] = stopi;  // CsrStopi
    read_csr_value[53] = mhpmcounter[3-HpmFirst];  // CsrMhpmcounter3
    read_csr_value[54] = mhpmcounter[4-HpmFirst];  // CsrMhpmcounter4
    read_csr_value[55] = mhpmcounter[3-HpmFirst];  // CsrHpmcounter3
    read_csr_value[56] = mhpmcounter[4-HpmFirst];  // CsrHpmcounter4
    read_csr_value[57] = mhpmevent[3-HpmFirst];  // CsrMhpmevent3
    read_csr_value[58] = mhpmevent[4-HpmFirst];  // CsrMhpmevent4
    read_csr_value[59] = mhpmcounter[5-HpmFirst];  // CsrMhpmcounter5
    read_csr_value[60] = mhpmcounter[6-HpmFirst];  // CsrMhpmcounter6
    read_csr_value[61] = mhpmcounter[7-HpmFirst];  // CsrMhpmcounter7
    read_csr_value[62] = mhpmcounter[8-HpmFirst];  // CsrMhpmcounter8
    read_csr_value[63] = mhpmcounter[5-HpmFirst];  // CsrHpmcounter5
    read_csr_value[64] = mhpmcounter[6-HpmFirst];  // CsrHpmcounter6
    read_csr_value[65] = mhpmcounter[7-HpmFirst];  // CsrHpmcounter7
    read_csr_value[66] = mhpmcounter[8-HpmFirst];  // CsrHpmcounter8
    read_csr_value[67] = mhpmevent[5-HpmFirst];  // CsrMhpmevent5
    read_csr_value[68] = mhpmevent[6-HpmFirst];  // CsrMhpmevent6
    read_csr_value[69] = mhpmevent[7-HpmFirst];  // CsrMhpmevent7
    read_csr_value[70] = mhpmevent[8-HpmFirst];  // CsrMhpmevent8
    read_csr_value[71] = mhpmcounter[9-HpmFirst];  // CsrMhpmcounter9
    read_csr_value[72] = mhpmcounter[10-HpmFirst];  // CsrMhpmcounter10
    read_csr_value[73] = mhpmcounter[9-HpmFirst];  // CsrHpmcounter9
    read_csr_value[74] = mhpmcounter[10-HpmFirst];  // CsrHpmcounter10
    read_csr_value[75] = mhpmevent[9-HpmFirst];  // CsrMhpmevent9
    read_csr_value[76] = mhpmevent[10-HpmFirst];  // CsrMhpmevent10
    read_csr_value[77] = scountovf;  // CsrScountovf
    read_csr_value[78] = mstateen[0];  // CsrMstateen0
    read_csr_value[79] = mstateen[1];  // CsrMstateen1
    read_csr_value[80] = mstateen[2];  // CsrMstateen2
    read_csr_value[81] = mstateen[3];  // CsrMstateen3
    // sstateen0..3 are legal zero-only registers, so need no mux inputs.

  end
  always_comb begin
    csr_read_data_comb = '0;
    for (int k = 0; k < int'(NumReadCsrs); k++) begin
      csr_read_data_comb = csr_read_data_comb | ({XLEN{read_csr_select[k]}} & read_csr_value[k]);
    end
    csr_read_data_comb = csr_read_data_comb | vec_read_value;
  end

  // ==========================================================================
  // RVY capability CSRs
  // ==========================================================================
  // With RVY the code-pointer CSRs (mtvec, stvec, mepc, sepc, dpc) and the
  // scratch CSRs (mscratch, sscratch, dscratch0, dscratch1) are capabilities.
  // Their address halves are the XLEN registers above, with upstream's WARL
  // rules; rvy_csr_caps holds the rest of each (metadata, derived fields and
  // capability tag), the thread identifier capabilities mtidc, stidc and
  // utidc, and the read-only debug root drootc with its selector. It also
  // forms the capability a read of ddata returns from the metadata and tag
  // the debug module presents. It follows
  // the write arms of the address registers: a CSR instruction's write, then
  // the trap entry that saves the PCC to sepc, mepc or dpc.
  //
  // rvy_read_value is the value a CSR instruction reads with RVY: a
  // capability CSR's whole capability and, for every other CSR, the XLEN
  // value with zero metadata and no capability tag. Without RVY it has no
  // driver, and each use is under a constant riscv_pkg::RVY test.
  logic [riscv_pkg::ValW-1:0] rvy_read_value;
  if (riscv_pkg::RVY) begin : gen_rvy_csrs
    rvy_csr_caps u_rvy_csr_caps (
        .i_clk,
        .i_rst,
        .i_storage_csr_write(storage_csr_write),
        .i_debug_csr_write(debug_csr_write),
        .i_csr_write_intent(csr_write_intent),
        .i_csr_address,
        .i_csr_op,
        .i_csr_write_yval,
        .i_head_csr_address(i_rvy_head_csr_address),
        .i_head_csr_op(i_rvy_head_csr_op),
        .i_head_csr_yval(i_rvy_head_csr_yval),
        .i_fetch_translation_active(fetch_translation_active_q),
        .i_mtvec(mtvec),
        .i_stvec(stvec),
        .i_mepc(mepc),
        .i_sepc(sepc),
        .i_dpc(dpc),
        .i_mscratch(mscratch),
        .i_sscratch(sscratch),
        .i_dscratch0(dscratch0),
        .i_dscratch1(dscratch1),
        .i_trap_save_m,
        .i_trap_save_s,
        .i_trap_enter_d,
        .i_trap_pc,
        .i_pcc(i_rvy_pcc),
        .i_pcc_addr(i_rvy_pcc_addr),
        .i_dbg_data_cap(i_dbg_data[riscv_pkg::DbgDataW-1:XLEN]),
        .i_csr_read_enable,
        .i_csr_read_addr(csr_read_data_comb |
                         (XLEN'(i_csr_read_enable && (i_csr_address == riscv_pkg::CsrSstateen0) &&
                                rvy_sstateen0_tidc) << riscv_pkg::StateenTidcBit)),
        .o_csr_read_value(rvy_read_value),
        .o_mtvec_cap(o_rvy_mtvec_cap),
        .o_stvec_cap(o_rvy_stvec_cap),
        .o_mepc_cap(o_rvy_mepc_cap),
        .o_sepc_cap(o_rvy_sepc_cap),
        .o_dpc_cap(o_rvy_dpc_cap)
`ifdef FROST_RVY_HYBRID
        ,
        .i_int_mode(i_rvy_int_mode),
        .o_ddc_acc(o_rvy_ddc_acc),
        .o_ddc_yauth(o_rvy_ddc_yauth),
        .o_ddc_settling(o_rvy_ddc_settling),
        .i_debug_mode(debug_mode_q),
        .i_dret(i_dret_taken),
        .i_modesw_commit(i_rvy_modesw_commit),
        .i_modesw_int(i_rvy_modesw_int),
        .o_drootc_int(o_rvy_drootc_int)
`endif
    );
  end else begin : gen_no_rvy_csrs
    assign o_rvy_mtvec_cap = '0;
    assign o_rvy_stvec_cap = '0;
    assign o_rvy_mepc_cap  = '0;
    assign o_rvy_sepc_cap  = '0;
    assign o_rvy_dpc_cap   = '0;
  end

  logic [riscv_pkg::ValW-1:0] csr_read_data_reg;

  always_ff @(posedge i_clk) begin
    csr_read_data_reg <= riscv_pkg::RVY ? rvy_read_value : riscv_pkg::ValW'(csr_read_data_comb);
  end

  assign o_csr_read_data = csr_read_data_reg;
  assign o_csr_read_data_comb = riscv_pkg::RVY ? rvy_read_value[XLEN-1:0] : csr_read_data_comb;
  assign o_perf_counter_select = perf_counter_select[7:0];
  assign o_perf_cache_previous_select = perf_cache_previous_select;
  assign o_perf_snapshot_capture = PerfCountersPresent && i_csr_write_enable &&
                                   i_csr_read_enable &&
                                   (i_csr_address == riscv_pkg::CsrMperfCtl) &&
                                   mperfctl_new_value[0];

  // ===========================================================================
  // Formal Verification Properties
  // ===========================================================================
`ifdef FORMAL
`ifndef CSR_COMMIT_LOCAL_PROOF
`ifndef CSR_SSCOFPMF_PROOF

  initial assume (i_rst);

  reg f_past_valid;
  initial f_past_valid = 1'b0;
  always @(posedge i_clk) f_past_valid <= 1'b1;

  // Zicsr update of one CSR's value: CSRRW/I writes, CSRRS/I sets and
  // CSRRC/I clears bits; 00 (no write intent) keeps the value.
  function automatic logic [XLEN-1:0] f_zicsr(input logic [2:0] op, input logic [XLEN-1:0] old,
                                              input logic [XLEN-1:0] data);
    unique case (op[1:0])
      2'b01:   f_zicsr = data;
      2'b10:   f_zicsr = old | data;
      2'b11:   f_zicsr = old & ~data;
      default: f_zicsr = old;
    endcase
  endfunction
  wire [XLEN-1:0] f_vstart_next = f_zicsr(i_csr_op, XLEN'(vec_vstart), i_csr_write_data);
  wire [XLEN-1:0] f_vxsat_next = f_zicsr(i_csr_op, XLEN'(vec_vxsat), i_csr_write_data);
  wire [XLEN-1:0] f_vxrm_next = f_zicsr(i_csr_op, XLEN'(vec_vxrm), i_csr_write_data);
  wire [XLEN-1:0] f_vcsr_next = f_zicsr(i_csr_op, XLEN'({vec_vxrm, vec_vxsat}), i_csr_write_data);
  // A vector CSR write, derived from the commit inputs alone: a committed
  // access with write intent to vstart, vxsat, vxrm or vcsr that no trap
  // entry suppresses.
  wire f_vec_write = VECTOR && i_csr_write_enable && i_csr_read_enable &&
      (COMMIT_EXCLUDES_CONTROL_TAKE || !(i_trap_save_m || i_trap_save_s)) &&
      (i_csr_op[1:0] != 2'b00) &&
      (i_csr_address == riscv_pkg::CsrVstart || i_csr_address == riscv_pkg::CsrVxsat ||
       i_csr_address == riscv_pkg::CsrVxrm || i_csr_address == riscv_pkg::CsrVcsr);
  wire f_vmem_fault_write = VECTOR && i_vmem_fault_vstart_valid && i_trap_taken;
  // The fault's vstart write and VS update land on the following edge.
  reg f_vmem_fault_write_q = 1'b0;
  reg [15:0] f_vmem_fault_vstart_q = '0;
  // Two cycles of history, for the vtype tracker's reload below.
  reg f_past_valid2 = 1'b0;
  always @(posedge i_clk) begin
    f_vmem_fault_write_q  <= !i_rst && f_vmem_fault_write;
    f_vmem_fault_vstart_q <= i_vmem_fault_vstart;
    f_past_valid2         <= f_past_valid;
  end
  // The value a read of a vector CSR returns.
  wire [XLEN-1:0] f_vec_read =
      (i_csr_address == riscv_pkg::CsrVstart) ? XLEN'(vec_vstart) :
      (i_csr_address == riscv_pkg::CsrVxsat) ? XLEN'(vec_vxsat) :
      (i_csr_address == riscv_pkg::CsrVxrm) ? XLEN'(vec_vxrm) :
      (i_csr_address == riscv_pkg::CsrVcsr) ? XLEN'({vec_vxrm, vec_vxsat}) :
      (i_csr_address == riscv_pkg::CsrVl) ? XLEN'(vec_vl) :
      (i_csr_address == riscv_pkg::CsrVtype) ? vec_vtype :
      (i_csr_address == riscv_pkg::CsrVlenb) ? XLEN'(VLEN / 8) : '0;
  wire f_vec_addr = (i_csr_address == riscv_pkg::CsrVstart) ||
      (i_csr_address == riscv_pkg::CsrVxsat) || (i_csr_address == riscv_pkg::CsrVxrm) ||
      (i_csr_address == riscv_pkg::CsrVcsr) || (i_csr_address == riscv_pkg::CsrVl) ||
      (i_csr_address == riscv_pkg::CsrVtype) || (i_csr_address == riscv_pkg::CsrVlenb);

  // A committed minstret write in the previous cycle, and the value it wrote.
  logic f_minstret_written_q = 1'b0;
  logic [XLEN-1:0] f_minstret_value_q;
  always @(posedge i_clk) begin
    f_minstret_written_q <= !i_rst && minstret_write;
    f_minstret_value_q   <= csr_new_value;
  end

  wire f_envcfg_legal_write = storage_csr_write &&
      ((i_csr_address == riscv_pkg::CsrMenvcfg && priv_q == riscv_pkg::PrivM) ||
       (i_csr_address == riscv_pkg::CsrSenvcfg &&
        (priv_q == riscv_pkg::PrivM || priv_q == riscv_pkg::PrivS)));

  function automatic logic [XLEN-1:0] f_topi(input logic [XLEN-1:0] pending);
    integer best, rank;
    f_topi = '0;
    best   = 7;
    for (int id = 0; id < 14; id++) begin
      case (id)
        11: rank = 0;
        3: rank = 1;
        7: rank = 2;
        9: rank = 3;
        1: rank = 4;
        5: rank = 5;
        13: rank = 6;
        default: rank = 7;
      endcase
      if (pending[id] && rank < best) begin
        best   = rank;
        f_topi = (XLEN'(id) << 16) | XLEN'(1);
      end
    end
  endfunction
  function automatic logic f_ireg_legal(input logic [8:0] sel);
    f_ireg_legal = 1'b0;
    if (sel >= 9'h30 && sel < 9'h40) f_ireg_legal = !sel[0];
    if (sel >= 9'h70 && sel < 9'h80) f_ireg_legal = 1'b1;
    if (sel >= 9'h80 && sel < 9'h100) f_ireg_legal = !sel[0];
  endfunction
  always @(posedge i_clk) begin
    if (f_past_valid) begin
      assert (o_mireg_illegal == !f_ireg_legal(miselect_q));
      assert (o_sireg_illegal == (!f_ireg_legal(siselect_q) ||
          ((priv_q != riscv_pkg::PrivM) &&
           (!mstateen[0][60] ||
            (!mstateen[0][59] && (siselect_q >= 9'h30) && (siselect_q < 9'h40)) ||
            (!mstateen[0][58] && (siselect_q >= 9'h70) && (siselect_q < 9'h100))))));
      assert (o_stopei_illegal == ((priv_q != riscv_pkg::PrivM) && !mstateen[0][58]));
      assert (o_m_select_onehot == {miselect_q == 9'hC0, miselect_q == 9'h80,
          miselect_q == 9'h72, miselect_q == 9'h70});
      assert (o_s_select_onehot == {siselect_q == 9'hC0, siselect_q == 9'h80,
          siselect_q == 9'h72, siselect_q == 9'h70});
      assert (mtopi == f_topi(mip & mie & ~mideleg));
      assert (stopi == f_topi(mip & mie & mideleg));
      assert (mvip == ((XLEN'(mip_ssip) << 1) |
          (XLEN'(!menvcfg_stce && mip_stip) << 5) | (XLEN'(mip_seip) << 9)));
      if (!csr_write_intent || !i_csr_write_enable || !i_csr_read_enable)
        assert (!(o_m_topei_claim || o_s_topei_claim || o_m_ireg_we || o_s_ireg_we));
      if (i_csr_read_enable) begin
        case (i_csr_address)
          riscv_pkg::CsrMtopi: begin
            assert (o_csr_read_data_comb == f_topi(mip & mie & ~mideleg));
          end
          riscv_pkg::CsrStopi: begin
            assert (o_csr_read_data_comb == f_topi(mip & mie & mideleg));
          end
          riscv_pkg::CsrMvien: begin
            assert (o_csr_read_data_comb == '0);
          end
          riscv_pkg::CsrMvip: begin
            assert (o_csr_read_data_comb == mvip);
          end
          riscv_pkg::CsrMiselect: begin
            assert (o_csr_read_data_comb == XLEN'(miselect_q));
          end
          riscv_pkg::CsrSiselect: begin
            assert (o_csr_read_data_comb == XLEN'(siselect_q));
          end
          riscv_pkg::CsrMtopei: begin
            assert (o_csr_read_data_comb == XLEN'(i_m_topei));
          end
          riscv_pkg::CsrStopei: begin
            assert (o_csr_read_data_comb == XLEN'(i_s_topei));
          end
          riscv_pkg::CsrMireg: begin
            assert (o_csr_read_data_comb == i_m_ireg);
          end
          riscv_pkg::CsrSireg: begin
            assert (o_csr_read_data_comb == i_s_ireg);
          end
          default: ;
        endcase
      end
      if ($past(i_rst)) begin
        assert ((miselect_q == '0) && (siselect_q == '0));
      end else begin
        if ($past(storage_csr_write && i_csr_address == riscv_pkg::CsrMiselect))
          assert (miselect_q == (($past(miselect_new) > 511) ? 9'h1FF : 9'($past(miselect_new))));
          else assert (miselect_q == $past(miselect_q));
        if ($past(storage_csr_write && i_csr_address == riscv_pkg::CsrSiselect))
          assert (siselect_q == (($past(siselect_new) > 511) ? 9'h1FF : 9'($past(siselect_new))));
          else assert (siselect_q == $past(siselect_q));
        if ($past(storage_csr_write && i_csr_address == riscv_pkg::CsrMvip)) begin
          assert (mip_ssip == $past(csr_new_value[1]));
          assert (mip_seip == $past(csr_new_value[9]));
          assert (mip_stip == ($past(menvcfg_stce) ? $past(mip_stip) : $past(csr_new_value[5])));
        end
        if ($past(storage_csr_write && i_csr_address == riscv_pkg::CsrMip)) begin
          assert (mip_ssip == $past(csr_new_value[1]));
          assert (mip_seip == $past(csr_new_value[9]));
          assert (mip_stip == ($past(menvcfg_stce) ? $past(mip_stip) : $past(csr_new_value[5])));
        end
      end
      cover (o_m_topei_claim);
      cover (o_s_topei_claim && priv_q == riscv_pkg::PrivS);
      cover (mtopi == XLEN'(32'h000B_0001) && stopi == XLEN'(32'h0009_0001));
      cover (miselect_q == 9'h1FF && siselect_q == 9'h72);
    end
  end

  // Structural constraints
  always_comb begin
    assume (!(i_trap_taken && i_mret_taken));
    // A vector-config commit never meets a CSR instruction's write.
    assume (!(i_vcfg_commit.valid && i_csr_write_enable));
    // Vector arithmetic, vector store and vector-config instructions retire
    // one at a time, never beside a CSR instruction or a head-faulting vector
    // memory op.
    assume (!(i_varith_commit && (i_csr_write_enable || i_vcfg_commit.valid)));
    assume (!(i_vtox_commit &&
              (i_csr_write_enable || i_vcfg_commit.valid || i_varith_commit ||
               i_vstore_commit || i_vmem_fault_vstart_valid)));
    assume (!(i_vstore_commit &&
              (i_csr_write_enable || i_vcfg_commit.valid || i_varith_commit || i_vtox_commit)));
    assume (!(i_vmem_fault_vstart_valid &&
              (i_csr_write_enable || i_vcfg_commit.valid || i_varith_commit ||
               i_vtox_commit || i_vstore_commit)));
    // A head-executed vector load writes registers while it is the oldest
    // instruction, after older CSR writes have completed.
    assume (!(i_vmem_vs_dirty && i_csr_write_enable));
    // A trimmed vl arrives with the load's own retirement only.
    assume (!i_vl_trim_valid || (i_varith_commit && !i_vcfg_commit.valid &&
                                 !i_csr_write_enable && i_vl_trim <= 16'(VLEN)));
    // vl and VLMAX are element counts, at most VLEN (SEW 8, LMUL 8).
    assume (i_vcfg_commit.vlmax <= 16'(VLEN) && i_vcfg_commit.vl <= i_vcfg_commit.vlmax);
    assume (!(i_trap_taken && i_sret_taken));
    // Debug Mode: DRET is one of the mutually exclusive xRETs and only
    // executes in Debug Mode (the ROB allocation check); a Debug Mode entry
    // never steers to S and never happens in Debug Mode (the trap unit
    // re-parks without a CSR write instead).
    assume (!(i_dret_taken && (i_trap_taken || i_mret_taken || i_sret_taken)));
    assume (!(i_dret_taken && i_csr_write_enable));
    assume (!(i_dret_taken && !debug_mode_q));
    assume (!(i_trap_taken && i_trap_to_d && i_trap_to_s));
    assume (!(i_trap_taken && i_trap_to_d && debug_mode_q));
    // The trap unit builds the entry enables from the same take as the trap
    // inputs.
    a_trap_save_m :
    assume (i_trap_save_m == (i_trap_taken && !i_trap_to_d && !i_trap_to_s));
    a_trap_save_s :
    assume (i_trap_save_s == (i_trap_taken && !i_trap_to_d && i_trap_to_s));
    a_trap_enter_d :
    assume (i_trap_enter_d == (i_trap_taken && i_trap_to_d));
    assume (!(i_mret_taken && i_sret_taken));
    assume (!(i_trap_taken && i_csr_write_enable));
    // Nothing retires or writes a CSR in the cycle after a trap entry (the
    // entry holds commit and flushes), so a vector memory fault's registered
    // vstart write meets no other vector CSR update.
    assume (!(f_vmem_fault_write_q && (i_csr_write_enable || i_vcfg_commit.valid ||
                                       i_varith_commit || i_vtox_commit || i_vstore_commit)));
    assume (!(i_mret_taken && i_csr_write_enable));
    assume (!(i_sret_taken && i_csr_write_enable));
    // Delegated traps only enter from below M (the trap unit never asserts
    // i_trap_to_s for an M-mode trap: medeleg applies only when priv < M and
    // S-target interrupts are never taken in M).
    assume (!(i_trap_taken && i_trap_to_s && (priv_q == riscv_pkg::PrivM)));
    // SRET only executes from S or M (a U-mode SRET is captured as illegal at
    // ROB allocation and never reaches the trap unit).
    assume (!(i_sret_taken && (priv_q == riscv_pkg::PrivU)));
    // FP-state commit pulses never coincide with a CSR commit: CSR ops are
    // head-serialized and retire 1-wide in cpu_ooo, so no FP instruction
    // commits in the same cycle (the FS Dirty-setting logic relies on this).
    assume (!(i_fp_dest_write && i_csr_write_enable));
    assume (!(i_fp_flags_valid && i_csr_write_enable));
    // Flag accesses wait for vector completion. Other accesses are free here,
    // including status writes, to check their concurrent-update priorities.
    assume (!(vec_fp_flags_active && i_csr_write_enable &&
              (i_csr_address == riscv_pkg::CsrFflags || i_csr_address == riscv_pkg::CsrFcsr)));
    // PCs are at least 2-byte aligned (compressed extension minimum)
    assume (i_trap_pc[0] == 1'b0);
  end

  always @(posedge i_clk) begin
    if (f_past_valid && !i_rst && $past(!i_rst)) begin
      // Privilege register invariant: 2'b10 is unreachable (trap entry
      // installs M or S, xRET installs a folded MPP / 1-bit SPP, and the
      // MPP WARL fold never stores 2'b10).
      p_priv_valid : assert (priv_q != 2'b10);
      // The fetch duplicate must equal architectural privilege.
      p_fetch_priv_replica_exact : assert (fetch_priv_q == priv_q);
      // Ssnpm: PMM includes the preceding edge's CSR write. Privilege and
      // MXR follow the data-state pipeline, whose transitions flush issue.
      p_pm_mode_exact :
      assert (o_mmu_pm_mode == ((($past(
          mstatus_mprv ? mstatus_mpp : priv_q
      ) == riscv_pkg::PrivU) && !$past(
          mstatus_mxr
      ) && $past(
          pm_pointer_mode
      )) ? senvcfg_pmm : 2'b00));
      p_pm_mode_not_reserved : assert (o_mmu_pm_mode != 2'b01);
      p_pmm_not_reserved : assert (senvcfg_pmm != 2'b01);

      // Access privilege is enforced by the ROB, not by this standalone file.
      // A legal envcfg write cannot change permission in the executing mode:
      // menvcfg is M-only; senvcfg is M/S-only and gates only U. The same
      // holds for the Zicbom gates (CBCFE, CBIE) beside CBZE.
      if ($past(f_envcfg_legal_write) && priv_q == $past(priv_q)) begin
        p_envcfg_write_preserves_current_cbo_gate :
        assert ({o_cbo_zero_illegal, o_cbo_cf_illegal, o_cbo_inval_illegal, o_cbo_inval_flush} ==
                $past(
            {o_cbo_zero_illegal, o_cbo_cf_illegal, o_cbo_inval_illegal, o_cbo_inval_flush}
        ));
      end

      // Debug Mode entry: dpc/dcsr record the resume state, priv
      // becomes M, and no M/S trap-stack register moves.
      if ($past(i_trap_taken && i_trap_to_d)) begin
        p_dentry_sets_mode : assert (debug_mode_q);
        p_dentry_saves_dpc : assert (dpc == {$past(i_trap_pc[XLEN-1:1]), 1'b0});
        p_dentry_saves_cause : assert (dcsr_cause == $past(i_trap_dbg_cause));
        p_dentry_saves_prv : assert (dcsr_prv == $past(priv_q));
        p_dentry_enters_m : assert (priv_q == riscv_pkg::PrivM);
        p_dentry_keeps_mepc : assert (mepc == $past(mepc));
        p_dentry_keeps_sepc : assert (sepc == $past(sepc));
        p_dentry_keeps_mie : assert (mstatus_mie == $past(mstatus_mie));
        p_dentry_keeps_mpp : assert (mstatus_mpp == $past(mstatus_mpp));
        p_dentry_keeps_mcause : assert (mcause == $past(mcause));
      end
      // DRET: leave Debug Mode, restore dcsr.prv, clear MPRV below M.
      if ($past(i_dret_taken)) begin
        p_dret_clears_mode : assert (!debug_mode_q);
        p_dret_restores_priv : assert (priv_q == $past(dcsr_prv));
        if ($past(dcsr_prv != riscv_pkg::PrivM)) begin
          p_dret_clears_mprv : assert (!mstatus_mprv);
        end
        p_dret_keeps_mie : assert (mstatus_mie == $past(mstatus_mie));
        p_dret_keeps_mpp : assert (mstatus_mpp == $past(mstatus_mpp));
      end
      // The mode only moves on entry/DRET.
      if ($past(!(i_trap_taken && i_trap_to_d) && !i_dret_taken)) begin
        p_debug_mode_stable : assert (debug_mode_q == $past(debug_mode_q));
      end
      // M-target trap saves state: mepc/mcause/mtval and the M trap stack.
      if ($past(i_trap_taken && !i_trap_to_s && !i_trap_to_d)) begin
        p_trap_saves_mepc : assert (mepc == $past(i_trap_pc));
        p_trap_saves_mcause : assert (mcause == $past(i_trap_cause));
        p_trap_saves_mtval : assert (mtval == $past(i_trap_value));
        p_trap_clears_mie : assert (!mstatus_mie);
        p_trap_saves_mpie : assert (mstatus_mpie == $past(mstatus_mie));
        p_trap_saves_mpp : assert (mstatus_mpp == $past(priv_q));
        p_trap_enters_m : assert (priv_q == riscv_pkg::PrivM);
        // The S trap stack is untouched by an M-target entry.
        p_trap_m_keeps_sepc : assert (sepc == $past(sepc));
        p_trap_m_keeps_sie : assert (mstatus_sie == $past(mstatus_sie));
      end

      // Delegated (S-target) trap saves the S side and leaves the M side.
      if ($past(i_trap_taken && i_trap_to_s)) begin
        p_strap_saves_sepc : assert (sepc == $past(i_trap_pc));
        p_strap_saves_scause : assert (scause == $past(i_trap_cause));
        p_strap_saves_stval : assert (stval == $past(i_trap_value));
        p_strap_clears_sie : assert (!mstatus_sie);
        p_strap_saves_spie : assert (mstatus_spie == $past(mstatus_sie));
        p_strap_saves_spp : assert (mstatus_spp == $past(priv_q == riscv_pkg::PrivS));
        p_strap_enters_s : assert (priv_q == riscv_pkg::PrivS);
        p_strap_keeps_mepc : assert (mepc == $past(mepc));
        p_strap_keeps_mie : assert (mstatus_mie == $past(mstatus_mie));
        p_strap_keeps_mpp : assert (mstatus_mpp == $past(mstatus_mpp));
      end

      // MRET restores MIE: after MRET, MIE = old MPIE, MPIE = 1, priv = old
      // MPP, MPP = U; MPRV clears when leaving M.
      if ($past(i_mret_taken)) begin
        p_mret_restores_mie : assert (mstatus_mie == $past(mstatus_mpie));
        p_mret_sets_mpie : assert (mstatus_mpie);
        p_mret_restores_priv : assert (priv_q == $past(mstatus_mpp));
        p_mret_clears_mpp : assert (mstatus_mpp == riscv_pkg::PrivU);
        if ($past(mstatus_mpp != riscv_pkg::PrivM)) begin
          p_mret_clears_mprv : assert (!mstatus_mprv);
        end
      end

      // SRET restores SIE: after SRET, SIE = old SPIE, SPIE = 1, priv =
      // SPP?S:U, SPP = U, MPRV = 0 (always leaves to <= S).
      if ($past(i_sret_taken)) begin
        p_sret_restores_sie : assert (mstatus_sie == $past(mstatus_spie));
        p_sret_sets_spie : assert (mstatus_spie);
        p_sret_restores_priv :
        assert (priv_q == ($past(mstatus_spp) ? riscv_pkg::PrivS : riscv_pkg::PrivU));
        p_sret_clears_spp : assert (!mstatus_spp);
        p_sret_clears_mprv : assert (!mstatus_mprv);
        // The M trap stack is untouched by SRET.
        p_sret_keeps_mie : assert (mstatus_mie == $past(mstatus_mie));
        p_sret_keeps_mpp : assert (mstatus_mpp == $past(mstatus_mpp));
      end

      // A counter write replaces the increment; a pure read preserves it.
      // Write intent depends on the encoding, even with zero write data.
      p_counter_pure_read_is_not_a_write :
      assert (!($past(
          i_csr_write_enable && i_csr_read_enable && (i_csr_op[1:0] == 2'b00)
      ) && ($past(
          mcycle_write
      ) || $past(
          minstret_write
      ))));
      p_counter_zero_set_clear_is_a_write :
      assert (!$past(
          i_csr_write_enable && i_csr_read_enable && i_csr_op[1] && (i_csr_write_data == '0) &&
          (i_csr_address == riscv_pkg::CsrMinstret)
      ) || $past(
          minstret_write
      ));
      if ($past(mcycle_write)) begin
        p_mcycle_write : assert (cycle_counter == $past(csr_new_value));
      end else if ($past(mcountinhibit_cy)) begin
        p_cycle_inhibited : assert (cycle_counter == $past(cycle_counter));
      end else begin
        p_cycle_increments : assert (cycle_counter == $past(cycle_counter) + 64'd1);
      end

      // Staging preserves every count except those inhibited or replaced by
      // a minstret write. Without writes or inhibit:
      //   instret_counter(T) == instret_counter(T-1) + retired_count(T-2)
      // CSR serialization hides this delay; see Instructions Retired Counter.
      p_instret_stage_follows :
      assert (instruction_retired_count_q == (($past(
          mcountinhibit_ir
      ) || $past(
          minstret_write
      )) ? 2'd0 : $past(
          i_instruction_retired_count
      )));
      // Zicsr: the write takes the place of the writer's own increment, so
      // one edge after the write, with no second write, the counter still
      // holds the written value.
      if ($past(f_minstret_written_q) && !$past(minstret_write)) begin
        p_minstret_write_replaces_own_count : assert (instret_counter == $past(f_minstret_value_q));
      end
      if ($past(minstret_write)) begin
        p_minstret_write : assert (instret_counter == $past(csr_new_value));
      end else begin
        p_instret_applies_staged_count :
        assert (instret_counter == $past(
            instret_counter
        ) + 64'($past(
            instruction_retired_count_q
        )));
      end

      // mcountinhibit: a committed write installs {IR, CY} from
      // csr_new_value bits 2 and 0; nothing else changes it.
      if ($past(
              i_csr_write_enable && i_csr_read_enable &&
              (i_csr_address == riscv_pkg::CsrMcountinhibit)
          )) begin
        p_mcountinhibit_write :
        assert ({mcountinhibit_ir, mcountinhibit_cy} == {$past(
            csr_new_value[2]
        ), $past(
            csr_new_value[0]
        )});
      end else begin
        p_mcountinhibit_stable :
        assert ({mcountinhibit_ir, mcountinhibit_cy} == $past(
            {mcountinhibit_ir, mcountinhibit_cy}
        ));
      end

      if ($past(
              vec_fp_flags_active &&
                !(i_csr_write_enable && i_csr_read_enable &&
                  (i_csr_address == riscv_pkg::CsrFflags || i_csr_address == riscv_pkg::CsrFcsr))
          )) begin
        p_vec_fflags_accumulate :
        assert (fflags == ($past(
            fflags
        ) | $past(
            i_vec_fp_flags
        ) | ($past(
            fp_flags_valid_eff
        ) ? 5'($past(
            i_fp_flags
        )) : 5'b0)));
      end

      // Without a CSR write or effective flag input, fflags stays unchanged.
      if ($past(
              !fp_flags_valid_eff && !vec_fp_flags_active &&
          !(i_csr_write_enable && i_csr_read_enable &&
          (i_csr_address == riscv_pkg::CsrFflags || i_csr_address == riscv_pkg::CsrFcsr))
          )) begin
        p_fflags_sticky : assert (fflags == $past(fflags));
      end

      // Only CSR writes change mcounteren; WARL discards bits above [10:0].
      if ($past(
              i_csr_write_enable && i_csr_read_enable && (i_csr_address == riscv_pkg::CsrMcounteren)
          )) begin
        p_mcounteren_write : assert (mcounteren_q == $past(csr_new_value[CounterMaskBits-1:0]));
      end else begin
        p_mcounteren_stable : assert (mcounteren_q == $past(mcounteren_q));
      end

      // Vector CSR storage: each write installs the Zicsr result over that
      // register's old value (computed here independently of the RTL's RMW),
      // every other cycle keeps the value, and an access whose csr_op[1:0] is
      // 00 (no write intent) never changes it.
      if ($past(
              VECTOR && (i_vcfg_commit.valid || i_varith_commit || i_vtox_commit || i_vstore_commit)
          )) begin
        p_vstart_vcfg_clear : assert (vec_vstart == '0);
      end else if ($past(f_vmem_fault_write_q)) begin
        p_vstart_vmem_fault_write :
        assert (vec_vstart == $past(f_vmem_fault_vstart_q[VstartBits-1:0]));
      end else if ($past(f_vec_write && i_csr_address == riscv_pkg::CsrVstart)) begin
        p_vstart_write : assert (vec_vstart == $past(f_vstart_next[VstartBits-1:0]));
      end else begin
        p_vstart_stable : assert (vec_vstart == $past(vec_vstart));
      end
      // The dispatch-side vtype tracker reloads |vstart in the second cycle
      // after a trap entry: a vector memory fault's vstart is in place then.
      if (f_past_valid2 && $past(!i_rst, 2) && $past(f_vmem_fault_write, 2)) begin
        p_vstart_at_tracker_reload :
        assert (vec_vstart == $past(i_vmem_fault_vstart[VstartBits-1:0], 2));
      end
      if ($past(f_vec_write && i_csr_address == riscv_pkg::CsrVxsat)) begin
        p_vxsat_write : assert (vec_vxsat == $past(f_vxsat_next[0]));
      end else if ($past(f_vec_write && i_csr_address == riscv_pkg::CsrVcsr)) begin
        p_vxsat_vcsr_write : assert (vec_vxsat == $past(f_vcsr_next[0]));
      end else if ($past(VECTOR && i_vec_vxsat_set)) begin
        p_vxsat_accumulate : assert (vec_vxsat);
      end else begin
        p_vxsat_stable : assert (vec_vxsat == $past(vec_vxsat));
      end
      if ($past(f_vec_write && i_csr_address == riscv_pkg::CsrVxrm)) begin
        p_vxrm_write : assert (vec_vxrm == $past(f_vxrm_next[1:0]));
      end else if ($past(f_vec_write && i_csr_address == riscv_pkg::CsrVcsr)) begin
        p_vxrm_vcsr_write : assert (vec_vxrm == $past(f_vcsr_next[2:1]));
      end else begin
        p_vxrm_stable : assert (vec_vxrm == $past(vec_vxrm));
      end
      if ($past(
              i_csr_op[1:0] == 2'b00 && !i_vcfg_commit.valid && !i_varith_commit &&
                !i_vtox_commit && !i_vec_vxsat_set && !i_vstore_commit && !f_vmem_fault_write_q &&
                !i_vmem_vs_dirty
          )) begin
        p_vec_read_only_access :
        assert ({vec_vstart, vec_vxsat, vec_vxrm, mstatus_vs} == $past(
            {vec_vstart, vec_vxsat, vec_vxrm, mstatus_vs}
        ));
      end
      // The RTL's write enable equals the one derived from the inputs.
      p_vec_write_enable : assert (vec_csr_write == f_vec_write);

      // A vector state change sets VS Dirty; a status CSR write installs VS.
      // Scalar-result and store retirement dirty VS only when clearing vstart.
      if ($past(
              status_csr_write &&
              (!VECTOR || (i_csr_op[1:0] == 2'b01) ||
               ((i_csr_op[1:0] != 2'b00) && |i_csr_write_data[riscv_pkg::MstatusVsLo+:2])) &&
              (i_csr_address == riscv_pkg::CsrMstatus || i_csr_address == riscv_pkg::CsrSstatus)
          )) begin
        p_vs_status_write :
        assert (!VECTOR || mstatus_vs == $past(csr_new_value[riscv_pkg::MstatusVsLo+:2]));
      end else if ($past(
              vec_csr_write || (VECTOR && (i_vcfg_commit.valid || i_varith_commit ||
                  i_vec_vxsat_set || ((i_vtox_commit || i_vstore_commit) && vec_vstart != 0) ||
                  i_vmem_vs_dirty)) ||
              f_vmem_fault_write_q
          )) begin
        p_vs_dirty_set : assert (mstatus_vs == FsDirty);
      end else begin
        p_vs_stable : assert (mstatus_vs == $past(mstatus_vs));
      end

      // FP-state writes set Dirty. Status CSR writes install FS; trap entry
      // and xRET preserve it for the OS's context-save decision.
      if ($past(i_fp_dest_write || i_fp_flags_valid || vec_fp_flags_active)) begin
        p_fs_dirty_set : assert (mstatus_fs == FsDirty);
      end else if ($past(
              i_csr_write_enable && i_csr_read_enable &&
              (i_csr_address == riscv_pkg::CsrFflags || i_csr_address == riscv_pkg::CsrFrm ||
               i_csr_address == riscv_pkg::CsrFcsr)
          )) begin
        if ($past(i_csr_op[1:0] == 2'b00)) begin
          p_fp_csr_read_preserves_fs : assert (mstatus_fs == $past(mstatus_fs));
        end else begin
          p_fp_csr_write_sets_fs_dirty : assert (mstatus_fs == FsDirty);
        end
      end else if ($past(
              i_csr_write_enable && i_csr_read_enable &&
              ((i_csr_address == riscv_pkg::CsrMstatus) ||
               (i_csr_address == riscv_pkg::CsrSstatus))
          )) begin
        p_fs_csr_write : assert (mstatus_fs == $past(csr_new_value[14:13]));
      end else begin
        p_fs_stable : assert (mstatus_fs == $past(mstatus_fs));
      end
    end

    // Check reset values on deassertion; $past(!i_rst) would be vacuous here.
    if (f_past_valid && !i_rst && $past(i_rst)) begin
      p_reset_cycle : assert (cycle_counter == 64'd0);
      p_reset_instret : assert (instret_counter == 64'd0);
      p_reset_instret_stage : assert (instruction_retired_count_q == 2'd0);
      p_reset_mie : assert (!mstatus_mie);
      p_reset_mpie : assert (!mstatus_mpie);
      p_reset_fflags : assert (fflags == 5'b0);
      p_reset_frm : assert (frm == 3'b0);
      p_reset_mcounteren : assert (&mcounteren_q);
      p_reset_mcountinhibit :
      assert (!mcountinhibit_cy && !mcountinhibit_ir && (mcountinhibit_hpm == '0));
      p_reset_scounteren : assert (&scounteren_q);
      // HPM selectors, profiling validity and Sscofpmf state clear on reset.
      p_reset_hpm :
      assert ((hpm_select == '0) && (hpm_alt == '0) && (hpm_perf == '0) && (hpm_perf_idx == '0) &&
              (hpm_perf_valid_q == '0) && (hpm_of == '0) && (hpm_minh == '0) && (hpm_sinh == '0) &&
              (hpm_uinh == '0) && (mhpmcounter == '0) && !hpm_lcof_request_q);
      // FS resets to Initial (not Off) so FP runs without OS setup.
      p_reset_fs : assert (mstatus_fs == FsInitial);
      // VS resets to Off and the vector CSRs to zero (vill aside).
      p_reset_vs :
      assert (mstatus_vs == FsOff && vec_vstart == '0 && !vec_vxsat && vec_vxrm == 2'b00);
      p_reset_vl_vtype :
      assert (vec_vl == '0 && vec_vtype == (VECTOR ? {1'b1, {(XLEN - 1) {1'b0}}} : '0));
      p_reset_priv : assert (priv_q == riscv_pkg::PrivM);
      p_reset_fetch_priv : assert (fetch_priv_q == riscv_pkg::PrivM);
      p_reset_sie : assert (!mstatus_sie && !mstatus_spie && !mstatus_spp);
      p_reset_deleg :
      assert ((medeleg_q == '0) && !mideleg_ssi && !mideleg_sti && !mideleg_sei && !mideleg_lcofi);
      p_reset_sp_pending : assert (!mip_ssip && !mip_stip && !mip_seip && !mip_lcofip);
      p_reset_lcofie : assert (!mie_lcofie);
      p_reset_satp : assert (!satp_mode_sv39 && (satp_ppn == '0));
      p_reset_flush_req : assert (!csr_translation_flush_req_q);
      p_reset_debug : assert (!debug_mode_q && !dcsr_step && (dcsr_prv == riscv_pkg::PrivM));
    end

    if (!i_rst) begin
      // mepc alignment: bit 0 always clear (2-byte aligned for C extension).
      p_mepc_aligned : assert (mepc[0] == 1'b0);
      p_dpc_aligned : assert (dpc[0] == 1'b0);
      // RVY (formal/csr_file_rvy.sby): menvcfg.Y and senvcfg.Y are read-only
      // one, and there is no pointer masking, so senvcfg.PMM is read-only
      // zero and the data path's mode stays off. With Zyhybrid PMM is
      // implemented (p_pm_mode_exact) and Capability Pointer Mode ignores it.
      if (riscv_pkg::RVY && !riscv_pkg::RVYHybrid) begin
        p_rvy_envcfg_y :
        assert (menvcfg[riscv_pkg::EnvcfgYBit] && senvcfg[riscv_pkg::EnvcfgYBit]);
        p_rvy_pmm_zero :
        assert ((senvcfg[riscv_pkg::EnvcfgPmmLsb+:2] == riscv_pkg::EnvcfgPmmOff) &&
                (o_mmu_pm_mode == riscv_pkg::EnvcfgPmmOff));
      end
      if (riscv_pkg::RVY) begin
        // misa is read-only and its Y bit (24) is one: a read returns the
        // RV64 IMAFDC + B + S + U value with Y, V when it is advertised and X
        // with the profiling counters, whatever was written.
        if (i_csr_read_enable && (i_csr_address == riscv_pkg::CsrMisa))
          p_rvy_misa_y :
          assert (o_csr_read_data_comb == (64'h8000_0000_0114_112F |
                                           (64'(VECTOR && VECTOR_ADVERTISE) << 21) |
                                           (64'(PerfCountersPresent) << 23)));
        // A CSR that is not a capability reads with zero metadata and no
        // capability tag: the address half is the whole value.
        if ((i_csr_address != riscv_pkg::CsrMtvec) && (i_csr_address != riscv_pkg::CsrStvec) &&
            (i_csr_address != riscv_pkg::CsrMepc) && (i_csr_address != riscv_pkg::CsrSepc) &&
            (i_csr_address != riscv_pkg::CsrMscratch) &&
            (i_csr_address != riscv_pkg::CsrSscratch) && (i_csr_address != riscv_pkg::CsrDpc) &&
            (i_csr_address != riscv_pkg::CsrDscratch0) &&
            (i_csr_address != riscv_pkg::CsrDscratch1) &&
            (i_csr_address != riscv_pkg::CsrMtidc) && (i_csr_address != riscv_pkg::CsrStidc) &&
            (i_csr_address != riscv_pkg::CsrUtidc) && (i_csr_address != riscv_pkg::CsrDrootc) &&
`ifdef FROST_RVY_HYBRID
            (i_csr_address != riscv_pkg::CsrDdc) && (i_csr_address != riscv_pkg::CsrDddc) &&
`endif
            (i_csr_address != riscv_pkg::CsrDdata))
          p_rvy_scalar_csr_read : assert (riscv_pkg::val_is_scalar(rvy_read_value));
      end
      p_dcsr_prv_valid : assert (dcsr_prv != 2'b10);

      // SD (mstatus top bit) is set while FS or VS is Dirty, and the
      // exported gate signals are exactly FS==Off and VS==Off.
      p_sd_mirrors_fs : assert (mstatus[XLEN-1] == ((mstatus_fs == FsDirty) || vs_dirty));
      p_sstatus_sd : assert (sstatus[XLEN-1] == mstatus[XLEN-1]);
      // Only a vector-config commit changes vtype, and vl changes only on
      // such a commit (vill alone for an illegal vtype, min(vl, VLMAX) for
      // the keep form, the new vl otherwise) or to the trimmed vl of a
      // retiring fault-only-first load.
      if (!f_past_valid || $past(i_rst)) begin
        // vl and vtype were just reset (p_reset_vl_vtype).
      end else if ($past(VECTOR && i_vcfg_commit.valid)) begin
        p_vtype_vcfg :
        assert (vec_vtype == (!riscv_pkg::ZvvmState ?
            {$past(i_vcfg_commit.vill), 55'b0, $past(i_vcfg_commit.vtype)} :
            $past(i_vcfg_commit.vill) ? {1'b1, {(XLEN - 1) {1'b0}}} :
            {1'b0, riscv_pkg::zvvm_lambda_code($past(i_vcfg_commit.vtype[5:3])),
             ($past(i_vcfg_commit.written) ?
                 {$past(i_vcfg_commit.bs), $past(i_vcfg_commit.altfmt_a),
                  $past(i_vcfg_commit.altfmt_b)} :
                 $past(vec_vtype[59:57])),
             49'b0, $past(i_vcfg_commit.vtype)}));
        if ($past(i_vcfg_commit.keep)) begin
          p_vl_vcfg_keep :
          assert (XLEN'(vec_vl) == (($past(
              XLEN'(vec_vl)
          ) > $past(
              XLEN'(i_vcfg_commit.vlmax)
          )) ? $past(
              XLEN'(i_vcfg_commit.vlmax)
          ) : $past(
              XLEN'(vec_vl)
          )));
        end else begin
          p_vl_vcfg : assert (XLEN'(vec_vl) == $past(XLEN'(i_vcfg_commit.vl[VlBits-1:0])));
        end
      end else begin
        p_vl_stable_or_trim :
        assert (vec_vl == ($past(
            VECTOR && i_vl_trim_valid
        ) ? $past(
            i_vl_trim[VlBits-1:0]
        ) : $past(
            vec_vl
        )));
        p_vtype_stable : assert (vec_vtype == $past(vec_vtype));
      end
      // The vector read port answers exactly the vector CSR it is asked for.
      // A vector CSR read reaches the combinational output in its cycle and the
      // registered output on the next.
      if (VECTOR && i_csr_read_enable && f_vec_addr) begin
        p_read_comb_output : assert (o_csr_read_data_comb == f_vec_read);
      end
      if ($past(VECTOR && i_csr_read_enable && f_vec_addr)) begin
        p_read_registered_output : assert (o_csr_read_data == $past(f_vec_read));
      end
      if (VECTOR && i_csr_read_enable) begin
        p_read_value :
        assert (vec_read_value ==
                ((i_csr_address == riscv_pkg::CsrVstart) ? XLEN'(vec_vstart) :
                 (i_csr_address == riscv_pkg::CsrVxsat) ? XLEN'(vec_vxsat) :
                 (i_csr_address == riscv_pkg::CsrVxrm) ? XLEN'(vec_vxrm) :
                 (i_csr_address == riscv_pkg::CsrVcsr) ? XLEN'({vec_vxrm, vec_vxsat}) :
                 (i_csr_address == riscv_pkg::CsrVl) ? XLEN'(vec_vl) :
                 (i_csr_address == riscv_pkg::CsrVtype) ? vec_vtype :
                 (i_csr_address == riscv_pkg::CsrVlenb) ? XLEN'(VLEN / 8) : '0));
      end else begin
        p_read_idle : assert (vec_read_value == '0);
      end
      p_vs_off_export : assert (o_mstatus_vs_off == (mstatus_vs == FsOff));
      p_vs_view :
      assert (sstatus[riscv_pkg::MstatusVsLo+:2] == mstatus_vs &&
                          mstatus[riscv_pkg::MstatusVsLo+:2] == mstatus_vs);
      if (!VECTOR) begin
        p_no_vector_state : assert (mstatus_vs == FsOff && vec_read_value == '0);
      end
      p_fs_off_export : assert (o_mstatus_fs_off == (mstatus_fs == FsOff));
      // cbo.zero legality: M always, S with menvcfg.CBZE, U with both bits.
      p_cbo_zero_gate_export :
      assert (o_cbo_zero_illegal == ((priv_q == riscv_pkg::PrivS) ? !menvcfg[7] :
                                     (priv_q == riscv_pkg::PrivU) ? !(menvcfg[7] && senvcfg[7]) :
                                     1'b0));
      // Zicbom legality and the inval-as-flush selection, from the readback
      // views: CBCFE bit 6, CBIE bits 5:4 (cmo.adoc, norm:menvcfg_cbie_*).
      p_cbo_cf_gate_export :
      assert (o_cbo_cf_illegal == ((priv_q == riscv_pkg::PrivS) ? !menvcfg[6] :
                                   (priv_q == riscv_pkg::PrivU) ? !(menvcfg[6] && senvcfg[6]) :
                                   1'b0));
      p_cbo_inval_gate_export :
      assert (o_cbo_inval_illegal ==
              ((priv_q == riscv_pkg::PrivS) ? (menvcfg[5:4] == 2'b00) :
               (priv_q == riscv_pkg::PrivU) ? (menvcfg[5:4] == 2'b00 || senvcfg[5:4] == 2'b00) :
               1'b0));
      if (!o_cbo_inval_illegal) begin
        p_cbo_inval_flush_export :
        assert (o_cbo_inval_flush ==
                (CBO_INVAL_AS_FLUSH ||
                 ((priv_q == riscv_pkg::PrivS) ? (menvcfg[5:4] == 2'b01) :
                  (priv_q == riscv_pkg::PrivU) ? (menvcfg[5:4] == 2'b01 || senvcfg[5:4] == 2'b01) :
                  1'b0)));
      end
      // CBIE never holds the reserved 10, nor 11 when inval executes as flush.
      p_cbie_warl :
      assert (menvcfg[5:4] != 2'b10 && senvcfg[5:4] != 2'b10 &&
              !(CBO_INVAL_AS_FLUSH && (menvcfg[5:4] == 2'b11 || senvcfg[5:4] == 2'b11)));
      // wrs.nto legality: M always; S and U only with mstatus.TW clear.
      p_wrs_nto_gate_export :
      assert (o_wrs_nto_illegal == ((priv_q != riscv_pkg::PrivM) &&
                                    mstatus[riscv_pkg::MstatusTwBit]));
      // Sstc stimecmp legality in S: requires both menvcfg.STCE and mcounteren.TM.
      p_stimecmp_gate_export :
      assert (o_stimecmp_blocked ==
              ((priv_q == riscv_pkg::PrivS) &&
               (!menvcfg[riscv_pkg::MenvcfgStceBit] || !o_mcounteren[1])));

      // mtvec MODE: bit 1 always 0, bit 0 can be 0 (Direct) or 1 (Vectored).
      p_mtvec_aligned : assert (mtvec[1] == 1'b0);
      // The registered misaligned-trap config bit mirrors the register.
      p_mtvec_traps_misaligned_mirror : assert (mtvec_traps_misaligned_q == (|mtvec[XLEN-1:2]));

      // mip's machine bits are read-only and reflect the inputs; the
      // supervisor SEIP/STIP readbacks compose the external SEIP line and
      // the Sstc compare with the software-injection registers.
      p_mip_reflects_inputs :
      assert (mip == XLEN'({mip_lcofip, 1'b0, i_interrupts.meip, 1'b0, seip_eff, 1'b0,
          i_interrupts.mtip, 1'b0, stip_eff, 1'b0,
          i_interrupts.msip, 1'b0, mip_ssip, 1'b0}));
      // Sscofpmf: mvip bit 13 reads zero (mvien bit 13 is read-only zero).
      p_mvip_lcof_zero : assert (!mvip[riscv_pkg::MieLcofBit]);
      // The sie/sip views expose only delegated bits.
      p_sie_view_masked : assert ((sie_view & ~mideleg) == '0);
      p_sip_view_masked : assert ((sip_view & ~mideleg) == '0);
      // Delegation registers honor their WARL masks.
      p_medeleg_warl : assert ((XLEN'(medeleg_q) & ~riscv_pkg::MedelegMaskFull) == '0);
      p_mideleg_warl : assert ((mideleg & ~riscv_pkg::MidelegMask) == '0);
      // sepc/stvec keep the same alignment invariants as mepc/mtvec.
      p_sepc_aligned : assert (sepc[0] == 1'b0);
      p_stvec_aligned : assert (stvec[1] == 1'b0);
      // satp invariants: ASID bits above ASIDLEN read zero; the Bare-only
      // check applies only while SatpSv39Supported is 0.
      p_satp_asid_zero : assert (satp[59:44+SatpAsidBits] == '0);
      if (!SatpSv39Supported) begin
        p_satp_bare_only : assert (!satp_mode_sv39);
      end
    end
  end

  always @(posedge i_clk) begin
    if (!i_rst && i_csr_read_enable && (i_csr_address == riscv_pkg::CsrScountovf)) begin
      // scountovf: OF bits at their counter positions, masked below M by
      // mcounteren.
      p_scountovf_read :
      assert (o_csr_read_data_comb == (XLEN'({hpm_of, 3'b000}) &
          ((priv_q == riscv_pkg::PrivM) ? '1 : XLEN'(mcounteren_q))));
    end
    if (!i_rst) begin
      cover_lcofip_from_overflow : cover (f_past_valid && $past(hpm_lcof_request_q) && mip_lcofip);
      cover_wrap_sets_of : cover (f_past_valid && $past(|hpm_lcof_request) && (hpm_of != '0));
      cover_lcofi_s_top : cover (stopi == XLEN'(32'h000D_0001));
      cover_scountovf_masked :
      cover (i_csr_read_enable && (i_csr_address == riscv_pkg::CsrScountovf) &&
             (priv_q == riscv_pkg::PrivS) && (hpm_of != '0) && (o_csr_read_data_comb == '0));
    end
  end

  // Cover properties
  always @(posedge i_clk) begin
    if (!i_rst) begin
      cover_trap_entry : cover (f_past_valid && $past(i_trap_taken));
      cover_trap_to_s : cover (f_past_valid && $past(i_trap_taken && i_trap_to_s));
      cover_trap_from_s_to_m :
      cover (f_past_valid && $past(i_trap_taken && !i_trap_to_s && priv_q == riscv_pkg::PrivS));
      cover_mret : cover (f_past_valid && $past(i_mret_taken));
      cover_mret_to_s :
      cover (f_past_valid && $past(i_mret_taken && mstatus_mpp == riscv_pkg::PrivS));
      cover_sret : cover (f_past_valid && $past(i_sret_taken));
      cover_sret_to_u : cover (f_past_valid && $past(i_sret_taken && !mstatus_spp));
      cover_debug_entry : cover (f_past_valid && $past(i_trap_taken && i_trap_to_d));
      cover_debug_entry_from_u :
      cover (f_past_valid && $past(i_trap_taken && i_trap_to_d && priv_q == riscv_pkg::PrivU));
      cover_dret : cover (f_past_valid && $past(i_dret_taken));
      cover_dret_to_u : cover (f_past_valid && $past(i_dret_taken && dcsr_prv == riscv_pkg::PrivU));
      cover_ddata_write : cover (o_dbg_data_we);
      cover_delegated_bits : cover (mideleg_ssi && mideleg_sti && mideleg_sei);
      cover_translation_flush_req : cover (csr_translation_flush_req_q);
      cover_csr_write : cover (i_csr_write_enable && i_csr_read_enable);
      cover_mcounteren_cleared : cover (mcounteren_q == 3'b000);
      cover_mcountinhibit_set : cover (mcountinhibit_cy && mcountinhibit_ir);
      cover_mcycle_write : cover (f_past_valid && $past(mcycle_write));
      cover_minstret_write : cover (f_past_valid && $past(minstret_write));
      // FS reaches both interesting endpoints (Off makes FP illegal; Dirty
      // drives the SD mirror that the OS checks before saving FP state).
      cover_fs_off : cover (mstatus_fs == FsOff);
      cover_fs_dirty : cover (mstatus_fs == FsDirty);
      cover_fp_flags : cover (i_fp_flags_valid);
      cover_instret : cover (f_past_valid && instret_counter > 64'd0);
    end
  end

  // Vector state covers: VS Dirty from a vector CSR write, and each writable
  // vector CSR holding a nonzero value.
  if (VECTOR) begin : gen_formal_vector_covers
    always @(posedge i_clk) begin
      if (!i_rst) begin
        cover_flags_with_frm :
        cover (f_past_valid && $past(
            vec_fp_flags_active && i_csr_write_enable &&
            i_csr_read_enable && i_csr_address == riscv_pkg::CsrFrm && i_vec_fp_flags == 5'd8
        ) && fflags[3] && mstatus_fs == FsDirty);
        cover_sat_with_status_bit :
        cover (f_past_valid && $past(
            i_vec_vxsat_set && status_csr_write &&
            i_csr_address == riscv_pkg::CsrMstatus && i_csr_op[1:0] == 2'b10 &&
            i_csr_write_data == 64'd8 && mstatus_vs == 2'b10 && !vec_vxsat &&
            !vec_csr_write && !i_vcfg_commit.valid && !i_varith_commit &&
            !i_vtox_commit && !i_vstore_commit && !i_vmem_vs_dirty && !f_vmem_fault_write_q
        ) && vs_dirty && vec_vxsat);
        cover_flags_with_status_bit :
        cover (f_past_valid && $past(
            vec_fp_flags_active && status_csr_write &&
            i_csr_address == riscv_pkg::CsrMstatus && i_csr_op[1:0] == 2'b10 &&
            i_csr_write_data == 64'd8 && mstatus_fs == 2'b10 &&
            !i_fp_dest_write && !i_fp_flags_valid && i_vec_fp_flags == 5'd8 && fflags == 0
        ) && mstatus_fs == FsDirty && fflags == 5'd8);
        cover_vs_dirty_from_write :
        cover (f_past_valid && $past(!i_rst && vec_csr_write) && vs_dirty);
        cover_vstart_set : cover (vec_vstart != '0);
        cover_vcsr_set : cover (vec_vxsat && vec_vxrm == 2'b11);
        cover_vs_clean : cover (mstatus_vs == 2'b10);
        cover_vxsat_direct_write :
        cover (f_past_valid && $past(
            !i_rst && f_vec_write && i_csr_address == riscv_pkg::CsrVxsat
        ));
        cover_vxrm_direct_write :
        cover (f_past_valid && $past(!i_rst && f_vec_write && i_csr_address == riscv_pkg::CsrVxrm));
        cover_vstart_write :
        cover (f_past_valid && $past(
            !i_rst && f_vec_write && i_csr_address == riscv_pkg::CsrVstart
        ));
        cover_vstart_vmem_fault_write :
        cover (f_past_valid && $past(
            !i_rst && f_vmem_fault_write_q && f_vmem_fault_vstart_q[VstartBits-1:0] != '0
        ) && vec_vstart != '0 && vs_dirty);
        cover_vstart_vmem_irq_write :
        cover (f_past_valid2 && $past(
            !i_rst && f_vmem_fault_write && !i_trap_to_d && i_trap_cause[XLEN-1] &&
                i_vmem_fault_vstart[VstartBits-1:0] != '0,
            2
        ) && vec_vstart != '0 && vs_dirty);
        cover_vstart_vmem_debug_halt_write :
        cover (f_past_valid2 && $past(
            !i_rst && f_vmem_fault_write && i_trap_to_d &&
                i_vmem_fault_vstart[VstartBits-1:0] != '0,
            2
        ) && vec_vstart != '0 && vs_dirty && debug_mode_q);
        cover_vstore_preserves_vs_clean :
        cover (f_past_valid && $past(
            !i_rst && i_vstore_commit && vec_vstart == '0 && mstatus_vs == 2'b10
        ) && mstatus_vs == 2'b10);
        cover_vxsat_accumulate_and_dirty :
        cover (f_past_valid && $past(
            !i_rst && i_vec_vxsat_set && !vec_vxsat && !vec_csr_write &&
            !status_csr_write && mstatus_vs == 2'b10
        ) && vec_vxsat && vs_dirty);
        cover_vtox_clears_vstart_and_dirty :
        cover (f_past_valid && $past(
            !i_rst && i_vtox_commit && vec_vstart != '0 && mstatus_vs == 2'b10
        ) && vec_vstart == '0 && vs_dirty);
        cover_vstore_clears_vstart_and_dirty :
        cover (f_past_valid && $past(
            !i_rst && i_vstore_commit && vec_vstart != '0 && mstatus_vs == 2'b10
        ) && vec_vstart == '0 && vs_dirty);
        // A load's head-executed register write alone dirties VS.
        cover_vmem_vs_dirty_alone :
        cover (f_past_valid && $past(
            !i_rst && i_vmem_vs_dirty && mstatus_vs == 2'b10 && !i_vmem_fault_vstart_valid &&
                !i_varith_commit && !i_vcfg_commit.valid && !i_vec_vxsat_set &&
                !vec_csr_write && !status_csr_write
        ) && vs_dirty);
        // A fault-only-first load's retirement trims vl.
        cover_vl_trim :
        cover (f_past_valid && $past(
            !i_rst && i_vl_trim_valid && i_vl_trim[VlBits-1:0] != vec_vl
        ) && vec_vl == $past(
            i_vl_trim[VlBits-1:0]
        ));
        cover_vector_read_preserves_clean :
        cover (f_past_valid && $past(
            !i_rst && i_csr_read_enable && i_csr_address == riscv_pkg::CsrVcsr &&
            i_csr_op[1:0] == 2'b00 && mstatus_vs == 2'b10 &&
            !i_vec_vxsat_set && !i_vcfg_commit.valid && !i_varith_commit &&
            !i_vtox_commit && !i_vstore_commit && !i_vmem_fault_vstart_valid
        ) && mstatus_vs == 2'b10);
      end
    end
  end

  // With PERF_COUNTERS=0, profiling outputs remain zero, including snapshot
  // pulses, and every mperf* read returns zero.
  generate
    if (PERF_COUNTERS == 0) begin : gen_formal_perf_off
      logic perf_csr_read;
      assign perf_csr_read = i_csr_read_enable &&
          (i_csr_address == riscv_pkg::CsrMperfSel ||
           i_csr_address == riscv_pkg::CsrMperfCtl ||
           i_csr_address == riscv_pkg::CsrMperfData ||
           i_csr_address == riscv_pkg::CsrMperfDataH ||
           i_csr_address == riscv_pkg::CsrMperfCount);
      always @(posedge i_clk) begin
        if (f_past_valid && !i_rst) begin
          p_perf_off_no_snapshot : assert (!o_perf_snapshot_capture);
          p_perf_off_select_zero : assert (o_perf_counter_select == '0);
          p_perf_off_bank_zero : assert (!o_perf_cache_previous_select);
          if (perf_csr_read) begin
            p_perf_off_reads_zero : assert (o_csr_read_data_comb == '0);
          end
          // The registered read port one cycle after an enabled mperf* read.
          if ($past(!i_rst) && $past(perf_csr_read)) begin
            p_perf_off_reg_reads_zero : assert (o_csr_read_data == '0);
          end
        end
      end
    end
  endgenerate

`endif  // CSR_SSCOFPMF_PROOF
`endif  // CSR_COMMIT_LOCAL_PROOF
`endif  // FORMAL

`ifndef SYNTHESIS
  always @(posedge i_clk) begin
    if (reset_seen_q && !i_rst) begin
      p_integrated_trap_enables_match_inputs :
      assert (i_trap_save_m == (i_trap_taken && !i_trap_to_d && !i_trap_to_s) &&
              i_trap_save_s == (i_trap_taken && !i_trap_to_d && i_trap_to_s) &&
              i_trap_enter_d == (i_trap_taken && i_trap_to_d));
    end
    if (reset_seen_q && !i_rst && COMMIT_EXCLUDES_CONTROL_TAKE) begin
      p_integrated_csr_excludes_control_take :
      assert (!(i_csr_write_enable && i_csr_read_enable &&
                (i_trap_taken || i_mret_taken || i_sret_taken || i_dret_taken)));
      // A minstret write stages zero in place of its cycle's retire count,
      // which must be the writing instruction alone.
      p_integrated_minstret_write_retires_alone :
      assert (!minstret_write || (i_instruction_retired_count == 2'd1));
    end
  end
`endif

`ifdef CSR_COMMIT_LOCAL_PROOF
  logic f_old_next_mstatus_mie, f_old_next_mstatus_mpie, f_old_next_mstatus_mprv;
  logic f_old_next_mstatus_sum, f_old_next_mstatus_mxr;
  logic [1:0] f_old_next_mstatus_mpp, f_old_next_mstatus_fs, f_old_next_priv;
  // Reference for csr_commit_cofactor: f_old_* uses generic take-over-write
  // priority, from the trap inputs, for counters, CSR storage, mstatus, mie,
  // privilege, Debug Mode state, and translation invalidation. f_csr_legal
  // requires the entry enables to match the trap inputs, as trap_unit and
  // cpu_ooo guarantee, and excludes coincident control takes and CSR commits
  // when COMMIT_EXCLUDES_CONTROL_TAKE is set. Under that condition, next state
  // and invalidation must match combinationally and stored values must match
  // after the edge.
  logic f_csr_legal;
  logic f_csr_ref_valid = 1'b0;
  logic f_old_counter_write, f_old_mcycle_write, f_old_minstret_write;
  logic f_old_translation_req;
  assign f_csr_legal =
      (i_trap_save_m == (i_trap_taken && !i_trap_to_d && !i_trap_to_s)) &&
      (i_trap_save_s == (i_trap_taken && !i_trap_to_d && i_trap_to_s)) &&
      (i_trap_enter_d == (i_trap_taken && i_trap_to_d)) &&
      (!COMMIT_EXCLUDES_CONTROL_TAKE ||
       !(i_csr_write_enable && i_csr_read_enable &&
         (i_trap_taken || i_mret_taken || i_sret_taken || i_dret_taken)));
  assign f_old_counter_write = i_csr_write_enable && i_csr_read_enable &&
      csr_write_intent && !(i_trap_taken && !i_trap_to_d);
  assign f_old_mcycle_write = f_old_counter_write && (i_csr_address == riscv_pkg::CsrMcycle);
  assign f_old_minstret_write = f_old_counter_write && (i_csr_address == riscv_pkg::CsrMinstret);
  // The all-entries flush: an MPRV change (or MPP under MPRV), or a satp write
  // of a valid MODE that names another root under the same ASID.
  logic f_old_tlb_flush_all_req;
  assign f_old_tlb_flush_all_req = i_csr_write_enable && i_csr_read_enable &&
      ((i_csr_address == riscv_pkg::CsrSatp) && !(i_trap_taken && !i_trap_to_d) &&
       ((csr_new_value[63:60] == SatpModeBare) ||
        (SatpSv39Supported && (csr_new_value[63:60] == SatpModeSv39))) &&
       (csr_new_value[SatpPpnBits-1:0] != satp_ppn) &&
       (csr_new_value[SatpPpnBits+:SatpAsidBits] == satp_asid) ||
       (((i_csr_address == riscv_pkg::CsrMstatus) ||
         (i_csr_address == riscv_pkg::CsrSstatus)) &&
        ((f_old_next_mstatus_mprv != mstatus_mprv) ||
         (mstatus_mprv && (f_old_next_mstatus_mpp != mstatus_mpp)))));
  // SUM and MXR are permission inputs applied at lookup, so only satp and the
  // effective-privilege fields (MPRV, and MPP under MPRV) invalidate.
  assign f_old_translation_req = i_csr_write_enable && i_csr_read_enable &&
      ((i_csr_address == riscv_pkg::CsrSatp) ||
       (((i_csr_address == riscv_pkg::CsrMstatus) ||
         (i_csr_address == riscv_pkg::CsrSstatus)) &&
        ((f_old_next_mstatus_mprv != mstatus_mprv) ||
         (mstatus_mprv && (f_old_next_mstatus_mpp != mstatus_mpp)))));

  // mstatus, mie, and privilege next state: takes, then a CSR write.
  logic f_old_next_mstatus_sie, f_old_next_mstatus_spie, f_old_next_mstatus_spp;
  logic f_old_next_mstatus_tvm, f_old_next_mstatus_tw, f_old_next_mstatus_tsr;
  logic f_old_next_mie_msie, f_old_next_mie_mtie, f_old_next_mie_meie;
  logic f_old_next_mie_ssie, f_old_next_mie_stie, f_old_next_mie_seie;
  logic f_old_next_mie_lcofie;
  always_comb begin
    f_old_next_mstatus_mie = mstatus_mie;
    f_old_next_mstatus_mpie = mstatus_mpie;
    f_old_next_mstatus_mpp = mstatus_mpp;
    f_old_next_mstatus_mprv = mstatus_mprv;
    f_old_next_mstatus_fs = mstatus_fs;
    f_old_next_mstatus_sie = mstatus_sie;
    f_old_next_mstatus_spie = mstatus_spie;
    f_old_next_mstatus_spp = mstatus_spp;
    f_old_next_mstatus_sum = mstatus_sum;
    f_old_next_mstatus_mxr = mstatus_mxr;
    f_old_next_mstatus_tvm = mstatus_tvm;
    f_old_next_mstatus_tw = mstatus_tw;
    f_old_next_mstatus_tsr = mstatus_tsr;
    f_old_next_priv = priv_q;
    f_old_next_mie_msie = mie_msie;
    f_old_next_mie_mtie = mie_mtie;
    f_old_next_mie_meie = mie_meie;
    f_old_next_mie_ssie = mie_ssie;
    f_old_next_mie_stie = mie_stie;
    f_old_next_mie_seie = mie_seie;
    f_old_next_mie_lcofie = mie_lcofie;
    if (i_trap_taken && i_trap_to_d) begin
      f_old_next_priv = riscv_pkg::PrivM;
    end else if (i_trap_taken) begin
      if (i_trap_to_s) begin
        f_old_next_mstatus_spie = mstatus_sie;
        f_old_next_mstatus_sie  = 1'b0;
        f_old_next_mstatus_spp  = (priv_q == riscv_pkg::PrivS);
        f_old_next_priv         = riscv_pkg::PrivS;
      end else begin
        f_old_next_mstatus_mpie = mstatus_mie;
        f_old_next_mstatus_mie  = 1'b0;
        f_old_next_mstatus_mpp  = priv_q;
        f_old_next_priv         = riscv_pkg::PrivM;
      end
    end else if (i_mret_taken) begin
      f_old_next_mstatus_mie  = mstatus_mpie;
      f_old_next_mstatus_mpie = 1'b1;
      f_old_next_priv         = mstatus_mpp;
      if (mstatus_mpp != riscv_pkg::PrivM) f_old_next_mstatus_mprv = 1'b0;
      f_old_next_mstatus_mpp = riscv_pkg::PrivU;
    end else if (i_sret_taken) begin
      f_old_next_mstatus_sie  = mstatus_spie;
      f_old_next_mstatus_spie = 1'b1;
      f_old_next_priv         = mstatus_spp ? riscv_pkg::PrivS : riscv_pkg::PrivU;
      f_old_next_mstatus_spp  = 1'b0;
      f_old_next_mstatus_mprv = 1'b0;
    end else if (i_dret_taken) begin
      f_old_next_priv = dcsr_prv;
      if (dcsr_prv != riscv_pkg::PrivM) f_old_next_mstatus_mprv = 1'b0;
    end else if (i_csr_write_enable && i_csr_read_enable) begin
      if (i_csr_address == riscv_pkg::CsrMstatus) begin
        f_old_next_mstatus_sie = csr_new_value[riscv_pkg::MstatusSieBit];
        f_old_next_mstatus_mie = csr_new_value[3];
        f_old_next_mstatus_spie = csr_new_value[riscv_pkg::MstatusSpieBit];
        f_old_next_mstatus_mpie = csr_new_value[7];
        f_old_next_mstatus_spp = csr_new_value[riscv_pkg::MstatusSppBit];
        f_old_next_mstatus_mpp = (csr_new_value[12:11] == 2'b10) ? riscv_pkg::PrivU :
            csr_new_value[12:11];
        f_old_next_mstatus_mprv = csr_new_value[riscv_pkg::MstatusMprvBit];
        f_old_next_mstatus_sum = csr_new_value[riscv_pkg::MstatusSumBit];
        f_old_next_mstatus_mxr = csr_new_value[riscv_pkg::MstatusMxrBit];
        f_old_next_mstatus_tvm = csr_new_value[riscv_pkg::MstatusTvmBit];
        f_old_next_mstatus_tw = csr_new_value[riscv_pkg::MstatusTwBit];
        f_old_next_mstatus_tsr = csr_new_value[riscv_pkg::MstatusTsrBit];
        f_old_next_mstatus_fs = csr_new_value[14:13];
      end else if (i_csr_address == riscv_pkg::CsrSstatus) begin
        f_old_next_mstatus_sie  = csr_new_value[riscv_pkg::MstatusSieBit];
        f_old_next_mstatus_spie = csr_new_value[riscv_pkg::MstatusSpieBit];
        f_old_next_mstatus_spp  = csr_new_value[riscv_pkg::MstatusSppBit];
        f_old_next_mstatus_sum  = csr_new_value[riscv_pkg::MstatusSumBit];
        f_old_next_mstatus_mxr  = csr_new_value[riscv_pkg::MstatusMxrBit];
        f_old_next_mstatus_fs   = csr_new_value[14:13];
      end else if (i_csr_address == riscv_pkg::CsrMie) begin
        f_old_next_mie_ssie   = csr_new_value[riscv_pkg::MieSsiBit];
        f_old_next_mie_msie   = csr_new_value[3];
        f_old_next_mie_stie   = csr_new_value[riscv_pkg::MieStiBit];
        f_old_next_mie_mtie   = csr_new_value[7];
        f_old_next_mie_seie   = csr_new_value[riscv_pkg::MieSeiBit];
        f_old_next_mie_meie   = csr_new_value[11];
        f_old_next_mie_lcofie = csr_new_value[riscv_pkg::MieLcofBit];
      end else if (i_csr_address == riscv_pkg::CsrSie) begin
        if (mideleg_ssi) f_old_next_mie_ssie = csr_new_value[riscv_pkg::MieSsiBit];
        if (mideleg_sti) f_old_next_mie_stie = csr_new_value[riscv_pkg::MieStiBit];
        if (mideleg_sei) f_old_next_mie_seie = csr_new_value[riscv_pkg::MieSeiBit];
        if (mideleg_lcofi) f_old_next_mie_lcofie = csr_new_value[riscv_pkg::MieLcofBit];
      end
    end
    if ((i_csr_write_enable && i_csr_read_enable && (i_csr_op[1:0] != 2'b00) &&
         (i_csr_address == riscv_pkg::CsrFflags || i_csr_address == riscv_pkg::CsrFrm ||
          i_csr_address == riscv_pkg::CsrFcsr)) ||
        i_fp_dest_write || i_fp_flags_valid || vec_fp_flags_active) begin
      f_old_next_mstatus_fs = FsDirty;
    end
  end

  // Debug Mode state: entry, DRET, then a CSR write.
  logic f_old_debug_mode_q, f_old_dcsr_ebreakm, f_old_dcsr_ebreaks, f_old_dcsr_ebreaku;
  logic f_old_dcsr_step;
  logic [$bits(dcsr_cause)-1:0] f_old_dcsr_cause;
  logic [$bits(dcsr_prv)-1:0] f_old_dcsr_prv;
  logic [$bits(dpc)-1:0] f_old_dpc, f_old_dscratch0, f_old_dscratch1;
  always_ff @(posedge i_clk) begin
    f_old_debug_mode_q <= debug_mode_q;
    f_old_dcsr_ebreakm <= dcsr_ebreakm;
    f_old_dcsr_ebreaks <= dcsr_ebreaks;
    f_old_dcsr_ebreaku <= dcsr_ebreaku;
    f_old_dcsr_step <= dcsr_step;
    f_old_dcsr_cause <= dcsr_cause;
    f_old_dcsr_prv <= dcsr_prv;
    f_old_dpc <= dpc;
    f_old_dscratch0 <= dscratch0;
    f_old_dscratch1 <= dscratch1;
    if (i_rst) begin
      f_old_debug_mode_q <= 1'b0;
      f_old_dcsr_ebreakm <= 1'b0;
      f_old_dcsr_ebreaks <= 1'b0;
      f_old_dcsr_ebreaku <= 1'b0;
      f_old_dcsr_step    <= 1'b0;
      f_old_dcsr_cause   <= 3'd0;
      f_old_dcsr_prv     <= riscv_pkg::PrivM;
      f_old_dpc          <= '0;
      f_old_dscratch0    <= '0;
      f_old_dscratch1    <= '0;
    end else if (i_trap_taken && i_trap_to_d) begin
      f_old_debug_mode_q <= 1'b1;
      f_old_dpc          <= {i_trap_pc[XLEN-1:1], 1'b0};
      f_old_dcsr_cause   <= i_trap_dbg_cause;
      f_old_dcsr_prv     <= priv_q;
    end else if (i_dret_taken) begin
      f_old_debug_mode_q <= 1'b0;
    end else if (i_csr_write_enable && i_csr_read_enable) begin
      unique case (i_csr_address)
        riscv_pkg::CsrDcsr: begin
          f_old_dcsr_ebreakm <= csr_new_value[riscv_pkg::DcsrEbreakMBit];
          f_old_dcsr_ebreaks <= csr_new_value[riscv_pkg::DcsrEbreakSBit];
          f_old_dcsr_ebreaku <= csr_new_value[riscv_pkg::DcsrEbreakUBit];
          f_old_dcsr_step <= csr_new_value[riscv_pkg::DcsrStepBit];
          f_old_dcsr_prv <= (csr_new_value[1:0] == 2'b10) ? riscv_pkg::PrivU : csr_new_value[1:0];
        end
        riscv_pkg::CsrDpc: f_old_dpc <= {csr_new_value[XLEN-1:1], 1'b0};
        riscv_pkg::CsrDscratch0: f_old_dscratch0 <= csr_new_value;
        riscv_pkg::CsrDscratch1: f_old_dscratch1 <= csr_new_value;
        default: ;
      endcase
    end
  end

  logic [$bits(cycle_counter)-1:0] f_old_cycle_counter;
  logic [$bits(instret_counter)-1:0] f_old_instret_counter;
  logic [$bits(instruction_retired_count_q)-1:0] f_old_instruction_retired_count_q;
  logic [$bits(mcause)-1:0] f_old_mcause;
  logic [$bits(mcounteren_q)-1:0] f_old_mcounteren_q;
  logic [$bits(mcountinhibit_cy)-1:0] f_old_mcountinhibit_cy;
  logic [$bits(mcountinhibit_ir)-1:0] f_old_mcountinhibit_ir;
  logic [$bits(medeleg_q)-1:0] f_old_medeleg_q;
  logic [$bits(menvcfg_cbze)-1:0] f_old_menvcfg_cbze;
  logic [$bits(menvcfg_cbcfe)-1:0] f_old_menvcfg_cbcfe;
  logic [$bits(menvcfg_cbie)-1:0] f_old_menvcfg_cbie;
  logic [$bits(menvcfg_pbmte)-1:0] f_old_menvcfg_pbmte;
  logic [$bits(menvcfg_fiom)-1:0] f_old_menvcfg_fiom;
  logic [$bits(menvcfg_stce)-1:0] f_old_menvcfg_stce;
  logic [$bits(mepc)-1:0] f_old_mepc;
  logic [$bits(mideleg_sei)-1:0] f_old_mideleg_sei;
  logic [$bits(mideleg_ssi)-1:0] f_old_mideleg_ssi;
  logic [$bits(mideleg_sti)-1:0] f_old_mideleg_sti;
  logic [$bits(mip_seip)-1:0] f_old_mip_seip;
  logic [$bits(mip_ssip)-1:0] f_old_mip_ssip;
  logic [$bits(mip_stip)-1:0] f_old_mip_stip;
  logic [$bits(mscratch)-1:0] f_old_mscratch;
  logic [$bits(mtval)-1:0] f_old_mtval;
  logic [$bits(mtvec)-1:0] f_old_mtvec;
  logic [$bits(mtvec_traps_misaligned_q)-1:0] f_old_mtvec_traps_misaligned_q;
  logic [$bits(perf_cache_previous_select)-1:0] f_old_perf_cache_previous_select;
  logic [$bits(perf_counter_select)-1:0] f_old_perf_counter_select;
  logic [$bits(satp_mode_sv39)-1:0] f_old_satp_mode_sv39;
  logic [$bits(satp_asid)-1:0] f_old_satp_asid;
  logic [$bits(satp_ppn)-1:0] f_old_satp_ppn;
  logic [$bits(scause)-1:0] f_old_scause;
  logic [$bits(scounteren_q)-1:0] f_old_scounteren_q;
  logic [$bits(senvcfg_cbze)-1:0] f_old_senvcfg_cbze;
  logic [$bits(senvcfg_cbcfe)-1:0] f_old_senvcfg_cbcfe;
  logic [$bits(senvcfg_cbie)-1:0] f_old_senvcfg_cbie;
  logic [$bits(senvcfg_fiom)-1:0] f_old_senvcfg_fiom;
  logic [1:0] f_old_senvcfg_pmm;
  logic f_old_pm_enable;
  always_ff @(posedge i_clk) begin
    if (i_rst) f_old_pm_enable <= 1'b0;
    else
      f_old_pm_enable <= !mstatus_mxr &&
        (mstatus_mprv ? (mstatus_mpp == 2'b00) : (priv_q == 2'b00));
  end
  // Reference CBIE WARL: reserved 10 stores 00; 11 stores 01 when inval
  // always executes as flush.
  function automatic logic [1:0] f_cbie_ref(input logic [1:0] written);
    f_cbie_ref = (written == 2'b10) ? 2'b00 :
        (CBO_INVAL_AS_FLUSH && written == 2'b11) ? 2'b01 : written;
  endfunction
  logic [$bits(sepc)-1:0] f_old_sepc;
  logic [$bits(sscratch)-1:0] f_old_sscratch;
  logic [$bits(stimecmp)-1:0] f_old_stimecmp;
  logic [$bits(stval)-1:0] f_old_stval;
  logic [$bits(stvec)-1:0] f_old_stvec;
  logic [$bits(mcountinhibit_hpm)-1:0] f_old_mcountinhibit_hpm;
  logic f_old_mideleg_lcofi;

  always_ff @(posedge i_clk) begin
    f_old_cycle_counter <= cycle_counter;

    if (i_rst) begin
      f_old_cycle_counter <= 64'd0;
    end else if (f_old_mcycle_write) begin
      f_old_cycle_counter <= csr_new_value;
    end else if (!mcountinhibit_cy) begin
      f_old_cycle_counter <= cycle_counter_incremented;
    end
  end

  always_ff @(posedge i_clk) begin
    f_old_instret_counter <= instret_counter;
    f_old_instruction_retired_count_q <= instruction_retired_count_q;

    if (i_rst) begin
      f_old_instruction_retired_count_q <= 2'd0;
      f_old_instret_counter <= 64'd0;
    end else begin
      f_old_instruction_retired_count_q <= (mcountinhibit_ir || f_old_minstret_write) ? 2'd0 :
                                           i_instruction_retired_count;
      f_old_instret_counter <= f_old_minstret_write ? csr_new_value : instret_counter_accumulated;
    end
  end

  always_ff @(posedge i_clk) begin
    f_old_mcountinhibit_hpm <= mcountinhibit_hpm;
    f_old_mideleg_lcofi <= mideleg_lcofi;
    f_old_mcause <= mcause;
    f_old_mcounteren_q <= mcounteren_q;
    f_old_mcountinhibit_cy <= mcountinhibit_cy;
    f_old_mcountinhibit_ir <= mcountinhibit_ir;
    f_old_medeleg_q <= medeleg_q;
    f_old_menvcfg_cbze <= menvcfg_cbze;
    f_old_menvcfg_cbcfe <= menvcfg_cbcfe;
    f_old_menvcfg_cbie <= menvcfg_cbie;
    f_old_menvcfg_pbmte <= menvcfg_pbmte;
    f_old_menvcfg_fiom <= menvcfg_fiom;
    f_old_menvcfg_stce <= menvcfg_stce;
    f_old_mepc <= mepc;
    f_old_mideleg_sei <= mideleg_sei;
    f_old_mideleg_ssi <= mideleg_ssi;
    f_old_mideleg_sti <= mideleg_sti;
    f_old_mip_seip <= mip_seip;
    f_old_mip_ssip <= mip_ssip;
    f_old_mip_stip <= mip_stip;
    f_old_mscratch <= mscratch;
    f_old_mtval <= mtval;
    f_old_mtvec <= mtvec;
    f_old_mtvec_traps_misaligned_q <= mtvec_traps_misaligned_q;
    f_old_perf_cache_previous_select <= perf_cache_previous_select;
    f_old_perf_counter_select <= perf_counter_select;
    f_old_satp_mode_sv39 <= satp_mode_sv39;
    f_old_satp_asid <= satp_asid;
    f_old_satp_ppn <= satp_ppn;
    f_old_scause <= scause;
    f_old_scounteren_q <= scounteren_q;
    f_old_senvcfg_cbze <= senvcfg_cbze;
    f_old_senvcfg_cbcfe <= senvcfg_cbcfe;
    f_old_senvcfg_cbie <= senvcfg_cbie;
    f_old_senvcfg_fiom <= senvcfg_fiom;
    f_old_senvcfg_pmm <= senvcfg_pmm;
    f_old_sepc <= sepc;
    f_old_sscratch <= sscratch;
    f_old_stimecmp <= stimecmp;
    f_old_stval <= stval;
    f_old_stvec <= stvec;

    if (i_rst) begin
      f_old_mtvec                      <= '0;
      f_old_mtvec_traps_misaligned_q   <= 1'b0;
      f_old_mcounteren_q               <= '1;
      f_old_mcountinhibit_cy           <= 1'b0;
      f_old_mcountinhibit_ir           <= 1'b0;
      f_old_mcountinhibit_hpm          <= '0;
      f_old_mideleg_lcofi              <= 1'b0;
      f_old_mscratch                   <= '0;
      f_old_mepc                       <= '0;
      f_old_mcause                     <= '0;
      f_old_mtval                      <= '0;
      f_old_stvec                      <= '0;
      f_old_scounteren_q               <= '1;
      f_old_sscratch                   <= '0;
      f_old_sepc                       <= '0;
      f_old_scause                     <= '0;
      f_old_stval                      <= '0;
      f_old_medeleg_q                  <= '0;
      f_old_mideleg_ssi                <= 1'b0;
      f_old_mideleg_sti                <= 1'b0;
      f_old_mideleg_sei                <= 1'b0;
      f_old_mip_ssip                   <= 1'b0;
      f_old_mip_stip                   <= 1'b0;
      f_old_mip_seip                   <= 1'b0;
      f_old_satp_mode_sv39             <= 1'b0;
      f_old_satp_asid                  <= '0;
      f_old_satp_ppn                   <= '0;
      f_old_menvcfg_stce               <= 1'b0;
      f_old_menvcfg_cbze               <= 1'b0;
      f_old_menvcfg_cbcfe              <= 1'b0;
      f_old_menvcfg_cbie               <= 2'b00;
      f_old_menvcfg_pbmte              <= 1'b0;
      f_old_menvcfg_fiom               <= 1'b0;
      f_old_senvcfg_cbze               <= 1'b0;
      f_old_senvcfg_cbcfe              <= 1'b0;
      f_old_senvcfg_cbie               <= 2'b00;
      f_old_senvcfg_fiom               <= 1'b0;
      f_old_senvcfg_pmm                <= 2'b00;
      f_old_stimecmp                   <= 64'hFFFF_FFFF_FFFF_FFFF;
      f_old_perf_counter_select        <= '0;
      f_old_perf_cache_previous_select <= 1'b0;
    end else if (i_trap_taken && !i_trap_to_d) begin
      // Trap entry: save state on the target-mode side only. A Debug Mode
      // entry saves dpc/dcsr instead, outside this model.
      if (i_trap_to_s) begin
        f_old_sepc   <= i_trap_pc;
        f_old_scause <= i_trap_cause;
        f_old_stval  <= i_trap_value;
      end else begin
        f_old_mepc   <= i_trap_pc;
        f_old_mcause <= i_trap_cause;
        f_old_mtval  <= i_trap_value;
      end
    end else if (i_csr_write_enable && i_csr_read_enable) begin
      unique case (i_csr_address)
        riscv_pkg::CsrMtvec: begin
          f_old_mtvec                    <= {mtvec_new_value[XLEN-1:2], 1'b0, mtvec_new_value[0]};
          f_old_mtvec_traps_misaligned_q <= |mtvec_new_value[XLEN-1:2];
        end
        riscv_pkg::CsrMcounteren:
        f_old_mcounteren_q <= csr_new_value[CounterMaskBits-1:0];  // WARL: CY/TM/IR/HPM3..10
        riscv_pkg::CsrMcountinhibit: begin  // Tracked inhibit bits.
          f_old_mcountinhibit_cy  <= csr_new_value[0];
          f_old_mcountinhibit_ir  <= csr_new_value[2];
          f_old_mcountinhibit_hpm <= csr_new_value[HpmLast:HpmFirst];
        end
        riscv_pkg::CsrMscratch: f_old_mscratch <= csr_new_value;
        riscv_pkg::CsrMepc:
        f_old_mepc <= {csr_new_value[XLEN-1:1], 1'b0};  // 2-byte aligned for C ext
        riscv_pkg::CsrMcause: f_old_mcause <= csr_new_value;
        riscv_pkg::CsrMtval: f_old_mtval <= csr_new_value;
        riscv_pkg::CsrMedeleg:
        f_old_medeleg_q <= csr_new_value[riscv_pkg::MedelegW-1:0] &
            riscv_pkg::MedelegMaskFull[riscv_pkg::MedelegW-1:0];
        riscv_pkg::CsrMideleg: begin
          f_old_mideleg_ssi   <= csr_new_value[riscv_pkg::MieSsiBit];
          f_old_mideleg_sti   <= csr_new_value[riscv_pkg::MieStiBit];
          f_old_mideleg_sei   <= csr_new_value[riscv_pkg::MieSeiBit];
          f_old_mideleg_lcofi <= csr_new_value[riscv_pkg::MieLcofBit];
        end
        // mip: the machine bits are read-only (input reflections); the
        // supervisor pending bits are the M-mode software-injection state,
        // except STIP is read-only while menvcfg.STCE selects stimecmp.
        riscv_pkg::CsrMip: begin
          f_old_mip_ssip <= csr_new_value[riscv_pkg::MieSsiBit];
          if (!menvcfg_stce) f_old_mip_stip <= csr_new_value[riscv_pkg::MieStiBit];
          f_old_mip_seip <= csr_new_value[riscv_pkg::MieSeiBit];
        end
        // sip: SSIP is the only S-writable pending bit, and only where
        // delegated (the RMW base was the masked view, so set/clear forms
        // cannot leak through a non-delegated bit either).
        riscv_pkg::CsrMvip: begin
          f_old_mip_ssip <= csr_new_value[1];
          if (!menvcfg_stce) f_old_mip_stip <= csr_new_value[5];
          f_old_mip_seip <= csr_new_value[9];
        end
        riscv_pkg::CsrSip: begin
          if (mideleg_ssi) f_old_mip_ssip <= csr_new_value[riscv_pkg::MieSsiBit];
        end
        riscv_pkg::CsrStvec: f_old_stvec <= {csr_new_value[XLEN-1:2], 1'b0, csr_new_value[0]};
        riscv_pkg::CsrScounteren:
        f_old_scounteren_q <= csr_new_value[CounterMaskBits-1:0];  // WARL: CY/TM/IR/HPM3..10
        riscv_pkg::CsrSscratch: f_old_sscratch <= csr_new_value;
        riscv_pkg::CsrSepc: f_old_sepc <= {csr_new_value[XLEN-1:1], 1'b0};  // 2-byte aligned for C
        riscv_pkg::CsrScause: f_old_scause <= csr_new_value;
        riscv_pkg::CsrStval: f_old_stval <= csr_new_value;
        // satp: a write carrying an unsupported MODE leaves the whole
        // register unchanged (privileged-spec rule). The ASID field keeps its
        // low 9 bits; the PPN field stores all written bits.
        riscv_pkg::CsrSatp: begin
          if (csr_new_value[63:60] == SatpModeBare) begin
            f_old_satp_mode_sv39 <= 1'b0;
            f_old_satp_asid <= csr_new_value[SatpPpnBits+:SatpAsidBits];
            f_old_satp_ppn <= csr_new_value[SatpPpnBits-1:0];
          end else if (SatpSv39Supported && (csr_new_value[63:60] == SatpModeSv39)) begin
            f_old_satp_mode_sv39 <= 1'b1;
            f_old_satp_asid <= csr_new_value[SatpPpnBits+:SatpAsidBits];
            f_old_satp_ppn <= csr_new_value[SatpPpnBits-1:0];
          end
        end
        // menvcfg implements FIOM, CBIE, CBCFE, CBZE, PBMTE and STCE, senvcfg
        // FIOM, CBIE, CBCFE, CBZE and PMM (the rest stays WARL-0); stimecmp is the
        // full 64-bit compare value.
        riscv_pkg::CsrMenvcfg: begin
          f_old_menvcfg_stce  <= csr_new_value[riscv_pkg::MenvcfgStceBit];
          f_old_menvcfg_cbze  <= csr_new_value[riscv_pkg::EnvcfgCbzeBit];
          f_old_menvcfg_cbcfe <= csr_new_value[6];
          f_old_menvcfg_cbie  <= f_cbie_ref(csr_new_value[5:4]);
          f_old_menvcfg_pbmte <= csr_new_value[riscv_pkg::MenvcfgPbmteBit];
          f_old_menvcfg_fiom  <= csr_new_value[riscv_pkg::EnvcfgFiomBit];
        end
        riscv_pkg::CsrSenvcfg: begin
          f_old_senvcfg_cbze  <= csr_new_value[riscv_pkg::EnvcfgCbzeBit];
          f_old_senvcfg_cbcfe <= csr_new_value[6];
          f_old_senvcfg_cbie  <= f_cbie_ref(csr_new_value[5:4]);
          f_old_senvcfg_fiom  <= csr_new_value[riscv_pkg::EnvcfgFiomBit];
          // PMM (bits 33:32): 00, and 10 / 11 where PMLEN 7 / 16 is offered,
          // are stored; 01 and an unoffered PMLEN keep the old value.
          if ((csr_new_value[33:32] == 2'b00) ||
              (riscv_pkg::SsnpmPmlen7 && (csr_new_value[33:32] == 2'b10)) ||
              (riscv_pkg::SsnpmPmlen16 && (csr_new_value[33:32] == 2'b11)))
            f_old_senvcfg_pmm <= csr_new_value[33:32];
        end
        riscv_pkg::CsrStimecmp: f_old_stimecmp <= csr_new_value;
        // Without counters the profiling state keeps its reset value.
        riscv_pkg::CsrMperfSel: if (PerfCountersPresent) f_old_perf_counter_select <= csr_new_value;
        riscv_pkg::CsrMperfCtl:
        if (PerfCountersPresent && csr_write_intent)
          f_old_perf_cache_previous_select <= csr_new_value[1];
        default: ;
      endcase
    end
  end

  // HPM counters and mhpmevent fields, and LCOFIP, with take-over-write
  // priority from the trap inputs.
  logic [NumHpm-1:0][63:0] f_old_mhpmcounter;
  logic [NumHpm-1:0][ 1:0] f_old_hpm_count_q;
  logic [NumHpm-1:0] f_old_hpm_select, f_old_hpm_alt, f_old_hpm_of, f_old_hpm_minh;
  logic [NumHpm-1:0] f_old_hpm_sinh, f_old_hpm_uinh, f_old_hpm_perf;
  logic [NumHpm-1:0][7:0] f_old_hpm_perf_idx;
  logic [NumHpm-1:0] f_old_hpm_vec;
  logic [NumHpm-1:0][3:0] f_old_hpm_vec_idx;
  logic f_old_mip_lcofip;
  always_ff @(posedge i_clk) begin
    f_old_mhpmcounter <= mhpmcounter;
    f_old_hpm_count_q <= hpm_count_q;
    f_old_hpm_select <= hpm_select;
    f_old_hpm_alt <= hpm_alt;
    f_old_hpm_vec <= hpm_vec;
    f_old_hpm_vec_idx <= hpm_vec_idx;
    f_old_hpm_perf <= hpm_perf;
    f_old_hpm_perf_idx <= hpm_perf_idx;
    f_old_hpm_of <= hpm_of;
    f_old_hpm_minh <= hpm_minh;
    f_old_hpm_sinh <= hpm_sinh;
    f_old_hpm_uinh <= hpm_uinh;
    f_old_mip_lcofip <= mip_lcofip || hpm_lcof_request_q;
    if (i_rst) begin
      f_old_mhpmcounter <= '0;
      f_old_hpm_count_q <= '0;
      f_old_hpm_select <= '0;
      f_old_hpm_alt <= '0;
      f_old_hpm_vec <= '0;
      f_old_hpm_vec_idx <= '0;
      f_old_hpm_perf <= '0;
      f_old_hpm_perf_idx <= '0;
      f_old_hpm_of <= '0;
      f_old_hpm_minh <= '0;
      f_old_hpm_sinh <= '0;
      f_old_hpm_uinh <= '0;
      f_old_mip_lcofip <= 1'b0;
    end else begin
      for (int k = 0; k < int'(NumHpm); k++) begin
        if (f_old_counter_write &&
            (i_csr_address == 12'(riscv_pkg::CsrMcycle + 12'(k + HpmFirst)))) begin
          f_old_hpm_count_q[k] <= 2'd0;
          f_old_mhpmcounter[k] <= csr_new_value;
        end else begin
          f_old_hpm_count_q[k] <= (mcountinhibit_hpm[k] || !hpm_select[k] ||
                                   hpm_mode_inhibit[k]) ? 2'd0 : hpm_event_count[k];
          f_old_mhpmcounter[k] <= mhpmcounter_accumulated[k][63:0];
          if (mhpmcounter_accumulated[k][64]) f_old_hpm_of[k] <= 1'b1;
        end
        if (f_old_counter_write &&
            (i_csr_address == 12'(riscv_pkg::CsrMcountinhibit + 12'(k + HpmFirst)))) begin
          f_old_hpm_vec[k] <= VECTOR && csr_new_value[55:4] == 2;
          f_old_hpm_vec_idx[k] <= csr_new_value[3:0];
          f_old_hpm_select[k] <= (VECTOR && csr_new_value[55:4] == 2) ||
              (csr_new_value[55:0] == 56'(k + HpmFirst)) ||
              ((HpmAltSelectors[8*k+:8] != 8'd0) &&
               (csr_new_value[55:0] == 56'(HpmAltSelectors[8*k+:8]))) ||
              ((PERF_COUNTERS != 0) && (csr_new_value[55:8] == 48'h1) &&
               riscv_pkg::PerfHpmEventSelectable[csr_new_value[7:0]]);
          f_old_hpm_perf[k] <= ((PERF_COUNTERS != 0) && (csr_new_value[55:8] == 48'h1) &&
               riscv_pkg::PerfHpmEventSelectable[csr_new_value[7:0]]);
          f_old_hpm_perf_idx[k] <= ((PERF_COUNTERS != 0) && (csr_new_value[55:8] == 48'h1) &&
               riscv_pkg::PerfHpmEventSelectable[csr_new_value[7:0]]) ?
              csr_new_value[7:0] : 8'd0;
          f_old_hpm_alt[k] <= (HpmAltSelectors[8*k+:8] != 8'd0) &&
              (csr_new_value[55:0] == 56'(HpmAltSelectors[8*k+:8]));
          {f_old_hpm_of[k], f_old_hpm_minh[k], f_old_hpm_sinh[k], f_old_hpm_uinh[k]} <=
              csr_new_value[63:60];
        end
      end
      if (i_csr_write_enable && i_csr_read_enable && !(i_trap_taken && !i_trap_to_d)) begin
        if (i_csr_address == riscv_pkg::CsrMip)
          f_old_mip_lcofip <= csr_new_value[riscv_pkg::MieLcofBit] || hpm_lcof_request_q;
        else if ((i_csr_address == riscv_pkg::CsrSip) && mideleg_lcofi)
          f_old_mip_lcofip <= csr_new_value[riscv_pkg::MieLcofBit] || hpm_lcof_request_q;
      end
    end
  end

  always_ff @(posedge i_clk) f_csr_ref_valid <= f_csr_legal;
  always_comb begin
    if (f_csr_legal) begin
      assert (csr_translation_flush_req_d == f_old_translation_req);
      assert (csr_tlb_flush_all_req_d == f_old_tlb_flush_all_req);
      assert ({next_mstatus_mie, next_mstatus_mpie, next_mstatus_mpp, next_mstatus_mprv,
               next_mstatus_fs, next_mstatus_sie, next_mstatus_spie, next_mstatus_spp,
               next_mstatus_sum, next_mstatus_mxr, next_mstatus_tvm, next_mstatus_tw,
               next_mstatus_tsr} ==
              {f_old_next_mstatus_mie, f_old_next_mstatus_mpie, f_old_next_mstatus_mpp,
               f_old_next_mstatus_mprv, f_old_next_mstatus_fs, f_old_next_mstatus_sie,
               f_old_next_mstatus_spie, f_old_next_mstatus_spp, f_old_next_mstatus_sum,
               f_old_next_mstatus_mxr, f_old_next_mstatus_tvm, f_old_next_mstatus_tw,
               f_old_next_mstatus_tsr});
      assert (next_priv == f_old_next_priv);
      assert ({next_mie_msie, next_mie_mtie, next_mie_meie, next_mie_ssie, next_mie_stie,
               next_mie_seie, next_mie_lcofie} ==
              {f_old_next_mie_msie, f_old_next_mie_mtie, f_old_next_mie_meie,
               f_old_next_mie_ssie, f_old_next_mie_stie, f_old_next_mie_seie,
               f_old_next_mie_lcofie});
    end
    if (f_csr_ref_valid) begin
      assert (debug_mode_q == f_old_debug_mode_q);
      assert ({dcsr_ebreakm, dcsr_ebreaks, dcsr_ebreaku, dcsr_step} ==
              {f_old_dcsr_ebreakm, f_old_dcsr_ebreaks, f_old_dcsr_ebreaku, f_old_dcsr_step});
      assert (dcsr_cause == f_old_dcsr_cause);
      assert (dcsr_prv == f_old_dcsr_prv);
      assert (dpc == f_old_dpc);
      assert (dscratch0 == f_old_dscratch0);
      assert (dscratch1 == f_old_dscratch1);
      assert (cycle_counter == f_old_cycle_counter);
      assert (instret_counter == f_old_instret_counter);
      assert (instruction_retired_count_q == f_old_instruction_retired_count_q);
      assert (mcause == f_old_mcause);
      assert (mcounteren_q == f_old_mcounteren_q);
      assert (mcountinhibit_cy == f_old_mcountinhibit_cy);
      assert (mcountinhibit_ir == f_old_mcountinhibit_ir);
      assert (mcountinhibit_hpm == f_old_mcountinhibit_hpm);
      assert (mideleg_lcofi == f_old_mideleg_lcofi);
      assert (mip_lcofip == f_old_mip_lcofip);
      assert (mhpmcounter == f_old_mhpmcounter);
      assert (hpm_count_q == f_old_hpm_count_q);
      assert ({hpm_vec, hpm_vec_idx, hpm_select, hpm_alt, hpm_perf, hpm_perf_idx,
               hpm_of, hpm_minh, hpm_sinh, hpm_uinh} ==
              {f_old_hpm_vec, f_old_hpm_vec_idx, f_old_hpm_select, f_old_hpm_alt,
               f_old_hpm_perf, f_old_hpm_perf_idx, f_old_hpm_of,
               f_old_hpm_minh, f_old_hpm_sinh, f_old_hpm_uinh});
      assert (medeleg_q == f_old_medeleg_q);
      assert (menvcfg_cbze == f_old_menvcfg_cbze);
      assert ({menvcfg_cbcfe, menvcfg_cbie} == {f_old_menvcfg_cbcfe, f_old_menvcfg_cbie});
      assert (menvcfg_pbmte == f_old_menvcfg_pbmte);
      assert (menvcfg_fiom == f_old_menvcfg_fiom);
      assert (menvcfg_stce == f_old_menvcfg_stce);
      assert (mepc == f_old_mepc);
      assert (mideleg_sei == f_old_mideleg_sei);
      assert (mideleg_ssi == f_old_mideleg_ssi);
      assert (mideleg_sti == f_old_mideleg_sti);
      assert (mip_seip == f_old_mip_seip);
      assert (mip_ssip == f_old_mip_ssip);
      assert (mip_stip == f_old_mip_stip);
      assert (mscratch == f_old_mscratch);
      assert (mtval == f_old_mtval);
      assert (mtvec == f_old_mtvec);
      assert (mtvec_traps_misaligned_q == f_old_mtvec_traps_misaligned_q);
      assert (perf_cache_previous_select == f_old_perf_cache_previous_select);
      assert (perf_counter_select == f_old_perf_counter_select);
      assert (satp_mode_sv39 == f_old_satp_mode_sv39);
      assert (satp_asid == f_old_satp_asid);
      assert (satp_ppn == f_old_satp_ppn);
      assert (scause == f_old_scause);
      assert (scounteren_q == f_old_scounteren_q);
      assert (senvcfg_cbze == f_old_senvcfg_cbze);
      assert ({senvcfg_cbcfe, senvcfg_cbie} == {f_old_senvcfg_cbcfe, f_old_senvcfg_cbie});
      assert (senvcfg_fiom == f_old_senvcfg_fiom);
      assert (senvcfg_pmm == f_old_senvcfg_pmm);
      assert (o_mmu_pm_mode == (f_old_pm_enable ? f_old_senvcfg_pmm : 2'b00));
      assert (sepc == f_old_sepc);
      assert (sscratch == f_old_sscratch);
      assert (stimecmp == f_old_stimecmp);
      assert (stval == f_old_stval);
      assert (stvec == f_old_stvec);
    end
  end
`endif

`ifdef CSR_SSCOFPMF_PROOF
  // Sscofpmf per-counter and LCOFIP properties (formal/csr_sscofpmf.sby):
  // one-step relations over explicit previous-cycle registers, proved by
  // k-induction from arbitrary state, with no assumptions. Explicit
  // registers replace $past and labels in the generate loop, where Yosys
  // names cells by source location and would merge the iterations.
  logic f_hpm_q_valid = 1'b0;
  logic [NumHpm-1:0] f_q_mhpmevent_write, f_q_mhpmcounter_write, f_q_hpm_overflow;
  logic [NumHpm-1:0] f_q_hpm_of, f_q_hpm_select, f_q_mcountinhibit_hpm;
  logic [NumHpm-1:0] f_q_hpm_minh, f_q_hpm_sinh, f_q_hpm_uinh, f_q_hpm_lcof_request;
  logic [NumHpm-1:0][63:0] f_q_mhpmcounter;
  logic [NumHpm-1:0][1:0] f_q_hpm_count_q, f_q_hpm_event_count, f_q_hpm_event_priv;
  logic [XLEN-1:0] f_q_csr_new_value;
  logic [1:0] f_q_priv;
  logic f_q_hpm_lcof_request_q, f_q_mip_lcofip, f_q_lcofip_written;
  always @(posedge i_clk) begin
    f_hpm_q_valid <= !i_rst;
    f_q_mhpmevent_write <= mhpmevent_write;
    f_q_mhpmcounter_write <= mhpmcounter_write;
    f_q_hpm_overflow <= hpm_overflow;
    f_q_hpm_of <= hpm_of;
    f_q_hpm_select <= hpm_select;
    f_q_mcountinhibit_hpm <= mcountinhibit_hpm;
    f_q_hpm_minh <= hpm_minh;
    f_q_hpm_sinh <= hpm_sinh;
    f_q_hpm_uinh <= hpm_uinh;
    f_q_hpm_lcof_request <= hpm_lcof_request;
    f_q_mhpmcounter <= mhpmcounter;
    f_q_hpm_count_q <= hpm_count_q;
    f_q_hpm_event_count <= hpm_event_count;
    f_q_hpm_event_priv <= hpm_event_priv;
    f_q_csr_new_value <= csr_new_value;
    f_q_priv <= priv_q;
    f_q_hpm_lcof_request_q <= hpm_lcof_request_q;
    f_q_mip_lcofip <= mip_lcofip;
    f_q_lcofip_written <= storage_csr_write &&
        ((i_csr_address == riscv_pkg::CsrMip) ||
         ((i_csr_address == riscv_pkg::CsrSip) && mideleg_lcofi));
  end
  // Prove the entire mode history from the source edge, including
  // arbitrary transitions during transport.
  if (VECTOR) begin : gen_f_vec_priv
    always @(posedge i_clk) begin
      if (f_hpm_q_valid && !i_rst) begin
        assert (retire_priv_q == f_q_priv);
        assert (vec_priv_d2_q == $past(retire_priv_q));
        assert (vec_priv_d3_q == $past(vec_priv_d2_q));
      end
    end
  end
  for (genvar n = HpmFirst; n <= HpmLast; n++) begin : gen_f_sscofpmf
    localparam int unsigned K = n - HpmFirst;
    logic [8:0] f_selector_q;
    wire [1:0] f_pulse_count = {1'b0, hpm_perf[K] ?
        (hpm_perf_valid_q[K] && i_hpm_perf_event[K]) : vec_events[hpm_vec_idx[K]]};
    // Reconstruct the decision from sampled controls and event privilege;
    // copying the DUT's inhibit wire could hide an over-inhibited mode.
    wire f_inhibited_ref =
        (f_q_hpm_minh[K] && (f_q_hpm_event_priv[K] == riscv_pkg::PrivM)) ||
        (f_q_hpm_sinh[K] && (f_q_hpm_event_priv[K] == riscv_pkg::PrivS)) ||
        (f_q_hpm_uinh[K] && (f_q_hpm_event_priv[K] == riscv_pkg::PrivU));
    always @(posedge i_clk) begin
      f_selector_q <= mhpmevent[K][8:0];
      if (!i_rst) begin
        // VSINH, VUINH, WPRI and the event field above the selector read zero.
        assert (mhpmevent[K][59:9] == '0);
        assert (mhpmevent[K][8:0] == (hpm_perf[K] ? {1'b1, hpm_perf_idx[K]} :
                                      hpm_vec[K] ? {5'h02, hpm_vec_idx[K]} :
                                      {1'b0, hpm_alt[K] ? HpmAltSelectors[8*K+:8] :
                                       hpm_select[K] ? 8'(n) : 8'd0}));
        // Check the routed pulse or the fixed and alternate inputs by number.
        if (n == 3)
          assert ((hpm_perf[K] || hpm_vec[K]) ? (hpm_event_count[K] == f_pulse_count) :
                  hpm_event_count[K] ==
                  (hpm_alt[K] ? {1'b0, i_l1i_refill} : i_branch_retired_count));
        if (n == 4)
          assert ((hpm_perf[K] || hpm_vec[K]) ? (hpm_event_count[K] == f_pulse_count) :
                  hpm_event_count[K] == (hpm_alt[K] ? {1'b0, csr_translation_flush_req_q} :
                                         i_branch_mispredict_count));
        if (n == 5)
          assert ((hpm_perf[K] || hpm_vec[K]) ? (hpm_event_count[K] == f_pulse_count) :
                  hpm_event_count[K] == {1'b0, hpm_alt[K] ? i_l2_prefetch_miss : i_itlb_miss});
        if (n == 6)
          assert ((hpm_perf[K] || hpm_vec[K]) ? (hpm_event_count[K] == f_pulse_count) :
                  hpm_event_count[K] == {1'b0, hpm_alt[K] ? i_l2_demand_miss : i_dtlb_miss});
        if (n == 7)
          assert ((hpm_perf[K] || hpm_vec[K]) ? (hpm_event_count[K] == f_pulse_count) :
                  hpm_event_count[K] == {1'b0, hpm_alt[K] ? i_sfence_tlb_flush : i_l1d_miss});
        if (n == 8)
          assert ((hpm_perf[K] || hpm_vec[K]) ? (hpm_event_count[K] == f_pulse_count) :
                  hpm_event_count[K] == {1'b0, hpm_alt[K] ? i_walk_busy : i_sq_full_stall});
        if (n == 9) assert ((hpm_perf[K] || hpm_vec[K]) ? (hpm_event_count[K] == f_pulse_count) :
                  hpm_event_count[K] == 2'd1);
        if (n == 10) assert ((hpm_perf[K] || hpm_vec[K]) ? (hpm_event_count[K] == f_pulse_count) :
                  hpm_event_count[K] == i_instruction_retired_count);
      end
      if (f_hpm_q_valid && !i_rst) begin
        // Compare the stored selectors independently of the write decode.
        if (hpm_perf[K]) assert (hpm_perf_valid_q[K] == (f_selector_q == mhpmevent[K][8:0]));
        // OF is sticky: only an mhpmevent write clears it.
        if (!f_q_mhpmevent_write[K]) assert (!f_q_hpm_of[K] || hpm_of[K]);
        // A wrap sets OF on its edge unless an mhpmevent write installs OF.
        if (f_q_hpm_overflow[K] && !f_q_mhpmevent_write[K]) assert (hpm_of[K]);
        // OF changes only on a wrap or an mhpmevent write.
        if (!f_q_hpm_overflow[K] && !f_q_mhpmevent_write[K]) assert (hpm_of[K] == f_q_hpm_of[K]);
        // Counter writes never overflow and install the CSR result.
        if (f_q_mhpmcounter_write[K]) begin
          assert (!f_q_hpm_overflow[K]);
          assert (mhpmcounter[K] == f_q_csr_new_value);
        end else begin
          assert (mhpmcounter[K] == f_q_mhpmcounter[K] + 64'(f_q_hpm_count_q[K]));
          // The wrap is exactly the unsigned overflow of the 64-bit counter.
          assert (f_q_hpm_overflow[K] == (mhpmcounter[K] < f_q_mhpmcounter[K]));
        end
        // Inhibits: mcountinhibit, a deselected event, a counter write, or
        // the xINH bit of the event's privilege stage zero.
        if (f_q_mcountinhibit_hpm[K] || !f_q_hpm_select[K] || f_q_mhpmcounter_write[K])
          assert (hpm_count_q[K] == 2'd0);
        if (f_inhibited_ref) assert (hpm_count_q[K] == 2'd0);
        if (!f_q_mcountinhibit_hpm[K] && f_q_hpm_select[K] && !f_q_mhpmcounter_write[K] &&
            !f_inhibited_ref)
          assert (hpm_count_q[K] == f_q_hpm_event_count[K]);
        // Classify independently of the DUT's event mask. Counter 4's
        // alternate event is also delayed by its committed CSR's register;
        // counter 3's alternate (L1I refills) is a cycle event.
        assert (hpm_event_priv[K] == (hpm_vec[K] ? vec_priv_d3_q : (!hpm_perf[K] &&
                                       (((n == 3) && !hpm_alt[K]) || (n == 4) || (n == 10))) ?
                                      f_q_priv : priv_q));
        // Each request is exactly the independently checked wrap with old
        // OF clear, including when a selector write changes OF on that edge.
        assert (f_q_hpm_lcof_request[K] == (f_q_hpm_overflow[K] && !f_q_hpm_of[K]));
        // An mhpmevent write installs OF, the xINH bits and the selector.
        if (f_q_mhpmevent_write[K]) begin
          assert ({hpm_of[K], hpm_minh[K], hpm_sinh[K], hpm_uinh[K]} == f_q_csr_new_value[63:60]);
          assert ({hpm_vec[K], hpm_vec_idx[K], hpm_select[K]} ==
              {VECTOR && (f_q_csr_new_value[55:4] == 2), f_q_csr_new_value[3:0],
               (VECTOR && (f_q_csr_new_value[55:4] == 2)) || (f_q_csr_new_value[55:0] == 56'(n)) ||
                                    ((HpmAltSelectors[8*K+:8] != 8'd0) &&
                                     (f_q_csr_new_value[55:0] == 56'(HpmAltSelectors[8*K+:8]))) ||
                                    ((PERF_COUNTERS != 0) && (f_q_csr_new_value[55:8] == 48'h1) &&
                                     riscv_pkg::PerfHpmEventSelectable[f_q_csr_new_value[7:0]])});
          assert (hpm_alt[K] == ((HpmAltSelectors[8*K+:8] != 8'd0) &&
                                 (f_q_csr_new_value[55:0] == 56'(HpmAltSelectors[8*K+:8]))));
        end
      end
    end
  end


  always @(posedge i_clk) begin
    if (f_hpm_q_valid && !i_rst) begin
      // A request is generated only on a wrap with OF clear, and registers
      // once before it sets LCOFIP.
      p_lcof_request_registered : assert (hpm_lcof_request_q == |(f_q_hpm_overflow & ~f_q_hpm_of));
      if (f_q_hpm_lcof_request_q) p_lcof_request_sets_lcofip : assert (mip_lcofip);
      // Otherwise LCOFIP changes only through mip, or sip while delegated.
      if (!f_q_hpm_lcof_request_q && !f_q_lcofip_written)
        p_lcofip_stable : assert (mip_lcofip == f_q_mip_lcofip);
      p_lcofip_update_exact :
      assert (mip_lcofip == (f_q_hpm_lcof_request_q ||
          (f_q_lcofip_written ? f_q_csr_new_value[riscv_pkg::MieLcofBit] : f_q_mip_lcofip)));
    end
    // A wrap with OF already set raises no request.
    p_of_set_no_request : assert (((hpm_overflow & hpm_of) & hpm_lcof_request) == '0);
  end
`endif  // CSR_SSCOFPMF_PROOF

endmodule : csr_file
