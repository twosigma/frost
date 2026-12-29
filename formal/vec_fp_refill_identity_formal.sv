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

// A real registered FP reader, with the physical 5R/2W LVT and fabric
// stages. Initialize all three source groups before the single acceptance.
// The fixed return calendar comes from launches, never the tag FIFO.
// Numerical results have a separate arithmetic and differential check.
module vec_fp_refill_identity_formal #(
    parameter int unsigned VLEN = 256,
    // The schedule must not use the decoder being checked. A build that
    // accidentally enables numeric zero must fail the original calendar.
    parameter bit EXPECT_ROLLING = 0,
    parameter bit LOCAL_CHECK = 0
) (
    input logic clk,
    reset,
    input logic [3:0][VLEN-1:0] arbitrary_data,
    input logic [3:0] fault
);
  localparam logic [31:0] Instruction = {6'h2c, 1'b1, 5'd12, 5'd4, 3'd1, 5'd8, 7'h57};
  localparam int unsigned Slices = 3 * (VLEN / 32);
  localparam int unsigned Beats = VLEN / 64;
  // Launch from t=29 after 25 blocked clocks. Corrupt only the
  // penultimate launch of the third register. A miss costs four clocks.
  localparam int unsigned Swap = 29 + 3 * Beats - 2;
  localparam int unsigned Done = 29 + 4 * Beats + 9;
  logic past = 0;
  logic [6:0] cycle;
  wire rst = !past || (LOCAL_CHECK && reset);
  wire init = cycle < 6;
  wire [6:0] t = cycle - 7'd6;
  wire valid = !rst && cycle == 6;
  logic ready, we, idle;
  logic [4:0] waddr;
  logic [VLEN/8-1:0] wbe;
  logic [VLEN-1:0] wdata;
  logic [3:0][4:0] addr;
  logic [3:0][VLEN-1:0] fabric;
  logic [4:0][VLEN-1:0] data;
  logic [1:0][4:0] rows;
  logic [1:0][VLEN-1:0] writes;
  logic [1:0][VLEN/8-1:0] strobes;
  logic [1:0] enable;
  logic [8:0][1:0] due;
  wire [3:0] injection = (t == Swap && !init && fault <= 8) ? fault : 0;
  wire [1:0] block_next = {2{!init && t >= 3 && t < 28}};
  logic retry;
  logic [$clog2(Beats)+2:0] launched, transferred;

  always_comb begin
    rows[0] = cycle < 4 ? 5'd12 + cycle[4:0] : 5'd8 + 5'(cycle[0]);
    rows[1] = cycle < 4 ? 5'd4 + cycle[4:0] : 5'd10 + 5'(cycle[0]);
    for (int k = 0; k < 2; k++) writes[k] = {VLEN / 32{27'd0, rows[k]}};
    strobes = '1;
    enable  = '1;
    if (!init) begin
      rows[0] = waddr;
      writes[0] = wdata;
      strobes[0] = wbe;
      enable = {1'b0, we};
    end
  end
  vec_vrf #(
      .DEPTH(32),
      .WIDTH(VLEN),
      .NR(5),
      .NW(2)
  ) vrf (
      .i_clk(clk),
      .i_we(enable),
      .i_waddr(rows),
      .i_wbe(strobes),
      .i_wdata(writes),
      .i_raddr({5'd0, addr}),
      .o_rdata(data)
  );
  always_ff @(posedge clk) fabric <= data[3:0];

  vec_fp_exec #(
      .VLEN(VLEN),
      .LANES(2),
      .VRF_REG_DATA(1),
      .PREDECODED_OVERLAP(1),
      .REGISTERED_HAZARD(1),
      .EXTERNAL_READ_MUX(1)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(valid),
      .i_insn(Instruction),
      .i_overlap(1),
      .i_sew(2),
      .i_vl(16'(8 * Beats)),
      .i_vstart(0),
      .i_scalar('0),
      .i_frm(0),
      .i_rw_mask(32'hfff0),
      .i_wr_mask(32'hf00),
      .i_selected_addr(addr),
      .i_selected_fp(!idle),
      .i_rdata(LOCAL_CHECK ? arbitrary_data : fabric),
      .o_raddr(addr),
      .i_block_next(block_next),
      .i_refill_fault(injection),
      .o_we(we),
      .o_wbe(wbe),
      .o_waddr(waddr),
      .o_wdata(wdata),
      .o_ready(ready),
      .o_idle(idle),
      .o_flags_valid(),
      .o_flags(),
      .o_rw_mask(),
      .o_wr_mask()
  );

  wire matches_response = dut.data_tag_q.valid && injection != 1 &&
      (dut.data_tag_q.owner ^ (injection == 2)) == dut.context_q &&
      (dut.data_tag_q.word_idx ^ 3'(injection == 3)) == dut.expected_word_q &&
      (dut.data_rows_q[0] ^ 5'(injection == 4)) == dut.expected_q[0] &&
      (!dut.use_b_q || (dut.data_rows_q[1] ^ 5'(injection == 5)) == dut.expected_q[1]) &&
      (dut.data_rows_q[2] ^ 5'(injection == 6)) == dut.expected_q[2] &&
      dut.data_fp_q && injection != 7 && injection != 8;

  always @(posedge clk) begin
    past <= 1;
    if (rst) begin
      cycle <= 0;
      retry <= 0;
      due <= 0;
      launched <= 0;
      transferred <= 0;
    end else begin
      if (cycle < 100) cycle <= cycle + 1;
      if (injection != 0 && EXPECT_ROLLING) retry <= 1;
      due <= {due[7:0], dut.lane_launch};
      if (dut.stream_launch) launched <= launched + 1;
      if (we) transferred <= transferred + 1;
    end
    if (past && !rst) begin
      p_phase : assert (dut.issue_q == (dut.state == 15));
      if (EXPECT_ROLLING) begin
        // Only this FMA can enter PRE. A saved BF16 snapshot from a
        // different instruction would let STREAM skip the retry address.
        p_decode : assert (dut.state != 1 || dut.insn_q == Instruction);
        p_no_bf : assert (!dut.bf_roll_q && !dut.bf_roll_installed_q);
        // A two-lane reader never uses single-beat read-ahead.
        p_two_lane_pairs : assert (!(dut.roll_q || dut.roll_retry_q) || dut.last_pair_q != '0);
      end
      // In an arbitrary induction state a local word or position copy
      // could disagree with the shared decision. Prove the relation on
      // every edge so that a missed take also holds every data slice.
      p_due :
      assert (dut.due_q == {3{dut.roll_due}} && dut.slice_due_q == {Slices {dut.roll_due}} &&
              (!dut.roll_q || dut.slice_word_q == {Slices {dut.expected_word_q}}) &&
              dut.slice_load == {Slices {dut.capture || dut.roll_swap}});
      // Induction can start with a stale pre-injection token. Check the
      // response the consumer actually sees, even if a flipped bit fixes it.
      // The reset-to-drain checks below require a natural match and a miss
      // for every relevant injected fault in the reachable calendar.
      p_hit : assert (dut.roll_swap == (dut.roll_due && dut.stream_step && matches_response));
      p_veto : assert (!dut.roll_miss || (!dut.roll_swap && !dut.request_next && !dut.roll_d));
      if ($past(!rst && dut.roll_miss && !valid)) begin
        p_hold : assert ($stable(dut.regs_q));
        p_clear : assert (!dut.addr_tag_q.valid && !dut.rf_tag_q.valid && !dut.data_tag_q.valid);
        p_retry : assert (dut.force_addr_q && !dut.roll_q && !dut.step_registers);
      end
      if ($past(
              !rst && !valid && dut.force_addr_q && !dut.roll_q && dut.stream_step &&
          dut.group_end && !dut.final_stream
          )) begin
        p_address : assert (dut.state == 4);
      end
      if ($past(rst)) begin
        p_reset :
        assert (!dut.roll_q && !dut.force_addr_q && !dut.swapped_q &&
            !dut.data_tag_q.valid && !dut.rf_tag_q.valid && !dut.addr_tag_q.valid && !we);
      end
    end
  end

  if (LOCAL_CHECK) begin : g_local
    // Prove these from the driver and reset. In particular a counter from
    // before the offer cannot coexist with an active command in induction.
    always @(posedge clk) begin
      if (past && !rst) begin
        p_before : assert (cycle > 6 || (dut.state == 0 && !dut.roll_q));
        p_reader :
        assert (dut.idle_port_q == (dut.state == 0) && dut.bc_port_q == (dut.state == 17) &&
                dut.pre_q == (dut.state == 1) && dut.pre2_q == (dut.state == 2) &&
                dut.snap_q == (dut.state == 3) && dut.extract_q == (dut.state == 8));
        p_command :
        assert (dut.state == 0 || (dut.insn_q == dut.i_insn && dut.stream_q &&
                dut.vl_q == dut.i_vl && dut.sew_q == 2));
        // Two lanes consume four or eight beats per FP32 row. Only
        // one- and two-beat rows can arm the stalled-read retry. Prove
        // that it stays clear so induction cannot restart a stale row.
        p_shape :
        assert (!dut.roll_retry_q &&
                (!dut.roll_q || (dut.last_pair_q == Beats - 1 && dut.last_group_q == 3)));
        p_no_other_reader :
        assert (!dut.bf_roll_q && !dut.bf_roll_installed_q && !dut.mask_skip_q &&
                !dut.sum_q && !dut.redminmax_q);
      end
    end
  end

  // The local induction checks all possible input data without imposing
  // any RAM initial values. BMC and cover consume the actual VRF response.
  // Full reset-to-drain trace in BMC and cover. Induction above checks
  // the local transition rules independently of this test calendar.
  if (!LOCAL_CHECK) begin : g_calendar
    wire expected = EXPECT_ROLLING ?
        ((t >= 29 && t < Swap + 2) ||
         (t >= Swap + (retry ? 6 : 2) && t < Swap + (retry ? 6 : 2) + Beats)) :
        (t >= 29 && t < 29 + 4 * Beats + 9 && (t - 29) % (Beats + 3) < Beats);
    wire [6:0] last = 7'(Done + (!EXPECT_ROLLING ? 9 : retry ? 4 : 0));
    wire [4:0] word_offset = 5'(launched >> $clog2(Beats));
    for (genvar l = 0; l < 2; l++) begin : g_lane
      always @(posedge clk) begin
        if (!rst && !init && expected) begin
          p_word_a : assert (dut.stream_a_q[l] == 12 + word_offset);
          p_word_b : assert (dut.stream_b_q[l] == 4 + word_offset);
          p_word_c : assert (dut.stream_c_q[l] == 8 + word_offset);
        end
      end
    end
    always @(posedge clk) begin
      if (!rst && !init) begin
        p_return : assert (dut.lane_returns == due[8]);
        p_ready : assert (!valid || ready);
        p_launch : assert (dut.lane_launch == {2{expected}});
        p_ordinal : assert (!expected || dut.idx_q == 2 * launched);
        if (EXPECT_ROLLING) begin
          if (t == Swap - 1) assert (dut.current_match);
          if (t == Swap) begin
            assert (dut.roll_due && dut.stream_step && dut.idx_q == 6 * Beats - 4);
            assert (dut.data_rows_q == {5'd0, 5'd11, 5'd7, 5'd15});
            assert (dut.roll_miss == (injection != 0));
          end
          assert (dut.roll_swap == (t == Swap - 2 * Beats || t == Swap - Beats ||
                                    (t == Swap && injection == 0)));
          if (retry && t >= Swap + 2 && t <= Swap + 5) assert (dut.state == t - Swap + 2);
          if (t == Swap + 1) assert (dut.idx_q == 6 * Beats - 2);
        end else begin
          p_off : assert (!(dut.roll_q || dut.roll_miss || dut.roll_swap || dut.roll_cross));
        end
        if (we) begin
          assert (waddr == 8 + (transferred >> $clog2(Beats)));
          assert (wbe == ((VLEN / 8)'(255) << (8 * transferred[$clog2(Beats)-1:0])));
        end
        assert ((we && transferred == 4 * Beats - 1) == (t == last));
        if (t > last)
          assert (transferred == 4 * Beats && launched == 4 * Beats && !we && !dut.roll_q);
        c_last : cover (t == last && we && !retry);
        if (EXPECT_ROLLING) begin
          c_miss : cover (t == Swap && dut.roll_miss && injection == 4);
          c_retry : cover (retry && t == last && we);
          c_drop : cover (t == Swap && dut.roll_miss && injection == 1);
        end
      end
    end
  end
endmodule
