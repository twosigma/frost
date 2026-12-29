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

// KIND 0 checks conversion and addition. Kinds 1 and 2 follow one
// operation in an ordered stream on the current lane. KIND 3 checks
// two copies of the current executor or a single copy for the changed
// schedules. KIND 4 checks engine routing around shared child interfaces.
// Kinds 5 and 6 check the standalone integer and crypto executors.
// Kinds 3 and 4 exclude estimates, divide and square root. The separate
// vec_fp_lane_caller proof checks launch legality for these too.
module vec_fp_lane_dead_ff_equiv_formal #(
    parameter int KIND = 0,
    parameter int VLEN = 128,
    parameter bit REG_DATA = 0,
    parameter bit COVER_MODE = 0,
    parameter bit CALLER_LOCKSTEP = 0,
    parameter bit ENGINE_LOCKSTEP = 0,
    parameter bit CHANGED_MODE = 0
) (
    input logic [5:0][68:0] cv_value,
    input logic [68:0] misc_value,
    div_value,
    estimate_value,
    f2i_value,
    i2f_value,
    half_value,
    fd_value,
    input logic [191:0] eng_mul_val,
    eng_mul_other,
    input logic [63:0] eng_div_other,
    eng_cl_val,
    eng_cl_other,
    input logic [255:0] eng_gh_val,
    eng_gh_other,
    eng_cl2_val,
    eng_cl2_other,
    eng_aes_val,
    eng_aes_other,
    eng_sha_val,
    eng_sha_other,
    input logic [575:0] scaled_other,
    input logic [831:0] eng_lane_val,
    eng_lane_other,
    input logic eng_fp_done,
    eng_fp_ready,
    eng_fp_flags_valid,
    eng_fp_we,
    input logic [31:0] eng_fp_wr_mask,
    eng_fp_rw_mask,
    input logic [4:0] eng_fp_flags,
    eng_fp_flags_other,
    eng_fp_waddr,
    eng_fp_waddr_other,
    input logic [3:0][4:0] eng_fp_raddr,
    eng_fp_raddr_other,
    input logic [VLEN-1:0] eng_fp_wdata,
    eng_fp_wdata_other,
    input logic [VLEN/8-1:0] eng_fp_wbe,
    eng_fp_wbe_other,
    input logic eng_int_done,
    eng_int_stream_ready,
    eng_int_final_read,
    eng_int_finishing,
    eng_int_sat,
    eng_int_we,
    input logic [4:0] eng_int_waddr,
    eng_int_waddr_other,
    input logic [3:0][4:0] eng_int_raddr,
    eng_int_raddr_other,
    input logic [VLEN-1:0] eng_int_wdata,
    eng_int_wdata_other,
    input logic [VLEN/8-1:0] eng_int_wbe,
    eng_int_wbe_other,
    input logic eng_cr_start,
    eng_cr_done,
    eng_cr_stream_ready,
    eng_cr_final_read,
    eng_cr_we,
    input logic [4:0] eng_cr_waddr,
    eng_cr_waddr_other,
    input logic [3:0][4:0] eng_cr_raddr,
    eng_cr_raddr_other,
    input logic [VLEN-1:0] eng_cr_wdata,
    eng_cr_wdata_other,
    input logic [VLEN/8-1:0] eng_cr_wbe,
    eng_cr_wbe_other,
    input logic [3:0][VLEN-1:0] eng_vrf_val,
    eng_vrf_other,
    input logic [VLEN-1:0] eng_vrf_xr_g,
    eng_vrf_xr_d,
    input logic [2:0][63:0] eng_ml_val,
    eng_ml_other,
    eng_beat_val,
    eng_beat_other,
    input logic [127:0] eng_wadd_val,
    eng_wadd_other,
    input logic [VLEN-1:0] eng_e0_mask_val,
    eng_e0_mask_other,
    eng_mres_g,
    eng_mres_d,
    input logic [2:0][127:0] eng_cr_grp_val,
    eng_cr_grp_other,
    input logic i_clk,
    raw_i_rst,
    raw_i_valid,
    follow,
    i_prepare,
    raw_i_signed,
    raw_i_neg_prod,
    raw_i_neg_add,
    input logic [2:0] raw_i_kind,
    raw_i_rm,
    lmul,
    input logic [3:0] raw_i_op,
    input logic [1:0] raw_i_aw,
    raw_i_bw,
    raw_i_dw,
    input logic [63:0] raw_i_a,
    raw_i_b,
    raw_i_c,
    input logic [15:0] vl,
    start,
    input logic [31:0] word,
    rw,
    wr,
    next_rw,
    next_wr,
    input logic next_a,
    next_b,
    input logic [3:0][VLEN-1:0] data
);
  // Only lane covers use the witness programs. One fills the old
  // widening slots before reset and exercises signaling NaNs and bypass.
  // Another visits every ordered pair of fixed latencies A >= B, with
  // launches A-B+1 clocks apart. A third sustains BF16 conversion and
  // single-precision arithmetic. All proof inputs remain symbolic.
  logic [7:0] cycle = 0;
  logic pairs;
  logic [7:0] pick;
  if (COVER_MODE) begin : g_driver
    always @(posedge i_clk) begin
      cycle <= cycle + 1'b1;
      if (cycle == 0) begin
        pairs <= raw_i_signed;
        pick  <= raw_i_a[7:0];
      end
    end
  end
  wire examples = COVER_MODE && cycle != 0 && pairs;
  wire wide_sample = cycle < 25;
  wire from_single = cycle == 22;
  wire direct_b = KIND == 1 && (cycle == 23 || cycle == 24);
  logic example_valid;
  logic [2:0] example_kind;
  logic [1:0] example_aw, example_dw;
  always_comb begin
    example_valid = 1;
    example_kind = 0;
    example_aw = 1;
    example_dw = 1;
    case (cycle)
      6, 20, 35: ;  // direct H, 9
      12: begin
        example_kind = 5;
        example_dw   = 2;
      end
      13, 31, 49, 65, 83: example_kind = 1;
      14, 32, 40, 50, 57: example_dw = 2;  // widening FMA, 11
      15: begin
        example_aw   = 2;
        example_kind = 5;
      end
      17, 18, 66, 70, 76: example_kind = 4;
      21: begin
        example_aw = 2;
        example_dw = 2;
      end
      23, 24, 44, 69: example_kind = 3;
      27, 28, 39, 56, 75: example_kind = 6;
      84: begin
        example_kind = 7;
        example_dw   = 2;
      end
      94, 102: begin
        // Relaunch on the seven-cycle shortcut's unit response.
        example_valid = cycle == 94 || raw_i_valid;
        example_kind = 2;
        example_dw = raw_i_dw == 0 ? 1 : raw_i_dw;
        example_aw = example_dw;
      end
      default: example_valid = 0;
    endcase
    if (KIND == 2 && pick == 1) begin
      example_valid = cycle <= 10;
      example_kind = cycle[0] ? 0 : 7;
      example_aw = 2;
      example_dw = 2;
    end
  end
  wire i_rst = COVER_MODE ? cycle == 0 || (!examples && cycle == 19) : raw_i_rst;
  wire i_valid = !COVER_MODE ? raw_i_valid : examples ? example_valid :
      wide_sample || cycle == 34 || cycle == 36 || cycle == 44;
  wire i_signed = COVER_MODE ? 1'b0 : raw_i_signed;
  wire i_neg_prod = COVER_MODE ? 1'b0 : raw_i_neg_prod;
  wire i_neg_add = COVER_MODE ? 1'b0 : raw_i_neg_add;
  wire [2:0] i_kind = !COVER_MODE ? raw_i_kind : examples ? example_kind : cycle == 44 ? 5 : 0;
  wire [2:0] i_rm = COVER_MODE ? 0 : raw_i_rm;
  wire [3:0] i_op = !COVER_MODE ? raw_i_op : examples && example_kind == 2 ?
      {3'd0, raw_i_op[0]} : cycle == 36 ? 0 : 2;
  wire [1:0] i_dw = !COVER_MODE ? raw_i_dw : examples ? example_dw :
      cycle == 36 ? 1 : from_single ? 3 : 2;
  wire [1:0] i_aw = !COVER_MODE ? raw_i_aw : examples ? example_aw :
      ((wide_sample && !from_single) || cycle == 36 || cycle == 44) ? 1 : 2;
  wire [1:0] i_bw = !COVER_MODE ? raw_i_bw : !examples && direct_b ? i_dw : i_aw;
  // Move the signaling NaN between adjacent results to expose leakage
  // in both directions. The conversion is selected in the second trace.
  wire reverse_nv = pick == 12;
  wire [63:0] i_a = !COVER_MODE ? raw_i_a : examples ?
      (cycle == (reverse_nv ? 6 : 12) ? 64'h7c01 : 64'h3c00) :
      from_single ? 64'h7f800001 : cycle == 20 ? 64'h7c01 : 64'h3c00;
  wire [63:0] i_b = !COVER_MODE ? raw_i_b : examples ? 64'h4000 :
      cycle == 20 || cycle == 21 ? 64'h7c01 : cycle == 24 ? 64'h3f807c01 :
      direct_b || from_single ? 64'h3f800000 : 64'h3c00;
  wire [63:0] i_c = COVER_MODE ? 0 : raw_i_c;
  localparam int Bytes = VLEN / 8;
  logic seen = 0;
  always @(posedge i_clk) begin
    if (!seen) assume (i_rst);
    seen <= 1;
  end
  if (KIND == 0) begin : g_lemma
    // The general lane also checks the exact sum of two single
    // precision ones. Exercise the actual seven-stage unit in an
    // arbitrary stream, including resets, rounding modes and bubbles.
    logic [6:0] add_due;
    logic add_valid;
    logic [63:0] sum;
    logic [4:0] sum_flags;
    wire matching = i_valid && i_dw != 3 && i_op[1:0] == 2 && !i_neg_prod &&
        !i_neg_add && i_a == 32'h3f800000 && i_b == 32'h3f800000 && i_c == 32'h3f800000;
    vec_fd_fma check_add (
        .i_clk,
        .i_rst,
        .i_valid,
        .i_double(i_dw == 3),
        .i_op(i_op[1:0]),
        .i_neg_prod,
        .i_neg_add,
        .i_rm,
        .i_a,
        .i_b,
        .i_c,
        .o_valid(add_valid),
        .o_double(),
        .o_result(sum),
        .o_flags(sum_flags)
    );
    always @(posedge i_clk) begin
      add_due <= i_rst ? 0 : {add_due[5:0], matching};
      if (seen && add_due[6]) assert (add_valid && sum == 32'h40000000 && !sum_flags);
    end
    for (genvar f = 1; f <= 2; f++) begin : g_widen
      localparam int W  = 8 << f;
      localparam int E  = f == 1 ? 5 : 8;
      localparam int DE = f == 1 ? 8 : 11;
      localparam int F  = W - E - 1;
      wire snan = (&i_a[W-2-:E]) && !i_a[F-1] && (|i_a[F-2:0]);
      logic [8:0] due, invalid, exact_one;
      logic [2*W-1:0] converted;
      logic v;
      logic [4:0] fl;
      vec_f2f #(
          .SEXP (E),
          .SFRAC(F),
          .DEXP (DE),
          .DFRAC(2 * W - DE - 1)
      ) gold (
          .i_clk,
          .i_rst,
          .i_valid,
          .i_rm,
          .i_a(i_a[W-1:0]),
          .o_valid(v),
          .o_result(converted),
          .o_flags(fl)
      );
      always @(posedge i_clk) begin
        due <= i_rst ? 0 : {due[7:0], i_valid};
        invalid <= {invalid[7:0], snan};
        exact_one <= {exact_one[7:0], i_a[15:0] == 16'h3c00 && i_rm == 0};
        if (seen) begin
          assert (v == due[8]);
          if (v) assert (fl == {invalid[8], 4'b0});
          // Discharge the only numeric widening value used by the
          // lane proof, on arbitrary streams including reset and bubbles.
          if (f == 1 && v && exact_one[8]) assert (converted == 32'h3f800000 && !fl);
          cover (v && fl[4]);
          cover (v && !fl[4]);
        end
      end
    end
  end else if (KIND <= 2) begin : g_lane
    logic gr, dr, gn, dn, gv, dv;
    logic [63:0] gy, dy;
    logic [4:0] gf, df, gl, dl;
    // Width legality is shared with the executor boundary check.
    `include "vec_fp_lane_protocol.svh"
    logic [10:0] due;
    logic [ 3:0] latest;
    logic [ 1:0] wide_pipe;
    logic div_busy, div_out, blocked, killed;
    logic [1:0] div_width;
    wire wide = i_kind == 0 && (i_aw != i_dw || i_bw != i_dw);
    wire iterative = i_kind == 2;
    wire [3:0] latency = lane_cycles(i_kind, i_aw, i_bw, i_dw);
    wire fire = i_valid && !i_rst;
    wire fixed_fire = fire && !iterative;

    // An arbitrary launch can be the first one chosen. No selection state
    // feeds the real stream. Only that request reaches the frozen lane.
    // The BF16 converter has its own unit contract and no frozen counterpart.
    logic [6:0] age;
    logic [2:0] kind;
    logic [1:0] aw, bw, dw;
    wire active = age != 0;
    wire take = fire && !active && (COVER_MODE ? cycle == pick : follow);
    wire start_gold = take && i_kind != 7;
    wire w_fma = kind == 0;
    wire w_wide = w_fma && (aw != dw || bw != dw);
    wire w_half = w_fma && !w_wide && dw == 1;
    wire w_convert = kind == 5 && aw < dw;
    wire [3:0] current = lane_cycles(kind, aw, bw, dw);
    wire [6:0] last = kind == 2 ? (dw == 1 ? 24 : dw == 2 ? 37 : 66) :
        kind == 6 ? (dw == 1 ? 16 : dw == 2 ? 29 : 58) :
        w_half ? 17 : w_wide ? 18 : w_convert ? 11 : 7'(current);
    wire [6:0] left = last - age;
    wire [6:0] to_dut = 7'(current) - age;
    wire at_entry = age == 1;
    logic divide_done, divide_end;
    // A divide's date comes from the unit, including a possible early exit.
    // The lane must return it through exactly one output register.
    wire leaf_end = active && (kind == 2 ? !divide_done && dut.div_v : to_dut == 1);
    wire returned = active && (kind == 2 ? divide_done : age >= current);
    wire sample_now = active && (kind == 2 ? divide_end : age == current);
    // A reset cancels an outstanding transaction. Once the DUT return is
    // visible, even a reset on this edge cannot erase comparison evidence.
    wire ref_reset = !seen || (i_rst && !returned);
    logic [68:0] saved;
    wire [68:0] dut_matched = sample_now ? {df, dy} : saved;
    always @(posedge i_clk) begin
      if (ref_reset || (active && age == last)) age <= 0;
      else if (take || active) age <= age + 1'b1;
      if (take) begin
        kind <= i_kind;
        aw   <= i_aw;
        bw   <= i_bw;
        dw   <= i_dw;
      end
      if (sample_now) saved <= {df, dy};
      divide_done <= !ref_reset && active && kind == 2 && age != last && (divide_done || dut.div_v);
      divide_end <= !ref_reset && kind == 2 && leaf_end;
    end
    localparam int FmaPinW = 3 * 64 + 2 + 4 + 2 + 3;
    logic [FmaPinW-1:0] wide_pins;
    gold_vec_fp_lane gold (
        .i_clk,
        .i_rst(ref_reset),
        .i_valid(start_gold),
        .i_kind,
        .i_op,
        .i_aw,
        .i_bw,
        .i_dw,
        .i_rm,
        .i_signed,
        .i_neg_prod,
        .i_neg_add,
        .i_a,
        .i_b,
        .i_c,
        .o_ready(gr),
        .o_ready_next(gn),
        .o_latency(gl),
        .o_valid(gv),
        .o_result(gy),
        .o_flags(gf)
    );
    vec_fp_lane #(
        .EXECUTOR_ONLY(KIND == 2)
    ) dut (
        .i_clk,
        .i_rst,
        .i_valid,
        .i_kind,
        .i_op,
        .i_aw,
        .i_bw,
        .i_dw,
        .i_rm,
        .i_signed,
        .i_neg_prod,
        .i_neg_add,
        .i_a,
        .i_b,
        .i_c,
        .o_pmu_normalize(),
        .o_ready(dr),
        .o_ready_next(dn),
        .o_latency(dl),
        .o_valid(dv),
        .o_result(dy),
        .o_flags(df)
    );
    logic [10:0] add_b;
    wire add_one = wide && i_op == 2 && !i_neg_prod && !i_neg_add &&
        i_aw == 1 && i_bw == 2 && i_dw == 2 && i_a == 16'h3c00 && i_b == 32'h3f800000;
    logic ref_add;
    wire [8:0] slots = dut.select_valid_q;
    wire [9:0] entering = dut.accept && dut.accept_depth != 0 ? 10'd1 << dut.accept_depth : 0;
    wire [15:0] ref_slots = gold.select_valid_q;
    // vec_fp_exec gates stream_launch on predicted ready and the countdown.
    // A divide can reuse the input on the unit return if both units are
    // free. Its lane output follows one clock later.
    always @(posedge i_clk) begin
      if (fire) begin
        assume (lane_shape(KIND == 2, i_kind, i_aw, i_bw, i_dw));
        assume (!div_busy || dut.div_v);
        if (iterative)
          assume (due[10:2] == 0);
          else assume (latency > latest);
        assert (dr);
      end
      if (i_rst) begin
        due <= 0;
        latest <= 0;
        div_busy <= 0;
        div_out <= 0;
        wide_pipe <= 0;
        add_b <= 0;
        blocked <= 0;
        killed <= seen && (|due || div_busy);
      end else begin
        due <= (due >> 1) | (fixed_fire ? 11'd1 << (latency - 1) : 0);
        if (fixed_fire) latest <= latency - 1;
        else if (latest != 0) latest <= latest - 1;
        div_busy <= (fire && iterative) || (div_busy && !dut.div_v);
        div_out  <= dut.div_v;
        if (fire && iterative) div_width <= i_dw;
        wide_pipe <= {wide_pipe[0], fire && wide};
        add_b <= {add_b[9:0], fire && add_one};
        if (!dr && i_kind == 0 && !wide) blocked <= 1;
      end
      if (take) ref_add <= add_one;
      if (seen) begin
        assert (dl == latency);
        assert (gl == (iterative || i_kind == 6 ? 0 : i_kind == 7 ? 2 :
            wide ? 18 : i_kind == 0 && i_dw == 1 ? 17 : i_kind == 5 ? 11 : 5'(latency)));
        assert (dv == (due[0] || div_out));
        assert (!(due[0] && div_out));
        assert (latest <= 10 && (due >> (latest + 1)) == 0);
        assert (due == 0 ? latest == 0 : due[latest]);
        assert (due[10:1] == ({1'b0, slots} | entering));
        assert (!(slots & entering[8:0]));
        if (dut.accept && dut.accept_depth > 0 && dut.accept_depth < 9)
          assert (!slots[dut.accept_depth[3:0]]);
        if (gold.accept && gold.accept_depth > 0 && gold.accept_depth < 16)
          assert (!ref_slots[gold.accept_depth[3:0]]);
        if (start_gold) assert (gr);
        if ($past(
                seen && !i_rst
            ) && {i_kind, i_aw, i_bw, i_dw} == $past(
                {i_kind, i_aw, i_bw, i_dw}
            )) begin
          assert (gr == $past(gn));
          assert (dr == $past(dn));
        end
        assert (dr == (iterative ? i_dw != 0 && !dut.accept &&
            (!div_busy || dut.div_v || div_width != i_dw) :
            i_kind == 6 ? i_dw != 0 : !(i_kind == 0 && !wide && wide_pipe[1])));
        assert (wide_pipe[0] == (dut.accept && dut.widening));
        assert (wide_pipe[1] == dut.wide_valid_q[0]);
        assert (!(dut.wide_valid_q[1] && dut.accept && dut.entry_kind_q == 0 && !dut.widening));
        assert (gold.accept == (at_entry && kind != 7));
        assert (gv == (active && age == last && kind != 7));
        if (sample_now) assert (dv);
        if (gv) begin
          assert (returned);
          assert ({gy, gf} == {dut_matched[63:0], dut_matched[68:64]});
        end
        if (add_b[10]) assert (dv && dy == 32'h40000000 && df == 0);
        if (gv && ref_add) assert (gy == 32'h40000000 && gf == 0);
        if (gold.wide_valid_q[8]) begin
          assert ({gold.fma_a, gold.fma_b, gold.fma_c, gold.fma_dw, gold.fma_op,
                   gold.fma_neg_prod, gold.fma_neg_add, gold.fma_rm} == wide_pins);
        end
      end
    end

    always @(posedge i_clk)
      if (age == 3)
        wide_pins <= {
          dut.fma_a,
          dut.fma_b,
          dut.fma_c,
          dut.fma_dw,
          dut.fma_op,
          dut.fma_neg_prod,
          dut.fma_neg_add,
          dut.fma_rm
        };

    if (!COVER_MODE) begin : g_contracts
      `include "vec_fp_lane_lockstep.svh"
    end
    // Observe actual returns for every fixed pair. A and B clocks of
    // service can finish one edge apart in issue order iff A >= B.
    function automatic logic [3:0] service(input int n);
      case (n)
        0: return 4;
        1: return 6;
        2: return 8;
        3: return 9;
        4: return 10;
        default: return 11;
      endcase
    endfunction
    logic [10:0][3:0] dates;
    logic [3:0] prev_latency;
    logic snan_a, snan_b;
    logic reset_after;
    function automatic logic snan(input logic [1:0] w, input logic [63:0] x);
      return w == 1 ? (&x[14:10] && !x[9] && |x[8:0]) : (&x[30:23] && !x[22] && |x[21:0]);
    endfunction
    always @(posedge i_clk) begin
      dates <= {4'd0, dates[10:1]};
      if (fixed_fire) dates[latency-1] <= latency;
      prev_latency <= !i_rst && due[0] && dv ? dates[0] : 0;
      if (take) begin
        snan_a <= i_aw != i_dw && snan(i_aw, i_a);
        snan_b <= i_bw != i_dw && snan(i_bw, i_b);
        reset_after <= 0;
      end else if (i_rst && returned) reset_after <= 1;
      if (seen) begin
        c_half_fma : cover (cycle == 53 && gv && w_half && {gf, gy} == dut_matched);
        c_wide_f2f : cover (cycle == 55 && gv && w_convert && {gf, gy} == dut_matched);
        cover (cycle == 38 && gv && w_wide && dw == 2 && gf[4] && snan_a && snan_b);
        cover (cycle == 39 && gv && w_wide && dw == 2 && gf[4] && !snan_a && snan_b);
        cover (cycle == 40 && gv && w_wide && dw == 3 && gf[4] && snan_a && !snan_b);
        cover (blocked && fire && i_kind == 0 && !wide);
        cover (gv && killed);
        for (int k = 0; k < 18; k++) cover (active && kind == 0 && w_wide && left == k && i_rst);
        c_add_convert :
        cover (examples && cycle == 16 && dv && dy == 32'h7fc00000 && df == 5'h10 && $past(
            dv && dy == 16'h4200 && df == 0
        ) && $past(
            fire && i_kind == 5 && i_aw == 1 && i_dw == 2, 4
        ) && $past(
            fire && i_kind == 0 && i_dw == 1 && i_op == 2, 10
        ));
        c_earlier_nv :
        cover (examples && cycle == 16 && sample_now && w_convert && dv &&
            dy == 32'h3f800000 && df == 0 && $past(
            dv && dy == 16'h7e00 && df == 5'h10
        ));
        c_estimate : cover (cycle == 43 && gv && kind == 6 && {gf, gy} == dut_matched);
        c_bf : cover (sample_now && kind == 7 && dv);
        c_div_reuse :
        cover (dv && div_out && dut.accept && dut.entry_kind_q == 2 && $past(
            fire && iterative && dut.div_v && div_width == i_dw
        ));
        c_preserved : cover (cycle == 20 && gv && reset_after && {gf, gy} == saved);
        for (int w = 1; w <= 3; w++)
        cover (cycle == (w == 1 ? 118 : w == 2 ? 131 : 160) && gv &&
                 kind == 2 && dw == w && {gf, gy} == saved);
      end
    end
    for (genvar a = 0; a < 6; a++) begin : g_first
      for (genvar b = 0; b <= a; b++) begin : g_second
        always @(posedge i_clk)
          c_adjacent :
          cover (seen && dv && due[0] && prev_latency == service(a) && dates[0] == service(b));
      end
    end
    if (KIND == 2) begin : g_bf16_service
      // Discharge the nine-clock service used by bf16_lane_stub even
      // for arbitrary width pins on conversions and continuous traffic.
      wire form = i_kind == 7 || (i_kind == 0 && !wide && i_dw == 2);
      logic only;
      logic [8:0] history;
      always @(posedge i_clk) begin
        if (i_rst) only <= 1;
        else if (fire && !form) only <= 0;
        history <= i_rst ? 0 : {i_valid, history[8:1]};
        if (seen && only) begin
          assert (!div_busy && !div_out && !wide_pipe && due == {2'd0, history});
          assert (dv == history[0]);
          if (form) assert (dr && dn && dl == 9);
          cover (&history && dv);
          cover (&history && $past(i_kind == 0) && i_kind == 7 && !i_rst);
        end
      end
    end
    if (KIND == 1) begin : g_bypass
      always @(posedge i_clk)
        if (seen) begin
          cover (gv && ref_add);
          cover (cycle == 41 && gv && w_wide && bw == dw && !gf[4]);
          cover (wide && fire && i_bw == i_dw && i_b[15:0] == 16'h7c01);
        end
    end
  end else begin : g_integration
    wire [8:0] vt = {4'd0, i_aw, lmul};
    // Exclude vfdiv/vfrdiv/vfsqrt from both KIND 3 (vec_fp_exec) and KIND 4
    // (vec_engine) FP admission: radix-4 vec_fdivsqrt_multi changed latency vs
    // frozen radix-2 gold_vec_fp_lane. vec_fdivsqrt_multi_equiv is a unit proof
    // and does not discharge lane launch, multi-lane alignment, or engine writeback.
    wire fp_divsqrt = word[6:0] == 7'h57 &&
        ((word[31:26] inside {6'h20, 6'h21}) ||
         (word[31:26] == 6'h13 && word[19:15] == 5'd0));
    wire fp = word[6:0] == 7'h57 && riscv_pkg::vector_fp_ok(word) && !fp_divsqrt;
    wire crypto = riscv_pkg::vector_crypto_ok(word);
    wire group_shift = word[6:0] == 7'h57 && word[14:12] inside {0, 3, 4} &&
        word[31:26] inside {6'h2c, 6'h2d, 6'h35};
    wire integer_op = word[6:0] == 7'h57 && riscv_pkg::vector_int_exec_ok(word);
    wire [15:0] max_vl = lmul[2] ? 16'(Bytes) >> (3'(-lmul) + 4'(i_aw)) :
                         (16'(Bytes) << lmul) >> i_aw;
    wire illegal = riscv_pkg::vector_arith_illegal(vt, word, VLEN, vl, start);
    wire fp_reduce = fp && word[14:12] == 3'd1 &&
        (word[31:26] inside {6'h01, 6'h03, 6'h05, 6'h07, 6'h31, 6'h33});
    wire fp_estimate = fp && word[14:12] == 3'd1 && word[31:26] == 6'h13 &&
        (word[19:15] == 5'd4 || word[19:15] == 5'd5);
    // Engine comparison excludes the earlier FP returns, compares and
    // min/max reductions. The caller checks two production instances
    // in ordinary mode and just the DUT for changed schedules.
    wire [5:0] fp_f6 = word[31:26];
    wire fp_pad_changed = fp && (
        fp_f6 >= 6'h30 ||
        (word[14:12] == 3'd1 && fp_f6 == 6'h12 && word[19:15] == 5'd12) ||
        (i_aw == 2'd1 && (fp_f6 == 6'h00 || fp_f6 == 6'h02 || fp_f6 == 6'h24 ||
                          fp_f6 == 6'h27 || (fp_f6 >= 6'h28 && fp_f6 <= 6'h2f) ||
                          (word[14:12] == 3'd1 && (fp_f6 == 6'h01 || fp_f6 == 6'h03))))
    );
    wire fp_cmp_mm_changed = fp && ((fp_f6 >= 6'h18 && fp_f6 <= 6'h1f) ||
        (word[14:12] == 3'd1 && (fp_f6 == 6'h05 || fp_f6 == 6'h07)));
    wire fp_fp16sum_changed = fp && word[14:12] == 3'd1 && i_aw == 2'd1 &&
        (fp_f6 == 6'h01 || fp_f6 == 6'h03);
    wire fp_sched_changed = fp_cmp_mm_changed || fp_fp16sum_changed;
    // At reset the caller proofs choose symbolically between lockstep and
    // compare/min-max, or fix the FP16 sum mode with CHANGED_MODE. The
    // directed cover selects each schedule with its first instruction.
    logic changed_mode_q, cover_fp16sum_q;
    always @(posedge i_clk) begin
      if (i_rst) begin
        changed_mode_q  <= CALLER_LOCKSTEP ? raw_i_signed : fp_cmp_mm_changed;
        cover_fp16sum_q <= fp_fp16sum_changed;
      end
    end
    wire changed_cmp_mm = KIND == 3 && !CHANGED_MODE && changed_mode_q;
    wire changed_fp16sum = KIND == 3 && (CALLER_LOCKSTEP ? CHANGED_MODE : cover_fp16sum_q);
    wire changed_mode = changed_cmp_mm || changed_fp16sum;
    always @(posedge i_clk)
      if (!i_rst && i_valid) begin
        assume (lmul != 4 && max_vl != 0 && vl <= max_vl && !illegal);
        assume (!fp_estimate);
        if (KIND == 3 && CALLER_LOCKSTEP) begin
          if (changed_fp16sum)
            assume (fp_fp16sum_changed);
            else if (changed_cmp_mm)
              assume (fp_cmp_mm_changed);
              else assume (!fp_sched_changed);
        end
        if (KIND == 4) assume (!fp_pad_changed && !fp_sched_changed);
        assume ((KIND == 3 && fp) ||
                (KIND == 4 && (fp || crypto || group_shift || integer_op)) ||
                (KIND == 5 && integer_op) ||
                (KIND == 6 && crypto));
        if (fp_reduce) assume (start == 0);
        if (fp && riscv_pkg::vector_fp_uses_frm(word)) assume (i_rm <= 4);
      end
    if (KIND == 3) begin : g_caller
      // Registered VRF uses the split-issue production settings. A queued head
      // can be replaced by a push (A) or a pop (B). The two ports carry the
      // same symbolic next masks as only the selected pair is consumed.
      // Inject unrelated data before the registered read is valid.
      // Comparison of the two copies can expose an early dependency.
      // In changed modes the second copy is in reset, so independent
      // checks are needed for any captured values.
      wire overlap = vec_pkg::vector_fp_overlap(word);
      wire [3:0][VLEN-1:0] caller_dut_rdata =
          (REG_DATA && (changed_mode ?
                        (dut.state == 5'd1 || dut.state == 5'd2 ||
                         dut.state == 5'd5 || dut.state == 5'd6 ||
                         (dut.state == 5'd0 && !dut.prepare_forward_q)) :
                        (gold.state == 5'd1 || gold.state == 5'd2 ||
                         (gold.state == 5'd0 && !gold.prepare_forward_q)))) ?
          eng_vrf_other : data;
      always @(posedge i_clk) begin
        if (REG_DATA && seen && !i_rst && !$past(i_rst)) begin
          assume ({rw, wr} == $past((next_a || next_b) ? {next_rw, next_wr} : {rw, wr}));
          if ((i_prepare || i_valid) && $past(i_prepare && !i_valid))
            assume ({word, i_aw, vl, start, rw, wr} == $past({word, i_aw, vl, start, rw, wr}));
        end
      end
      vec_fp_exec #(
          .VLEN(VLEN),
          .LANES(2),
          .VRF_REG_DATA(REG_DATA),
          .PREDECODED_OVERLAP(REG_DATA),
          .REGISTERED_HAZARD(REG_DATA)
      ) gold (
          .i_clk,
          .i_rst(i_rst || changed_mode),
          .i_valid(i_valid && !changed_mode),
          .i_prepare(i_prepare && !changed_mode),
          .i_overlap(overlap),
          .i_next_a(next_a),
          .i_next_a_rw_mask(next_rw),
          .i_next_a_wr_mask(next_wr),
          .i_next_b(next_b),
          .i_next_b_rw_mask(next_rw),
          .i_next_b_wr_mask(next_wr),
          .i_insn(word),
          .i_sew(i_aw),
          .i_vl(vl),
          .i_vstart(start),
          .i_scalar(i_a),
          .i_frm(i_rm),
          .i_rw_mask(rw),
          .i_wr_mask(wr),
          .i_rdata(data)
      );
      vec_fp_exec #(
          .VLEN(VLEN),
          .LANES(2),
          .VRF_REG_DATA(REG_DATA),
          .PREDECODED_OVERLAP(REG_DATA),
          .REGISTERED_HAZARD(REG_DATA)
      ) dut (
          .i_clk,
          .i_rst,
          .i_valid,
          .i_prepare,
          .i_overlap(overlap),
          .i_next_a(next_a),
          .i_next_a_rw_mask(next_rw),
          .i_next_a_wr_mask(next_wr),
          .i_next_b(next_b),
          .i_next_b_rw_mask(next_rw),
          .i_next_b_wr_mask(next_wr),
          .i_insn(word),
          .i_sew(i_aw),
          .i_vl(vl),
          .i_vstart(start),
          .i_scalar(i_a),
          .i_frm(i_rm),
          .i_rw_mask(rw),
          .i_wr_mask(wr),
          .i_rdata(caller_dut_rdata)
      );
      initial assert (gold.LANES == 2 && dut.LANES == 2);
      logic [1:0][65:0] due;
      logic [1:0][ 6:0] remaining;
      logic [1:0] exclusive, iter_out, iter_ret;
      logic prev_rst_q, prev_changed_q;
      logic [4:0] prev_dut_state_q;
      logic [3:0][4:0] prev_dut_raddr_q;
      wire [1:0] trk_launch = changed_mode ? dut.lane_launch : gold.lane_launch;
      wire [4:0] trk_lat = changed_mode ? dut.lane_latency : gold.lane_latency;
      // Frozen 24/37/66 kind-2 branch is unreachable while vfdiv/vfrdiv/vfsqrt
      // and pipelined estimates are excluded.
      wire [6:0] depth = 7'(trk_lat);
      wire iterative = 1'b0;
      always @(posedge i_clk) begin
        prev_rst_q <= i_rst;
        prev_changed_q <= changed_mode;
        prev_dut_state_q <= dut.state;
        prev_dut_raddr_q <= dut.o_raddr;
        if (i_valid && !i_rst) assume (changed_mode ? dut.o_ready : gold.o_ready);
        for (int k = 0; k < 2; k++) begin
          if (i_rst) begin
            remaining[k] <= 0;
            due[k] <= 0;
            exclusive[k] <= 0;
            iter_out[k] <= 0;
            iter_ret[k] <= 0;
          end else if (!changed_fp16sum) begin
            // Compare and min/max launches use the DUT calendar while gold
            // is held in reset. FP16 sums bypass the lanes entirely.
            due[k] <= due[k] >> 1;
            if (remaining[k] != 0) remaining[k] <= remaining[k] - 1'b1;
            iter_ret[k] <= iter_out[k];
            iter_out[k] <= exclusive[k] && due[k][2];
            if (due[k][2]) exclusive[k] <= 0;
            if (trk_launch[k]) begin
              if (changed_cmp_mm) begin
                assert (dut.lane_readies[k]);
                assert (!exclusive[k] && !iterative);
                assert (dut.lane_kind_q == 3'd1 && dut.lane_latency == 5'd4 && dut.dw != 2'd0);
                assert (depth == 7'd4 && depth > remaining[k]);
              end else begin
                assert (gold.lane_readies[k] && dut.lane_readies[k]);
                assert (!exclusive[k] && (!iterative || due[k][65:2] == 0));
                assert (depth > remaining[k] && depth <= 66);
                if (gold.lane_kind_q == 0 && (gold.aw != gold.dw || gold.bw != gold.dw)) begin
                  assert (gold.dw == gold.sew_q + 1 && gold.dw >= 2 && gold.bw == gold.sew_q);
                  assert (gold.aw == gold.bw || gold.aw == gold.dw);
                  cover (gold.scalar_form && gold.aw == gold.dw);
                  cover (!gold.scalar_form && gold.aw == gold.dw);
                  cover (gold.scalar_form && gold.aw != gold.dw);
                  cover (!gold.scalar_form && gold.aw != gold.dw);
                end
              end
              remaining[k] <= depth - 1'b1;
              due[k][depth-1] <= 1;
              exclusive[k] <= iterative;
            end
          end
          if (seen) begin
            if (changed_cmp_mm) begin
              assert (dut.lane_returns[k] == due[k][0]);
            end else if (!changed_mode) begin
              assert (gold.lane_returns[k] == due[k][0]);
              if (gold.lane_returns[k])
                assert ({gold.lane_results[k], gold.lane_exceptions[k]} ==
                  {dut.lane_results[k], dut.lane_exceptions[k]});
            end
          end
        end
        if (seen) begin
          if (!changed_mode) begin
            assert ({gold.o_ready, gold.o_idle, gold.o_wr_mask, gold.o_rw_mask, gold.o_we,
                     gold.o_flags_valid, gold.state, gold.fast_accept, gold.lane_launch,
                     gold.lane_returns, gold.tag_count_q, gold.tag_head_q, gold.tag_tail_q,
                     gold.context_busy, gold.context_done, gold.stream_result} ==
                    {dut.o_ready, dut.o_idle, dut.o_wr_mask, dut.o_rw_mask, dut.o_we,
                     dut.o_flags_valid, dut.state, dut.fast_accept, dut.lane_launch,
                     dut.lane_returns, dut.tag_count_q, dut.tag_head_q, dut.tag_tail_q,
                     dut.context_busy, dut.context_done, dut.stream_result});
            assert (gold.return_remaining_q == dut.return_remaining_q);
            assert (gold.u_contexts.valid_q == dut.u_contexts.valid_q);
            if (gold.state == 15) begin  // STREAM
              assert (gold.lane_ready_q == gold.lane_readies);
              assert (dut.lane_ready_q == dut.lane_readies);
              assert (gold.order_ok_q == dut.order_ok_q);
              assert (gold.lane_readies_next == dut.lane_readies_next);
              assert (gold.stream_active_q == dut.stream_active_q);
              cover (gold.stream_step && !gold.stream_launch);
            end
            if (|gold.lane_launch) begin
              assert ({gold.aw, gold.bw, gold.dw, gold.lane_kind_q, gold.lane_latency} ==
                      {dut.aw, dut.bw, dut.dw, dut.lane_kind_q, dut.lane_latency});
            end
            if (gold.stream_result) begin
              assert (gold.tag_count_q != 0 &&
                      gold.tag_active_q[gold.tag_head_q] == gold.lane_returns);
              assert (gold.tag_context_q[gold.tag_head_q] == dut.tag_context_q[dut.tag_head_q]);
            end
            if (gold.o_flags_valid) assert (gold.o_flags == dut.o_flags);
            if (gold.o_we) begin
              assert ({gold.o_waddr, gold.o_wbe} == {dut.o_waddr, dut.o_wbe});
              for (int b = 0; b < Bytes; b++)
              if (gold.o_wbe[b]) assert (gold.o_wdata[8*b+:8] == dut.o_wdata[8*b+:8]);
            end
            cover (gold.fast_accept);
            cover (gold.u_contexts.valid_q == 2'b11);
            cover (gold.broadcast_grant);
            cover (gold.broadcast_pending_q && gold.stream_we_q);
            cover (gold.tag_tail_q == 31 && gold.stream_launch);
            cover (gold.stream_launch && gold.stream_result);
            cover (gold.o_flags_valid && gold.o_flags[4]);
            cover (gold.o_we && !(&gold.o_wbe));
            cover (gold.o_idle && !i_valid);
          end else begin
            if (changed_cmp_mm) begin
              if (dut.state == 15) begin  // STREAM
                assert (dut.lane_ready_q == dut.lane_readies && dut.lane_readies == 2'b11);
                assert (dut.lane_readies_next == 2'b11 && dut.order_ok_q);
              end
              if (dut.stream_result) begin
                assert (dut.cmp_q && dut.tag_count_q != 0 &&
                        dut.tag_active_q[dut.tag_head_q] == dut.lane_returns);
              end
              cover (dut.cmp_q && dut.lane_launch == 2'b11);
              cover (dut.mm_active_q && dut.lane_launch == 2'b11);
              cover (dut.mm_active_q && dut.mm_cnt_q == 2'd3);
            end else begin
              cover (dut.ordered_launch && dut.dw == 2'd1);
              cover (dut.ordered_valid && dut.dw == 2'd1);
              cover (dut.o_we && dut.o_wbe[1:0] == 2'b11);
            end
          end
        end
      end
      always_comb begin
        if (seen && changed_mode && REG_DATA && !prev_rst_q && prev_changed_q) begin
          if (prev_dut_state_q == 5'd1)
            assert (dut.state == 5'd2 && dut.o_raddr == prev_dut_raddr_q);
          if (prev_dut_state_q == 5'd2)
            assert (dut.state == 5'd3 && dut.o_raddr == prev_dut_raddr_q);
          if (prev_dut_state_q == 5'd5)
            assert (dut.state == 5'd6 && dut.o_raddr == prev_dut_raddr_q);
          if (prev_dut_state_q == 5'd6)
            assert (dut.state == 5'd7 && dut.o_raddr == prev_dut_raddr_q);
        end
      end
      if (CALLER_LOCKSTEP) begin : g_contracts
        `include "vec_fp_exec_lockstep.svh"
      end
    end else if (KIND == 4) begin : g_engine
      // Initialize every architectural byte through the external write port.
      // The memories, their selectors and the unowned pipeline data start free.
      // Both engines use the two lanes checked by the registered caller.
      // Four-lane execution has a different completion schedule.
      logic [5:0] init;
      wire loading = init < 32;
      logic [VLEN-1:0] observed, observed_dut;
      logic observe, issued, wrote, eng_mask_txn_q;
      wire eng_mask_unit_issue = (word[6:0] == 7'h57) && (
          ((word[14:12] == 3'd2) && (word[31:26] == 6'h14) &&
           (word[19:15] inside {5'd1, 5'd2, 5'd3, 5'd16, 5'd17})) ||
          ((word[14:12] inside {3'd3, 3'd4, 3'd6}) && (word[31:26] inside {6'h0e, 6'h0f})) ||
          ((word[14:12] inside {3'd0, 3'd3, 3'd4}) && (word[31:26] == 6'h0c)) ||
          ((word[14:12] == 3'd0) && (word[31:26] == 6'h0e)) ||
          ((word[14:12] == 3'd2) && (word[31:26] == 6'h17)) ||
          ((word[14:12] inside {3'd2, 3'd6}) &&
           (word[31:28] == 4'b1000 || word[31:28] == 4'b1001 ||
            word[31:29] == 3'b101 || word[31:29] == 3'b111)));
      wire fp_overlap = vec_pkg::vector_fp_overlap(word);
      gold_vec_engine #(
          .VLEN(VLEN),
          .FP_PREDECODED_OVERLAP(1'b1),
          .FP_REGISTERED_HAZARD(1'b1)
      ) gold (
          .i_clk,
          .i_rst,
          .i_valid,
          .i_fp_overlap(fp_overlap),
          .i_insn(word),
          .i_vsew({1'b0, i_aw}),
          .i_vlmul(lmul),
          .i_vl(vl),
          .i_vstart(start),
          .i_rs1(i_a),
          .i_frm(i_rm),
          .i_vxrm(i_op[1:0]),
          .i_xr_addr(i_b[4:0]),
          .i_xw_en(loading),
          .i_xw_addr(init[4:0]),
          .i_xw_be('1),
          .i_xw_data(data[0])
      );
      vec_engine #(
          .VLEN(VLEN),
          .VECTOR_FP_LANES(2),
          .FP_PREDECODED_OVERLAP(1'b1),
          .FP_REGISTERED_HAZARD(1'b1)
      ) dut (
          .i_clk,
          .i_rst,
          .i_valid,
          .i_fp_overlap(fp_overlap),
          .i_insn(word),
          .i_vsew({1'b0, i_aw}),
          .i_vlmul(lmul),
          .i_vl(vl),
          .i_vstart(start),
          .i_rs1(i_a),
          .i_frm(i_rm),
          .i_vxrm(i_op[1:0]),
          .i_xr_addr(i_b[4:0]),
          .i_xw_en(loading),
          .i_xw_addr(init[4:0]),
          .i_xw_be('1),
          .i_xw_data(data[0])
      );
      initial assert (gold.u_fp_exec.LANES == 2 && dut.u_fp_exec.LANES == 2);
      if (!ENGINE_LOCKSTEP) begin : g_shadow
        logic [31:0][VLEN-1:0] shadow, dut_shadow;
        // Update just the selected register once. Avoid a full packed VRF
        // shift for every enabled byte of the architectural shadow.
        logic [VLEN-1:0] merged, dut_merged;
        always_comb begin
          merged = shadow[gold.rf_waddr[0]];
          dut_merged = dut_shadow[dut.rf_waddr[0]];
          for (int b = 0; b < Bytes; b++) begin
            if (gold.rf_wbe[0][b]) merged[8*b+:8] = gold.rf_wdata[0][8*b+:8];
            if (dut.rf_wbe[0][b]) dut_merged[8*b+:8] = dut.rf_wdata[0][8*b+:8];
          end
        end
        always @(posedge i_clk) begin
          if (!i_rst) begin
            if (loading) begin
              shadow[init[4:0]] <= data[0];
              dut_shadow[init[4:0]] <= data[0];
            end else begin
              observed <= shadow[i_b[4:0]];
              observed_dut <= dut_shadow[i_b[4:0]];
              if (gold.rf_we[0]) shadow[gold.rf_waddr[0]] <= merged;
              if (dut.rf_we[0]) dut_shadow[dut.rf_waddr[0]] <= dut_merged;
            end
          end
        end
      end else begin : g_symbolic_obs
        // Under ENGINE_LOCKSTEP, both unmodified vec_vrf instances receive
        // checked-equal initialization and writes plus the same port-4 read
        // address i_b[4:0], so port-4 readback shares one symbolic word
        // without elaborating the 32xVLEN architectural shadow array.
        assign observed = data[1];
        assign observed_dut = data[1];
      end
      always @(posedge i_clk) begin
        if (i_rst) begin
          init <= 0;
          observe <= 0;
          issued <= 0;
          wrote <= 0;
          eng_mask_txn_q <= 0;
        end else if (loading) begin
          assume (!i_valid);
          init <= init + 1'b1;
        end else begin
          if (i_valid) begin
            assume (gold.o_idle);
            issued <= 1;
            wrote <= 0;
            eng_mask_txn_q <= !ENGINE_LOCKSTEP && eng_mask_unit_issue;
          end else if (gold.o_idle) begin
            eng_mask_txn_q <= 0;
          end
          observe <= 1;
          if (observe) begin
            assert (gold.o_xr_data == observed && dut.o_xr_data == observed_dut);
            if (!eng_mask_txn_q || gold.o_idle) assert (observed_dut == observed);
          end
          if (gold.rf_we[0]) begin
            wrote <= 1;
            if (!eng_mask_txn_q) begin
              assert (gold.rf_waddr[0] == dut.rf_waddr[0] && gold.rf_wbe[0] == dut.rf_wbe[0]);
              for (int b = 0; b < Bytes; b++)
              if (gold.rf_wbe[0][b]) begin
                assert (gold.rf_wdata[0][8*b+:8] == dut.rf_wdata[0][8*b+:8]);
              end
            end
          end
          if (!ENGINE_LOCKSTEP) begin
            if (gold.u_int_exec.u_mask.i_valid) begin
              assert (gold.u_int_exec.mask_scan || gold.u_int_exec.iota || gold.u_int_exec.id_op);
              assert (gold.u_int_exec.u_mask.i_sew == vec_pkg::SEW64);
              assert (gold.u_int_exec.u_mask.i_act[63:1] == 0 &&
                      gold.u_int_exec.u_mask.i_a[63:1] == 0 &&
                      gold.u_int_exec.u_mask.i_b[63:1] == 0);
            end
            if (gold.u_crypto_exec.valid_q[0])
              assert (!(gold.u_crypto_exec.op_q.dest.carry && gold.u_crypto_exec.op_q.ghash));
            assert (gold.u_crypto_exec.valid_q == dut.u_crypto_exec.valid_q);
            assert (gold.u_crypto_exec.av == dut.u_crypto_exec.av);
            assert (gold.u_crypto_exec.gv == dut.u_crypto_exec.gv);
            assert (gold.u_crypto_exec.cv == dut.u_crypto_exec.cv);
            assert (gold.u_crypto_exec.cv4_q == dut.u_crypto_exec.cv4_q);
            if (gold.u_crypto_exec.read_fire) assert (gold.rf_raddr == dut.rf_raddr);
            cover (gold.u_int_exec.u_mask.i_valid);
            cover (dut.u_int_exec.u_mask.i_valid);
            cover (gold.u_int_exec.state == 29 && gold.rf_we[0]);
            cover (gold.u_crypto_exec.gv);
            cover (dut.u_crypto_exec.cv);
            cover (gold.u_crypto_exec.av);
          end
          cover (issued && wrote && gold.o_idle);
          cover (gold.o_flags_valid);
          cover (gold.int_we);
        end
        if (seen) begin
          if (!eng_mask_txn_q || gold.o_idle) begin
            assert ({gold.o_idle, gold.o_grp_ready, gold.o_fp_ready, gold.o_unsupported, gold.o_sat,
                     gold.o_flags_valid, gold.o_wr_mask, gold.o_rd_mask, gold.rf_we,
                     gold.o_int_stream_ready, gold.o_int_final_read, gold.o_int_finishing,
                     gold.o_crypto_stream_ready, gold.o_crypto_final_read} ==
                    {dut.o_idle, dut.o_grp_ready, dut.o_fp_ready, dut.o_unsupported, dut.o_sat,
                     dut.o_flags_valid, dut.o_wr_mask, dut.o_rd_mask, dut.rf_we,
                     dut.o_int_stream_ready, dut.o_int_final_read, dut.o_int_finishing,
                     dut.o_crypto_stream_ready, dut.o_crypto_final_read});
          end else begin
            assert (!dut.o_unsupported && !dut.o_sat && !dut.o_flags_valid &&
                    !dut.o_int_stream_ready && !dut.o_int_final_read);
          end
          if (gold.o_flags_valid) assert (gold.o_flags == dut.o_flags);
        end
      end
      if (ENGINE_LOCKSTEP) begin : g_contracts
        `include "vec_engine_lockstep.svh"
      end
    end else if (KIND == 5) begin : g_int_exec
      logic [1:0] int_age_q;
      // Division can read different groups on the same cycle. Keep the two
      // data buses independent throughout divide transactions.
      wire [3:0][VLEN-1:0] dut_rdata =
          (!dut.o_idle && int_age_q == 2'd2 && !dut.divide_op) ? data : eng_vrf_other;
      // The serial reference uses vmulh to schedule signed products for
      // eight-lane vsmul. Both have the same operand and destination groups.
      // The actual opcode and saturation pulse are tracked separately.
      function automatic logic [31:0] mul_ref_word(input logic [31:0] inst);
        mul_ref_word = inst;
        if (VLEN == 512 && vec_pkg::MulLanes512 == 8 && inst[31:26] == 6'h27 &&
            inst[14:12] inside {3'd0, 3'd4})
          mul_ref_word[13] = 1'b1;
      endfunction
      gold_vec_int_exec #(
          .VLEN(VLEN),
          .STREAM_ISSUE(1'b0)
      ) gold (
          .i_clk,
          .i_rst,
          .i_valid,
          .i_insn(mul_ref_word(word)),
          .i_sew(i_aw),
          .i_lmul(lmul),
          .i_vl(vl),
          .i_vstart(start),
          .i_scalar(i_a),
          .i_vxrm(i_op[1:0]),
          .i_rdata(data)
      );
      vec_int_exec #(
          .VLEN(VLEN),
          .STREAM_ISSUE(1'b0)
      ) dut (
          .i_clk,
          .i_rst,
          .i_valid,
          .i_insn(word),
          .i_sew(i_aw),
          .i_lmul(lmul),
          .i_vl(vl),
          .i_vstart(start),
          .i_scalar(i_a),
          .i_vxrm(i_op[1:0]),
          .i_rdata(dut_rdata)
      );
      always @(posedge i_clk) begin
        if (i_rst) begin
          int_age_q <= 2'd0;
        end else begin
          if (i_valid) assume (gold.o_idle && dut.o_idle);
          if (gold.o_idle && dut.o_idle) int_age_q <= 2'd0;
          else if (int_age_q != 2'd2) int_age_q <= int_age_q + 2'd1;
        end
        if (seen) begin
          cover (gold.u_mask.i_valid);
          cover (dut.u_mask.i_valid);
          cover (gold.state == 5'd29 && gold.o_we);
        end
      end
      if (ENGINE_LOCKSTEP) begin : g_contracts
        `include "vec_int_exec_lockstep.svh"
      end
    end else begin : g_crypto_exec
      logic [1:0] crypto_age_q;
      wire [3:0][VLEN-1:0] dut_rdata =
          (!gold.o_idle && crypto_age_q == 2'd2) ? data : eng_vrf_other;
      gold_vec_crypto_exec #(
          .VLEN(VLEN),
          .VRF_REG_DATA(1'b1)
      ) gold (
          .i_clk,
          .i_rst,
          .i_valid,
          .i_insn(word),
          .i_sew(i_aw),
          .i_vl(vl),
          .i_vstart(start),
          .i_scalar(i_a),
          .i_rdata(data)
      );
      vec_crypto_exec #(
          .VLEN(VLEN),
          .VRF_REG_DATA(1'b1)
      ) dut (
          .i_clk,
          .i_rst,
          .i_valid,
          .i_insn(word),
          .i_sew(i_aw),
          .i_vl(vl),
          .i_vstart(start),
          .i_scalar(i_a),
          .i_rdata(dut_rdata)
      );
      always @(posedge i_clk) begin
        if (i_rst) begin
          crypto_age_q <= 2'd0;
        end else begin
          if (i_valid) assume (gold.o_idle);
          if (gold.o_idle) crypto_age_q <= 2'd0;
          else if (crypto_age_q != 2'd2) crypto_age_q <= crypto_age_q + 2'd1;
        end
        if (seen) begin
          cover (gold.gv);
          cover (dut.cv);
          cover (gold.av);
        end
      end
      if (ENGINE_LOCKSTEP) begin : g_contracts
        `include "vec_crypto_exec_lockstep.svh"
      end
    end
  end
endmodule
