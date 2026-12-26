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

// Compare a local MUL grant or constant-idle MUL/MEM adapter with the actual
// arbiter-granted stateful adapter. The two highest priorities always fit
// on the two-lane bus unless full flush discards the result.
// The reference includes arbitrary competing and injected completions; all
// flush controls, tags, and input payloads are free. Only an initial reset
// is assumed. The adapters must match on every completion bit (even invalid
// payloads) and pending state, and neither adapter may ever hold a result.
// Both wrapper instances leave the unqualified o_held_value output unused.
module mul_adapter_grant #(
    parameter bit MEM_SLOT = 1'b0,
    parameter bit ALWAYS_GRANTED = 1'b0
) (
    input logic i_clk
);
  (* anyseq *) logic rst_n, flush, flush_en;
  (* anyseq *) riscv_pkg::fu_complete_t
      incoming, injected, alu, mul, mem, div_req, fp_add, fp_mul, fp_div, alu2;
  (* anyseq *) logic [riscv_pkg::ReorderBufferTagWidth-1:0] flush_tag, head_tag;
  localparam int Slot = MEM_SLOT ? riscv_pkg::FU_MEM : riscv_pkg::FU_MUL;
  riscv_pkg::fu_complete_t reference_out, direct_out, arb_selected, arb_mul, arb_mem;
  logic reference_pending, direct_pending;
  logic [riscv_pkg::NumFus-1:0] grants;
  assign arb_selected = reference_out.valid ? reference_out : injected;
  assign arb_mul = MEM_SLOT ? mul : arb_selected;
  assign arb_mem = MEM_SLOT ? arb_selected : mem;

  fu_cdb_adapter #(
      .ALLOW_GRANT_REFILL(1'b0)
  ) reference_adapter (
      .i_clk(i_clk),
      .i_rst_n(rst_n),
      .i_fu_result(incoming),
      .i_fu_result_younger(1'b0),
      .o_fu_complete(reference_out),
      .i_grant(grants[Slot]),
      .o_held_value(),
      .o_result_pending(reference_pending),
      .o_result_full(),
      .i_flush(flush),
      .i_flush_en(flush_en),
      .i_flush_tag(flush_tag),
      .i_rob_head_tag(head_tag)
  );
`ifdef ADAPTER_AGE_PROOF
  // Feed the optimized input with modular distances, independently of the
  // reference adapter's split-at-head comparator. No grant or age premises.
  localparam int TagBits = riscv_pkg::ReorderBufferTagWidth;
  wire [TagBits-1:0] result_age = incoming.tag - head_tag;
  wire [TagBits-1:0] flush_age = flush_tag - head_tag;
  wire input_younger = result_age > flush_age;

  // The second ALU has separate early age and late payload selectors.
  // Model the wrapper's two stage-2 choices with arbitrary result tags.
  // The input valid and backpressure come from the actual adapter path.
  (* anyseq *) logic ready_base, first_pending, first_jalr, first_writer, second_writer;
  logic second_pending, second_full;
  riscv_pkg::fu_complete_t second_input, second_out;
  wire first_writes = alu.valid && first_writer;
  wire second_writes = alu2.valid && second_writer;
  wire select_age0 = first_pending && first_writes && !first_jalr && !alu2.valid;
  wire select_data0 = first_pending && !second_full && alu.valid && first_writer &&
      !first_jalr && !alu2.valid;
  wire [TagBits-1:0] first_age = alu.tag - head_tag;
  wire [TagBits-1:0] second_age = alu2.tag - head_tag;
  wire [TagBits-1:0] selected_age = second_input.tag - head_tag;
  wire second_younger = select_age0 ? first_age > flush_age : second_age > flush_age;
  always_comb begin
    second_input = select_data0 ? alu : alu2;
    second_input.valid = !second_full && ready_base && (select_age0 ? first_writes : second_writes);
  end
  fu_cdb_adapter #(
      .DEPTH(2),
      .INPUT_YOUNGER_PRECOMPUTED(1'b1)
  ) second_adapter (
      .i_clk(i_clk),
      .i_rst_n(rst_n),
      .i_fu_result(second_input),
      .i_fu_result_younger(second_younger),
      .o_fu_complete(second_out),
      .i_grant(grants[riscv_pkg::FU_ALU2]),
      .o_held_value(),
      .o_result_pending(second_pending),
      .o_result_full(second_full),
      .i_flush(flush),
      .i_flush_en(flush_en),
      .i_flush_tag(flush_tag),
      .i_rob_head_tag(head_tag)
  );
`endif
  fu_cdb_adapter #(
`ifdef ADAPTER_AGE_PROOF
      .INPUT_YOUNGER_PRECOMPUTED(1'b1),
`endif
      .ALLOW_GRANT_REFILL(1'b0),
      .ALWAYS_GRANTED(ALWAYS_GRANTED)
  ) direct_adapter (
      .i_clk(i_clk),
      .i_rst_n(rst_n),
      .i_fu_result(incoming),
`ifdef ADAPTER_AGE_PROOF
      .i_fu_result_younger(input_younger),
`else
      .i_fu_result_younger(1'b0),
`endif
      .o_fu_complete(direct_out),
      .i_grant(ALWAYS_GRANTED ? grants[Slot] : direct_out.valid),
      .o_held_value(),
      .o_result_pending(direct_pending),
      .o_result_full(),
      .i_flush(flush),
      .i_flush_en(flush_en),
      .i_flush_tag(flush_tag),
      .i_rob_head_tag(head_tag)
  );
  cdb_arbiter arbiter (
      .i_clk(i_clk),
      .i_rst_n(rst_n),
      .i_fu_complete_0(alu),
      .i_fu_complete_1(arb_mul),
      .i_fu_complete_2(div_req),
      .i_fu_complete_3(arb_mem),
      .i_fu_complete_4(fp_add),
      .i_fu_complete_5(fp_mul),
      .i_fu_complete_6(fp_div),
`ifdef ADAPTER_AGE_PROOF
      .i_fu_complete_7(second_out),
`else
      .i_fu_complete_7(alu2),
`endif
      .i_alu_value_is_live(1'b0),
      .i_alu_live_value('0),
      .i_alu_tree_fallback_value(alu.value),
      .i_alu2_value_is_live(1'b0),
      .i_alu2_live_value('0),
`ifdef ADAPTER_AGE_PROOF
      .i_alu2_tree_fallback_value(second_out.value),
`else
      .i_alu2_tree_fallback_value(alu2.value),
`endif
      .i_kill(flush),
      .o_cdb(),
      .o_cdb_2(),
      .o_grant(grants),
      .o_grant_raw(),
      .o_lane0_tree_fallback_value(),
      .o_lane1_tree_fallback_value(),
      .o_lane0_select_alu_live(),
      .o_lane0_select_alu2_live(),
      .o_lane1_select_alu_live(),
      .o_lane1_select_alu2_live()
  );

  logic past_valid = 1'b0;
  always_ff @(posedge i_clk) begin
    past_valid <= 1'b1;
    if (!past_valid) begin
      assume (!rst_n);
    end else begin
      assert (reference_pending == direct_pending);
      assert (!reference_pending && !direct_pending);
      assert (reference_out == direct_out);
      assert (!reference_out.valid || flush || grants[Slot]);
`ifdef ADAPTER_AGE_PROOF
      if (rst_n && flush_en && second_input.valid) begin
        p_selected_age : assert (second_younger == (selected_age > flush_age));
        if (!second_pending) begin
          p_selected_filter : assert (second_out.valid == (selected_age <= flush_age));
        end
        c_port0_wrap : cover (select_data0 && alu.tag < head_tag && flush_tag >= head_tag);
        c_port1_wrap : cover (!select_data0 && alu2.tag >= head_tag && flush_tag < head_tag);
      end
      c_pending_both : cover (rst_n && second_pending && flush && flush_en);
      if (rst_n && incoming.valid) begin
        if (flush_en) begin
          p_age_filter : assert (direct_out.valid == !input_younger);
          c_equal_wrap : cover (!flush && incoming.tag == flush_tag && flush_tag < head_tag);
          c_older_wrap : cover (!flush && incoming.tag >= head_tag && flush_tag < head_tag);
          c_younger_wrap : cover (!flush && incoming.tag < head_tag && flush_tag >= head_tag);
          c_both_flush : cover (flush && incoming.tag < head_tag && flush_tag >= head_tag);
        end
        // The other high priority request fills the second bus lane.
        c_competing : cover (!flush && !flush_en && arb_mul.valid && arb_mem.valid && alu.valid);
      end
`endif
      cover (incoming.valid && reference_out.valid && !flush);
      cover (incoming.valid && flush_en && !reference_out.valid);
      cover (incoming.valid && flush);
      cover (!reference_out.valid && injected.valid && grants[Slot]);
      if (MEM_SLOT)
        cover (reference_out.valid && mul.valid && grants[Slot] &&
          grants[riscv_pkg::FU_MUL] && !flush);
    end
  end
endmodule
