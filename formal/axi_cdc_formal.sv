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

// Per-channel unbounded k-induction checker for one async_fifo inside axi_cdc.
module axi_cdc_chan_check #(
    parameter int unsigned WIDTH = 8,
    parameter int unsigned DEPTH = 4
) (
    input logic gclk,
    input logic f_init_done,
    input logic domain_active,
    input logic w_in_dip,
    input logic r_in_dip,
    input logic w_sync_is_11,
    input logic r_sync_is_11,
    input logic rst_pair_active,
    // Overlap retained for the current reset window of the two FIFO pins.
    input logic window_overlapped,
    // The read side acknowledged the write side's current reset assertion.
    input logic w_acked,
    input logic wclk,
    input logic wrst,
    input logic w_cleared_phase,
    input logic wvalid,
    input logic wready,
    input logic [WIDTH-1:0] wdata,
    input logic sample_push,
    input logic rclk,
    input logic rclk_rose,
    input logic rrst,
    input logic prev_rrst,
    input logic r_cleared_phase,
    input logic rvalid,
    input logic rready,
    input logic [WIDTH-1:0] rdata,
    // Hierarchical FIFO state taps for inductive invariants.
    input logic [$clog2(DEPTH):0] fifo_wptr_bin,
    input logic [$clog2(DEPTH):0] fifo_wptr_gray,
    input logic [$clog2(DEPTH):0] fifo_rptr_sync0,
    input logic [$clog2(DEPTH):0] fifo_rptr_sync1,
    input logic [$clog2(DEPTH):0] fifo_rptr_bin_w,
    input logic [$clog2(DEPTH):0] fifo_rptr_bin,
    input logic [$clog2(DEPTH):0] fifo_rptr_gray,
    input logic [$clog2(DEPTH):0] fifo_wptr_sync0,
    input logic [$clog2(DEPTH):0] fifo_wptr_sync1,
    input logic fifo_rd_issued,
    input logic [1:0] fifo_skid_valid,
    input logic [WIDTH-1:0] fifo_skid_data0,
    input logic [WIDTH-1:0] fifo_skid_data1,
    input logic [WIDTH-1:0] fifo_ram_rdata,
    input logic [WIDTH-1:0] fifo_ram0,
    input logic [WIDTH-1:0] fifo_ram1,
    input logic [WIDTH-1:0] fifo_ram2,
    input logic [WIDTH-1:0] fifo_ram3
);
  localparam int unsigned AddrBits = $clog2(DEPTH);
  localparam int unsigned PtrBits  = AddrBits + 1;

  function automatic logic [PtrBits-1:0] bin2gray(input logic [PtrBits-1:0] b);
    bin2gray = b ^ (b >> 1);
  endfunction

  function automatic logic [PtrBits-1:0] gray2bin(input logic [PtrBits-1:0] g);
    logic [PtrBits-1:0] b;
    b[PtrBits-1] = g[PtrBits-1];
    for (int i = int'(PtrBits) - 2; i >= 0; i--) b[i] = b[i+1] ^ g[i];
    gray2bin = b;
  endfunction

  logic [PtrBits-1:0] f_wr_ptr = '0;
  logic [PtrBits-1:0] f_rd_ptr = '0;
  logic               f_watch_gen = 1'b0;
  logic               f_watch_ack = 1'b0;
  logic [PtrBits-1:0] f_watch_slot = '0;
  logic [  WIDTH-1:0] f_watch_data = '0;

  wire                f_watching = (f_watch_gen != f_watch_ack);

  always_ff @(posedge wclk) begin
    if (wrst) begin
      f_wr_ptr     <= '0;
      f_watch_gen  <= 1'b0;
      f_watch_slot <= '0;
      f_watch_data <= '0;
    end else if (wvalid && wready) begin
      f_wr_ptr <= f_wr_ptr + PtrBits'(1);
      if (!f_watching && sample_push) begin
        f_watch_gen  <= ~f_watch_gen;
        f_watch_slot <= f_wr_ptr;
        f_watch_data <= wdata;
      end
    end
  end

  always_ff @(posedge rclk) begin
    if (rrst) begin
      f_rd_ptr    <= '0;
      f_watch_ack <= 1'b0;
    end else if (rvalid && rready) begin
      f_rd_ptr <= f_rd_ptr + PtrBits'(1);
      if (f_watching && (f_rd_ptr == f_watch_slot)) begin
        f_watch_ack <= f_watch_gen;
      end
    end
  end

  logic             prev_domain_active = 1'b0;
  logic             prev_rst_pair_active = 1'b0;
  logic             prev_rvalid = 1'b0;
  logic             prev_rready = 1'b0;
  logic [WIDTH-1:0] prev_rdata = '0;
  logic             prev_watching = 1'b0;
  logic             prev_match_head = 1'b0;
  logic [WIDTH-1:0] prev_watch_data = '0;

  always_ff @(posedge gclk) begin
    prev_domain_active   <= domain_active;
    prev_rst_pair_active <= rst_pair_active;
    prev_rvalid          <= rvalid;
    prev_rready          <= rready;
    prev_rdata           <= rdata;
    prev_watching        <= f_watching;
    prev_match_head      <= (f_rd_ptr == f_watch_slot);
    prev_watch_data      <= f_watch_data;
  end

  wire [PtrBits-1:0] f_inflight = f_wr_ptr - f_rd_ptr;

  always_comb begin
    // Even before either clock has run, reset blocks a transfer in
    // either direction regardless of the FIFO and skid register contents.
    if (wrst) p_wrst_gates_ready : assert (!wready);
    if (rrst) p_rrst_gates_valid : assert (!rvalid);

    if (f_init_done) begin
      // AXI4 VALID and payload hold steady across non-edge ticks and unready edges.
      if (!prev_rrst && !rrst && prev_rvalid && !(rclk_rose && prev_rready)) begin
        p_hold_until_ready : assert (rvalid && (rdata == prev_rdata));
      end

      // Every popped beat consumed on a ready read-clock edge emerges in FIFO
      // order with intact payload.
      if (prev_domain_active && !rrst && rclk_rose &&
          prev_rvalid && prev_rready && prev_watching && prev_match_head) begin
        p_pop_order_and_data : assert (prev_rdata == prev_watch_data);
      end
    end

    if (domain_active) begin
      // Total unconsumed beats never exceed RAM + 2-skid capacity, and pops never lead pushes.
      p_inflight_bounded : assert (f_inflight <= PtrBits'(DEPTH + 2));

      if (rvalid) begin
        p_valid_implies_inflight : assert (f_inflight != '0);
        if (f_watching && (f_rd_ptr == f_watch_slot)) begin
          p_valid_head_data_exact : assert (rdata == f_watch_data);
        end
      end
    end
  end

  // Inductive invariants tying the reference counters and watched word to async_fifo state.
  wire  [PtrBits-1:0] w_bin_s0 = gray2bin(fifo_wptr_sync0);
  wire  [PtrBits-1:0] w_bin_s1 = gray2bin(fifo_wptr_sync1);
  wire  [PtrBits-1:0] r_bin_s0 = gray2bin(fifo_rptr_sync0);
  wire  [PtrBits-1:0] r_bin_s1 = gray2bin(fifo_rptr_sync1);
  wire  [        1:0] skid_cnt = {1'b0, fifo_skid_valid[0]} + {1'b0, fifo_skid_valid[1]};
  wire  [        1:0] pipe_cnt = skid_cnt + {1'b0, fifo_rd_issued};

  wire  [PtrBits-1:0] age_w1 = fifo_wptr_bin - w_bin_s0;
  wire  [PtrBits-1:0] age_w2 = fifo_wptr_bin - w_bin_s1;
  wire  [PtrBits-1:0] age_r0 = fifo_wptr_bin - fifo_rptr_bin;
  wire  [PtrBits-1:0] age_r1 = fifo_wptr_bin - r_bin_s0;
  wire  [PtrBits-1:0] age_r2 = fifo_wptr_bin - r_bin_s1;
  wire  [PtrBits-1:0] age_rw = fifo_wptr_bin - fifo_rptr_bin_w;
  wire  [PtrBits-1:0] age_rd = fifo_wptr_bin - f_rd_ptr;
  wire  [PtrBits-1:0] age_ws = fifo_wptr_bin - f_watch_slot;

  logic [  WIDTH-1:0] ram_at_watch;
  always_comb begin
    unique case (f_watch_slot[AddrBits-1:0])
      2'd0:    ram_at_watch = fifo_ram0;
      2'd1:    ram_at_watch = fifo_ram1;
      2'd2:    ram_at_watch = fifo_ram2;
      default: ram_at_watch = fifo_ram3;
    endcase
  end

  always_comb begin
    if (f_init_done) begin
      if (w_cleared_phase) begin
        p_inv_w_cleared :
        assert ((fifo_wptr_bin == '0) && (fifo_wptr_gray == '0) &&
                (fifo_rptr_sync0 == '0) && (fifo_rptr_sync1 == '0) &&
                (fifo_rptr_bin_w == '0) && (f_wr_ptr == '0) && !f_watch_gen);
      end
      if (r_cleared_phase) begin
        p_inv_r_cleared :
        assert ((fifo_rptr_bin == '0) && (fifo_rptr_gray == '0) &&
                (fifo_wptr_sync0 == '0) && (fifo_wptr_sync1 == '0) &&
                !fifo_rd_issued && (fifo_skid_valid == '0) &&
                (f_rd_ptr == '0) && !f_watch_ack);
      end
      if (r_in_dip) begin
        p_inv_r_dip_idle :
        assert ((fifo_rptr_bin == '0) && (fifo_rptr_gray == '0) &&
                (rrst || (fifo_wptr_sync1 == '0)) &&
                !fifo_rd_issued && (fifo_skid_valid == '0) &&
                (f_rd_ptr == '0) && !f_watch_ack &&
                (rrst || r_sync_is_11 || (fifo_wptr_sync0 == '0)));
      end
      if (w_in_dip) begin
        p_inv_w_dip_idle :
        assert ((wrst || (fifo_rptr_sync1 == '0)) && (fifo_rptr_bin_w == '0) &&
                (fifo_wptr_bin == f_wr_ptr) &&
                (fifo_wptr_gray == bin2gray(
            fifo_wptr_bin
        )) && (f_wr_ptr <= (wrst ? PtrBits'(2) : PtrBits'(1))) &&
            (!f_watch_gen || ((f_watch_slot < f_wr_ptr) && (ram_at_watch == f_watch_data))) &&
            (wrst || w_sync_is_11 || ((fifo_rptr_sync0 == '0) && (fifo_wptr_bin == '0) &&
                                      (f_wr_ptr == '0) && !f_watch_gen)));
      end

      // The acknowledging read edge samples both resets high, so it clears the
      // read side, and the write side then holds a zero pointer until it releases.
      if (w_acked) begin
        p_win_ack_clears_r :
        assert ((fifo_rptr_bin == '0) && (fifo_rptr_gray == '0) &&
                (fifo_wptr_sync0 == '0) && (fifo_wptr_sync1 == '0) &&
                !fifo_rd_issued && (fifo_skid_valid == '0) &&
                (f_rd_ptr == '0) && !f_watch_ack);
      end
      if (window_overlapped) begin
        // No beat leaves the FIFO while either side is held. Pushes accepted
        // before a repeated request reaches the write pin stay in the RAM.
        if (wrst || rrst) begin
          p_win_reset_frame :
          assert ((fifo_rptr_bin == '0) && (fifo_rptr_gray == '0) &&
                  !fifo_rd_issued && (fifo_skid_valid == '0) &&
                  (f_rd_ptr == '0) && !f_watch_ack &&
                  (fifo_rptr_sync0 == '0) && (fifo_rptr_sync1 == '0) &&
                  (fifo_rptr_bin_w == '0) && (fifo_wptr_bin == f_wr_ptr) &&
                  (fifo_wptr_gray == bin2gray(
              fifo_wptr_bin
          )) && (f_wr_ptr <= PtrBits'(DEPTH)) &&
              (!f_watch_gen || ((f_watch_slot < f_wr_ptr) && (ram_at_watch == f_watch_data))));
        end
        // The full pointer order holds for all traffic of a live write side,
        // including beats accepted after a new request and before the pin rises.
        if (!wrst) begin
          p_win_ptr_chain :
          assert ((age_w1 <= age_w2) && (age_w2 <= age_r0) && (age_r0 <= age_r1) &&
                  (age_r1 <= age_r2) && (age_r2 <= age_rw));
        end
        // A read side that dips low can capture a pointer the write side is
        // about to clear, but it is held again before that pointer is usable.
        if (wrst && !rrst) begin
          p_win_r_dip_sync :
          assert ((fifo_wptr_sync1 == '0) && (r_sync_is_11 || (fifo_wptr_sync0 == '0)));
        end
        if (!wrst && rrst) begin
          p_win_r_held_sync : assert ((fifo_wptr_sync0 == '0) && (fifo_wptr_sync1 == '0));
        end
      end

      if (domain_active) begin
        if (wrst && !rst_pair_active && !r_in_dip) begin
          p_inv_w_rst_holds_r_idle :
          assert ((fifo_rptr_bin == '0) && (fifo_rptr_gray == '0) &&
                  (fifo_wptr_sync0 == '0) && (fifo_wptr_sync1 == '0) &&
                  !fifo_rd_issued && (fifo_skid_valid == '0) &&
                  (f_rd_ptr == '0) && !f_watch_ack);
        end
        p_inv_wgray : assert (fifo_wptr_gray == bin2gray(fifo_wptr_bin));
        p_inv_rgray : assert (fifo_rptr_gray == bin2gray(fifo_rptr_bin));
        p_inv_skid_shape : assert (!(fifo_skid_valid[1] && !fifo_skid_valid[0]));
        p_inv_pipe_bound : assert (({1'b0, skid_cnt} + {2'b0, fifo_rd_issued}) <= 3'd2);
        p_inv_wr_ptr_eq : assert (fifo_wptr_bin == f_wr_ptr);
        p_inv_rd_ptr_eq : assert (fifo_rptr_bin == (f_rd_ptr + PtrBits'(pipe_cnt)));
        p_inv_ptr_tail : assert (age_rw <= PtrBits'(DEPTH));
        if (!w_in_dip) begin
          p_inv_ptr_mid : assert ((age_r0 <= age_r1) && (age_r1 <= age_r2) && (age_r2 <= age_rw));
        end
        if (!rst_pair_active && !w_in_dip && !r_in_dip) begin
          p_inv_ptr_chain : assert ((age_w1 <= age_w2) && (age_w2 <= age_r0));
        end
        p_inv_rd_age_eq : assert (age_rd == (age_r0 + PtrBits'(pipe_cnt)));

        if (f_watching) begin
          p_inv_watch_in_range : assert ((age_ws != '0) && (age_ws <= age_rd));
          if (age_ws <= age_r0) begin
            p_inv_watch_in_ram : assert (ram_at_watch == f_watch_data);
          end else if (f_watch_slot == f_rd_ptr) begin
            if (fifo_skid_valid[0]) begin
              p_inv_watch_in_skid0 : assert (fifo_skid_data0 == f_watch_data);
            end else begin
              p_inv_watch_in_rdata_head : assert (fifo_ram_rdata == f_watch_data);
            end
          end else begin
            if (fifo_skid_valid[1]) begin
              p_inv_watch_in_skid1 : assert (fifo_skid_data1 == f_watch_data);
            end else begin
              p_inv_watch_in_rdata_tail : assert (fifo_ram_rdata == f_watch_data);
            end
          end
        end
      end
    end
  end
endmodule

// Check axi_cdc both with paired five-stage resets and with registered
// domain resets, two-stage ASYNC_REG samplers, power-on presets and
// symmetric two-phase toggle cdc_reset_hold handshakes.
// In safety proofs (COVER_MODE=0), proves all five asynchronous AXI4 channels
// (AW, W, B, AR, R) unbounded by k-induction at READY_MARGIN=0 with zero AXI
// input assumptions under genuinely free clocks (arbitrary phase, ratio, and
// stopped clocks during reset), staggered reset release, runtime reset
// re-assertion after traffic, and unbounded RAM-entry reuse.
module axi_cdc_formal #(
    parameter int unsigned ADDR_WIDTH = 2,
    parameter int unsigned DATA_WIDTH = 8,
    parameter int unsigned ID_WIDTH   = 1,
    parameter int unsigned USER_WIDTH = 1,
    parameter int unsigned DEPTH      = 4,
    // Bitmask of active channels: 0=AW, 1=W, 2=B, 3=AR, 4=R (31 = all five).
    parameter int unsigned CHECK_MASK = 31,
    parameter bit          COVER_MODE = 1'b0
) (
    (* gclk *) input logic gclk,
    input logic i_arst,
    input logic i_por,
    input logic i_use_dma_src_skew,
    input logic i_free_src_clk,
    input logic i_free_dst_clk,
    input logic i_sample_push,
    input logic i_use_div_clks,
    input logic [1:0] i_clk_ratio,
    input logic [1:0] i_init_phase,
    input logic i_src_awvalid,
    input logic [ID_WIDTH-1:0] i_src_awid,
    input logic [ADDR_WIDTH-1:0] i_src_awaddr,
    input logic [7:0] i_src_awlen,
    input logic [2:0] i_src_awsize,
    input logic [1:0] i_src_awburst,
    input logic i_src_awlock,
    input logic [3:0] i_src_awcache,
    input logic [2:0] i_src_awprot,
    input logic [3:0] i_src_awqos,
    input logic [3:0] i_src_awregion,
    input logic [USER_WIDTH-1:0] i_src_awuser,
    input logic i_src_wvalid,
    input logic [DATA_WIDTH-1:0] i_src_wdata,
    input logic [DATA_WIDTH/8-1:0] i_src_wstrb,
    input logic i_src_wlast,
    input logic [USER_WIDTH-1:0] i_src_wuser,
    input logic i_src_bready,
    input logic i_src_arvalid,
    input logic [ID_WIDTH-1:0] i_src_arid,
    input logic [ADDR_WIDTH-1:0] i_src_araddr,
    input logic [7:0] i_src_arlen,
    input logic [2:0] i_src_arsize,
    input logic [1:0] i_src_arburst,
    input logic i_src_arlock,
    input logic [3:0] i_src_arcache,
    input logic [2:0] i_src_arprot,
    input logic [3:0] i_src_arqos,
    input logic [3:0] i_src_arregion,
    input logic [USER_WIDTH-1:0] i_src_aruser,
    input logic i_src_rready,
    input logic i_dst_awready,
    input logic i_dst_wready,
    input logic i_dst_bvalid,
    input logic [ID_WIDTH-1:0] i_dst_bid,
    input logic [1:0] i_dst_bresp,
    input logic [USER_WIDTH-1:0] i_dst_buser,
    input logic i_dst_arready,
    input logic i_dst_rvalid,
    input logic [ID_WIDTH-1:0] i_dst_rid,
    input logic [DATA_WIDTH-1:0] i_dst_rdata,
    input logic [1:0] i_dst_rresp,
    input logic i_dst_rlast,
    input logic [USER_WIDTH-1:0] i_dst_ruser
);

  localparam bit CheckAw = ((CHECK_MASK & 1) != 0);
  localparam bit CheckW = ((CHECK_MASK & 2) != 0);
  localparam bit CheckB = ((CHECK_MASK & 4) != 0);
  localparam bit CheckAr = ((CHECK_MASK & 8) != 0);
  localparam bit CheckR = ((CHECK_MASK & 16) != 0);

  localparam int unsigned CountBits = $clog2(DEPTH) + 2;
  localparam int unsigned AwWidth = ID_WIDTH + ADDR_WIDTH + 8 + 3 + 2 + 1 + 4 + 3 + 4 + 4 +
      USER_WIDTH;
  localparam int unsigned WWidth = DATA_WIDTH + (DATA_WIDTH / 8) + 1 + USER_WIDTH;
  localparam int unsigned BWidth = ID_WIDTH + 2 + USER_WIDTH;
  localparam int unsigned RWidth = ID_WIDTH + DATA_WIDTH + 2 + 1 + USER_WIDTH;

  // The symbolic selector chooses direct five-stage pair outputs or
  // registered domain resets fed by two-stage ASYNC_REG samplers and
  // symmetric two-phase toggle cdc_reset_hold handshakes. In soc_top,
  // dma_cdc takes rst_core (SoC-side core reset) and o_cpu_rst (CPU-side
  // core reset), each of which includes the local fabric reset next-state.
  wire use_dma_src_skew = i_use_dma_src_skew;

  logic f_init_done = 1'b0;
  logic use_dma_src_skew_q = 1'b0;
  logic [1:0] div_phase = '0;
  logic use_div_clks_q = 1'b0;
  logic [1:0] clk_ratio_q = '0;
  logic [1:0] init_phase_q = '0;

  always_ff @(posedge gclk) begin
    f_init_done        <= 1'b1;
    use_dma_src_skew_q <= i_use_dma_src_skew;
    use_div_clks_q     <= i_use_div_clks;
    clk_ratio_q        <= i_clk_ratio;
    init_phase_q       <= i_init_phase;
    if (!f_init_done) begin
      div_phase <= i_init_phase + 2'd1;
    end else begin
      div_phase <= div_phase + 2'd1;
    end
  end

  wire [1:0] cur_phase = f_init_done ? div_phase : i_init_phase;
  wire clk_div1 = ~cur_phase[0];
  wire clk_div2 = ~cur_phase[1];

  logic div_src_clk;
  logic div_dst_clk;
  always_comb begin
    unique case (i_clk_ratio)
      2'd0: begin
        div_src_clk = clk_div1;
        div_dst_clk = clk_div1;
      end
      2'd1: begin
        div_src_clk = clk_div1;
        div_dst_clk = clk_div2;
      end
      default: begin
        div_src_clk = clk_div2;
        div_dst_clk = clk_div1;
      end
    endcase
  end

  wire  use_div = COVER_MODE && i_use_div_clks;
  wire  i_src_clk = use_div ? div_src_clk : i_free_src_clk;
  wire  i_dst_clk = use_div ? div_dst_clk : i_free_dst_clk;

  logic prev_src_clk = 1'b0;
  logic prev_dst_clk = 1'b0;
  always_ff @(posedge gclk) begin
    prev_src_clk <= i_src_clk;
    prev_dst_clk <= i_dst_clk;
  end

  wire src_clk_rose = !prev_src_clk && i_src_clk;
  wire dst_clk_rose = !prev_dst_clk && i_dst_clk;

  // In safety proofs (COVER_MODE=0), i_use_dma_src_skew is a symbolic constant
  // and the ONLY environment assumption is reset on tick 0: clocks, AXI inputs,
  // and runtime reset re-assertions after tick 0 are completely unconstrained.
  always_comb begin
    if (!f_init_done) begin
      assume (i_arst && i_por);
    end else begin
      assume (i_use_dma_src_skew == use_dma_src_skew_q);
    end
    if (COVER_MODE) begin
      assume (i_clk_ratio <= 2'd2);
      if (f_init_done) begin
        assume (i_use_div_clks == use_div_clks_q);
        assume (i_clk_ratio == clk_ratio_q);
        assume (i_init_phase == init_phase_q);
        if (use_div) assume (!i_arst && !i_por && i_src_awvalid && i_dst_awready);
      end
    end
  end

  localparam int unsigned PairStages = 5;
  logic pair_a_rst;
  logic pair_b_rst;
  logic pair_a_rst_next, pair_b_rst_next;
  cdc_reset_pair #(
      .STAGES(PairStages)
  ) u_reset_pair (
      .i_arst(i_arst),
      .i_a_clk(i_src_clk),
      .i_b_clk(i_dst_clk),
      .o_a_rst(pair_a_rst),
      .o_b_rst(pair_b_rst),
      .o_a_rst_next(pair_a_rst_next),
      .o_b_rst_next(pair_b_rst_next)
  );

  // Free power-on reset input may outlive i_arst or reassert independently.
  // Synchronize each domain's pair output through a two-stage ASYNC_REG
  // sampler before loading registered resets with symmetric cdc_reset_hold.
  logic preset_src, preset_dst;
  cdc_reset_sync power_on_src (
      .i_clk(i_src_clk),
      .i_arst(i_por),
      .o_rst(preset_src),
      .o_rst_next()
  );
  cdc_reset_sync power_on_dst (
      .i_clk(i_dst_clk),
      .i_arst(i_por),
      .o_rst(preset_dst),
      .o_rst_next()
  );
  (* ASYNC_REG = "TRUE" *)logic [1:0] src_sync_q;
  (* ASYNC_REG = "TRUE" *)logic [1:0] dst_sync_q;
  logic hold_soc, hold_cpu;
  logic rst_core_q, cpu_rst_q;
  always_ff @(posedge i_src_clk or posedge preset_src) begin
    if (preset_src) src_sync_q <= 2'b11;
    else src_sync_q <= {src_sync_q[0], pair_a_rst};
  end
  always_ff @(posedge i_dst_clk or posedge preset_dst) begin
    if (preset_dst) dst_sync_q <= 2'b11;
    else dst_sync_q <= {dst_sync_q[0], pair_b_rst};
  end
  cdc_reset_hold core_hold_soc (
      .i_src_clk(i_src_clk),
      .i_dst_clk(i_dst_clk),
      .i_src_rst(rst_core_q),
      .i_dst_rst(cpu_rst_q),
      .i_por_src(preset_src),
      .i_por_dst(preset_dst),
      .o_hold(hold_soc)
  );
  cdc_reset_hold core_hold_cpu (
      .i_src_clk(i_dst_clk),
      .i_dst_clk(i_src_clk),
      .i_src_rst(cpu_rst_q),
      .i_dst_rst(rst_core_q),
      .i_por_src(preset_dst),
      .i_por_dst(preset_src),
      .o_hold(hold_cpu)
  );
  always_ff @(posedge i_src_clk or posedge preset_src) begin
    if (preset_src) rst_core_q <= 1'b1;
    else rst_core_q <= src_sync_q[1] || hold_soc;
  end
  always_ff @(posedge i_dst_clk or posedge preset_dst) begin
    if (preset_dst) cpu_rst_q <= 1'b1;
    else cpu_rst_q <= dst_sync_q[1] || hold_cpu;
  end

  wire  src_rst = use_dma_src_skew ? rst_core_q : pair_a_rst;
  wire  dst_rst = use_dma_src_skew ? cpu_rst_q : pair_b_rst;

  logic prev_src_rst = 1'b1;
  logic prev_dst_rst = 1'b1;
  always_ff @(posedge gclk) begin
    prev_src_rst <= src_rst;
    prev_dst_rst <= dst_rst;
  end

  wire src_rst_event = i_arst || (use_dma_src_skew && i_por);
  wire dst_rst_event = i_arst || (use_dma_src_skew && i_por);
  // Overlap of the two FIFO reset pins sampled since the last reset request.
  // It shows that each request is followed by a fresh overlap before release.
  logic src_cleared_q, dst_cleared_q, win_src_seen, win_dst_seen;
  // Separate inductive helpers tracking overlap observed after the local pair drained.
  logic ind_src_quiet_seen, ind_dst_quiet_seen;
  always_ff @(posedge i_src_clk or posedge src_rst_event) begin
    if (src_rst_event) begin
      src_cleared_q      <= 1'b0;
      win_src_seen       <= 1'b0;
      ind_src_quiet_seen <= 1'b0;
    end else begin
      src_cleared_q <= src_rst;
      if (src_rst && dst_rst) win_src_seen <= 1'b1;
      if (src_rst && dst_rst && (!use_dma_src_skew || !pair_a_rst)) ind_src_quiet_seen <= 1'b1;
    end
  end
  always_ff @(posedge i_dst_clk or posedge dst_rst_event) begin
    if (dst_rst_event) begin
      dst_cleared_q      <= 1'b0;
      win_dst_seen       <= 1'b0;
      ind_dst_quiet_seen <= 1'b0;
    end else begin
      dst_cleared_q <= dst_rst;
      if (src_rst && dst_rst) win_dst_seen <= 1'b1;
      if (src_rst && dst_rst && (!use_dma_src_skew || !pair_b_rst)) ind_dst_quiet_seen <= 1'b1;
    end
  end
  // A registered reset pin follows a new request by up to three local edges.
  // A release already under way still completes in that time: the pins fall,
  // can accept beats, and rise again. Those beats belong to the previous
  // window, so its overlap must survive the request. pin_*_seen therefore
  // clears only when a pin rises with neither pin held, which opens a new
  // window, or on a power-on preset, which reaches both pins at once.
  // Direct pair outputs rise with the request, so there both monitors agree.
  wire pin_window_opens = !prev_src_rst && !prev_dst_rst && (src_rst || dst_rst);
  wire pin_window_event = use_dma_src_skew ? (i_por || pin_window_opens) : i_arst;
  logic pin_src_seen, pin_dst_seen;
  // The latest local edge sampled its own FIFO reset high.
  logic src_pin_cleared_q = 1'b0;
  logic dst_pin_cleared_q = 1'b0;
  always_ff @(posedge i_src_clk or posedge pin_window_event) begin
    if (pin_window_event) pin_src_seen <= 1'b0;
    else if (src_rst && dst_rst) pin_src_seen <= 1'b1;
  end
  always_ff @(posedge i_dst_clk or posedge pin_window_event) begin
    if (pin_window_event) pin_dst_seen <= 1'b0;
    else if (src_rst && dst_rst) pin_dst_seen <= 1'b1;
  end
  always_ff @(posedge i_src_clk) src_pin_cleared_q <= src_rst;
  always_ff @(posedge i_dst_clk) dst_pin_cleared_q <= dst_rst;
  wire pin_window_overlapped = use_dma_src_skew && pin_src_seen && pin_dst_seen;
  wire src_rst_acked = use_dma_src_skew && rst_core_q && core_hold_soc.src_rst_prev_q &&
      (core_hold_soc.req_toggle_q == core_hold_soc.ack_toggle_q);
  wire dst_rst_acked = use_dma_src_skew && cpu_rst_q && core_hold_cpu.src_rst_prev_q &&
      (core_hold_cpu.req_toggle_q == core_hold_cpu.ack_toggle_q);
  // Functional checker enable depends only on the FIFO-pin monitors. Either
  // overlap enables it: one sampled since the last request, or the one that
  // the current pin window retains through a repeated request.
  wire domain_active = f_init_done && (!src_rst || !dst_rst) &&
      (!use_dma_src_skew || (win_src_seen && win_dst_seen) || pin_window_overlapped);
  wire src_in_dip = use_dma_src_skew && pair_a_rst && win_src_seen && !ind_src_quiet_seen;
  wire dst_in_dip = use_dma_src_skew && pair_b_rst && win_dst_seen && !ind_dst_quiet_seen;
  // A FIFO side stays cleared from an edge in reset until its next edge.
  wire src_cleared_phase = src_pin_cleared_q;
  wire dst_cleared_phase = dst_pin_cleared_q;

  logic o_src_awready;
  logic o_src_wready;
  logic o_src_bvalid;
  logic [ID_WIDTH-1:0] o_src_bid;
  logic [1:0] o_src_bresp;
  logic [USER_WIDTH-1:0] o_src_buser;
  logic o_src_arready;
  logic o_src_rvalid;
  logic [ID_WIDTH-1:0] o_src_rid;
  logic [DATA_WIDTH-1:0] o_src_rdata;
  logic [1:0] o_src_rresp;
  logic o_src_rlast;
  logic [USER_WIDTH-1:0] o_src_ruser;

  logic o_dst_awvalid;
  logic [ID_WIDTH-1:0] o_dst_awid;
  logic [ADDR_WIDTH-1:0] o_dst_awaddr;
  logic [7:0] o_dst_awlen;
  logic [2:0] o_dst_awsize;
  logic [1:0] o_dst_awburst;
  logic o_dst_awlock;
  logic [3:0] o_dst_awcache;
  logic [2:0] o_dst_awprot;
  logic [3:0] o_dst_awqos;
  logic [3:0] o_dst_awregion;
  logic [USER_WIDTH-1:0] o_dst_awuser;
  logic o_dst_wvalid;
  logic [DATA_WIDTH-1:0] o_dst_wdata;
  logic [DATA_WIDTH/8-1:0] o_dst_wstrb;
  logic o_dst_wlast;
  logic [USER_WIDTH-1:0] o_dst_wuser;
  logic o_dst_bready;
  logic o_dst_arvalid;
  logic [ID_WIDTH-1:0] o_dst_arid;
  logic [ADDR_WIDTH-1:0] o_dst_araddr;
  logic [7:0] o_dst_arlen;
  logic [2:0] o_dst_arsize;
  logic [1:0] o_dst_arburst;
  logic o_dst_arlock;
  logic [3:0] o_dst_arcache;
  logic [2:0] o_dst_arprot;
  logic [3:0] o_dst_arqos;
  logic [3:0] o_dst_arregion;
  logic [USER_WIDTH-1:0] o_dst_aruser;
  logic o_dst_rready;

  axi_cdc #(
      .ADDR_WIDTH(ADDR_WIDTH),
      .DATA_WIDTH(DATA_WIDTH),
      .ID_WIDTH  (ID_WIDTH),
      .USER_WIDTH(USER_WIDTH),
      .DEPTH     (DEPTH)
  ) dut (
      .i_src_clk     (i_src_clk),
      .i_src_rst     (src_rst),
      .i_dst_clk     (i_dst_clk),
      .i_dst_rst     (dst_rst),
      .i_src_awvalid (i_src_awvalid),
      .o_src_awready (o_src_awready),
      .i_src_awid    (i_src_awid),
      .i_src_awaddr  (i_src_awaddr),
      .i_src_awlen   (i_src_awlen),
      .i_src_awsize  (i_src_awsize),
      .i_src_awburst (i_src_awburst),
      .i_src_awlock  (i_src_awlock),
      .i_src_awcache (i_src_awcache),
      .i_src_awprot  (i_src_awprot),
      .i_src_awqos   (i_src_awqos),
      .i_src_awregion(i_src_awregion),
      .i_src_awuser  (i_src_awuser),
      .i_src_wvalid  (i_src_wvalid),
      .o_src_wready  (o_src_wready),
      .i_src_wdata   (i_src_wdata),
      .i_src_wstrb   (i_src_wstrb),
      .i_src_wlast   (i_src_wlast),
      .i_src_wuser   (i_src_wuser),
      .o_src_bvalid  (o_src_bvalid),
      .i_src_bready  (i_src_bready),
      .o_src_bid     (o_src_bid),
      .o_src_bresp   (o_src_bresp),
      .o_src_buser   (o_src_buser),
      .i_src_arvalid (i_src_arvalid),
      .o_src_arready (o_src_arready),
      .i_src_arid    (i_src_arid),
      .i_src_araddr  (i_src_araddr),
      .i_src_arlen   (i_src_arlen),
      .i_src_arsize  (i_src_arsize),
      .i_src_arburst (i_src_arburst),
      .i_src_arlock  (i_src_arlock),
      .i_src_arcache (i_src_arcache),
      .i_src_arprot  (i_src_arprot),
      .i_src_arqos   (i_src_arqos),
      .i_src_arregion(i_src_arregion),
      .i_src_aruser  (i_src_aruser),
      .o_src_rvalid  (o_src_rvalid),
      .i_src_rready  (i_src_rready),
      .o_src_rid     (o_src_rid),
      .o_src_rdata   (o_src_rdata),
      .o_src_rresp   (o_src_rresp),
      .o_src_rlast   (o_src_rlast),
      .o_src_ruser   (o_src_ruser),
      .o_dst_awvalid (o_dst_awvalid),
      .i_dst_awready (i_dst_awready),
      .o_dst_awid    (o_dst_awid),
      .o_dst_awaddr  (o_dst_awaddr),
      .o_dst_awlen   (o_dst_awlen),
      .o_dst_awsize  (o_dst_awsize),
      .o_dst_awburst (o_dst_awburst),
      .o_dst_awlock  (o_dst_awlock),
      .o_dst_awcache (o_dst_awcache),
      .o_dst_awprot  (o_dst_awprot),
      .o_dst_awqos   (o_dst_awqos),
      .o_dst_awregion(o_dst_awregion),
      .o_dst_awuser  (o_dst_awuser),
      .o_dst_wvalid  (o_dst_wvalid),
      .i_dst_wready  (i_dst_wready),
      .o_dst_wdata   (o_dst_wdata),
      .o_dst_wstrb   (o_dst_wstrb),
      .o_dst_wlast   (o_dst_wlast),
      .o_dst_wuser   (o_dst_wuser),
      .i_dst_bvalid  (i_dst_bvalid),
      .o_dst_bready  (o_dst_bready),
      .i_dst_bid     (i_dst_bid),
      .i_dst_bresp   (i_dst_bresp),
      .i_dst_buser   (i_dst_buser),
      .o_dst_arvalid (o_dst_arvalid),
      .i_dst_arready (i_dst_arready),
      .o_dst_arid    (o_dst_arid),
      .o_dst_araddr  (o_dst_araddr),
      .o_dst_arlen   (o_dst_arlen),
      .o_dst_arsize  (o_dst_arsize),
      .o_dst_arburst (o_dst_arburst),
      .o_dst_arlock  (o_dst_arlock),
      .o_dst_arcache (o_dst_arcache),
      .o_dst_arprot  (o_dst_arprot),
      .o_dst_arqos   (o_dst_arqos),
      .o_dst_arregion(o_dst_arregion),
      .o_dst_aruser  (o_dst_aruser),
      .i_dst_rvalid  (i_dst_rvalid),
      .o_dst_rready  (o_dst_rready),
      .i_dst_rid     (i_dst_rid),
      .i_dst_rdata   (i_dst_rdata),
      .i_dst_rresp   (i_dst_rresp),
      .i_dst_rlast   (i_dst_rlast),
      .i_dst_ruser   (i_dst_ruser)
  );

  wire [AwWidth-1:0] src_aw_pack = {
    i_src_awid,
    i_src_awaddr,
    i_src_awlen,
    i_src_awsize,
    i_src_awburst,
    i_src_awlock,
    i_src_awcache,
    i_src_awprot,
    i_src_awqos,
    i_src_awregion,
    i_src_awuser
  };
  wire [AwWidth-1:0] dst_aw_pack = {
    o_dst_awid,
    o_dst_awaddr,
    o_dst_awlen,
    o_dst_awsize,
    o_dst_awburst,
    o_dst_awlock,
    o_dst_awcache,
    o_dst_awprot,
    o_dst_awqos,
    o_dst_awregion,
    o_dst_awuser
  };
  wire [WWidth-1:0] src_w_pack = {i_src_wdata, i_src_wstrb, i_src_wlast, i_src_wuser};
  wire [WWidth-1:0] dst_w_pack = {o_dst_wdata, o_dst_wstrb, o_dst_wlast, o_dst_wuser};
  wire [BWidth-1:0] dst_b_pack = {i_dst_bid, i_dst_bresp, i_dst_buser};
  wire [BWidth-1:0] src_b_pack = {o_src_bid, o_src_bresp, o_src_buser};
  wire [AwWidth-1:0] src_ar_pack = {
    i_src_arid,
    i_src_araddr,
    i_src_arlen,
    i_src_arsize,
    i_src_arburst,
    i_src_arlock,
    i_src_arcache,
    i_src_arprot,
    i_src_arqos,
    i_src_arregion,
    i_src_aruser
  };
  wire [AwWidth-1:0] dst_ar_pack = {
    o_dst_arid,
    o_dst_araddr,
    o_dst_arlen,
    o_dst_arsize,
    o_dst_arburst,
    o_dst_arlock,
    o_dst_arcache,
    o_dst_arprot,
    o_dst_arqos,
    o_dst_arregion,
    o_dst_aruser
  };
  wire [RWidth-1:0] dst_r_pack = {i_dst_rid, i_dst_rdata, i_dst_rresp, i_dst_rlast, i_dst_ruser};
  wire [RWidth-1:0] src_r_pack = {o_src_rid, o_src_rdata, o_src_rresp, o_src_rlast, o_src_ruser};

  generate
    if (!COVER_MODE) begin : g_safety
      wire preset_src_chain0 = power_on_src.chain_q[0];
      wire preset_dst_chain0 = power_on_dst.chain_q[0];
      always_comb begin
        if (!f_init_done) begin
          p_power_on : assert (src_rst && dst_rst && rst_core_q && cpu_rst_q);
        end else begin
          // Free POR presets both reset registers and samplers, and clears both
          // hold acknowledgements deterministically with zero stale hold.
          if (preset_src) begin
            p_por_clears_hold_soc :
            assert (rst_core_q && (src_sync_q == 2'b11) && !hold_soc &&
                    !core_hold_soc.req_toggle_q && !core_hold_soc.src_rst_prev_q &&
                    (core_hold_soc.ack_sync_q == 2'b00) &&
                    (core_hold_cpu.observe_q == 2'b00 || !preset_dst) &&
                    (core_hold_cpu.req_sync_q == 2'b00 || !preset_dst) &&
                    (!core_hold_cpu.ack_toggle_q || !preset_dst));
          end
          if (preset_dst) begin
            p_por_clears_hold_dst :
            assert (cpu_rst_q && (dst_sync_q == 2'b11) && !hold_cpu &&
                    !core_hold_cpu.req_toggle_q && !core_hold_cpu.src_rst_prev_q &&
                    (core_hold_cpu.ack_sync_q == 2'b00) &&
                    (core_hold_soc.observe_q == 2'b00 || !preset_src) &&
                    (core_hold_soc.req_sync_q == 2'b00 || !preset_src) &&
                    (!core_hold_soc.ack_toggle_q || !preset_src));
          end
          p_por_src_shift : assert (!(preset_src_chain0 && !preset_src));
          p_por_dst_shift : assert (!(preset_dst_chain0 && !preset_dst));
          // Once a reset is inactive, no stale toggle hold can remain or reassert.
          if (!rst_core_q) begin
            p_no_late_hold_soc :
            assert (!hold_soc && (core_hold_soc.req_toggle_q == core_hold_soc.ack_toggle_q) &&
                    (core_hold_soc.ack_sync_q == {2{core_hold_soc.req_toggle_q}}));
          end
          if (!cpu_rst_q) begin
            p_no_late_hold_cpu :
            assert (!hold_cpu && (core_hold_cpu.req_toggle_q == core_hold_cpu.ack_toggle_q) &&
                    (core_hold_cpu.ack_sync_q == {2{core_hold_cpu.req_toggle_q}}));
          end

          // Each domain's local reset clears its FIFO side before releasing.
          if (src_rst) begin
            if (!u_reset_pair.reset_a.chain_q[0] && !use_dma_src_skew)
              p_direct_src_cleared : assert (src_cleared_q);
            if (!u_reset_pair.reset_a.chain_q[3] && !preset_src_chain0 && use_dma_src_skew)
              p_skew_src_cleared : assert (src_cleared_q);
          end
          if (dst_rst) begin
            if (!u_reset_pair.reset_b.chain_q[0] && !use_dma_src_skew)
              p_direct_dst_cleared : assert (dst_cleared_q);
            if (!u_reset_pair.reset_b.chain_q[3] && !preset_dst_chain0 && use_dma_src_skew)
              p_skew_dst_cleared : assert (dst_cleared_q);
          end

          // Unconditional pipeline-catchup invariants across the 2-stage
          // synchronizers and registered reset flops.
          if (preset_src) begin
            p_src_por_sync : assert (src_sync_q == 2'b11 && rst_core_q);
          end else begin
            if (!u_reset_pair.reset_a.chain_q[0] && pair_a_rst)
              p_src_sync0_pair : assert (src_sync_q[0]);
            if (!u_reset_pair.reset_a.chain_q[1] && pair_a_rst)
              p_src_sync1_pair : assert (src_sync_q[1]);
            if (!u_reset_pair.reset_a.chain_q[2] && pair_a_rst)
              p_src_reg_pair : assert (rst_core_q);
          end
          if (preset_dst) begin
            p_dst_por_sync : assert (dst_sync_q == 2'b11 && cpu_rst_q);
          end else begin
            if (!u_reset_pair.reset_b.chain_q[0] && pair_b_rst)
              p_dst_sync0_pair : assert (dst_sync_q[0]);
            if (!u_reset_pair.reset_b.chain_q[1] && pair_b_rst)
              p_dst_sync1_pair : assert (dst_sync_q[1]);
            if (!u_reset_pair.reset_b.chain_q[2] && pair_b_rst) p_dst_reg_pair : assert (cpu_rst_q);
          end
          // Whenever both FIFO sides are live the functional checker must be
          // enabled, including after a new request that has yet to reach the
          // pins. With registered resets the pin window alone provides that.
          if (!src_rst && !dst_rst) begin
            p_both_live_implies_active :
            assert (domain_active && (!use_dma_src_skew || pin_window_overlapped));
          end
          // The latest edge in reset covers the edges counted since a request.
          if (src_cleared_q) p_src_cleared_covers : assert (src_pin_cleared_q);
          if (dst_cleared_q) p_dst_cleared_covers : assert (dst_pin_cleared_q);
          // Pin-window invariants. One observation alone leaves its own side
          // held and cleared. An acknowledged request implies the peer's
          // observation. A side that is held again before its next edge still
          // has its pair asserted, so a peer dipping low is about to be held.
          if (use_dma_src_skew) begin
            if (pin_src_seen && !pin_dst_seen)
              p_pin_src_first : assert (src_rst && src_pin_cleared_q);
            if (pin_dst_seen && !pin_src_seen)
              p_pin_dst_first : assert (dst_rst && dst_pin_cleared_q);
            if (src_rst_acked) p_pin_src_acked : assert (pin_dst_seen && src_pin_cleared_q);
            if (dst_rst_acked) p_pin_dst_acked : assert (pin_src_seen && dst_pin_cleared_q);
            if (core_hold_soc.src_rst_prev_q) p_pin_src_prev : assert (src_pin_cleared_q);
            if (core_hold_cpu.src_rst_prev_q) p_pin_dst_prev : assert (dst_pin_cleared_q);
            if (pin_src_seen && preset_src) p_pin_src_por : assert (src_pin_cleared_q);
            if (pin_dst_seen && preset_dst) p_pin_dst_por : assert (dst_pin_cleared_q);
            if (pin_window_overlapped && src_rst && !dst_rst && !src_pin_cleared_q)
              p_pin_dst_dip : assert (dst_sync_q[0] && pair_b_rst);
            if (pin_window_overlapped && dst_rst && !src_rst && !dst_pin_cleared_q)
              p_pin_src_dip : assert (src_sync_q[0] && pair_a_rst);
          end else begin
            p_direct_monitors_agree :
            assert ((pin_src_seen == win_src_seen) && (pin_dst_seen == win_dst_seen));
          end
          // Wait for overlap before releasing once the pair/sampler/POR pipeline drains.
          if (use_dma_src_skew) begin
            if (!win_src_seen && !pair_a_rst && (src_sync_q == 2'b00) && !preset_src)
              p_soc_held_before_src_seen : assert (rst_core_q);
            if (!win_dst_seen && !pair_b_rst && (dst_sync_q == 2'b00) && !preset_dst)
              p_cpu_held_before_dst_seen : assert (cpu_rst_q);
            if (rst_core_q && core_hold_soc.src_rst_prev_q &&
                (core_hold_soc.req_toggle_q == core_hold_soc.ack_toggle_q) &&
                !u_reset_pair.reset_b.chain_q[PairStages-1])
              p_soc_ack_implies_dst_seen : assert (win_dst_seen);
            if (cpu_rst_q && core_hold_cpu.src_rst_prev_q &&
                (core_hold_cpu.req_toggle_q == core_hold_cpu.ack_toggle_q) &&
                !u_reset_pair.reset_a.chain_q[PairStages-1])
              p_cpu_ack_implies_src_seen : assert (win_src_seen);
            if (!src_rst && !pair_a_rst && (src_sync_q == 2'b00) && !preset_src)
              p_src_rel_has_overlap : assert (win_src_seen && win_dst_seen);
            if (!dst_rst && !pair_b_rst && (dst_sync_q == 2'b00) && !preset_dst)
              p_dst_rel_has_overlap : assert (win_src_seen && win_dst_seen);
            if (!win_dst_seen && !pair_a_rst && (src_sync_q == 2'b00) && !preset_src)
              p_soc_held_before_dst_seen : assert (rst_core_q);
            if (!win_src_seen && !pair_b_rst && (dst_sync_q == 2'b00) && !preset_dst)
              p_cpu_held_before_src_seen : assert (cpu_rst_q);
          end else begin
            if (!win_src_seen) p_direct_src_progress : assert (u_reset_pair.reset_a.chain_q[1]);
            if (!win_dst_seen) p_direct_dst_progress : assert (u_reset_pair.reset_b.chain_q[1]);
            if (!win_src_seen || !win_dst_seen) begin
              p_direct_dst_held : assert (dst_rst);
              p_direct_src_held : assert (src_rst);
            end
          end
          // Toggle-handshake inductive invariants hold for both mux settings.
          if (!src_sync_q[1] && rst_core_q)
            p_soc_prev_rst_inv : assert (core_hold_soc.src_rst_prev_q);
          if (!dst_sync_q[1] && cpu_rst_q)
            p_cpu_prev_rst_inv : assert (core_hold_cpu.src_rst_prev_q);
          if (core_hold_soc.req_toggle_q != core_hold_soc.ack_toggle_q) begin
            p_soc_toggle_sync_inv :
            assert ((core_hold_soc.ack_sync_q == {2{core_hold_soc.ack_toggle_q}}) &&
                    ((core_hold_soc.req_sync_q[0] == core_hold_soc.req_toggle_q) ||
                     (core_hold_soc.req_sync_q == {2{core_hold_soc.ack_toggle_q}})) &&
                    rst_core_q && core_hold_soc.src_rst_prev_q);
          end
          if (core_hold_soc.req_toggle_q == core_hold_soc.ack_toggle_q) begin
            p_soc_toggle_ack_inv :
            assert (((core_hold_soc.ack_sync_q[0] == core_hold_soc.ack_toggle_q) ||
                     (core_hold_soc.ack_sync_q == {2{~core_hold_soc.ack_toggle_q}})) &&
                    (core_hold_soc.src_rst_prev_q ||
                     (core_hold_soc.ack_sync_q == {2{core_hold_soc.ack_toggle_q}})) &&
                    (core_hold_soc.req_sync_q == {2{core_hold_soc.req_toggle_q}}));
          end
          if (core_hold_cpu.req_toggle_q != core_hold_cpu.ack_toggle_q) begin
            p_cpu_toggle_sync_inv :
            assert ((core_hold_cpu.ack_sync_q == {2{core_hold_cpu.ack_toggle_q}}) &&
                    ((core_hold_cpu.req_sync_q[0] == core_hold_cpu.req_toggle_q) ||
                     (core_hold_cpu.req_sync_q == {2{core_hold_cpu.ack_toggle_q}})) &&
                    cpu_rst_q && core_hold_cpu.src_rst_prev_q);
          end
          if (core_hold_cpu.req_toggle_q == core_hold_cpu.ack_toggle_q) begin
            p_cpu_toggle_ack_inv :
            assert (((core_hold_cpu.ack_sync_q[0] == core_hold_cpu.ack_toggle_q) ||
                     (core_hold_cpu.ack_sync_q == {2{~core_hold_cpu.ack_toggle_q}})) &&
                    (core_hold_cpu.src_rst_prev_q ||
                     (core_hold_cpu.ack_sync_q == {2{core_hold_cpu.ack_toggle_q}})) &&
                    (core_hold_cpu.req_sync_q == {2{core_hold_cpu.req_toggle_q}}));
          end
        end
      end

      // A reset copy sets immediately on assertion. Otherwise it holds
      // between edges and samples the early tap on each local edge.
      // Check in always_comb against gclk-registered prev_* values so
      // formalff -clk2ff cannot gate these checks off.
      logic prev_pair_a_rst_next = 1'b1;
      logic prev_pair_b_rst_next = 1'b1;
      logic prev_pair_a_rst = 1'b1;
      logic prev_pair_b_rst = 1'b1;
      always_ff @(posedge gclk) begin
        prev_pair_a_rst_next <= pair_a_rst_next;
        prev_pair_b_rst_next <= pair_b_rst_next;
        prev_pair_a_rst      <= pair_a_rst;
        prev_pair_b_rst      <= pair_b_rst;
      end
      always_comb begin
        // No reset pin may fall before both clocks have sampled both pins high in
        // the same window, whether or not a new request is already pending.
        if (f_init_done && ((prev_src_rst && !src_rst) || (prev_dst_rst && !dst_rst))) begin
          p_overlap_before_release : assert (pin_src_seen && pin_dst_seen);
          // With no request pending in the pair, sampler or power-on pipeline,
          // that overlap must also be newer than the last request.
          if (!use_dma_src_skew ||
              (!pair_a_rst && !pair_b_rst && (src_sync_q == 2'b00) && (dst_sync_q == 2'b00) &&
               !preset_src && !preset_dst)) begin
            p_fresh_overlap_before_release : assert (win_src_seen && win_dst_seen);
          end
        end
        if (f_init_done && !i_arst) begin
          p_a_copy_lockstep :
          assert (pair_a_rst == (src_clk_rose ? prev_pair_a_rst_next : prev_pair_a_rst));
          p_b_copy_lockstep :
          assert (pair_b_rst == (dst_clk_rose ? prev_pair_b_rst_next : prev_pair_b_rst));
        end
      end
      always_comb begin
        if (f_init_done) begin
          if (i_arst) begin
            p_reset_pair_async_assert :
            assert (pair_a_rst && pair_b_rst && pair_a_rst_next && pair_b_rst_next);
          end
          // A stage can release only after its predecessor across all STAGES=5 stages.
          p_inv_rst_a_shift :
          assert ((u_reset_pair.reset_a.chain_q[PairStages-2:0] &
                   ~u_reset_pair.reset_a.chain_q[PairStages-1:1]) == '0);
          p_inv_rst_b_shift :
          assert ((u_reset_pair.reset_b.chain_q[PairStages-2:0] &
                   ~u_reset_pair.reset_b.chain_q[PairStages-1:1]) == '0);
          p_inv_peer_a_shift :
          assert ((u_reset_pair.peer_a.chain_q[PairStages-2:0] &
                   ~u_reset_pair.peer_a.chain_q[PairStages-1:1]) == '0);
          p_inv_peer_b_shift :
          assert ((u_reset_pair.peer_b.chain_q[PairStages-2:0] &
                   ~u_reset_pair.peer_b.chain_q[PairStages-1:1]) == '0);

          // The peer chain starts no earlier than the local one and
          // shifts on the same edges. Its output covers both resets.
          p_inv_peer_b_covers_a :
          assert ((u_reset_pair.reset_a.chain_q & ~u_reset_pair.peer_b.chain_q) == '0);
          p_inv_peer_a_covers_b :
          assert ((u_reset_pair.reset_b.chain_q & ~u_reset_pair.peer_a.chain_q) == '0);

          if (i_arst) begin
            p_inv_arst_chains :
            assert ((u_reset_pair.reset_a.chain_q == '1) && (u_reset_pair.reset_b.chain_q == '1));
          end
          if (u_reset_pair.a_reset) begin
            p_inv_a_holds_peer_a : assert (u_reset_pair.peer_a.chain_q == '1);
          end
          if (u_reset_pair.b_reset) begin
            p_inv_b_holds_peer_b : assert (u_reset_pair.peer_b.chain_q == '1);
          end
          // Shift monotonicity on the 2-stage samplers when pair is inactive.
          if (src_sync_q[0] && !src_sync_q[1]) p_inv_src_sync_pair : assert (pair_a_rst);
          if (dst_sync_q[0] && !dst_sync_q[1]) p_inv_dst_sync_pair : assert (pair_b_rst);
          if (src_sync_q[1] && (!pair_a_rst || !src_sync_q[0]))
            p_inv_src_sync1_rst : assert (rst_core_q);
          if (dst_sync_q[1] && (!pair_b_rst || !dst_sync_q[0]))
            p_inv_dst_sync1_rst : assert (cpu_rst_q);
          // Overlap observation implies the local FIFO reset edge already happened;
          // once released after overlap, no new request can be pending without clearing seen.
          if (ind_src_quiet_seen && src_rst) p_src_seen_implies_cleared : assert (src_cleared_q);
          if (ind_dst_quiet_seen && dst_rst) p_dst_seen_implies_cleared : assert (dst_cleared_q);
          if (use_dma_src_skew && win_src_seen && src_rst && (src_sync_q != 2'b11 || preset_src))
            p_win_src_por_cleared : assert (src_cleared_q && (!preset_dst || dst_rst));
          if (use_dma_src_skew && win_dst_seen && dst_rst && (dst_sync_q != 2'b11 || preset_dst))
            p_win_dst_por_cleared : assert (dst_cleared_q && (!preset_src || src_rst));
          if (use_dma_src_skew && win_src_seen && pair_a_rst)
            p_win_src_pair_sync_nz : assert (src_sync_q != 2'b00);
          if (use_dma_src_skew && win_dst_seen && pair_b_rst)
            p_win_dst_pair_sync_nz : assert (dst_sync_q != 2'b00);
          if (use_dma_src_skew && ind_src_quiet_seen) p_src_seen_no_pair : assert (!pair_a_rst);
          if (use_dma_src_skew && ind_dst_quiet_seen) p_dst_seen_no_pair : assert (!pair_b_rst);
          if (use_dma_src_skew && ind_src_quiet_seen && !src_rst)
            p_src_post_release_quiet :
            assert (!pair_a_rst && (src_sync_q == 2'b00) && !preset_src && !hold_soc);
          if (use_dma_src_skew && ind_dst_quiet_seen && !dst_rst)
            p_dst_post_release_quiet :
            assert (!pair_b_rst && (dst_sync_q == 2'b00) && !preset_dst && !hold_cpu);
          // Pair assertion propagates through the 2-stage sampler into the reset flop.
          if (!u_reset_pair.reset_a.chain_q[3] && pair_a_rst)
            p_inv_dma_skew_caught_up : assert (rst_core_q);
          if (!u_reset_pair.reset_b.chain_q[3] && pair_b_rst)
            p_inv_cpu_skew_caught_up : assert (cpu_rst_q);
          if (use_dma_src_skew && !src_rst && dst_rst && !pair_a_rst && !pair_b_rst &&
              (win_src_seen && win_dst_seen))
            p_inv_src_rel_dst_cleared : assert (dst_cleared_q);
          if (use_dma_src_skew && src_rst && !dst_rst && !pair_a_rst && !pair_b_rst &&
              (win_src_seen && win_dst_seen))
            p_inv_dst_rel_src_cleared : assert (src_cleared_q);
        end
      end

      if (CheckAw) begin : g_aw
        axi_cdc_chan_check #(
            .WIDTH(AwWidth),
            .DEPTH(DEPTH)
        ) u_chk (
            .gclk(gclk),
            .f_init_done(f_init_done),
            .domain_active(domain_active),
            .w_in_dip(src_in_dip),
            .r_in_dip(dst_in_dip),
            .w_sync_is_11(src_sync_q == 2'b11),
            .r_sync_is_11(dst_sync_q == 2'b11),
            .rst_pair_active(use_dma_src_skew &&
                             ((pair_a_rst && !src_rst) || (pair_b_rst && !dst_rst))),
            .window_overlapped(pin_window_overlapped),
            .w_acked(src_rst_acked),
            .wclk(i_src_clk),
            .wrst(src_rst),
            .w_cleared_phase(src_cleared_phase),
            .wvalid(i_src_awvalid),
            .wready(o_src_awready),
            .wdata(src_aw_pack),
            .sample_push(i_sample_push),
            .rclk(i_dst_clk),
            .rclk_rose(dst_clk_rose),
            .rrst(dst_rst),
            .prev_rrst(prev_dst_rst),
            .r_cleared_phase(dst_cleared_phase),
            .rvalid(o_dst_awvalid),
            .rready(i_dst_awready),
            .rdata(dst_aw_pack),
            .fifo_wptr_bin(dut.aw_fifo.wptr_bin_q),
            .fifo_wptr_gray(dut.aw_fifo.wptr_gray_q),
            .fifo_rptr_sync0(dut.aw_fifo.sync_rptr.stage_q[0]),
            .fifo_rptr_sync1(dut.aw_fifo.sync_rptr.stage_q[1]),
            .fifo_rptr_bin_w(dut.aw_fifo.rptr_bin_w),
            .fifo_rptr_bin(dut.aw_fifo.rptr_bin_q),
            .fifo_rptr_gray(dut.aw_fifo.rptr_gray_q),
            .fifo_wptr_sync0(dut.aw_fifo.sync_wptr.stage_q[0]),
            .fifo_wptr_sync1(dut.aw_fifo.sync_wptr.stage_q[1]),
            .fifo_rd_issued(dut.aw_fifo.rd_issued_q),
            .fifo_skid_valid(dut.aw_fifo.skid_valid_q),
            .fifo_skid_data0(dut.aw_fifo.skid_data_q[0]),
            .fifo_skid_data1(dut.aw_fifo.skid_data_q[1]),
            .fifo_ram_rdata(dut.aw_fifo.ram_rdata),
            .fifo_ram0(dut.aw_fifo.storage.ram[0]),
            .fifo_ram1(dut.aw_fifo.storage.ram[1]),
            .fifo_ram2(dut.aw_fifo.storage.ram[2]),
            .fifo_ram3(dut.aw_fifo.storage.ram[3])
        );
      end

      if (CheckW) begin : g_w
        axi_cdc_chan_check #(
            .WIDTH(WWidth),
            .DEPTH(DEPTH)
        ) u_chk (
            .gclk(gclk),
            .f_init_done(f_init_done),
            .domain_active(domain_active),
            .w_in_dip(src_in_dip),
            .r_in_dip(dst_in_dip),
            .w_sync_is_11(src_sync_q == 2'b11),
            .r_sync_is_11(dst_sync_q == 2'b11),
            .rst_pair_active(use_dma_src_skew &&
                             ((pair_a_rst && !src_rst) || (pair_b_rst && !dst_rst))),
            .window_overlapped(pin_window_overlapped),
            .w_acked(src_rst_acked),
            .wclk(i_src_clk),
            .wrst(src_rst),
            .w_cleared_phase(src_cleared_phase),
            .wvalid(i_src_wvalid),
            .wready(o_src_wready),
            .wdata(src_w_pack),
            .sample_push(i_sample_push),
            .rclk(i_dst_clk),
            .rclk_rose(dst_clk_rose),
            .rrst(dst_rst),
            .prev_rrst(prev_dst_rst),
            .r_cleared_phase(dst_cleared_phase),
            .rvalid(o_dst_wvalid),
            .rready(i_dst_wready),
            .rdata(dst_w_pack),
            .fifo_wptr_bin(dut.w_fifo.wptr_bin_q),
            .fifo_wptr_gray(dut.w_fifo.wptr_gray_q),
            .fifo_rptr_sync0(dut.w_fifo.sync_rptr.stage_q[0]),
            .fifo_rptr_sync1(dut.w_fifo.sync_rptr.stage_q[1]),
            .fifo_rptr_bin_w(dut.w_fifo.rptr_bin_w),
            .fifo_rptr_bin(dut.w_fifo.rptr_bin_q),
            .fifo_rptr_gray(dut.w_fifo.rptr_gray_q),
            .fifo_wptr_sync0(dut.w_fifo.sync_wptr.stage_q[0]),
            .fifo_wptr_sync1(dut.w_fifo.sync_wptr.stage_q[1]),
            .fifo_rd_issued(dut.w_fifo.rd_issued_q),
            .fifo_skid_valid(dut.w_fifo.skid_valid_q),
            .fifo_skid_data0(dut.w_fifo.skid_data_q[0]),
            .fifo_skid_data1(dut.w_fifo.skid_data_q[1]),
            .fifo_ram_rdata(dut.w_fifo.ram_rdata),
            .fifo_ram0(dut.w_fifo.storage.ram[0]),
            .fifo_ram1(dut.w_fifo.storage.ram[1]),
            .fifo_ram2(dut.w_fifo.storage.ram[2]),
            .fifo_ram3(dut.w_fifo.storage.ram[3])
        );
      end

      if (CheckB) begin : g_b
        axi_cdc_chan_check #(
            .WIDTH(BWidth),
            .DEPTH(DEPTH)
        ) u_chk (
            .gclk(gclk),
            .f_init_done(f_init_done),
            .domain_active(domain_active),
            .w_in_dip(dst_in_dip),
            .r_in_dip(src_in_dip),
            .w_sync_is_11(dst_sync_q == 2'b11),
            .r_sync_is_11(src_sync_q == 2'b11),
            .rst_pair_active(use_dma_src_skew &&
                             ((pair_a_rst && !src_rst) || (pair_b_rst && !dst_rst))),
            .window_overlapped(pin_window_overlapped),
            .w_acked(dst_rst_acked),
            .wclk(i_dst_clk),
            .wrst(dst_rst),
            .w_cleared_phase(dst_cleared_phase),
            .wvalid(i_dst_bvalid),
            .wready(o_dst_bready),
            .wdata(dst_b_pack),
            .sample_push(i_sample_push),
            .rclk(i_src_clk),
            .rclk_rose(src_clk_rose),
            .rrst(src_rst),
            .prev_rrst(prev_src_rst),
            .r_cleared_phase(src_cleared_phase),
            .rvalid(o_src_bvalid),
            .rready(i_src_bready),
            .rdata(src_b_pack),
            .fifo_wptr_bin(dut.b_fifo.wptr_bin_q),
            .fifo_wptr_gray(dut.b_fifo.wptr_gray_q),
            .fifo_rptr_sync0(dut.b_fifo.sync_rptr.stage_q[0]),
            .fifo_rptr_sync1(dut.b_fifo.sync_rptr.stage_q[1]),
            .fifo_rptr_bin_w(dut.b_fifo.rptr_bin_w),
            .fifo_rptr_bin(dut.b_fifo.rptr_bin_q),
            .fifo_rptr_gray(dut.b_fifo.rptr_gray_q),
            .fifo_wptr_sync0(dut.b_fifo.sync_wptr.stage_q[0]),
            .fifo_wptr_sync1(dut.b_fifo.sync_wptr.stage_q[1]),
            .fifo_rd_issued(dut.b_fifo.rd_issued_q),
            .fifo_skid_valid(dut.b_fifo.skid_valid_q),
            .fifo_skid_data0(dut.b_fifo.skid_data_q[0]),
            .fifo_skid_data1(dut.b_fifo.skid_data_q[1]),
            .fifo_ram_rdata(dut.b_fifo.ram_rdata),
            .fifo_ram0(dut.b_fifo.storage.ram[0]),
            .fifo_ram1(dut.b_fifo.storage.ram[1]),
            .fifo_ram2(dut.b_fifo.storage.ram[2]),
            .fifo_ram3(dut.b_fifo.storage.ram[3])
        );
      end

      if (CheckAr) begin : g_ar
        axi_cdc_chan_check #(
            .WIDTH(AwWidth),
            .DEPTH(DEPTH)
        ) u_chk (
            .gclk(gclk),
            .f_init_done(f_init_done),
            .domain_active(domain_active),
            .w_in_dip(src_in_dip),
            .r_in_dip(dst_in_dip),
            .w_sync_is_11(src_sync_q == 2'b11),
            .r_sync_is_11(dst_sync_q == 2'b11),
            .rst_pair_active(use_dma_src_skew &&
                             ((pair_a_rst && !src_rst) || (pair_b_rst && !dst_rst))),
            .window_overlapped(pin_window_overlapped),
            .w_acked(src_rst_acked),
            .wclk(i_src_clk),
            .wrst(src_rst),
            .w_cleared_phase(src_cleared_phase),
            .wvalid(i_src_arvalid),
            .wready(o_src_arready),
            .wdata(src_ar_pack),
            .sample_push(i_sample_push),
            .rclk(i_dst_clk),
            .rclk_rose(dst_clk_rose),
            .rrst(dst_rst),
            .prev_rrst(prev_dst_rst),
            .r_cleared_phase(dst_cleared_phase),
            .rvalid(o_dst_arvalid),
            .rready(i_dst_arready),
            .rdata(dst_ar_pack),
            .fifo_wptr_bin(dut.ar_fifo.wptr_bin_q),
            .fifo_wptr_gray(dut.ar_fifo.wptr_gray_q),
            .fifo_rptr_sync0(dut.ar_fifo.sync_rptr.stage_q[0]),
            .fifo_rptr_sync1(dut.ar_fifo.sync_rptr.stage_q[1]),
            .fifo_rptr_bin_w(dut.ar_fifo.rptr_bin_w),
            .fifo_rptr_bin(dut.ar_fifo.rptr_bin_q),
            .fifo_rptr_gray(dut.ar_fifo.rptr_gray_q),
            .fifo_wptr_sync0(dut.ar_fifo.sync_wptr.stage_q[0]),
            .fifo_wptr_sync1(dut.ar_fifo.sync_wptr.stage_q[1]),
            .fifo_rd_issued(dut.ar_fifo.rd_issued_q),
            .fifo_skid_valid(dut.ar_fifo.skid_valid_q),
            .fifo_skid_data0(dut.ar_fifo.skid_data_q[0]),
            .fifo_skid_data1(dut.ar_fifo.skid_data_q[1]),
            .fifo_ram_rdata(dut.ar_fifo.ram_rdata),
            .fifo_ram0(dut.ar_fifo.storage.ram[0]),
            .fifo_ram1(dut.ar_fifo.storage.ram[1]),
            .fifo_ram2(dut.ar_fifo.storage.ram[2]),
            .fifo_ram3(dut.ar_fifo.storage.ram[3])
        );
      end

      if (CheckR) begin : g_r
        axi_cdc_chan_check #(
            .WIDTH(RWidth),
            .DEPTH(DEPTH)
        ) u_chk (
            .gclk(gclk),
            .f_init_done(f_init_done),
            .domain_active(domain_active),
            .w_in_dip(dst_in_dip),
            .r_in_dip(src_in_dip),
            .w_sync_is_11(dst_sync_q == 2'b11),
            .r_sync_is_11(src_sync_q == 2'b11),
            .rst_pair_active(use_dma_src_skew &&
                             ((pair_a_rst && !src_rst) || (pair_b_rst && !dst_rst))),
            .window_overlapped(pin_window_overlapped),
            .w_acked(dst_rst_acked),
            .wclk(i_dst_clk),
            .wrst(dst_rst),
            .w_cleared_phase(dst_cleared_phase),
            .wvalid(i_dst_rvalid),
            .wready(o_dst_rready),
            .wdata(dst_r_pack),
            .sample_push(i_sample_push),
            .rclk(i_src_clk),
            .rclk_rose(src_clk_rose),
            .rrst(src_rst),
            .prev_rrst(prev_src_rst),
            .r_cleared_phase(src_cleared_phase),
            .rvalid(o_src_rvalid),
            .rready(i_src_rready),
            .rdata(src_r_pack),
            .fifo_wptr_bin(dut.r_fifo.wptr_bin_q),
            .fifo_wptr_gray(dut.r_fifo.wptr_gray_q),
            .fifo_rptr_sync0(dut.r_fifo.sync_rptr.stage_q[0]),
            .fifo_rptr_sync1(dut.r_fifo.sync_rptr.stage_q[1]),
            .fifo_rptr_bin_w(dut.r_fifo.rptr_bin_w),
            .fifo_rptr_bin(dut.r_fifo.rptr_bin_q),
            .fifo_rptr_gray(dut.r_fifo.rptr_gray_q),
            .fifo_wptr_sync0(dut.r_fifo.sync_wptr.stage_q[0]),
            .fifo_wptr_sync1(dut.r_fifo.sync_wptr.stage_q[1]),
            .fifo_rd_issued(dut.r_fifo.rd_issued_q),
            .fifo_skid_valid(dut.r_fifo.skid_valid_q),
            .fifo_skid_data0(dut.r_fifo.skid_data_q[0]),
            .fifo_skid_data1(dut.r_fifo.skid_data_q[1]),
            .fifo_ram_rdata(dut.r_fifo.ram_rdata),
            .fifo_ram0(dut.r_fifo.storage.ram[0]),
            .fifo_ram1(dut.r_fifo.storage.ram[1]),
            .fifo_ram2(dut.r_fifo.storage.ram[2]),
            .fifo_ram3(dut.r_fifo.storage.ram[3])
        );
      end
    end
  endgenerate

  generate
    if (COVER_MODE) begin : g_covers
      logic [CountBits-1:0] sat_aw_pushes = '0;
      logic [CountBits-1:0] sat_aw_pops = '0;
      logic [CountBits-1:0] sat_r_pops = '0;
      logic aw_delivered = 1'b0, w_delivered = 1'b0, b_delivered = 1'b0;
      logic ar_delivered = 1'b0, r_delivered = 1'b0;
      logic prev_dst_awvalid = 1'b0;
      logic saw_dma_skew_midflight_rst = 1'b0;
      logic saw_dma_skew_both_asserted = 1'b0;
      logic src_pushed_post_skew = 1'b0;
      logic aw_delivered_post_skew = 1'b0;
      logic saw_stopped_clock_in_rst = 1'b0;
      logic saw_dma_hold = 1'b0;
      logic saw_asym_src_released_dst_paused = 1'b0;
      logic saw_por_outlived_arst = 1'b0;
      logic pins_fell_in_request = 1'b0;
      logic push_in_request_dip = 1'b0;
      logic [2:0] dst_stopped_in_rst_ticks = '0;

      always_ff @(posedge i_src_clk) begin
        if (src_rst) begin
          sat_aw_pushes        <= '0;
          sat_r_pops           <= '0;
          b_delivered          <= 1'b0;
          r_delivered          <= 1'b0;
          src_pushed_post_skew <= 1'b0;
        end else begin
          if (i_src_awvalid && o_src_awready) begin
            if (sat_aw_pushes != {CountBits{1'b1}}) begin
              sat_aw_pushes <= sat_aw_pushes + CountBits'(1);
            end
            if (saw_dma_skew_both_asserted) src_pushed_post_skew <= 1'b1;
          end
          if (o_src_bvalid && i_src_bready) b_delivered <= 1'b1;
          if (o_src_rvalid && i_src_rready) begin
            r_delivered <= 1'b1;
            if (sat_r_pops != {CountBits{1'b1}}) sat_r_pops <= sat_r_pops + CountBits'(1);
          end
        end
      end

      always_ff @(posedge i_dst_clk) begin
        if (dst_rst) begin
          sat_aw_pops            <= '0;
          aw_delivered           <= 1'b0;
          aw_delivered_post_skew <= 1'b0;
          w_delivered            <= 1'b0;
          ar_delivered           <= 1'b0;
        end else begin
          if (o_dst_awvalid && i_dst_awready) begin
            aw_delivered <= 1'b1;
            if (saw_dma_skew_both_asserted && src_pushed_post_skew) begin
              aw_delivered_post_skew <= 1'b1;
            end
            if (sat_aw_pops != {CountBits{1'b1}}) begin
              sat_aw_pops <= sat_aw_pops + CountBits'(1);
            end
          end
          if (o_dst_wvalid && i_dst_wready) w_delivered <= 1'b1;
          if (o_dst_arvalid && i_dst_arready) ar_delivered <= 1'b1;
        end
      end

      // The checker is enabled for an address accepted while both registered
      // pins complete a release after a new request has already arrived.
      always_ff @(posedge i_src_clk) begin
        if (pins_fell_in_request && !src_rst && !dst_rst && i_arst && domain_active &&
            i_src_awvalid && o_src_awready)
          push_in_request_dip <= 1'b1;
      end

      always_ff @(posedge gclk) begin
        prev_dst_awvalid <= o_dst_awvalid;
        if (f_init_done) begin
          pins_fell_in_request <= use_dma_src_skew && i_arst && !src_rst && !dst_rst &&
              (pins_fell_in_request || (prev_src_rst && prev_dst_rst));
          if (use_dma_src_skew && prev_dst_awvalid && i_arst && !src_rst && pair_b_rst) begin
            saw_dma_skew_midflight_rst <= 1'b1;
          end
          if (use_dma_src_skew && saw_dma_skew_midflight_rst && src_rst && dst_rst) begin
            saw_dma_skew_both_asserted <= 1'b1;
          end
          if (use_dma_src_skew && saw_dma_skew_both_asserted && !pair_a_rst &&
              (src_sync_q == 2'b00) && hold_soc && src_rst && dst_rst &&
              dst_stopped_in_rst_ticks >= 3'd6)
            saw_dma_hold <= 1'b1;
          if (use_dma_src_skew && prev_src_rst && !src_rst && dst_rst && !dst_clk_rose)
            saw_asym_src_released_dst_paused <= 1'b1;
          if (use_dma_src_skew && !i_arst && i_por) saw_por_outlived_arst <= 1'b1;
          if (dst_stopped_in_rst_ticks == 3'd6) begin
            saw_stopped_clock_in_rst <= 1'b1;
          end
          if (dst_rst && !dst_clk_rose) begin
            if (dst_stopped_in_rst_ticks != 3'd7) begin
              dst_stopped_in_rst_ticks <= dst_stopped_in_rst_ticks + 3'd1;
            end
          end else begin
            dst_stopped_in_rst_ticks <= '0;
          end
        end
      end

      always_comb begin
        if (f_init_done) begin
          // Reach simultaneous bidirectional delivery across all five AXI channels.
          c_all_five_channels_delivered :
          cover (!use_div && aw_delivered && w_delivered && b_delivered && ar_delivered &&
                 r_delivered);

          // Reach full four-entry backpressure on AW at READY_MARGIN=0.
          c_aw_full_backpressure :
          cover (!use_div && !src_rst && !o_src_awready &&
                 ((sat_aw_pushes - sat_aw_pops) >= CountBits'(DEPTH)));

          // Reach RAM-entry reuse (>= DEPTH + 1 pushes and pops) on AW across 1:1, 2:1,
          // and 1:2 divided-clock ratios (excluding phase 3), plus R-channel reuse.
          c_aw_ram_reuse_1to1 :
          cover (use_div && (i_clk_ratio == 2'd0) && (sat_aw_pops >= CountBits'(DEPTH + 1)));
          c_aw_ram_reuse_2to1 :
          cover (use_div && (i_clk_ratio == 2'd1) && (i_init_phase != 2'd3) &&
                 (sat_aw_pops >= CountBits'(DEPTH + 1)));
          c_aw_ram_reuse_1to2 :
          cover (use_div && (i_clk_ratio == 2'd2) && (i_init_phase != 2'd3) &&
                 (sat_aw_pops >= CountBits'(DEPTH + 1)));
          c_r_ram_reuse : cover (!use_div && (sat_r_pops >= CountBits'(DEPTH + 1)));

          // Reach staggered reset release where source pushes before destination reset clears.
          c_staggered_reset_crossing :
          cover (!use_div && !src_rst && dst_rst && (sat_aw_pushes != '0));

          // Reach mid-traffic runtime reset with registered domain resets both
          // asserting, followed by a fresh post-release push and delivery.
          c_post_traffic_dma_skew_reset_recovery :
          cover (!use_div && saw_dma_skew_both_asserted && !src_rst && !dst_rst &&
                 aw_delivered_post_skew);

          // Reach a request that arrives just before both registered pins fall.
          // They accept an address while low, then rise for the new request.
          c_request_during_release : cover (!use_div && push_in_request_dip && src_rst && dst_rst);

          // The source pair has released with the destination parked.
          // Resume both clocks and deliver another address.
          c_dma_hold_recovery :
          cover (!use_div && saw_dma_hold && !src_rst && !dst_rst && aw_delivered);
          // Reach stopped destination clock held safely in reset across >= 6 ticks before release.
          c_stopped_clock_reset_hold :
          cover (!use_div && saw_stopped_clock_in_rst && !src_rst && !dst_rst && aw_delivered);
          // Witness source releasing while destination is paused in reset, followed by clean release.
          c_asymmetric_release_no_deadlock :
          cover (!use_div && saw_asym_src_released_dst_paused && !src_rst && !dst_rst &&
                 aw_delivered);
          // Witness POR staying asserted after i_arst drops followed by clean release and delivery.
          c_por_outlives_arst_recovery :
          cover (!use_div && saw_por_outlived_arst && !src_rst && !dst_rst && aw_delivered);
        end
      end
    end
  endgenerate

endmodule
