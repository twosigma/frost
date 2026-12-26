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

// Committed integer operations outside the group ALU path.
// Integer multiply, multiply-accumulate and packed dot products execute
// through one shared 64-bit multiply lane in pipelined 64-bit beats, skipping
// register groups and upper beats outside vstart..vl. Integer and
// widening-sum reductions stream up to four 64-bit lanes per cycle (128 bits
// at VLEN=128, 256 bits at VLEN=256/512) through the pipelined reduction tree.
// Mask-register logical operations write 64 packed bits per cycle.
// Mask prefix scans (vmsbf/vmsof/vmsif), viota.m and vid.v stream through
// the pipelined 64-bit vec_mask_unit (64 mask bits or 64/SEW elements per
// cycle). Fixed-point, carry/borrow, extensions, divide and permutations
// execute one element at a time. Register-file read
// addresses, read data (two cycles via vec_engine's registered VRF output)
// and write outputs are registered. Inactive bytes are held.
module vec_int_exec #(
    parameter int unsigned VLEN = 256,
    // Split issue can replace a stream once the last read is sampled.
    parameter bit STREAM_ISSUE = 1'b0,
    localparam int unsigned Lanes = VLEN / 64,
    localparam int unsigned LaneBits = $clog2(Lanes),
    localparam int unsigned RedLanes = (Lanes >= 4) ? 4 : Lanes,
    localparam int unsigned RedWidth = 64 * RedLanes,
    localparam int unsigned RedActW = 8 * RedLanes,
    localparam int unsigned RedBeatsPerReg = Lanes / RedLanes,
    localparam int unsigned RedShiftBase = $clog2(RedActW),
    localparam int unsigned WideQuarters = VLEN / 128,
    localparam int unsigned Bytes = VLEN / 8,
    localparam int unsigned ByteBits = $clog2(Bytes),
    localparam int unsigned MaskBits = $clog2(VLEN)
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [31:0] i_insn,
    input logic [1:0] i_sew,
    input logic [2:0] i_lmul,
    input logic [15:0] i_vl,
    i_vstart,
    input logic [63:0] i_scalar,
    input logic [1:0] i_vxrm,
    output logic o_pmu_mul,
    output logic o_pmu_dot,
    output logic o_pmu_integer,
    output logic o_pmu_iter,
    output logic o_stream_ready,
    output logic o_final_read,
    output logic o_finishing,
    output logic o_rd_slot_next,
    output logic o_idle,
    o_sat,
    output logic [3:0][4:0] o_raddr,
    input logic [3:0][VLEN-1:0] i_rdata,
    output logic o_we,
    output logic [4:0] o_waddr,
    output logic [VLEN-1:0] o_wdata,
    output logic [Bytes-1:0] o_wbe
);
  typedef enum logic [4:0] {
    IDLE,
    PRE,
    PRE_RD,
    SNAP,
    ADDRESS,
    READ,
    READ2,
    CAPTURE,
    EXTRACT,
    INDEX,
    GREAD,
    GREAD2,
    GCAP,
    GEXTRACT,
    LAUNCH,
    WAIT_RESULT,
    PRODUCT,
    ROUND_START,
    ROUND_WAIT,
    FORMAT,
    WRITE,
    ADVANCE,
    GM_LAUNCH = 24,
    GM_WAIT,
    GR_FEED = 27,
    GR_WAIT,
    ML_WRITE,
    MS_FEED,
    MS_WAIT
  } state_e;
  state_e state;
  logic [31:0] insn_q;
  logic [1:0] sew_q, rm_q;
  logic [2:0] lmul_q;
  logic [15:0] vl_q, vstart_q, idx_q, out_idx_q, limit_q;
  // SNAP resets the cursor. Decide from the incoming cursor before that edge.
  wire do_insert = idx_q == 0 && vl_q != 0;
  // At e8 and m8 a group can hold exactly VLEN elements.
  logic [MaskBits:0] vlmax_q;
  logic [63:0] scalar_q;
  logic [VLEN-1:0] mask0_q, mask1_q, mask2_q;
  logic [2:0][VLEN-1:0] regs_q;
  logic [63:0] a_q, b_q, c_q, result_q;
  logic [127:0] product_q;
  logic active_q, sat_q, source_valid_q, insert_q, write_element_q;
  logic [15:0] source_idx_q;
  logic [3:0][4:0] raddr_q;
  logic we_q;
  logic [4:0] waddr_q;
  logic [VLEN-1:0] wdata_q;
  logic [Bytes-1:0] wbe_q;

  // Each multiply stream read names one 64-bit input beat; each reduction
  // stream read names 128 bits at VLEN 128 or 256 bits at VLEN 256/512. Its
  // control follows the VRF read and fabric registers. At the register boundary
  // rf_rdata_q holds the next word while regs_q holds the current snapshot.
  localparam int unsigned MulStages = 7;
  localparam int unsigned RedStages = 6;
  typedef struct packed {
    logic first, last, wide, mac, swap_ab, swap_ac, scalar_b, vm;
    logic [1:0] sew;
    logic [4:0] vd;
    logic [LaneBits-1:0] lane;
    logic [15:0] base, vl, start;
    logic [63:0] scalar;
    vec_pkg::mul_op_e mul_op;
    vec_pkg::red_op_e red_op;
  } feed_t;
  feed_t rd, r1_q, ex_q;
  logic [6:0] rd_beat_q, rd_last_q;
  logic [3:0] mul_rem_q, red_rem_q;
  logic [2:0] red_stages_q;
  logic rd_first_q, rd_mul, rd_red, rd_last, accept;
  logic [1:0] gm_read_q, red_read_q;
  logic [MulStages-1:0] gm_valid_q;
  logic [RedStages-1:0] red_last_sr_q;
  logic [MulStages+1:0] final_read_q;

  // The product can return after the next instruction has changed every
  // decode field. Delay all destination controls and the wide addend with
  // the product, without holding up the next operand read.
  typedef struct packed {
    logic wide, mac;
    logic [1:0] sew;
    logic [4:0] vd;
    logic [LaneBits-1:0] lane;
  } write_tag_t;
  write_tag_t first_tag, wb;
  logic [$bits(first_tag)-1:0] gm_tag_q[MulStages];
  logic [127:0] wide_addend_q[MulStages];
  logic [7:0] act_q;
  logic [15:0] be_q[1:MulStages-1];
  logic [4:0] red_vd_q[RedStages];
  logic [7:0] red_be_q[RedStages];

  // Mask logic uses a snapshot of both sources and the old destination so
  // either source may alias vd. Retaining tail bits is a permitted choice
  // for mask destinations, which are tail-agnostic regardless of vta.
  logic [LaneBits-1:0] ml_beat_q, ml_first_beat_q, ml_last_beat_q;
  logic [5:0] ml_last_bit_q;
  logic ml_same_src_q;
  logic [63:0] ml_a, ml_b, ml_old, ml_logic, ml_active, ml_merged;
  logic [15:0] ml_last;
  assign ml_last = vl_q - 16'd1;
  assign ml_a = mask2_q[64*int'(ml_beat_q)+:64];
  // Unwritten VRF copies can differ. Equal source addresses name one
  // operand, so vmset and vmclr must use the same snapshot twice.
  assign ml_b = ml_same_src_q ? ml_a : mask1_q[64*int'(ml_beat_q)+:64];
  assign ml_old = regs_q[2][64*int'(ml_beat_q)+:64];
  always_comb begin
    case (insn_q[28:26])
      3'd0: ml_logic = ml_a & ~ml_b;
      3'd1: ml_logic = ml_a & ml_b;
      3'd2: ml_logic = ml_a | ml_b;
      3'd3: ml_logic = ml_a ^ ml_b;
      3'd4: ml_logic = ml_a | ~ml_b;
      3'd5: ml_logic = ~(ml_a & ml_b);
      3'd6: ml_logic = ~(ml_a | ml_b);
      default: ml_logic = ~(ml_a ^ ml_b);
    endcase
    for (int bit_idx = 0; bit_idx < 64; bit_idx++) begin
      ml_active[bit_idx] =
          ((ml_beat_q != ml_first_beat_q) || (6'(bit_idx) >= vstart_q[5:0])) &&
          ((ml_beat_q != ml_last_beat_q) || (6'(bit_idx) <= ml_last_bit_q));
    end
    ml_merged = (ml_logic & ml_active) | (ml_old & ~ml_active);
  end

  // Latched decode flags for writeback/extraction paths (captured in PRE).
  logic mask_dest_q, compress_q;
  logic [1:0] dw_q;

  logic [1:0] aw, bw, dw;
  logic [15:0] abyte, bbyte, dbyte;
  logic [15:0] abyte_addr, bbyte_addr, dbyte_addr;
  logic [5:0] f6;
  logic [2:0] f3;
  logic [4:0] vd, vs1, vs2;
  logic iv, mv, scalar_move, mask_logic, mask_scan, iota, id_op, mask_unit_op;
  logic reduce_op, wide_reduce, narrow, extend_op, mask_dest;
  logic multiply_op, wide_mul, wide_mac, fractional, grp_mul_op, divide_op, permute, compress;
  logic carry_op, use_scalar;
  assign f6 = insn_q[31:26];
  assign f3 = insn_q[14:12];
  assign vd = insn_q[11:7];
  assign vs1 = insn_q[19:15];
  assign vs2 = insn_q[24:20];
  assign iv = (f3 == 0) || (f3 == 3) || (f3 == 4);
  assign mv = (f3 == 2) || (f3 == 6);
  assign scalar_move = (f3 == 6) && (f6 == 6'h10);
  assign mask_logic = (f3 == 2) && (f6[5:3] == 3'b011);
  assign mask_scan = (f3 == 2) && (f6 == 6'h14) && (vs1 < 16);
  assign iota = (f3 == 2) && (f6 == 6'h14) && (vs1 == 16);
  assign id_op = (f3 == 2) && (f6 == 6'h14) && (vs1 == 17);
  assign mask_unit_op = mask_scan || iota || id_op;
  assign wide_reduce = (f3 == 0) && ((f6 == 6'h30) || (f6 == 6'h31));
  assign reduce_op = ((f3 == 2) && (f6 < 8)) || wide_reduce;
  assign narrow = iv && (f6[5:1] == 5'b10111);  // vnclip[u]
  assign extend_op = (f3 == 2) && (f6 == 6'h12);
  assign carry_op = iv && (f6 >= 6'h10) && (f6 <= 6'h13);
  assign mask_dest = mask_logic || mask_scan || (carry_op && f6[0]);
  assign fractional = iv && (f6 == 6'h27) && (f3 != 3);
  assign wide_mul = mv && (f6 >= 6'h38);
  assign wide_mac = mv && (f6 >= 6'h3c);
  assign multiply_op = fractional || wide_mul || (mv && (f6[5:2] == 4'b1001 || f6[5:3] == 3'b101));
  assign grp_mul_op = multiply_op && !fractional;
  assign divide_op = mv && (f6 >= 6'h20) && (f6 <= 6'h23);
  assign permute = (iv && (f6 == 6'h0c || f6 == 6'h0e || f6 == 6'h0f)) ||
      (f3 == 6 && (f6 == 6'h0e || f6 == 6'h0f));
  assign compress = (f3 == 2) && (f6 == 6'h17);
  assign use_scalar = (f3 == 3) || (f3 == 4) || (f3 == 6);

  function automatic logic [63:0] cut(input logic [63:0] x, input logic [1:0] w);
    case (w)
      0: cut = 64'(x[7:0]);
      1: cut = 64'(x[15:0]);
      2: cut = 64'(x[31:0]);
      default: cut = x;
    endcase
  endfunction
  function automatic logic [63:0] sext(input logic [63:0] x, input logic [1:0] w);
    case (w)
      0: sext = 64'($signed(x[7:0]));
      1: sext = 64'($signed(x[15:0]));
      2: sext = 64'($signed(x[31:0]));
      default: sext = x;
    endcase
  endfunction
  function automatic logic [63:0] replicate64(input logic [63:0] x, input logic [1:0] w);
    unique case (w)
      2'd0: replicate64 = {8{x[7:0]}};
      2'd1: replicate64 = {4{x[15:0]}};
      2'd2: replicate64 = {2{x[31:0]}};
      default: replicate64 = x;
    endcase
  endfunction
  // Segmented 2*SEW addition for widening multiply-accumulate (SEW 8/16/32 -> 16/32/64).
  function automatic logic [63:0] wide_add64(input logic [63:0] x, input logic [63:0] y,
                                             input logic [1:0] sew);
    logic [7:0] tops;
    logic [71:0] ex, ey, es;
    unique case (sew)
      2'd0: tops = 8'b1010_1010;
      2'd1: tops = 8'b1000_1000;
      default: tops = 8'b1000_0000;
    endcase
    for (int i = 0; i < 8; i++) begin
      ex[9*i+:8] = x[8*i+:8];
      ey[9*i+:8] = y[8*i+:8];
      ex[9*i+8]  = tops[i] ? 1'b0 : 1'b1;
      ey[9*i+8]  = 1'b0;
    end
    es = ex + ey;
    for (int i = 0; i < 8; i++) wide_add64[8*i+:8] = es[9*i+:8];
  endfunction

  always_comb begin
    aw = sew_q + 2'(narrow);
    if (extend_op) aw = sew_q - (2'd0 - vs1[2:1]);
    bw = (f3 == 0 && f6 == 6'h0e) ? 2'd1 : sew_q;
    dw = sew_q + 2'(wide_mul || wide_reduce);
    if (reduce_op) bw = dw;
    abyte = source_idx_q << aw;
    bbyte = idx_q << bw;
    dbyte = (compress_q ? out_idx_q : idx_q) << dw_q;
    abyte_addr = idx_q << aw;
    bbyte_addr = idx_q << bw;
    dbyte_addr = (compress_q ? out_idx_q : idx_q) << dw_q;
  end
  assign o_raddr = raddr_q;

  function automatic logic [2:0] red_stages_for(input logic [1:0] sew);
    if (RedLanes == 2) begin
      unique case (sew)
        2'd0:    red_stages_for = 3'd6;
        2'd1:    red_stages_for = 3'd5;
        2'd2:    red_stages_for = 3'd4;
        default: red_stages_for = 3'd3;
      endcase
    end else if (RedLanes == 4) begin
      unique case (sew)
        2'd0:    red_stages_for = 3'd6;
        2'd1:    red_stages_for = 3'd6;
        2'd2:    red_stages_for = 3'd5;
        default: red_stages_for = 3'd4;
      endcase
    end else begin
      red_stages_for = 3'd6;
    end
  endfunction

  // PRE issues beat zero with the addresses registered at acceptance.
  // A restart in a later register takes one extra address cycle. As for
  // the element path, the bounds come from the saved configuration.
  // A register holds Bytes >> SEW elements, a 64-bit beat 8 >> SEW, and a
  // reduction beat RedActW >> SEW, so the shifts of vstart and vl below are
  // constants selected by sew_q.
  logic [2:0] epl_shift, red_epl_shift, red_stages_cur, ex_red_stages;
  logic [3:0] max_g, red_last_sat;
  logic [15:0] vl_m1, first_g_raw, last_g_raw, first_lane_raw, last_lane_raw, red_last_lane_raw;
  logic [6:0] last_beat, red_last_beat;
  logic body, offset_start, single_beat, red_single_beat, red_stall, red_reg_end;
  assign epl_shift = 3'd3 - {1'b0, sew_q};
  assign red_epl_shift = 3'(RedShiftBase) - {1'b0, sew_q};
  assign red_stages_cur = red_stages_for(sew_q);
  assign ex_red_stages = red_stages_for(ex_q.sew);
  assign vl_m1 = vl_q - 16'd1;
  always_comb begin
    case (sew_q)
      2'd0: begin
        first_g_raw = vstart_q >> ByteBits;
        last_g_raw = vl_m1 >> ByteBits;
        first_lane_raw = vstart_q >> 3;
        last_lane_raw = vl_m1 >> 3;
        single_beat = (vl_q != 16'd0) && (vl_q <= 16'd8);
        red_last_lane_raw = vl_m1 >> RedShiftBase;
        red_single_beat = (vl_q != 16'd0) && (vl_q <= 16'(RedActW));
      end
      2'd1: begin
        first_g_raw = vstart_q >> (ByteBits - 1);
        last_g_raw = vl_m1 >> (ByteBits - 1);
        first_lane_raw = vstart_q >> 2;
        last_lane_raw = vl_m1 >> 2;
        single_beat = (vl_q != 16'd0) && (vl_q <= 16'd4);
        red_last_lane_raw = vl_m1 >> (RedShiftBase - 1);
        red_single_beat = (vl_q != 16'd0) && (vl_q <= 16'(RedActW >> 1));
      end
      2'd2: begin
        first_g_raw = vstart_q >> (ByteBits - 2);
        last_g_raw = vl_m1 >> (ByteBits - 2);
        first_lane_raw = vstart_q >> 1;
        last_lane_raw = vl_m1 >> 1;
        single_beat = (vl_q != 16'd0) && (vl_q <= 16'd2);
        red_last_lane_raw = vl_m1 >> (RedShiftBase - 2);
        red_single_beat = (vl_q != 16'd0) && (vl_q <= 16'(RedActW >> 2));
      end
      default: begin
        first_g_raw = vstart_q >> (ByteBits - 3);
        last_g_raw = vl_m1 >> (ByteBits - 3);
        first_lane_raw = vstart_q;
        last_lane_raw = vl_m1;
        single_beat = vl_q == 16'd1;
        red_last_lane_raw = vl_m1 >> (RedShiftBase - 3);
        red_single_beat = (vl_q != 16'd0) && (vl_q <= 16'(RedActW >> 3));
      end
    endcase
  end
  assign max_g = lmul_q[2] ? 4'd0 : ((4'd1 << lmul_q[1:0]) - 4'd1);
  // The CSR file keeps vl at or below VLMAX, so a start below vl falls inside
  // the register group and body alone decides whether PRE has work.
  assign body = vstart_q < vl_q;
  assign offset_start = first_g_raw != 16'd0;
  assign red_last_beat = 7'(red_last_lane_raw);
  assign red_last_sat = (|red_last_beat[6:3]) ? 4'd7 : {1'b0, red_last_beat[2:0]};
  // Hold a reduction in PRE only when its first beat would catch a longer
  // in-flight reduction at the accumulator, or its final beat would reach
  // writeback on or before an older draining product.
  assign red_stall = (({1'b0, red_stages_cur} + 4'd2) <= red_rem_q) ||
      ((red_last_sat + {1'b0, red_stages_cur} + 4'd2) <= mul_rem_q);
  assign red_reg_end = (RedBeatsPerReg == 1) ? 1'b1 : rd_beat_q[0];
  assign last_beat = reduce_op ? red_last_beat :
      ((grp_mul_op && last_g_raw > {12'd0, max_g}) ?
      ((7'(max_g) << LaneBits) | 7'(Lanes - 1)) : 7'(last_lane_raw));
  assign rd_mul = (state == GM_LAUNCH) || (state == PRE && grp_mul_op && body && !offset_start);
  assign rd_red = (state == GR_FEED) || (state == PRE && reduce_op && body && !red_stall);
  // In PRE, beat zero is the last read when one beat holds all of vl. For
  // every vl up to VLMAX this equals last_beat == 0, and it keeps the
  // decrement, shift and group comparison out of the issue, VRF enable and
  // state paths.
  assign rd_last = (state == PRE) ? (reduce_op ? red_single_beat : single_beat) :
      (rd_beat_q == rd_last_q);
  assign o_final_read = (rd_mul || rd_red) && rd_last;
  // PRE cannot hand off. Use the registered beat limit directly to keep
  // the PRE bound tests out of the issue and VRF enable paths.
  assign o_stream_ready = (state == GM_WAIT || state == GR_WAIT) ||
      ((state == GM_LAUNCH || state == GR_FEED) && rd_beat_q == rd_last_q);
  assign o_finishing = (state == IDLE) && we_q;
  assign accept = i_valid && (STREAM_ISSUE || o_idle);
  // A product stream consumes the register file only for lane 0. The rows of
  // beat zero are sampled on the edge that ends PRE, and later rows on the
  // edge that ends the clock reading their lane 0. Announce each such clock
  // one clock early, so the engine can register the owner of the read ports.
  // The announcement is exact for a product stream that starts at element 0.
  // Every other operation needs exclusive ports.
  assign o_rd_slot_next = accept || (rd_mul && (&rd_beat_q[LaneBits-1:0]) && !rd_last);

  vec_pkg::mul_op_e   mul_op;
  vec_pkg::mask_op_e  mask_op;
  vec_pkg::red_op_e   red_op;
  vec_pkg::extra_op_e fixed_op;
  logic mul_lane_valid, mul_ovalid;
  logic [63:0] mul_lane_x, mul_lane_y, mul_lane_z, mul_result;
  logic [127:0] mul_wide;
  logic [63:0] beat_a, beat_b, beat_c;
  logic [127:0] wide_wb, wide_acc_128, wide_res_128;
  logic [VLEN-1:0] gm_wdata_next;
  logic [Bytes-1:0] gm_wbe_next;
  logic [2:0][VLEN-1:0] operands;
  logic [127:0] wide_addend;
  logic [15:0] beat_be;
  logic [RedWidth-1:0] red_word_in;
  logic [63:0] red_init_in;
  logic [RedActW-1:0] red_act_in;
  logic [7:0] mul_act_in;
  logic mask_valid, red_valid, fixed_valid, div_valid;
  logic [63:0] mask_result, red_result, fixed_result, div_result;
  logic fixed_sat;

  // Pipelined 64-bit mask-unit stream (vmsbf/vmsof/vmsif, viota.m, vid.v).
  // SNAP captures vs2, v0 and old vd before the first write.
  logic [5:0] ms_beat_q, ms_wb_beat_q, ms_start_beat_q, ms_last_beat_q;
  logic [5:0] ms_start_beat_d, ms_end_beat_d;
  logic [2:0] ms_vstart_lo_q, ms_last_lo_q, ms_vstart_lo_d, ms_last_lo_d;
  logic [2:0][7:0] ms_act_sr_q;
  logic ms_first_q;
  logic [63:0] ms_a, ms_act, ms_scan_act, ms_wb_scan_act, ms_wb_old, ms_wb_merged, ms_wb_id_res;
  logic [7:0] ms_a_byte, ms_m0_byte, ms_elem_a, ms_elem_m0, ms_elem_act, ms_wb_elem_act;
  logic [7:0] ms_wb_byte_be;
  logic [MaskBits-1:0] ms_elem_base;
  logic [9:0] ms_id_base, ms_id_hi;
  assign ms_start_beat_d = mask_scan ? 6'(vstart_q >> 6) : 6'(first_lane_raw);
  assign ms_end_beat_d = mask_scan ? 6'(ml_last >> 6) : 6'(last_lane_raw);
  assign ms_elem_base = MaskBits'(ms_beat_q) << epl_shift;
  assign ms_wb_old = regs_q[2][64*int'(ms_wb_beat_q[LaneBits-1:0])+:64];
  assign ms_wb_elem_act = ms_act_sr_q[2];
  always_comb begin
    unique case (sew_q)
      2'd0: begin
        ms_vstart_lo_d = vstart_q[2:0];
        ms_last_lo_d   = vl_m1[2:0];
      end
      2'd1: begin
        ms_vstart_lo_d = {1'b0, vstart_q[1:0]};
        ms_last_lo_d   = {1'b0, vl_m1[1:0]};
      end
      2'd2: begin
        ms_vstart_lo_d = {2'b00, vstart_q[0]};
        ms_last_lo_d   = {2'b00, vl_m1[0]};
      end
      default: begin
        ms_vstart_lo_d = 3'd0;
        ms_last_lo_d   = 3'd0;
      end
    endcase
    for (int j = 0; j < 64; j++) begin
      ms_scan_act[j] =
          ((ms_beat_q[LaneBits-1:0] != ml_first_beat_q) || (6'(j) >= vstart_q[5:0])) &&
          ((ms_beat_q[LaneBits-1:0] != ml_last_beat_q) || (6'(j) <= ml_last_bit_q)) &&
          (insn_q[25] || mask0_q[64*int'(ms_beat_q[LaneBits-1:0])+j]);
      ms_wb_scan_act[j] =
          ((ms_wb_beat_q[LaneBits-1:0] != ml_first_beat_q) || (6'(j) >= vstart_q[5:0])) &&
          ((ms_wb_beat_q[LaneBits-1:0] != ml_last_beat_q) || (6'(j) <= ml_last_bit_q)) &&
          (insn_q[25] || mask0_q[64*int'(ms_wb_beat_q[LaneBits-1:0])+j]);
    end
    // Every beat's elements stay within one aligned 8-bit slice of mask2_q/mask0_q.
    ms_a_byte  = mask2_q[8*int'(ms_elem_base[MaskBits-1:3])+:8];
    ms_m0_byte = mask0_q[8*int'(ms_elem_base[MaskBits-1:3])+:8];
    ms_elem_a  = ms_a_byte >> ms_elem_base[2:0];
    ms_elem_m0 = ms_m0_byte >> ms_elem_base[2:0];
    for (int k = 0; k < 8; k++) begin
      ms_elem_act[k] = (k < (8 >> sew_q)) &&
          ((ms_beat_q != ms_start_beat_q) || (3'(k) >= ms_vstart_lo_q)) &&
          ((ms_beat_q != ms_last_beat_q) || (3'(k) <= ms_last_lo_q)) &&
          (insn_q[25] || ms_elem_m0[k]);
    end
    for (int unsigned b = 0; b < 8; b++) begin
      ms_wb_byte_be[b] = ms_wb_elem_act[3'(b>>sew_q)];
    end
    unique case (sew_q)
      2'd0:    ms_id_base = {5'd0, mask_result[7:3]};
      2'd1:    ms_id_base = {2'd0, mask_result[9:2]};
      2'd2:    ms_id_base = {1'b0, mask_result[9:1]};
      default: ms_id_base = mask_result[9:0];
    endcase
    ms_id_hi = ms_id_base + {4'd0, ms_start_beat_q};
    if (ms_start_beat_q == 6'd0) begin
      ms_wb_id_res = mask_result;
    end else begin
      unique case (sew_q)
        2'd0: for (int k = 0; k < 8; k++) ms_wb_id_res[8*k+:8] = {ms_id_hi[4:0], 3'(k)};
        2'd1: for (int k = 0; k < 4; k++) ms_wb_id_res[16*k+:16] = {6'd0, ms_id_hi[7:0], 2'(k)};
        2'd2: for (int k = 0; k < 2; k++) ms_wb_id_res[32*k+:32] = {22'd0, ms_id_hi[8:0], 1'(k)};
        default: ms_wb_id_res = {54'd0, ms_id_hi};
      endcase
    end
    ms_a = mask_scan ? mask2_q[64*int'(ms_beat_q[LaneBits-1:0])+:64] : {56'd0, ms_elem_a};
    ms_act = mask_scan ? ms_scan_act : {56'd0, ms_elem_act};
    ms_wb_merged = (mask_result & ms_wb_scan_act) | (ms_wb_old & ~ms_wb_scan_act);
  end

  // Sample both narrow sources at each group start. The third port
  // fetches old vd once per destination word, including the second word
  // of a widening MAC at VLEN 128. Beat zero can bypass the snapshot.
  always_comb begin
    operands = regs_q;
    if (ex_q.lane == '0) operands = i_rdata[2:0];
    if (ex_q.wide && ex_q.lane == LaneBits'(WideQuarters)) operands[2] = i_rdata[2];
    beat_a = operands[0][64*int'(ex_q.lane)+:64];
    beat_b = ex_q.scalar_b ? ex_q.scalar : operands[1][64*int'(ex_q.lane)+:64];
    beat_c = operands[2][64*int'(ex_q.lane)+:64];
    wide_addend = operands[2][128*(int'(ex_q.lane)%WideQuarters)+:128];
  end

  assign first_tag = gm_tag_q[0];
  // Form only the enables for this beat. Expand the eight activity
  // bits one stage later and select the destination slice at writeback.
  // Keep the three-bit index unsigned so elements 4 through 7 are
  // in range, including the upper bytes of a widening beat.
  always_comb begin
    for (int unsigned b = 0; b < 16; b++) begin
      beat_be[b] = act_q[3'(b>>({1'b0, first_tag.sew}+3'(first_tag.wide)))];
    end
  end
  assign wb = gm_tag_q[MulStages-1];
  assign wide_wb = wide_addend_q[MulStages-1];
  assign wide_res_128 = wb.mac ? wide_acc_128 : mul_wide;
  assign gm_wdata_next = wb.wide ? {WideQuarters{wide_res_128}} : {Lanes{mul_result}};
  always_comb begin
    gm_wbe_next = '0;
    if (wb.wide) begin
      for (int b = 0; b < WideQuarters; b++) begin
        if ((int'(wb.lane) % WideQuarters) == b) gm_wbe_next[16*b+:16] = be_q[MulStages-1];
      end
    end else begin
      for (int b = 0; b < Lanes; b++) begin
        if (wb.lane == LaneBits'(b)) gm_wbe_next[8*b+:8] = be_q[MulStages-1][7:0];
      end
    end
  end

  always_comb begin
    rd.first = rd_first_q;
    rd.last = rd_last;
    rd.wide = wide_mul || wide_reduce;
    rd.mac = wide_mac;
    rd.swap_ab = wide_mul && f6 == 6'h3f;
    rd.swap_ac = f6 == 6'h29 || f6 == 6'h2b;
    rd.scalar_b = use_scalar;
    rd.vm = insn_q[25];
    rd.sew = sew_q;
    rd.vd = raddr_q[2];
    rd.lane = reduce_op ? ((RedBeatsPerReg == 1) ? '0 : LaneBits'(rd_beat_q[0])) :
        rd_beat_q[LaneBits-1:0];
    rd.base = 16'(rd_beat_q) << (reduce_op ? red_epl_shift : epl_shift);
    rd.vl = vl_q;
    rd.start = vstart_q;
    rd.scalar = replicate64(scalar_q, sew_q);
    rd.red_op = vec_pkg::red_op_e'({1'b0, f6[2:0]});
    if (wide_reduce) rd.red_op = f6[0] ? vec_pkg::VR_WSUM : vec_pkg::VR_WSUMU;
    case (f6)
      6'h24, 6'h38, 6'h3c: rd.mul_op = vec_pkg::VM_MULHU;
      6'h26, 6'h3a, 6'h3e, 6'h3f: rd.mul_op = vec_pkg::VM_MULHSU;
      6'h27, 6'h3b, 6'h3d: rd.mul_op = vec_pkg::VM_MULH;
      // Only admitted OPM forms reach the product stream. The even
      // 101xxx encodings use the same old-vd port as vmacc.
      6'h28: rd.mul_op = vec_pkg::VM_DOT_UU;
      6'h2a: rd.mul_op = vec_pkg::VM_DOT_SU;
      6'h2c: rd.mul_op = vec_pkg::VM_DOT_SS;
      6'h2e: rd.mul_op = vec_pkg::VM_DOT_US;
      6'h29, 6'h2d: rd.mul_op = vec_pkg::VM_MACC;
      6'h2b, 6'h2f: rd.mul_op = vec_pkg::VM_NMSAC;
      default: rd.mul_op = vec_pkg::VM_MUL;
    endcase
  end

  always_comb begin
    mul_lane_valid = gm_read_q[1] || ((state == LAUNCH) && fractional);
    mul_op = gm_read_q[1] ? ex_q.mul_op : vec_pkg::VM_MULH;
    mul_lane_x = gm_read_q[1] ? (ex_q.swap_ab ? beat_b : ex_q.swap_ac ? beat_c : beat_a) : a_q;
    mul_lane_y = gm_read_q[1] ? (ex_q.swap_ab ? beat_a : beat_b) : b_q;
    mul_lane_z = ex_q.swap_ac ? beat_a : beat_c;
    wide_acc_128[63:0] = wide_add64(mul_wide[63:0], wide_wb[63:0], wb.sew);
    wide_acc_128[127:64] = wide_add64(mul_wide[127:64], wide_wb[127:64], wb.sew);

    case (vs1)
      1: mask_op = vec_pkg::VK_SBF;
      2: mask_op = vec_pkg::VK_SOF;
      3: mask_op = vec_pkg::VK_SIF;
      16: mask_op = vec_pkg::VK_IOTA;
      default: mask_op = vec_pkg::VK_ID;
    endcase

    // v0 and the seed are read before this instruction can write vd.
    begin
      logic [VLEN-1:0] cur_mask;
      cur_mask = ex_q.first ? i_rdata[3] : mask0_q;
      if (RedBeatsPerReg == 1) begin
        red_word_in = i_rdata[0][RedWidth-1:0];
      end else begin
        red_word_in = ex_q.lane[0] ? regs_q[0][VLEN-1-:RedWidth] : i_rdata[0][RedWidth-1:0];
      end
      red_init_in = i_rdata[1][63:0];
      for (int k = 0; k < 8; k++) begin
        logic [15:0] e;
        e = ex_q.base + 16'(k);
        mul_act_in[k] = (k < (8 >> ex_q.sew)) && (e < ex_q.vl) && (e >= ex_q.start) &&
            (ex_q.vm || cur_mask[MaskBits'(e)]);
      end
      for (int k = 0; k < RedActW; k++) begin
        logic [15:0] e;
        e = ex_q.base + 16'(k);
        red_act_in[k] = (k < (RedActW >> ex_q.sew)) && (e < ex_q.vl) && (e >= ex_q.start) &&
            (ex_q.vm || cur_mask[MaskBits'(e)]);
      end
    end
    red_op   = ex_q.red_op;

    fixed_op = vec_pkg::VX_ZEXT;
    if (carry_op) begin
      case (f6[1:0])
        0: fixed_op = vec_pkg::VX_ADC;
        1: fixed_op = vec_pkg::VX_MADC;
        2: fixed_op = vec_pkg::VX_SBC;
        default: fixed_op = vec_pkg::VX_MSBC;
      endcase
    end else if (extend_op) fixed_op = vs1[0] ? vec_pkg::VX_SEXT : vec_pkg::VX_ZEXT;
    else if (fractional) fixed_op = vec_pkg::VX_SMUL;
    else if (iv) begin
      case (f6)
        6'h20:   fixed_op = vec_pkg::VX_ADDU;
        6'h21:   fixed_op = vec_pkg::VX_ADD;
        6'h22:   fixed_op = vec_pkg::VX_SUBU;
        6'h23:   fixed_op = vec_pkg::VX_SUB;
        6'h2a:   fixed_op = vec_pkg::VX_SSRL;
        6'h2b:   fixed_op = vec_pkg::VX_SSRA;
        6'h2e:   fixed_op = vec_pkg::VX_CLIPU;
        6'h2f:   fixed_op = vec_pkg::VX_CLIP;
        default: ;
      endcase
    end else begin
      case (f6)
        6'h08:   fixed_op = vec_pkg::VX_AADDU;
        6'h09:   fixed_op = vec_pkg::VX_AADD;
        6'h0a:   fixed_op = vec_pkg::VX_ASUBU;
        6'h0b:   fixed_op = vec_pkg::VX_ASUB;
        default: ;
      endcase
    end
  end
  logic simple_op, mask_op_sel, fixed_start;
  assign simple_op = scalar_move || compress || permute;
  assign mask_op_sel = mask_logic || mask_scan || iota || id_op;
  assign fixed_start = (state == ROUND_START) ||
      ((state == LAUNCH) && !simple_op && !mask_op_sel && !reduce_op &&
       !multiply_op && !divide_op);

  vec_mul_lane u_mul (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(mul_lane_valid),
      .i_op(mul_op),
      .i_sew(vec_pkg::sew_e'(gm_read_q[1] ? ex_q.sew : sew_q)),
      .i_x(mul_lane_x),
      .i_y(mul_lane_y),
      .i_z(mul_lane_z),
      .o_valid(mul_ovalid),
      .o_result(mul_result),
      .o_wide(mul_wide)
  );
  // Packed booleans go through ML_WRITE and retain both source snapshots.
  // Mask scans (64 bits/cycle), viota.m and vid.v (64/SEW elements/cycle)
  // stream through vec_mask_unit in MS_FEED / MS_WAIT.
  vec_mask_unit #(
      .MAX_BITS(VLEN)
  ) u_mask (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(state == MS_FEED),
      .i_first(ms_first_q),
      .i_op(mask_op),
      .i_sew(vec_pkg::sew_e'(sew_q)),
      .i_a(ms_a),
      .i_b(64'd0),
      .i_act(ms_act),
      .o_valid(mask_valid),
      .o_result(mask_result),
      .o_scalar()
  );
  vec_red_unit #(
      .LANES(RedLanes)
  ) u_red (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(red_read_q[1]),
      .i_first(ex_q.first),
      .i_op(red_op),
      .i_sew(vec_pkg::sew_e'(ex_q.sew)),
      .i_word(red_word_in),
      .i_act(red_act_in),
      .i_init(red_init_in),
      .o_valid(red_valid),
      .o_acc(red_result)
  );
  vec_fixed_lane u_fixed (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(fixed_start),
      .i_op(fixed_op),
      .i_sew(sew_q),
      .i_aw(aw),
      .i_vxrm(rm_q),
      .i_a(a_q),
      .i_b(b_q),
      .i_product(product_q),
      .i_carry(!insn_q[25] && mask0_q[MaskBits'(idx_q)]),
      .o_valid(fixed_valid),
      .o_result(fixed_result),
      .o_sat(fixed_sat)
  );
  vec_div_lane u_div (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(state == LAUNCH && divide_op),
      .i_signed(f6[0]),
      .i_rem(f6[1]),
      .i_a(f6[0] ? sext(a_q, sew_q) : a_q),
      .i_b(f6[0] ? sext(b_q, sew_q) : b_q),
      .o_valid(div_valid),
      .o_result(div_result)
  );

  logic [63:0] source_index_d;
  logic source_valid_d, insert_d, write_d;
  always_comb begin
    source_index_d = 64'(idx_q);
    source_valid_d = 1'b1;
    insert_d = 1'b0;
    write_d = 1'b1;
    if (permute) begin
      if (f6 == 6'h0c || (f6 == 6'h0e && f3 == 0)) begin
        source_index_d = use_scalar ? scalar_q : b_q;
      end else if (f6 == 6'h0e) begin
        source_index_d = 64'(idx_q) - ((f3 == 6) ? 64'd1 : scalar_q);
        if (f3 == 6 && idx_q == 0) insert_d = 1'b1;
        else write_d = 64'(idx_q) >= scalar_q || f3 == 6;
      end else begin
        source_index_d = 64'(idx_q) + ((f3 == 6) ? 64'd1 : scalar_q);
        if (f3 == 6 && idx_q + 1 == vl_q) insert_d = 1'b1;
        if (source_index_d < 64'(idx_q)) source_valid_d = 1'b0;
      end
      source_valid_d = source_valid_d && (source_index_d < 64'(vlmax_q));
    end
    if (compress) write_d = mask1_q[MaskBits'(idx_q)];
  end
  // Address to writeback is two VRF stages, the arithmetic pipeline
  // and a registered write. Only the newest final read controls idle.
  // Older results write in issue order, even during a later PRE.
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      gm_read_q <= '0;
      red_read_q <= '0;
      gm_valid_q <= '0;
      red_last_sr_q <= '0;
      final_read_q <= '0;
      mul_rem_q <= '0;
      red_rem_q <= '0;
    end else begin
      gm_read_q <= {gm_read_q[0], rd_mul};
      red_read_q <= {red_read_q[0], rd_red};
      gm_valid_q <= {gm_valid_q[MulStages-2:0], gm_read_q[1]};
      red_last_sr_q <= {1'b0, red_last_sr_q[RedStages-1:1]};
      if (red_read_q[1] && ex_q.last) red_last_sr_q[ex_red_stages-3'd1] <= 1'b1;
      final_read_q <= accept ? '0 : {final_read_q[MulStages:0], o_final_read};
      if (rd_mul) mul_rem_q <= 4'd8;
      else if (mul_rem_q != 4'd0) mul_rem_q <= mul_rem_q - 4'd1;
      if (rd_red) red_rem_q <= {1'b0, red_stages_cur} + 4'd1;
      else if (red_rem_q != 4'd0) red_rem_q <= red_rem_q - 4'd1;
    end
  end

  always_ff @(posedge i_clk) begin
    r1_q <= rd;
    ex_q <= r1_q;
    gm_tag_q[0] <= {ex_q.wide, ex_q.mac, ex_q.sew, ex_q.vd, ex_q.lane};
    wide_addend_q[0] <= wide_addend;
    act_q <= mul_act_in;
    be_q[1] <= beat_be;
    for (int i = 1; i < MulStages; i++) begin
      gm_tag_q[i] <= gm_tag_q[i-1];
      wide_addend_q[i] <= wide_addend_q[i-1];
    end
    for (int i = 2; i < MulStages; i++) be_q[i] <= be_q[i-1];
    ms_act_sr_q <= {ms_act_sr_q[1:0], ms_elem_act};
    for (int i = 0; i < RedStages - 1; i++) begin
      red_vd_q[i] <= red_vd_q[i+1];
      red_be_q[i] <= red_be_q[i+1];
    end
    if (red_read_q[1] && ex_q.last) begin
      red_vd_q[ex_red_stages-3'd1] <= ex_q.vd;
      red_be_q[ex_red_stages-3'd1] <= (8'd1 << (4'd1 << (ex_q.sew + 2'(ex_q.wide)))) - 8'd1;
    end
  end

  // act_q follows ex_q. Keep the operation tag beside it even when the
  // next instruction is already reading. A reduction has no gm_valid tag.
  logic pmu_dot_q, pmu_red_q, pmu_mask_q;
  always_ff @(posedge i_clk) begin
    pmu_dot_q  <= ex_q.mul_op[3];
    pmu_red_q  <= !i_rst && red_read_q[1] && (|red_act_in);
    pmu_mask_q <= !i_rst && (state == MS_FEED) && (|ms_act);
  end
  assign o_pmu_mul = gm_valid_q[0] && (|act_q);
  assign o_pmu_dot = gm_valid_q[0] && pmu_dot_q && (|act_q[1:0]);
  // These non-product operations share the integer event with the group
  // pipeline. One active reduction input, mask word or serial element.
  assign o_pmu_integer = pmu_red_q || pmu_mask_q || state == ML_WRITE ||
      (state == LAUNCH && write_element_q);
  assign o_pmu_iter = state >= ADDRESS && state <= ADVANCE;

  assign o_idle = (state == IDLE) && !we_q;
  assign o_we = we_q;
  assign o_waddr = waddr_q;
  assign o_wdata = wdata_q;
  assign o_wbe = wbe_q;

  // Control state machine (reset-bearing flops only).
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      state <= IDLE;
      we_q  <= 1'b0;
      o_sat <= 1'b0;
    end else begin
      we_q  <= gm_valid_q[MulStages-1] || red_last_sr_q[0];
      o_sat <= 1'b0;
      if (accept) state <= PRE;
      else
        case (state)
          IDLE: ;
          PRE: begin
            if (grp_mul_op) begin
              if (!body) state <= IDLE;
              else state <= o_final_read ? GM_WAIT : GM_LAUNCH;
            end else if (reduce_op) begin
              if (!body) state <= IDLE;
              else if (!red_stall) state <= rd_last ? GR_WAIT : GR_FEED;
            end else if ((mask_logic || mask_unit_op) && !body) begin
              state <= IDLE;
            end else begin
              state <= PRE_RD;
            end
          end
          GM_LAUNCH: if (rd_last) state <= GM_WAIT;
          GM_WAIT: if (final_read_q[MulStages+1]) state <= IDLE;
          GR_FEED: if (rd_last) state <= GR_WAIT;
          GR_WAIT: if (final_read_q[{1'b0, red_stages_q}+4'd1]) state <= IDLE;
          PRE_RD: state <= SNAP;
          SNAP: state <= mask_logic ? ML_WRITE : mask_unit_op ? MS_FEED : ADDRESS;
          ML_WRITE: begin
            we_q <= 1'b1;
            if (ml_beat_q == ml_last_beat_q) state <= IDLE;
          end
          MS_FEED: begin
            if (mask_valid) we_q <= mask_scan || (|ms_wb_byte_be);
            if (ms_beat_q == ms_last_beat_q) state <= MS_WAIT;
          end
          MS_WAIT: begin
            if (mask_valid) begin
              we_q <= mask_scan || (|ms_wb_byte_be);
              if (ms_wb_beat_q == ms_last_beat_q) state <= IDLE;
            end
          end
          ADDRESS: state <= (idx_q >= limit_q) ? IDLE : READ;
          READ: state <= READ2;
          READ2: state <= CAPTURE;
          CAPTURE: state <= EXTRACT;
          EXTRACT: state <= INDEX;
          INDEX: state <= permute ? GREAD : LAUNCH;
          GREAD: state <= GREAD2;
          GREAD2: state <= GCAP;
          GCAP: state <= GEXTRACT;
          GEXTRACT: state <= LAUNCH;
          LAUNCH: state <= simple_op ? FORMAT : WAIT_RESULT;
          WAIT_RESULT: begin
            if (mul_ovalid) state <= PRODUCT;
            else if (fixed_valid || div_valid) state <= FORMAT;
          end
          PRODUCT: state <= ROUND_START;
          ROUND_START: state <= ROUND_WAIT;
          ROUND_WAIT: if (fixed_valid) state <= FORMAT;
          FORMAT: begin
            we_q  <= write_element_q;
            o_sat <= sat_q;
            state <= WRITE;
          end
          WRITE: state <= ADVANCE;
          ADVANCE: state <= ADDRESS;
          default: state <= IDLE;
        endcase
    end
  end

  // Reset-free datapath registers (no i_rst fanout on wide datapath flops).
  always_ff @(posedge i_clk) begin
    if (gm_read_q[1] || red_read_q[1]) begin
      if (ex_q.first) mask0_q <= i_rdata[3];
      if (ex_q.lane == '0) regs_q <= i_rdata[2:0];
      else if (gm_read_q[1] && ex_q.wide && ex_q.lane == LaneBits'(WideQuarters))
        regs_q[2] <= i_rdata[2];
    end
    if (gm_valid_q[MulStages-1]) begin
      waddr_q <= wb.vd;
      wbe_q   <= gm_wbe_next;
      wdata_q <= gm_wdata_next;
    end else if (red_last_sr_q[0]) begin
      waddr_q <= red_vd_q[0];
      wbe_q   <= Bytes'(red_be_q[0]);
      wdata_q <= VLEN'(red_result);
    end

    if (accept) begin
      rd_beat_q <= '0;
      rd_first_q <= 1'b1;
      insn_q <= i_insn;
      sew_q <= i_sew;
      lmul_q <= i_lmul;
      rm_q <= i_vxrm;
      scalar_q <= i_scalar;
      if (i_insn[14:12] == 3) begin
        if (i_insn[31:26] == 6'h10 || i_insn[31:26] == 6'h11 ||
              i_insn[31:26] == 6'h20 || i_insn[31:26] == 6'h21)
          scalar_q <= 64'($signed(i_insn[19:15]));
        else scalar_q <= 64'(i_insn[19:15]);
      end
      vl_q <= i_vl;
      vstart_q <= i_vstart;
      idx_q <= i_vstart;
      out_idx_q <= 0;
      limit_q <= i_vl;
      vlmax_q <= i_lmul[2] ? ((MaskBits+1)'(Bytes) >> (4'(i_sew) + (4'd8 - {1'b0,i_lmul}))) :
            (((MaskBits+1)'(Bytes) << i_lmul[1:0]) >> i_sew);
      raddr_q[0] <= i_insn[24:20];
      raddr_q[1] <= i_insn[19:15];
      raddr_q[2] <= i_insn[11:7];
      raddr_q[3] <= 5'd0;
    end else if (rd_mul || rd_red) begin
      rd_first_q <= 1'b0;
      rd_beat_q  <= rd_beat_q + 7'd1;
      if (rd_mul && (&rd_beat_q[LaneBits-1:0])) begin
        raddr_q[0] <= raddr_q[0] + 5'd1;
        raddr_q[1] <= raddr_q[1] + 5'd1;
      end else if (rd_red && red_reg_end) begin
        raddr_q[0] <= raddr_q[0] + 5'd1;
      end
      if (rd_mul && ((&rd_beat_q[LaneBits-1:0]) ||
          (wide_mul && rd_beat_q[LaneBits-1:0] == LaneBits'(WideQuarters - 1))))
        raddr_q[2] <= raddr_q[2] + 5'd1;
    end

    // The issue pulse can only arrive in IDLE or a stream state. None
    // of those states updates the element datapath below. Keep the
    // issue and FP idle checks off the wide operand and result enables.
    case (state)
      PRE: begin
        rd_last_q       <= last_beat;
        red_stages_q    <= red_stages_cur;
        mask_dest_q     <= mask_dest;
        compress_q      <= compress;
        dw_q            <= dw;
        ml_beat_q       <= LaneBits'(vstart_q >> 6);
        ml_first_beat_q <= LaneBits'(vstart_q >> 6);
        ml_last_beat_q  <= LaneBits'(ml_last >> 6);
        ml_last_bit_q   <= ml_last[5:0];
        ml_same_src_q   <= vs1 == vs2;
        ms_first_q      <= 1'b1;
        ms_beat_q       <= ms_start_beat_d;
        ms_wb_beat_q    <= ms_start_beat_d;
        ms_start_beat_q <= ms_start_beat_d;
        ms_last_beat_q  <= ms_end_beat_d;
        ms_vstart_lo_q  <= ms_vstart_lo_d;
        ms_last_lo_q    <= ms_last_lo_d;
        if (grp_mul_op && offset_start) begin
          rd_beat_q  <= 7'(first_g_raw) << LaneBits;
          raddr_q[0] <= vs2 + 5'(first_g_raw);
          raddr_q[1] <= vs1 + 5'(first_g_raw);
          raddr_q[2] <= vd + (5'(first_g_raw) << wide_mul);
        end
      end
      SNAP: begin
        mask2_q <= i_rdata[0];
        mask1_q <= i_rdata[1];
        mask0_q <= i_rdata[3];
        if (mask_logic || mask_scan) regs_q[2] <= i_rdata[2];
        if (scalar_move) begin
          limit_q <= do_insert ? 16'd1 : 16'd0;
          idx_q   <= 0;
        end
      end
      ML_WRITE: begin
        waddr_q <= vd;
        wdata_q <= {Lanes{ml_merged}};
        wbe_q <= Bytes'(8'hff) << {ml_beat_q, 3'b000};
        ml_beat_q <= ml_beat_q + LaneBits'(1);
      end
      MS_FEED, MS_WAIT: begin
        if (state == MS_FEED) begin
          ms_first_q <= 1'b0;
          ms_beat_q  <= ms_beat_q + 6'd1;
        end
        if (mask_valid) begin
          waddr_q <= mask_scan ? vd : (vd + 5'(ms_wb_beat_q >> LaneBits));
          wdata_q <= {Lanes{mask_scan ? ms_wb_merged : id_op ? ms_wb_id_res : mask_result}};
          wbe_q <= (mask_scan ? Bytes'(8'hff) : Bytes'(ms_wb_byte_be)) <<
              {ms_wb_beat_q[LaneBits-1:0], 3'b000};
          ms_wb_beat_q <= ms_wb_beat_q + 6'd1;
        end
      end
      ADDRESS: begin
        source_idx_q <= idx_q;
        raddr_q[0]   <= vs2 + 5'(abyte_addr >> ByteBits);
        raddr_q[1]   <= vs1 + 5'(bbyte_addr >> ByteBits);
        raddr_q[2]   <= mask_dest_q ? vd : (vd + 5'(dbyte_addr >> ByteBits));
        raddr_q[3]   <= 5'd0;
      end
      CAPTURE: regs_q <= i_rdata[2:0];
      EXTRACT: begin
        a_q <= cut(64'(regs_q[0] >> (8 * int'(abyte[ByteBits-1:0]))), aw);
        b_q <= cut(use_scalar ? scalar_q : 64'(regs_q[1] >> (8 * int'(bbyte[ByteBits-1:0]))), bw);
        c_q <= cut(64'(regs_q[2] >> (8 * int'(dbyte[ByteBits-1:0]))), dw_q);
        active_q <= scalar_move || carry_op || insn_q[25] || mask0_q[MaskBits'(idx_q)];
        sat_q <= 1'b0;
      end
      INDEX: begin
        source_idx_q <= source_index_d[15:0];
        source_valid_q <= source_valid_d;
        insert_q <= insert_d;
        write_element_q <= active_q && write_d;
        if (permute) raddr_q[0] <= vs2 + 5'((source_index_d[15:0] << aw) >> ByteBits);
      end
      GCAP: regs_q[0] <= i_rdata[0];
      GEXTRACT: begin
        a_q <= insert_q ? cut(scalar_q, sew_q) :
            (source_valid_q ? cut(64'(regs_q[0] >> (8 * int'(abyte[ByteBits-1:0]))), aw) : 64'd0);
      end
      LAUNCH: if (simple_op) result_q <= scalar_move ? cut(scalar_q, sew_q) : a_q;
      WAIT_RESULT: begin
        if (mul_ovalid) begin
          result_q  <= mul_result;
          product_q <= mul_wide;
        end else if (fixed_valid) begin
          result_q <= fixed_result;
          sat_q <= fixed_sat && active_q;
        end else if (div_valid) begin
          result_q <= div_result;
        end
      end
      PRODUCT: begin
        case (sew_q)
          0: product_q <= 128'($signed(product_q[15:0]));
          1: product_q <= 128'($signed(product_q[31:0]));
          2: product_q <= 128'($signed(product_q[63:0]));
          default: ;
        endcase
      end
      ROUND_WAIT:
      if (fixed_valid) begin
        result_q <= fixed_result;
        sat_q <= fixed_sat && active_q;
      end
      FORMAT: begin
        waddr_q <= vd + 5'(dbyte >> ByteBits);
        wdata_q <= VLEN'(result_q) << (8 * int'(dbyte[ByteBits-1:0]));
        wbe_q   <= ((Bytes'(1) << (4'd1 << dw_q)) - Bytes'(1)) << int'(dbyte[ByteBits-1:0]);
        if (mask_dest_q) begin
          waddr_q <= vd;
          wdata_q <= (regs_q[2] & ~(VLEN'(1) << idx_q)) | (VLEN'(result_q[0]) << idx_q);
          wbe_q   <= Bytes'(1) << (idx_q >> 3);
        end
      end
      ADVANCE: begin
        if (compress && mask1_q[MaskBits'(idx_q)]) out_idx_q <= out_idx_q + 1;
        idx_q <= idx_q + 1;
      end
      default: ;
    endcase
  end

`ifndef SYNTHESIS
`ifndef FORMAL
  logic ie_reset_seen_q = 1'b0;
  logic rd_slot_q, rd_slot_d1_q, rd_slot_d2_q;
  always_ff @(posedge i_clk) begin
    rd_slot_q    <= !i_rst && o_rd_slot_next;
    rd_slot_d1_q <= !i_rst && rd_slot_q;
    rd_slot_d2_q <= !i_rst && rd_slot_d1_q;
  end
  always @(posedge i_clk) begin
    if (i_rst) ie_reset_seen_q <= 1'b1;
    if (ie_reset_seen_q && !i_rst) begin
      // Every sample that a product stream at element 0 consumes was announced.
      if (ex_q.start == 0 && gm_read_q[1] && (ex_q.lane == '0 || ex_q.first)) begin
        p_slot_covers_consume :
        assert (rd_slot_d2_q)
        else $error("vec_int_exec: consumed register file data without a read slot");
      end
      assert (!(state == LAUNCH && mask_op_sel))
      else $error("vec_int_exec: mask_op_sel reached LAUNCH");
      if (state == MS_FEED || state == MS_WAIT)
        assert (mask_unit_op)
        else $error("vec_int_exec: non-mask op in MS_FEED/MS_WAIT");
      assert (!mask_valid || state == MS_FEED || state == MS_WAIT)
      else $error("vec_int_exec: unexpected u_mask.o_valid outside MS_FEED/MS_WAIT");
      assert (!((state == MS_FEED || state == MS_WAIT) &&
                (gm_valid_q[MulStages-1] || red_last_sr_q[0])))
      else $error("vec_int_exec: mask write collided with product/reduction write");
      assert (!(red_read_q[1] && ex_q.last && (ex_red_stages < 3'(RedStages)) &&
                red_last_sr_q[ex_red_stages]))
      else $error("vec_int_exec: reduction final countdown collision");
      assert (!red_last_sr_q[0] || red_valid)
      else $error("vec_int_exec: reduction final strobe misaligned with u_red.o_valid");
      assert (!gm_valid_q[MulStages-1] || mul_ovalid)
      else $error("vec_int_exec: product tag misaligned with u_mul.o_valid");
      assert (!(gm_valid_q[MulStages-1] && red_last_sr_q[0]))
      else $error("vec_int_exec: stream write collision");
      assert (!accept || o_idle || o_finishing || o_stream_ready)
      else $error("vec_int_exec: instruction replaced before last read");
    end
  end
`endif
`endif
endmodule
