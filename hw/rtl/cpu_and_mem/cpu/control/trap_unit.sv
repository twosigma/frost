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
 * Trap and return control for M/S/U privilege and Debug Mode.
 * Trap entry saves xepc/xcause/xtval, moves xIE to xPIE, and redirects to
 * xtvec. medeleg selects S for exceptions from below M; mideleg delegates
 * supervisor interrupts. MRET/SRET restore state and redirect to xepc.
 * Every take waits for committed stores to drain. AMO and device-read
 * shields also defer interrupts and Debug Mode requests; see the ports.
 *
 * Interrupt eligibility is evaluated per target class:
 *   M-target (mideleg[i]=0, including all machine classes):
 *     pending && mie[i] && (priv < M || mstatus.MIE)
 *   S-target (mideleg[i]=1, supervisor or local classes):
 *     pending && mie[i] && (priv == U || (priv == S && sstatus.SIE))
 * A sampled M request takes priority over an armed S request. Within M,
 * priority is MEI > MSI > MTI > SEI > SSI > STI > LCOFI; within S,
 * SEI > SSI > STI > LCOFI. LCOFI (Sscofpmf local counter overflow, cause 13)
 * is a delegable local interrupt like the supervisor classes.
 *
 * Debug Mode (RISC-V Debug Spec 0.13.2) uses a third take class, D:
 *   - haltreq and step completion enter Debug Mode, save dpc/dcsr, and
 *     redirect to the park word. They take priority over M/S interrupts.
 *     Like an interrupt, a ready request is taken before the head
 *     instruction, so an ebreak at the head enters Debug Mode only after
 *     resume.
 *   - ebreak enters Debug Mode when the current privilege's dcsr.ebreak bit
 *     is set; dpc points at the ebreak.
 *   - Debug Mode exceptions re-park without CSR writes. Memory-order replays
 *     instead restart at the faulting PC, in every mode, without CSR writes.
 *   - M/S interrupts are masked in Debug Mode and during a step (stepie=0).
 *   - go redirects to the debug module's requested target without CSR writes.
 *   - DRET uses the xRET drain/inhibit protocol, redirects to dpc, and
 *     restores dcsr.prv through csr_file.
 *
 * cpu_ooo ties i_wfi_start low and leaves o_stall_for_wfi unconnected;
 * the ROB holds WFI at its head. WFI wakes on any pending interrupt, or
 * takes the interrupt if enabled.
 *
 * See csr_file, cpu_ooo, and ooo_pipeline_control for state and redirects.
 */
module trap_unit #(
    parameter int unsigned XLEN = riscv_pkg::XLEN
) (
    input logic i_clk,
    input logic i_rst,

    // Pipeline control
    input logic i_pipeline_stall,
    // High alongside the CSR storage update. Refresh registered interrupt
    // sources before consuming them. The write may enable a higher source.
    // Detection continues, and synchronous exceptions, debug and xRET remain
    // independent of this interrupt-only window.
    input logic i_csr_irq_update,

    // Full flushes must wait for committed stores to drain or the SQ would
    // discard architectural writes. o_trap_drain_wait also holds commit so a
    // continuing store stream cannot starve the trap.
    input  logic i_sq_committed_empty,
    output logic o_trap_drain_wait,

    // AMO interrupt shield, registered in cpu_ooo. A flush after the write
    // launches could repeat the AMO and discard its completion while
    // amo_variable_inflight hides it from the SQ, stranding write_inflight_cnt
    // for a colliding handler store. AMOs issue after committed stores drain,
    // and commit stays enabled during deferral, so the interrupt follows commit.
    // Unless a drain or armed take defers the start, the head shield rises a cycle after
    // the atomic reaches the head, before any write (at least three cycles
    // later). It falls on raw retirement. Coherent ownership can keep this
    // input high until installation and release. Earlier flushes use
    // the LQ's drop_mem_response_pending. Exceptions remain enabled because
    // AMOs fault before accessing memory.
    input logic i_amo_at_head,

    // Device-read interrupt shield, registered in cpu_ooo. A flush between
    // acceptance and commit could repeat an irrevocable read, such as a FIFO
    // pop. The router waits a full shielded cycle before arming the read.
    // Arming requires drained stores. The deferred take is already armed, so
    // neither term of o_trap_drain_wait holds commit; the interrupt follows the
    // load's commit. Misalignment faults remain enabled and access no device.
    input  logic i_device_read_at_head,
    // A D, M or S take is armed (registered). cpu_ooo holds back the next
    // atomic or device access while its shield is down so adjacent accesses
    // cannot keep re-raising it and starve the take.
    output logic o_int_take_armed,

    // CSR values from csr_file
    input logic [XLEN-1:0] i_mstatus,
    input logic [XLEN-1:0] i_mie,
    input logic [XLEN-1:0] i_mtvec,
    input logic [XLEN-1:0] i_mepc,
    input logic [XLEN-1:0] i_stvec,
    input logic [XLEN-1:0] i_sepc,

    // Direct copies of the MIE/SIE bits, for timing.
    input logic i_mstatus_mie_direct,
    input logic i_sstatus_sie_direct,

    // Delegation state. i_mideleg_s packs {SEI, STI, SSI}; i_medeleg indexes
    // by the synchronous cause code (bits 15:0; with RVY also the CHERI
    // causes 32 to 36).
    input logic [2:0] i_mideleg_s,
    input logic [riscv_pkg::MedelegW-1:0] i_medeleg,

    // Current privilege mode. An interrupt targeting mode x is taken whenever
    // running below x regardless of x's global enable, and never when running
    // above x (RISC-V privileged spec).
    input logic [1:0] i_priv,

    // Interrupt pending inputs: machine classes from the platform, supervisor
    // classes from csr_file's effective sip bits {SEIP, STIP, SSIP}.
    input riscv_pkg::interrupt_t i_interrupts,
    input logic [2:0] i_s_pending,
    // Sscofpmf: mip.LCOFIP and mideleg bit 13 from csr_file; mie.LCOFIE is
    // i_mie[13].
    input logic i_lcof_pending = 1'b0,
    input logic i_mideleg_lcof = 1'b0,

    // Exception inputs from ROB commit/trap arbitration
    input logic i_exception_valid,
    input logic [XLEN-1:0] i_exception_cause,
`ifdef FROST_RVY
    // The parcel check wins over an instruction access or page fault.
    // Other causes, including engine faults, keep their cause and value.
    input logic i_exception_pcc_fault = 1'b0,
`endif
    // The trap value before the pointer-masking transform, and the
    // transform's mode (Off when none applies) and translation state. Latched
    // with the exception; o_trap_value applies riscv_pkg::pm_tval to them.
    input logic [XLEN-1:0] i_exception_tval,
    input riscv_pkg::pm_mode_t i_exception_tval_pm_mode = riscv_pkg::EnvcfgPmmOff,
    input logic i_exception_tval_virt = 1'b0,
    input logic [XLEN-1:0] i_exception_pc,
    // Misaligned-access assist: the exception is a plain load or store's
    // address-misaligned exception that the misaligned-access engine performs.
    // Its take writes no CSR, like a memory-order replay, redirects to the
    // instruction's fall-through PC (i_exception_next_pc) and raises
    // o_assist_start. Latched with the exception.
    input logic i_exception_assist = 1'b0,
    input logic [XLEN-1:0] i_exception_next_pc = '0,
    output logic o_assist_start,
    input logic [XLEN-1:0] i_interrupt_pc,

    // xRET trap-return requests (mutually exclusive; SRET follows the exact
    // MRET protocol including the registered inhibit window)
    input logic i_mret_start,
    input logic i_sret_start,

    // WFI wait request
    input logic i_wfi_start,

    // Debug Mode. All are registered core-side state or levels
    // held until acknowledged by the take they request.
    input logic            i_debug_mode,
    input logic            i_dbg_haltreq,     // dmcontrol.haltreq (level)
    input logic            i_dbg_step_req,    // step done: halt at the next head (level)
    input logic            i_dbg_step_armed,  // a single step is running: mask M/S
    input logic            i_dbg_go,          // DM redirect request (level, Debug Mode)
    input logic [XLEN-1:0] i_dbg_go_target,
    input logic [     2:0] i_dcsr_ebreak,     // {ebreakm, ebreaks, ebreaku}
    input logic [XLEN-1:0] i_dpc,
    input logic            i_dret_start,

    // Trap control outputs
    output logic o_trap_taken,  // Trap is being taken this cycle
    output logic o_trap_to_s,  // Entry targets S-mode CSRs
    output logic o_mret_taken,  // MRET is being executed
    output logic o_sret_taken,  // SRET is being executed
    // Same-cycle OR of trap and all xRET takes, factored before arbitration.
    output logic o_trap_or_xret_taken,
    output logic [XLEN-1:0] o_trap_target,  // Trap vector, xRET/replay PC, or Debug Mode address
    // Trap-entry target before xRET selection; meaningful on o_trap_taken.
    output logic [XLEN-1:0] o_trap_entry_target,

    // Trap-entry data for csr_file
    output logic [XLEN-1:0] o_trap_pc,     // PC to save to mepc, sepc, or dpc
    output logic [XLEN-1:0] o_trap_cause,  // Cause to save to mcause/scause
    output logic [XLEN-1:0] o_trap_value,  // Value to save to mtval/stval

    // csr_file's entry enables, at most one set, built beside o_trap_taken for
    // timing. They equal o_trap_taken && !o_trap_no_csr together with
    // !o_trap_to_d && !o_trap_to_s (M-side save), !o_trap_to_d && o_trap_to_s
    // (S-side save), and o_trap_to_d (Debug Mode entry).
    output logic o_trap_save_m,
    output logic o_trap_save_s,
    output logic o_trap_enter_d,

    // Redirect qualifiers, valid with o_trap_taken:
    //   o_trap_to_d: Debug Mode entry; csr_file saves dpc/dcsr and sets priv=M.
    //   o_trap_no_csr: go, debug exception, or memory replay; cpu_ooo withholds
    //                  csr_file's i_trap_taken.
    //   o_dbg_cause: dcsr.cause for entry (1 ebreak, 3 haltreq, 4 step).
    output logic       o_trap_to_d,
    output logic       o_trap_no_csr,
    output logic [2:0] o_dbg_cause,
    output logic       o_dret_taken,         // DRET is being executed
    output logic       o_dbg_go_taken,       // the go redirect fired
    output logic       o_dbg_park_entry,     // a Debug Mode exception re-parked
    output logic       o_dbg_park_exception, // ...and it was not the ebreak

    // WFI stall output
    output logic o_stall_for_wfi  // Stall pipeline for WFI
);

`ifndef SYNTHESIS
`ifdef FROST_COVERAGE
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) reset_seen_q <= 1'b1;
`endif
`endif

  logic mstatus_mie;
  assign mstatus_mie = i_mstatus_mie_direct;
  logic sstatus_sie;
  assign sstatus_sie = i_sstatus_sie_direct;

  // mie holds the supervisor enables alongside the machine ones; the sie CSR
  // is only a view of them.
  logic mie_meie, mie_mtie, mie_msie;
  logic mie_seie, mie_stie, mie_ssie;
  assign mie_meie = i_mie[riscv_pkg::MieMeiBit];
  assign mie_mtie = i_mie[riscv_pkg::MieMtiBit];
  assign mie_msie = i_mie[riscv_pkg::MieMsiBit];
  assign mie_seie = i_mie[riscv_pkg::MieSeiBit];
  assign mie_stie = i_mie[riscv_pkg::MieStiBit];
  assign mie_ssie = i_mie[riscv_pkg::MieSsiBit];
  logic mie_lcofie;
  assign mie_lcofie = i_mie[riscv_pkg::MieLcofBit];

  // Supervisor and local pending bits and delegation selects.
  logic seip, stip, ssip, lcofip;
  assign {seip, stip, ssip} = i_s_pending;
  assign lcofip = i_lcof_pending;
  logic deleg_sei, deleg_sti, deleg_ssi, deleg_lcof;
  assign {deleg_sei, deleg_sti, deleg_ssi} = i_mideleg_s;
  assign deleg_lcof = i_mideleg_lcof;

  // trap_taken_prev prevents re-entry in the cycle after a CSR update.
  // The xRET markers cover the next cycle's registered flush: an old
  // interrupt sample must not trap with xepc pointing at the retired xRET.
  // The attributes retain separate trap/xRET registers for fanout.
  (* keep = "true", equivalent_register_removal = "no", max_fanout = 32 *)
  logic trap_taken_prev;
  (* keep = "true", equivalent_register_removal = "no", max_fanout = 32 *)
  logic mret_taken_prev;
  (* keep = "true", equivalent_register_removal = "no", max_fanout = 32 *)
  logic sret_taken_prev;
  (* keep = "true", equivalent_register_removal = "no", max_fanout = 32 *)
  logic dret_taken_prev;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      trap_taken_prev <= 1'b0;
      mret_taken_prev <= 1'b0;
      sret_taken_prev <= 1'b0;
      dret_taken_prev <= 1'b0;
    end else begin
      trap_taken_prev <= o_trap_taken;
      mret_taken_prev <= o_mret_taken;
      sret_taken_prev <= o_sret_taken;
      dret_taken_prev <= o_dret_taken;
    end
  end

  // Register the xRET starts for timing. An eligible interrupt may win in
  // the first start cycle: xepc points at the uncommitted xRET, and the full
  // flush resets the serializer so xRET re-executes after the handler.
  // A withdrawal holds the first boundary open, including the xRET
  // start. Only an accepted start can inhibit interrupts on the next cycle.
  logic irq_wait;
  logic mret_start_q;
  logic sret_start_q;
  logic dret_start_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      mret_start_q <= 1'b0;
      sret_start_q <= 1'b0;
      dret_start_q <= 1'b0;
    end else begin
      mret_start_q <= i_mret_start && !irq_wait;
      sret_start_q <= i_sret_start && !irq_wait;
      dret_start_q <= i_dret_start && !irq_wait;
    end
  end
  // MRET, SRET, and DRET redirect through the same recovery path, so one
  // combined inhibit covers all three, from the registered start through the
  // cycle after the take.
  logic mret_interrupt_inhibit;
  assign mret_interrupt_inhibit = mret_start_q || mret_taken_prev ||
      sret_start_q || sret_taken_prev || dret_start_q || dret_taken_prev;

  // Per-target-class interrupt qualification (see the header), gated by
  // !trap_taken_prev to prevent re-entry and by the xRET inhibit.
  //
  // M-target global enable: mstatus.MIE while in M, always enabled below M.
  // Interrupts are never taken in Debug Mode, nor while a single step is
  // armed (dcsr.stepie is hardwired 0). The masks sit in the global enables
  // so the latch and hold logic treat them like a cleared xIE.
  logic debug_int_mask;
  assign debug_int_mask = i_debug_mode || i_dbg_step_armed;
  logic m_int_globally_enabled;
  assign m_int_globally_enabled = (mstatus_mie || (i_priv != riscv_pkg::PrivM)) && !debug_int_mask;
  // S-target global enable: sstatus.SIE while in S, always enabled in U,
  // never in M (an S-target interrupt cannot preempt M-mode).
  logic s_int_globally_enabled;
  assign s_int_globally_enabled = ((i_priv == riscv_pkg::PrivU) ||
      ((i_priv == riscv_pkg::PrivS) && sstatus_sie)) && !debug_int_mask;

  // Machine-class sources are M-target always (mideleg's machine bits are
  // read-only zero). Supervisor-class sources target S when delegated, M
  // otherwise.
  logic meip_enabled, mtip_enabled, msip_enabled;
  logic seip_m_enabled, stip_m_enabled, ssip_m_enabled;
  logic seip_s_enabled, stip_s_enabled, ssip_s_enabled;
  logic lcof_m_enabled, lcof_s_enabled;
  assign lcof_m_enabled = lcofip && mie_lcofie && !deleg_lcof && m_int_globally_enabled &&
      !trap_taken_prev && !mret_interrupt_inhibit;
  assign lcof_s_enabled = lcofip && mie_lcofie && deleg_lcof && s_int_globally_enabled &&
      !trap_taken_prev && !mret_interrupt_inhibit;
  assign meip_enabled = i_interrupts.meip && mie_meie && m_int_globally_enabled &&
      !trap_taken_prev && !mret_interrupt_inhibit;
  assign mtip_enabled = i_interrupts.mtip && mie_mtie && m_int_globally_enabled &&
      !trap_taken_prev && !mret_interrupt_inhibit;
  assign msip_enabled = i_interrupts.msip && mie_msie && m_int_globally_enabled &&
      !trap_taken_prev && !mret_interrupt_inhibit;
  assign seip_m_enabled = seip && mie_seie && !deleg_sei && m_int_globally_enabled &&
      !trap_taken_prev && !mret_interrupt_inhibit;
  assign stip_m_enabled = stip && mie_stie && !deleg_sti && m_int_globally_enabled &&
      !trap_taken_prev && !mret_interrupt_inhibit;
  assign ssip_m_enabled = ssip && mie_ssie && !deleg_ssi && m_int_globally_enabled &&
      !trap_taken_prev && !mret_interrupt_inhibit;
  assign seip_s_enabled = seip && mie_seie && deleg_sei && s_int_globally_enabled &&
      !trap_taken_prev && !mret_interrupt_inhibit;
  assign stip_s_enabled = stip && mie_stie && deleg_sti && s_int_globally_enabled &&
      !trap_taken_prev && !mret_interrupt_inhibit;
  assign ssip_s_enabled = ssip && mie_ssie && deleg_ssi && s_int_globally_enabled &&
      !trap_taken_prev && !mret_interrupt_inhibit;

  // Register interrupt detection for timing, adding one cycle of latency.
  logic m_int_pending_comb, s_int_pending_comb;
  logic m_int_pending, s_int_pending;
  // Suppress re-latching on the class's own take to prevent double entry.
  // Feedback passes through the pending register. trap_taken_prev clears
  // the losing class next cycle; delivery relies on level sources that
  // re-latch when eligible again (mip bits, the APLIC line, and Sstc compare).
  logic take_trap_m, take_trap_s;
  assign m_int_pending_comb =
      (meip_enabled || mtip_enabled || msip_enabled ||
       seip_m_enabled || ssip_m_enabled || stip_m_enabled || lcof_m_enabled) && !take_trap_m;
  assign s_int_pending_comb =
      (seip_s_enabled || ssip_s_enabled || stip_s_enabled || lcof_s_enabled) && !take_trap_s;

  // Low bit first in priority order. Save every candidate, since the
  // highest-priority source can disappear while another remains pending.
  logic [6:0] m_sources, m_sources_q;
  logic [3:0] s_sources, s_sources_q;
  assign m_sources = {
    lcofip && mie_lcofie && !deleg_lcof,
    stip && mie_stie && !deleg_sti,
    ssip && mie_ssie && !deleg_ssi,
    seip && mie_seie && !deleg_sei,
    i_interrupts.mtip && mie_mtie,
    i_interrupts.msip && mie_msie,
    i_interrupts.meip && mie_meie
  };
  assign s_sources = {
    lcofip && mie_lcofie && deleg_lcof,
    stip && mie_stie && deleg_sti,
    ssip && mie_ssie && deleg_ssi,
    seip && mie_seie && deleg_sei
  };

  // Keep the pending latch across global-enable drops and the xRET
  // inhibit while any local source still targets its class. It cannot
  // trap or hold commit while masked.
  logic m_int_source_live, s_int_source_live;
  assign m_int_source_live = (|m_sources) && !trap_taken_prev;
  assign s_int_source_live = (|s_sources) && !trap_taken_prev;

  // The pending flops qualify these samples, including across reset.
  always_ff @(posedge i_clk) begin
    m_sources_q <= m_sources;
    s_sources_q <= s_sources;
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      m_int_pending <= 1'b0;
      s_int_pending <= 1'b0;
    end else begin
      if (m_int_pending_comb) m_int_pending <= 1'b1;  // latch when fully eligible
      else if (m_int_pending && m_int_source_live && !take_trap_m)
        m_int_pending <= 1'b1;  // Retain a live source while masked.
      else m_int_pending <= 1'b0;  // Clear when stale or taken.
      if (s_int_pending_comb) s_int_pending <= 1'b1;
      else if (s_int_pending && s_int_source_live && !take_trap_s) s_int_pending <= 1'b1;
      else s_int_pending <= 1'b0;
    end
  end

  // Class D halt sources are live only outside Debug Mode; go is live only
  // inside it. Requesters hold these levels until the requested take, so
  // the latch needs no hold-across-disable term.
  logic take_trap_d;
  logic d_halt_source_live, d_go_source_live, d_source_live_raw, d_source_live;
  assign d_halt_source_live = (i_dbg_haltreq || i_dbg_step_req) && !i_debug_mode;
  assign d_go_source_live = i_dbg_go && i_debug_mode;
  assign d_source_live_raw = (d_halt_source_live || d_go_source_live) && !mret_interrupt_inhibit;
  assign d_source_live = d_source_live_raw && !trap_taken_prev;
  logic d_int_pending_comb, d_int_pending;
  assign d_int_pending_comb = d_source_live && !take_trap_d;
  always_ff @(posedge i_clk) begin
    if (i_rst) d_int_pending <= 1'b0;
    else d_int_pending <= d_int_pending_comb;
  end
  logic d_int_eligible;
  assign d_int_eligible = d_int_pending && d_source_live;
  logic d_take_armed_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) d_take_armed_q <= 1'b0;
    else d_take_armed_q <= d_int_eligible && !o_trap_taken;
  end
  logic d_request, d_take_ready_raw, d_int_take_ready;
  assign d_request = d_int_pending && d_source_live_raw && d_take_armed_q;
  assign d_take_ready_raw = d_request && !i_amo_at_head && !i_device_read_at_head;
  assign d_int_take_ready = d_take_ready_raw && !trap_taken_prev;
  // dcsr.ebreak{m,s,u} for the current privilege: an ebreak here enters
  // Debug Mode instead of trapping.
  logic dcsr_ebreak_here;
  assign dcsr_ebreak_here = (i_priv == riscv_pkg::PrivM) ? i_dcsr_ebreak[2] :
                            (i_priv == riscv_pkg::PrivS) ? i_dcsr_ebreak[1] : i_dcsr_ebreak[0];

  // Register ROB-head exceptions for timing, adding one cycle to trap entry.
  logic            exception_pending;
  logic [XLEN-1:0] exception_cause_q;
`ifdef FROST_RVY
  // Capture the PCC decision with the same enable as the raw exception.
  // Only the final cause and value need the selection. A fetch fault
  // cannot be a replay, breakpoint or misaligned-access assist.
  wire pcc_fault = i_exception_pcc_fault &&
      (i_exception_cause == riscv_pkg::ExcInstrAccessFault ||
       i_exception_cause == riscv_pkg::ExcInstrPageFault);
  logic pcc_fault_q;
  wire [XLEN-1:0] exception_cause = pcc_fault_q ? riscv_pkg::ExcCheriInstrFault : exception_cause_q;
`endif
  logic [XLEN-1:0] exception_tval_q;
  // The pointer-masking transform of the trap value (a pm_mode_t mode and
  // the translation state) applies after the register, so the ROB head's
  // value reaches it through the cause select alone.
  logic [1:0] exception_tval_pm_mode_q;
  logic exception_tval_virt_q;
  logic [XLEN-1:0] exception_pc_q;
  // Register the replay and breakpoint classes with the exception, for
  // timing: the take steering then needs no full-width cause compare.
  logic exception_replay_q;
  logic exception_ebreak_q;
  logic exception_assist_q;
  logic [XLEN-1:0] exception_next_pc_q;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      exception_pending <= 1'b0;
    end else if (o_trap_taken) begin
      exception_pending <= 1'b0;
    end else if (trap_taken_prev) begin
      // Keep clear through the ROB's delayed acknowledgment. Otherwise its
      // still-high trap_pending re-arms the exception and a second entry
      // corrupts MPP and mcause for a U-mode trap.
      exception_pending <= 1'b0;
    end else if (i_exception_valid) begin
      exception_pending <= 1'b1;
      exception_cause_q <= i_exception_cause;
`ifdef FROST_RVY
      pcc_fault_q <= pcc_fault;
`endif
      exception_tval_q <= i_exception_tval;
      exception_tval_pm_mode_q <= i_exception_tval_pm_mode;
      exception_tval_virt_q <= i_exception_tval_virt;
      exception_pc_q <= i_exception_pc;
      exception_replay_q <= (i_exception_cause == riscv_pkg::ExcMemReplay);
      exception_ebreak_q <= (i_exception_cause == riscv_pkg::ExcBreakpoint);
      // An assist is only ever a misaligned load or store, so it never
      // coincides with a replay or an ebreak.
      exception_assist_q  <= i_exception_assist &&
          ((i_exception_cause == riscv_pkg::ExcLoadAddrMisalign) ||
           (i_exception_cause == riscv_pkg::ExcStoreAddrMisalign));
      exception_next_pc_q <= i_exception_next_pc;
    end
  end

  // WFI state machine
  logic wfi_active;
  logic any_int_pending_raw;
  // WFI wakes on any pending interrupt source, even if not enabled (per the
  // spec); the supervisor software-pending bits count like the platform bits.
  assign any_int_pending_raw = i_interrupts.meip || i_interrupts.mtip ||
      i_interrupts.msip || seip || stip || ssip || lcofip;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      wfi_active <= 1'b0;
    end else if (i_wfi_start && !i_pipeline_stall) begin
      wfi_active <= 1'b1;
    end else if (m_int_pending || s_int_pending || any_int_pending_raw) begin
      wfi_active <= 1'b0;
    end
  end

  // Register WFI stall for timing; release is delayed one cycle.
  logic stall_for_wfi_comb;
  assign stall_for_wfi_comb = wfi_active && !(m_int_pending || s_int_pending);

  always_ff @(posedge i_clk) begin
    if (i_rst) o_stall_for_wfi <= 1'b0;
    else o_stall_for_wfi <= stall_for_wfi_comb;
  end

  // Qualify each sampled source with its own pending bit, local enable
  // and delegation at the decision edge. A CSR clear cancels that source,
  // and a new arrival must go through sampling. Keep the class armed as
  // long as any previously sampled source is still eligible.
  logic [6:0] m_candidates;
  logic [3:0] s_candidates;
  assign m_candidates = m_sources_q & m_sources;
  assign s_candidates = s_sources_q & s_sources;

  function automatic logic [6:0] first_source(input logic [6:0] sources);
    first_source = sources & (~sources + 7'd1);
  endfunction

  // Both classes use the same positions for the supervisor and local
  // causes. The selected source is one-hot, so the terms are disjoint.
  function automatic logic [XLEN-1:0] interrupt_cause(input logic [6:0] sel);
    interrupt_cause = ({XLEN{sel[0]}} & riscv_pkg::IntMachineExternal) |
                      ({XLEN{sel[1]}} & riscv_pkg::IntMachineSoftware) |
                      ({XLEN{sel[2]}} & riscv_pkg::IntMachineTimer) |
                      ({XLEN{sel[3]}} & riscv_pkg::IntSupervisorExternal) |
                      ({XLEN{sel[4]}} & riscv_pkg::IntSupervisorSoftware) |
                      ({XLEN{sel[5]}} & riscv_pkg::IntSupervisorTimer) |
                      ({XLEN{sel[6]}} & riscv_pkg::IntLocalCounterOverflow);
  endfunction

  // Register one choice per target. While retrying, intersect the set
  // that supplied that choice with the live levels. Every failed choice
  // then removes at least one source. Alternating higher-priority levels
  // cannot rejoin the set and starve a steady request. If the entire set
  // disappears, only survivors of the latest sample may start a new set.
  logic m_retry, s_retry;
  logic [6:0] m_pick_mask, m_pick_mask_q, m_survivors;
  logic [3:0] s_pick_mask, s_pick_mask_q, s_survivors;
  assign m_survivors = m_pick_mask_q & m_sources;
  assign s_survivors = s_pick_mask_q & s_sources;
  assign m_pick_mask = m_retry ? ((|m_survivors) ? m_survivors : m_candidates) : m_sources;
  assign s_pick_mask = s_retry ? ((|s_survivors) ? s_survivors : s_candidates) : s_sources;

  logic [6:0] m_int_sel, s_int_sel;
  logic [XLEN-1:0] m_int_cause, s_int_cause;
  logic [5:0] m_vectored_offset, s_vectored_offset;
  logic [6:0] m_sel_next, s_sel_next;
  logic [XLEN-1:0] m_cause_next, s_cause_next;
  assign m_sel_next   = first_source(m_pick_mask);
  assign s_sel_next   = first_source({s_pick_mask, 3'b000});
  assign m_cause_next = interrupt_cause(m_sel_next);
  assign s_cause_next = interrupt_cause(s_sel_next);

  // Pending and armed qualify these data flops. Live inputs can cancel
  // a take but cannot change its cause or vector offset.
  always_ff @(posedge i_clk) begin
    m_pick_mask_q <= m_pick_mask;
    s_pick_mask_q <= s_pick_mask;
    m_int_sel <= m_sel_next;
    s_int_sel <= s_sel_next;
    m_int_cause <= m_cause_next;
    s_int_cause <= s_cause_next;
    m_vectored_offset <= {m_cause_next[3:0], 2'b00};
    s_vectored_offset <= {s_cause_next[3:0], 2'b00};
  end

  logic m_latched_source_enabled, s_latched_source_enabled;
  assign m_latched_source_enabled = |m_candidates;
  assign s_latched_source_enabled = |s_candidates;

  // The raw terms include the xRET inhibit but leave the trap re-entry
  // inhibit for the final selection of the CSR and assist strobes.
  logic m_eligible_raw, s_eligible_raw, m_int_eligible, s_int_eligible;
  assign m_eligible_raw = m_int_pending && m_latched_source_enabled &&
      m_int_globally_enabled && !mret_interrupt_inhibit;
  assign s_eligible_raw = s_int_pending && s_latched_source_enabled &&
      s_int_globally_enabled && !mret_interrupt_inhibit;
  assign m_int_eligible = m_eligible_raw && !trap_taken_prev;
  assign s_int_eligible = s_eligible_raw && !trap_taken_prev;

  // Interrupts arm for one cycle before taking. o_trap_drain_wait registers
  // a commit hold; a store committed while arming has already cleared the
  // SQ's registered committed-empty status before a take can fire.
  // Exceptions need no arming: the ROB head already blocks every commit
  // through commit_ready_early, so no store commit can race the take.
  logic m_take_armed_q, s_take_armed_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      m_take_armed_q <= 1'b0;
      s_take_armed_q <= 1'b0;
    end else begin
      m_take_armed_q <= m_int_eligible && !o_trap_taken;
      s_take_armed_q <= s_int_eligible && !o_trap_taken;
    end
  end
  assign o_int_take_armed = d_take_armed_q || m_take_armed_q || s_take_armed_q;

  // Takes require an unstalled pipeline and drained committed stores.
  // WFI stall does not count. AMO and device-read shields defer interrupts.
  // Register M priority with the sample. An asynchronous M arrival on
  // an S take edge participates from the next cycle. CSR writes refresh
  // both the route and this block before either class can enter.
  logic m_preempts_s;
  always_ff @(posedge i_clk) begin
    if (i_rst) m_preempts_s <= 1'b0;
    else m_preempts_s <= |m_sources;
  end

  logic m_pick_live, s_pick_live;
  assign m_pick_live = |(m_int_sel & m_sources);
  assign s_pick_live = |(s_int_sel[6:3] & s_sources);
  logic irq_window;
  assign irq_window = !i_amo_at_head && !i_device_read_at_head && !i_csr_irq_update;
  // Prepare the class gates in parallel with the live source checks.
  // The AMO shield can arrive late from the coherent atomic guard.
  // Check the registered picks independently of that shield.
  (* keep = "true" *) logic m_window_raw, s_window_raw;
  assign m_window_raw = m_int_pending && m_int_globally_enabled &&
      !mret_interrupt_inhibit && m_take_armed_q;
  assign s_window_raw = s_int_pending && s_int_globally_enabled &&
      !mret_interrupt_inhibit && s_take_armed_q;
  logic m_request, s_request;
  assign m_request = m_window_raw && m_pick_live;
  assign s_request = s_window_raw && s_pick_live && !m_preempts_s;
  logic m_take_ready_raw, s_take_ready_raw;
  assign m_take_ready_raw = m_request && irq_window;
  assign s_take_ready_raw = s_request && irq_window;
  logic m_int_take_ready, s_int_take_ready;
  assign m_int_take_ready = m_take_ready_raw && !trap_taken_prev;
  assign s_int_take_ready = s_take_ready_raw && !trap_taken_prev;

  // A ready debug or M take wins outright. Otherwise an armed, eligible
  // M request is waiting for a new pick. S can also be waiting for the
  // sampled M block to clear. Only a withdrawn pick narrows the retry set.
  logic m_due_raw, s_due_raw, irq_wait_raw;
  assign m_due_raw = m_window_raw && m_latched_source_enabled && irq_window;
  assign s_due_raw = s_window_raw && s_latched_source_enabled && irq_window;
  assign m_retry = m_due_raw && !m_pick_live && !trap_taken_prev;
  assign s_retry = s_due_raw && !s_pick_live && !trap_taken_prev;
  assign irq_wait_raw = !d_take_ready_raw && !m_take_ready_raw &&
      (m_due_raw || (s_due_raw && !s_take_ready_raw));
  assign irq_wait = irq_wait_raw && !trap_taken_prev;

  // A ready pick or a due sample blocks lower priorities. Combine their
  // registered masks before checking the live lines so this decision runs
  // alongside the take and retry logic. M priority suppresses an S pick,
  // but a due S sample still holds the boundary while it waits.
  logic m_blocks_raw, s_blocks_raw, no_irq_raw;
  assign m_blocks_raw = irq_window && m_window_raw && |(m_sources & (m_sources_q | m_int_sel));
  assign s_blocks_raw = irq_window && s_window_raw &&
      |(s_sources & (s_sources_q | (s_int_sel[6:3] & {4{!m_preempts_s}})));
  assign no_irq_raw = !d_take_ready_raw && !m_blocks_raw && !s_blocks_raw;

  // Exception delegation: decided from the registered exception cause (the
  // exception waits at the head with commit held, so priv and medeleg are
  // stable across the wait). Exceptions from M never delegate.
  logic exception_to_s;
  // An ebreak with its dcsr.ebreak bit set enters Debug Mode. Exceptions
  // in Debug Mode re-park without CSR writes, except memory replays below.
  // These routes take precedence over delegation.
  logic exception_ebreak_to_d, exception_in_debug;
  assign exception_ebreak_to_d = exception_pending && !i_debug_mode && dcsr_ebreak_here &&
      exception_ebreak_q;
  // Memory-order replay (ExcMemReplay, raised after a DMA write invalidates
  // a line an in-flight load already read): the head restarts at its own PC
  // with no CSR or privilege effect, in any mode including Debug Mode (it is
  // not a park entry).
  logic exception_replay;
  assign exception_replay = exception_pending && exception_replay_q;
  // Misaligned-access assist: like a replay, no CSR or privilege effect in
  // any mode, but the redirect goes past the instruction.
  logic exception_assist;
  assign exception_assist = exception_pending && exception_assist_q;
  assign exception_in_debug = exception_pending && i_debug_mode && !exception_replay &&
      !exception_assist;
  // The medeleg bit of the registered cause. Without RVY every cause that
  // reaches here is below 16 and its low four bits index medeleg. With RVY
  // the index is six bits, so the CHERI causes 32 to 36 select their own
  // bits, and a cause medeleg has no bit for is not delegated.
`ifdef FROST_RVY
  localparam int unsigned MedelegIdxW = $clog2(riscv_pkg::MedelegW);
  assign exception_to_s = (i_priv != riscv_pkg::PrivM) &&
      i_medeleg[exception_cause[MedelegIdxW-1:0]] &&
      (exception_cause[XLEN-1:MedelegIdxW] == '0) &&
      (exception_cause[MedelegIdxW-1:0] < MedelegIdxW'(riscv_pkg::MedelegW)) &&
`else
  assign exception_to_s = (i_priv != riscv_pkg::PrivM) && i_medeleg[exception_cause_q[3:0]] &&
`endif
      !exception_ebreak_to_d && !exception_replay && !exception_assist;

  // All three interrupt classes select the interrupt PC and zero trap
  // value. Combine the requests before the common shields and re-entry
  // inhibit. Only M and S must wait for a CSR update.
  (* keep = "true" *)
  logic interrupt_request;
  logic interrupt_ready;
  assign interrupt_request = d_request || ((m_request || s_request) && !i_csr_irq_update);
  assign interrupt_ready = interrupt_request && !i_amo_at_head && !i_device_read_at_head &&
      !trap_taken_prev;
  logic base_take_gate, take_gate, trap_requested, take_trap;
  assign base_take_gate = !i_pipeline_stall && i_sq_committed_empty;
  assign take_gate = base_take_gate && !irq_wait;
  assign trap_requested = interrupt_ready || exception_pending;
  assign take_trap = trap_requested && take_gate;
  // Clear each class's latch on its own take. trap_taken_prev clears other
  // pending classes next cycle; their level sources re-latch when eligible.
  // Class D takes priority over both interrupt classes.
  // Only an M retry can block a ready S request when neither debug nor
  // M is ready. Resolve the winners without feeding the combined trap
  // decision back through the pending latches' same-cycle take masks.
  logic m_wins_raw, s_wins_raw;
  assign m_wins_raw  = !d_take_ready_raw && m_take_ready_raw;
  assign s_wins_raw  = !d_take_ready_raw && !m_blocks_raw && s_take_ready_raw;
  assign take_trap_d = base_take_gate && d_int_take_ready;
  assign take_trap_m = base_take_gate && !trap_taken_prev && m_wins_raw;
  assign take_trap_s = base_take_gate && !trap_taken_prev && s_wins_raw;

  // Which side's CSRs the entry writes. Interrupt takes steer by the winning
  // class; an exception steers by delegation.
  logic trap_to_s;
  assign trap_to_s = take_trap && !d_int_take_ready && !m_int_take_ready &&
      (s_int_take_ready || (exception_to_s && !exception_in_debug));
  // Debug Mode steering (see the port comments).
  logic exception_take;
  assign exception_take = take_trap && !d_int_take_ready && !m_int_take_ready && !s_int_take_ready;
  assign o_trap_to_d = (take_trap_d && !i_debug_mode) || (exception_take && exception_ebreak_to_d);
  assign o_trap_no_csr = (take_trap_d && i_debug_mode) ||
      (exception_take && (exception_in_debug || exception_replay || exception_assist));
  // csr_file's entry enables, built from the take's terms rather than from
  // take_trap and the steering above, so the late take-ready terms feed them
  // directly. Each side saves on its own interrupt take unless a higher class
  // wins (D over M over S), or on an exception that saves there when no
  // interrupt is taken. Debug Mode entry is a halt outside Debug Mode, or an
  // ebreak routed there when no interrupt is taken.
  logic exception_saves_m, exception_saves_s, exception_enters_d;
  assign exception_saves_m = exception_pending && !exception_to_s && !exception_ebreak_to_d &&
      !exception_in_debug && !exception_replay && !exception_assist;
  assign exception_saves_s = exception_pending && exception_to_s && !exception_in_debug;
  assign exception_enters_d = exception_ebreak_to_d && !exception_replay && !exception_assist;
  // Apply stall and store drain to each exception route in parallel with
  // interrupt selection. During the re-entry inhibit no interrupt can take
  // or wait, so the same exception terms also serve the final select.
  (* keep = "true" *) logic save_m_on_exception, save_s_on_exception;
  (* keep = "true" *) logic enter_d_on_exception, assist_on_exception;
  assign save_m_on_exception  = base_take_gate && exception_saves_m;
  assign save_s_on_exception  = base_take_gate && exception_saves_s;
  assign enter_d_on_exception = base_take_gate && exception_enters_d;
  assign assist_on_exception  = base_take_gate && exception_assist;
  logic trap_save_m_raw, trap_save_s_raw, trap_enter_d_raw, assist_start_raw;
  assign trap_save_m_raw = (base_take_gate && m_wins_raw) || (no_irq_raw && save_m_on_exception);
  assign trap_save_s_raw = (base_take_gate && s_wins_raw) || (no_irq_raw && save_s_on_exception);
  assign trap_enter_d_raw = (base_take_gate && d_take_ready_raw && !i_debug_mode) ||
      (no_irq_raw && enter_d_on_exception);
  assign assist_start_raw = no_irq_raw && assist_on_exception;
  assign o_trap_save_m = trap_taken_prev ? save_m_on_exception : trap_save_m_raw;
  assign o_trap_save_s = trap_taken_prev ? save_s_on_exception : trap_save_s_raw;
  assign o_trap_enter_d = trap_taken_prev ? enter_d_on_exception : trap_enter_d_raw;
  assign o_assist_start = trap_taken_prev ? assist_on_exception : assist_start_raw;
  assign o_dbg_go_taken = take_trap_d && i_debug_mode;
`ifdef FROST_RVY
  // Debug Mode masks both architectural interrupt classes, including
  // their retries. Only a debug request can supersede a park exception.
  // Keep the live interrupt arbitration out of the PCC selection.
  assign o_dbg_park_entry = base_take_gate && exception_in_debug && !d_int_take_ready;
`else
  assign o_dbg_park_entry = exception_take && exception_in_debug;
`endif
  assign o_dbg_park_exception = o_dbg_park_entry && !exception_ebreak_q;
  // dcsr.cause: haltreq beats step (spec priority); an ebreak entry is 1.
  assign o_dbg_cause = d_int_take_ready ? (i_dbg_haltreq ? riscv_pkg::DcsrCauseHaltreq :
                                                          riscv_pkg::DcsrCauseStep) :
                                          riscv_pkg::DcsrCauseEbreak;

  // MRET, SRET, and DRET are mutually exclusive at the ROB head and cannot
  // coincide with a synchronous exception. Interrupt inhibition starts one
  // cycle after the xRET request unless an interrupt retry holds it.
  // No xRET may take in the cycle after a trap: the full flush removes it,
  // but the commit hold does not cover this cycle, so the ROB may still
  // raise a start. Taking it would return before the handler runs.
  // The ROB start arrives through commit backpressure. Prepare permission
  // independently so each start gates just the final return select. A due
  // interrupt either wins or holds for a retry, so both block a return
  // without waiting for priority resolution.
  (* keep = "true" *) logic xret_allowed;
  assign xret_allowed = base_take_gate && !trap_taken_prev && !exception_pending && no_irq_raw;
  logic take_mret, take_sret, take_dret;
  assign take_mret = i_mret_start && xret_allowed;
  assign take_sret = i_sret_start && xret_allowed;
  assign take_dret = i_dret_start && xret_allowed;

  // Compute the resume-PC write enable before take arbitration, for timing.
  assign o_trap_or_xret_taken = take_gate &&
      (trap_requested ||
       (!trap_taken_prev && (i_mret_start || i_sret_start || i_dret_start)));

  // Hold commit while a trap or xRET waits for stores to drain, so the
  // committed set shrinks and the wait is bounded. Also hold during arming
  // and a CSR refresh or retry, keeping the registered commit hold through
  // the first subsequent take even when the committed set is already empty.
  // A disjoint replacement has no survivor. Keep the hold as it samples.
  // Include raw interrupt samples: the ROB can release WFI a cycle before
  // registered eligibility rises. Otherwise the following instruction could
  // retire in that gap and advance the interrupt resume PC.
  // The xRET starts depend on commit backpressure. Resolve the trap hold
  // independently so a late return only adds its store-drain requirement.
  (* keep = "true" *) logic trap_wait;
  assign trap_wait = irq_wait ||
      ((d_int_eligible || m_int_eligible || s_int_eligible || exception_pending) &&
       !i_sq_committed_empty) ||
      ((d_int_pending_comb || d_int_eligible) && !d_take_armed_q) ||
      ((m_int_pending_comb || m_int_eligible) &&
       (!m_take_armed_q || !m_latched_source_enabled || i_csr_irq_update)) ||
      ((s_int_pending_comb || s_int_eligible) &&
       (!s_take_armed_q || !s_latched_source_enabled || i_csr_irq_update));
  assign o_trap_drain_wait = trap_wait ||
      ((i_mret_start || i_sret_start || i_dret_start) && !i_sq_committed_empty);

  assign o_trap_taken = take_trap;
  assign o_trap_to_s = trap_to_s;
  assign o_mret_taken = take_mret;
  assign o_sret_taken = take_sret;
  assign o_dret_taken = take_dret;

  // Trap target: xtvec for trap entry, xepc for xRET.
  // xtvec MODE (bits [1:0]): 0 = Direct (all traps go to BASE)
  //                          1 = Vectored (interrupts go to BASE + 4*cause)
  // Compute the upper increment in parallel with the low word sum.
  function automatic logic [XLEN-1:0] vector_target(input logic [XLEN-1:0] tvec,
                                                    input logic [5:0] offset);
    logic [4:0] low;
    low = {1'b0, tvec[5:2]} + {1'b0, offset[5:2]};
    vector_target = {low[4] ? tvec[XLEN-1:6] + 1'b1 : tvec[XLEN-1:6], low[3:0], 2'b00};
  endfunction
  logic [XLEN-1:0] trap_target_selected;
  logic interrupt_wins;
  assign interrupt_wins = m_int_take_ready || s_int_take_ready;
  // Decode the entry target separately from xRET selection, for timing.
  // The resume-PC register consumes it only on a trap take, and the redirect
  // register only on a trap or xRET take, so both selections leave out the
  // take gates (stall, store drain and retry), which every take shares:
  // the S side is chosen as trap_to_s chooses it, without take_trap.
  logic target_to_s;
  assign target_to_s = !d_int_take_ready && !m_int_take_ready &&
      (s_int_take_ready || (exception_to_s && !exception_in_debug));
  always_comb begin
    if (d_int_take_ready) begin
      // Debug Mode: a halt entry parks the hart; go redirects where the
      // debug module asked.
      o_trap_entry_target = i_debug_mode ? i_dbg_go_target : XLEN'(riscv_pkg::DebugParkAddr);
    end else if (!interrupt_wins && exception_replay) begin
      // Only when the replay is the trap being taken: an interrupt that
      // wins arbitration over a pending replay enters its vector (the
      // load re-executes after the handler, its PC is the epc).
      o_trap_entry_target = exception_pc_q;
    end else if (!interrupt_wins && exception_assist) begin
      // The engine performs the instruction; fetch resumes past it.
      o_trap_entry_target = exception_next_pc_q;
    end else if ((exception_ebreak_to_d || exception_in_debug) && !interrupt_wins) begin
      // Likewise only when the exception is taken: an interrupt that wins
      // over a debug-routed ebreak enters its vector, and the ebreak
      // re-executes after the handler.
      o_trap_entry_target = XLEN'(riscv_pkg::DebugParkAddr);
    end else if (target_to_s) begin
      if (i_stvec[1:0] == 2'b01 && interrupt_wins) begin
        o_trap_entry_target = vector_target(i_stvec, s_vectored_offset);
      end else begin
        o_trap_entry_target = {i_stvec[XLEN-1:2], 2'b00};
      end
    end else begin
      if (i_mtvec[1:0] == 2'b01 && interrupt_wins) begin
        o_trap_entry_target = vector_target(i_mtvec, m_vectored_offset);
      end else begin
        o_trap_entry_target = {i_mtvec[XLEN-1:2], 2'b00};
      end
    end
  end

  // An xRET takes exactly when its start is present, no trap is requested,
  // and no trap was taken in the previous cycle, under the shared take gates.
  logic xret_target_wins;
  assign xret_target_wins = !trap_requested && !trap_taken_prev;
  always_comb begin
    if (i_mret_start && xret_target_wins) trap_target_selected = i_mepc;
    else if (i_sret_start && xret_target_wins) trap_target_selected = i_sepc;
    else if (i_dret_start && xret_target_wins) trap_target_selected = i_dpc;
    else trap_target_selected = o_trap_entry_target;

    // Retain high address bits so fetch faults on invalid targets.
    o_trap_target = trap_target_selected;
  end

  // Prepare the masked exception value independently of the interrupt
  // select. Only the cause needs priority among Debug Mode, M and S.
  (* keep = "true" *) logic [XLEN-1:0] exception_value;
  assign exception_value = riscv_pkg::pm_tval(
      exception_tval_q, exception_tval_pm_mode_q, exception_tval_virt_q
  );
  always_comb begin
    if (interrupt_ready) begin
      // Use the architectural resume PC. The live ROB head can be stale
      // while the interrupt waits for the registered commit path.
      o_trap_value = '0;
      o_trap_pc = i_interrupt_pc;
    end else begin
`ifdef FROST_RVY
      o_trap_value = pcc_fault_q ? '0 : exception_value;
`else
      o_trap_value = exception_value;
`endif
      o_trap_pc = exception_pc_q;
    end
    if (d_int_take_ready) o_trap_cause = '0;  // o_dbg_cause carries dcsr.cause.
    else if (m_int_take_ready) o_trap_cause = m_int_cause;
    else if (s_int_take_ready) o_trap_cause = s_int_cause;
`ifdef FROST_RVY
    else o_trap_cause = exception_cause;
`else
    else o_trap_cause = exception_cause_q;
`endif
  end

  // ===========================================================================
  // Formal Verification Properties
  // ===========================================================================
`ifndef SYNTHESIS
`ifdef FORMAL
  wire check_reset_seen_q = 1'b1;
`else
  // Registered resets can start deasserted with arbitrary state in simulation.
  logic check_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) check_reset_seen_q <= 1'b1;
`endif
  always @(posedge i_clk) begin
    if (check_reset_seen_q && !i_rst && i_amo_at_head && o_trap_taken)
      p_atomic_shield_selects_exception : assert (exception_take);
  end
`endif
`ifdef FORMAL
  // csr_file's entry enables equal the take and steering outputs in every
  // state, so the prove task checks them from arbitrary register values.
  always_comb begin
    p_trap_save_m_matches_steering :
    assert (o_trap_save_m == (o_trap_taken && !o_trap_no_csr && !o_trap_to_d && !o_trap_to_s));
    p_trap_save_s_matches_steering :
    assert (o_trap_save_s == (o_trap_taken && !o_trap_no_csr && !o_trap_to_d && o_trap_to_s));
    p_trap_enter_d_matches_steering :
    assert (o_trap_enter_d == (o_trap_taken && !o_trap_no_csr && o_trap_to_d));
    p_csr_refresh_excludes_architectural_interrupt :
    assert (!(i_csr_irq_update && (take_trap_m || take_trap_s)));
    // The strobes with trap_taken_prev at the last level equal their plain
    // forms, built from the take-ready terms that carry it.
    p_trap_save_m_plain :
    assert (o_trap_save_m == (take_gate && !d_int_take_ready &&
                              (m_int_take_ready || (!s_int_take_ready && exception_saves_m))));
    p_trap_save_s_plain :
    assert (o_trap_save_s == (take_gate && !d_int_take_ready && !m_int_take_ready &&
                              (s_int_take_ready || exception_saves_s)));
    p_trap_enter_d_plain :
    assert (o_trap_enter_d == (take_gate && ((d_int_take_ready && !i_debug_mode) ||
                                             (!d_int_take_ready && !m_int_take_ready &&
                                              !s_int_take_ready && exception_enters_d))));
    p_assist_start_plain : assert (o_assist_start == (exception_take && exception_assist));
`ifdef FROST_RVY
    p_debug_park_plain : assert (o_dbg_park_entry == (exception_take && exception_in_debug));
`endif
  end

  // The exception's trap value applies the pointer-masking transform after
  // its registers. Once an exception has been latched, the transformed
  // registers equal a reference register that latches the transformed input
  // on the same edges, and o_trap_value equals its form with the reference.
  // After reset no exception can be taken before the first latch, and the
  // unreset value registers hold no defined value in either form.
  logic [XLEN-1:0] f_tval_reference_q;
`ifdef FROST_RVY
  logic [XLEN-1:0] f_cause_reference_q;
`endif
  logic f_tval_latched_q;
  initial f_tval_latched_q = 1'b0;
  always @(posedge i_clk) begin
    if (!i_rst && !o_trap_taken && !trap_taken_prev && i_exception_valid) begin
`ifdef FROST_RVY
      f_cause_reference_q <= pcc_fault ? riscv_pkg::ExcCheriInstrFault : i_exception_cause;
      f_tval_reference_q <= pcc_fault ? '0 : riscv_pkg::pm_tval(
`else
      f_tval_reference_q <= riscv_pkg::pm_tval(
`endif
          i_exception_tval, i_exception_tval_pm_mode, i_exception_tval_virt
      );
      f_tval_latched_q <= 1'b1;
    end
  end
  always_comb begin
    if (f_tval_latched_q) begin
      p_trap_value_registers_match_reference :
`ifdef FROST_RVY
      assert (exception_cause == f_cause_reference_q &&
              (pcc_fault_q ? '0 : exception_value) == f_tval_reference_q);
`else
      assert (riscv_pkg::pm_tval(
          exception_tval_q, exception_tval_pm_mode_q, exception_tval_virt_q
      ) == f_tval_reference_q);
`endif
      p_trap_value_matches_reference :
      assert (o_trap_value == ((d_int_take_ready || m_int_take_ready || s_int_take_ready) ?
                               '0 : f_tval_reference_q));
    end
  end

`ifndef TRAP_ENTRY_ENABLE_LOCAL_PROOF
  initial assume (i_rst);

  reg f_past_valid;
  initial f_past_valid = 1'b0;
  always @(posedge i_clk) f_past_valid <= 1'b1;

  // Structural constraints: these requests come from the single instruction
  // at the ROB head, so they never coincide.
  always_comb begin
    assume (!(i_mret_start && i_exception_valid));
    assume (!(i_sret_start && i_exception_valid));
    assume (!(i_mret_start && i_sret_start));
    assume (!(i_wfi_start && i_mret_start));
    assume (!(i_wfi_start && i_sret_start));
    assume (!(i_wfi_start && i_exception_valid));
    // DRET is one of the mutually exclusive head instructions and only
    // reaches the trap unit from Debug Mode (the ROB's allocation-time
    // legality check makes it illegal elsewhere); the debug module never
    // asserts go outside Debug Mode (masked here anyway).
    assume (!(i_dret_start && (i_mret_start || i_sret_start || i_exception_valid || i_wfi_start)));
    assume (!(i_dret_start && !i_debug_mode));
    // The privilege register never holds the reserved encoding.
    assume (i_priv != 2'b10);
    // Allow pending interrupts with xRET: an armed interrupt may preempt
    // the first start cycle, and xRET re-executes after the handler.
    // The registered inhibit protects the remaining return window.
  end

  // Check priority and vector offsets on the full registered sample as
  // well as the choice made from the possibly narrower retry set.
  function automatic logic [6:0] f_cause_selection(input logic [XLEN-1:0] cause);
    f_cause_selection = {
      cause == riscv_pkg::IntLocalCounterOverflow,
      cause == riscv_pkg::IntSupervisorTimer,
      cause == riscv_pkg::IntSupervisorSoftware,
      cause == riscv_pkg::IntSupervisorExternal,
      cause == riscv_pkg::IntMachineTimer,
      cause == riscv_pkg::IntMachineSoftware,
      cause == riscv_pkg::IntMachineExternal
    };
  endfunction
  wire [XLEN-1:0] f_m_sample_cause = interrupt_cause(first_source(m_sources_q));
  wire [XLEN-1:0] f_s_sample_cause = interrupt_cause(first_source({s_sources_q, 3'b000}));
  wire [5:0] f_m_sample_offset = {f_m_sample_cause[3:0], 2'b00};
  wire [5:0] f_s_sample_offset = {f_s_sample_cause[3:0], 2'b00};

  always @(posedge i_clk) begin
    if (!i_rst) begin
      // Trap/xRET mutex: cannot fire simultaneously.
      p_trap_mret_mutex : assert (!(o_trap_taken && o_mret_taken));
      p_combined_take_matches_individual_takes :
      assert (o_trap_or_xret_taken ==
              (o_trap_taken || o_mret_taken || o_sret_taken || o_dret_taken));
      p_entry_target_matches_redirect :
      assert (!o_trap_taken || o_trap_entry_target == o_trap_target);
      // An M or S interrupt take enters its own vector, even over a pending
      // exception that would have entered Debug Mode.
      if (o_trap_taken && !d_int_take_ready && m_int_take_ready) begin
        p_m_int_enters_mtvec :
        assert (o_trap_entry_target == {i_mtvec[XLEN-1:2], 2'b00} +
                (i_mtvec[1:0] == 2'b01 ? {{(XLEN - 6) {1'b0}}, m_int_cause[3:0], 2'b00} : '0));
      end
      if (o_trap_taken && !d_int_take_ready && !m_int_take_ready && s_int_take_ready) begin
        p_s_int_enters_stvec :
        assert (o_trap_entry_target == {i_stvec[XLEN-1:2], 2'b00} +
                (i_stvec[1:0] == 2'b01 ? {{(XLEN - 6) {1'b0}}, s_int_cause[3:0], 2'b00} : '0));
      end
      p_trap_dret_mutex : assert (!(o_trap_taken && o_dret_taken));
      p_dret_mret_mutex : assert (!(o_dret_taken && (o_mret_taken || o_sret_taken)));
      p_trap_sret_mutex : assert (!(o_trap_taken && o_sret_taken));
      p_mret_sret_mutex : assert (!(o_mret_taken && o_sret_taken));

      // Trap needs source: trap_taken requires an interrupt or exception.
      p_trap_needs_source :
      assert (!o_trap_taken || (d_int_take_ready || m_int_take_ready || s_int_take_ready ||
                                exception_pending));
      // Debug Mode steering invariants.
      p_no_int_in_debug :
      assert (!(o_trap_taken && (m_int_take_ready || s_int_take_ready) && i_debug_mode));
      p_no_int_while_stepping :
      assert (!(o_trap_taken && (m_int_take_ready || s_int_take_ready) && i_dbg_step_armed));
      p_d_over_m : assert (!(o_trap_taken && d_int_take_ready && (o_trap_to_s || trap_to_s)));
      p_d_take_is_d :
      assert (!(o_trap_taken && d_int_take_ready) || (o_trap_to_d || o_trap_no_csr));
      p_to_d_no_csr_mutex : assert (!(o_trap_to_d && o_trap_no_csr));
      p_to_d_needs_take : assert (!(o_trap_to_d || o_trap_no_csr) || o_trap_taken);
      p_halt_only_outside_debug : assert (!o_trap_to_d || !i_debug_mode);
      p_go_only_in_debug : assert (!o_dbg_go_taken || i_debug_mode);
      p_go_target : assert (!o_dbg_go_taken || (o_trap_target == i_dbg_go_target));
      p_halt_target :
      assert (!(o_trap_to_d && d_int_take_ready) ||
              (o_trap_target == XLEN'(riscv_pkg::DebugParkAddr)));
      p_debug_exception_no_csr :
      assert (!(o_trap_taken && exception_in_debug && !d_int_take_ready) ||
              (o_trap_no_csr && (o_trap_target == XLEN'(riscv_pkg::DebugParkAddr))));
      p_ebreak_routes_to_d :
      assert (!(o_trap_taken && exception_ebreak_to_d && !d_int_take_ready &&
                !m_int_take_ready && !s_int_take_ready) ||
              (o_trap_to_d && !o_trap_to_s && (o_trap_target == XLEN'(riscv_pkg::DebugParkAddr))));
      p_park_entry_is_exception :
      assert (!o_dbg_park_entry || (o_trap_taken && exception_in_debug));
      p_dret_target : assert (!o_dret_taken || (o_trap_target == i_dpc));
      p_dret_not_stalled : assert (!o_dret_taken || !i_pipeline_stall);
      p_dret_waits_drain : assert (!o_dret_taken || i_sq_committed_empty);
      p_d_shield_blocks_halt :
      assert (!(o_trap_taken && (i_device_read_at_head || i_amo_at_head)) || !d_int_take_ready);

      // Traps fire only when the pipeline is not stalled.
      p_trap_not_stalled : assert (!o_trap_taken || !i_pipeline_stall);

      // xRET not during stall.
      p_mret_not_stalled : assert (!o_mret_taken || !i_pipeline_stall);
      p_sret_not_stalled : assert (!o_sret_taken || !i_pipeline_stall);

      // Neither traps nor xRETs may fire while committed stores drain.
      p_trap_waits_drain : assert (!o_trap_taken || i_sq_committed_empty);

      // Shields defer interrupts but allow exceptions, so a faulting head
      // instruction cannot deadlock the trap.
      p_device_shield_blocks_interrupt :
      assert (!(o_trap_taken && i_device_read_at_head) || exception_pending);
      p_amo_shield_blocks_interrupt :
      assert (!(o_trap_taken && i_amo_at_head) || exception_pending);
      p_mret_waits_drain : assert (!o_mret_taken || i_sq_committed_empty);
      p_sret_waits_drain : assert (!o_sret_taken || i_sq_committed_empty);

      // No xRET in a trap's flush cycle: the flush removes it from the ROB.
      p_no_xret_in_trap_flush_cycle :
      assert (!(trap_taken_prev && (o_mret_taken || o_sret_taken || o_dret_taken)));

      // xRET targets are exactly xepc (full-width, unmasked).
      p_mret_target : assert (!o_mret_taken || (o_trap_target == i_mepc));
      p_sret_target : assert (!o_sret_taken || (o_trap_target == i_sepc));

      // A pending interrupt must not preempt an xRET that has been in flight
      // for a full cycle (the registered inhibit window). The first start
      // cycle is exempt: an already-armed interrupt may win there. The xRET
      // yields and re-executes after the handler.
      if (mret_start_q && i_mret_start && !exception_pending) begin
        p_mret_defers_interrupt : assert (!o_trap_taken);
      end
      if (sret_start_q && i_sret_start && !exception_pending) begin
        p_sret_defers_interrupt : assert (!o_trap_taken);
      end
      if (dret_start_q && i_dret_start && !exception_pending) begin
        p_dret_defers_interrupt : assert (!o_trap_taken);
      end

      // When both interrupt classes are ready, M takes priority over S.
      p_m_over_s : assert (!(o_trap_taken && o_trap_to_s && m_int_take_ready));

      // Target-side steering invariants: an S-target interrupt take always
      // steers to S, and an S-target interrupt is never taken while in M.
      p_s_take_steers_s :
      assert (!(o_trap_taken && !d_int_take_ready && !m_int_take_ready && s_int_take_ready) ||
              o_trap_to_s);
      p_s_never_in_m : assert (!(o_trap_taken && o_trap_to_s && (i_priv == riscv_pkg::PrivM)));
      // Exceptions delegate according to medeleg and priv. Debug exceptions
      // re-park; memory replays retain privilege.
      if (o_trap_taken && !d_int_take_ready && !m_int_take_ready && !s_int_take_ready) begin
        p_exception_delegation_exact :
        assert (o_trap_to_s == (exception_to_s && !exception_in_debug));
      end

      // stall_for_wfi_comb asserts only while WFI is active.
      p_wfi_stall_needs_active : assert (!stall_for_wfi_comb || wfi_active);
    end

    if (f_past_valid && !i_rst && $past(!i_rst)) begin
      // Verify the sampled choice and offset even on cycles without a take.
      p_m_registered_pick :
      assert (m_int_sel == first_source(
          m_pick_mask_q
      ) && m_vectored_offset == {m_int_cause[3:0], 2'b00});
      p_s_registered_pick :
      assert (s_int_sel == first_source(
          {s_pick_mask_q, 3'b000}
      ) && s_vectored_offset == {s_int_cause[3:0], 2'b00});

      // A retry retains every survivor and excludes the fallen winner.
      // Each such failure strictly shrinks the set until a steady source
      // wins. Only an empty set allows a restart on newer sampled levels.
      if ($past(m_retry && !o_trap_taken)) begin
        p_m_retry_set :
        assert (m_take_armed_q && (|m_pick_mask_q) && m_pick_mask_q == $past(
            (|m_survivors) ? m_survivors : m_candidates
        ));
        p_m_retry_drops_winner : assert (!(|(m_pick_mask_q & $past(m_int_sel))));
      end
      if (!$past(m_retry)) begin
        p_m_fresh_set : assert (m_pick_mask_q == m_sources_q && m_int_cause == f_m_sample_cause);
      end
      if ($past(s_retry && !o_trap_taken)) begin
        p_s_retry_set :
        assert (s_take_armed_q && (|s_pick_mask_q) && s_pick_mask_q == $past(
            (|s_survivors) ? s_survivors : s_candidates
        ));
        p_s_retry_drops_winner : assert (!(|(s_pick_mask_q & $past(s_int_sel[6:3]))));
      end
      if (!$past(s_retry)) begin
        p_s_fresh_set : assert (s_pick_mask_q == s_sources_q && s_int_cause == f_s_sample_cause);
      end
      p_m_pick_sampled : assert ((m_pick_mask_q & ~m_sources_q) == '0);
      p_s_pick_sampled : assert ((s_pick_mask_q & ~s_sources_q) == '0);
      p_registered_m_priority : assert (m_preempts_s == $past(|m_sources));
      p_retry_boundary :
      assert (!irq_wait || (o_trap_drain_wait && !o_trap_or_xret_taken &&
                            !o_trap_save_m && !o_trap_save_s &&
                            !o_trap_enter_d && !o_assist_start));
      if (irq_window && !d_int_take_ready && !m_int_take_ready) begin
        p_m_withdrawal_holds : assert (!(m_take_armed_q && m_int_eligible) || irq_wait);
        p_s_withdrawal_holds :
        assert (!(s_take_armed_q && s_int_eligible && !s_int_take_ready) || irq_wait);
      end
      // A return held for reselection has not started its inhibit window.
      if ($past(irq_wait)) begin
        p_retry_preserves_boundary : assert (!mret_interrupt_inhibit && !trap_taken_prev);
      end
      // M-class priority: MEI > MSI > MTI > (undelegated) SEI > SSI > STI > LCOFI.
      if ($past(meip_enabled)) begin
        p_meip_priority : assert (f_m_sample_cause == riscv_pkg::IntMachineExternal);
      end
      if ($past(!meip_enabled && msip_enabled)) begin
        p_msip_priority : assert (f_m_sample_cause == riscv_pkg::IntMachineSoftware);
      end
      if ($past(!meip_enabled && !msip_enabled && mtip_enabled)) begin
        p_mtip_priority : assert (f_m_sample_cause == riscv_pkg::IntMachineTimer);
      end
      if ($past(!meip_enabled && !msip_enabled && !mtip_enabled && seip_m_enabled)) begin
        p_seip_m_priority : assert (f_m_sample_cause == riscv_pkg::IntSupervisorExternal);
      end
      // S-class priority: SEI > SSI > STI > LCOFI.
      if ($past(seip_s_enabled)) begin
        p_seip_s_priority : assert (f_s_sample_cause == riscv_pkg::IntSupervisorExternal);
      end
      if ($past(!seip_s_enabled && ssip_s_enabled)) begin
        p_ssip_s_priority : assert (f_s_sample_cause == riscv_pkg::IntSupervisorSoftware);
      end
      if ($past(!seip_s_enabled && !ssip_s_enabled && stip_s_enabled)) begin
        p_stip_s_priority : assert (f_s_sample_cause == riscv_pkg::IntSupervisorTimer);
      end
      // The registered breakpoint class matches the held exception cause.
      if (exception_pending) begin
        p_ebreak_class_matches_cause :
`ifdef FROST_RVY
        assert (exception_ebreak_q == (exception_cause == riscv_pkg::ExcBreakpoint));
`else
        assert (exception_ebreak_q == (exception_cause_q == riscv_pkg::ExcBreakpoint));
`endif
      end
      // The selection must name the first source of the registered set. Use an explicit
      // priority chain independent of first_source and the cause decoder.
      p_m_survivor_priority :
      assert (m_int_cause == (m_pick_mask_q[0] ? riscv_pkg::IntMachineExternal :
                              m_pick_mask_q[1] ? riscv_pkg::IntMachineSoftware :
                              m_pick_mask_q[2] ? riscv_pkg::IntMachineTimer :
                              m_pick_mask_q[3] ? riscv_pkg::IntSupervisorExternal :
                              m_pick_mask_q[4] ? riscv_pkg::IntSupervisorSoftware :
                              m_pick_mask_q[5] ? riscv_pkg::IntSupervisorTimer :
                              m_pick_mask_q[6] ? riscv_pkg::IntLocalCounterOverflow : '0));
      p_s_survivor_priority :
      assert (s_int_cause == (s_pick_mask_q[0] ? riscv_pkg::IntSupervisorExternal :
                              s_pick_mask_q[1] ? riscv_pkg::IntSupervisorSoftware :
                              s_pick_mask_q[2] ? riscv_pkg::IntSupervisorTimer :
                              s_pick_mask_q[3] ? riscv_pkg::IntLocalCounterOverflow : '0));
      // An M source sampled last cycle blocks S. An asynchronous M arrival
      // on this edge cannot displace an already selected S interrupt.
      p_sampled_m_blocks_s : assert (!(take_trap_s && $past(|m_sources)));
      if (mtip_enabled && $past(mtip_enabled)) begin
        p_steady_timer_eligible : assert (m_int_eligible);
        if (m_take_armed_q && !i_pipeline_stall && i_sq_committed_empty &&
            !d_int_take_ready && !i_csr_irq_update &&
            !i_amo_at_head && !i_device_read_at_head) begin
          p_steady_timer_progress : assert (take_trap_m || (irq_wait && m_retry && !m_pick_live));
          // After the higher-priority choices have fallen, the steady
          // timer itself must enter at the next open boundary.
          if (m_pick_mask_q[2] && !(|m_pick_mask_q[1:0])) begin
            p_timer_retry_takes :
            assert (take_trap_m && o_trap_cause == riscv_pkg::IntMachineTimer);
          end
        end
      end
      // Check the one-hot selections and their corresponding causes.
      p_m_cause_sel_consistent :
      assert (((m_int_sel & (m_int_sel - 7'd1)) == '0) && m_int_sel == f_cause_selection(
          m_int_cause
      ));
      p_s_cause_sel_consistent :
      assert (((s_int_sel & (s_int_sel - 7'd1)) == '0) && s_int_sel == f_cause_selection(
          s_int_cause
      ));
      // LCOFI has the lowest priority in each class.
      if ($past(
              lcof_m_enabled && !meip_enabled && !msip_enabled && !mtip_enabled &&
                !seip_m_enabled && !ssip_m_enabled && !stip_m_enabled
          )) begin
        p_lcof_m_priority : assert (f_m_sample_cause == riscv_pkg::IntLocalCounterOverflow);
        p_vectored_lcof_m : assert (f_m_sample_offset == 6'd52);
      end
      if ($past(lcof_s_enabled && !seip_s_enabled && !ssip_s_enabled && !stip_s_enabled)) begin
        p_lcof_s_priority : assert (f_s_sample_cause == riscv_pkg::IntLocalCounterOverflow);
        p_vectored_lcof_s : assert (f_s_sample_offset == 6'd52);
      end
      // Independently name each cause's current input, enable and route.
      // Another live source cannot justify a withdrawn registered cause.
      if (take_trap_m) begin
        p_m_take_source_current :
        assert (((m_int_cause == riscv_pkg::IntMachineExternal) &&
                  i_interrupts.meip && mie_meie) ||
                ((m_int_cause == riscv_pkg::IntMachineSoftware) &&
                  i_interrupts.msip && mie_msie) ||
                ((m_int_cause == riscv_pkg::IntMachineTimer) &&
                  i_interrupts.mtip && mie_mtie) ||
                ((m_int_cause == riscv_pkg::IntSupervisorExternal) &&
                  seip && mie_seie && !deleg_sei) ||
                ((m_int_cause == riscv_pkg::IntSupervisorSoftware) &&
                  ssip && mie_ssie && !deleg_ssi) ||
                ((m_int_cause == riscv_pkg::IntSupervisorTimer) &&
                  stip && mie_stie && !deleg_sti) ||
                ((m_int_cause == riscv_pkg::IntLocalCounterOverflow) &&
                  lcofip && mie_lcofie && !deleg_lcof));
      end
      if (take_trap_s) begin
        p_s_take_source_current :
        assert (((s_int_cause == riscv_pkg::IntSupervisorExternal) &&
                  seip && mie_seie && deleg_sei) ||
                ((s_int_cause == riscv_pkg::IntSupervisorSoftware) &&
                  ssip && mie_ssie && deleg_ssi) ||
                ((s_int_cause == riscv_pkg::IntSupervisorTimer) &&
                  stip && mie_stie && deleg_sti) ||
                ((s_int_cause == riscv_pkg::IntLocalCounterOverflow) &&
                  lcofip && mie_lcofie && deleg_lcof));
      end
      // LCOFI explicitly rechecks the writable pending bit after a clear.
      if (take_trap_m && (m_int_cause == riscv_pkg::IntLocalCounterOverflow)) begin
        p_lcof_m_take_qualified : assert (lcofip && mie_lcofie && !deleg_lcof);
      end
      if (take_trap_s && (s_int_cause == riscv_pkg::IntLocalCounterOverflow)) begin
        p_lcof_s_take_qualified : assert (lcofip && mie_lcofie && deleg_lcof);
      end

      // Vectored offset correctness (spot checks per class).
      if ($past(meip_enabled)) begin
        p_vectored_meip : assert (f_m_sample_offset == 6'd44);
      end
      if ($past(!meip_enabled && msip_enabled)) begin
        p_vectored_msip : assert (f_m_sample_offset == 6'd12);
      end
      if ($past(!meip_enabled && !msip_enabled && mtip_enabled)) begin
        p_vectored_mtip : assert (f_m_sample_offset == 6'd28);
      end
      if ($past(seip_s_enabled)) begin
        p_vectored_seip : assert (f_s_sample_offset == 6'd36);
      end
      if ($past(!seip_s_enabled && ssip_s_enabled)) begin
        p_vectored_ssip : assert (f_s_sample_offset == 6'd4);
      end
      if ($past(!seip_s_enabled && !ssip_s_enabled && stip_s_enabled)) begin
        p_vectored_stip : assert (f_s_sample_offset == 6'd20);
      end

      // Re-entry prevention: after trap_taken, interrupt enables are blocked
      // for one cycle via trap_taken_prev.
      if (trap_taken_prev) begin
        p_reentry_prevention :
        assert (!meip_enabled && !mtip_enabled && !msip_enabled &&
                !seip_m_enabled && !ssip_m_enabled && !stip_m_enabled &&
                !seip_s_enabled && !ssip_s_enabled && !stip_s_enabled &&
                !lcof_m_enabled && !lcof_s_enabled);
      end

      // A retargeted source (mideleg flipped while latched) can never be
      // taken with the old class: the latched-source-enabled recheck carries
      // the live mideleg term.
      if ($past(deleg_sei && deleg_sti && deleg_ssi) && deleg_sei && deleg_sti && deleg_ssi) begin
        p_m_latch_no_delegated_take :
        assert (!(take_trap_m && (m_int_cause == riscv_pkg::IntSupervisorExternal ||
                                  m_int_cause == riscv_pkg::IntSupervisorSoftware ||
                                  m_int_cause == riscv_pkg::IntSupervisorTimer)));
      end
    end

    // Reset clears the take markers, WFI state, and pending latches.
    if (f_past_valid && $past(i_rst)) begin
      p_reset_trap_prev : assert (!trap_taken_prev && !sret_taken_prev);
      p_reset_wfi : assert (!wfi_active);
      p_reset_int_pending : assert (!m_int_pending && !s_int_pending && !d_int_pending);
    end
  end

  // Cover properties
  always @(posedge i_clk) begin
    if (!i_rst) begin
      cover_trap_taken : cover (o_trap_taken);
      cover_trap_taken_to_s : cover (o_trap_taken && o_trap_to_s);
      cover_mret_taken : cover (o_mret_taken);
      cover_sret_taken : cover (o_sret_taken);
      cover_dret_taken : cover (o_dret_taken);
      cover_xret_start_in_trap_flush_cycle :
      cover (trap_taken_prev && (i_mret_start || i_sret_start || i_dret_start));
      cover_debug_halt : cover (o_trap_to_d && d_int_take_ready && i_dbg_haltreq);
      cover_debug_step_halt : cover (o_trap_to_d && d_int_take_ready && !i_dbg_haltreq);
      cover_debug_ebreak_entry : cover (o_trap_to_d && !d_int_take_ready);
      cover_debug_go : cover (o_dbg_go_taken);
      cover_debug_park_exception : cover (o_dbg_park_exception);
      cover_debug_park_ebreak : cover (o_dbg_park_entry && !o_dbg_park_exception);
      cover_debug_halt_after_shield :
      cover (f_past_valid && take_trap_d && $past(
          d_int_eligible && d_take_armed_q && i_device_read_at_head
      ));
      cover_wfi_stall : cover (stall_for_wfi_comb);
      cover_wfi_wakeup : cover (f_past_valid && !wfi_active && $past(wfi_active));
      cover_withdrawn_mei_mti_over_s :
      cover (f_past_valid && take_trap_m && s_take_armed_q && s_int_eligible && $past(
          irq_wait && m_int_sel[0] && !i_interrupts.meip && m_survivors[2]
      ) && o_trap_cause == riscv_pkg::IntMachineTimer);
      cover_two_withdrawals :
      cover (f_past_valid && take_trap_m && $past(
          m_retry
      ) && $past(
          m_retry, 2
      ) && o_trap_cause == riscv_pkg::IntMachineTimer);
      cover_s_retry_over_exception :
      cover (f_past_valid && take_trap_s && exception_pending && $past(irq_wait && s_retry));
      cover_retry_over_xret :
      cover (f_past_valid && take_trap_m && $past(irq_wait && i_mret_start));
      cover_new_m_during_s_take : cover (take_trap_s && mtip_enabled && exception_pending);
      cover_external_interrupt :
      cover (m_int_eligible && m_int_cause == riscv_pkg::IntMachineExternal);
      cover_s_interrupt_take : cover (take_trap_s);
      cover_lcof_m_take :
      cover (take_trap_m && (m_int_cause == riscv_pkg::IntLocalCounterOverflow));
      cover_lcof_s_take :
      cover (take_trap_s && (s_int_cause == riscv_pkg::IntLocalCounterOverflow));
      cover_undelegated_s_source_to_m :
      cover (take_trap_m && (m_int_cause == riscv_pkg::IntSupervisorExternal));
      cover_m_wins_over_armed_s : cover (take_trap_m && s_take_armed_q && s_int_eligible);
      cover_s_take_after_losing_to_m :
      cover (f_past_valid && take_trap_s && $past(s_int_pending, 2));
      cover_exception :
      cover (o_trap_taken && i_exception_valid && !m_int_take_ready && !s_int_take_ready);
      cover_delegated_exception : cover (o_trap_taken && o_trap_to_s && exception_to_s);
      cover_trap_after_drain : cover (f_past_valid && o_trap_taken && $past(o_trap_drain_wait));
      // A ready interrupt can take once the device shield drops.
      cover_device_shield_defers_interrupt :
      cover (i_device_read_at_head && m_int_eligible && m_take_armed_q &&
             i_sq_committed_empty && !o_trap_taken);
      cover_device_shield_release_takes_interrupt :
      cover (f_past_valid && o_trap_taken && $past(
          i_device_read_at_head && m_int_eligible
      ) && !i_device_read_at_head);
      // Commit must proceed while the shield defers a ready interrupt.
      cover_device_shield_defers_without_commit_hold :
      cover (i_device_read_at_head && m_int_eligible && !o_trap_drain_wait);
    end
  end

  // Check priority on the full sample even when a retry narrows the
  // survivor set. Check the actual registered vector for each such pick.
  wire f128_no_m = !(meip_enabled || msip_enabled || mtip_enabled);
  wire f128_lower = f128_no_m && !seip_m_enabled;
  wire f128_mv = take_trap_m && i_mtvec[1:0] == 2'b01;
  wire f128_sv = take_trap_s && i_stvec[1:0] == 2'b01;
  always @(posedge i_clk) begin
    p_f128_go : assert (!o_dbg_go_taken || i_dbg_go);
    if (f_past_valid && !i_rst && $past(!i_rst)) begin
      if ($past(f128_no_m && seip_m_enabled)) p_f128_sei : assert (f_m_sample_offset == 6'd36);
      if ($past(f128_lower && ssip_m_enabled))
        p_f128_ssi :
        assert (f_m_sample_cause == riscv_pkg::IntSupervisorSoftware && f_m_sample_offset == 6'd4);
      if ($past(f128_lower && !ssip_m_enabled && stip_m_enabled))
        p_f128_sti :
        assert (f_m_sample_cause == riscv_pkg::IntSupervisorTimer && f_m_sample_offset == 6'd20);
      if (m_pick_mask_q[3] && ~|m_pick_mask_q[2:0])
        p_f128_pick_sei : assert (m_vectored_offset == 6'd36);
      if (m_pick_mask_q[4] && ~|m_pick_mask_q[3:0])
        p_f128_pick_ssi :
        assert (m_int_cause == riscv_pkg::IntSupervisorSoftware && m_vectored_offset == 6'd4);
      if (m_pick_mask_q[5] && ~|m_pick_mask_q[4:0])
        p_f128_pick_sti :
        assert (m_int_cause == riscv_pkg::IntSupervisorTimer && m_vectored_offset == 6'd20);
      c_f128_ssi : cover (f128_lower && ssip_m_enabled && stip_m_enabled);
      c_f128_sti : cover (f128_lower && !ssip_m_enabled && stip_m_enabled && lcof_m_enabled);
      c_f128_mei :
      cover (f128_mv && m_int_cause == riscv_pkg::IntMachineExternal && $past(
          meip_enabled && msip_enabled
      ));
      c_f128_msi :
      cover (f128_mv && m_int_cause == riscv_pkg::IntMachineSoftware && $past(
          !meip_enabled && msip_enabled && mtip_enabled
      ));
      c_f128_mti :
      cover (f128_mv && m_int_cause == riscv_pkg::IntMachineTimer && $past(
          !meip_enabled && !msip_enabled && mtip_enabled && seip_m_enabled
      ));
      c_f128_m_sei :
      cover (f128_mv && m_int_cause == riscv_pkg::IntSupervisorExternal && $past(
          f128_no_m && seip_m_enabled && ssip_m_enabled
      ));
      c_f128_m_ssi :
      cover (f128_mv && m_int_cause == riscv_pkg::IntSupervisorSoftware && $past(
          f128_lower && ssip_m_enabled && stip_m_enabled
      ));
      c_f128_m_sti :
      cover (f128_mv && m_int_cause == riscv_pkg::IntSupervisorTimer && $past(
          f128_lower && !ssip_m_enabled && stip_m_enabled && lcof_m_enabled
      ));
      c_f128_s_sei :
      cover (f128_sv && s_int_cause == riscv_pkg::IntSupervisorExternal && $past(
          seip_s_enabled && ssip_s_enabled
      ));
      c_f128_s_ssi :
      cover (f128_sv && s_int_cause == riscv_pkg::IntSupervisorSoftware && $past(
          !seip_s_enabled && ssip_s_enabled && stip_s_enabled
      ));
      c_f128_s_sti :
      cover (f128_sv && s_int_cause == riscv_pkg::IntSupervisorTimer && $past(
          !seip_s_enabled && !ssip_s_enabled && stip_s_enabled && lcof_s_enabled
      ));
      c_f128_step :
      cover (i_dbg_step_armed && !i_debug_mode && i_interrupts.meip &&
          mie_meie && mstatus_mie && m_int_pending && !trap_taken_prev &&
          !mret_interrupt_inhibit && !take_trap_m && !take_trap_s);
      c_f128_wfi :
      cover (!wfi_active && $past(
          wfi_active && !i_wfi_start &&
          any_int_pending_raw && i_mie == '0 && !m_int_pending && !s_int_pending
      ));
    end
  end
`endif  // TRAP_ENTRY_ENABLE_LOCAL_PROOF

`endif  // FORMAL

`ifndef SYNTHESIS
`ifdef FROST_COVERAGE
  // Cover points for simulation coverage (tests/README.md).
  // A memory-order replay restarts the load at the ROB head.
  cover_memory_order_replay_taken :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || i_rst)
      exception_take && exception_replay);
  // An armed interrupt waits while a device read is at the ROB head.
  cover_interrupt_waits_for_device_read :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || i_rst)
      i_device_read_at_head &&
      ((m_int_eligible && m_take_armed_q) || (s_int_eligible && s_take_armed_q)));
  // An armed interrupt waits while an AMO is at the ROB head.
  cover_interrupt_waits_for_amo :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || i_rst)
      i_amo_at_head && ((m_int_eligible && m_take_armed_q) || (s_int_eligible && s_take_armed_q)));
  // An interrupt wins over a pending memory-order replay and saves its CSRs.
  cover_interrupt_over_memory_replay :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || i_rst)
      exception_replay && (take_trap_m || take_trap_s));
  // WFI wakes from a raw pending source with neither interrupt class latched.
  cover_wfi_wakes_without_enabled_interrupt :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || i_rst)
      wfi_active && any_int_pending_raw && !m_int_pending && !s_int_pending &&
      !(i_wfi_start && !i_pipeline_stall));
`endif
`endif

endmodule : trap_unit
