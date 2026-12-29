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

// Read slots of full packed dots issued back to back, after a gap, or as the
// first operation. Register file data is arbitrary except two clocks after an
// announced slot, where each word names its register and lane. Induction
// admits a new dot at every legal handoff and checks the low 32 bits of each
// product input and every destination lane. The cover task zeroes unannounced
// data. An independent beat counter fixes the slot, write and handoff clocks.
module vec_mul_lane #(
    parameter bit FRAC_ROUND = 1'b0
) (
    input  logic                     i_clk,
    input  logic                     i_rst,
    input  logic                     i_valid,
    input  vec_pkg::mul_op_e         i_op,
    input  vec_pkg::sew_e            i_sew,
    input  logic             [ 63:0] i_x,
    input  logic             [ 63:0] i_y,
    input  logic             [ 63:0] i_z,
    input  logic             [  7:0] i_late_z_en = 8'd0,
    input  logic             [ 63:0] i_late_z = 64'd0,
    input  logic             [  1:0] i_vxrm = 2'd0,
    output logic             [ 63:0] o_scaled,
    output logic             [  7:0] o_overflow,
    output logic                     o_valid,
    output logic             [ 63:0] o_result,
    output logic             [127:0] o_wide
);
  // A fixed service returns the operands. It proves no arithmetic.
  logic [6:0] valid_q;
  logic [6:0][63:0] value_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) valid_q <= '0;
    else valid_q <= {valid_q[5:0], i_valid};
    value_q <= {value_q[5:0], {i_x[31:0], i_z[31:0]} ^ {i_y[31:0], 32'(i_op) ^ 32'(i_sew)}};
  end
  assign o_valid = valid_q[6];
  assign o_result = value_q[6];
  assign o_wide = {2{value_q[6]}};
  assign o_scaled = '0;
  assign o_overflow = '0;
endmodule

module vec_int_slot_formal #(
    parameter int unsigned VLEN = 256,
    // Hold the unannounced data at zero to keep long witnesses small.
    parameter bit QUIET = 1'b0
) (
    input logic i_clk,
    input logic i_reset,
    input logic i_issue,
    input logic i_fp_req,
    input logic i_unsigned_a,
    input logic [2:0] i_vd,
    input logic [2:0] i_vs2,
    input logic [31:0] i_scalar,
    input logic [3:0][VLEN-1:0] i_noise
);
  // Each multiplier lane takes one 64-bit word of a register. A build with
  // fewer lanes than words reads both halves of a register in turn.
  localparam int Words = VLEN / 64;
  localparam int LaneBits = $clog2(Words);
  localparam int Lanes = VLEN == 512 ? vec_pkg::MulLanes512 : Words;
  localparam int Beats = 4 * Words / Lanes;
  localparam int BeatBits = $clog2(Beats);
  localparam int WriteDelay = 10;
  typedef struct packed {
    logic valid, unsigned_a;
    logic [2:0] vd, vs2;
    logic [31:0] scalar;
    logic [BeatBits-1:0] beat;
  } beat_t;
  logic past = 1'b0;
  wire  rst = !past || i_reset;
  logic stream_ready, finishing, idle, slot_next, we, sat;
  logic [3:0][4:0] raddr;
  logic [3:0][VLEN-1:0] rdata;
  logic [4:0] waddr;
  logic [VLEN-1:0] wdata;
  logic [VLEN/8-1:0] wbe;
  // The engine's owner flops and two register file stages.
  logic slot_q, slot_d1_q, slot_d2_q, fp_grant_q;
  logic [3:0][4:0] raddr_d1_q, raddr_d2_q;

  wire valid = !rst && i_issue && (idle || finishing || stream_ready);
  wire [31:0] insn = {
    5'b10110 | 5'(i_unsigned_a), 1'b0, 1'b1, i_vs2, 2'b00, 5'd10, 3'd6, i_vd, 2'b00, 7'h57
  };
  function automatic logic [VLEN-1:0] row(input logic [4:0] r);
    for (int k = 0; k < Words; k++)
    row[64*k+:64] = {
      16'h5a00, (11 - LaneBits)'(0), r, LaneBits'(k), 16'hc300, (11 - LaneBits)'(1), r, LaneBits'(k)
    };
  endfunction
  vec_int_exec #(
      .VLEN(VLEN),
      .MUL_LANES(Lanes),
      .STREAM_ISSUE(1'b1)
  ) dut (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_valid(valid),
      .i_insn(insn),
      .i_sew(2'd2),
      .i_lmul(3'd2),
      .i_vl(16'(VLEN / 8)),
      .i_vstart(16'd0),
      .i_scalar({32'd0, i_scalar}),
      .i_vxrm(2'd0),
      .i_pair_yield(i_fp_req),
      .i_pair_grant(fp_grant_q),
      .o_pmu_mul(),
      .o_pmu_dot(),
      .o_pmu_integer(),
      .o_pmu_iter(),
      .o_stream_ready(stream_ready),
      .o_final_read(),
      .o_finishing(finishing),
      .o_rd_slot_next(slot_next),
      .o_idle(idle),
      .o_sat(sat),
      .o_raddr(raddr),
      .i_rdata(rdata),
      .o_we(we),
      .o_waddr(waddr),
      .o_wdata(wdata),
      .o_wbe(wbe)
  );

  always_ff @(posedge i_clk) begin
    slot_q <= !rst && slot_next;
    fp_grant_q <= !rst && i_fp_req && !slot_next;
    slot_d1_q <= !rst && slot_q;
    slot_d2_q <= !rst && slot_d1_q;
    raddr_d1_q <= raddr;
    raddr_d2_q <= raddr_d1_q;
  end
  // Ports 1 and 3 never carry an operand of a dot with a scalar.
  wire [3:0][VLEN-1:0] noise = QUIET ? '0 : i_noise;
  assign rdata = {
    noise[3],
    slot_d2_q ? row(raddr_d2_q[2]) : noise[2],
    noise[1],
    slot_d2_q ? row(raddr_d2_q[0]) : noise[0]
  };

  // Four or eight 256-bit read clocks follow each issue (paused while fp_grant_q
  // holds the read ports). Writes follow ten clocks after each active read.
  beat_t cur_q;
  beat_t pipe_q[WriteDelay];
  logic [4:0] issued_q;
  wire active_read = cur_q.valid && !fp_grant_q;
  always_ff @(posedge i_clk) begin
    past <= 1'b1;
    if (rst) begin
      cur_q <= '0;
      issued_q <= '0;
      for (int k = 0; k < WriteDelay; k++) pipe_q[k] <= '0;
    end else begin
      if (valid) begin
        cur_q <= '{
            valid: 1'b1,
            unsigned_a: i_unsigned_a,
            vd: i_vd,
            vs2: i_vs2,
            scalar: i_scalar,
            beat: 2'd0
        };
        issued_q <= issued_q + 5'd1;
      end else if (active_read) begin
        if (cur_q.beat == BeatBits'(Beats - 1)) cur_q.valid <= 1'b0;
        else cur_q.beat <= cur_q.beat + 2'd1;
      end
      pipe_q[0] <= active_read ? cur_q : '0;
      for (int k = 1; k < WriteDelay; k++) pipe_q[k] <= pipe_q[k-1];
    end
  end
  function automatic logic [1:0] reg_index(input beat_t b);
    return b.beat[BeatBits-1-:2];
  endfunction
  function automatic logic [LaneBits-1:0] part(input beat_t b);
    return Beats == 8 ? LaneBits'(b.beat[0]) : '0;
  endfunction
  // Expected operand words, and the destination word merged by the service.
  function automatic logic [31:0] src_word(input beat_t b, input int lane);
    logic [VLEN-1:0] r;
    r = row({b.vs2, reg_index(b)});
    return r[64*lane+256*int'(part(b))+:32];
  endfunction
  function automatic logic [31:0] dst_word(input beat_t b, input int lane);
    logic [VLEN-1:0] r;
    r = row({b.vd, reg_index(b)});
    return r[64*lane+256*int'(part(b))+:32];
  endfunction
  function automatic logic [3:0] dot_op(input beat_t b);
    return b.unsigned_a ? vec_pkg::VM_DOT_US : vec_pkg::VM_DOT_SS;
  endfunction
  function automatic logic [63:0] product(input beat_t b, input int lane);
    return {src_word(b, lane) ^ b.scalar, dst_word(b, lane) ^ 32'(dot_op(b)) ^ 32'd2};
  endfunction
  wire beat_t read = pipe_q[1];
  wire beat_t done = pipe_q[WriteDelay-1];
  logic [WriteDelay-1:0] live;
  always_comb for (int k = 0; k < WriteDelay; k++) live[k] = pipe_q[k].valid;

  // The second beat of a 512-bit register takes vs2 from the copy its first
  // beat left behind, however long the pause between them.
  beat_t held_q;
  always_ff @(posedge i_clk) begin
    if (rst) held_q <= '0;
    else if (live[1] && part(read) == '0) held_q <= read;
  end
  function automatic logic first_half(input beat_t first, input beat_t b);
    return first.valid && part(first) == '0 &&
        {first.vs2, reg_index(first)} == {b.vs2, reg_index(b)};
  endfunction

  // The two operand stages behind the register file response.
  logic [1:0][LaneBits-1:0] op_lane;
  logic [1:0][4:0] op_vd;
  logic [1:0][31:0] op_scalar;
  logic [1:0][7:0] op_modes;
  logic [1:0][47:0] op_range;
  logic [1:0] op_kind;
  assign op_lane = {dut.ex_q.lane, dut.r1_q.lane};
  assign op_vd = {dut.ex_q.vd, dut.r1_q.vd};
  assign op_scalar = {dut.ex_q.scalar[31:0], dut.r1_q.scalar[31:0]};
  assign op_modes[0] = {
    dut.r1_q.wide,
    dut.r1_q.mac,
    dut.r1_q.swap_ab,
    dut.r1_q.swap_ac,
    dut.r1_q.scalar_b,
    dut.r1_q.vm,
    dut.r1_q.sew
  };
  assign op_modes[1] = {
    dut.ex_q.wide,
    dut.ex_q.mac,
    dut.ex_q.swap_ab,
    dut.ex_q.swap_ac,
    dut.ex_q.scalar_b,
    dut.ex_q.vm,
    dut.ex_q.sew
  };
  assign op_range[0] = {dut.r1_q.base, dut.r1_q.vl, dut.r1_q.start};
  assign op_range[1] = {dut.ex_q.base, dut.ex_q.vl, dut.ex_q.start};
  assign op_kind = {dut.ex_q.mul_op == dot_op(pipe_q[1]), dut.r1_q.mul_op == dot_op(pipe_q[0])};

  // Consecutive write clocks before this one, and an issue to an idle unit.
  logic [5:0] run_q;
  logic gap_q;
  always_ff @(posedge i_clk) begin
    if (rst || !we) run_q <= '0;
    else if (run_q != 6'd63) run_q <= run_q + 6'd1;
    gap_q <= valid && idle && issued_q != '0;
  end

  // An eight-lane build keeps a copy of the stage controls for each lane pair.
  if (Lanes == 8) begin : g_copies
    for (genvar g = 0; g < 4; g++) begin : g_pair
      always_ff @(posedge i_clk) begin
        if (past && !rst) begin
          assert (dut.scalar_b[2*g+:2] == {2{dut.ex_q.scalar_b}} &&
                  dut.swap_ab[2*g+:2] == {2{dut.ex_q.swap_ab}} &&
                  dut.swap_ac[2*g+:2] == {2{dut.ex_q.swap_ac}});
          assert (dut.gen_full_mul.gen_pair[g].src0_q == dut.ex_q.lane[0] &&
                  dut.gen_full_mul.gen_pair[g].upper_q == (dut.ex_q.wide && dut.ex_q.lane[0]));
          assert (dut.gen_smul.gen_result[g].wide_q == dut.wb.wide &&
                  dut.gen_smul.gen_result[g].frac_sel_q == dut.gen_smul.frac_q[8]);
        end
      end
    end
    always_ff @(posedge i_clk) begin
      if (past && !rst) begin
        for (int k = 0; k < 9; k++) if (live[k]) assert (!dut.gen_smul.frac_q[k]);
      end
    end
  end
  for (genvar l = 1; l < Lanes; l++) begin : g_lane
    always_ff @(posedge i_clk) begin
      if (past && !rst) begin
        for (int k = 0; k < 7; k++) begin
          if (live[k+2]) begin
            assert (dut.gen_mul[l].u_mul.valid_q[k] &&
                    dut.gen_mul[l].u_mul.value_q[k] == product(pipe_q[k+2], l));
          end
        end
      end
    end
  end

  always_ff @(posedge i_clk) begin
    if (past && !rst) begin
      // Every unpaused product beat owns a read slot, never colliding with FP.
      p_slot : assert (slot_q == active_read);
      p_no_clash : assert (!(slot_q && fp_grant_q));
      if (cur_q.valid)
        p_rows :
        assert (raddr[0] == {cur_q.vs2, reg_index(
            cur_q
        )} && raddr[2] == {cur_q.vd, reg_index(
            cur_q
        )});
      p_consume : assert (!dut.gm_read_q[1] || slot_d2_q);
      p_launch : assert (dut.mul_lane_valid == {Lanes{read.valid}});
      if (read.valid) begin
        for (int l = 0; l < Lanes; l++) begin
          assert (dut.mul_lane_x[l][31:0] == src_word(read, l) && dut.mul_lane_y[l][31:0] ==
                  read.scalar && dut.mul_lane_z[l][31:0] == dst_word(read, l));
        end
      end
      p_we : assert (we == done.valid);
      if (we) begin
        p_target :
        assert (waddr == {done.vd, reg_index(
            done
        )} && wbe == (VLEN / 8)'({(8 * Lanes) {1'b1}}) << (32 * part(
            done
        )));
        for (int l = 0; l < Lanes; l++) begin
          assert (wdata[64*l+256*int'(part(done))+:64] == product(done, l));
        end
      end
      p_quiet : assert (!sat && idle == (!cur_q.valid && live == '0));
      // Relations that make the checks above inductive.
      h_state :
      assert ((dut.state == 5'd1) == (cur_q.valid && cur_q.beat == 2'd0) &&
                        (dut.state == 5'd24) == (cur_q.valid && cur_q.beat != 2'd0) &&
                        (dut.state == 5'd0) == (!cur_q.valid && live[8:0] == '0) &&
                        dut.state inside {5'd0, 5'd1, 5'd24, 5'd25});
      if (cur_q.valid)
        h_config :
        assert (dut.insn_q == {5'b10110 | 5'(cur_q.unsigned_a), 2'b01, cur_q.vs2, 2'd0,
                                          5'd10, 3'd6, cur_q.vd, 2'd0, 7'h57} &&
                           dut.sew_q == 2'd2 && dut.lmul_q == 3'd2 && dut.vl_q == 16'(VLEN / 8) &&
                           dut.vstart_q == 16'd0 && dut.scalar_q == 64'(cur_q.scalar) &&
                           dut.rd_beat_q == 7'(cur_q.beat) &&
                           (cur_q.beat == 2'd0 || dut.rd_last_q == 7'(Beats - 1)));
      if (cur_q.valid) h_no_final : assert (dut.final_read_q == '0);
      h_valid :
      assert (dut.gm_read_q == {live[1], live[0]} && dut.red_read_q == '0 &&
                        dut.gm_valid_q == live[8:2] && dut.red_last_sr_q == '0 &&
                        dut.fx_pipe_q == '0 && !dut.fx_valid_q);
      for (int k = 0; k < 9; k++) begin
        if (dut.state == 5'd25)
          assert (dut.final_read_q[k] == (live[k] && (live & ((10'd1 << k) - 10'd1)) == '0));
      end
      if (live[0])
        h_row1 :
        assert (slot_d1_q && raddr_d1_q[0] == {pipe_q[0].vs2, reg_index(
            pipe_q[0]
        )} && raddr_d1_q[2] == {pipe_q[0].vd, reg_index(
            pipe_q[0]
        )});
      if (live[1])
        h_row2 :
        assert (raddr_d2_q[0] == {read.vs2, reg_index(
            read
        )} && raddr_d2_q[2] == {read.vd, reg_index(
            read
        )});
      if (held_q.valid) h_copy : assert (dut.regs_q[0] == row({held_q.vs2, reg_index(held_q)}));
      if (cur_q.valid && part(cur_q) != '0)
        h_half0 : assert (first_half(live[0] ? pipe_q[0] : live[1] ? pipe_q[1] : held_q, cur_q));
      if (live[0] && part(pipe_q[0]) != '0)
        h_half1 : assert (first_half(live[1] ? pipe_q[1] : held_q, pipe_q[0]));
      if (live[1] && part(pipe_q[1]) != '0) h_half2 : assert (first_half(held_q, pipe_q[1]));
      for (int k = 0; k < 2; k++) begin
        if (live[k]) begin
          assert (op_lane[k] == part(pipe_q[k]) && op_scalar[k] == pipe_q[k].scalar);
          assert (op_vd[k] == {pipe_q[k].vd, reg_index(pipe_q[k])});
          assert (op_kind[k] && op_modes[k] == 8'b00001110);
          assert (op_range[k] == {16'(pipe_q[k].beat) * 16'(2 * Lanes), 16'(VLEN / 8), 16'd0});
        end
      end
      for (int k = 0; k < 7; k++) begin
        if (live[k+2]) begin
          assert (dut.gm_tag_q[k] == {3'b000, 2'd2, pipe_q[k+2].vd, reg_index(
              pipe_q[k+2]
          ), part(
              pipe_q[k+2]
          )});
          assert (dut.u_mul.valid_q[k] && dut.u_mul.value_q[k] == product(pipe_q[k+2], 0));
          if (k == 0) assert (&dut.act_q[2*Lanes-1:0]);
        end
        if (k > 0 && live[k+2]) assert (&dut.be_q[k == 0 ? 1 : k][8*Lanes-1:0]);
      end
      c_back_to_back : cover (we && run_q == 6'd15);
      c_gap : cover (issued_q == 5'd2 && slot_q && gap_q);
      c_yield : cover (cur_q.valid && fp_grant_q && !slot_q);
    end
  end
endmodule
