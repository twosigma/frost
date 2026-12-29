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

module pd_history_twin #(
    parameter bit COLD_RETURN   = 1'b0,
    parameter bit SLOT2_BIMODAL = 1'b0
) (
    input logic i_clk,
    input pd_history_twin_pkg::inputs_t i
);
  pd_history_twin_pkg::outputs_t ref_out, new_out;
  pd_history_twin_pkg::state_t ref_state, new_state;
  logic started = 1'b0;

  predictor_fetch_contract fetch_inputs (
      .i_clk,
      .i_reset(i.pipeline_ctrl.reset),
      .i_pd_redirect(ref_out.pd_redirect),
      .i_restore_arm(i.hist_restore_arm),
      .s1(i.from_if_to_pd),
      .s2(i.from_if_to_pd_2),
      .i_backing_hit(i.backing_hit),
      .i_backing_return(i.backing_return),
      .i_by_size_return(i.backing_slot2_return_by_size),
      .i_backing_target(i.backing_target),
      .i_by_size_target(i.backing_slot2_target_by_size)
  );
  // Both history stages receive the sequential bank index from IF.
  // Bubble the partner when the conditional changes direction. A kept
  // target is a non-control, so the reference can derive its PC from
  // the older registered instruction without changing either bank.
  pd_history_twin_pkg::inputs_t ref_inputs;
  logic is_conditional, selected_taken;
  assign is_conditional = (i.from_if_to_pd.raw_parcel[1:0] == 2'b01 &&
                           i.from_if_to_pd.raw_parcel[15:14] == 2'b11) ||
      (i.from_if_to_pd.raw_parcel[1:0] == 2'b11 &&
       i.from_if_to_pd.effective_instr[6:0] == riscv_pkg::OPC_BRANCH &&
       i.from_if_to_pd.effective_instr[14:13] != 2'b01);
  assign selected_taken = i.from_if_to_pd.tage_valid ? i.from_if_to_pd.tage_taken :
      (i.from_if_to_pd.btb_predicted_taken || i.from_if_to_pd.bp_dir_taken);
  always_comb begin
    ref_inputs = i;
    if (is_conditional && selected_taken != i.from_if_to_pd.btb_predicted_taken)
      ref_inputs.from_if_to_pd_2.sel_nop = 1'b1;
  end
  pd_history_reference reference (
      .i_clk,
      .i(ref_inputs),
      .o(ref_out),
      .state(ref_state)
  );
  pd_history_candidate candidate (
      .i_clk,
      .i,
      .o(new_out),
      .state(new_state)
  );

  riscv_pkg::from_pd_to_id_t expected_partner;
  always_comb begin
    expected_partner = ref_out.from_pd_to_id_2;
    if (ref_out.from_pd_to_id.btb_predicted_taken && !ref_out.from_pd_to_id_2.inject_nop)
      expected_partner.program_counter = ref_out.from_pd_to_id.btb_predicted_target;
  end

  // Only ITTAGE can redirect a fast-taken JALR. The frozen PD omits the
  // call's push in that case and its wrapper masks the unused link. Derive
  // both corrections independently from the reference redirect packet.
  riscv_pkg::from_pd_to_id_t redirect_packet;
  logic replay_call;
  logic [riscv_pkg::XLEN-1:0] replay_link;
  assign redirect_packet = ref_out.pd_redirect_slot2 ? ref_out.from_pd_to_id_2 :
                                                       ref_out.from_pd_to_id;
  assign replay_call = ref_out.pd_redirect && ref_out.pd_redirect_taken &&
      redirect_packet.btb_predicted_taken &&
      redirect_packet.instruction[6:0] == riscv_pkg::OPC_JALR &&
      (redirect_packet.instruction[11:7] == 5'd1 || redirect_packet.instruction[11:7] == 5'd5);
  assign replay_link = redirect_packet.program_counter +
      (redirect_packet.is_compressed ? riscv_pkg::PcIncrementCompressed :
                                       riscv_pkg::PcIncrement32bit);

  always @(posedge i_clk) begin
    started <= 1'b1;
    if (!started) begin
      // Corresponding unreset storage starts with the same arbitrary contents.
      assume (ref_state == new_state);
      assume (ref_out.pd_redirect == new_out.pd_redirect);
      assume (ref_out.from_pd_to_id == new_out.from_pd_to_id);
      assume (ref_out.from_pd_to_id_2 == new_out.from_pd_to_id_2);
    end else begin
      p_from_pd_to_id : assert (ref_out.from_pd_to_id == new_out.from_pd_to_id);
      p_from_pd_to_id_2 : assert (expected_partner == new_out.from_pd_to_id_2);
      p_pd_redirect : assert (ref_out.pd_redirect == new_out.pd_redirect);
      p_pd_redirect_taken : assert (ref_out.pd_redirect_taken == new_out.pd_redirect_taken);
      p_pd_redirect_target : assert (ref_out.pd_redirect_target == new_out.pd_redirect_target);
      p_pd_redirect_slot2 : assert (ref_out.pd_redirect_slot2 == new_out.pd_redirect_slot2);
      p_pd_redirect_ras_push :
      assert (new_out.pd_redirect_ras_push == (ref_out.pd_redirect_ras_push || replay_call));
      p_pd_redirect_ras_pop : assert (ref_out.pd_redirect_ras_pop == new_out.pd_redirect_ras_pop);
      p_pd_redirect_ras_link :
      assert (new_out.pd_redirect_ras_link ==
              (replay_call ? replay_link : ref_out.pd_redirect_ras_link));
      p_pd_backing_refresh : assert (ref_out.pd_backing_refresh == new_out.pd_backing_refresh);
      p_pd_backing_refresh_pc :
      assert (ref_out.pd_backing_refresh_pc == new_out.pd_backing_refresh_pc);
      p_lookup_hist : assert (ref_out.lookup_hist == new_out.lookup_hist);
      p_lookup_dir_hist : assert (ref_out.lookup_dir_hist == new_out.lookup_dir_hist);
      p_train_valid : assert (ref_out.train_valid == new_out.train_valid);
      p_train_lookup : assert (ref_out.train_lookup == new_out.train_lookup);
      p_train_bank : assert (ref_out.train_bank == new_out.train_bank);
      p_train_alt_taken : assert (ref_out.train_alt_taken == new_out.train_alt_taken);
      p_train_taken : assert (ref_out.train_taken == new_out.train_taken);
      p_train_mispredicted : assert (ref_out.train_mispredicted == new_out.train_mispredicted);
      p_itt_train_valid : assert (ref_out.itt_train_valid == new_out.itt_train_valid);
      p_itt_train_lookup : assert (ref_out.itt_train_lookup == new_out.itt_train_lookup);
      p_itt_train_bank : assert (ref_out.itt_train_bank == new_out.itt_train_bank);
      p_itt_train_target : assert (ref_out.itt_train_target == new_out.itt_train_target);
      p_itt_train_mispredicted :
      assert (ref_out.itt_train_mispredicted == new_out.itt_train_mispredicted);
      p_lookup_dir_fold : assert (ref_out.lookup_dir_fold == new_out.lookup_dir_fold);
      p_write_enable : assert (ref_out.write_enable == new_out.write_enable);
      p_write_index : assert (ref_out.write_index == new_out.write_index);
      p_read_index : assert (ref_out.read_index == new_out.read_index);
      p_write_data : assert (ref_out.write_data == new_out.write_data);
      p_state_pd_accept_q : assert (ref_state.pd_accept_q == new_state.pd_accept_q);
      p_state_pd_slot_valid_q : assert (ref_state.pd_slot_valid_q == new_state.pd_slot_valid_q);
      p_state_pd_slot_bank_q : assert (ref_state.pd_slot_bank_q == new_state.pd_slot_bank_q);
      p_state_pd_base_taken_q : assert (ref_state.pd_base_taken_q == new_state.pd_base_taken_q);
      p_state_pd_lookup_q : assert (ref_state.pd_lookup_q == new_state.pd_lookup_q);
      p_state_pd_lookup_2_q : assert (ref_state.pd_lookup_2_q == new_state.pd_lookup_2_q);
      p_state_pd_itt_lookup_q : assert (ref_state.pd_itt_lookup_q == new_state.pd_itt_lookup_q);
      p_state_pd_itt_lookup_2_q :
      assert (ref_state.pd_itt_lookup_2_q == new_state.pd_itt_lookup_2_q);
      p_state_pd_lookup_hist_q : assert (ref_state.pd_lookup_hist_q == new_state.pd_lookup_hist_q);
      p_state_ftq_write_ptr : assert (ref_state.ftq_write_ptr == new_state.ftq_write_ptr);
      p_state_ftq_dispatch_ptr : assert (ref_state.ftq_dispatch_ptr == new_state.ftq_dispatch_ptr);
      p_state_ftq_commit_ptr : assert (ref_state.ftq_commit_ptr == new_state.ftq_commit_ptr);
      p_state_alloc_cond_branch_q :
      assert (ref_state.alloc_cond_branch_q == new_state.alloc_cond_branch_q);
      p_state_alloc_tag_q : assert (ref_state.alloc_tag_q == new_state.alloc_tag_q);
      p_state_hist_q : assert (ref_state.hist_q == new_state.hist_q);
      p_state_retired_hist : assert (ref_state.retired_hist == new_state.retired_hist);
      p_state_dir_hist_q : assert (ref_state.dir_hist_q == new_state.dir_hist_q);
      p_state_retired_dir_hist : assert (ref_state.retired_dir_hist == new_state.retired_dir_hist);
      p_state_pd_hist_q : assert (ref_state.pd_hist_q == new_state.pd_hist_q);
      p_state_early_hist_q : assert (ref_state.early_hist_q == new_state.early_hist_q);
      p_state_early_dir_hist_q : assert (ref_state.early_dir_hist_q == new_state.early_dir_hist_q);
      p_state_early_q : assert (ref_state.early_q == new_state.early_q);
      p_state_early_taken_q : assert (ref_state.early_taken_q == new_state.early_taken_q);
      p_state_early_dir_bit_q : assert (ref_state.early_dir_bit_q == new_state.early_dir_bit_q);
      p_state_held_valid : assert (ref_state.held_valid == new_state.held_valid);
      p_state_held_idx : assert (ref_state.held_idx == new_state.held_idx);
      p_state_held_taken : assert (ref_state.held_taken == new_state.held_taken);
      p_state_held_mispredicted :
      assert (ref_state.held_mispredicted == new_state.held_mispredicted);
      p_state_held_target : assert (ref_state.held_target == new_state.held_target);
      p_state_tag_indices : assert (ref_state.tag_indices == new_state.tag_indices);
      p_state_accepted_cond : assert (ref_state.accepted_cond == new_state.accepted_cond);
      p_state_accepted_jalr : assert (ref_state.accepted_jalr == new_state.accepted_jalr);
      p_state_accepted_itt_valid :
      assert (ref_state.accepted_itt_valid == new_state.accepted_itt_valid);
      p_state_accepted_cf : assert (ref_state.accepted_cf == new_state.accepted_cf);
      p_state_accepted_taken : assert (ref_state.accepted_taken == new_state.accepted_taken);
      p_state_spec_fold : assert (ref_state.spec_fold == new_state.spec_fold);
      p_state_retired_fold : assert (ref_state.retired_fold == new_state.retired_fold);
      p_state_early_fold : assert (ref_state.early_fold == new_state.early_fold);
      c_redirect : cover (ref_out.pd_redirect);
      c_slot1_call_replay : cover (replay_call && !ref_out.pd_redirect_slot2);
      c_slot2_call_replay : cover (replay_call && ref_out.pd_redirect_slot2);
      c_train : cover (ref_out.train_valid);
      c_indirect_train : cover (ref_out.itt_train_valid);
      c_write : cover (ref_out.write_enable[0]);
    end
  end

  // The reference leaves a return that neither BTB predicted to execute, and a
  // candidate with COLD_RETURN set redirects it. Its tasks exclude each trace
  // with such a return and compare every output on the others. In slot 2 they
  // exclude the bits of a bubble too: those bits can choose the history bit of
  // a slot-1 jump that nothing predicted, which the jump's recovery replaces.
  if (COLD_RETURN) begin : gen_cold_return
    logic [1:0] cold_return;
    for (genvar s = 0; s < 2; s++) begin : gen_slot
      riscv_pkg::from_if_to_pd_t packet;
      logic [31:0] word;
      assign packet = (s == 0) ? i.from_if_to_pd : i.from_if_to_pd_2;
      // PD takes the source fields from their predecoded copies, and the other
      // bits of a compressed slot 1 from its expansion.
      always_comb begin
        word = packet.effective_instr;
        if (s == 0 && packet.raw_parcel[1:0] != 2'b11) begin
          word[31:25] = packet.rvc_extra_predecoded[21:15];
          word[14:0]  = packet.rvc_extra_predecoded[14:0];
        end
        word[24:15] = {
          packet.bits24_20_predecoded,
          packet.rs1_rest_predecoded[2:1],
          packet.source_hot_predecoded[1:0],
          packet.rs1_rest_predecoded[0]
        };
      end
      assign cold_return[s] = (s == 1 || (!packet.sel_nop && !packet.fetch_fault)) &&
          !packet.btb_predicted_taken && !i.backing_hit[s] &&
          (i.from_if_to_pd.ras_checkpoint_valid_count != '0) &&
          (word[31:12] == {12'd0, 5'd1, 3'b000}) &&
          ((word[11:7] == 5'd0) || (word[11:7] == 5'd5)) && (word[6:0] == riscv_pkg::OPC_JALR);
    end
    always @(posedge i_clk) begin
      a_no_cold_return : assume (cold_return == 2'b00);
      if (started) c_return : cover (ref_out.pd_redirect_ras_pop);
    end
  end

  // The reference never reads slot 2's bimodal bit. A candidate with
  // SLOT2_BIMODAL set redirects a slot-2 conditional branch that only this bit
  // predicts taken. The switch-on tasks exclude that packet and check that
  // nothing else differs. The cover shows that they keep the same branch with a
  // tag hit.
  if (SLOT2_BIMODAL) begin : gen_slot2_bimodal
    logic bimodal_branch;
    assign bimodal_branch = !i.from_if_to_pd_2.sel_nop && !i.from_if_to_pd_2.fetch_fault &&
        i.from_if_to_pd_2.is_cond_branch && i.from_if_to_pd_2.bp_dir_taken &&
        !i.from_if_to_pd_2.btb_predicted_taken;
    always @(posedge i_clk) begin
      a_no_untagged_bimodal : assume (!bimodal_branch || i.from_if_to_pd_2.tage_valid);
      if (started) c_tagged_bimodal : cover (bimodal_branch && i.from_if_to_pd_2.tage_valid);
    end
  end
endmodule

// Filled with the independently elaborated designs by the proof script.
(* blackbox *)
module pd_history_reference (
    input logic i_clk,
    input pd_history_twin_pkg::inputs_t i,
    output pd_history_twin_pkg::outputs_t o,
    output pd_history_twin_pkg::state_t state
);
endmodule

(* blackbox *) module pd_history_candidate (
    input logic i_clk,
    input pd_history_twin_pkg::inputs_t i,
    output pd_history_twin_pkg::outputs_t o,
    output pd_history_twin_pkg::state_t state
);
endmodule
