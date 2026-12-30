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

// Pipeline, ownership, flush and tagged-result proof for rvy_cap_unit.
//
// Unlike rvy_cap_unit_sail_formal (which repeats one fixed YPERMR/YMODER
// operation), every cycle here may issue a distinct capability operation with
// arbitrary operands and ROB tag, under arbitrary backpressure (!i_accepted),
// full flushes and partial flushes. A reference pipeline and 4-entry FIFO track
// every issued operation's validity, flush state and ROB tag, while one
// symbolically chosen operation is evaluated against riscv_pkg's capability
// helpers (proved against Sail in rvy_sail_ref / rvy_bounds_equiv /
// rvy_cap_equiv) and checked bit-for-bit at completion, including its tag bit.
module rvy_cap_unit_pipe (
    input logic i_clk,
    input logic i_rst_n,
    input riscv_pkg::rs_issue_t i_rs_issue,
    input logic i_issue_valid,
    input logic i_accepted,
    input logic i_flush,
    input logic i_flush_en,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_rob_head_tag,
    input logic f_pick
);
  localparam int unsigned W = riscv_pkg::ValW;
  localparam int unsigned XLEN = riscv_pkg::XLEN;
  localparam int unsigned TagW = riscv_pkg::ReorderBufferTagWidth;
  localparam int unsigned CT = riscv_pkg::YMetaCT;
  localparam int unsigned FifoDepth = 4;

  riscv_pkg::fu_complete_t done;
  logic busy;
  rvy_cap_unit dut (
      .i_clk,
      .i_rst_n,
      .i_rs_issue,
      .i_issue_valid,
      .o_fu_complete(done),
      .i_accepted,
      .o_busy(busy),
      .i_flush,
      .i_flush_en,
      .i_flush_tag,
      .i_rob_head_tag
  );

  function automatic logic dti_ok(input logic [W-1:0] v);
    logic [riscv_pkg::YDrvW-1:0] want;
    want   = riscv_pkg::yderive(v[127:64]) ^ riscv_pkg::YDrvZero;
    dti_ok = (v[W-1:129] == want);
  endfunction

  function automatic logic operand_shape_ok(input logic [W-1:0] v);
    riscv_pkg::yval_t c;
    riscv_pkg::ydrv_t d;
    c = riscv_pkg::yval_t'(v);
    d = riscv_pkg::ydrv(c);
    // Keep exponent in {0, YMaxE} (or malformed) so the unit's 64-bit shifts
    // collapse while exercising full permissions, tags, sealing, modes and
    // exact/inexact bounds; arbitrary exponents are proved in rvy_bounds_equiv
    // and rvy_cap_equiv.
    operand_shape_ok = dti_ok(v) && (d.malformed || d.e == 6'd0 || d.e == 6'(riscv_pkg::YMaxE));
  endfunction

  function automatic logic ref_younger(input logic [TagW-1:0] entry_tag,
                                       input logic [TagW-1:0] flush_tag,
                                       input logic [TagW-1:0] head);
    logic [TagW:0] e_age, f_age;
    e_age = {1'b0, entry_tag} - {1'b0, head};
    f_age = {1'b0, flush_tag} - {1'b0, head};
    ref_younger = e_age > f_age;
  endfunction

  function automatic logic op_is_cu(input riscv_pkg::instr_op_e op);
    case (op)
      riscv_pkg::YBASER, riscv_pkg::YPERMR, riscv_pkg::YTOPR, riscv_pkg::YLENR,
      riscv_pkg::YTAGR, riscv_pkg::YTYPER, riscv_pkg::YHIR, riscv_pkg::YEQ,
      riscv_pkg::YSS, riscv_pkg::YAMASK, riscv_pkg::YPERMC, riscv_pkg::YHIW,
      riscv_pkg::YBNDSW, riscv_pkg::YBNDSRW, riscv_pkg::YBLD, riscv_pkg::YSEALE,
      riscv_pkg::YUNSEALS:
      op_is_cu = 1'b1;
`ifdef FROST_RVY_HYBRID
      riscv_pkg::YMODER, riscv_pkg::YMODEW: op_is_cu = 1'b1;
`endif
      default: op_is_cu = 1'b0;
    endcase
  endfunction

  // Combinational reference evaluation for one issued operation (captured
  // only when the symbolic watcher picks that issue).
  logic [W-1:0] eval_value;
  always_comb begin
    riscv_pkg::yval_t c1, c2;
    riscv_pkg::ydrv_t d1, d2, out_d;
    riscv_pkg::ybounds_t b1, b2;
    riscv_pkg::ysetb_t  sb;
    riscv_pkg::ypermc_t pc;
`ifdef FROST_RVY_HYBRID
    riscv_pkg::ymt_t mw;
`endif
    logic [XLEN-1:0] base_v, len_v, r_addr, r_meta;
    logic [XLEN:0] top_v, len65;
    logic [5:0] e_v;
    logic r_tag, clr_mal, mal1, mal2, s1, s2, sub_ok, in_b;
    c1 = riscv_pkg::yval_t'(i_rs_issue.src1_value);
    c2 = riscv_pkg::yval_t'(i_rs_issue.src2_value);
    d1 = riscv_pkg::ydrv(c1);
    d2 = riscv_pkg::ydrv(c2);
    mal1 = d1.malformed;
    mal2 = d2.malformed;
    s1 = c1.meta[CT];
    s2 = c2.meta[CT];
    b1 = riscv_pkg::ybounds(c1.addr, c1.meta, d1);
    b2 = riscv_pkg::ybounds(c2.addr, c2.meta, d2);
    base_v = (i_rs_issue.op == riscv_pkg::YAMASK) ? '0 : c1.addr;
    len_v = (i_rs_issue.op == riscv_pkg::YAMASK) ? c1.addr :
        (i_rs_issue.use_imm ? i_rs_issue.imm : c2.addr);
    top_v = {1'b0, base_v} + {1'b0, len_v};
    e_v = riscv_pkg::ysb_e(len_v);
    sb = riscv_pkg::ysetbounds(base_v, len_v, top_v, e_v);
    sub_ok = riscv_pkg::ysubset_dec(b2, c2.meta, b1, c1.meta);
    pc = riscv_pkg::ypermc_insn(c1.meta, mal1, c2.addr);
`ifdef FROST_RVY_HYBRID
    mw = riscv_pkg::ymodew(c1.meta, c1.ctag, mal1, c2.addr[0]);
`endif
    len65 = b1.top - {1'b0, b1.base};
    in_b = b1.valid && (base_v >= b1.base) && (top_v <= b1.top);
    r_tag = 1'b0;
    r_meta = '0;
    r_addr = '0;
    clr_mal = 1'b0;
    case (i_rs_issue.op)
      riscv_pkg::YBASER: r_addr = b1.base;
      riscv_pkg::YPERMR: r_addr = riscv_pkg::yperms_word(c1.meta, mal1);
      riscv_pkg::YTOPR: r_addr = b1.top[XLEN] ? '1 : b1.top[XLEN-1:0];
      riscv_pkg::YLENR: r_addr = len65[XLEN] ? '1 : len65[XLEN-1:0];
      riscv_pkg::YTAGR: r_addr = XLEN'(c1.ctag);
      riscv_pkg::YTYPER: r_addr = XLEN'(s1);
      riscv_pkg::YHIR: r_addr = c1.meta;
      riscv_pkg::YEQ: r_addr = XLEN'({c1.ctag, c1.meta, c1.addr} == {c2.ctag, c2.meta, c2.addr});
      riscv_pkg::YSS: r_addr = XLEN'((c1.ctag == c2.ctag) && sub_ok);
      riscv_pkg::YAMASK: r_addr = riscv_pkg::yamask(sb);
      riscv_pkg::YPERMC: begin
        r_addr = c1.addr;
        r_meta = pc.meta;
        r_tag  = c1.ctag && !mal1 && !(s1 && pc.changed);
      end
      riscv_pkg::YHIW: begin
        r_addr = c1.addr;
        r_meta = c2.addr;
      end
      riscv_pkg::YBNDSW, riscv_pkg::YBNDSRW: begin
        r_addr  = c1.addr;
        r_meta  = {c1.meta[63:27], sb.bnd};
        r_tag   = c1.ctag && !s1 && in_b && (sb.exact || (i_rs_issue.op == riscv_pkg::YBNDSRW));
        clr_mal = 1'b1;
      end
      riscv_pkg::YBLD: begin
        r_addr  = c2.addr;
        r_meta  = c2.meta;
        r_tag   = c1.ctag && !s1 && sub_ok;
        clr_mal = 1'b1;
      end
      riscv_pkg::YSEALE: begin
        r_addr = c2.addr;
        r_meta = c2.meta;
        r_meta[CT] = 1'b1;
        r_tag = c2.ctag && !s2 && !mal2;
      end
      riscv_pkg::YUNSEALS: begin
        r_addr = c2.addr;
        r_meta = c2.meta;
        r_meta[CT] = 1'b0;
        r_tag = c1.ctag && !s1 && c2.ctag && s2 && sub_ok;
      end
`ifdef FROST_RVY_HYBRID
      riscv_pkg::YMODER: r_addr = XLEN'(riscv_pkg::ymoder(c1.meta, mal1));
      riscv_pkg::YMODEW: begin
        r_addr = c1.addr;
        r_meta = mw.meta;
        r_tag  = mw.ctag;
      end
`endif
      default: ;
    endcase
    out_d = riscv_pkg::yderive(r_meta);
    eval_value = W'({
      out_d ^ riscv_pkg::YDrvZero, r_tag && !(clr_mal && out_d.malformed), r_meta, r_addr
    });
  end

  // Reference pipeline (stage P, stage A, 4-entry FIFO) tracking ownership
  // and flush state for every operation, plus one symbolically watched value.
  logic ref_p_valid, ref_p_flushed, ref_p_watch;
  logic [TagW-1:0] ref_p_tag;
  logic ref_a_valid, ref_a_flushed, ref_a_watch;
  logic [TagW-1:0] ref_a_tag;
  logic [FifoDepth-1:0] ref_q_valid, ref_q_flushed, ref_q_watch;
  logic [TagW-1:0] ref_q_tag[FifoDepth];
  logic [1:0] ref_wr_ptr, ref_rd_ptr;
  logic [2:0] ref_count;
  logic ref_watch_active;
  logic [W-1:0] ref_watch_val;
  riscv_pkg::instr_op_e ref_watch_op;

  wire ref_push = ref_a_valid && !ref_a_flushed;
  wire ref_head_flushed = ref_q_valid[ref_rd_ptr] && ref_q_flushed[ref_rd_ptr];
  wire ref_pop = (ref_count != 3'd0) && (i_accepted || ref_head_flushed);
  wire ref_out_valid = (ref_count != 3'd0) && !ref_q_flushed[ref_rd_ptr];
  wire [TagW-1:0] ref_out_tag = ref_q_tag[ref_rd_ptr];
  wire ref_out_watch = ref_q_watch[ref_rd_ptr];
  wire [2:0] ref_live = ref_count + 3'(ref_p_valid && !ref_p_flushed) +
      3'(ref_a_valid && !ref_a_flushed);

  // Witness history for covers.
  logic f_init = 1'b1;
  logic c_seen_first_q, c_held_q, c_killed_young_q, c_full_flushed_q;
  logic [TagW-1:0] c_first_tag_q;
  logic [W-1:0] c_first_val_q;

  wire pick_now = i_issue_valid && !ref_watch_active && f_pick;

  always_ff @(posedge i_clk) begin
    f_init <= 1'b0;
    if (!i_rst_n || i_flush) begin
      ref_p_valid <= 1'b0;
      ref_p_flushed <= 1'b0;
      ref_p_watch <= 1'b0;
      ref_a_valid <= 1'b0;
      ref_a_flushed <= 1'b0;
      ref_a_watch <= 1'b0;
      ref_q_valid <= '0;
      ref_q_flushed <= '0;
      ref_q_watch <= '0;
      ref_wr_ptr <= '0;
      ref_rd_ptr <= '0;
      ref_count <= '0;
      ref_watch_active <= 1'b0;
      if (!i_rst_n) begin
        c_seen_first_q <= 1'b0;
        c_held_q <= 1'b0;
        c_killed_young_q <= 1'b0;
        c_full_flushed_q <= 1'b0;
      end else if (ref_live != 3'd0) begin
        c_full_flushed_q <= 1'b1;
      end
    end else begin
      ref_p_valid <= i_issue_valid;
      ref_p_flushed <= i_issue_valid && i_flush_en && ref_younger(
          i_rs_issue.rob_tag, i_flush_tag, i_rob_head_tag
      );
      ref_p_tag <= i_rs_issue.rob_tag;
      ref_p_watch <= pick_now;

      ref_a_valid <= ref_p_valid;
      ref_a_flushed <= ref_p_valid && (ref_p_flushed || (i_flush_en && ref_younger(
          ref_p_tag, i_flush_tag, i_rob_head_tag
      )));
      ref_a_tag <= ref_p_tag;
      ref_a_watch <= ref_p_watch;

      if (i_flush_en) begin
        for (int i = 0; i < FifoDepth; i++) begin
          if (ref_q_valid[i] && !ref_q_flushed[i] && ref_younger(
                  ref_q_tag[i], i_flush_tag, i_rob_head_tag
              ))
            ref_q_flushed[i] <= 1'b1;
        end
      end
      if (ref_pop) begin
        ref_q_valid[ref_rd_ptr] <= 1'b0;
        ref_q_watch[ref_rd_ptr] <= 1'b0;
        ref_rd_ptr <= ref_rd_ptr + 2'd1;
      end
      if (ref_push) begin
        ref_q_valid[ref_wr_ptr] <= 1'b1;
        ref_q_flushed[ref_wr_ptr] <= i_flush_en && ref_younger(
            ref_a_tag, i_flush_tag, i_rob_head_tag
        );
        ref_q_tag[ref_wr_ptr] <= ref_a_tag;
        ref_q_watch[ref_wr_ptr] <= ref_a_watch;
        ref_wr_ptr <= ref_wr_ptr + 2'd1;
      end
      case ({
        ref_push, ref_pop
      })
        2'b10:   ref_count <= ref_count + 3'd1;
        2'b01:   ref_count <= ref_count - 3'd1;
        default: ref_count <= ref_count;
      endcase

      if (pick_now) begin
        ref_watch_active <= 1'b1;
        ref_watch_val <= eval_value;
        ref_watch_op <= i_rs_issue.op;
      end else if ((ref_pop && ref_out_watch) ||
                   (ref_a_valid && ref_a_flushed && ref_a_watch)) begin
        ref_watch_active <= 1'b0;
      end

      // Cover tracking.
      if (done.valid && !i_accepted) c_held_q <= 1'b1;
      if (done.valid && i_accepted && !c_seen_first_q) begin
        c_seen_first_q <= 1'b1;
        c_first_tag_q  <= done.tag;
        c_first_val_q  <= done.value;
      end
      if (i_flush_en && ((ref_p_valid && !ref_p_flushed && ref_younger(
              ref_p_tag, i_flush_tag, i_rob_head_tag
          )) || (ref_a_valid && !ref_a_flushed && ref_younger(
              ref_a_tag, i_flush_tag, i_rob_head_tag
          ))))
        c_killed_young_q <= 1'b1;
    end
  end

  wire [XLEN-1:0] issue_len = (i_rs_issue.op == riscv_pkg::YAMASK) ?
      i_rs_issue.src1_value[XLEN-1:0] :
      (i_rs_issue.use_imm ? i_rs_issue.imm : i_rs_issue.src2_value[XLEN-1:0]);

  always_comb begin
    if (f_init) assume (!i_rst_n);
    if (i_issue_valid) begin
      assume (!busy);
      assume (op_is_cu(i_rs_issue.op));
      assume (operand_shape_ok(i_rs_issue.src1_value) && operand_shape_ok(i_rs_issue.src2_value));
      if (i_rs_issue.op == riscv_pkg::YBNDSW || i_rs_issue.op == riscv_pkg::YBNDSRW ||
          i_rs_issue.op == riscv_pkg::YAMASK)
        assume (issue_len[XLEN-1:13] == '0);
    end
    if (!f_init && i_rst_n) begin
      p_valid_exact : assert (done.valid == ref_out_valid);
      p_busy_exact : assert (busy == (ref_live >= 3'(FifoDepth)));
      if (done.valid) begin
        p_tag_exact : assert (done.tag == ref_out_tag);
        p_no_exception : assert (!done.exception);
        if (ref_out_watch) p_watched_value_exact : assert (done.value == ref_watch_val);
      end
      c_tagged : cover (done.valid && ref_out_watch && done.value[128]);
      c_distinct_held :
      cover (done.valid && i_accepted && c_seen_first_q && c_held_q &&
             done.tag != c_first_tag_q && done.value != c_first_val_q);
      c_partial_flush_keeps_older : cover (done.valid && ref_out_watch && c_killed_young_q);
      c_full_flush : cover (c_full_flushed_q && done.valid);
`ifdef FROST_RVY_HYBRID
      c_hybrid_mode :
      cover (done.valid && ref_out_watch &&
             (ref_watch_op == riscv_pkg::YMODER || ref_watch_op == riscv_pkg::YMODEW));
`endif
    end
  end
endmodule : rvy_cap_unit_pipe
