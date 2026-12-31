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
// Integer multiply, multiply-accumulate and packed dot products stream
// MUL_LANES 64-bit results per cycle, or half as many 128-bit widening
// results. Both accumulator paths take distance 1 directly and distances
// 2..10 from the multiplier ring.
// Integer and widening-sum reductions stream up to four 64-bit lanes per cycle
// (128 bits at VLEN=128, 256 bits at VLEN=256/512) through the pipelined
// reduction tree.
// Mask-register logical operations write 64 packed bits per cycle.
// Mask prefix scans (vmsbf/vmsof/vmsif), viota.m and vid.v stream through
// the pipelined 64-bit vec_mask_unit (64 mask bits or 64/SEW elements per
// cycle). Vector slides (vslideup/down, vslide1up/down) and scalar gathers
// (vrgather.vx/.vi) stream one full VLEN-bit destination register per cycle
// (slides via a two-stage registered coarse-then-fine byte barrel shifter).
// Vector gathers (vrgather.vv, vrgatherei16.vv) pipeline index lookup with
// source gather reads at one element per cycle (plus a single-register vs2
// snapshot fast path at LMUL <= 1), and vcompress.vm scans one source element
// per cycle into a VLEN-bit destination staging buffer. Integer divide and
// remainder (vdiv*, vrem*) dispatch active elements dynamically across a
// four-lane vec_div_lane pool with a registered launch stage, 0-cycle
// masked-element skip, and a shared writeback demux. Fixed-point operations,
// carry/borrow and extensions stream 128, 256 or 512 destination bits per cycle.
// Mask carries commit together after the last read. Scalar insert writes
// the low element directly from the scalar captured at issue.
// Register-file read addresses, read data (two cycles via vec_engine's
// registered VRF output) and write outputs are registered. Inactive bytes are
// held.
module vec_int_exec #(
    parameter int unsigned VLEN = 256,
    // Split issue can replace a stream once the last read is sampled.
    parameter bit STREAM_ISSUE = 1'b0,
    parameter int unsigned MUL_LANES = (VLEN == 512) ? vec_pkg::MulLanes512 : VLEN / 64,
    localparam int unsigned Lanes = VLEN / 64,
    localparam int unsigned LaneBits = $clog2(Lanes),
    localparam int unsigned RedLanes = (Lanes >= 4) ? 4 : Lanes,
    localparam int unsigned RedWidth = 64 * RedLanes,
    localparam int unsigned RedActW = 8 * RedLanes,
    localparam int unsigned RedBeatsPerReg = Lanes / RedLanes,
    localparam int unsigned RedShiftBase = $clog2(RedActW),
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
    input logic i_pair_yield = 1'b0,
    input logic i_pair_grant = 1'b0,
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
  typedef enum logic [5:0] {
    IDLE       = 6'd0,
    PRE        = 6'd1,
    PRE_RD     = 6'd2,
    SNAP       = 6'd3,
    SLIDE_RUN  = 6'd22,
    GATHER_RUN = 6'd23,
    GM_LAUNCH  = 6'd24,
    GM_WAIT    = 6'd25,
    COMP_RUN   = 6'd26,
    GR_FEED    = 6'd27,
    GR_WAIT    = 6'd28,
    ML_WRITE   = 6'd29,
    MS_FEED    = 6'd30,
    MS_WAIT    = 6'd31,
    DIV_ADDR   = 6'd32,
    DIV_RD     = 6'd33,
    DIV_SNAP   = 6'd34,
    DIV_RUN    = 6'd35,
    DIV_WRITE  = 6'd36,
    FX_FEED    = 6'd37,
    FX_WAIT    = 6'd38
  } state_e;
  state_e state;
  logic [31:0] insn_q;
  logic [1:0] sew_q, rm_q;
  logic [2:0] lmul_q;
  logic [15:0] vl_q, vstart_q, out_idx_q;
  // Even a restart inside a nonempty body must leave element zero alone.
  // Record the full request on acceptance. Scalar moves spend one cycle
  // in PRE. A held multiply or reduction can never repeat this pulse.
  logic do_insert_q;
  wire do_insert = do_insert_q;
  // At e8 and m8 a group can hold exactly VLEN elements.
  logic [MaskBits:0] vlmax_q;
  logic [63:0] scalar_q;
  logic [VLEN-1:0] mask0_q, mask1_q, mask2_q;
  logic [2:0][VLEN-1:0] regs_q;
  logic [63:0] a_q;
  logic [3:0][4:0] raddr_q;
  logic we_q;
  logic [4:0] waddr_q;
  logic [VLEN-1:0] wdata_q;
  logic [Bytes-1:0] wbe_q;

  // Source registers advance every beat at full width, every two beats
  // for widening products. Four lanes at VLEN 512 double both intervals.
  // Control follows the VRF read and fabric registers. At the boundary
  // rf_rdata_q holds the incoming word while regs_q holds the snapshot.
  if (MUL_LANES != Lanes && !(VLEN == 512 && MUL_LANES == 4)) begin : gen_bad_mul_lanes
    $fatal(1, "MUL_LANES must be VLEN/64 or four at VLEN 512");
  end
  localparam int unsigned MulStages = 7;
  localparam int unsigned RedStages = 6;
  localparam int unsigned MulLanes = MUL_LANES;
  localparam int unsigned MulActW = 8 * MulLanes;
  localparam int unsigned MulShiftBase = $clog2(MulActW);
  localparam int unsigned MulBeatsPerReg = Lanes / MulLanes;
  localparam int unsigned MulBeatShift = (MulBeatsPerReg > 1) ? $clog2(MulBeatsPerReg) : 0;
  localparam int unsigned MulLaneShift = $clog2(MulLanes);
  localparam int unsigned WideMulLanes = MulLanes / 2;
  localparam int unsigned WideWidth = 128 * WideMulLanes;
  localparam int unsigned WideBytes = 16 * WideMulLanes;
  localparam int unsigned WideActW = 8 * WideMulLanes;
  localparam int unsigned WideShiftBase = $clog2(WideActW);
  localparam int unsigned WideLaneShift = (WideMulLanes > 1) ? $clog2(WideMulLanes) : 0;
  localparam int unsigned WideBeatsPerSrcReg = Lanes / WideMulLanes;
  localparam int unsigned WideSrcBeatShift = $clog2(WideBeatsPerSrcReg);
  localparam int unsigned WideDestBeatsPerReg = VLEN / WideWidth;
  localparam int unsigned BypDepth = 10;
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
    logic wide, mac, swap_ac;
    logic [1:0] sew;
    logic [4:0] vd;
    logic [LaneBits-1:0] lane;
  } write_tag_t;
  write_tag_t first_tag, s1_tag, s2_tag, wb;
  logic [$bits(first_tag)-1:0] gm_tag_q[MulStages];
  logic [WideWidth-1:0] wide_addend_q[MulStages];
  logic [MulActW-1:0] act_q;
  logic [MulActW-1:0] be_q[1:MulStages-1];
  logic [BypDepth-1:0] byp_valid_q;
  logic [BypDepth-2:0] byp_match_q;
  logic wb_match_q, wb_late_z_match_q, s2_late_z_en_q, s2_wide_mac_en_q;
  logic [4:0] byp_vd_q[BypDepth];
  logic [Bytes-1:0] byp_be_q[BypDepth];
  logic [VLEN-1:0] byp_data_q[BypDepth];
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
  // Equal source addresses name one operand. Use one snapshot twice
  // for vmset and vmclr even with independent executor test inputs.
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

  logic [5:0] f6;
  logic [2:0] f3;
  logic [4:0] vd, vs1, vs2;
  logic iv, mv, scalar_move, mask_logic, mask_scan, iota, id_op, mask_unit_op;
  logic reduce_op, wide_reduce, narrow, extend_op, carry_mask;
  logic multiply_op, wide_mul, wide_mac, fractional, grp_mul_op, divide_op, fx_op, compress;
  logic slide_up, slide_down, slide_op, slide1;
  logic gather_op, gather_ei16, gather_scalar;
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
  // Narrow clips read elements twice the destination width.
  function automatic logic is_clip(input logic [31:0] op);
    is_clip = (op[14:12] == 0 || op[14:12] == 3 || op[14:12] == 4) && op[31:27] == 5'b10111;
  endfunction
  assign narrow = is_clip(insn_q);
  assign extend_op = (f3 == 2) && (f6 == 6'h12);
  assign carry_op = iv && (f6 >= 6'h10) && (f6 <= 6'h13);
  assign carry_mask = carry_op && f6[0];
  assign fractional = iv && (f6 == 6'h27) && (f3 != 3);
  assign wide_mul = mv && (f6 >= 6'h38);
  assign wide_mac = mv && (f6 >= 6'h3c);
  assign multiply_op = fractional || wide_mul || (mv && (f6[5:2] == 4'b1001 || f6[5:3] == 3'b101));
  assign grp_mul_op = multiply_op && (MulLanes == 8 || !fractional);
  assign divide_op = mv && (f6 >= 6'h20) && (f6 <= 6'h23);
  assign fx_op = carry_op || extend_op || (MulLanes != 8 && fractional) || narrow ||
      (mv && f6[5:2] == 4'b0010) ||
      (iv && (f6[5:2] == 4'b1000 || f6[5:1] == 5'b10101));
  assign slide_up = (f6 == 6'h0e) && ((f3 == 3'd3) || (f3 == 3'd4) || (f3 == 3'd6));
  assign slide_down = (f6 == 6'h0f) && ((f3 == 3'd3) || (f3 == 3'd4) || (f3 == 3'd6));
  assign slide_op = slide_up || slide_down;
  assign slide1 = f3 == 3'd6;
  assign gather_op = (iv && (f6 == 6'h0c)) || ((f3 == 3'd0) && (f6 == 6'h0e));
  assign gather_ei16 = (f3 == 3'd0) && (f6 == 6'h0e);
  assign gather_scalar = gather_op && use_scalar;
  assign compress = (f3 == 2) && (f6 == 6'h17);
  assign use_scalar = (f3 == 3) || (f3 == 4) || (f3 == 6);

  function automatic logic [63:0] extract_elem64(
      input logic [VLEN-1:0] vec, input logic [ByteBits-1:0] boff, input logic [1:0] w);
    logic [Lanes-1:0][63:0] lane_arr;
    logic [63:0] lane;
    logic [7:0] b0;
    logic [15:0] h0;
    logic [31:0] w0;
    lane_arr = vec;
    lane = lane_arr[boff[ByteBits-1:3]];
    unique case (boff[2:0])
      3'd0:    b0 = lane[7:0];
      3'd1:    b0 = lane[15:8];
      3'd2:    b0 = lane[23:16];
      3'd3:    b0 = lane[31:24];
      3'd4:    b0 = lane[39:32];
      3'd5:    b0 = lane[47:40];
      3'd6:    b0 = lane[55:48];
      default: b0 = lane[63:56];
    endcase
    unique case (boff[2:1])
      2'd0:    h0 = lane[15:0];
      2'd1:    h0 = lane[31:16];
      2'd2:    h0 = lane[47:32];
      default: h0 = lane[63:48];
    endcase
    w0 = boff[2] ? lane[63:32] : lane[31:0];
    unique case (w)
      2'd0:    extract_elem64 = 64'(b0);
      2'd1:    extract_elem64 = 64'(h0);
      2'd2:    extract_elem64 = 64'(w0);
      default: extract_elem64 = lane;
    endcase
  endfunction

  // A gather supplies a byte offset. Compress supplies an element index
  // that wraps at a register boundary. Select one 64-bit lane while
  // decoding the position and width within that lane.
  function automatic logic [63:0] perm_broadcast(
      input logic [VLEN-1:0] data, input logic [ByteBits-1:0] pos, input logic [1:0] w,
      input logic by_element, input logic valid);
    logic [Lanes-1:0][63:0] lanes;
    logic [LaneBits-1:0] group;
    logic [63:0] lane;
    logic [1:0] idx16;
    logic idx32;
    logic [7:0] e8;
    logic [15:0] e16;
    logic [31:0] e32;
    lanes = data;
    group = pos[ByteBits-1:3];
    if (by_element) begin
      unique case (w)
        2'd0:    group = pos[ByteBits-1:3];
        2'd1:    group = pos[ByteBits-2:2];
        2'd2:    group = pos[ByteBits-3:1];
        default: group = pos[ByteBits-4:0];
      endcase
    end
    lane = lanes[group];
    idx16 = by_element ? pos[1:0] : pos[2:1];
    idx32 = by_element ? pos[0] : pos[2];
    e8 = '0;
    e16 = '0;
    e32 = '0;
    for (int i = 0; i < 8; i++) begin
      e8 |= {8{valid && w == 2'd0 && pos[2:0] == 3'(i)}} & lane[8*i+:8];
    end
    for (int i = 0; i < 4; i++) begin
      e16 |= {16{valid && w == 2'd1 && idx16 == 2'(i)}} & lane[16*i+:16];
    end
    for (int i = 0; i < 2; i++) begin
      e32 |= {32{valid && w == 2'd2 && idx32 == 1'(i)}} & lane[32*i+:32];
    end
    perm_broadcast = {8{e8}} | {4{e16}} | {2{e32}} | ({64{valid && w == 2'd3}} & lane);
  endfunction

  function automatic logic [Bytes-1:0] perm_byte_en(input logic [ByteBits-1:0] boff,
                                                    input logic [1:0] w);
    for (int b = 0; b < Bytes; b++) begin
      logic [ByteBits-1:0] bv;
      bv = ByteBits'(b);
      unique case (w)
        2'd0:    perm_byte_en[b] = bv == boff;
        2'd1:    perm_byte_en[b] = bv[ByteBits-1:1] == boff[ByteBits-1:1];
        2'd2:    perm_byte_en[b] = bv[ByteBits-1:2] == boff[ByteBits-1:2];
        default: perm_byte_en[b] = bv[ByteBits-1:3] == boff[ByteBits-1:3];
      endcase
    end
  endfunction

  // Select one register's execution mask in parallel for each width.
  // Only the selected width contributes to the byte enables.
  typedef struct packed {
    logic [Bytes-1:0]   e8;
    logic [Bytes/2-1:0] e16;
    logic [Bytes/4-1:0] e32;
    logic [Bytes/8-1:0] e64;
  } perm_masks_t;

  function automatic perm_masks_t reg_masks(input logic [VLEN-1:0] v0, input logic [2:0] g,
                                            input logic [1:0] w);
    logic [  Bytes-1:0] m0;
    logic [Bytes/2-1:0] m1;
    logic [Bytes/4-1:0] m2;
    logic [Bytes/8-1:0] m3;
    unique case (g)
      3'd0: begin
        m0 = v0[0+:Bytes];
        m1 = v0[0+:(Bytes/2)];
        m2 = v0[0+:(Bytes/4)];
        m3 = v0[0+:(Bytes/8)];
      end
      3'd1: begin
        m0 = v0[Bytes+:Bytes];
        m1 = v0[(Bytes/2)+:(Bytes/2)];
        m2 = v0[(Bytes/4)+:(Bytes/4)];
        m3 = v0[(Bytes/8)+:(Bytes/8)];
      end
      3'd2: begin
        m0 = v0[2*Bytes+:Bytes];
        m1 = v0[2*(Bytes/2)+:(Bytes/2)];
        m2 = v0[2*(Bytes/4)+:(Bytes/4)];
        m3 = v0[2*(Bytes/8)+:(Bytes/8)];
      end
      3'd3: begin
        m0 = v0[3*Bytes+:Bytes];
        m1 = v0[3*(Bytes/2)+:(Bytes/2)];
        m2 = v0[3*(Bytes/4)+:(Bytes/4)];
        m3 = v0[3*(Bytes/8)+:(Bytes/8)];
      end
      3'd4: begin
        m0 = v0[4*Bytes+:Bytes];
        m1 = v0[4*(Bytes/2)+:(Bytes/2)];
        m2 = v0[4*(Bytes/4)+:(Bytes/4)];
        m3 = v0[4*(Bytes/8)+:(Bytes/8)];
      end
      3'd5: begin
        m0 = v0[5*Bytes+:Bytes];
        m1 = v0[5*(Bytes/2)+:(Bytes/2)];
        m2 = v0[5*(Bytes/4)+:(Bytes/4)];
        m3 = v0[5*(Bytes/8)+:(Bytes/8)];
      end
      3'd6: begin
        m0 = v0[6*Bytes+:Bytes];
        m1 = v0[6*(Bytes/2)+:(Bytes/2)];
        m2 = v0[6*(Bytes/4)+:(Bytes/4)];
        m3 = v0[6*(Bytes/8)+:(Bytes/8)];
      end
      default: begin
        m0 = v0[7*Bytes+:Bytes];
        m1 = v0[7*(Bytes/2)+:(Bytes/2)];
        m2 = v0[7*(Bytes/4)+:(Bytes/4)];
        m3 = v0[7*(Bytes/8)+:(Bytes/8)];
      end
    endcase
    unique case (w)
      2'd0:    {m1, m2, m3} = '0;
      2'd1:    {m0, m2, m3} = '0;
      2'd2:    {m0, m1, m3} = '0;
      default: {m0, m1, m2} = '0;
    endcase
    reg_masks = {m0, m1, m2, m3};
  endfunction

  // Adjacent source register pair {hi_raddr, lo_raddr} for destination group g.
  function automatic logic [9:0] slide_src_pair(input logic [4:0] base_vs2, input logic [2:0] g,
                                                input logic up, input logic [2:0] roff,
                                                input logic bzero);
    logic [4:0] r0, r1;
    if (!up) begin
      r0 = base_vs2 + {2'b00, g} + {2'b00, roff};
      r1 = base_vs2 + {2'b00, g} + {2'b00, roff} + 5'd1;
    end else if (bzero) begin
      r0 = base_vs2 + {2'b00, g} - {2'b00, roff};
      r1 = r0;
    end else begin
      r0 = base_vs2 + {2'b00, g} - {2'b00, roff} - 5'd1;
      r1 = base_vs2 + {2'b00, g} - {2'b00, roff};
    end
    slide_src_pair = {r1, r0};
  endfunction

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
  // A restart in a later register takes one extra address cycle. The
  // bounds come from the saved configuration.
  // A register holds Bytes >> SEW elements, a 64-bit mask beat 8 >> SEW,
  // a non-widening multiply beat MulActW >> SEW, a widening multiply beat
  // WideActW >> SEW, and a reduction beat RedActW >> SEW, so the shifts of
  // vstart and vl below are constants selected by sew_q.
  logic [2:0] epl_shift, mul_epl_shift, wmul_epl_shift, red_epl_shift;
  logic [2:0] red_stages_cur, ex_red_stages;
  logic [3:0] max_g;
  logic [15:0] vl_m1, first_g_raw, last_g_raw, first_lane_raw, last_lane_raw;
  logic [15:0] mul_last_lane_raw, wmul_last_lane_raw, red_last_lane_raw;
  logic [6:0] last_beat, mul_last_beat, wmul_last_beat, red_last_beat;
  logic body, offset_start, mul_single_beat, wmul_single_beat, red_single_beat;
  logic red_stall, red_reg_end, mul_src_reg_end, mul_dst_reg_end, mul_want_rd_next;
  assign epl_shift = 3'd3 - {1'b0, sew_q};
  assign mul_epl_shift = 3'(MulShiftBase) - {1'b0, sew_q};
  assign wmul_epl_shift = 3'(WideShiftBase) - {1'b0, sew_q};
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
        mul_last_lane_raw = vl_m1 >> MulShiftBase;
        mul_single_beat = (vl_q != 16'd0) && (vl_q <= 16'(MulActW));
        wmul_last_lane_raw = vl_m1 >> WideShiftBase;
        wmul_single_beat = (vl_q != 16'd0) && (vl_q <= 16'(WideActW));
        red_last_lane_raw = vl_m1 >> RedShiftBase;
        red_single_beat = (vl_q != 16'd0) && (vl_q <= 16'(RedActW));
      end
      2'd1: begin
        first_g_raw = vstart_q >> (ByteBits - 1);
        last_g_raw = vl_m1 >> (ByteBits - 1);
        first_lane_raw = vstart_q >> 2;
        last_lane_raw = vl_m1 >> 2;
        mul_last_lane_raw = vl_m1 >> (MulShiftBase - 1);
        mul_single_beat = (vl_q != 16'd0) && (vl_q <= 16'(MulActW >> 1));
        wmul_last_lane_raw = vl_m1 >> (WideShiftBase - 1);
        wmul_single_beat = (vl_q != 16'd0) && (vl_q <= 16'(WideActW >> 1));
        red_last_lane_raw = vl_m1 >> (RedShiftBase - 1);
        red_single_beat = (vl_q != 16'd0) && (vl_q <= 16'(RedActW >> 1));
      end
      2'd2: begin
        first_g_raw = vstart_q >> (ByteBits - 2);
        last_g_raw = vl_m1 >> (ByteBits - 2);
        first_lane_raw = vstart_q >> 1;
        last_lane_raw = vl_m1 >> 1;
        mul_last_lane_raw = vl_m1 >> (MulShiftBase - 2);
        mul_single_beat = (vl_q != 16'd0) && (vl_q <= 16'(MulActW >> 2));
        wmul_last_lane_raw = vl_m1 >> (WideShiftBase - 2);
        wmul_single_beat = (vl_q != 16'd0) && (vl_q <= 16'(WideActW >> 2));
        red_last_lane_raw = vl_m1 >> (RedShiftBase - 2);
        red_single_beat = (vl_q != 16'd0) && (vl_q <= 16'(RedActW >> 2));
      end
      default: begin
        first_g_raw = vstart_q >> (ByteBits - 3);
        last_g_raw = vl_m1 >> (ByteBits - 3);
        first_lane_raw = vstart_q;
        last_lane_raw = vl_m1;
        mul_last_lane_raw = vl_m1 >> (MulShiftBase - 3);
        mul_single_beat = (vl_q != 16'd0) && (vl_q <= 16'(MulActW >> 3));
        wmul_last_lane_raw = vl_m1 >> (WideShiftBase - 3);
        wmul_single_beat = (vl_q != 16'd0) && (vl_q <= 16'(WideActW >> 3));
        red_last_lane_raw = vl_m1 >> (RedShiftBase - 3);
        red_single_beat = (vl_q != 16'd0) && (vl_q <= 16'(RedActW >> 3));
      end
    endcase
  end
  assign max_g = lmul_q[2] ? 4'd0 : ((4'd1 << lmul_q[1:0]) - 4'd1);
  // The CSR file keeps vl at or below VLMAX, so a start below vl falls inside
  // the register group and body alone decides whether PRE has work.
  // Compare each byte in parallel. Two or three bits per comparison
  // fit one LUT, including equality for propagating a lower result.
  (* keep = "true" *)logic [5:0] start_less;
  (* keep = "true" *)logic [5:1] start_equal;
  (* keep = "true" *) logic start_low_less, start_high_less;
  assign start_less[0] = vstart_q[1:0] < vl_q[1:0];
  for (genvar d = 1; d < 5; d++) begin : gen_start_compare
    localparam int unsigned Lo = 3 * d - 1;
    assign start_less[d]  = vstart_q[Lo+:3] < vl_q[Lo+:3];
    assign start_equal[d] = vstart_q[Lo+:3] == vl_q[Lo+:3];
  end
  assign start_less[5] = vstart_q[15:14] < vl_q[15:14];
  assign start_equal[5] = vstart_q[15:14] == vl_q[15:14];
  assign start_low_less = start_less[2] || (start_equal[2] &&
      (start_less[1] || (start_equal[1] && start_less[0])));
  assign start_high_less = start_less[5] || (start_equal[5] &&
      (start_less[4] || (start_equal[4] && start_less[3])));
  assign body = start_high_less || ((&start_equal[5:3]) && start_low_less);
  assign offset_start = first_g_raw != 16'd0;
  assign red_last_beat = 7'(red_last_lane_raw);
  // The largest reduction delay is 15 (six stages, two read
  // stages and seven extra beats). Compare distances from that
  // maximum while computing the last beat. For a remaining
  // product count M and S reduction stages, the last beat
  // that must wait is M - S - 2 = 7 + red_early - mul_gap.
  // Handle negative limits and limits of seven or more separately
  // so the three low bits suffice for the remaining cases.
  (* keep = "true" *)logic [3:0] mul_gap;
  (* keep = "true" *)logic [1:0] red_early;
  (* keep = "true" *) logic red_wait_any, red_wait_all;
  (* keep = "true" *) logic [2:0] red_wait_limit;
  assign mul_gap = 4'd15 - mul_rem_q;
  assign red_early = 2'(3'd6 - red_stages_cur);
  assign red_wait_any = mul_gap <= 4'd7 + {2'b0, red_early};
  assign red_wait_all = mul_gap <= {2'b0, red_early};
  assign red_wait_limit = 3'd7 + {1'b0, red_early} - mul_gap[2:0];
  // Hold a reduction in PRE only when its first beat would catch a longer
  // in-flight reduction at the accumulator, or its final beat would reach
  // writeback on or before an older draining product.
  assign red_stall = (({1'b0, red_stages_cur} + 4'd2) <= red_rem_q) ||
      red_wait_all || (red_wait_any && !(|red_last_beat[6:3]) &&
                       (red_last_beat[2:0] <= red_wait_limit));
  assign red_reg_end = (RedBeatsPerReg == 1) ? 1'b1 : rd_beat_q[0];
  assign mul_src_reg_end = wide_mul ?
      ((WideBeatsPerSrcReg == 2) ? rd_beat_q[0] : (&rd_beat_q[1:0])) :
      ((MulBeatsPerReg == 1) ? 1'b1 : rd_beat_q[0]);
  assign mul_dst_reg_end = wide_mul ?
      ((WideDestBeatsPerReg == 1) ? 1'b1 : rd_beat_q[0]) :
      ((MulBeatsPerReg == 1) ? 1'b1 : rd_beat_q[0]);
  assign mul_last_beat = (last_g_raw > {12'd0, max_g}) ?
      ((7'(max_g) << MulBeatShift) | 7'(MulBeatsPerReg - 1)) : 7'(mul_last_lane_raw);
  assign wmul_last_beat = (last_g_raw > {12'd0, max_g}) ?
      ((7'(max_g) << WideSrcBeatShift) | 7'(WideBeatsPerSrcReg - 1)) : 7'(wmul_last_lane_raw);
  assign last_beat = reduce_op ? red_last_beat : (wide_mul ? wmul_last_beat : mul_last_beat);
  // Gate product-stream reads on !i_pair_grant so a paired FP read never
  // collides with a dot beat; o_rd_slot_next yields one cycle earlier via
  // !i_pair_yield so the engine grants FP cleanly while preserving the read
  // slot announcement for the resumed beat.
  assign rd_mul = !i_pair_grant &&
      ((state == GM_LAUNCH) || (state == PRE && grp_mul_op && body && !offset_start));
  assign rd_red = (state == GR_FEED) || (state == PRE && reduce_op && body && !red_stall);
  // In PRE, beat zero is the last read when one beat holds all of vl. For
  // every vl up to VLMAX this equals last_beat == 0, and it keeps the
  // decrement, shift and group comparison out of the issue, VRF enable and
  // state paths.
  wire at_beat_limit = rd_beat_q == rd_last_q;
  assign rd_last = (state == PRE) ?
      (reduce_op ? red_single_beat : (wide_mul ? wmul_single_beat : mul_single_beat)) :
      at_beat_limit;
  assign o_final_read = (rd_mul || rd_red) && rd_last;
  // On entry to GM_LAUNCH or GR_FEED, PRE has loaded the restart
  // address or consumed the first beat. A stalled PRE recomputes the
  // flag. A paired read in GM_LAUNCH holds both the beat and the flag.
  logic [6:0] mul_start_beat, pre_stream_beat;
  logic stream_last_q;
  assign mul_start_beat = wide_mul ? (7'(first_g_raw) << WideSrcBeatShift) :
      (7'(first_g_raw) << MulBeatShift);
  assign pre_stream_beat = (grp_mul_op && offset_start) ? mul_start_beat : rd_beat_q + 7'd1;
  always_ff @(posedge i_clk) begin
    if (state == PRE) stream_last_q <= pre_stream_beat == last_beat;
    else if (state == GR_FEED || (state == GM_LAUNCH && !i_pair_grant))
      stream_last_q <= (rd_beat_q + 7'd1) == rd_last_q;
  end
  // A paused multiply cannot hand off its read ports. The queue gives
  // vsmul exclusive ownership through its saturation write.
  assign o_stream_ready = !(MulLanes == 8 && fractional) && (
      (state == GM_WAIT || state == GR_WAIT) ||
      (stream_last_q && (state == GR_FEED || (state == GM_LAUNCH && !i_pair_grant))));
  assign o_finishing = (state == IDLE) && we_q;
  assign accept = i_valid && (STREAM_ISSUE || o_idle);
  always_ff @(posedge i_clk) begin
    if (i_rst) do_insert_q <= 1'b0;
    else
      do_insert_q <= accept && i_insn[14:12] == 6 && i_insn[31:26] == 6'h10 &&
        i_vstart == 0 && i_vl != 0;
  end
  // Announce every clock in which a product stream will sample the register
  // file one clock early (every beat refreshes old vd on port 2), yielding on
  // i_pair_yield when a paired FP instruction requests the read ports and
  // re-announcing once the paused beat resumes.
  assign mul_want_rd_next = accept ||
      (state == PRE && grp_mul_op && body && (offset_start || i_pair_grant || !rd_last)) ||
      (state == GM_LAUNCH && (i_pair_grant || !rd_last));
  assign o_rd_slot_next = mul_want_rd_next && !i_pair_yield;

  vec_pkg::mul_op_e  mul_op;
  vec_pkg::mask_op_e mask_op;
  vec_pkg::red_op_e  red_op;
  logic [MulLanes-1:0] mul_lane_valid, mul_lane_ovalid;
  logic mul_ovalid;
  logic [MulLanes-1:0][63:0] mul_lane_x, mul_lane_y, mul_lane_z, mul_lane_result;
  logic [MulLanes-1:0][7:0] mul_late_z_en;
  logic [MulLanes-1:0][63:0] mul_late_z;
  logic [MulLanes-1:0][127:0] mul_lane_wide;
  logic [MulLanes-1:0][63:0] mul_scaled;
  logic [MulLanes-1:0][7:0] mul_overflow;
  logic [1:0] mul_rm;
  assign mul_rm = accept ? i_vxrm : rm_q;
  logic [63:0] mul_result;
  logic [MulLanes-1:0][63:0] beat_a, beat_b, beat_c;
  logic [WideWidth-1:0] mul_wide_beat, wide_addend_next, wide_acc, wide_res;
  logic [64*MulLanes-1:0] mul_res_beat, gm_beat_data;
  logic [VLEN-1:0] gm_wdata_next;
  logic [Bytes-1:0] gm_wbe_next;
  logic [2:0][VLEN-1:0] operands;
  logic [WideWidth-1:0] wide_addend;
  logic [MulActW-1:0] beat_be;
  logic [RedWidth-1:0] red_word_in;
  logic [63:0] red_init_in;
  logic [RedActW-1:0] red_act_in;
  logic [MulActW-1:0] mul_act_in;
  logic mask_valid, red_valid, div_valid;
  logic [63:0] mask_result, red_result, div_result;

  // Dynamic-dispatch four-lane divider pool with a registered launch stage,
  // per-lane completion hold buffers, 0-cycle masked-element skip, and a
  // single shared 64-to-VLEN writeback demux.
  localparam int unsigned DivLanes = 4;
  localparam int unsigned DivLaneBits = $clog2(DivLanes);
  // Divider control flops (reset in control block).
  logic [DivLanes-1:0] div_lane_busy_q, div_lane_done_q;
  logic div_launch_valid_q, div_cap_v0_q;
  logic [Bytes-1:0] div_pending_mask_q;
  // Divider datapath flops (reset-free).
  logic [2:0] div_first_g_q, div_last_g_q, div_g_q;
  logic [ByteBits-1:0] div_vstart_elo_q, div_vlm1_elo_q;
  logic [DivLaneBits-1:0] div_launch_lane_q;
  logic [ByteBits-1:0] div_launch_elem_q;
  logic [63:0] div_launch_a_q, div_launch_b_q;
  logic [DivLanes-1:0][ByteBits-1:0] div_lane_elem_q;
  logic [DivLanes-1:0][63:0] div_lane_hold_q;
  // Divider combinational helpers.
  logic [DivLanes-1:0] div_lane_ivalid, div_lane_ovalid, div_lane_avail, div_wb_oh;
  logic [DivLanes-1:0][63:0] div_lane_result;
  logic [ByteBits-1:0] div_vstart_elo_d, div_vlm1_elo_d;
  logic [Bytes-1:0] div_live, div_snap_pending, div_wb_elem_be;
  logic [VLEN-1:0] div_cur_v0, div_wb_rep;
  logic div_pend_valid, div_avail_any, div_issue_fire, div_wb_valid, div_run_done;
  logic [ByteBits-1:0] div_pend_elem, div_wb_elem, div_wb_boff;
  logic [DivLaneBits-1:0] div_avail_lane, div_wb_lane;
  logic [63:0] div_raw_a, div_raw_b, div_ext_a, div_ext_b, div_wb_res;
  logic [2:0] div_g_next;

  // Each group picks its first live element while the earlier groups
  // report whether they are empty. Only the destination needs a binary
  // index. Both operands use the same one-hot selection.
  localparam int unsigned DivGroups = Bytes / 4;
  (* keep = "true" *) logic [DivGroups-1:0] div_group_live;
  (* keep = "true" *) logic [Bytes-1:0] div_pick;
  for (genvar g = 0; g < DivGroups; g++) begin : gen_div_pick
    wire [3:0] pending = div_pending_mask_q[4*g+:4];
    wire eligible = (div_group_live & DivGroups'((1 << g) - 1)) == '0;
    assign div_group_live[g] = |pending;
    for (genvar i = 0; i < 4; i++) begin : gen_slot
      assign div_pick[4*g+i] = eligible && pending[i] && !(|(pending & 4'((1 << i) - 1)));
    end
  end

  assign div_cur_v0 = div_cap_v0_q ? i_rdata[3] : mask0_q;
  // The mask bits of one group lie within one Bytes-wide slice of v0, and
  // group >> width is the slice's number. The elements keep their
  // positions inside the slice, so a restart point or a body end needs
  // one comparison for all widths and the test for an empty group needs
  // no alignment. Only the pending mask moves the elements down.
  // The group, its width and its limits already hold still in DIV_RD.
  // Decode its slice and its elements there, so that DIV_SNAP has only
  // the mask left, which arrives in that cycle for the first group.
  logic [2:0] div_slice_q;
  logic [Bytes-1:0] div_own, div_own_q;
  wire [ByteBits-1:0] div_first_pos =
      ByteBits'({div_first_g_q, {ByteBits{1'b0}}} >> sew_q) | div_vstart_elo_q;
  wire [ByteBits-1:0] div_last_pos =
      ByteBits'({div_last_g_q, {ByteBits{1'b0}}} >> sew_q) | div_vlm1_elo_q;
  always_comb begin
    for (int i = 0; i < Bytes; i++) begin
      unique case (sew_q)
        2'd0: div_own[i] = 1'b1;
        2'd1: div_own[i] = 1'(i >> (ByteBits - 1)) == div_g_q[0];
        2'd2: div_own[i] = 2'(i >> (ByteBits - 2)) == div_g_q[1:0];
        default: div_own[i] = 3'(i >> (ByteBits - 3)) == div_g_q;
      endcase
      if (div_g_q == div_first_g_q && ByteBits'(i) < div_first_pos) div_own[i] = 1'b0;
      if (div_g_q == div_last_g_q && ByteBits'(i) > div_last_pos) div_own[i] = 1'b0;
    end
  end
  wire [7:0][Bytes-1:0] div_v0_slices = div_cur_v0;
  wire [Bytes-1:0] div_v0_slice = div_v0_slices[div_slice_q];
  assign div_live = div_own_q & ({Bytes{insn_q[25]}} | div_v0_slice);
  wire div_group_empty = div_live == '0;
  always_comb begin
    div_snap_pending = '0;
    for (int w = 0; w < 4; w++) begin
      if (sew_q == 2'(w)) begin
        for (int i = 0; i < Bytes; i++) div_snap_pending[i%(Bytes>>w)] |= div_live[i];
      end
    end
  end

  // A divide advances on writeback or an empty snapshot. Choose the
  // next addresses here so this late decision stays local to these
  // two states. Preserve the usual issue priority when holding.
  logic div_advance;
  (* keep = "true" *) logic [1:0][4:0] div_addr;
  assign div_advance = div_g_q != div_last_g_q &&
      (state == DIV_WRITE || (state == DIV_SNAP && div_group_empty));
  assign div_addr[0] = div_advance ? vs2 + {2'b00, div_g_next} :
      (accept ? i_insn[24:20] : raddr_q[0]);
  assign div_addr[1] = div_advance ? vs1 + {2'b00, div_g_next} :
      (accept ? i_insn[19:15] : raddr_q[1]);

  // DIV_SNAP leaves no element past the end of this register. For each
  // byte position only one element per supported width can start there.
  logic [  Bytes-1:0] div_byte_sel;
  // Keep the width enables separate so the first pick need only drive
  // the low bytes directly. Each upper piece has its own select.
  (* keep = "true" *)logic [Bytes/2-1:0] div_half_sel;
  (* keep = "true" *)logic [Bytes/4-1:0] div_word_sel;
  (* keep = "true" *)logic [Bytes/8-1:0] div_double_sel;
  always_comb begin
    for (int i = 0; i < Bytes; i++) begin
      unique case (sew_q)
        2'd0: div_byte_sel[i] = div_pick[i];
        2'd1: div_byte_sel[i] = i % 2 == 0 && div_pick[i/2];
        2'd2: div_byte_sel[i] = i % 4 == 0 && div_pick[i/4];
        default: div_byte_sel[i] = i % 8 == 0 && div_pick[i/8];
      endcase
    end
    for (int i = 0; i < Bytes / 2; i++) div_half_sel[i] = sew_q != 0 && div_byte_sel[2*i];
    for (int i = 0; i < Bytes / 4; i++) div_word_sel[i] = sew_q[1] && div_byte_sel[4*i];
    for (int i = 0; i < Bytes / 8; i++) div_double_sel[i] = sew_q == 3 && div_byte_sel[8*i];
  end

  function automatic logic [63:0] div_operand(input logic [VLEN-1:0] data);
    div_operand = '0;
    for (int i = 0; i < Bytes; i++) div_operand[7:0] |= {8{div_byte_sel[i]}} & data[8*i+:8];
    for (int i = 0; i < Bytes / 2; i++) begin
      div_operand[15:8] |= {8{div_half_sel[i]}} & data[16*i+8+:8];
    end
    for (int i = 0; i < Bytes / 4; i++) begin
      div_operand[31:16] |= {16{div_word_sel[i]}} & data[32*i+16+:16];
    end
    for (int i = 0; i < Bytes / 8; i++) begin
      div_operand[63:32] |= {32{div_double_sel[i]}} & data[64*i+32+:32];
    end
  endfunction

  always_comb begin
    unique case (sew_q)
      2'd0: begin
        div_vstart_elo_d = vstart_q[ByteBits-1:0];
        div_vlm1_elo_d   = vl_m1[ByteBits-1:0];
      end
      2'd1: begin
        div_vstart_elo_d = {1'b0, vstart_q[ByteBits-2:0]};
        div_vlm1_elo_d   = {1'b0, vl_m1[ByteBits-2:0]};
      end
      2'd2: begin
        div_vstart_elo_d = {2'b00, vstart_q[ByteBits-3:0]};
        div_vlm1_elo_d   = {2'b00, vl_m1[ByteBits-3:0]};
      end
      default: begin
        div_vstart_elo_d = {3'b000, vstart_q[ByteBits-4:0]};
        div_vlm1_elo_d   = {3'b000, vl_m1[ByteBits-4:0]};
      end
    endcase

    div_pend_valid = |div_pending_mask_q;
    div_pend_elem  = '0;
    for (int i = 0; i < Bytes; i++) begin
      div_pend_elem |= {ByteBits{div_pick[i]}} & ByteBits'(i);
    end
    for (int k = 0; k < DivLanes; k++) begin
      div_lane_avail[k] = !div_lane_busy_q[k] && !div_lane_done_q[k] &&
          !(div_launch_valid_q && (div_launch_lane_q == DivLaneBits'(k)));
    end
    div_avail_any  = |div_lane_avail;
    div_avail_lane = '0;
    for (int k = DivLanes - 1; k >= 0; k--) begin
      if (div_lane_avail[k]) div_avail_lane = DivLaneBits'(k);
    end
    div_issue_fire = (state == DIV_RUN) && div_pend_valid && div_avail_any;

    div_raw_a = div_operand(regs_q[0]);
    div_raw_b = use_scalar ? cut(scalar_q, sew_q) : div_operand(regs_q[1]);
    div_ext_a = f6[0] ? sext(div_raw_a, sew_q) : div_raw_a;
    div_ext_b = f6[0] ? sext(div_raw_b, sew_q) : div_raw_b;

    div_wb_valid = (state == DIV_RUN) && (|div_lane_done_q);
    div_wb_lane = '0;
    for (int k = DivLanes - 1; k >= 0; k--) begin
      if (div_lane_done_q[k]) div_wb_lane = DivLaneBits'(k);
    end
    div_wb_oh   = DivLanes'(1) << div_wb_lane;
    div_wb_elem = div_lane_elem_q[div_wb_lane];
    div_wb_res  = div_lane_hold_q[div_wb_lane];
    div_wb_boff = ByteBits'(div_wb_elem << sew_q);
    div_wb_rep  = {Lanes{replicate64(div_wb_res, sew_q)}};
    for (int b = 0; b < Bytes; b++) begin
      logic [ByteBits-1:0] bv;
      bv = ByteBits'(b);
      unique case (sew_q)
        2'd0:    div_wb_elem_be[b] = bv == div_wb_boff;
        2'd1:    div_wb_elem_be[b] = bv[ByteBits-1:1] == div_wb_boff[ByteBits-1:1];
        2'd2:    div_wb_elem_be[b] = bv[ByteBits-1:2] == div_wb_boff[ByteBits-1:2];
        default: div_wb_elem_be[b] = bv[ByteBits-1:3] == div_wb_boff[ByteBits-1:3];
      endcase
    end

    div_run_done = !div_pend_valid && !div_launch_valid_q && (div_lane_busy_q == '0) &&
        div_wb_valid && ((div_lane_done_q & ~div_wb_oh) == '0);
    div_g_next = div_g_q + 3'd1;
  end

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

  // Beat-parallel vslide*, pipelined vrgather*, and pipelined vcompress.vm.
  // Slide control flops (reset in control block).
  logic sl_iss_q, sl_cap_v0_q, sl_s1_v_q, sl_done_q;
  logic [1:0] sl_rd_v_q;
  // Slide datapath flops (reset-free).
  logic sl_up_q, sl_1_q, sl_off_oob_q, sl_byte_zero_q;
  logic [2:0] sl_first_g_q, sl_last_g_q, sl_g_q, sl_r1_g_q, sl_ex_g_q, sl_s1_g_q, sl_reg_off_q;
  logic [3:0] sl_dlim_reg_q;
  logic [ByteBits-1:0] sl_rshift_q, sl_byte_off_q, sl_dlim_byte_q;
  logic [ByteBits-1:0] sl_vstart_blo_q, sl_vlm1_blo_q, sl_vlm1_bhi_q;
  logic [VLEN+55:0] sl_s1_q;
  logic [Bytes-1:0] sl_s1_wbe_q, sl_s1_zero_q, sl_s1_ins_q;

  // Gather control flops (reset in control block).
  logic ga_sc_q, ga_single_q, ga_iss_q, ga_cap_q, ga_done_q;
  logic ga_r1_v_q, ga_ex_v_q, ga_g3_v_q, ga_g4_v_q, ga_g5_v_q;
  logic [1:0] ga_sc_phase_q;
  // Shared gather/compress index pipeline + gather datapath flops (reset-free).
  logic [1:0] ga_bw_q;
  logic ga_sc_valid_q;
  logic [ByteBits-1:0] ga_sc_byte_q;
  logic [MaskBits-1:0] perm_idx_q, perm_r1_idx_q, perm_ex_idx_q;
  logic [MaskBits-1:0] ga_g3_idx_q, ga_g4_idx_q, ga_g5_idx_q;
  logic [ByteBits-1:0] ga_g3_byte_q, ga_g4_byte_q, ga_g5_byte_q;
  logic ga_g3_valid_q, ga_g4_valid_q, ga_g5_valid_q;

  // Compress control flops (reset in control block).
  logic cp_iss_q, cp_cap_q, cp_r1_v_q, cp_ex_v_q;
  // Compress datapath flops (reset-free).
  logic [VLEN-1:0] cp_buf_q;
  logic [Bytes-1:0] cp_be_q, cp_elem_be_q;

  // Combinational slide/gather/compress datapath helpers.
  logic [63:0] sl_off_val_d;
  logic sl_off_oob_d, sl_byte_zero_d;
  logic [MaskBits-1:0] sl_off_bytes_d;
  logic [MaskBits:0] sl_vlmax_bytes_d, sl_down_lim_d;
  logic [2:0] sl_reg_off_d, sl_start_g_d, sl_end_g, sl_next_g;
  logic [ByteBits-1:0] sl_byte_off_d, sl_rshift_d, sl_vstart_blo_d, sl_vlm1_blo_d, sl_vlm1_bhi_d;
  logic [9:0] sl_pre_pair, sl_next_pair;
  logic [2*VLEN-1:0] sl_comb_in;
  logic [LaneBits-1:0] sl_coarse;
  logic [2:0] sl_fine;
  logic [VLEN+55:0] sl_s1_next;
  logic [VLEN-1:0] sl_s2_shifted;
  logic [Bytes-1:0] sl_s1_wbe_d, sl_s1_zero_d, sl_s1_ins_d;
  (* keep = "true" *) perm_masks_t perm_masks;
  (* keep = "true" *) logic [Bytes-1:0] perm_in_range;
  logic [Bytes-1:0] ga_sc_wbe, ga_elem_be;
  logic sl_ex_gt_roff, sl_ex_eq_roff, sl_ex_gt_dlim, sl_ex_eq_dlim;

  logic [MaskBits-1:0] perm_next_idx, ga_wb_idx;
  logic [MaskBits+2:0] ga_wb_dbyte, cp_out_dbyte;
  logic [63:0] ga_ex_val, ga_src_elem;
  logic [63:0] ga_short_word, ga_long_word, ga_word;
  logic [VLEN-1:0] ga_rep_word, cp_rep_word, sl_rep_word, perm_wdata_d;
  logic [ByteBits-1:0] ga_src_byte_d;
  logic [4:0] ga_src_reg_d, perm_waddr_d;
  logic [Bytes-1:0] perm_wbe_d;
  logic ga_src_valid_d, ga_wb_v, ga_wb_act, ga_wb_last;

  logic cp_m1_q, cp_sel_q, cp_r1_last_q, cp_last_q;
  // Replicate the predecoded compress select per 64-bit lane so v0 lookup
  // stays off the wide writeback and staging-buffer muxes.
  (* keep = "true", dont_touch = "true" *) logic [Lanes-1:0] cp_sel_lane_q;
  logic cp_r1_m1, cp_r1_m0, cp_r1_sel;
  logic cp_sel, cp_full, cp_last;
  logic [Bytes-1:0] cp_next_be;
  logic perm_wb_fire;

  assign cp_r1_m1  = cp_cap_q ? i_rdata[1][perm_r1_idx_q] : mask1_q[perm_r1_idx_q];
  assign cp_r1_m0  = cp_cap_q ? i_rdata[3][perm_r1_idx_q] : mask0_q[perm_r1_idx_q];
  assign cp_r1_sel = cp_r1_m1 && (insn_q[25] || cp_r1_m0);

  // Look up vs1, v0 and the final-element flag as the index moves to execute.
  // On the snapshot edge the new masks are still on the read ports.
  always_ff @(posedge i_clk) begin
    if (cp_r1_v_q) begin
      cp_m1_q       <= cp_r1_m1;
      cp_sel_q      <= cp_r1_sel;
      cp_sel_lane_q <= {Lanes{cp_r1_sel}};
      cp_last_q     <= cp_r1_last_q;
    end
  end

  // The count addresses the destination register. Rotate the byte
  // enables by one element on each selection, including a flush.
  // The top byte marks the last slot at every element width.
  always_ff @(posedge i_clk) begin
    if (state == PRE) begin
      cp_elem_be_q <= perm_byte_en('0, sew_q);
    end else if (cp_ex_v_q && cp_m1_q) begin
      unique case (sew_q)
        2'd0:    cp_elem_be_q <= {cp_elem_be_q[Bytes-2:0], cp_elem_be_q[Bytes-1]};
        2'd1:    cp_elem_be_q <= {cp_elem_be_q[Bytes-3:0], cp_elem_be_q[Bytes-1-:2]};
        2'd2:    cp_elem_be_q <= {cp_elem_be_q[Bytes-5:0], cp_elem_be_q[Bytes-1-:4]};
        default: cp_elem_be_q <= {cp_elem_be_q[Bytes-9:0], cp_elem_be_q[Bytes-1-:8]};
      endcase
    end
  end

  if (Lanes == 2) begin : gen_sl_coarse_l2
    assign sl_s1_next = sl_coarse[0] ? sl_comb_in[64+:(VLEN+56)] : sl_comb_in[0+:(VLEN+56)];
  end else if (Lanes == 4) begin : gen_sl_coarse_l4
    always_comb begin
      unique case (sl_coarse)
        2'd0:    sl_s1_next = sl_comb_in[0+:(VLEN+56)];
        2'd1:    sl_s1_next = sl_comb_in[64+:(VLEN+56)];
        2'd2:    sl_s1_next = sl_comb_in[128+:(VLEN+56)];
        default: sl_s1_next = sl_comb_in[192+:(VLEN+56)];
      endcase
    end
  end else begin : gen_sl_coarse_l8
    always_comb begin
      unique case (sl_coarse)
        3'd0:    sl_s1_next = sl_comb_in[0+:(VLEN+56)];
        3'd1:    sl_s1_next = sl_comb_in[64+:(VLEN+56)];
        3'd2:    sl_s1_next = sl_comb_in[128+:(VLEN+56)];
        3'd3:    sl_s1_next = sl_comb_in[192+:(VLEN+56)];
        3'd4:    sl_s1_next = sl_comb_in[256+:(VLEN+56)];
        3'd5:    sl_s1_next = sl_comb_in[320+:(VLEN+56)];
        3'd6:    sl_s1_next = sl_comb_in[384+:(VLEN+56)];
        default: sl_s1_next = sl_comb_in[448+:(VLEN+56)];
      endcase
    end
  end

  always_comb begin
    sl_off_val_d = slide1 ? 64'd1 : scalar_q;
    sl_off_oob_d = sl_off_val_d >= 64'(vlmax_q);
    sl_off_bytes_d = sl_off_val_d[MaskBits-1:0] << sew_q;
    sl_vlmax_bytes_d = vlmax_q << sew_q;
    sl_down_lim_d = sl_vlmax_bytes_d - {1'b0, sl_off_bytes_d};
    sl_reg_off_d = sl_off_bytes_d[MaskBits-1:ByteBits];
    sl_byte_off_d = sl_off_bytes_d[ByteBits-1:0];
    sl_byte_zero_d = sl_byte_off_d == '0;
    sl_rshift_d = slide_up ? (ByteBits'(1'b0) - sl_byte_off_d) : sl_byte_off_d;
    sl_vstart_blo_d = ByteBits'(vstart_q << sew_q);
    sl_vlm1_blo_d = ByteBits'(vl_m1 << sew_q);
    sl_vlm1_bhi_d = sl_vlm1_blo_d | ((ByteBits'(1'b1) << sew_q) - ByteBits'(1'b1));
    sl_start_g_d = slide_up ? last_g_raw[2:0] : first_g_raw[2:0];
    sl_end_g = sl_up_q ? sl_first_g_q : sl_last_g_q;
    sl_next_g = sl_up_q ? (sl_g_q - 3'd1) : (sl_g_q + 3'd1);
    sl_pre_pair = slide_src_pair(vs2, sl_start_g_d, slide_up, sl_reg_off_d, sl_byte_zero_d);
    sl_next_pair = slide_src_pair(vs2, sl_next_g, sl_up_q, sl_reg_off_q, sl_byte_zero_q);

    sl_comb_in = {i_rdata[1], i_rdata[0]};
    sl_coarse = sl_rshift_q[ByteBits-1:3];
    sl_fine = sl_rshift_q[2:0];
    unique case (sl_fine)
      3'd0:    sl_s2_shifted = sl_s1_q[0+:VLEN];
      3'd1:    sl_s2_shifted = sl_s1_q[8+:VLEN];
      3'd2:    sl_s2_shifted = sl_s1_q[16+:VLEN];
      3'd3:    sl_s2_shifted = sl_s1_q[24+:VLEN];
      3'd4:    sl_s2_shifted = sl_s1_q[32+:VLEN];
      3'd5:    sl_s2_shifted = sl_s1_q[40+:VLEN];
      3'd6:    sl_s2_shifted = sl_s1_q[48+:VLEN];
      default: sl_s2_shifted = sl_s1_q[56+:VLEN];
    endcase

    // The mask group is registered for both operations. A slide supplies
    // its EX group. Scalar gather steps the same register at writeback.
    perm_masks = reg_masks(mask0_q, sl_ex_g_q, sew_q);

    sl_ex_gt_roff = sl_ex_g_q > sl_reg_off_q;
    sl_ex_eq_roff = sl_ex_g_q == sl_reg_off_q;
    sl_ex_gt_dlim = {1'b0, sl_ex_g_q} > sl_dlim_reg_q;
    sl_ex_eq_dlim = {1'b0, sl_ex_g_q} == sl_dlim_reg_q;

    for (int unsigned b = 0; b < Bytes; b++) begin
      logic [ByteBits-1:0] bv, elem_bytes;
      logic ge_vs, lt_vl, up_ok;
      bv = ByteBits'(b);
      elem_bytes = ByteBits'(1'b1) << sew_q;
      ge_vs = (sl_ex_g_q != sl_first_g_q) || (bv >= sl_vstart_blo_q);
      lt_vl = (sl_ex_g_q != sl_last_g_q) || (bv <= sl_vlm1_bhi_q);
      up_ok = !sl_up_q || sl_1_q ||
          (!sl_off_oob_q && (sl_ex_gt_roff || (sl_ex_eq_roff && (bv >= sl_byte_off_q))));
      perm_in_range[b] = ge_vs && lt_vl;
      ga_sc_wbe[b] = perm_in_range[b] && (insn_q[25] || perm_masks.e8[b] ||
          perm_masks.e16[b>>1] || perm_masks.e32[b>>2] || perm_masks.e64[b>>3]);
      sl_s1_wbe_d[b] = ga_sc_wbe[b] && up_ok;
      sl_s1_zero_d[b] = !sl_up_q &&
          (sl_off_oob_q || sl_ex_gt_dlim || (sl_ex_eq_dlim && (bv >= sl_dlim_byte_q)));
      sl_s1_ins_d[b] = sl_1_q && (sl_up_q ?
          ((sl_ex_g_q == 3'd0) && (bv < elem_bytes)) :
          ((sl_ex_g_q == sl_last_g_q) && (bv >= sl_vlm1_blo_q) && (bv <= sl_vlm1_bhi_q)));
    end

    perm_next_idx = perm_idx_q + MaskBits'(1);
    ga_ex_val = extract_elem64(i_rdata[1], ByteBits'(perm_ex_idx_q << ga_bw_q), ga_bw_q);
    ga_src_valid_d = ga_ex_val < 64'(vlmax_q);
    ga_src_byte_d = ByteBits'(ga_ex_val[ByteBits-1:0] << sew_q);
    ga_src_reg_d = vs2 + 5'((ga_ex_val[MaskBits-1:0] << sew_q) >> ByteBits);

    ga_wb_v = ga_single_q ? ga_g3_v_q : ga_g5_v_q;
    ga_wb_idx = ga_single_q ? ga_g3_idx_q : ga_g5_idx_q;
    ga_wb_act = insn_q[25] || mask0_q[ga_wb_idx];
    ga_wb_dbyte = (MaskBits + 3)'(ga_wb_idx) << sew_q;
    ga_wb_last = ga_single_q ? (!ga_iss_q && !ga_r1_v_q && !ga_ex_v_q) :
        (!ga_iss_q && !ga_r1_v_q && !ga_ex_v_q && !ga_g3_v_q && !ga_g4_v_q);

    cp_out_dbyte = (MaskBits + 3)'(out_idx_q[MaskBits-1:0]) << sew_q;
    ga_elem_be = perm_byte_en(ga_wb_dbyte[ByteBits-1:0], sew_q);

    // The scalar gather captures port zero. G3 uses the saved register,
    // and G5 uses the later read. The mode and index validity qualify
    // each local element select independently of lane selection.
    ga_src_elem = extract_elem64(i_rdata[0], ga_sc_byte_q, sew_q);
    ga_short_word = perm_broadcast(regs_q[0], ga_g3_byte_q, sew_q, 1'b0,
                                   !ga_sc_q && ga_single_q && ga_g3_valid_q);
    ga_long_word = perm_broadcast(i_rdata[0], ga_g5_byte_q, sew_q, 1'b0,
                                  !ga_sc_q && !ga_single_q && ga_g5_valid_q);
    ga_word = ({64{ga_sc_q}} & replicate64(a_q, sew_q)) | ga_short_word | ga_long_word;
    ga_rep_word = {Lanes{ga_word}};
    cp_rep_word = {
        Lanes{perm_broadcast(i_rdata[0], perm_ex_idx_q[ByteBits-1:0], sew_q, 1'b1, 1'b1)}};
    sl_rep_word = {Lanes{replicate64(scalar_q, sew_q)}};

    cp_sel = cp_sel_q;
    cp_next_be = cp_be_q | (cp_sel_q ? cp_elem_be_q : '0);
    cp_full = cp_m1_q && cp_elem_be_q[Bytes-1];
    cp_last = cp_last_q;

    perm_wb_fire = ((state == SLIDE_RUN) && sl_s1_v_q) ||
        ((state == GATHER_RUN) && !ga_done_q &&
         (ga_sc_q ? (ga_sc_phase_q == 2'd3) : ga_wb_v)) ||
        ((state == COMP_RUN) && cp_ex_v_q && (cp_full || cp_last));
    perm_waddr_d = (state == SLIDE_RUN) ? (vd + {2'b00, sl_s1_g_q}) :
        (state == COMP_RUN) ? (vd + 5'(cp_out_dbyte >> ByteBits)) :
        ga_sc_q ? (vd + {2'b00, sl_ex_g_q}) : (vd + 5'(ga_wb_dbyte >> ByteBits));
    perm_wbe_d = (state == SLIDE_RUN) ? sl_s1_wbe_q :
        (state == COMP_RUN) ? cp_next_be :
        ga_sc_q ? ga_sc_wbe : ga_elem_be;
    for (int b = 0; b < Bytes; b++) begin
      if (state == SLIDE_RUN) begin
        perm_wdata_d[8*b+:8] = sl_s1_ins_q[b] ? sl_rep_word[8*b+:8] :
            (sl_s1_zero_q[b] ? 8'd0 : sl_s2_shifted[8*b+:8]);
      end else if (state == COMP_RUN) begin
        perm_wdata_d[8*b+:8] = (cp_sel_lane_q[b>>3] && cp_elem_be_q[b]) ?
            cp_rep_word[8*b+:8] : cp_buf_q[8*b+:8];
      end else begin
        perm_wdata_d[8*b+:8] = ga_rep_word[8*b+:8];
      end
    end
  end

  // Local copies of the read and return tags keep the 512-bit operand
  // and writeback selects separate from the snapshot and bypass controls.
  logic [MulLanes-1:0] swap_ab, swap_ac, scalar_b, direct_wide, upper_src;
  logic red_upper;
  if (MulLanes == 8) begin : gen_full_mul
    (* keep = "true", dont_touch = "true" *) logic red_upper_q;
    (* keep = "true" *) always_ff @(posedge i_clk) red_upper_q <= r1_q.lane[0];
    assign red_upper = red_upper_q;

    // Only lanes 0..3 consume a second half in widening instructions.
    assign upper_src[7:4] = '0;
    for (genvar g = 0; g < 4; g++) begin : gen_pair
      (* keep = "true", dont_touch = "true" *) logic src0_q, src1_q, upper_q;
      (* keep = "true", dont_touch = "true" *) logic ab_q, ac_q, use_scalar_q, wide_q;
      (* keep = "true" *) always_ff @(posedge i_clk) begin
        src0_q  <= r1_q.lane[0];
        src1_q  <= r1_q.lane[0];
        upper_q <= r1_q.wide && r1_q.lane[0];
        ab_q    <= r1_q.swap_ab;
        ac_q    <= r1_q.swap_ac;
        use_scalar_q <= r1_q.scalar_b;
        wide_q  <= s2_tag.wide;
      end
      assign operands[0][128*g+:128] = (|ex_q.lane[LaneBits-1:1] || src0_q) ?
           regs_q[0][128*g+:128] : i_rdata[0][128*g+:128];
      assign operands[1][128*g+:128] = (|ex_q.lane[LaneBits-1:1] || src1_q) ?
           regs_q[1][128*g+:128] : i_rdata[1][128*g+:128];
      assign upper_src[g] = upper_q;
      assign scalar_b[2*g+:2] = {2{use_scalar_q}};
      assign swap_ab[2*g+:2] = {2{ab_q}};
      assign swap_ac[2*g+:2] = {2{ac_q}};
      assign direct_wide[2*g+:2] = {2{wide_q}};
    end
  end else begin : gen_partial_mul
    assign red_upper = ex_q.lane[0];
    assign upper_src = '0;
    assign operands[0] = (ex_q.lane == '0) ? i_rdata[0] : regs_q[0];
    assign operands[1] = (ex_q.lane == '0) ? i_rdata[1] : regs_q[1];
    assign scalar_b = {MulLanes{ex_q.scalar_b}};
    assign swap_ab = {MulLanes{ex_q.swap_ab}};
    assign swap_ac = {MulLanes{ex_q.swap_ac}};
    assign direct_wide = {MulLanes{wb.wide}};
  end

  assign operands[2] = i_rdata[2];

  // Sample narrow sources at each source register start and refresh old vd
  // directly from VRF port 2 on every multiply beat (raddr_q[2] holds the
  // active destination across both halves in the four-lane VLEN 512 build, so
  // distances >= 11 read committed VRF while distances 1..10 can forward).
  logic [Lanes-1:0][63:0] op0_lanes, op1_lanes, op2_lanes;
  always_comb begin
    op0_lanes = operands[0];
    op1_lanes = operands[1];
    op2_lanes = operands[2];
    for (int l = 0; l < MulLanes; l++) begin
      logic [LaneBits-1:0] sl;
      if (MulLanes == 8) begin
        sl = (LaneBits'(upper_src[l]) << WideLaneShift) | LaneBits'(l);
      end else if (ex_q.wide) begin
        sl = (ex_q.lane << WideLaneShift) | LaneBits'(l);
      end else if (MulBeatsPerReg == 1) begin
        sl = LaneBits'(l);
      end else begin
        sl = (ex_q.lane << MulLaneShift) | LaneBits'(l);
      end
      beat_a[l] = op0_lanes[sl];
      beat_b[l] = scalar_b[l] ? ex_q.scalar : op1_lanes[sl];
      beat_c[l] = op2_lanes[sl];
    end
  end
  if (WideDestBeatsPerReg == 1) begin : gen_wadd_full
    assign wide_addend = operands[2][WideWidth-1:0];
  end else begin : gen_wadd_half
    assign wide_addend = ex_q.lane[0] ? operands[2][VLEN-1-:WideWidth] : operands[2][WideWidth-1:0];
  end

  // Fixed-point, extension and carry instructions retain ownership until the last write.
  // The exclusive schedule keeps sew_q, rm_q and the opcode stable, including
  // while the seven-stage multiplier drains. Reuse its read and byte tags
  // for fractional products on two and four lanes. Eight lanes use the
  // product stream for vsmul and round inside each multiplier.
  localparam int unsigned FxWidth  = 64 * MulLanes;
  localparam int unsigned FxSource = 2 * FxWidth;
  localparam int unsigned FxBytes  = FxSource / 8;
  logic [MulStages+1:0] fx_pipe_q;
  logic [MulStages-1:0] fx_last_pipe_q;
  logic fx_read, fx_return, fx_last_q, fx_valid_q, fx_upper_q;
  logic [4:0] fx_vd_q;
  logic [MulActW-1:0] fx_be_q, fx_sat;
  logic [FxWidth-1:0] fx_result;
  write_tag_t fx_tag;
  wire fx_fractional = MulLanes != 8 && fractional;
  assign fx_read = state == FX_FEED;
  assign fx_return = fx_fractional ? fx_pipe_q[MulStages+1] : fx_pipe_q[4];
  assign fx_tag = fx_fractional ? wb : write_tag_t'(gm_tag_q[2]);

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      fx_pipe_q  <= '0;
      fx_valid_q <= 1'b0;
    end else begin
      // Only fractional products may reach the late return tap. Otherwise
      // a following vsmul could pick up a short instruction's last beat.
      fx_pipe_q <= {fx_pipe_q[MulStages:5], fx_pipe_q[4] && fx_fractional, fx_pipe_q[3:0], fx_read};
      fx_valid_q <= fx_return;
    end
    fx_last_q  <= fx_fractional ? fx_last_pipe_q[MulStages-1] : fx_last_pipe_q[2];
    fx_upper_q <= fx_tag.lane[0];
    fx_vd_q    <= fx_tag.vd;
    fx_be_q    <= fx_fractional ? be_q[MulStages-1] : be_q[2];
    fx_last_pipe_q <= {fx_last_pipe_q[MulStages-2:0], ex_q.last};
  end

  // Two adjacent vs2 registers supply a full destination beat for vnclip.
  // Four lanes at VLEN 512 take one source register per half of vd.
  logic [FxSource-1:0] fx_src, fx_src_q;
  if (MulBeatsPerReg == 1) begin : gen_fx_pair
    assign fx_src = {i_rdata[2], i_rdata[0]};
  end else begin : gen_fx_single
    assign fx_src = narrow ? i_rdata[0] : {FxWidth'(0), beat_a};
  end

  // Replicate the shift amount per source byte. A barrel step may cross a
  // byte boundary only inside the same element. Carry the last discarded bit
  // and the OR of all earlier discarded bits beside each element.
  logic [1:0] fx_aw_q;
  logic [6*FxBytes-1:0] fx_amt_q, fx_amt_mid_q;
  wire [FxSource-1:0] fx_shift[7];
  wire [FxBytes-1:0] fx_guard[7], fx_sticky[7];
  logic [FxWidth-1:0] fx_b;
  assign fx_b = beat_b;
  // The shifter uses the source width for every step of this instruction.
  always_ff @(posedge i_clk) begin
    if (accept) fx_aw_q <= i_sew + 2'(is_clip(i_insn));
  end
  always_ff @(posedge i_clk) begin
    fx_src_q <= fx_src;
    fx_amt_mid_q <= fx_amt_q;
  end
  for (genvar j = 0; j < FxBytes; j++) begin : gen_fx_amount
    localparam int unsigned B = j % MulActW;
    localparam int unsigned H = j / 2;
    always_ff @(posedge i_clk) begin
      case (sew_q)
        2'd0: fx_amt_q[6*j+:6] <= narrow ? fx_b[8*H+:6] : fx_b[8*B+:6];
        2'd1: fx_amt_q[6*j+:6] <= narrow ? fx_b[16*(H/2)+:6] : fx_b[16*(B/2)+:6];
        2'd2: fx_amt_q[6*j+:6] <= narrow ? fx_b[32*(H/4)+:6] : fx_b[32*(B/4)+:6];
        default: fx_amt_q[6*j+:6] <= fx_b[64*(B/8)+:6];
      endcase
    end
  end
  assign fx_shift[0]  = fx_src_q;
  assign fx_guard[0]  = '0;
  assign fx_sticky[0] = '0;
  for (genvar s = 0; s < 6; s++) begin : gen_fx_step
    localparam int unsigned Step  = 1 << s;
    localparam int unsigned Chunk = (Step < 8) ? 8 : Step;
    localparam int unsigned Count = Chunk / 8;
    logic [FxSource-1:0] shifted;
    logic [FxBytes-1:0] guard_bits, sticky_bits;
    for (genvar j = 0; j < FxBytes; j += Count) begin : gen_chunk
      localparam int unsigned Base = 8 * j;
      localparam int unsigned Next = (Base + Chunk) % FxSource;
      wire take = (s < 3) ? fx_amt_q[6*j+s] : (fx_amt_mid_q[6*j+s] && fx_aw_q > 2'(s - 3));
      wire boundary = ((j + Count) & ((1 << fx_aw_q) - 1)) == 0;
      wire [Chunk-1:0] part = fx_shift[s][Base+:Chunk];
      wire [Step-1:0] fill = boundary ? {Step{f6[0] && part[Chunk-1]}} : fx_shift[s][Next+:Step];
      assign shifted[Base+:Chunk] = take ? Chunk'({fill, part} >> Step) : part;
      assign guard_bits[j] = take ? part[Step-1] : fx_guard[s][j];
      assign sticky_bits[j] = fx_sticky[s][j] ||
          (take && (fx_guard[s][j] || (|(part & Chunk'((64'd1 << (Step-1)) - 1)))));
      if (Count > 1) begin : gen_keep
        assign guard_bits[j+1+:Count-1]  = fx_guard[s][j+1+:Count-1];
        assign sticky_bits[j+1+:Count-1] = fx_sticky[s][j+1+:Count-1];
      end
    end
    if (s == 2 || s == 5) begin : gen_reg
      logic [FxSource-1:0] data_q;
      logic [FxBytes-1:0] guard_q, sticky_q;
      always_ff @(posedge i_clk) begin
        data_q   <= shifted;
        guard_q  <= guard_bits;
        sticky_q <= sticky_bits;
      end
      assign fx_shift[s+1]  = data_q;
      assign fx_guard[s+1]  = guard_q;
      assign fx_sticky[s+1] = sticky_q;
    end else begin : gen_comb
      assign fx_shift[s+1]  = shifted;
      assign fx_guard[s+1]  = guard_bits;
      assign fx_sticky[s+1] = sticky_bits;
    end
  end

  // Each extension source register supplies 2, 4 or 8 destinations. The
  // low beat bits select a fraction of that register, including the second
  // destination half at VLEN 512. Delay the selection with the read.
  wire [1:0] ext_shift = 2'd0 - vs1[2:1];
  wire [2:0] ext_group = rd_beat_q[MulBeatShift+:3];
  wire ext_end = mul_src_reg_end && (ext_shift == 1 ? ext_group[0] :
      ext_shift == 2 ? &ext_group[1:0] : &ext_group);
  logic [MulBeatShift+2:0] ext_slot_q, ext_slot_ex_q;
  logic [FxWidth/2-1:0] ext_part_q;
  logic [  FxWidth-1:0] ext_value_q;
  always_ff @(posedge i_clk) begin
    ext_slot_q <= rd_beat_q[MulBeatShift+2:0];
    ext_slot_ex_q <= ext_slot_q;
    case (ext_shift)
      1: ext_part_q <= operands[0][int'(ext_slot_ex_q[MulBeatShift:0])*(FxWidth/2)+:FxWidth/2];
      2:
      ext_part_q <= (FxWidth / 2)'(
          operands[0][int'(ext_slot_ex_q[MulBeatShift+1:0])*(FxWidth/4)+:FxWidth/4]
      );
      default:
      ext_part_q <= (FxWidth / 2)'(operands[0][int'(ext_slot_ex_q)*(FxWidth/8)+:FxWidth/8]);
    endcase
  end

  // Signed and unsigned variants take the same route through the pipe.
  logic [FxWidth-1:0] ext_data[3][3];
  for (genvar w = 1; w <= 3; w++) begin : gen_ext_width
    localparam int W = 8 << w;
    for (genvar k = 1; k <= 3; k++) begin : gen_ext_factor
      if (k <= w) begin : gen_supported
        localparam int S = W >> k;
        for (genvar j = 0; j < FxWidth / W; j++) begin : gen_ext_elem
          wire [S-1:0] part = ext_part_q[S*j+:S];
          assign ext_data[w-1][k-1][j*W+:W] = {{(W - S) {vs1[0] && part[S-1]}}, part};
        end
      end else assign ext_data[w-1][k-1] = '0;
    end
  end
  always_ff @(posedge i_clk) begin
    ext_value_q <= ext_data[sew_q-1'b1][ext_shift-1'b1];
  end

  // A spacer bit propagates carry within each element. At a boundary,
  // two equal spacer inputs produce the chosen carry-in independently
  // of the previous result. Their sum bit retains the previous carry.
  // Inverting the borrow-in forms a + ~b + (1 - borrow).
  logic [MulActW-1:0] fx_cin, fx_cin_q;
  logic [FxWidth-1:0] fx_a_q, fx_b_q;
  logic [FxWidth-1:0] fx_sum_mid_q, fx_sum_q;
  logic [MulActW-1:0] fx_hi_mid_q, fx_hi_q;
  always_ff @(posedge i_clk) begin
    fx_a_q   <= beat_a;
    fx_b_q   <= beat_b;
    fx_cin_q <= fx_cin;
    fx_sum_q <= extend_op ? ext_value_q : fx_sum_mid_q;
    fx_hi_q  <= fx_hi_mid_q;
  end
  for (genvar l = 0; l < MulLanes; l++) begin : gen_fx_add
    logic [72:0] lhs, rhs, total;
    always_comb begin
      lhs = '0;
      rhs = '0;
      for (int j = 0; j < 8; j++) begin
        lhs[9*j+1+:8] = fx_a_q[64*l+8*j+:8];
        rhs[9*j+1+:8] = fx_b_q[64*l+8*j+:8] ^ {8{f6[1]}};
        lhs[9*j] = 1'b1;
        if ((j & ((1 << sew_q) - 1)) == 0) begin
          lhs[9*j] = f6[1] ^ fx_cin_q[(8*l+j)>>sew_q];
          rhs[9*j] = lhs[9*j];
        end
      end
      total = lhs + rhs;
    end
    for (genvar j = 0; j < 8; j++) begin : gen_sum
      localparam int unsigned B = 8 * l + j;
      always_ff @(posedge i_clk) begin
        fx_sum_mid_q[8*B+:8] <= total[9*j+1+:8];
        fx_hi_mid_q[B] <= total[9*j+9] ^ f6[1] ^
            (f6[0] && !carry_op && (fx_a_q[8*B+7] ^ fx_b_q[8*B+7]));
      end
    end
  end

  // Save old vd once. Each beat updates disjoint mask bits in this
  // snapshot. Only touched bytes write, after all reads, so vd may be
  // v0 or the low register of a source. A partial byte keeps the bits
  // before vstart and after vl. act_q already excludes both regions.
  localparam int MaskGroups = VLEN / MulActW;
  localparam int MaskGroupBits = $clog2(MaskGroups);
  logic [ VLEN-1:0] cm_data_q;
  logic [Bytes-1:0] cm_be_q;
  logic [MaskGroupBits-1:0] cm_group_q, cm_group_ex_q;
  logic [MulShiftBase-1:0] cm_low_q;
  logic [MulActW-1:0] cm_select_q;
  logic [MulActW-1:0] cm_top[4];
  for (genvar w = 0; w < 4; w++) begin : gen_cm_width
    for (genvar b = 0; b < MulActW; b++) begin : gen_cm_bit
      localparam int Top = (((b + 1) << w) - 1) % MulActW;
      assign cm_top[w][b] = fx_hi_mid_q[Top];
    end
  end
  always_ff @(posedge i_clk) begin
    cm_group_q    <= ex_q.base[MaskBits-1:MulShiftBase];
    cm_group_ex_q <= cm_group_q;
    cm_low_q      <= ex_q.base[MulShiftBase-1:0];
    cm_select_q   <= act_q << cm_low_q;
    if (fx_pipe_q[1] && carry_mask && ex_q.first) begin
      cm_data_q <= i_rdata[2];
      cm_be_q   <= '0;
    end else if (fx_pipe_q[3] && carry_mask) begin
      for (int g = 0; g < MaskGroups; g++) begin
        if (cm_group_ex_q == MaskGroupBits'(g)) begin
          for (int b = 0; b < MulActW; b++) begin
            if (cm_select_q[b]) cm_data_q[g*MulActW+b] <= cm_top[sew_q][b];
          end
          for (int j = 0; j < MulLanes; j++) begin
            if (|cm_select_q[8*j+:8]) cm_be_q[g*MulLanes+j] <= 1'b1;
          end
        end
      end
    end
  end

  function automatic logic fx_increment(input logic [1:0] mode, input logic odd,
                                        input logic guard_bit, input logic sticky);
    case (mode)
      2'd0: fx_increment = guard_bit;
      2'd1: fx_increment = guard_bit && (sticky || odd);
      2'd2: fx_increment = 1'b0;
      default: fx_increment = !odd && (guard_bit || sticky);
    endcase
  endfunction

  // Normalize each result into one packed beat before incrementing. The
  // low bits of each product feed rounding directly. Clips keep an extra
  // sign bit and a flag for high bits outside that signed window.
  logic [FxWidth-1:0] fx_prod_data[4], fx_clip_data[4];
  logic [MulActW-1:0] fx_prod_inc[4], fx_clip_inc[4];
  logic [MulActW-1:0] fx_prod_hi[4], fx_clip_hi[4], fx_clip_neg[4], fx_clip_far[4];
  logic [FxSource-1:0] fx_products;
  assign fx_products = mul_lane_wide;
  for (genvar w = 0; w < 4; w++) begin : gen_fx_width
    localparam int unsigned W = 8 << w;
    for (genvar j = 0; j < FxWidth / W; j++) begin : gen_fx_element
      localparam int unsigned P = j * W;
      localparam int unsigned B = P / 8;
      localparam int unsigned N = W / 8;
      wire [2*W-1:0] prod = fx_products[2*P+:2*W];
      wire [2*W-1:0] clip = (w < 3) ? fx_shift[6][2*P+:2*W] : '0;
      wire neg = f6[0] && clip[2*W-1];
      assign fx_prod_data[w][P+:W] = prod[W-1+:W];
      assign fx_prod_inc[w][B+:N] = N'(fx_increment(rm_q, prod[W-1], prod[W-2], |prod[W-3:0]));
      assign fx_prod_hi[w][B+:N] = {N{prod[2*W-1]}};
      assign fx_clip_data[w][P+:W] = clip[W-1:0];
      assign fx_clip_inc[w][B+:N] = (w == 3) ? '0 : N'(fx_increment(
          rm_q, clip[0], fx_guard[6][2*B], fx_sticky[6][2*B]
      ));
      assign fx_clip_hi[w][B+:N] = {N{clip[W]}};
      assign fx_clip_neg[w][B+:N] = {N{neg}};
      assign fx_clip_far[w][B+:N] = {N{clip[2*W-1:W] != {W{neg}}}};
    end
  end

  logic [FxWidth-1:0] fx_value_q, fx_avg;
  logic [MulActW-1:0] fx_inc_q, fx_negative_q, fx_extra_q, fx_far_q;
  logic [MulActW-1:0] fx_shift_inc, fx_avg_inc, fx_tops;
  for (genvar b = 0; b < MulActW; b++) begin : gen_fx_byte
    wire top_byte = ((b + 1) & ((1 << sew_q) - 1)) == 0;
    wire high_bit = top_byte ? fx_hi_q[b] : fx_sum_q[(8*b+8)%FxWidth];
    assign fx_tops[b] = top_byte;
    assign fx_avg[8*b+:8] = {high_bit, fx_sum_q[8*b+1+:7]};
    assign fx_avg_inc[b] = fx_increment(rm_q, fx_sum_q[8*b+1], fx_sum_q[8*b], 1'b0);
    assign fx_shift_inc[b] = fx_increment(rm_q, fx_shift[6][8*b], fx_guard[6][b], fx_sticky[6][b]);
  end

  always_ff @(posedge i_clk) begin
    fx_extra_q <= fx_hi_q;
    fx_negative_q <= fx_hi_q & {MulActW{f6[0] || f6[1]}};
    fx_far_q <= '0;
    if (fx_fractional) begin
      fx_value_q <= fx_prod_data[sew_q];
      fx_inc_q <= fx_prod_inc[sew_q];
      fx_extra_q <= fx_prod_hi[sew_q];
      fx_negative_q <= fx_prod_hi[sew_q];
    end else if (narrow) begin
      fx_value_q <= fx_clip_data[sew_q];
      fx_inc_q <= fx_clip_inc[sew_q];
      fx_extra_q <= fx_clip_hi[sew_q];
      fx_negative_q <= fx_clip_neg[sew_q];
      fx_far_q <= fx_clip_far[sew_q];
    end else if (mv && !extend_op) begin
      fx_value_q <= fx_avg;
      fx_inc_q   <= fx_avg_inc;
    end else if (f6[3]) begin
      fx_value_q <= fx_shift[6][FxWidth-1:0];
      fx_inc_q   <= fx_shift_inc;
    end else begin
      fx_value_q <= fx_sum_q;
      fx_inc_q   <= '0;
    end
  end

  // An increment reaches a byte only if all lower bits in the element
  // are ones. Find that carry and the top byte's overflow for each
  // width in parallel. Test overflow after the increment so a negative
  // clip can still round back to the minimum.
  logic [FxWidth-1:0] fx_rounded;
  logic [MulActW-1:0] fx_clamp;
  (* keep = "true" *) logic [3:0][MulActW-1:0] overflow_by_width;
  wire [MulActW-1:0] fx_overflow = overflow_by_width[sew_q];
  for (genvar w = 0; w < 4; w++) begin : gen_fx_overflow
    localparam int unsigned Size = 1 << w;
    for (genvar b = 0; b < MulActW; b += Size) begin : gen_element
      localparam int unsigned Top = b + Size - 1;
      wire carry = fx_inc_q[b] && (&fx_value_q[8*b+:8*Size-1]);
      wire sign_bit = fx_value_q[8*Top+7];
      wire extra = fx_extra_q[Top] ^ (carry && sign_bit);
      wire overflow = fx_far_q[Top] || (extra ^ (f6[0] && (sign_bit ^ carry)));
      assign overflow_by_width[w][b+:Size] = {Size{overflow}};
    end
  end
  for (genvar b = 0; b < MulActW; b++) begin : gen_fx_round
    logic [3:0] carry, negative;
    for (genvar w = 0; w < 4; w++) begin : gen_width
      localparam int unsigned First = (b >> w) << w;
      localparam int unsigned Top   = First + (1 << w) - 1;
      assign negative[w] = fx_negative_q[Top];
      if (First == b) begin : gen_low
        assign carry[w] = fx_inc_q[b];
      end else begin : gen_high
        assign carry[w] = fx_inc_q[First] && (&fx_value_q[8*First+:8*(b-First)]);
      end
    end
    wire [7:0] value = fx_value_q[8*b+:8];
    wire minimum = negative[sew_q];
    assign fx_rounded[8*b+:8] = value + 8'(carry[sew_q]);
    assign fx_clamp[b] = (fx_fractional || narrow || (iv && !f6[3] && !carry_op)) && fx_overflow[b];
    assign fx_result[8*b+:8] = fx_clamp[b] ?
        {(!minimum ^ (f6[0] && fx_tops[b])), {7{!minimum}}} : fx_rounded[8*b+:8];
  end
  assign fx_sat = fx_clamp;

  assign first_tag = gm_tag_q[0];
  assign s1_tag = gm_tag_q[MulStages-3];
  assign s2_tag = gm_tag_q[MulStages-2];
  // Form only the enables for this beat. Expand the element activity bits one
  // stage later and select the destination slice at writeback. Keep the byte
  // index unsigned so upper elements and widening beats stay in range.
  always_comb begin
    for (int unsigned b = 0; b < MulActW; b++) begin
      beat_be[b] = act_q[MulShiftBase'(b>>({1'b0, first_tag.sew}+3'(first_tag.wide)))];
    end
  end
  assign wb = gm_tag_q[MulStages-1];
  assign mul_ovalid = mul_lane_ovalid[0];
  assign mul_result = mul_lane_result[0];
  always_comb begin
    for (int l = 0; l < MulLanes; l++) mul_res_beat[64*l+:64] = mul_lane_result[l];
    for (int l = 0; l < WideMulLanes; l++) mul_wide_beat[128*l+:128] = mul_lane_wide[l];
  end
  // Resolve the widening addend on the edge into Stage 6. Distances
  // 2..10 come from the ring before it shifts. The current write is
  // distance 1 and wins only for the bytes it actually writes.
  always_comb begin
    int unsigned reg_b;
    reg_b = 0;
    wide_addend_next = wide_addend_q[MulStages-2];
    // Reset clears s2_wide_mac_en_q at the same edge that samples this data.
    if (s2_wide_mac_en_q) begin
      for (int unsigned b = 0; b < WideBytes; b++) begin
        reg_b = (WideDestBeatsPerReg == 1) ? b : (s2_tag.lane[0] ? (WideBytes + b) : b);
        for (int k = BypDepth - 2; k >= 0; k--) begin
          if (byp_match_q[k] && byp_be_q[k][reg_b])
            wide_addend_next[8*b+:8] = byp_data_q[k][8*reg_b+:8];
        end
        if (wb_match_q && gm_wbe_next[reg_b]) wide_addend_next[8*b+:8] = gm_wdata_next[8*reg_b+:8];
      end
    end
  end
  // For a non-widening consumer, check byp_data_q[8..0] (d = 10..2)
  // from oldest to youngest, then the direct Stage-6 result (d = 1).
  // Only plain widening products can forward directly from the wide path.
  // The swap_ac guard keeps vmadd/vnmsub from substituting vd for vs2.
  always_comb begin
    int unsigned reg_b;
    reg_b         = 0;
    mul_late_z_en = '0;
    mul_late_z    = '0;
    if (s2_late_z_en_q) begin
      for (int l = 0; l < MulLanes; l++) begin
        for (int i = 0; i < 8; i++) begin
          reg_b = ((MulBeatsPerReg == 1) ? 0 : (s2_tag.lane[0] ? MulActW : 0)) + 8 * l + i;
          for (int k = BypDepth - 2; k >= 0; k--) begin
            if (byp_match_q[k] && byp_be_q[k][reg_b]) begin
              mul_late_z_en[l][i]   = 1'b1;
              mul_late_z[l][8*i+:8] = byp_data_q[k][8*reg_b+:8];
            end
          end
          if (wb_late_z_match_q && gm_wbe_next[reg_b]) begin
            mul_late_z_en[l][i] = 1'b1;
            mul_late_z[l][8*i+:8] = direct_wide[l] ? mul_wide_beat[8*(8*l+i)+:8] :
                mul_lane_result[l][8*i+:8];
          end
        end
      end
    end
  end
  // Carry the fractional select past any older returns. The queue excludes
  // vsmul from handoff, so rm_q stays live through the last write. Masked,
  // prestart and tail products cannot set vxsat.
  logic gm_sat;
  if (MulLanes == 8) begin : gen_smul
    logic [MulStages+1:0] frac_q;
    always_ff @(posedge i_clk) frac_q <= {frac_q[MulStages:0], fractional};
    assign gm_sat = gm_valid_q[MulStages-1] && frac_q[MulStages+1] && |(mul_overflow & gm_wbe_next);
    for (genvar g = 0; g < 4; g++) begin : gen_result
      (* keep = "true", dont_touch = "true" *) logic wide_q, mac_q, frac_sel_q;
      (* keep = "true" *) always_ff @(posedge i_clk) begin
        wide_q <= s2_tag.wide;
        mac_q <= s2_tag.mac;
        frac_sel_q <= frac_q[MulStages];
      end
      assign wide_res[128*g+:128] = mac_q ? wide_acc[128*g+:128] : mul_wide_beat[128*g+:128];
      assign gm_beat_data[128*g+:128] = wide_q ? wide_res[128*g+:128] :
          frac_sel_q ? mul_scaled[2*g+:2] : mul_res_beat[128*g+:128];
    end
  end else begin : gen_packed_smul
    assign wide_res = wb.mac ? wide_acc : mul_wide_beat;
    assign gm_sat = 1'b0;
    assign gm_beat_data = wb.wide ? wide_res : mul_res_beat;
  end
  assign gm_wdata_next = {MulBeatsPerReg{gm_beat_data}};
  if (MulBeatsPerReg == 1) begin : gen_wbe_full
    assign gm_wbe_next = be_q[MulStages-1];
  end else begin : gen_wbe_half
    assign gm_wbe_next = wb.lane[0] ? {be_q[MulStages-1], {MulActW{1'b0}}} :
        {{MulActW{1'b0}}, be_q[MulStages-1]};
  end

  always_comb begin
    rd.first = rd_first_q;
    rd.last = rd_last;
    rd.wide = wide_mul || wide_reduce;
    rd.mac = wide_mac;
    rd.swap_ab = wide_mul && f6 == 6'h3f;
    rd.swap_ac = f6 == 6'h29 || f6 == 6'h2b;
    rd.scalar_b = use_scalar;
    rd.vm = insn_q[25] || carry_op;
    rd.sew = sew_q;
    rd.vd = fx_op ? vd + 5'(rd_beat_q >> MulBeatShift) : raddr_q[2];
    rd.lane = reduce_op ? ((RedBeatsPerReg == 1) ? '0 : LaneBits'(rd_beat_q[0])) :
        wide_mul ? ((WideBeatsPerSrcReg == 2) ? LaneBits'(rd_beat_q[0]) :
                    LaneBits'(rd_beat_q[1:0])) :
        ((MulBeatsPerReg == 1) ? '0 : LaneBits'(rd_beat_q[0]));
    rd.base = 16'(rd_beat_q) <<
        (reduce_op ? red_epl_shift : (wide_mul ? wmul_epl_shift : mul_epl_shift));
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
    mul_op = gm_read_q[1] ? ex_q.mul_op : vec_pkg::VM_MULH;
    for (int l = 0; l < MulLanes; l++) begin
      mul_lane_valid[l] = (gm_read_q[1] && ((l < WideMulLanes) || !ex_q.wide)) ||
          (fx_pipe_q[1] && fx_fractional);
      mul_lane_x[l] = swap_ab[l] ? beat_b[l] : swap_ac[l] ? beat_c[l] : beat_a[l];
      mul_lane_y[l] = swap_ab[l] ? beat_a[l] : beat_b[l];
      mul_lane_z[l] = swap_ac[l] ? beat_a[l] : beat_c[l];
    end
    for (int w = 0; w < 2 * WideMulLanes; w++) begin
      wide_acc[64*w+:64] =
          wide_add64(mul_wide_beat[64*w+:64], wide_addend_q[MulStages-1][64*w+:64], wb.sew);
    end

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
      logic [6:0] mul_beat_elems;
      cur_mask = ex_q.first ? i_rdata[3] : mask0_q;
      mul_beat_elems = (ex_q.wide ? 7'(WideActW) : 7'(MulActW)) >> ex_q.sew;
      if (RedBeatsPerReg == 1) begin
        red_word_in = i_rdata[0][RedWidth-1:0];
      end else begin
        red_word_in = red_upper ? regs_q[0][VLEN-1-:RedWidth] : i_rdata[0][RedWidth-1:0];
      end
      red_init_in = i_rdata[1][63:0];
      for (int k = 0; k < MulActW; k++) begin
        logic [15:0] e;
        e = ex_q.base + 16'(k);
        fx_cin[k] = carry_op && !insn_q[25] && cur_mask[MaskBits'(e)];
        mul_act_in[k] = (7'(k) < mul_beat_elems) && (e < ex_q.vl) && (e >= ex_q.start) &&
            (ex_q.vm || cur_mask[MaskBits'(e)]);
      end
      // Reduction beats start at multiples of their element count.
      // Only SEW8 can reach the upper half of these offsets. Each
      // lower range also fits the next wider element size. Use the
      // low bits common to every beat that can include the offset.
      for (int k = 0; k < RedActW; k++) begin
        logic [15:0] e;
        if (k >= RedActW / 2) begin
          e = {ex_q.base[15:RedShiftBase], RedShiftBase'(k)};
        end else if (k >= RedActW / 4) begin
          e = {ex_q.base[15:RedShiftBase-1], (RedShiftBase - 1)'(k)};
        end else if (k >= RedActW / 8) begin
          e = {ex_q.base[15:RedShiftBase-2], (RedShiftBase - 2)'(k)};
        end else begin
          e = {ex_q.base[15:RedShiftBase-3], (RedShiftBase - 3)'(k)};
        end
        red_act_in[k] = (k < (RedActW >> ex_q.sew)) && (e < ex_q.vl) && (e >= ex_q.start) &&
            (ex_q.vm || cur_mask[MaskBits'(e)]);
      end
    end
    red_op = ex_q.red_op;

  end
  vec_mul_lane #(
      .FRAC_ROUND(MulLanes == 8)
  ) u_mul (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(mul_lane_valid[0]),
      .i_op(mul_op),
      .i_sew(vec_pkg::sew_e'(gm_read_q[1] ? ex_q.sew : sew_q)),
      .i_x(mul_lane_x[0]),
      .i_y(mul_lane_y[0]),
      .i_z(mul_lane_z[0]),
      .i_late_z_en(mul_late_z_en[0]),
      .i_late_z(mul_late_z[0]),
      .i_vxrm(mul_rm),
      .o_scaled(mul_scaled[0]),
      .o_overflow(mul_overflow[0]),
      .o_valid(mul_lane_ovalid[0]),
      .o_result(mul_lane_result[0]),
      .o_wide(mul_lane_wide[0])
  );
  for (genvar l = 1; l < MulLanes; l++) begin : gen_mul
    vec_mul_lane #(
        .FRAC_ROUND(MulLanes == 8)
    ) u_mul (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_valid(mul_lane_valid[l]),
        .i_op(ex_q.mul_op),
        .i_sew(vec_pkg::sew_e'(ex_q.sew)),
        .i_x(mul_lane_x[l]),
        .i_y(mul_lane_y[l]),
        .i_z(mul_lane_z[l]),
        .i_late_z_en(mul_late_z_en[l]),
        .i_late_z(mul_late_z[l]),
        .i_vxrm(mul_rm),
        .o_scaled(mul_scaled[l]),
        .o_overflow(mul_overflow[l]),
        .o_valid(mul_lane_ovalid[l]),
        .o_result(mul_lane_result[l]),
        .o_wide(mul_lane_wide[l])
    );
  end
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
  assign div_valid  = div_lane_ovalid[0];
  assign div_result = div_lane_result[0];
  for (genvar k = 0; k < DivLanes; k++) begin : gen_div_valid
    assign div_lane_ivalid[k] = (state == DIV_RUN) && div_launch_valid_q &&
        (div_launch_lane_q == DivLaneBits'(k));
  end
  vec_div_lane u_div (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(div_lane_ivalid[0]),
      .i_signed(f6[0]),
      .i_rem(f6[1]),
      .i_a(div_launch_a_q),
      .i_b(div_launch_b_q),
      .o_valid(div_lane_ovalid[0]),
      .o_result(div_lane_result[0])
  );
  for (genvar k = 1; k < DivLanes; k++) begin : gen_div
    vec_div_lane u_div (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_valid(div_lane_ivalid[k]),
        .i_signed(f6[0]),
        .i_rem(f6[1]),
        .i_a(div_launch_a_q),
        .i_b(div_launch_b_q),
        .o_valid(div_lane_ovalid[k]),
        .o_result(div_lane_result[k])
    );
  end

  // Address to writeback is two VRF stages, the arithmetic pipeline
  // and a registered write. Only the newest final read controls idle.
  // Older results write in issue order, even during a later PRE.
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      gm_read_q <= '0;
      red_read_q <= '0;
      gm_valid_q <= '0;
      byp_valid_q <= '0;
      byp_match_q <= '0;
      wb_match_q <= 1'b0;
      wb_late_z_match_q <= 1'b0;
      s2_late_z_en_q <= 1'b0;
      s2_wide_mac_en_q <= 1'b0;
      red_last_sr_q <= '0;
      final_read_q <= '0;
      mul_rem_q <= '0;
      red_rem_q <= '0;
    end else begin
      gm_read_q <= {gm_read_q[0], rd_mul};
      red_read_q <= {red_read_q[0], rd_red};
      gm_valid_q <= {gm_valid_q[MulStages-2:0], gm_read_q[1]};
      byp_valid_q <= {byp_valid_q[BypDepth-2:0], gm_valid_q[MulStages-1]};
      byp_match_q[0] <= gm_valid_q[MulStages-1] && (wb.vd == s1_tag.vd);
      for (int k = 1; k < BypDepth - 1; k++) begin
        byp_match_q[k] <= byp_valid_q[k-1] && (byp_vd_q[k-1] == s1_tag.vd);
      end
      wb_match_q <= gm_valid_q[MulStages-2] && (s2_tag.vd == s1_tag.vd);
      wb_late_z_match_q <= gm_valid_q[MulStages-2] && !(s2_tag.wide && s2_tag.mac) &&
          (s2_tag.vd == s1_tag.vd);
      s2_late_z_en_q <= gm_valid_q[MulStages-3] && !s1_tag.wide && !s1_tag.swap_ac;
      s2_wide_mac_en_q <= gm_valid_q[MulStages-3] && s1_tag.wide && s1_tag.mac;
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
    gm_tag_q[0] <= {ex_q.wide, ex_q.mac, ex_q.swap_ac, ex_q.sew, ex_q.vd, ex_q.lane};
    wide_addend_q[0] <= wide_addend;
    act_q <= mul_act_in;
    be_q[1] <= beat_be;
    for (int i = 1; i < MulStages; i++) gm_tag_q[i] <= gm_tag_q[i-1];
    for (int i = 1; i < MulStages - 1; i++) wide_addend_q[i] <= wide_addend_q[i-1];
    wide_addend_q[MulStages-1] <= wide_addend_next;
    for (int i = 2; i < MulStages; i++) be_q[i] <= be_q[i-1];
    // Advance the dedicated multiplier bypass ring directly from Stage 6 so
    // non-multiply writebacks can never poison bypassed accumulator values.
    byp_vd_q[0]   <= wb.vd;
    byp_be_q[0]   <= gm_wbe_next;
    byp_data_q[0] <= gm_wdata_next;
    for (int i = 1; i < BypDepth; i++) begin
      byp_vd_q[i]   <= byp_vd_q[i-1];
      byp_be_q[i]   <= byp_be_q[i-1];
      byp_data_q[i] <= byp_data_q[i-1];
    end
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
  logic pmu_dot_q, pmu_red_q, pmu_mask_q, pmu_perm_q, pmu_div_q;
  // Only the low byte can contain element enables. Capture it beside
  // the reduction of the upper scan bits and combine on the event side.
  logic [7:0] pmu_byte_q;
  logic pmu_upper_q;
  assign pmu_mask_q = pmu_upper_q || (|pmu_byte_q);
  always_ff @(posedge i_clk) begin
    pmu_dot_q <= ex_q.mul_op[3];
    pmu_red_q <= !i_rst && red_read_q[1] && (|red_act_in);
    pmu_byte_q <= (!i_rst && (state == MS_FEED)) ? ms_act[7:0] : 8'd0;
    pmu_upper_q <= !i_rst && (state == MS_FEED) && (|ms_act[63:8]);
    pmu_perm_q <= !i_rst && (
        ((state == SLIDE_RUN) && sl_s1_v_q && (|sl_s1_wbe_q)) ||
        ((state == GATHER_RUN) && !ga_done_q &&
            (ga_sc_q ? ((ga_sc_phase_q == 2'd3) && (|ga_sc_wbe)) : (ga_wb_v && ga_wb_act))) ||
        ((state == COMP_RUN) && cp_ex_v_q && cp_sel));
    pmu_div_q <= !i_rst && (state == DIV_RUN) && div_wb_valid;
  end
  assign o_pmu_mul = gm_valid_q[0] && (|act_q);
  assign o_pmu_dot = gm_valid_q[0] && pmu_dot_q && (|act_q[2*MulLanes-1:0]);
  // These non-product operations share the integer event with the group
  // pipeline. One active reduction input, mask word, slide/gather/compress
  // beat, packed arithmetic beat, collected divide element or scalar insert.
  assign o_pmu_integer = (fx_pipe_q[2] && (|act_q)) || pmu_red_q || pmu_mask_q ||
      pmu_perm_q || pmu_div_q ||
      state == ML_WRITE || do_insert;
  assign o_pmu_iter = (state >= DIV_ADDR && state <= DIV_WRITE);

  // Decode the next idle cycle in parallel with the controller so the
  // register file muxes see a single flop. Returning to IDLE with a
  // pending write still owns the ports. Keep the controller's priority
  // for an accepted replacement, an empty body and a final write.
  logic idle_q, idle_after_step;
  wire pipe_write = gm_valid_q[MulStages-1] || red_last_sr_q[0] ||
      (fx_valid_q && (carry_mask ? fx_last_q : extend_op || (|fx_be_q)));
  always_comb begin
    case (state)
      PRE: begin
        if (grp_mul_op || reduce_op || fx_op || slide_op || gather_op || compress || divide_op)
          idle_after_step = !body && !pipe_write;
        else if (scalar_move) idle_after_step = !do_insert;
        else idle_after_step = (mask_logic || mask_unit_op) && !body && !pipe_write;
      end
      SLIDE_RUN: idle_after_step = sl_done_q && !(sl_s1_v_q ? (|sl_s1_wbe_q) : pipe_write);
      GATHER_RUN: idle_after_step = ga_done_q && !pipe_write;
      COMP_RUN: idle_after_step = cp_ex_v_q && cp_last && !(|cp_next_be);
      FX_WAIT: idle_after_step = fx_valid_q && fx_last_q && !pipe_write;
      GM_WAIT: idle_after_step = final_read_q[MulStages+1] && !pipe_write;
      GR_WAIT: idle_after_step = final_read_q[{1'b0, red_stages_q}+4'd1] && !pipe_write;
      MS_WAIT:
      idle_after_step = mask_valid && (ms_wb_beat_q == ms_last_beat_q) &&
          !mask_scan && !(|ms_wb_byte_be);
      DIV_SNAP: idle_after_step = div_group_empty && div_g_q == div_last_g_q && !pipe_write;
      DIV_WRITE: idle_after_step = div_g_q == div_last_g_q && !pipe_write;
      // ML_WRITE always reserves its write slot, even on the last beat.
      PRE_RD, SNAP, GM_LAUNCH, GR_FEED, FX_FEED, ML_WRITE, MS_FEED, DIV_ADDR, DIV_RD, DIV_RUN:
      idle_after_step = 1'b0;
      default: idle_after_step = !pipe_write;  // IDLE or controller recovery
    endcase
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) idle_q <= 1'b1;
    else idle_q <= !accept && idle_after_step;
  end
  assign o_idle = idle_q;
  assign o_we = we_q;
  assign o_waddr = waddr_q;
  assign o_wdata = wdata_q;
  assign o_wbe = wbe_q;

  // Control state machine (reset-bearing flops only).
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      state <= IDLE;
      we_q <= 1'b0;
      o_sat <= 1'b0;
      sl_iss_q <= 1'b0;
      sl_cap_v0_q <= 1'b0;
      sl_rd_v_q <= 2'b00;
      sl_s1_v_q <= 1'b0;
      sl_done_q <= 1'b0;
      ga_sc_q <= 1'b0;
      ga_single_q <= 1'b0;
      ga_iss_q <= 1'b0;
      ga_cap_q <= 1'b0;
      ga_r1_v_q <= 1'b0;
      ga_ex_v_q <= 1'b0;
      ga_g3_v_q <= 1'b0;
      ga_g4_v_q <= 1'b0;
      ga_g5_v_q <= 1'b0;
      ga_done_q <= 1'b0;
      ga_sc_phase_q <= 2'd0;
      cp_iss_q <= 1'b0;
      cp_cap_q <= 1'b0;
      cp_r1_v_q <= 1'b0;
      cp_ex_v_q <= 1'b0;
      div_lane_busy_q <= '0;
      div_lane_done_q <= '0;
      div_launch_valid_q <= 1'b0;
      div_cap_v0_q <= 1'b0;
      div_pending_mask_q <= '0;
    end else begin
      // Even an all-masked extension reserves the slot. The byte enables
      // suppress its write without changing busy or finishing.
      we_q  <= pipe_write;
      o_sat <= gm_sat || (fx_valid_q && (|(fx_sat & fx_be_q)));
      if (accept) state <= PRE;
      else
        case (state)
          IDLE: ;
          PRE: begin
            if (grp_mul_op) begin
              if (!body) state <= IDLE;
              else if (offset_start) state <= GM_LAUNCH;
              else if (!i_pair_grant)
                state <= (wide_mul ? wmul_single_beat : mul_single_beat) ? GM_WAIT : GM_LAUNCH;
            end else if (reduce_op) begin
              if (!body) state <= IDLE;
              else if (!red_stall) state <= red_single_beat ? GR_WAIT : GR_FEED;
            end else if (fx_op) begin
              state <= body ? FX_FEED : IDLE;
            end else if (slide_op) begin
              if (!body) state <= IDLE;
              else begin
                state <= SLIDE_RUN;
                sl_iss_q <= 1'b1;
                sl_cap_v0_q <= 1'b1;
                sl_rd_v_q <= 2'b00;
                sl_s1_v_q <= 1'b0;
                sl_done_q <= 1'b0;
              end
            end else if (gather_op) begin
              if (!body) state <= IDLE;
              else begin
                state <= GATHER_RUN;
                ga_sc_q <= gather_scalar;
                ga_single_q <= (lmul_q == 3'd0) || lmul_q[2];
                ga_iss_q <= !gather_scalar;
                ga_cap_q <= !gather_scalar;
                ga_r1_v_q <= 1'b0;
                ga_ex_v_q <= 1'b0;
                ga_g3_v_q <= 1'b0;
                ga_g4_v_q <= 1'b0;
                ga_g5_v_q <= 1'b0;
                ga_done_q <= 1'b0;
                ga_sc_phase_q <= 2'd0;
              end
            end else if (compress) begin
              if (!body) state <= IDLE;
              else begin
                state <= COMP_RUN;
                cp_iss_q <= 1'b1;
                cp_cap_q <= 1'b1;
                cp_r1_v_q <= 1'b0;
                cp_ex_v_q <= 1'b0;
              end
            end else if (divide_op) begin
              if (!body) state <= IDLE;
              else begin
                div_cap_v0_q <= 1'b1;
                state <= offset_start ? DIV_ADDR : DIV_RD;
              end
            end else if (scalar_move) begin
              we_q  <= do_insert;
              state <= IDLE;
            end else if ((mask_logic || mask_unit_op) && !body) begin
              state <= IDLE;
            end else begin
              state <= PRE_RD;
            end
          end
          SLIDE_RUN: begin
            if (sl_iss_q && (sl_g_q == sl_end_g)) sl_iss_q <= 1'b0;
            if (sl_rd_v_q[0] && sl_cap_v0_q) sl_cap_v0_q <= 1'b0;
            sl_rd_v_q <= {sl_rd_v_q[0], sl_iss_q};
            sl_s1_v_q <= sl_rd_v_q[1];
            if (sl_s1_v_q) begin
              we_q <= |sl_s1_wbe_q;
              if (!sl_iss_q && (sl_rd_v_q == 2'b00)) sl_done_q <= 1'b1;
            end
            if (sl_done_q) begin
              sl_done_q <= 1'b0;
              state <= IDLE;
            end
          end
          GATHER_RUN: begin
            if (ga_done_q) begin
              ga_done_q <= 1'b0;
              ga_sc_q <= 1'b0;
              ga_single_q <= 1'b0;
              ga_sc_phase_q <= 2'd0;
              state <= IDLE;
            end else if (ga_sc_q) begin
              if (ga_sc_phase_q != 2'd3) begin
                ga_sc_phase_q <= ga_sc_phase_q + 2'd1;
              end else begin
                we_q <= |ga_sc_wbe;
                if (sl_ex_g_q == sl_last_g_q) ga_done_q <= 1'b1;
              end
            end else begin
              if (ga_iss_q && (perm_idx_q == vl_m1[MaskBits-1:0])) ga_iss_q <= 1'b0;
              if (ga_r1_v_q && ga_cap_q) ga_cap_q <= 1'b0;
              ga_r1_v_q <= ga_iss_q;
              ga_ex_v_q <= ga_r1_v_q;
              ga_g3_v_q <= ga_ex_v_q;
              ga_g4_v_q <= !ga_single_q && ga_g3_v_q;
              ga_g5_v_q <= !ga_single_q && ga_g4_v_q;
              if (ga_wb_v) begin
                we_q <= ga_wb_act;
                if (ga_wb_last) ga_done_q <= 1'b1;
              end
            end
          end
          COMP_RUN: begin
            if (cp_iss_q && (perm_idx_q == vl_m1[MaskBits-1:0])) cp_iss_q <= 1'b0;
            if (cp_r1_v_q && cp_cap_q) cp_cap_q <= 1'b0;
            cp_r1_v_q <= cp_iss_q;
            cp_ex_v_q <= cp_r1_v_q;
            if (cp_ex_v_q) begin
              if (cp_full || cp_last) we_q <= |cp_next_be;
              if (cp_last) begin
                cp_ex_v_q <= 1'b0;
                state <= IDLE;
              end
            end
          end
          FX_FEED: if (at_beat_limit) state <= FX_WAIT;
          FX_WAIT: if (fx_valid_q && fx_last_q) state <= IDLE;
          GM_LAUNCH: if (!i_pair_grant && at_beat_limit) state <= GM_WAIT;
          GM_WAIT: if (final_read_q[MulStages+1]) state <= IDLE;
          GR_FEED: if (at_beat_limit) state <= GR_WAIT;
          GR_WAIT: if (final_read_q[{1'b0, red_stages_q}+4'd1]) state <= IDLE;
          PRE_RD: state <= SNAP;
          SNAP: state <= mask_logic ? ML_WRITE : MS_FEED;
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
          DIV_ADDR: state <= DIV_RD;
          DIV_RD: state <= DIV_SNAP;
          DIV_SNAP: begin
            div_cap_v0_q <= 1'b0;
            if (!div_group_empty) begin
              div_pending_mask_q <= div_snap_pending;
              state <= DIV_RUN;
            end else if (div_g_q == div_last_g_q) begin
              state <= IDLE;
            end else begin
              state <= DIV_ADDR;
            end
          end
          DIV_RUN: begin
            for (int k = 0; k < DivLanes; k++) begin
              if (div_launch_valid_q && (div_launch_lane_q == DivLaneBits'(k)))
                div_lane_busy_q[k] <= 1'b1;
              else if (div_lane_ovalid[k]) div_lane_busy_q[k] <= 1'b0;

              if (div_lane_ovalid[k]) div_lane_done_q[k] <= 1'b1;
              else if (div_wb_valid && (div_wb_lane == DivLaneBits'(k))) div_lane_done_q[k] <= 1'b0;
            end
            div_launch_valid_q <= div_issue_fire;
            if (div_issue_fire) div_pending_mask_q <= div_pending_mask_q & ~div_pick;
            if (div_run_done) begin
              we_q  <= 1'b1;
              state <= DIV_WRITE;
            end
          end
          DIV_WRITE: state <= (div_g_q == div_last_g_q) ? IDLE : DIV_ADDR;
          default: state <= IDLE;
        endcase
    end
  end

  // Reset-free datapath registers (no i_rst fanout on wide datapath flops).
  always_ff @(posedge i_clk) begin
    if (gm_read_q[1] || red_read_q[1] || fx_pipe_q[1]) begin
      if (ex_q.first) mask0_q <= i_rdata[3];
      if (ex_q.lane == '0) regs_q <= i_rdata[2:0];
    end
    if (gm_valid_q[MulStages-1]) begin
      waddr_q <= wb.vd;
      wbe_q   <= gm_wbe_next;
      wdata_q <= gm_wdata_next;
    end else if (red_last_sr_q[0]) begin
      waddr_q <= red_vd_q[0];
      wbe_q   <= Bytes'(red_be_q[0]);
      wdata_q <= VLEN'(red_result);
    end else if (fx_valid_q && carry_mask) begin
      waddr_q <= vd;
      wdata_q <= cm_data_q;
      wbe_q   <= cm_be_q;
    end else if (fx_valid_q) begin
      waddr_q <= fx_vd_q;
      wdata_q <= {MulBeatsPerReg{fx_result}};
      wbe_q   <= Bytes'(fx_be_q) << ((MulBeatsPerReg == 2 && fx_upper_q) ? MulActW : 0);
    end else if (perm_wb_fire) begin
      waddr_q <= perm_waddr_d;
      wbe_q   <= perm_wbe_d;
      wdata_q <= perm_wdata_d;
    end else if (state == PRE && scalar_move) begin
      // An insert writes only enabled low bytes. Keep the unused high bits.
      waddr_q       <= vd;
      wdata_q[63:0] <= scalar_q;
      wbe_q         <= (Bytes'(1) << (4'd1 << sew_q)) - Bytes'(1);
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
      out_idx_q <= 0;
      vlmax_q <= i_lmul[2] ? ((MaskBits+1)'(Bytes) >> (4'(i_sew) + (4'd8 - {1'b0,i_lmul}))) :
            (((MaskBits+1)'(Bytes) << i_lmul[1:0]) >> i_sew);
      raddr_q[0] <= i_insn[24:20];
      raddr_q[1] <= i_insn[19:15];
      raddr_q[2] <= i_insn[11:7];
      raddr_q[3] <= 5'd0;
    end else if (fx_read) begin
      rd_first_q <= 1'b0;
      rd_beat_q  <= rd_beat_q + 7'd1;
      if (narrow) begin
        raddr_q[0] <= raddr_q[0] + 5'(2 / MulBeatsPerReg);
        raddr_q[2] <= raddr_q[2] + 5'd2;
      end else if (extend_op ? ext_end : mul_src_reg_end) raddr_q[0] <= raddr_q[0] + 5'd1;
      if (mul_src_reg_end) raddr_q[1] <= raddr_q[1] + 5'd1;
    end else if (rd_mul || rd_red) begin
      rd_first_q <= 1'b0;
      rd_beat_q  <= rd_beat_q + 7'd1;
      if (rd_mul && mul_src_reg_end) begin
        raddr_q[0] <= raddr_q[0] + 5'd1;
        raddr_q[1] <= raddr_q[1] + 5'd1;
      end else if (rd_red && red_reg_end) begin
        raddr_q[0] <= raddr_q[0] + 5'd1;
      end
      if (rd_mul && mul_dst_reg_end) raddr_q[2] <= raddr_q[2] + 5'd1;
    end

    // The issue pulse can only arrive in IDLE or a stream state. None
    // of those states updates the element datapath below. Keep the
    // issue and FP idle checks off the wide operand and result enables.
    case (state)
      PRE: begin
        rd_last_q       <= last_beat;
        red_stages_q    <= red_stages_cur;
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
        if (fx_op) begin
          rd_beat_q <= 7'(first_g_raw) << MulBeatShift;
          raddr_q[0] <= vs2 + (extend_op ? ({2'b0, first_g_raw[2:0]} >> ext_shift) :
              (5'(first_g_raw) << narrow));
          raddr_q[1] <= vs1 + 5'(first_g_raw);
          raddr_q[2] <= carry_mask ? vd : vs2 + (5'(first_g_raw) << 1) + 5'd1;
        end
        if (grp_mul_op && offset_start) begin
          rd_beat_q  <= mul_start_beat;
          raddr_q[0] <= vs2 + 5'(first_g_raw);
          raddr_q[1] <= vs1 + 5'(first_g_raw);
          raddr_q[2] <= vd + (5'(first_g_raw) << wide_mul);
        end
        if (slide_op && body) begin
          sl_up_q <= slide_up;
          sl_1_q <= slide1;
          sl_off_oob_q <= sl_off_oob_d;
          sl_byte_zero_q <= sl_byte_zero_d;
          sl_first_g_q <= first_g_raw[2:0];
          sl_last_g_q <= last_g_raw[2:0];
          sl_g_q <= sl_start_g_d;
          sl_reg_off_q <= sl_reg_off_d;
          sl_byte_off_q <= sl_byte_off_d;
          sl_dlim_reg_q <= sl_down_lim_d[MaskBits:ByteBits];
          sl_dlim_byte_q <= sl_down_lim_d[ByteBits-1:0];
          sl_rshift_q <= sl_rshift_d;
          sl_vstart_blo_q <= sl_vstart_blo_d;
          sl_vlm1_blo_q <= sl_vlm1_blo_d;
          sl_vlm1_bhi_q <= sl_vlm1_bhi_d;
          raddr_q[0] <= sl_pre_pair[4:0];
          raddr_q[1] <= sl_pre_pair[9:5];
        end else if (gather_op && body) begin
          ga_bw_q <= gather_ei16 ? 2'd1 : sew_q;
          ga_sc_valid_q <= scalar_q < 64'(vlmax_q);
          ga_sc_byte_q <= ByteBits'(scalar_q[ByteBits-1:0] << sew_q);
          perm_idx_q <= vstart_q[MaskBits-1:0];
          sl_first_g_q <= first_g_raw[2:0];
          sl_last_g_q <= last_g_raw[2:0];
          sl_ex_g_q <= first_g_raw[2:0];
          sl_vstart_blo_q <= sl_vstart_blo_d;
          sl_vlm1_bhi_q <= sl_vlm1_bhi_d;
          if (gather_scalar) begin
            raddr_q[0] <= vs2 + 5'((scalar_q[MaskBits-1:0] << sew_q) >> ByteBits);
          end else begin
            raddr_q[1] <= vs1 + 5'((vstart_q << (gather_ei16 ? 2'd1 : sew_q)) >> ByteBits);
          end
        end else if (compress && body) begin
          perm_idx_q <= vstart_q[MaskBits-1:0];
          cp_be_q <= '0;
          out_idx_q <= 16'd0;
          raddr_q[0] <= vs2 + 5'((vstart_q << sew_q) >> ByteBits);
        end else if (divide_op && body) begin
          div_first_g_q <= first_g_raw[2:0];
          div_last_g_q <= last_g_raw[2:0];
          div_g_q <= first_g_raw[2:0];
          div_vstart_elo_q <= div_vstart_elo_d;
          div_vlm1_elo_q <= div_vlm1_elo_d;
          if (offset_start) begin
            raddr_q[0] <= vs2 + 5'(first_g_raw);
            raddr_q[1] <= vs1 + 5'(first_g_raw);
          end
        end
      end
      SLIDE_RUN: begin
        if (sl_iss_q) begin
          sl_r1_g_q <= sl_g_q;
          if (sl_g_q != sl_end_g) begin
            sl_g_q <= sl_next_g;
            raddr_q[0] <= sl_next_pair[4:0];
            raddr_q[1] <= sl_next_pair[9:5];
          end
        end
        if (sl_rd_v_q[0]) begin
          sl_ex_g_q <= sl_r1_g_q;
          if (sl_cap_v0_q) mask0_q <= i_rdata[3];
        end
        if (sl_rd_v_q[1]) begin
          sl_s1_q <= sl_s1_next;
          sl_s1_g_q <= sl_ex_g_q;
          sl_s1_wbe_q <= sl_s1_wbe_d;
          sl_s1_zero_q <= sl_s1_zero_d;
          sl_s1_ins_q <= sl_s1_ins_d;
        end
      end
      GATHER_RUN: begin
        if (!ga_done_q) begin
          if (ga_sc_q) begin
            if (ga_sc_phase_q == 2'd1) begin
              mask0_q <= i_rdata[3];
            end else if (ga_sc_phase_q == 2'd2) begin
              a_q <= ga_sc_valid_q ? ga_src_elem : 64'd0;
            end else if (ga_sc_phase_q == 2'd3) begin
              if (sl_ex_g_q != sl_last_g_q) sl_ex_g_q <= sl_ex_g_q + 3'd1;
            end
          end else begin
            if (ga_iss_q) begin
              perm_r1_idx_q <= perm_idx_q;
              if (perm_idx_q != vl_m1[MaskBits-1:0]) begin
                perm_idx_q <= perm_next_idx;
                raddr_q[1] <= vs1 + 5'(((16'(perm_next_idx)) << ga_bw_q) >> ByteBits);
              end
            end
            if (ga_r1_v_q) begin
              perm_ex_idx_q <= perm_r1_idx_q;
              if (ga_cap_q) begin
                mask0_q   <= i_rdata[3];
                regs_q[0] <= i_rdata[0];
              end
            end
            if (ga_ex_v_q) begin
              ga_g3_idx_q   <= perm_ex_idx_q;
              ga_g3_byte_q  <= ga_src_byte_d;
              ga_g3_valid_q <= ga_src_valid_d;
              if (!ga_single_q) raddr_q[0] <= ga_src_reg_d;
            end
            if (!ga_single_q && ga_g3_v_q) begin
              ga_g4_idx_q   <= ga_g3_idx_q;
              ga_g4_byte_q  <= ga_g3_byte_q;
              ga_g4_valid_q <= ga_g3_valid_q;
            end
            if (!ga_single_q && ga_g4_v_q) begin
              ga_g5_idx_q   <= ga_g4_idx_q;
              ga_g5_byte_q  <= ga_g4_byte_q;
              ga_g5_valid_q <= ga_g4_valid_q;
            end
          end
        end
      end
      COMP_RUN: begin
        if (cp_iss_q) begin
          perm_r1_idx_q <= perm_idx_q;
          cp_r1_last_q  <= (perm_idx_q == vl_m1[MaskBits-1:0]);
          if (perm_idx_q != vl_m1[MaskBits-1:0]) begin
            perm_idx_q <= perm_next_idx;
            raddr_q[0] <= vs2 + 5'(((16'(perm_next_idx)) << sew_q) >> ByteBits);
          end
        end
        if (cp_r1_v_q) begin
          perm_ex_idx_q <= perm_r1_idx_q;
          if (cp_cap_q) begin
            mask1_q <= i_rdata[1];
            mask0_q <= i_rdata[3];
          end
        end
        if (cp_ex_v_q) begin
          if (cp_full || cp_last) begin
            cp_be_q <= '0;
          end else begin
            for (int b = 0; b < Bytes; b++) begin
              if (cp_sel_lane_q[b>>3] && cp_elem_be_q[b]) cp_buf_q[8*b+:8] <= cp_rep_word[8*b+:8];
            end
            cp_be_q <= cp_next_be;
          end
          if (cp_m1_q) out_idx_q <= out_idx_q + 16'd1;
        end
      end
      SNAP: begin
        mask2_q <= i_rdata[0];
        mask1_q <= i_rdata[1];
        mask0_q <= i_rdata[3];
        if (mask_logic || mask_scan) regs_q[2] <= i_rdata[2];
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
      DIV_SNAP: begin
        if (div_cap_v0_q) mask0_q <= i_rdata[3];
        regs_q[0] <= i_rdata[0];
        regs_q[1] <= i_rdata[1];
        waddr_q   <= vd + {2'b00, div_g_q};
        wbe_q     <= '0;
      end
      DIV_RUN: begin
        if (div_issue_fire) begin
          div_launch_lane_q <= div_avail_lane;
          div_launch_elem_q <= div_pend_elem;
          div_launch_a_q    <= div_ext_a;
          div_launch_b_q    <= div_ext_b;
        end
        for (int k = 0; k < DivLanes; k++) begin
          if (div_launch_valid_q && (div_launch_lane_q == DivLaneBits'(k)))
            div_lane_elem_q[k] <= div_launch_elem_q;
          if (div_lane_ovalid[k]) div_lane_hold_q[k] <= div_lane_result[k];
        end
        if (div_wb_valid) begin
          for (int b = 0; b < Bytes; b++) begin
            if (div_wb_elem_be[b]) wdata_q[8*b+:8] <= div_wb_rep[8*b+:8];
          end
          wbe_q <= wbe_q | div_wb_elem_be;
        end
      end
      default: ;
    endcase
    if (state == DIV_WRITE || state == DIV_SNAP) raddr_q[1:0] <= div_addr;
    if (div_advance) div_g_q <= div_g_next;
    div_slice_q <= div_g_q >> sew_q;
    div_own_q   <= div_own;
  end

`ifndef SYNTHESIS
`ifndef FORMAL
  logic ie_reset_seen_q = 1'b0;
  logic mask_event_ref_q;
  logic perm_active_q;
  wire  perm_active = state == SLIDE_RUN || state == GATHER_RUN || state == COMP_RUN;
  logic rd_slot_q, rd_slot_d1_q, rd_slot_d2_q;
  logic [MulStages-2:0] gm_uses_old_vd_q;
  logic ex_uses_old_vd;
  assign ex_uses_old_vd = (!ex_q.swap_ac &&
      (ex_q.mul_op == vec_pkg::VM_MACC || ex_q.mul_op == vec_pkg::VM_NMSAC)) ||
      (ex_q.mul_op == vec_pkg::VM_DOT_UU || ex_q.mul_op == vec_pkg::VM_DOT_SU ||
       ex_q.mul_op == vec_pkg::VM_DOT_SS || ex_q.mul_op == vec_pkg::VM_DOT_US);
  always_ff @(posedge i_clk) begin
    rd_slot_q        <= !i_rst && o_rd_slot_next;
    rd_slot_d1_q     <= !i_rst && rd_slot_q;
    rd_slot_d2_q     <= !i_rst && rd_slot_d1_q;
    gm_uses_old_vd_q <= i_rst ? '0 : {gm_uses_old_vd_q[MulStages-3:0], ex_uses_old_vd};
    perm_active_q    <= !i_rst && perm_active;
    mask_event_ref_q <= !i_rst && (state == MS_FEED) && (|ms_act);
  end
  // Check the byte carries against a full increment at the element width.
  for (genvar w = 0; w < 4; w++) begin : gen_check_round
    localparam int unsigned Size = 1 << w;
    localparam int unsigned Bits = 8 * Size;
    for (genvar b = 0; b < MulActW; b += Size) begin : gen_element
      localparam int unsigned Top = b + Size - 1;
      wire [Bits:0] expected = {1'b0, fx_value_q[8*b+:Bits]} + (Bits + 1)'(fx_inc_q[b]);
      wire extra = fx_extra_q[Top] ^ expected[Bits];
      wire overflow = fx_far_q[Top] || (extra ^ (f6[0] && expected[Bits-1]));
      always @(posedge i_clk) begin
        if (ie_reset_seen_q && !i_rst && fx_valid_q && sew_q == 2'(w) && (|fx_be_q[b+:Size])) begin
          assert (fx_rounded[8*b+:Bits] == expected[Bits-1:0])
          else $error("vec_int_exec: incorrect fixed-point rounding carry");
          assert (fx_overflow[b+:Size] == {Size{overflow}})
          else $error("vec_int_exec: incorrect fixed-point overflow");
        end
      end
    end
  end
  always @(posedge i_clk) begin
    if (i_rst) ie_reset_seen_q <= 1'b1;
    if (ie_reset_seen_q && !i_rst) begin
      p_idle_decode : assert (idle_q == (state == IDLE && !we_q));
      p_mask_feed_event : assert (pmu_mask_q == mask_event_ref_q);
      // Every sample that a product stream at element 0 consumes was announced.
      if (ex_q.start == 0 && gm_read_q[1]) begin
        p_slot_covers_consume :
        assert (rd_slot_d2_q)
        else $error("vec_int_exec: consumed register file data without a read slot");
      end
      p_insert_eligible :
      assert (do_insert_q == (state == PRE && scalar_move && vstart_q == 0 && vl_q != 0));
      if (state == PRE && scalar_move) begin
        p_insert_write_slot :
        assert (!(gm_valid_q[MulStages-1] || red_last_sr_q[0] || fx_valid_q))
        else $error("vec_int_exec: scalar insert write collision");
      end
      if (state == SNAP)
        assert (mask_logic || mask_unit_op)
        else $error("vec_int_exec: unexpected mask snapshot");
      if (state == DIV_ADDR && $past(state == DIV_SNAP || state == DIV_WRITE)) begin
        assert (div_g_q == $past(div_g_q) + 3'd1)
        else $error("vec_int_exec: incorrect divide group");
        assert (raddr_q[0] == vs2 + 5'(div_g_q) && raddr_q[1] == vs1 + 5'(div_g_q))
        else $error("vec_int_exec: wrong divide group advance");
      end
      if (state == FX_FEED || state == FX_WAIT)
        assert (fx_aw_q == sew_q + 2'(narrow))
        else $error("vec_int_exec: wrong fixed-point source width");
      assert (state == IDLE || !(fx_op && grp_mul_op))
      else $error("vec_int_exec: overlapping fixed and product owners");
      assert (!fx_valid_q || (state == FX_WAIT || state == FX_FEED))
      else $error("vec_int_exec: fixed-point return outside instruction");
      assert (!fx_valid_q || !(gm_valid_q[MulStages-1] || red_last_sr_q[0]))
      else $error("vec_int_exec: fixed-point write collision");
      assert (!(fx_return && fractional) || (&mul_lane_ovalid))
      else $error("vec_int_exec: missing fractional product");
      assert (!o_sat || (we_q && (|wbe_q)))
      else $error("vec_int_exec: saturation without active write");
      if (state == SLIDE_RUN)
        assert (slide_op)
        else $error("vec_int_exec: non-slide op in SLIDE_RUN");
      if (state == GATHER_RUN)
        assert (gather_op)
        else $error("vec_int_exec: non-gather op in GATHER_RUN");
      if (state == COMP_RUN)
        assert (compress)
        else $error("vec_int_exec: non-compress op in COMP_RUN");
      if (state >= DIV_ADDR && state <= DIV_WRITE)
        assert (divide_op)
        else $error("vec_int_exec: non-divide op in DIV_* state");
      if (state == DIV_SNAP)
        assert (div_slice_q == (div_g_q >> sew_q) && div_own_q == div_own)
        else $error("vec_int_exec: divide group moved after its decode");
      if (state == DIV_RUN)
        assert ((div_pending_mask_q >> (Bytes >> sew_q)) == '0)
        else $error("vec_int_exec: pending divide element exceeds register");
      if (state != DIV_RUN)
        assert (!div_launch_valid_q && (div_lane_busy_q == '0) && (div_lane_done_q == '0))
        else $error("vec_int_exec: divider pool active outside DIV_RUN");
      for (int k = 0; k < DivLanes; k++) begin
        assert (!div_lane_ovalid[k] ||
                ((state == DIV_RUN) && div_lane_busy_q[k] && !div_lane_done_q[k]))
        else $error("vec_int_exec: unexpected divider lane %0d completion", k);
        assert (!(div_launch_valid_q && (div_launch_lane_q == DivLaneBits'(k)) &&
                  (div_lane_busy_q[k] || div_lane_done_q[k] || div_lane_ovalid[k])))
        else $error("vec_int_exec: divider lane %0d double-issue or hold-buffer overwrite", k);
        assert (!(div_lane_busy_q[k] && div_lane_done_q[k]))
        else $error("vec_int_exec: divider lane %0d simultaneously busy and done", k);
      end
      if (state == DIV_WRITE)
        assert (we_q && (wbe_q != '0))
        else $error("vec_int_exec: DIV_WRITE without active write enables");
      assert (!((state >= DIV_ADDR && state <= DIV_WRITE) &&
                (gm_valid_q[MulStages-1] || red_last_sr_q[0])))
      else $error("vec_int_exec: divide write collided with product/reduction write");
      if (state == MS_FEED || state == MS_WAIT)
        assert (mask_unit_op)
        else $error("vec_int_exec: non-mask op in MS_FEED/MS_WAIT");
      assert (!mask_valid || state == MS_FEED || state == MS_WAIT)
      else $error("vec_int_exec: unexpected u_mask.o_valid outside MS_FEED/MS_WAIT");
      assert (!((state == MS_FEED || state == MS_WAIT ||
                 state == SLIDE_RUN || state == GATHER_RUN || state == COMP_RUN) &&
                (gm_valid_q[MulStages-1] || red_last_sr_q[0])))
      else $error("vec_int_exec: mask/perm write collided with product/reduction write");
      if (state == COMP_RUN && cp_ex_v_q) begin
        assert (cp_m1_q === mask1_q[perm_ex_idx_q])
        else $error("vec_int_exec: compress selection out of step");
        assert (cp_elem_be_q == perm_byte_en(cp_out_dbyte[ByteBits-1:0], sew_q))
        else $error("vec_int_exec: compress byte enables out of step");
      end
      if (state == GATHER_RUN) begin
        if (ga_sc_q || !ga_single_q || !ga_g3_valid_q)
          assert (ga_short_word == '0)
          else $error("vec_int_exec: disabled short gather contributed data");
        if (ga_sc_q || ga_single_q || !ga_g5_valid_q)
          assert (ga_long_word == '0)
          else $error("vec_int_exec: disabled long gather contributed data");
      end
      // A final permute write can be visible after the state returns to IDLE.
      p_perm_write_mask :
      assert (!((perm_active || perm_active_q) && we_q && (wbe_q == '0)))
      else $error("vec_int_exec: permute/compress write with zero byte enables");
      if (red_read_q[1])
        assert ((ex_q.base & ((16'(RedActW) >> ex_q.sew) - 16'd1)) == 0)
        else $error("vec_int_exec: unaligned reduction beat");
      assert (!(red_read_q[1] && ex_q.last && (ex_red_stages < 3'(RedStages)) &&
                red_last_sr_q[ex_red_stages]))
      else $error("vec_int_exec: reduction final countdown collision");
      assert (!red_last_sr_q[0] || red_valid)
      else $error("vec_int_exec: reduction final strobe misaligned with u_red.o_valid");
      assert (!gm_valid_q[MulStages-1] || mul_ovalid)
      else $error("vec_int_exec: product tag misaligned with u_mul.o_valid");
      for (int l = 1; l < MulLanes; l++) begin
        assert (!(gm_valid_q[MulStages-1] && ((l < WideMulLanes) || !wb.wide)) ||
                mul_lane_ovalid[l])
        else $error("vec_int_exec: product tag misaligned with lane %0d o_valid", l);
      end
      assert (!(gm_valid_q[MulStages-1] && wb.wide && wb.mac &&
                gm_valid_q[MulStages-2] && !s2_tag.wide && !s2_tag.swap_ac &&
                gm_uses_old_vd_q[MulStages-2] && (wb.vd == s2_tag.vd)))
      else $error("vec_int_exec: d=1 widening MAC feeding non-widening late-z MAC");
      assert (!(gm_valid_q[MulStages-1] && red_last_sr_q[0]))
      else $error("vec_int_exec: stream write collision");
      if (state == GM_LAUNCH || state == GR_FEED)
        assert (stream_last_q == (rd_beat_q == rd_last_q))
        else $error("vec_int_exec: wrong final stream beat");
      assert (!accept || o_idle || o_finishing || o_stream_ready)
      else $error("vec_int_exec: instruction replaced before last read");
    end
  end
`endif
`endif
endmodule
