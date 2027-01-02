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

// The provider proof ends at this accept. Leave inactive pins free, even
// when they share a cycle with a real parcel. Check both the queue view and
// what PD actually registers, including a hold across pipeline stalls.
module fetch_parcel_delivery (
    input logic i_clk,
    input logic i_rst,
    input riscv_pkg::from_pd_to_id_t first,
    input riscv_pkg::from_pd_to_id_t second
);
  `include "fetch_window_contract.svh"

  logic started = 0;
  wire accept = if_stage.f1_accept || if_stage.f1_collapsed_accept;
  wire [4:0] count = if_stage.u_parcel_queue.count_q;
  wire [31:0] raw1 = {if_stage.view1.parcel, if_stage.view0.parcel};
  wire [31:0] raw2 = raw1[1:0] != 2'b11 ? {if_stage.view2.parcel, if_stage.view1.parcel} :
      {if_stage.view3.parcel, if_stage.view2.parcel};
  // Pair classes are local to the starting halfword. Check the actual queue
  // control copies as well as the selected parcel payload.
  localparam int Width = riscv_pkg::ImemSidebandWidth;
  wire [Width-1:0] sb1 = riscv_pkg::imem_make_sideband(raw1);
  wire [Width-1:0] sb2 = riscv_pkg::imem_make_sideband(raw2);
  wire [4:0] ctl2 = raw1[1:0] == 2'b11 ? if_stage.q_view_ctl[2] : if_stage.q_view_ctl[1];
  wire control1 = sb1[riscv_pkg::ImemSbIsControlLo];
  wire control2 = sb2[riscv_pkg::ImemSbIsControlLo];
  // Only a conditional or a validated linkless transfer can lead a
  // control pair. The second instruction must be a non-control.
  wire allow = sb1[riscv_pkg::ImemSbAllowsSlot2AfterLo];
  wire branch1 = riscv_pkg::PairBranchFallthrough && sb1[riscv_pkg::ImemSbCondBranchLo];
  wire linkless = riscv_pkg::PairBranchFallthrough && if_stage.s1_p.btb_taken &&
      (raw1[11:0] == 12'h06f || {raw1[15:13], raw1[1:0]} == 5'b10101 ||
       raw1[15:0] == 16'h8082 || raw1 == 32'h8067);
  wire start_ok = sb2[riscv_pkg::ImemSbSlot2StartValidLo];
  wire nonctrl_ok = sb2[riscv_pkg::ImemSbSlot2StartNonctrlLo];
  logic [31:0] saved1, saved2;
  logic clean1, clean2;

  function automatic logic packet_ok(input riscv_pkg::from_pd_to_id_t packet,
                                     input logic [31:0] raw);
    logic compressed;
    logic [32:0] expected;
    compressed = raw[1:0] != 2'b11;
    expected = compressed ? riscv_pkg::imem_rvc_expand(raw[15:0]) : {1'b0, raw};
    packet_ok = packet.raw_parcel == raw[15:0] && packet.is_compressed == compressed &&
        {packet.illegal_instruction, packet.instruction} == expected;
  endfunction

  // A stalled fetch can hold the two PCs indefinitely. Prove agreement
  // at the translation input from the first reset edge onward.
  always_comb begin
    if (started) p_translation_pc : assert (if_stage.u_immu.i_pc == if_stage.pc);
  end

  always @(posedge i_clk) begin
    started <= 1;
    if (!started) a_reset : assume (i_rst);
    if (!if_stage.i_pipeline_ctrl.stall) begin
      saved1 <= raw1;
      saved2 <= raw2;
      clean1 <= if_stage.s1_valid && !if_stage.s1_fault;
      clean2 <= if_stage.s2_valid && !if_stage.s2_fault;
    end
    if (started && !i_rst) begin
      if (accept) begin
        a_coherent_window :
        assume (coherent_fetch_window(
            if_stage.i_instr,
            if_stage.i_instr_sideband,
            if_stage.f1_fault0_eff,
            if_stage.f1_short_win,
            if_stage.f1_is_span_tail,
            if_stage.i_instr_word1_ready,
            if_stage.i_instr_fault1
        ));
        p_push_width :
        assert (if_stage.f1_push_count > 0 &&
                if_stage.f1_push_count <= (if_stage.f1_is_span_tail ? 1 :
                  (if_stage.f1_short_win ? 2 : 4) - if_stage.f1_start_off));
      end
      p_flush : assert (!cpu_ooo.flush_pipeline || if_stage.pqueue_flush);
      p_live_push : assert (accept == (if_stage.f1_push_valid && !if_stage.pqueue_flush));
      if (if_stage.s1_valid && !if_stage.s1_fault) begin
        p_first_length : assert (if_stage.s1_comp == (raw1[1:0] != 2'b11));
        p_first_pair :
        assert (if_stage.s1_p.is_control == control1 && if_stage.q_view_ctl[0][4] == control1 &&
                if_stage.q_view_ctl[0][1] == if_stage.s1_p.allows_slot2_after &&
                (!allow || if_stage.s1_p.allows_slot2_after) &&
                (!if_stage.s1_p.allows_slot2_after || allow ||
                 branch1 || linkless));
      end
      if (if_stage.s2_valid) begin
        p_second_pair :
        assert (if_stage.s1_p.allows_slot2_after && start_ok &&
                (control2 ? !control1 : nonctrl_ok) && if_stage.s2_p.is_control == control2 &&
                if_stage.s2_p.slot2_start_nonctrl == nonctrl_ok && ctl2[4] == control2 &&
                ctl2[0] == nonctrl_ok);
        p_taken_prefix :
        assert (!if_stage.s1_btb_taken ||
                ((branch1 || linkless) && !control2 && !if_stage.s2_btb_taken &&
                 count >= (if_stage.s1_comp ? 1 : 2) &&
                 if_stage.s2_uses_meta1 && !if_stage.s2_p.hw_in_win[1] &&
                 if_stage.s1_btb_target ==
                     {if_stage.s2_m.word0_pc, if_stage.s2_p.hw_in_win[0], 1'b0} &&
                 (if_stage.s1_comp ? if_stage.q_ring_last[0] :
                  (!if_stage.q_ring_last[0] && if_stage.q_ring_last[1]))));
        p_second_position :
        assert (if_stage.s1_valid && !if_stage.s1_fault && !if_stage.s2_fault &&
                if_stage.s2_p.parcel == raw2[15:0] && if_stage.s2_comp == (raw2[1:0] != 2'b11));
      end
      if (!first.inject_nop && !first.fetch_fault)
        p_first_packet : assert (clean1 && packet_ok(first, saved1));
      if (!second.inject_nop)
        p_second_packet :
        assert (clean2 && !second.fetch_fault && packet_ok(
            second, saved2
        ) && second.program_counter == (first.btb_predicted_taken ? first.btb_predicted_target :
                                        first.program_counter + (first.is_compressed ? 2 : 4)));

      c_direct : cover (count == 0 && accept && if_stage.s2_valid && if_stage.q_pop_count > 0);
      c_pop :
      cover (count != 0 && !accept && if_stage.s1_valid && !if_stage.s1_fault &&
             if_stage.q_pop_count > 0);
      c_mixed : cover (count != 0 && accept && if_stage.q_pop_count > count && if_stage.s2_valid);
      c_queued_jal :
      cover (count != 0 && if_stage.s2_valid && if_stage.q_pop_count > 0 &&
             if_stage.s2_instr[6:0] == riscv_pkg::OPC_JAL && !if_stage.s2_decomp_illegal);
      c_fault : cover (!first.inject_nop && first.fetch_fault);
      c_held : cover (!first.inject_nop && if_stage.i_pipeline_ctrl.stall);
      c_taken_pair :
      cover (!first.inject_nop && !second.inject_nop && first.btb_predicted_taken &&
             first.btb_predicted_target!=first.program_counter+4);
      c_target_jump :
      cover (!first.inject_nop && !second.inject_nop && first.btb_predicted_taken &&
             first.instruction[6:0] == riscv_pkg::OPC_JAL);
      c_target_return :
      cover (!first.inject_nop && !second.inject_nop && first.btb_predicted_taken &&
             first.instruction == 32'h8067);
      c_branch_pair :
      cover (!first.inject_nop && !second.inject_nop && riscv_pkg::imem_cond_branch(saved1[15:0]));
      c_legal_jal :
      cover (!second.inject_nop && second.is_compressed && !second.illegal_instruction &&
             second.instruction[11:0] == {5'b0, riscv_pkg::OPC_JAL});
      c_native_jal :
      cover (!second.inject_nop && !second.is_compressed && !second.illegal_instruction &&
             second.instruction[11:0] == {5'd17, riscv_pkg::OPC_JAL});
    end
  end
endmodule

bind if_stage fetch_parcel_delivery parcel_delivery (
    .i_clk,
    .i_rst (i_pipeline_ctrl.reset),
    .first (cpu_ooo.from_pd_to_id),
    .second(cpu_ooo.from_pd_to_id_2)
);
