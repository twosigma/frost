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

// The arithmetic contract returns accepted elements in order with their flags.
// Reset cancels pipeline contents. Data and flags are arbitrary for this proof;
// numerical results are checked against the differential reference separately.
module vec_fp_lane (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [2:0] i_kind,
    input logic [3:0] i_op,
    input logic [1:0] i_aw,
    i_bw,
    i_dw,
    input logic [2:0] i_rm,
    input logic i_signed,
    i_neg_prod,
    i_neg_add,
    input logic [63:0] i_a,
    i_b,
    i_c,
    output logic o_ready,
    o_valid,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  (* anyseq *) logic respond;
  (* anyseq *) logic [63:0] value;
  (* anyseq *) logic [4:0] flags;
  logic [6:0] pending_q;
  assign o_ready  = (i_kind != 2 && i_kind != 6) || pending_q == 0;
  assign o_valid  = respond && pending_q != 0;
  assign o_result = value;
  assign o_flags  = flags;
  always @(posedge i_clk) begin
    if (i_rst) pending_q <= 0;
    else
      case ({
        i_valid && o_ready, o_valid
      })
        2'b10:   pending_q <= pending_q + 1'b1;
        2'b01:   pending_q <= pending_q - 1'b1;
        default: ;
      endcase
  end
endmodule

module vec_fp_stream_formal #(
    parameter bit VRF_REG_DATA = 1'b0
) (
    input logic clk
);
  logic past_valid = 1'b0;
  (* anyseq *) logic reset, request, choose;
  (* anyseq *) logic [3:0] family;
  (* anyseq *) logic masked;
  (* anyseq *) logic [6:0] length, restart;
  (* anyseq *) logic [1:0] input_width;
  (* anyseq *) logic [3:0][127:0] rdata;
  (* anyseq *) logic [63:0] scalar;
  logic rst, valid, idle, flags_valid, we;
  logic [4:0] flags, waddr;
  logic [127:0] wdata;
  logic [ 15:0] wbe;
  logic [ 31:0] insn;
  logic [  1:0] sew;
  assign rst   = !past_valid || reset;
  assign valid = request && idle && !rst;
  always @(posedge clk) past_valid <= 1'b1;
  always_comb begin
    assume (input_width >= 1 && input_width <= 3);
    assume (family <= 11);
    insn = {6'h24, !masked, 5'd8, 5'd24, 3'd1, 5'd16, 7'h57};
    sew  = input_width;
    case (family)
      1: begin
        insn[31:26] = 6'h3c;
        sew = input_width == 3 ? 2 : input_width;
      end
      2: begin
        insn[31:26] = 6'h12;
        insn[19:15] = 12;
        sew = input_width == 3 ? 2 : input_width;
      end
      3: insn[31:26] = 4;
      4: begin
        insn[31:26] = 6'h17;
        insn[25] = 1;
        insn[24:20] = 0;
        insn[14:12] = 5;
      end
      5: insn[31:26] = 3;
      6: insn[31:26] = 6'h20;
      7: insn[31:26] = 6'h18;
      8: begin
        insn[31:26] = 6'h12;
        insn[19:15] = 20;
        sew = input_width == 3 ? 2 : input_width;
      end
      9: begin
        insn[31:26] = 6'h17;
        insn[25] = 0;
        insn[14:12] = 5;
      end
      10, 11: begin
        insn[31:26] = family == 10 ? 6'h0e : 6'h0f;
        insn[14:12] = 5;
      end
      default: ;
    endcase
    assume (length <= (128 >> ((family == 1 || family == 2 || family == 8) ? sew + 1 : sew)));
  end
  vec_fp_exec #(
      .VLEN(128),
      .VRF_REG_DATA(VRF_REG_DATA)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(valid),
      .i_insn(insn),
      .i_sew(sew),
      .i_vl({9'b0, length}),
      .i_vstart(family == 5 ? 16'b0 : {9'b0, restart}),
      .i_scalar(scalar),
      .i_frm(3'b0),
      .o_idle(idle),
      .o_flags_valid(flags_valid),
      .o_flags(flags),
      .o_raddr(),
      .i_rdata(rdata),
      .o_we(we),
      .o_waddr(waddr),
      .o_wdata(wdata),
      .o_wbe(wbe)
  );

  wire launch = dut.u_lane.i_valid && dut.u_lane.o_ready;
  wire returned = dut.u_lane.o_valid;
  logic [6:0] pending_q;
  logic [4:0] flags_q;
  logic instruction_q, sent_q;
  logic tracked_q, selected_return_q, expect_write_q;
  logic [6:0] ahead_q;
  logic [15:0] index_q;
  logic [4:0] selected_slot_q;
  logic [4:0] expected_addr_q;
  logic [127:0] expected_data_q;
  logic [15:0] expected_be_q;
  wire pick = choose && dut.stream_launch && !tracked_q && !selected_return_q && !expect_write_q;
  wire selected_return = tracked_q && returned && ahead_q == 0;
  wire [15:0] selected_byte = index_q << dut.dw;

  always @(posedge clk) begin
    if (rst) begin
      pending_q <= 0;
      flags_q <= 0;
      instruction_q <= 0;
      sent_q <= 0;
      tracked_q <= 0;
      selected_return_q <= 0;
      expect_write_q <= 0;
    end else begin
      case ({
        launch, returned
      })
        2'b10:   pending_q <= pending_q + 1'b1;
        2'b01:   pending_q <= pending_q - 1'b1;
        default: ;
      endcase
      if (valid) begin
        instruction_q <= 1;
        flags_q <= 0;
        sent_q <= 0;
      end else if (idle) instruction_q <= 0;
      if (returned && (dut.stream_q || dut.active_q)) flags_q <= flags_q | dut.lane_flags;
      if (flags_valid) sent_q <= 1;
      if (pick) begin
        tracked_q <= 1;
        index_q <= dut.idx_q;
        selected_slot_q <= dut.tag_tail_q;
        ahead_q <= pending_q - 7'(returned);
      end else if (tracked_q && returned) begin
        if (ahead_q == 0) tracked_q <= 0;
        else ahead_q <= ahead_q - 1'b1;
      end
      selected_return_q <= selected_return;
      expect_write_q <= selected_return_q;
      if (selected_return) begin
        expected_addr_q <= 16 + 5'(selected_byte >> 4);
        expected_data_q <= 128'(dut.lane_result) << (8 * int'(selected_byte[3:0]));
        expected_be_q   <= ((16'd1 << (4'd1 << dut.dw)) - 1'b1) << selected_byte[3:0];
      end
      // Inductive FIFO relationships supplement every output property below.
      if (dut.stream_q) begin
        p_stream_count : assert (pending_q == {1'b0, dut.tag_count_q});
      end
      if (tracked_q) begin
        p_tracked_epoch : assert (dut.stream_q && instruction_q);
      end
      if (tracked_q) begin
        p_tracked_pending : assert (ahead_q < pending_q);
      end
      if (tracked_q) begin
        p_tracked_ahead : assert (ahead_q == {2'b0, 5'(selected_slot_q - dut.tag_head_q)});
      end
      if (tracked_q) begin
        p_tracked_tag : assert (dut.tags_q[selected_slot_q] == index_q);
      end
      if (returned) begin
        p_return_owned : assert (instruction_q && pending_q != 0);
      end
      if (idle) begin
        p_idle_drained : assert (pending_q == 0 && !we);
      end
      if (flags_valid) begin
        p_flags_drained : assert (pending_q == 0 && !we && !sent_q);
      end
      if (flags_valid) begin
        p_flags_value : assert (flags == flags_q && flags != 0);
      end
      if (idle && instruction_q) begin
        p_flags_complete : assert (sent_q == (flags_q != 0));
      end
      if (expect_write_q) begin
        p_selected_write : assert (we);
      end
      if (expect_write_q) begin
        p_selected_addr : assert (waddr == expected_addr_q);
      end
      if (expect_write_q) begin
        p_selected_data : assert (wdata == expected_data_q);
      end
      if (expect_write_q) begin
        p_selected_enable : assert (wbe == expected_be_q);
      end
      c_multiple : cover (pending_q >= 4);
      c_full_ring : cover (pending_q == 32 && dut.tag_tail_q == 0);
      c_tagged_write : cover (expect_write_q);
      c_flags : cover (flags_valid);
      c_zero_flags : cover (idle && instruction_q && !sent_q);
      c_reuse : cover (valid && instruction_q);
      c_narrow_write : cover (we && dut.f6 == 6'h12 && dut.vs1 == 20);
      c_merge_write : cover (we && dut.f6 == 6'h17 && !dut.insn_q[25]);
      c_slide_up_write : cover (we && dut.f6 == 6'h0e);
      c_slide_down_write : cover (we && dut.f6 == 6'h0f);
    end
    if (past_valid) begin
      c_reset_live : cover (rst && pending_q >= 4);
    end
  end
endmodule
