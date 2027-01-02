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
 * Decoupled F0 fetch PC controller.
 *
 * Drives the live fetch PC (o_pc), dedicated predictor lookup copies
 * (o_pc_tage_lookup, o_pc_even_btb_idx, o_pc_even_dir_idx), the IMMU's
 * address and page-end bit (o_immu_pc, o_pc_page_cross), tagged path-history events, and
 * registered provider retarget pulses (including o_fetch_xret_retarget for
 * xRET arm-1 redirects).
 *
 * Next-PC priority uses fixed arm positions so testbench
 * and RVFI observers see uniform redirect encodings:
 *   arm 1: trap or xRET
 *   arm 2: FENCE-class flush
 *   arm 3: execute misprediction recovery
 *   arm 4: PD redirect
 *   arm 5: F1 validation resteer (false BTB hit or served-word mismatch)
 *   arm 6: keep PC when neither F0 launch nor collapsed accept fires
 *   arm 7: spanning-branch BTB target completion
 *   arm 8: F0 fast-BTB taken prediction
 *   arm 13: sequential next window: the word-aligned PC + 8, or + 4 from
 *           the last word of a FETCH_LINE_BYTES line on realignment or a tier change,
 *           so subsequent windows realign to 8 bytes
 *
 * Reset loads o_pc, o_immu_pc, o_pc_tage_lookup and o_pc_page_cross at the flop only.
 */
module fetch_pc_decoupled #(
    parameter int unsigned XLEN = riscv_pkg::XLEN,
    parameter int unsigned BTB_INDEX_BITS = 8,
    parameter int unsigned BIM_BITS = riscv_pkg::BpDirIdxBits,
    parameter bit PRECOMPUTED_RESTEER_DIR = 1'b0,
    // Fetch line size at which sequential windows realign (the providers' line).
    parameter int unsigned FETCH_LINE_BYTES = 32
) (
    input logic i_clk,
    input logic [XLEN-1:0] i_boot_addr = '0,
    input logic i_reset,

    // Redirects (highest priority first, arms 1..5)
    input logic            i_trap_taken,
    input logic            i_mret_taken,
    input logic [XLEN-1:0] i_trap_target,

    input logic            i_fence_i_flush,
    input logic [XLEN-1:0] i_fence_i_target,

    input logic            i_branch_taken,
    input logic [XLEN-1:0] i_branch_target,

    input logic            i_pd_redirect,
    input logic [XLEN-1:0] i_pd_redirect_target,

    // Combined redirect or flush gate suppressing F0/F1 arms when arms 1..4 are inactive
    input logic i_any_redirect,

    // Redirect-free F1 resteer and F0/collapsed launch qualifiers
    input logic                i_f1_resteer,
    input logic [    XLEN-1:0] i_f1_resteer_target,
    input logic [BIM_BITS-3:0] i_f1_resteer_even_dir_idx = '0,
    // &i_f1_resteer_target[11:2], read with PRECOMPUTED_RESTEER_DIR
    input logic                i_f1_resteer_page_cross = 1'b0,

    input logic i_early_entry_protect = 1'b0,
    input logic i_f0_entry_protect = 1'b0,
    input logic i_ex_redirect_protect = 1'b0,
    input logic i_pd_redirect_protect = 1'b0,
    input logic i_f0_launch,
    // The F0 candidate is valid on launch. Stalls and cached retargets
    // instead use i_force_short, which includes the live translation tag.
    input logic i_f0_split_tier,
    input logic i_force_short,
    input logic i_f1_collapsed_accept,

    // F0 and collapsed-lead predicted-taken arms (with precomputed even dir indices)
    input logic                i_f0_span_btb_fire,
    input logic                i_collapsed_span_btb_fire,
    input logic [    XLEN-1:0] i_span_btb_target,
    input logic [BIM_BITS-3:0] i_span_btb_even_dir_idx,
    input logic                i_collapsed_btb_taken,
    input logic [    XLEN-1:0] i_collapsed_btb_target,
    input logic [BIM_BITS-3:0] i_collapsed_btb_even_dir_idx,
    input logic                i_btb_en,
    input logic                i_btb_taken,
    input logic [    XLEN-1:0] i_btb_target,
    input logic                i_btb_page_cross,              // &i_btb_target[11:2]
    input logic [BIM_BITS-3:0] i_btb_even_dir_idx,

    // Registered fetch PC and dedicated lookup address copies
    output logic [XLEN-1:0] o_pc,
    output logic [XLEN-1:0] o_immu_pc,
    // &o_pc[11:2]: the PC is the last word of its 4 KiB page, so word 1 of
    // its window lies on the next page.
    output logic o_pc_page_cross,
    // Entry policy can retain a complete first line before realignment.
    output logic o_realign_allowed,
    output logic [riscv_pkg::TageLookupHiBit:2] o_pc_tage_lookup,
    output logic [BTB_INDEX_BITS-2:0] o_pc_even_btb_idx,
    output logic [BIM_BITS-3:0] o_pc_even_dir_idx,

    // Combinational next-PC and self-loop indicator
    output logic [XLEN-1:0] o_next_pc,
    output logic            o_pc_update_en,
    output logic            o_f0_self_loop,

    // Registered path-history events for tage_history
    output logic       o_tage_hist_push,
    output logic [4:1] o_tage_hist_restore_arm,

    // Registered provider retarget pulses (arms 1..5; cached retarget also
    // fires when a collapsed-lead transfer clears realignment onto a boundary;
    // xRET retarget fires only on an xRET arm-1 redirect)
    output logic o_fetch_redirect,
    output logic o_fetch_cached_retarget,
    output logic o_fetch_xret_retarget,

    // Observation arms for testbench and RVFI redirect classification
    output logic [riscv_pkg::PcNextArms-1:0] o_npc_sel,
    output logic [riscv_pkg::PcNextArms-1:0][XLEN-1:0] o_npc_val
);

  localparam int unsigned NPcArms = riscv_pkg::PcNextArms;
  localparam int unsigned EvenBtbBits = BTB_INDEX_BITS - 1;
  localparam int unsigned EvenDirBits = BIM_BITS - 2;

`ifdef FROST_XILINX_PRIMS
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
`endif
  logic [XLEN-1:0] pc_q;
  // Registered beside pc_q so the IMMU's split hint and word-1 page select,
  // which reach the response-valid and next-PC logic, need no page-end test
  // of pc_q. It equals &pc_q[11:2] from the first reset on: reset loads both
  // from i_boot_addr, and every arm that loads pc_q supplies the page-end test
  // of the address it loads.
  (* keep = "true", equivalent_register_removal = "no", max_fanout = 24 *)
  logic pc_page_cross_q;
  (* max_fanout = 32 *)
`ifdef FROST_XILINX_PRIMS
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
`endif
  logic [riscv_pkg::TageLookupHiBit:2] pc_tage_lookup_q;
  (* keep = "true", max_fanout = 48 *) logic [EvenBtbBits-1:0] pc_even_btb_idx_q;
  (* max_fanout = 32 *) logic [EvenDirBits-1:0] pc_even_dir_idx_q;

  // Preserve complete windows through the first line of a protected control-flow
  // run unless word 1 needs a different memory port. Such crossings and
  // subsequent sequential crossings use word 0 only and step +4 from
  // the last word, making the stream 8-byte aligned. Ordinary windows step
  // +8. A stalled tier change releases protection. The run resets on redirects
  // and predicted transfers, including a transfer back to the same PC.
  localparam int unsigned LineOffsetBits = $clog2(FETCH_LINE_BYTES);
  // The launch enable already checks the translation tag. Keep that wide
  // comparison out of the sequential PC and both even index data paths.
  // A collapsed response consumes the width already armed on the stall, so
  // only an F0 launch also shortens on a tier change. i_f1_collapsed_accept
  // arrives late, so the window is formed for each of its values and the
  // early select below picks between finished targets. Keeping each window
  // bit as a net lets every step select below fit one LUT per bit.
  logic pc_line_last_word;
  (* keep = "true" *)logic f0_short_window;
  (* keep = "true" *)logic collapsed_short_window;
  assign pc_line_last_word = &pc_q[LineOffsetBits-1:2];
  assign f0_short_window = pc_line_last_word && (o_realign_allowed || i_f0_split_tier);
  assign collapsed_short_window = pc_line_last_word && o_realign_allowed;
  logic [XLEN-1:3] seq_next_dword;
  logic [XLEN-1:0] f0_seq_next_pc;
  logic [XLEN-1:0] collapsed_seq_next_pc;
  logic [XLEN-1:0] seq_next_pc;
  assign seq_next_dword = pc_q[XLEN-1:3] + (XLEN - 3)'(1);
  assign f0_seq_next_pc = {seq_next_dword, pc_q[2] & !f0_short_window, 2'b00};
  assign collapsed_seq_next_pc = {seq_next_dword, pc_q[2] & !collapsed_short_window, 2'b00};
  // Arm 13's observed value; the next-PC path reads the two forms above.
  assign seq_next_pc = i_f1_collapsed_accept ? collapsed_seq_next_pc : f0_seq_next_pc;

  logic trap_or_mret;
  assign trap_or_mret = i_trap_taken || i_mret_taken;

  function automatic logic page_last_word(input logic [XLEN-1:0] addr);
    page_last_word = &addr[riscv_pkg::Sv39PageOffsetBits-1:2];
  endfunction

  logic span_btb_fire;
  assign span_btb_fire = i_f1_collapsed_accept ? i_collapsed_span_btb_fire : i_f0_span_btb_fire;
  logic f0_step_raw;
  logic f1_resteer_qual;
  logic f0_step_qual;
  assign f0_step_raw     = i_f0_launch || i_f1_collapsed_accept;
  assign f1_resteer_qual = !i_any_redirect && i_f1_resteer;
  assign f0_step_qual    = !i_any_redirect && !i_f1_resteer && f0_step_raw;

  // Keep internal signal names npc_sel, pc_update_en, and npc_val aligned
  // with RVFI and testbench hierarchical probes.
  logic [NPcArms-1:0] npc_cond;
  logic [NPcArms-1:0] npc_sel;
  logic [XLEN-1:0] npc_val[NPcArms];
  (* max_fanout = 24 *) logic pc_update_en;
  logic [XLEN-1:0] next_pc;

  always_comb begin
    npc_cond = '0;
    npc_cond[1] = trap_or_mret;
    npc_cond[2] = i_fence_i_flush;
    npc_cond[3] = i_branch_taken;
    npc_cond[4] = i_pd_redirect;
    npc_cond[5] = f1_resteer_qual;
    npc_cond[6] = !f0_step_qual;
    npc_cond[7] = f0_step_qual && span_btb_fire;
    npc_cond[8]  = f0_step_qual &&
        (i_f1_collapsed_accept ? i_collapsed_btb_taken : (i_btb_en && i_btb_taken));
    npc_cond[13] = 1'b1;

    for (int unsigned k = 0; k < NPcArms; k++) npc_val[k] = pc_q;
    npc_val[0] = i_boot_addr;
    npc_val[1] = i_trap_target;
    npc_val[2] = i_fence_i_target;
    npc_val[3] = i_branch_target;
    npc_val[4] = i_pd_redirect_target;
    npc_val[5] = i_f1_resteer_target;
    npc_val[6] = pc_q;
    npc_val[7] = i_span_btb_target;
    npc_val[8] = i_f1_collapsed_accept ? i_collapsed_btb_target : i_btb_target;
    npc_val[13] = seq_next_pc;

    npc_sel = '0;
    for (int unsigned k = 0; k < NPcArms; k++) begin
      npc_sel[k] = npc_cond[k] && !(|(npc_cond & ((NPcArms'(1) << k) - NPcArms'(1))));
    end
  end

  assign pc_update_en = (|npc_cond[4:1]) || f1_resteer_qual || f0_step_qual;

  // Precompute per-arm even direction/BTB indices before the final PC mux so
  // no +next_pc[2] adder sits in series behind the priority select.
  function automatic logic [EvenDirBits-1:0] calc_even_dir(input logic [XLEN-1:0] addr);
    calc_even_dir = addr[BIM_BITS:3] + EvenDirBits'(addr[2]);
  endfunction

  // calc_even_dir as a carry-lookahead sum: bit k flips when address bits
  // k+2..2 are all set. Bits 5 and up read the AND of bits 7:2 from c5, so
  // no carry passes from bit to bit.
  function automatic logic [EvenDirBits-1:0] cla_even_dir(input logic [XLEN-1:0] addr,
                                                          input logic c5);
    logic carry;
    for (int unsigned k = 0; k < EvenDirBits; k++) begin
      carry = (k < 5) ? 1'b1 : c5;
      for (int unsigned j = ((k < 5) ? 2 : 8); j <= k + 2; j++) carry = carry & addr[j];
      cla_even_dir[k] = addr[k+3] ^ carry;
    end
  endfunction

  // Each backend target forms its own index, from a kept carry into bit 5,
  // and recovery_dir selects among the finished indices. A single
  // incrementer shared behind that select would chain one LUT per address
  // bit through the select inputs.
  (* keep = "true" *)logic [EvenDirBits-1:0] arm1_dir;
  (* keep = "true" *)logic [EvenDirBits-1:0] arm2_dir;
  (* keep = "true" *)logic [EvenDirBits-1:0] arm3_dir;
  logic [EvenDirBits-1:0] arm4_dir;
  logic [EvenDirBits-1:0] arm5_dir;
  generate
    if (EvenDirBits > 5) begin : gen_backend_dir_cla
      (* keep = "true" *)logic arm1_c5;
      (* keep = "true" *)logic arm2_c5;
      (* keep = "true" *)logic arm3_c5;
      assign arm1_c5  = &i_trap_target[7:2];
      assign arm2_c5  = &i_fence_i_target[7:2];
      assign arm3_c5  = &i_branch_target[7:2];
      assign arm1_dir = cla_even_dir(i_trap_target, arm1_c5);
      assign arm2_dir = cla_even_dir(i_fence_i_target, arm2_c5);
      assign arm3_dir = cla_even_dir(i_branch_target, arm3_c5);
    end else begin : gen_backend_dir_plain
      assign arm1_dir = calc_even_dir(i_trap_target);
      assign arm2_dir = calc_even_dir(i_fence_i_target);
      assign arm3_dir = calc_even_dir(i_branch_target);
    end
  endgenerate
  assign arm5_dir = PRECOMPUTED_RESTEER_DIR ? i_f1_resteer_even_dir_idx : calc_even_dir(
      i_f1_resteer_target
  );
  logic resteer_cross;
  assign resteer_cross = PRECOMPUTED_RESTEER_DIR ? i_f1_resteer_page_cross : page_last_word(
      i_f1_resteer_target
  );
  // seq_next_pc adds 8 bytes (bit 3 += 1, bit 2 unchanged), so the even index
  // steps by one. A short window (bit 2 set) lands on the even word its even
  // index already names, so the index holds.
  // Keep the window decision out of the incrementer's carry input.
  (* keep = "true" *) logic [EvenDirBits-1:0] pc_even_dir_idx_p1;
  assign pc_even_dir_idx_p1 = pc_even_dir_idx_q + EvenDirBits'(1);
  // Form both sequential indices first so each step select below fits one
  // LUT per bit.
  (* keep = "true" *)logic [EvenDirBits-1:0] f0_seq_dir;
  (* keep = "true" *)logic [EvenDirBits-1:0] collapsed_seq_dir;
  assign f0_seq_dir = f0_short_window ? pc_even_dir_idx_q : pc_even_dir_idx_p1;
  assign collapsed_seq_dir = collapsed_short_window ? pc_even_dir_idx_q : pc_even_dir_idx_p1;

  // Two-level carry-lookahead increment for PD's late redirect target so the
  // even-bank index never ripples through four serial LUT2 stages.
  generate
    if (EvenDirBits > 5) begin : gen_arm4_cla
      (* keep = "true" *) logic arm4_c5;
      assign arm4_c5 = &i_pd_redirect_target[7:2];
      assign arm4_dir[0] = i_pd_redirect_target[3] ^ i_pd_redirect_target[2];
      assign arm4_dir[1] = i_pd_redirect_target[4] ^ (&i_pd_redirect_target[3:2]);
      assign arm4_dir[2] = i_pd_redirect_target[5] ^ (&i_pd_redirect_target[4:2]);
      assign arm4_dir[3] = i_pd_redirect_target[6] ^ (&i_pd_redirect_target[5:2]);
      assign arm4_dir[4] = i_pd_redirect_target[7] ^ (&i_pd_redirect_target[6:2]);
      assign arm4_dir[EvenDirBits-1:5] =
          i_pd_redirect_target[BIM_BITS:8] + (EvenDirBits - 5)'(arm4_c5);
    end else begin : gen_arm4_plain
      assign arm4_dir = calc_even_dir(i_pd_redirect_target);
    end
  endgenerate

  // Resolve early arms in two levels so the late F1 bits select last.
  // i_f1_collapsed_accept, i_f1_resteer and the resteer target, index and
  // page-end bit all follow the served-word comparison, so the first level
  // reads none of them. It forms backend recovery (trap, fence or EX branch)
  // or else the F0 step, which takes the spanning target or the sequential
  // window, and separately the collapsed step, which takes the spanning
  // target, its BTB target or its own sequential window. One select per bit
  // then takes backend recovery, the resteer or the step
  // i_f1_collapsed_accept names. A resteer clears the realignment window, so
  // that bit needs no resteer value and keeps recovery apart from the F0
  // step. PD redirect and live F0 BTB retain the final 3:1 selection below.
  (* keep = "true" *) logic backend_recovery;
  assign backend_recovery = trap_or_mret || i_fence_i_flush || i_branch_taken;
  // Read only under backend_recovery, so the EX branch needs no test of its own.
  (* keep = "true" *) logic [XLEN-1:0] recovery_pc;
  (* keep = "true" *) logic [EvenDirBits-1:0] recovery_dir;
  (* keep = "true" *) logic recovery_realign;
  (* keep = "true" *) logic recovery_cross;
  assign recovery_pc = trap_or_mret ? i_trap_target :
      i_fence_i_flush ? i_fence_i_target : i_branch_target;
  assign recovery_dir = trap_or_mret ? arm1_dir : i_fence_i_flush ? arm2_dir : arm3_dir;
  assign recovery_realign = trap_or_mret || i_fence_i_flush || !i_ex_redirect_protect;
  assign recovery_cross = trap_or_mret ? page_last_word(
      i_trap_target
  ) : i_fence_i_flush ? page_last_word(
      i_fence_i_target
  ) : page_last_word(
      i_branch_target
  );

  logic seq_realign;
  (* keep = "true" *)logic seq_cross;
  (* keep = "true" *)logic span_cross;
  (* keep = "true" *)logic collapsed_cross;
  assign seq_realign =
      (pc_q[LineOffsetBits-1:2] >= (LineOffsetBits - 2)'(FETCH_LINE_BYTES / 4 - 2)) ||
      o_realign_allowed;
  // A +8 step reaches a page's last word only from the word at offset
  // 0xFF4. Bit 3 is clear there, so that window cannot be a short one.
  assign seq_cross = (pc_q[11:2] == 10'h3FD);
  assign span_cross = page_last_word(i_span_btb_target);
  assign collapsed_cross = page_last_word(i_collapsed_btb_target);

  (* keep = "true" *) logic [XLEN-1:0] recovery_or_f0_pc;
  (* keep = "true" *) logic [EvenDirBits-1:0] recovery_or_f0_dir;
  (* keep = "true" *) logic recovery_or_f0_cross;
  (* keep = "true" *) logic f0_step_realign;
  assign recovery_or_f0_pc = backend_recovery ? recovery_pc :
      i_f0_span_btb_fire ? i_span_btb_target : f0_seq_next_pc;
  assign recovery_or_f0_dir = backend_recovery ? recovery_dir :
      i_f0_span_btb_fire ? i_span_btb_even_dir_idx : f0_seq_dir;
  assign recovery_or_f0_cross = backend_recovery ? recovery_cross :
      i_f0_span_btb_fire ? span_cross : seq_cross;
  assign f0_step_realign = i_f0_span_btb_fire ? !i_early_entry_protect : seq_realign;

  (* keep = "true" *) logic [XLEN-1:0] collapsed_step_pc;
  (* keep = "true" *) logic [EvenDirBits-1:0] collapsed_step_dir;
  (* keep = "true" *) logic collapsed_step_realign;
  (* keep = "true" *) logic collapsed_step_cross;
  assign collapsed_step_pc = i_collapsed_span_btb_fire ? i_span_btb_target :
      i_collapsed_btb_taken ? i_collapsed_btb_target : collapsed_seq_next_pc;
  assign collapsed_step_dir = i_collapsed_span_btb_fire ? i_span_btb_even_dir_idx :
      i_collapsed_btb_taken ? i_collapsed_btb_even_dir_idx : collapsed_seq_dir;
  assign collapsed_step_realign = i_collapsed_span_btb_fire || i_collapsed_btb_taken ?
      !i_early_entry_protect : seq_realign;
  assign collapsed_step_cross = i_collapsed_span_btb_fire ? span_cross :
      i_collapsed_btb_taken ? collapsed_cross : seq_cross;

  logic [XLEN-1:0] early_next_pc_comb;
  logic [EvenDirBits-1:0] early_even_dir_comb;
  logic early_next_realign_comb;
  logic early_next_cross_comb;
  assign early_next_pc_comb = !backend_recovery && i_f1_resteer ? i_f1_resteer_target :
      !backend_recovery && i_f1_collapsed_accept ? collapsed_step_pc : recovery_or_f0_pc;
  assign early_even_dir_comb = !backend_recovery && i_f1_resteer ? arm5_dir :
      !backend_recovery && i_f1_collapsed_accept ? collapsed_step_dir : recovery_or_f0_dir;
  assign early_next_realign_comb = backend_recovery ? recovery_realign :
      !i_f1_resteer && (i_f1_collapsed_accept ? collapsed_step_realign : f0_step_realign);
  assign early_next_cross_comb = !backend_recovery && i_f1_resteer ? resteer_cross :
      !backend_recovery && i_f1_collapsed_accept ? collapsed_step_cross : recovery_or_f0_cross;

  // Only the entry-protection cover in if_prediction_walk_past_formal reads
  // these.
  logic early_recovery;
  logic collapsed_taken;
  assign early_recovery  = backend_recovery || i_f1_resteer;
  assign collapsed_taken = i_f1_collapsed_accept && i_collapsed_btb_taken;

  (* keep = "true" *) logic [XLEN-1:0] early_next_pc;
  (* keep = "true" *) logic [EvenDirBits-1:0] early_even_dir;
  (* keep = "true" *) logic early_next_realign;
  (* keep = "true" *) logic early_next_cross;
  assign early_next_pc      = early_next_pc_comb;
  assign early_even_dir     = early_even_dir_comb;
  assign early_next_realign = early_next_realign_comb;
  assign early_next_cross   = early_next_cross_comb;

  // Resolve eligibility in parallel with the live BTB lookup. Keep both
  // boundaries so the late taken bit only gates the completed qualifier
  // before the shared PC, index and realignment selects.
  (* keep = "true" *)logic f0_btb_qual;
  (* max_fanout = 24 *)logic use_pd_redir;
  (* keep = "true", max_fanout = 24 *)logic use_f0_btb;
  assign f0_btb_qual  = !i_any_redirect && !i_f1_resteer && !i_f1_collapsed_accept &&
                        !span_btb_fire && i_btb_en;
  assign use_pd_redir = !trap_or_mret && !i_fence_i_flush && !i_branch_taken && i_pd_redirect;
  assign use_f0_btb = f0_btb_qual && i_btb_taken;

  logic [XLEN-1:0] next_pc_load;
  logic [EvenDirBits-1:0] next_even_dir_idx;
  logic next_realign_load;
  logic next_cross_load;
  assign next_pc_load = use_pd_redir ? i_pd_redirect_target :
                        use_f0_btb   ? i_btb_target : early_next_pc;
  assign next_even_dir_idx = use_pd_redir ? arm4_dir :
                             use_f0_btb   ? i_btb_even_dir_idx : early_even_dir;
  assign next_realign_load = use_pd_redir ? !i_pd_redirect_protect :
                             use_f0_btb   ? !i_f0_entry_protect : early_next_realign;
  // Select the page-end bit per arm, like the realignment bit, rather than
  // testing next_pc_load after the final mux.
  assign next_cross_load = use_pd_redir ? page_last_word(
      i_pd_redirect_target
  ) : use_f0_btb ? i_btb_page_cross : early_next_cross;

  assign next_pc = pc_update_en ? next_pc_load : pc_q;

  logic [EvenBtbBits-1:0] next_even_btb_idx;
  generate
    if (EvenBtbBits <= EvenDirBits) begin : gen_btb_slice
      assign next_even_btb_idx = next_even_dir_idx[EvenBtbBits-1:0];
    end else begin : gen_btb_calc
      assign next_even_btb_idx = next_pc_load[BTB_INDEX_BITS+1:3] + EvenBtbBits'(next_pc_load[2]);
    end
  endgenerate

  logic [EvenBtbBits-1:0] boot_even_btb_idx;
  logic [EvenDirBits-1:0] boot_even_dir_idx;
  assign boot_even_btb_idx = i_boot_addr[BTB_INDEX_BITS+1:3] + EvenBtbBits'(i_boot_addr[2]);
  assign boot_even_dir_idx = i_boot_addr[BIM_BITS:3] + EvenDirBits'(i_boot_addr[2]);

  // A collapsed-lead predicted transfer onto a fetch-line boundary clears
  // o_realign_allowed without an F1 request in flight; pulse cached retarget
  // so fetch_provider immediately reloads ask_need_word1_q for the new entry.
  // Include a forced short ask sampled beside a collapsed transfer even
  // when that transfer itself consumed a protected complete window.
  // Only the collapsed transfer can retarget here. Its span verdict
  // already accounts for the response fault, independent of live F0.
  logic collapsed_boundary_retarget;
  assign collapsed_boundary_retarget = f0_step_qual && i_f1_collapsed_accept &&
      (o_realign_allowed || i_force_short) && i_early_entry_protect &&
      ((i_collapsed_span_btb_fire && (&i_span_btb_target[LineOffsetBits-1:2])) ||
       (!i_collapsed_span_btb_fire && i_collapsed_btb_taken &&
        (&i_collapsed_btb_target[LineOffsetBits-1:2])));

  always_ff @(posedge i_clk) begin
    if (i_reset) begin
      pc_page_cross_q         <= page_last_word(i_boot_addr);
      o_realign_allowed       <= 1'b1;
      pc_even_btb_idx_q       <= boot_even_btb_idx;
      pc_even_dir_idx_q       <= boot_even_dir_idx;
      o_tage_hist_push        <= 1'b0;
      o_tage_hist_restore_arm <= '0;
      o_fetch_redirect        <= 1'b0;
      o_fetch_cached_retarget <= 1'b0;
      o_fetch_xret_retarget   <= 1'b0;
    end else begin
      if (pc_update_en) begin
        pc_page_cross_q   <= next_cross_load;
        o_realign_allowed <= next_realign_load;
        pc_even_btb_idx_q <= next_even_btb_idx;
        pc_even_dir_idx_q <= next_even_dir_idx;
      end else if (i_any_redirect || i_force_short) begin
        // A flush drops any in-flight request. A tier change may already
        // have issued a short request. In both cases keep a held short
        // window from being re-armed as complete on a later cycle.
        o_realign_allowed <= 1'b1;
      end
      o_tage_hist_push        <= pc_update_en && (npc_sel[7] || npc_sel[8]);
      o_tage_hist_restore_arm <= {4{pc_update_en}} & npc_sel[4:1];
      o_fetch_redirect        <= |npc_sel[5:1];
      o_fetch_cached_retarget <= (|npc_sel[5:1]) || collapsed_boundary_retarget;
      o_fetch_xret_retarget   <= i_mret_taken && !i_trap_taken;
    end
  end

`ifdef FROST_XILINX_PRIMS
  (* keep = "true" *)
`endif
  always_ff @(posedge i_clk) begin
    if (i_reset || pc_update_en) begin
      if (i_reset) pc_q <= i_boot_addr;
      else pc_q <= next_pc_load;
    end
  end

  // The predictor's existing word address must stay separate from the
  // matching bits of the translation register even after enable extraction.
`ifdef FROST_XILINX_PRIMS
  (* keep = "true" *)
`endif
  always_ff @(posedge i_clk) begin
    if (i_reset || pc_update_en) begin
      if (i_reset) pc_tage_lookup_q <= i_boot_addr[riscv_pkg::TageLookupHiBit:2];
      else pc_tage_lookup_q <= next_pc_load[riscv_pkg::TageLookupHiBit:2];
    end
  end

  // Keep translation and the fetch providers off the predictor's PC.
  // Both registers hold through the same stall and accept the same redirects.
`ifdef FROST_XILINX_PRIMS
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
`endif
  logic [XLEN-1:0] immu_pc_q;
`ifdef FROST_XILINX_PRIMS
  (* keep = "true" *)
`endif
  always_ff @(posedge i_clk) begin
    if (i_reset || pc_update_en) begin
      if (i_reset) immu_pc_q <= i_boot_addr;
      else immu_pc_q <= next_pc_load;
    end
  end
  assign o_immu_pc         = immu_pc_q;
  assign o_pc              = pc_q;
  assign o_pc_page_cross   = pc_page_cross_q;
  assign o_pc_tage_lookup  = pc_tage_lookup_q;
  assign o_pc_even_btb_idx = pc_even_btb_idx_q;
  assign o_pc_even_dir_idx = pc_even_dir_idx_q;
  assign o_next_pc         = next_pc;
  assign o_pc_update_en    = pc_update_en;
  assign o_f0_self_loop    = f0_step_qual && (npc_sel[7] || npc_sel[8]) && (next_pc_load == pc_q);
  assign o_npc_sel         = npc_sel;
  always_comb begin
    for (int unsigned k = 0; k < NPcArms; k++) o_npc_val[k] = npc_val[k];
  end

  // seq_cross, and if_stage's resteer page-end bit, rely on a short window
  // having bit 3 set.
  if (FETCH_LINE_BYTES < 16) begin : gen_invalid_fetch_line_bytes
    $fatal(1, "fetch_pc_decoupled: the sequential page-end bit needs FETCH_LINE_BYTES >= 16");
  end

`ifndef SYNTHESIS
  // Random-start simulations begin with arbitrary state, so check only after
  // the first reset.
  logic page_cross_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_reset) begin
      page_cross_reset_seen_q <= 1'b1;
    end else if (page_cross_reset_seen_q && !$isunknown({pc_q, pc_page_cross_q})) begin
      p_immu_pc_exact : assert (immu_pc_q == pc_q);
      p_lookup_pc_exact : assert (pc_tage_lookup_q == pc_q[riscv_pkg::TageLookupHiBit:2]);
      p_pc_page_cross_exact : assert (pc_page_cross_q == page_last_word(pc_q));
    end
  end
`endif

endmodule : fetch_pc_decoupled
