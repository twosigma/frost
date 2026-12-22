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

// Check the assertions inside tage_history against packet and ROB producers.
// The two stages may see unrelated packets. Unused prediction and history
// payloads have no path to the FTQ write enable, owner or ROB tags.
module tage_history_owners_formal #(
    localparam int unsigned TagBits = riscv_pkg::ReorderBufferTagWidth
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_stall,
    input logic [1:0][31:0] i_instruction,
    input logic [1:0] i_bubble,
    input logic [1:0] i_fault,
    input logic [1:0][1:0] i_dispatch_class,
    input logic [1:0] i_dispatch,
    input logic [TagBits-1:0] i_head,
    input logic [TagBits:0] i_count,
    input logic [1:0] i_retire,
    input logic [1:0] i_commit_branch,
    input logic i_resolve,
    input logic [TagBits-1:0] i_resolve_tag,
    input logic i_flush_full
);
  localparam int unsigned Depth = riscv_pkg::ReorderBufferDepth;

  logic started = 1'b0;
  always_ff @(posedge i_clk) started <= 1'b1;
  wire rst = !started || i_rst;

  // Build IF packets from arbitrary native or compressed instructions.
  // Apply the fetch pairing rule to raw parcels, before PD decodes them.
  // A packet holds at most one control instruction. Behind a conditional
  // branch that the BTB does not predict taken, IF also offers the sequential
  // non-control instruction. This model never predicts from the BTB.
  riscv_pkg::from_if_to_pd_t [1:0] packet;
  riscv_pkg::pipeline_ctrl_t ctrl;
  logic [1:0] pd_cond, pd_jalr, pd_cf;
  logic redirect, early_q;
  wire first_control = i_instruction[0][1:0] == 2'b11 ? riscv_pkg::imem_native_control(
      i_instruction[0][6:0]
  ) : riscv_pkg::imem_compressed_control(
      i_instruction[0][15:0]
  );
  wire second_control = i_instruction[1][1:0] == 2'b11 ? riscv_pkg::imem_native_control(
      i_instruction[1][6:0]
  ) : riscv_pkg::imem_compressed_control(
      i_instruction[1][15:0]
  );
  wire fall_through = riscv_pkg::PairBranchFallthrough && riscv_pkg::imem_cond_branch(
      i_instruction[0][15:0]
  ) && !second_control;
  wire pair_blocked = first_control && !fall_through;
  for (genvar s = 0; s < 2; s++) begin : g_packet
    logic [31:0] expanded;
    logic compressed, illegal;
    rvc_decompressor decoder (
        .i_instr_compressed(i_instruction[s][15:0]),
        .o_instr_expanded(expanded),
        .o_is_compressed(compressed),
        .o_illegal(illegal)
    );
    wire [31:0] instr = compressed ? expanded : i_instruction[s];
    always_comb begin
      packet[s] = '0;
      packet[s].raw_parcel = i_instruction[s][15:0];
      packet[s].sel_compressed = compressed;
      packet[s].effective_instr = instr;
      packet[s].rvc_extra_predecoded = {illegal, expanded[31:25], expanded[14:0]};
      packet[s].decomp_illegal = compressed && illegal;
      packet[s].bits24_20_predecoded = instr[24:20];
      packet[s].source_hot_predecoded = {instr[21], instr[17:16]};
      packet[s].rs1_rest_predecoded = {instr[19:18], instr[15]};
      packet[s].is_cond_branch = s == 1 && instr[6:0] == riscv_pkg::OPC_BRANCH &&
          instr[14:13] != 2'b01;
      packet[s].sel_nop = i_bubble[s] || (s == 1 && (i_bubble[0] || pair_blocked));
      packet[s].fetch_fault = i_fault[s] || i_fault[0];
    end
  end
  always_comb begin
    ctrl = '0;
    ctrl.reset = rst;
    ctrl.stall = i_stall;
    ctrl.flush = i_flush_full || early_q;
  end
  wire pd_accept = !ctrl.stall && !ctrl.flush && !redirect;
  pd_stage pd (
      .i_clk,
      .i_pipeline_ctrl(ctrl),
      .i_from_if_to_pd(packet[0]),
      .i_from_if_to_pd_2(packet[1]),
      .i_backing_hit('0),
      .i_backing_compressed('0),
      .i_backing_return('0),
      .i_backing_target('0),
      .i_backing_slot2_return_by_size('0),
      .i_backing_slot2_target_by_size('0),
      .i_itt_hit('0),
      .i_itt_target('0),
      .o_pd_redirect(redirect),
      .o_q_cond_branch(pd_cond),
      .o_q_jalr(pd_jalr),
      .o_q_cf(pd_cf)
  );

  // Sample an arbitrary pre-edge circular ROB window each cycle. There is
  // no constraint across windows. Dispatch uses the old free space, even
  // when the same edge retires the head pair. It pairs behind a slot-1 branch
  // only if that branch is conditional and slot 2 is not control flow, but
  // the unaccepted slot's decode can still name a branch.
  wire [TagBits:0] count = i_count > Depth ? (TagBits + 1)'(Depth) : i_count;
  wire [TagBits-1:0] tail = i_head + count[TagBits-1:0];
  riscv_pkg::reorder_buffer_alloc_req_t [1:0] req;
  branch_dispatch_formal producer (
      .i_clk,
      .i_rst(rst),
      .i_valid(i_dispatch),
      .i_class(i_dispatch_class),
      .i_tail(tail),
      .i_count(count),
      .i_flush('0),
      .i_hold(early_q),
      .i_kill(i_flush_full),
      .i_checkpoint_available(1'b1),
      .i_checkpoint_alloc_id('0),
      .o_req(req)
  );
  logic [1:0] alloc_cond, alloc_jalr, alloc_jal;
  for (genvar s = 0; s < 2; s++) begin : g_decode
    assign alloc_cond[s] = req[s].is_branch && !req[s].is_jal && !req[s].is_jalr;
    assign alloc_jalr[s] = req[s].is_branch && req[s].is_jalr;
    assign alloc_jal[s]  = req[s].is_branch && req[s].is_jal;
  end
  wire fire = req[0].alloc_valid && count < Depth;
  wire pair = req[1].alloc_valid && count < Depth - 1;
  wire retire = !ctrl.flush && i_retire[0] && count != 0;
  wire retire_pair = retire && i_retire[1] && count >= 2;
  wire [TagBits-1:0] age = i_resolve_tag - i_head;
  wire resolve = !ctrl.flush && i_resolve && {1'b0, age} < count &&
      !(retire && age == 0) && !(retire_pair && age == 1);

  // cpu_ooo registers allocation strobes alongside tage_history's tag and
  // class capture. Early recovery and both commit lanes also arrive one
  // edge after resolution and retirement from the pre-edge window.
  // The RAW check applies even to non-branch retirement. The branch
  // flags let the witnesses also exercise the FTQ read addresses.
  logic [1:0] alloc_q, commit_q, commit_branch_q;
  logic [1:0][TagBits-1:0] commit_tag_q;
  logic [TagBits-1:0] early_tag_q;
  always_ff @(posedge i_clk) begin
    alloc_q <= rst ? '0 : {pair, fire};
    commit_q <= rst ? '0 : {retire_pair, retire};
    commit_branch_q <= i_commit_branch;
    commit_tag_q <= {i_head + 1'b1, i_head};
    early_q <= !rst && resolve;
    early_tag_q <= i_resolve_tag;
  end

  tage_history dut (
      .i_clk,
      .i_rst(rst),
      .i_hist_push('0),
      .i_hist_restore_arm('0),
      .i_fetch_pc_path_bits('0),
      .i_pd_accept(pd_accept),
      .i_tage_slot_valid('0),
      .i_tage_slot_lookup('0),
      .i_tage_slot_lookup_2('0),
      .i_tage_slot_bank('0),
      .i_base_taken('0),
      .i_tage_lookup_hist('0),
      .i_itt_slot_lookup('0),
      .i_itt_slot_lookup_2('0),
      .i_pd_q_cond_branch(pd_cond),
      .i_pd_q_jalr(pd_jalr),
      .i_pd_q_itt_eligible('0),
      .i_pd_q_cf(pd_cf),
      .i_pd_q_pred_taken('0),
      .i_pd_redirect_taken('0),
      .i_early_active(early_q),
      .i_early_tag(early_tag_q),
      .i_early_taken('0),
      .i_early_dir_bit('0),
      .i_flush_full,
      .i_alloc_tag({tail + 1'b1, tail}),
      .i_alloc_cond_branch(alloc_cond),
      .i_alloc_jalr(alloc_jalr),
      .i_alloc_jal(alloc_jal),
      .i_alloc_q(alloc_q),
      .i_commit_valid(commit_q),
      .i_commit_tag(commit_tag_q),
      .i_commit_cond_branch(commit_branch_q),
      .i_commit_taken_cf('0),
      .i_commit_taken('0),
      .i_commit_mispredicted('0),
      .i_commit_target_bits('0),
      .i_commit_jalr('0),
      .i_commit_jal('0),
      .i_commit_cf(commit_branch_q),
      .i_commit_target('0)
  );

  // Mirror the simulation assertions on the instance, including its
  // registered class and selected write tag. The first edge drives reset.
  always @(posedge i_clk) begin
    if (started && !rst && dut.alloc_branch) begin
      p_early_read_after_index_write :
      assert (!dut.i_early_active || dut.alloc_branch_tag != dut.i_early_tag);
      p_commit_read_after_index_write :
      assert (!(dut.i_commit_valid[0] && dut.alloc_branch_tag == dut.i_commit_tag[0]) &&
              !(dut.i_commit_valid[1] && dut.alloc_branch_tag == dut.i_commit_tag[1]));
    end
    // PD and dispatch each see at most one entry owner (conditional branch,
    // JALR or JAL) per packet, so both pointers advance by at most one.
    if (started && !rst) begin
      if (dut.pd_accept_q)
        p_pd_one_entry_owner :
        assert ($countones({dut.i_pd_q_cond_branch, dut.i_pd_q_jalr, dut.pd_q_jal}) <= 1);
      p_alloc_one_entry_owner : assert ($countones(dut.alloc_cond_branch_q & dut.i_alloc_q) <= 1);
    end
  end

  // Check the selected writer as well as the four RTL assertions. A
  // disabled write or a stale tag must fail even without a read collision.
  always_ff @(posedge i_clk) begin
    if (!rst && !$past(rst)) begin
      p_pd_write : assert (dut.pd_entry_pending == ($past(pd_accept) && |pd_cf));
      if (dut.pd_entry_pending) begin
        p_pd_slot : assert (dut.pd_branch_slot == pd_cf[1]);
        c_pd_first : cover (pd_cond[0]);
        c_pd_second : cover (pd_jalr[1]);
        c_pd_jal : cover (|dut.pd_q_jal);
        c_pd_fall_through : cover (pd_cond[0] && $past(!packet[1].sel_nop));
      end
      p_writer :
      assert (dut.alloc_branch == $past((fire && req[0].is_branch) || (pair && req[1].is_branch)));
      if (dut.alloc_branch) begin
        p_write_tag :
        assert (dut.alloc_branch_tag == $past(
            fire && req[0].is_branch ? tail : tail + TagBits'(1)
        ));
        c_alloc_first : cover (alloc_q == 1 && $past(alloc_jal[0]));
        c_alloc_second : cover (&alloc_q && $past(alloc_jalr[1]));
        c_alloc_fall_through : cover (&alloc_q && $past(alloc_cond[0]));
        c_early_read : cover (early_q && early_tag_q != dut.alloc_branch_tag);
        c_commit_first :
        cover (commit_q == 1 && dut.commit_entry[0] && commit_tag_q[0] != dut.alloc_branch_tag);
        c_commit_second : cover (dut.commit_entry[1] && commit_tag_q[1] != dut.alloc_branch_tag);
        c_wrap :
        cover (early_q && &dut.commit_entry && &alloc_q && $past(
            req[1].is_branch
        ) && dut.alloc_branch_tag == 0);
        c_nonbranch : cover (&commit_q && !(|dut.commit_entry));
      end
    end
  end
endmodule
