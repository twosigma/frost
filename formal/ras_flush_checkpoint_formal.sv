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

// Track one arbitrary ROB tag and one arbitrary retired-stack entry from reset:
//   1. A full flush with a live, non-squashed ROB head restores that tag's
//      latest dispatch snapshot with push/pop replay cleared.
//   2. A full flush with no live head (or after a trap squashing a committing
//      head) restores the architectural retired return stack updated in program
//      order across both commit slots, suppressing any freed-checkpoint restore
//      or push/pop replay on i_recovery.
//   3. Outside a full flush, i_recovery passes through unchanged.
module ras_flush_checkpoint_formal #(
    localparam int unsigned TagBits = riscv_pkg::ReorderBufferTagWidth,
    localparam int unsigned RasDepth = riscv_pkg::RasDepth,
    localparam int unsigned RasPtrBits = riscv_pkg::RasPtrBits,
    localparam int unsigned SnapshotBits = riscv_pkg::XLEN + 2 * RasPtrBits + 1
) (
    input logic i_clk,
    input logic i_reset,
    input logic [1:0] i_allocate,
    input logic [TagBits-1:0] i_first_tag,
    i_watch_tag,
    i_head_tag,
    input logic [1:0][SnapshotBits-1:0] i_snapshot,
    input logic [1:0] i_commit_valid,
    input logic [1:0] i_commit_push,
    input logic [1:0] i_commit_pop,
    input logic [1:0][riscv_pkg::XLEN-1:0] i_commit_link,
    input logic [RasPtrBits-1:0] i_watch_ret_idx,
    input logic i_full_flush,
    i_head_valid,
    i_squashed_trap_commit,
    input riscv_pkg::from_ex_comb_t i_recovery
);
  logic [1:0][TagBits-1:0] tag;
  assign tag[0] = i_first_tag;
  assign tag[1] = i_first_tag + 1'b1;
  wire restore_head = i_full_flush && i_head_valid && !i_squashed_trap_commit;
  riscv_pkg::from_ex_comb_t recovery;

  ras_flush_checkpoint dut (
      .i_clk,
      .i_rst(i_reset),
      .i_allocate,
      .i_alloc_tag(tag),
      .i_snapshot,
      .i_commit_valid,
      .i_commit_push,
      .i_commit_pop,
      .i_commit_link,
      .i_flush_all(i_full_flush),
      .i_restore_head(restore_head),
      .i_head_tag,
      .i_recovery,
      .o_recovery(recovery)
  );

  // Reference single-slot RAS step matching return_address_stack.sv.
  function automatic logic [2*RasPtrBits:0] ref_ras_step(input logic [RasPtrBits-1:0] from_tos,
                                                         input logic [RasPtrBits:0] from_vc,
                                                         input logic pop, input logic push);
    logic [RasPtrBits-1:0] next_tos;
    logic [  RasPtrBits:0] next_vc;
    next_tos = from_tos;
    next_vc  = from_vc;
    case ({
      pop, push
    })
      2'b10: begin  // pop
        if (from_vc != '0) begin
          next_tos = from_tos - RasPtrBits'(1);
          next_vc  = from_vc - (RasPtrBits + 1)'(1);
        end
      end
      2'b01: begin  // push
        next_tos = from_tos + RasPtrBits'(1);
        next_vc  = (from_vc == RasDepth[RasPtrBits:0]) ? from_vc : from_vc + (RasPtrBits + 1)'(1);
      end
      default: ;  // none or swap
    endcase
    ref_ras_step = {next_tos, next_vc};
  endfunction

  logic seen_reset = 0;
  logic known = 0;
  logic [TagBits-1:0] watch_tag;
  logic [SnapshotBits-1:0] reference;
  logic from_second, wrapped;

  logic [RasPtrBits-1:0] watch_ret_idx;
  logic [RasPtrBits-1:0] ref_ret_tos = '0;
  logic [RasPtrBits:0] ref_ret_vc = '0;
  logic ref_ret_entry_known = 0;
  logic [riscv_pkg::XLEN-1:0] ref_ret_entry;

  // Two-slot sequential reference model for the retired RAS.
  logic [RasPtrBits-1:0] step0_tos, step1_tos;
  logic [RasPtrBits:0] step0_vc, step1_vc;
  logic slot0_push, slot0_pop, slot0_writes;
  logic slot1_push, slot1_pop, slot1_writes;
  always_comb begin
    slot0_push = i_commit_valid[0] && i_commit_push[0];
    slot0_pop = i_commit_valid[0] && i_commit_pop[0];
    {step0_tos, step0_vc} = ref_ras_step(ref_ret_tos, ref_ret_vc, slot0_pop, slot0_push);
    slot0_writes = slot0_push && (!slot0_pop || (ref_ret_vc != '0));

    slot1_push = i_commit_valid[1] && i_commit_push[1];
    slot1_pop = i_commit_valid[1] && i_commit_pop[1];
    {step1_tos, step1_vc} = ref_ras_step(step0_tos, step0_vc, slot1_pop, slot1_push);
    slot1_writes = slot1_push && (!slot1_pop || (step0_vc != '0));
  end

  // Cover-tracking flags for dual-slot sequences.
  logic [1:0] last_dual_kind;
  always_ff @(posedge i_clk) begin
    if (i_reset) begin
      if (!seen_reset) begin
        watch_tag     <= i_watch_tag;
        watch_ret_idx <= i_watch_ret_idx;
      end
      seen_reset          <= 1;
      known               <= 0;
      ref_ret_tos         <= '0;
      ref_ret_vc          <= '0;
      ref_ret_entry_known <= 0;
      last_dual_kind      <= 2'd0;
    end else if (seen_reset) begin
      if (i_allocate[0] && tag[0] == watch_tag) begin
        reference   <= i_snapshot[0];
        known       <= 1;
        from_second <= 0;
        wrapped     <= 0;
      end else if (i_allocate[1] && tag[1] == watch_tag) begin
        reference   <= i_snapshot[1];
        known       <= 1;
        from_second <= 1;
        wrapped     <= &i_first_tag;
      end

      ref_ret_tos <= step1_tos;
      ref_ret_vc  <= step1_vc;
      if (slot1_writes && (step1_tos == watch_ret_idx)) begin
        ref_ret_entry       <= i_commit_link[1];
        ref_ret_entry_known <= 1;
      end else if (slot0_writes && (step0_tos == watch_ret_idx)) begin
        ref_ret_entry       <= i_commit_link[0];
        ref_ret_entry_known <= 1;
      end

      // Tag interesting dual-slot patterns for reachability covers.
      if (slot0_push && !slot0_pop && slot1_push && slot1_pop) last_dual_kind <= 2'd1;  // push+swap
      else if (slot0_push && slot0_pop && (ref_ret_vc != '0) && slot1_push && !slot1_pop)
        last_dual_kind <= 2'd2;  // swap+push
      else if (slot0_pop && !slot0_push && (ref_ret_vc != '0) && slot1_push && !slot1_pop)
        last_dual_kind <= 2'd3;  // pop+push
      else last_dual_kind <= 2'd0;
    end
  end

  // Induction must relate both RAM arrays and retired pointers to the reference
  // state even before a flush.
  wire [SnapshotBits-1:0] even_row = dut.gen_bank[0].u_snapshot.ram[watch_tag[TagBits-1:1]];
  wire [SnapshotBits-1:0] odd_row = dut.gen_bank[1].u_snapshot.ram[watch_tag[TagBits-1:1]];
  wire [riscv_pkg::XLEN-1:0] ret_even_row =
      dut.gen_ret_bank[0].u_ret_stack.ram[watch_ret_idx[RasPtrBits-1:1]];
  wire [riscv_pkg::XLEN-1:0] ret_odd_row =
      dut.gen_ret_bank[1].u_ret_stack.ram[watch_ret_idx[RasPtrBits-1:1]];
  always_comb begin
    p_initialized : assert (!known || seen_reset);
    p_ret_known_init : assert (!ref_ret_entry_known || seen_reset);
    if (known) p_stored_checkpoint : assert ((watch_tag[0] ? odd_row : even_row) == reference);
    if (seen_reset) begin
      p_ret_ptrs :
      assert (dut.ret_tos == ref_ret_tos && dut.ret_valid_count == ref_ret_vc &&
              ref_ret_vc <= RasDepth[RasPtrBits:0]);
      if (ref_ret_entry_known) begin
        p_stored_ret_entry :
        assert ((watch_ret_idx[0] ? ret_odd_row : ret_even_row) == ref_ret_entry);
      end
    end
  end

  riscv_pkg::from_ex_comb_t expected;
  logic [riscv_pkg::XLEN-1:0] expected_ret_top;
  logic retired_top_checked;
  always_comb begin
    expected_ret_top = (ref_ret_vc != '0) ? ref_ret_entry : '0;
    retired_top_checked = seen_reset &&
        ((ref_ret_vc == '0) || (ref_ret_entry_known && (ref_ret_tos == watch_ret_idx)));
    expected = i_recovery;
    if (i_full_flush) begin
      expected.ras_misprediction = 1'b1;
      expected.ras_push_after_restore = 1'b0;
      expected.ras_pop_after_restore = 1'b0;
      if (restore_head) begin
        {expected.ras_restore_tos, expected.ras_restore_valid_count, expected.ras_restore_top} =
            reference;
      end else begin
        {expected.ras_restore_tos, expected.ras_restore_valid_count, expected.ras_restore_top} = {
          ref_ret_tos, ref_ret_vc, expected_ret_top
        };
      end
    end

    // Always verify freed-checkpoint suppression and replay clearing on every
    // full flush (and exact retired pointer/count whenever reset has occurred).
    if (i_full_flush) begin
      p_flush_suppresses_replay :
      assert (recovery.ras_misprediction && !recovery.ras_push_after_restore &&
              !recovery.ras_pop_after_restore);
      if (!restore_head && seen_reset) begin
        p_empty_rob_ptrs :
        assert (recovery.ras_restore_tos == ref_ret_tos &&
                recovery.ras_restore_valid_count == ref_ret_vc &&
                ((ref_ret_vc != '0) || (recovery.ras_restore_top == '0)));
      end
    end

    // Full bit-for-bit bus equivalence whenever the selected snapshot is tracked
    // (or outside a full flush).
    if (!i_full_flush ||
        (restore_head && known && i_head_tag == watch_tag) ||
        (!restore_head && retired_top_checked)) begin
      p_recovery_bus : assert (recovery == expected);
    end
  end

  always @(posedge i_clk) begin
    if (seen_reset && !i_reset && known && i_head_tag == watch_tag && restore_head) begin
      c_first_even : cover (!from_second && !watch_tag[0] && reference[riscv_pkg::XLEN-1]);
      c_first_odd : cover (!from_second && watch_tag[0] && reference[riscv_pkg::XLEN-1]);
      c_second_even : cover (from_second && !watch_tag[0] && reference[riscv_pkg::XLEN-1]);
      c_second_odd : cover (from_second && watch_tag[0] && reference[riscv_pkg::XLEN-1]);
      c_wrap_replay : cover (wrapped && (&reference) && i_recovery.ras_push_after_restore);
    end
    if (seen_reset && !i_reset && i_full_flush && !restore_head) begin
      c_empty_rob_restore_empty : cover (!i_head_valid && ref_ret_vc == '0);
      c_empty_rob_restore_nonempty :
      cover (!i_head_valid && ref_ret_vc != '0 && ref_ret_entry_known &&
             ref_ret_tos == watch_ret_idx && ref_ret_entry[riscv_pkg::XLEN-1]);
      c_suppress_freed_ckpt_empty_rob :
      cover (!i_head_valid && i_recovery.ras_misprediction && i_recovery.ras_push_after_restore &&
             i_recovery.ras_pop_after_restore && (i_recovery.ras_restore_tos != ref_ret_tos) &&
             ref_ret_vc != '0 && ref_ret_entry_known && ref_ret_tos == watch_ret_idx);
      c_squashed_trap_commit_fallback :
      cover (i_head_valid && i_squashed_trap_commit && i_recovery.ras_misprediction &&
             i_recovery.ras_push_after_restore && ref_ret_vc != '0 && ref_ret_entry_known &&
             ref_ret_tos == watch_ret_idx);
      c_dual_push_swap_restore :
      cover (last_dual_kind == 2'd1 && ref_ret_entry_known && ref_ret_tos == watch_ret_idx &&
             ref_ret_entry[riscv_pkg::XLEN-1]);
      c_dual_swap_push_restore :
      cover (last_dual_kind == 2'd2 && ref_ret_entry_known && ref_ret_tos == watch_ret_idx &&
             ref_ret_entry[riscv_pkg::XLEN-1]);
      c_dual_pop_push_restore :
      cover (last_dual_kind == 2'd3 && ref_ret_entry_known && ref_ret_tos == watch_ret_idx &&
             ref_ret_entry[riscv_pkg::XLEN-1]);
    end
    if (seen_reset && !i_reset) begin
      // 15 entries (tos=15) + dual push wraps tos 15->0->1 and saturates count at 16.
      c_dual_push_wrap_full :
      cover (slot0_push && !slot0_pop && slot1_push && !slot1_pop &&
             ref_ret_vc == (RasDepth[RasPtrBits:0] - (RasPtrBits + 1)'(1)) && (&ref_ret_tos));
    end
  end
endmodule : ras_flush_checkpoint_formal
