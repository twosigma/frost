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

// Committed crypto stream. One address per group (per aligned 64-bit pair
// for Zvbc, per aligned 256-bit dual group for VLEN>=256 AES and SHA-256),
// direct extract-stage launch for AES/GHASH/Zvbc (stage-3 S=4 bypass),
// stage-4 S=5 bypass for non-split SHA-2, and one common ordered write port.
// The VIQ qualifies replacement on the last address or during drain. See
// vec_unit for the matching layout and minimum RAW separation checks.
module vec_crypto_exec #(
    parameter int unsigned VLEN = 256,
    parameter bit VRF_REG_DATA = 1'b0,
    localparam int unsigned Bytes = VLEN / 8,
    localparam int unsigned LaneBits = $clog2(VLEN / 64)
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [31:0] i_insn,
    input logic [1:0] i_sew,
    input logic [15:0] i_vl,
    i_vstart,
    input logic [63:0] i_scalar,
    output logic o_pmu_crypto,
    output logic o_idle,
    output logic o_stream_ready,
    output logic o_final_read,
    output logic [3:0][4:0] o_raddr,
    input logic [3:0][VLEN-1:0] i_rdata,
    output logic o_we,
    output logic [4:0] o_waddr,
    output logic [VLEN-1:0] o_wdata,
    output logic [Bytes-1:0] o_wbe
);
  localparam int unsigned ReadStages = VRF_REG_DATA ? 2 : 1;
  localparam int unsigned Drain = ReadStages + 1 + 4 + 1;
  localparam int unsigned BypW = (VLEN == 128) ? 128 : 256;
  typedef enum logic [1:0] {
    IDLE,
    READ,
    DRAIN
  } state_e;
  state_e state;
  logic [31:0] insn_q;
  logic [1:0] sew_q;
  logic [15:0] idx_q, last_idx_q;
  logic [63:0] scalar_q;
  logic first_q, pause_q, final_q, vstart_odd_q, vl_odd_q;
  logic [4:0] offset;
  logic carry, split, in_ghash, in_dual;
  logic [15:0] vl_m1, start_idx, last_idx, next_idx;
  assign carry = i_insn[6:0] == 7'h57;
  assign split = VLEN == 128 && !carry && i_sew == 3;
  assign in_ghash = !carry &&
      (i_insn[31:26] == 6'h2c || (i_insn[31:26] == 6'h28 && i_insn[19:15] == 5'd17));
  assign in_dual = (VLEN >= 256) && !carry && !in_ghash && (i_sew == 2'd2);
  assign offset = 5'(i_vstart >> (i_sew == 3 ? LaneBits : LaneBits + 1));
  assign vl_m1 = i_vl - 16'd1;
  assign start_idx = carry ? {i_vstart[15:1], 1'b0} : in_dual ? {i_vstart[15:3], 3'b000} : i_vstart;
  assign last_idx = carry ? {vl_m1[15:1], 1'b0} :
      in_dual ? {vl_m1[15:3], 3'b000} : (i_vl - (split ? 16'd2 : 16'd4));
  logic [Drain+1:0] last_q;
  logic clmul, scalar_key, sha, ghash, split_group, dual_op;
  logic [5:0] f6;
  logic [4:0] vs1;
  logic [1:0] word_q;
  logic [LaneBits-1:0] lane;
  logic [3:0][4:0] raddr_q;
  logic read_fire, last_read, accept, next_reg;
  assign f6 = insn_q[31:26];
  assign vs1 = insn_q[19:15];
  assign clmul = insn_q[6:0] == 7'h57;
  assign scalar_key = !clmul && f6 == 6'h29;
  assign sha = !clmul && f6 >= 6'h2d;
  assign ghash = !clmul && (f6 == 6'h2c || (f6 == 6'h28 && vs1 == 17));
  assign split_group = VLEN == 128 && !clmul && sew_q == 3;
  assign dual_op = (VLEN >= 256) && !clmul && !ghash && (sew_q == 2'd2);
  assign word_q = split_group ? idx_q[1:0] : 2'd0;
  assign lane = sew_q == 3 ? idx_q[LaneBits-1:0] : idx_q[LaneBits:1];
  assign next_reg = int'(lane) + (((!clmul && sew_q == 3) || dual_op) ? 4 : 2) >= VLEN / 64;
  assign o_raddr = raddr_q;
  assign read_fire = state == READ && !pause_q;
  assign next_idx = idx_q + (dual_op ? 16'd8 : (clmul || split_group) ? 16'd2 : 16'd4);
  assign last_read = read_fire && final_q;
  assign o_final_read = last_read;
  assign o_stream_ready = VRF_REG_DATA &&
      (split_group ? (state == DRAIN && split) : (last_read || state == DRAIN));
  assign o_idle = state == IDLE;
  assign accept = i_valid && (o_idle || o_stream_ready);

  // The final marker belongs to the youngest descriptor. Replacement
  // cancels only that marker, never an older request or pending write.
  logic split_high;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      state  <= IDLE;
      last_q <= '0;
    end else if (accept) begin
      state  <= i_vstart < i_vl ? READ : IDLE;
      last_q <= '0;
    end else begin
      last_q <= {last_q[Drain:0], last_read};
      if (last_read) state <= DRAIN;
      else if (split_group ? last_q[Drain+1] : last_q[Drain-1]) state <= IDLE;
    end
  end

  // Reads see the pre-edge VRF. Address registers advance only on register
  // boundaries. A broadcast requests the low key group on the first read
  // even on restart, then parks that port at zero.
  always_ff @(posedge i_clk) begin
    if (accept) begin
      insn_q <= i_insn;
      sew_q <= i_sew;
      idx_q <= start_idx;
      last_idx_q <= last_idx;
      final_q <= start_idx == last_idx;
      vstart_odd_q <= carry ? i_vstart[0] : i_vstart[2];
      vl_odd_q <= carry ? i_vl[0] : i_vl[2];
      scalar_q <= i_scalar;
      first_q <= 1'b1;
      pause_q <= 1'b0;
      raddr_q[0] <= i_insn[24:20] + (i_insn[31:26] == 6'h29 ? 5'd0 : offset);
      raddr_q[1] <= i_insn[19:15] + offset;
      raddr_q[2] <= i_insn[11:7] + offset;
      raddr_q[3] <= 5'd0;
    end else if (state == READ) begin
      // Leave a cycle between halves of a split SHA-512 transfer in
      // each direction. Its high write uses the otherwise empty slot.
      pause_q <= split_group && !pause_q;
      if (read_fire) begin
        first_q <= 1'b0;
        idx_q <= next_idx;
        final_q <= next_idx == last_idx_q;
        raddr_q[0] <= scalar_key ? 5'd0 : raddr_q[0] + 5'(next_reg);
        raddr_q[1] <= raddr_q[1] + 5'(next_reg);
        raddr_q[2] <= raddr_q[2] + 5'(next_reg);
      end
    end
  end
  vec_pkg::aes_op_e aes_op;
  vec_pkg::sha_op_e sha_op;
  always_comb begin
    aes_op = vec_pkg::VA_DM;
    if (f6 == 6'h22) aes_op = vec_pkg::VA_KF1;
    else if (f6 == 6'h2a) aes_op = vec_pkg::VA_KF2;
    else
      case (vs1)
        1: aes_op = vec_pkg::VA_DF;
        2: aes_op = vec_pkg::VA_EM;
        3: aes_op = vec_pkg::VA_EF;
        7: aes_op = vec_pkg::VA_Z;
        default: ;
      endcase
    sha_op = f6 == 6'h2d ? vec_pkg::VS_MS : f6 == 6'h2e ? vec_pkg::VS_CH : vec_pkg::VS_CL;
  end

  typedef struct packed {
    logic [4:0] addr;
    logic [LaneBits-1:0] lane;
    logic carry, wide, split, dual;
  } dest_t;
  typedef struct packed {
    dest_t dest;
    logic first, high_half, key, masked, in_range0, in_range1;
    logic [LaneBits+2:0] index;
    logic [3:0] rnd;
    logic ghash, gmul, sha, high, vx;
    vec_pkg::aes_op_e aes_op;
    vec_pkg::sha_op_e sha_op;
  } request_t;

  // Test whether a non-carry, non-split producer tag covers a target physical
  // 128-bit half (lane >> 1), qualified by its per-half active strobes.
  function automatic logic prod_covers_half(input dest_t tag, input logic [1:0] act,
                                            input int unsigned target_half);
    int unsigned prod_half;
    prod_half = int'(tag.lane) >> 1;
    if (tag.dual || tag.wide)
      prod_covers_half = ((prod_half >> 1) == (target_half >> 1)) &&
          (((target_half & 1) != 0) ? act[1] : act[0]);
    else prod_covers_half = (prod_half == target_half) && act[0];
  endfunction

  function automatic logic [2:0] byp_enc5(input logic [4:0] hit);
    if (hit[4]) byp_enc5 = 3'd5;
    else if (hit[3]) byp_enc5 = 3'd4;
    else if (hit[2]) byp_enc5 = 3'd3;
    else if (hit[1]) byp_enc5 = 3'd2;
    else if (hit[0]) byp_enc5 = 3'd1;
    else byp_enc5 = 3'd0;
  endfunction

  request_t request, read0_q, read1_q, extract, op_q;
  logic [ReadStages-1:0] read_valid_q;
  logic [63:0] scalar_pipe_q[ReadStages];
  logic [4:0] valid_q;
  // Keep the array elements as vectors. The native Verilog frontend
  // treats an unpacked array of packed structs as a single packed word.
  dest_t s4_tag, s5_tag, penultimate, retiring, write_q;
  logic [$bits(retiring)-1:0] tag_q[5];
  assign s4_tag = tag_q[1];
  assign s5_tag = tag_q[2];
  assign penultimate = tag_q[3];
  assign retiring = tag_q[4];
  logic write_valid_q;
  logic [1:0] write_active_q;
  logic [4:0][1:0] active_q;
  logic [2:0] aes_pipe_q, ghash_pipe_q, carry_pipe_q, sha_pipe_q;
  logic aes_valid_q, gv_q, cv4_q;
  logic av, sv, gv, cv;
  logic [BypW-1:0] ar, s4_data, s4_align_q;
  logic [127:0] gr, cr, s4_lo;
  logic [255:0] sr;
  logic [255:0] s5_eg_data, result;
  logic [1:0] split_q;
  logic [4:0] split_addr_q, split_delay_addr_q;
  logic [255:0] a_q, b_q, d_q;
  logic [127:0] key_q;
  logic [VLEN/8-1:0] mask_q, cur_mask;
  logic launch, aes_launch, ghash_launch, carry_launch, sha_launch;
  logic [1:0] active;
  assign split_high = VLEN == 128 && split_q[1];
  assign s4_lo = av ? ar[127:0] : gv ? gr : cr;
  if (VLEN == 128) begin : g_s4_128
    assign s4_data = s4_lo;
    assign s5_eg_data = sv ? sr : {s4_align_q, s4_align_q};
  end else begin : g_s4_wide
    assign s4_data = {av ? ar[255:128] : s4_lo, s4_lo};
    assign s5_eg_data = sv ? sr : s4_align_q;
  end
  assign result = s5_eg_data;

  always_comb begin
    request.dest.addr = raddr_q[2];
    request.dest.lane = lane;
    request.dest.carry = clmul;
    request.dest.wide = !clmul && sew_q == 3;
    request.dest.split = split_group;
    request.dest.dual = dual_op;
    request.first = first_q;
    request.high_half = word_q[1];
    request.key = scalar_key;
    request.masked = clmul && !insn_q[25];
    request.in_range0 = !(clmul || dual_op) || !(first_q && vstart_odd_q);
    request.in_range1 = !(clmul || dual_op) || !(final_q && vl_odd_q);
    request.index = idx_q[LaneBits+2:0];
    request.rnd = vs1[3:0];
    request.ghash = ghash;
    request.gmul = f6 == 6'h28;
    request.sha = sha;
    request.high = f6[0];
    request.vx = insn_q[14:12] == 6;
    request.aes_op = aes_op;
    request.sha_op = sha_op;
  end
  assign extract = VRF_REG_DATA ? read1_q : read0_q;
  // A masked-off or out-of-range element consumes the same launch slot.
  // Only the per-lane/per-half write strobes change. The first VRF response supplies the mask.
  assign cur_mask = extract.first ? i_rdata[3][VLEN/8-1:0] : mask_q;
  assign active[0] = extract.in_range0 &&
      (!extract.masked || cur_mask[{extract.index[LaneBits+2:1], 1'b0}]);
  assign active[1] = extract.in_range1 &&
      (!extract.masked || cur_mask[{extract.index[LaneBits+2:1], 1'b1}]);
  assign launch = read_valid_q[ReadStages-1] && (!extract.dest.split || extract.high_half);
  assign aes_launch = launch && !extract.dest.carry && !extract.sha && !extract.ghash;
  assign ghash_launch = launch && extract.ghash;
  assign carry_launch = launch && extract.dest.carry;
  assign sha_launch = launch && extract.sha;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      read_valid_q <= '0;
      valid_q <= '0;
      aes_pipe_q <= '0;
      ghash_pipe_q <= '0;
      carry_pipe_q <= '0;
      sha_pipe_q <= '0;
    end else begin
      read_valid_q[0] <= read_fire;
      for (int i = 1; i < ReadStages; i++) read_valid_q[i] <= read_valid_q[i-1];
      valid_q <= {valid_q[3:0], launch};
      aes_pipe_q <= {aes_pipe_q[1:0], aes_launch};
      ghash_pipe_q <= {ghash_pipe_q[1:0], ghash_launch};
      carry_pipe_q <= {carry_pipe_q[1:0], carry_launch};
      sha_pipe_q <= {sha_pipe_q[1:0], sha_launch};
    end
  end

  // The registered VRF returns pre-write data. Compare addresses on the
  // read edge against pending writes and stage-3/4 outputs:
  // - taps 0..2 cover distances 6..8 for non-split streams and 8..10 for
  //   VLEN=128 split SHA-512 (older_q, prev_q, o_wdata);
  // - tap 3 covers distance 5 for all non-split producers (aes_q, ghash_q,
  //   carry_q, sr);
  // - tap 4 covers distance 4 for stage-3 producers (ar, gr, cr).
  // For VLEN>=256 non-split element groups, bypass/bypass_hi match independent
  // low/high 128-bit halves so 256b dual AES/SHA-256 and 128b GHASH streams
  // forward across half boundaries without aliasing.
  logic [2:0][4:0] bypass, bypass_q[ReadStages];
  logic [2:0][4:0] bypass_hi, bypass_hi_q[ReadStages];
  logic [BypW-1:0] prev_q, older_q;
  logic [2:0][BypW-1:0] byp_data;
  logic [2:0][127:0] group_data, low_q;
  logic [4:0] pen_addr, ret_addr;
  logic [127:0] aes_key_bcast, aes_key_in;
  assign pen_addr = penultimate.split ? (penultimate.addr - 5'd1) : penultimate.addr;
  assign ret_addr = retiring.split ? (retiring.addr - 5'd1) : retiring.addr;
  always_comb begin
    int unsigned cons_half;
    logic cons_256;
    cons_half = int'(lane) >> 1;
    cons_256  = (VLEN >= 256) && !clmul && (dual_op || sew_q == 2'd3);
    for (int p = 0; p < 3; p++) begin
      if (clmul) begin
        bypass[p][0] = write_active_q[0] && write_q.carry && write_q.addr == raddr_q[p] &&
            write_q.lane == lane;
        bypass[p][1] = valid_q[4] && active_q[4][0] && retiring.carry &&
            retiring.addr == raddr_q[p] && retiring.lane == lane;
        bypass[p][2] = valid_q[3] && active_q[3][0] && penultimate.carry &&
            penultimate.addr == raddr_q[p] && penultimate.lane == lane;
        bypass[p][3] = valid_q[2] && active_q[2][0] && carry_pipe_q[2] &&
            s5_tag.addr == raddr_q[p] && s5_tag.lane == lane;
        bypass[p][4] = valid_q[1] && active_q[1][0] && carry_pipe_q[1] &&
            s4_tag.addr == raddr_q[p] && s4_tag.lane == lane;
        bypass_hi[p][0] = write_active_q[1] && write_q.carry && write_q.addr == raddr_q[p] &&
            write_q.lane == lane;
        bypass_hi[p][1] = valid_q[4] && active_q[4][1] && retiring.carry &&
            retiring.addr == raddr_q[p] && retiring.lane == lane;
        bypass_hi[p][2] = valid_q[3] && active_q[3][1] && penultimate.carry &&
            penultimate.addr == raddr_q[p] && penultimate.lane == lane;
        bypass_hi[p][3] = valid_q[2] && active_q[2][1] && carry_pipe_q[2] &&
            s5_tag.addr == raddr_q[p] && s5_tag.lane == lane;
        bypass_hi[p][4] = valid_q[1] && active_q[1][1] && carry_pipe_q[1] &&
            s4_tag.addr == raddr_q[p] && s4_tag.lane == lane;
      end else if (split_group) begin
        bypass[p][0] = write_active_q[0] && write_q.split && write_q.addr == raddr_q[p];
        bypass[p][1] = (valid_q[4] && active_q[4][0] && retiring.split &&
            ret_addr == raddr_q[p]) || (split_high && split_delay_addr_q == raddr_q[p]);
        bypass[p][2] = (valid_q[3] && active_q[3][0] && penultimate.split &&
            pen_addr == raddr_q[p]) || (VLEN == 128 && split_q[0] && split_addr_q == raddr_q[p]);
        bypass[p][3] = 1'b0;
        bypass[p][4] = 1'b0;
        bypass_hi[p] = 5'b00000;
      end else begin
        bypass[p][0] = write_valid_q && !write_q.carry && !write_q.split &&
            write_q.addr == raddr_q[p] && prod_covers_half(write_q, write_active_q, cons_half);
        bypass[p][1] = valid_q[4] && !retiring.carry && !retiring.split &&
            retiring.addr == raddr_q[p] && prod_covers_half(retiring, active_q[4], cons_half);
        bypass[p][2] = valid_q[3] && !penultimate.carry && !penultimate.split &&
            penultimate.addr == raddr_q[p] &&
            prod_covers_half(penultimate, active_q[3], cons_half);
        bypass[p][3] = valid_q[2] &&
            (aes_pipe_q[2] || ghash_pipe_q[2] || (sha_pipe_q[2] && !s5_tag.split)) &&
            s5_tag.addr == raddr_q[p] && prod_covers_half(s5_tag, active_q[2], cons_half);
        bypass[p][4] = valid_q[1] && (aes_pipe_q[1] || ghash_pipe_q[1]) &&
            s4_tag.addr == raddr_q[p] && prod_covers_half(s4_tag, active_q[1], cons_half);
        bypass_hi[p][0] = cons_256 && write_valid_q && !write_q.carry && !write_q.split &&
            write_q.addr == raddr_q[p] &&
            prod_covers_half(write_q, write_active_q, cons_half + 1);
        bypass_hi[p][1] = cons_256 && valid_q[4] && !retiring.carry && !retiring.split &&
            retiring.addr == raddr_q[p] &&
            prod_covers_half(retiring, active_q[4], cons_half + 1);
        bypass_hi[p][2] = cons_256 && valid_q[3] && !penultimate.carry && !penultimate.split &&
            penultimate.addr == raddr_q[p] &&
            prod_covers_half(penultimate, active_q[3], cons_half + 1);
        bypass_hi[p][3] = cons_256 && valid_q[2] &&
            (aes_pipe_q[2] || ghash_pipe_q[2] || (sha_pipe_q[2] && !s5_tag.split)) &&
            s5_tag.addr == raddr_q[p] && prod_covers_half(s5_tag, active_q[2], cons_half + 1);
        bypass_hi[p][4] = cons_256 && valid_q[1] && (aes_pipe_q[1] || ghash_pipe_q[1]) &&
            s4_tag.addr == raddr_q[p] && prod_covers_half(s4_tag, active_q[1], cons_half + 1);
      end
    end
  end

  if (VLEN == 128) begin : g_byp_128
    always_comb begin
      for (int p = 0; p < 3; p++) begin
        logic [2:0] sel_w0, sel_w1;
        sel_w0 = VRF_REG_DATA ? byp_enc5(bypass_q[ReadStages-1][p]) : 3'd0;
        sel_w1 = VRF_REG_DATA ? byp_enc5(
            extract.dest.carry ? bypass_hi_q[ReadStages-1][p] : bypass_q[ReadStages-1][p]) : 3'd0;
        case (sel_w0)
          3'd1:    byp_data[p][63:0] = older_q[63:0];
          3'd2:    byp_data[p][63:0] = prev_q[63:0];
          3'd3:    byp_data[p][63:0] = o_wdata[63:0];
          3'd4:    byp_data[p][63:0] = s5_eg_data[63:0];
          3'd5:    byp_data[p][63:0] = s4_data[63:0];
          default: byp_data[p][63:0] = i_rdata[p][63:0];
        endcase
        case (sel_w1)
          3'd1:    byp_data[p][127:64] = older_q[127:64];
          3'd2:    byp_data[p][127:64] = prev_q[127:64];
          3'd3:    byp_data[p][127:64] = o_wdata[127:64];
          3'd4:    byp_data[p][127:64] = s5_eg_data[127:64];
          3'd5:    byp_data[p][127:64] = s4_data[127:64];
          default: byp_data[p][127:64] = i_rdata[p][127:64];
        endcase
        group_data[p] = byp_data[p][127:0];
      end
    end
  end else begin : g_byp_wide
    always_comb begin
      logic use_hi128;
      logic [127:0] tap0_lo, tap1_lo, tap2_lo, tap3_lo, tap4_lo;
      use_hi128 = !extract.dest.carry && !extract.dest.wide && !extract.dest.dual &&
          (((int'(extract.dest.lane) >> 1) & 1) != 0);
      tap0_lo = use_hi128 ? older_q[255:128] : older_q[127:0];
      tap1_lo = use_hi128 ? prev_q[255:128] : prev_q[127:0];
      tap2_lo = use_hi128 ? o_wdata[255:128] : o_wdata[127:0];
      tap3_lo = use_hi128 ? s5_eg_data[255:128] : s5_eg_data[127:0];
      tap4_lo = (use_hi128 && av) ? ar[255:128] : s4_lo;
      for (int p = 0; p < 3; p++) begin
        logic [2:0] sel_w0, sel_w1, sel_hi;
        logic [127:0] vrf_lo, vrf_hi;
        vrf_lo = i_rdata[p][128*(int'(extract.dest.lane)>>1)+:128];
        vrf_hi = i_rdata[p][256*(int'(extract.dest.lane)>>2)+128+:128];
        sel_w0 = VRF_REG_DATA ? byp_enc5(bypass_q[ReadStages-1][p]) : 3'd0;
        sel_w1 = VRF_REG_DATA ? byp_enc5(
            extract.dest.carry ? bypass_hi_q[ReadStages-1][p] : bypass_q[ReadStages-1][p]) : 3'd0;
        sel_hi = VRF_REG_DATA ? byp_enc5(bypass_hi_q[ReadStages-1][p]) : 3'd0;
        case (sel_w0)
          3'd1:    byp_data[p][63:0] = tap0_lo[63:0];
          3'd2:    byp_data[p][63:0] = tap1_lo[63:0];
          3'd3:    byp_data[p][63:0] = tap2_lo[63:0];
          3'd4:    byp_data[p][63:0] = tap3_lo[63:0];
          3'd5:    byp_data[p][63:0] = tap4_lo[63:0];
          default: byp_data[p][63:0] = vrf_lo[63:0];
        endcase
        case (sel_w1)
          3'd1:    byp_data[p][127:64] = tap0_lo[127:64];
          3'd2:    byp_data[p][127:64] = tap1_lo[127:64];
          3'd3:    byp_data[p][127:64] = tap2_lo[127:64];
          3'd4:    byp_data[p][127:64] = tap3_lo[127:64];
          3'd5:    byp_data[p][127:64] = tap4_lo[127:64];
          default: byp_data[p][127:64] = vrf_lo[127:64];
        endcase
        case (sel_hi)
          3'd1:    byp_data[p][255:128] = older_q[255:128];
          3'd2:    byp_data[p][255:128] = prev_q[255:128];
          3'd3:    byp_data[p][255:128] = o_wdata[255:128];
          3'd4:    byp_data[p][255:128] = s5_eg_data[255:128];
          3'd5:    byp_data[p][255:128] = s4_data[255:128];
          default: byp_data[p][255:128] = vrf_hi;
        endcase
        group_data[p] = byp_data[p][127:0];
      end
    end
  end
  assign aes_key_bcast = extract.first ? i_rdata[0][127:0] : key_q;
  assign aes_key_in = extract.key ? aes_key_bcast : group_data[0];

  always_ff @(posedge i_clk) begin
    read0_q <= request;
    read1_q <= read0_q;
    scalar_pipe_q[0] <= scalar_q;
    bypass_q[0] <= bypass;
    bypass_hi_q[0] <= bypass_hi;
    for (int i = 1; i < ReadStages; i++) begin
      scalar_pipe_q[i] <= scalar_pipe_q[i-1];
      bypass_q[i] <= bypass_q[i-1];
      bypass_hi_q[i] <= bypass_hi_q[i-1];
    end
    prev_q  <= BypW'(o_wdata);
    older_q <= prev_q;
    if (read_valid_q[ReadStages-1] && extract.first) begin
      mask_q <= i_rdata[3][VLEN/8-1:0];
      key_q  <= i_rdata[0][127:0];
    end
    if (read_valid_q[ReadStages-1] && !extract.high_half) begin
      for (int i = 0; i < 3; i++) low_q[i] <= group_data[i];
    end
    op_q <= extract;
    if (VLEN == 128 && extract.dest.wide) begin
      a_q <= {group_data[0], low_q[0]};
      b_q <= {group_data[1], low_q[1]};
      d_q <= {group_data[2], low_q[2]};
    end else begin
      a_q <= 256'(byp_data[0]);
      b_q <= 256'(byp_data[1]);
      d_q <= 256'(byp_data[2]);
    end
    tag_q[0] <= extract.dest;
    for (int i = 1; i <= 4; i++) tag_q[i] <= tag_q[i-1];
  end
  // AES and shared GHASH/Zvbc carry their own s0 input registers, so launch
  // directly from extraction to obtain stage-3 results (av/ar, gv/gr, cv/cr)
  // at valid_q[3] for S=4 bypass and realign to stage 4 (valid_q[4]) via
  // s4_align_q alongside SHA-2 (sv/sr, S=5 bypass). At VLEN>=256 a second
  // AES group retires the upper 128-bit half in parallel.
  vec_aes_group u_aes (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(aes_launch),
      .i_op(extract.aes_op),
      .i_rnd(extract.rnd),
      .i_state(group_data[2]),
      .i_key(aes_key_in),
      .o_valid(av),
      .o_result(ar[127:0])
  );
  if (VLEN >= 256) begin : g_aes_hi
    logic [127:0] aes_key_hi;
    assign aes_key_hi = extract.key ? aes_key_bcast : byp_data[0][255:128];
    vec_aes_group u_aes_hi (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_valid(aes_launch),
        .i_op(extract.aes_op),
        .i_rnd(extract.rnd),
        .i_state(byp_data[2][255:128]),
        .i_key(aes_key_hi),
        .o_valid(),
        .o_result(ar[255:128])
    );
  end
  vec_sha2_group #(
      .REG_INPUT(1'b0)
  ) u_sha (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(valid_q[0] && op_q.sha),
      .i_op(op_q.sha_op),
      .i_sew64(op_q.dest.wide),
      .i_vd(d_q),
      .i_vs2(a_q),
      .i_vs1(b_q),
      .o_valid(sv),
      .o_result(sr)
  );
  vec_ghash_shared #(
      .REG_INPUT(1'b0)
  ) u_ghash (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(ghash_launch),
      .i_gmul(extract.gmul),
      .i_vd(group_data[2]),
      .i_vs2(group_data[0]),
      .i_vs1(group_data[1]),
      .o_valid(gv),
      .o_result(gr),
      .i_carry(carry_launch),
      .i_high(extract.high),
      .i_a(group_data[0][63:0]),
      .i_b(extract.vx ? scalar_pipe_q[ReadStages-1] : group_data[1][63:0]),
      .i_c1_en(extract.in_range1),
      .i_a1(group_data[0][127:64]),
      .i_b1(extract.vx ? scalar_pipe_q[ReadStages-1] : group_data[1][127:64]),
      .o_carry_valid(cv),
      .o_carry(cr)
  );

  // SHA completes at stage 4 (sv/sr); AES, GHASH and carry complete at stage 3
  // (av/ar, gv/gr, cv/cr) and realign to stage 4 for S=5 and the write port.
  logic [127:0] split_data_q, split_delay_q;
  assign o_pmu_crypto = valid_q[0] && (|active_q[0]);
  assign o_we = write_valid_q;
  assign o_waddr = write_q.addr;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      aes_valid_q <= 1'b0;
      gv_q <= 1'b0;
      cv4_q <= 1'b0;
      split_q <= '0;
      write_valid_q <= 1'b0;
      write_active_q <= 2'b00;
    end else begin
      aes_valid_q <= av;
      gv_q <= gv;
      cv4_q <= cv;
      split_q <= {split_q[0], valid_q[4] && retiring.split};
      write_valid_q <= (valid_q[4] && (|active_q[4])) || split_high;
      write_active_q <= ({2{valid_q[4]}} & active_q[4]) | {2{split_high}};
    end
  end
  always_ff @(posedge i_clk) begin
    s4_align_q <= s4_data;
    active_q <= {active_q[3:0], active};
    split_data_q <= sr[255:128];
    split_delay_q <= split_data_q;
    split_addr_q <= retiring.addr;
    split_delay_addr_q <= split_addr_q;
    write_q <= retiring;
    if (retiring.split) write_q.addr <= retiring.addr - 5'd1;
    if (split_high) begin
      write_q.addr  <= split_delay_addr_q;
      write_q.split <= 1'b1;
      write_q.lane  <= '0;
    end
    for (int k = 0; k < VLEN / 64; k++) begin
      if (VLEN == 128 && split_high) begin
        o_wdata[64*k+:64] <= split_delay_q[64*(k%2)+:64];
        o_wbe[8*k+:8] <= '1;
      end else if (retiring.carry) begin
        o_wdata[64*k+:64] <= result[64*(k%2)+:64];
        o_wbe[8*k+:8] <= {8{((int'(retiring.lane) >> 1) == k / 2) && active_q[4][k%2]}};
      end else if (retiring.wide) begin
        o_wdata[64*k+:64] <= result[64*(k%4)+:64];
        o_wbe[8*k+:8] <= {8{(int'(retiring.lane) >> 2) == k / 4}};
      end else if (retiring.dual) begin
        o_wdata[64*k+:64] <= result[64*(k%4)+:64];
        o_wbe[8*k+:8] <= {8{((int'(retiring.lane) >> 2) == k / 4) && active_q[4][(k/2)%2]}};
      end else begin
        o_wdata[64*k+:64] <= result[64*(k%2)+:64];
        o_wbe[8*k+:8] <= {8{(int'(retiring.lane) >> 1) == k / 2}};
      end
    end
  end

`ifndef SYNTHESIS
`ifndef FORMAL
  // Follow bounds through the same number of clocks even when the next
  // descriptor has already replaced the address generator.
  logic crypto_reset_seen_q = 1'b0;
  logic [15:0] start_check_q, vl_check_q;
  logic [Drain-1:0] check_valid_q;
  logic [4:0] addr_check_q[Drain];
  always @(posedge i_clk) begin
    if (i_rst) begin
      crypto_reset_seen_q <= 1'b1;
      check_valid_q <= '0;
    end else if (crypto_reset_seen_q) begin
      if (accept) begin
        assert (!o_stream_ready || i_vstart < i_vl);
        start_check_q <= i_vstart;
        vl_check_q <= i_vl;
        if (i_insn[6:0] == 7'h57) begin
          assert (i_sew == 2'd3);
        end else begin
          assert (i_vl[1:0] == 0 && i_vstart[1:0] == 0)
          else
            $error(
                "vec_crypto_exec: element group accepted with vl %0d, vstart %0d", i_vl, i_vstart
            );
          assert (i_insn[31:26] >= 6'h2d ? i_sew >= 2'd2 : i_sew == 2'd2);
        end
      end
      if (read_fire) begin
        assert (idx_q >= (clmul ? {start_check_q[15:1], 1'b0} :
                          dual_op ? {start_check_q[15:3], 3'b000} : start_check_q) &&
                idx_q < vl_check_q);
        assert (clmul || idx_q + (split_group ? 16'd1 : 16'd3) < vl_check_q);
        assert (!scalar_key || raddr_q[2] != insn_q[24:20]);
      end
      check_valid_q   <= {check_valid_q[Drain-2:0], read_fire && !split_group};
      addr_check_q[0] <= raddr_q[2];
      for (int i = 1; i < Drain; i++) addr_check_q[i] <= addr_check_q[i-1];
      assert ($onehot0({aes_valid_q, gv_q, sv, cv4_q}));
      assert ((aes_valid_q || gv_q || sv || cv4_q) == valid_q[4]);
      assert ($onehot0({av, gv, cv}));
      assert (!(av || gv || cv) || valid_q[3]);
      assert (!(split_high && valid_q[4]));
      assert (!o_we || !o_idle);
      if (o_we && !split_group) begin
        assert (check_valid_q[Drain-1] && o_waddr == addr_check_q[Drain-1]);
      end
    end
  end
`endif
`endif
endmodule
