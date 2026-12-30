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

// Follow every packed arithmetic transaction from a quiescent handoff. All
// offered instructions, pair requests, grants, resets and read returns
// remain free. The two-cycle VRF is checked at the request and response
// pins, without assuming the registers retain their values between beats.
//
// vec_int_idle proves the empty queues at IDLE, including the finishing
// edge. vec_unit selects only stream_form for an early replacement
// (vec_fp_exclusive). An offer on any other edge has no effect. There is
// no ready input on the write port. Either value of both pair inputs may
// occur in every state. No fairness, gap or eventual-grant premise.
module vec_fixed_stream_formal #(
    parameter int VLEN = 256,
    parameter int Lanes = VLEN == 512 ? vec_pkg::MulLanes512 : VLEN / 64,
    localparam int Bytes = VLEN / 8,
    localparam int Beat = Lanes * 8,
    localparam int Half = Bytes / Beat - 1,
    localparam int LaneBits = $clog2(VLEN / 64)
) (
    input logic clk,
    rst,
    offer,
    grant,
    yield_port,
    input logic [31:0] insn,
    input logic [1:0] width,
    rounding,
    input logic [2:0] grouping,
    input logic [15:0] length,
    restart,
    input logic [63:0] scalar,
    input logic [3:0][VLEN-1:0] rd
);
  `include "vec_stream_form.svh"
  wire idle, finishing, ready, we, sat;
  wire [3:0][4:0] ra;
  wire [4:0] wa;
  wire [Bytes-1:0] be;
  wire [VLEN-1:0] data;
  wire valid = offer && (idle || finishing || (ready && stream_form(insn, length, restart)));
  vec_int_exec #(
      .VLEN(VLEN),
      .MUL_LANES(Lanes),
      .STREAM_ISSUE(1)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(valid),
      .i_insn(insn),
      .i_sew(width),
      .i_lmul(grouping),
      .i_vl(length),
      .i_vstart(restart),
      .i_scalar(scalar),
      .i_vxrm(rounding),
      .i_pair_grant(grant),
      .i_pair_yield(yield_port),
      .o_idle(idle),
      .o_finishing(finishing),
      .o_stream_ready(ready),
      .o_raddr(ra),
      .i_rdata(rd),
      .o_we(we),
      .o_waddr(wa),
      .o_wbe(be),
      .o_wdata(data),
      .o_sat(sat)
  );

  // Match the instruction families directly. Include every restart,
  // empty bodies and even lengths above fractional LMUL capacity up to
  // the end of the register. No group alignment or alias restriction.
  function automatic logic fixed_form(input logic [31:0] word, input logic [1:0] sew);
    logic [5:0] op;
    logic [2:0] form;
    op   = word[31:26];
    form = word[14:12];
    if (form == 2 && op == 18) begin
      case (word[19:15])
        6, 7: return sew >= 1;
        4, 5: return sew >= 2;
        2, 3: return sew == 3;
        default: return 0;
      endcase
    end
    if (form == 2 || form == 6) return op >= 8 && op <= 11;
    if (form != 0 && form != 3 && form != 4) return 0;
    if (op >= 16 && op <= 19) return (form != 3 || op < 18) && (op[0] || !word[25]);
    // The eight-lane product stream has its own vsmul arithmetic check.
    if (op == 39) return Lanes != 8 && form != 3;
    if (op == 34 || op == 35) return form != 3;
    return op == 32 || op == 33 || op == 42 || op == 43 || (sew != 3 && (op == 46 || op == 47));
  endfunction
  function automatic logic [15:0] capacity(input logic [2:0] lm, input logic [1:0] sew);
    return (16'(Bytes) << (lm[2] ? 0 : lm[1:0])) >> sew;
  endfunction
  function automatic logic [63:0] splat(input logic [63:0] x, input logic [1:0] w);
    case (w)
      0: return {8{x[7:0]}};
      1: return {4{x[15:0]}};
      2: return {2{x[31:0]}};
      default: return x;
    endcase
  endfunction
  wire  drained = {dut.gm_read_q, dut.gm_valid_q, dut.red_read_q, dut.red_last_sr_q} == 0;
  // The idle output has its own register. Start only where it agrees with
  // the controller, as the executor's p_idle_decode checks in simulation.
  // The finishing output is decoded from the same idle state.
  wire  clean = (dut.state == 0) && drained && !dut.fx_valid_q && dut.fx_pipe_q == 0;
  wire  select_fx = fixed_form(insn, width) && length <= capacity(grouping, width);
  logic watch = 0;
  logic pre, done;
  logic [31:0] word;
  logic [1:0] sew, rm;
  logic [2:0] lm;
  logic [15:0] vl, start;
  logic [63:0] arg;
  wire [5:0] op = word[31:26];
  wire [2:0] form = word[14:12];
  wire frac = op == 39;
  wire clip = op == 46 || op == 47;
  wire scalar_form = form == 3 || form[2];
  wire [63:0] repeated = splat(arg, sew);
  wire [4:0] vd = word[11:7];
  wire [4:0] src_a = word[24:20];
  wire [4:0] src_b = word[19:15];
  wire extend_op = op == 18 && form == 2;
  wire [1:0] ratio = src_b >= 6 ? 1 : src_b >= 4 ? 2 : 3;
  wire carry = op >= 16 && op <= 19 && !extend_op;
  wire mask_result = carry && op[0];
  wire [6:0] first_beat = 7'(start >> ($clog2(Bytes) - sew)) << Half;
  wire [6:0] last_beat = 7'((vl - 16'd1) >> ($clog2(Beat) - sew));
  logic feed, first, wrote, overflow;
  logic [8:0] reads, ends;
  logic wb, final_beat;
  logic [6:0] beat;
  wire last = beat == last_beat;
  wire [3:0] tap = frac ? 4'd8 : 4'd4;
  logic [VLEN-1:0] mask_q;
  logic [6:0] idx[10];
  logic [1:0] initial_read;
  logic [Beat-1:0] cin, act, bytes, active_q, enables[3:9];
  logic [4:0] addr_q;
  logic [Bytes-1:0] en_q;
  logic [VLEN-1:0] data_q;
  wire [VLEN-1:0] mask = initial_read[1] ? rd[3] : mask_q;
  wire [15:0] base = 16'(idx[1]) << ($clog2(Beat) - sew);
  wire [4:0] dest = vd + 5'(idx[9] >> Half);
  wire upper = Half && idx[9][0];
  wire [Beat-1:0] expected_be = enables[9];

  // A register read at beat k returns two clocks later. For each
  // element, use the architectural mask index and the accepted interval.
  always_comb begin
    for (int e = 0; e < Beat; e++) begin
      logic [15:0] number;
      number = base + 16'(e);
      cin[e] = carry && !word[25] && mask[$clog2(VLEN)'(number)];
      act[e] = (e << sew) < Beat && number >= start && number < vl &&
          (carry || word[25] || mask[$clog2(VLEN)'(number)]);
    end
    for (int b = 0; b < Beat; b++) bytes[b] = active_q[b>>sew];
  end

  // Model one mask bit per destination element, in absolute element
  // order. Snapshot old vd before any update. At read age three, take
  // the extra arithmetic bit from the last byte of each element. The
  // arithmetic check proves those bits for every possible input beat.
  logic [VLEN-1:0] merged, touched;
  logic [Bytes-1:0] dirty;
  logic snapshot;
  wire [15:0] base2 = 16'(idx[2]) << ($clog2(Beat) - sew);
  always @(posedge clk) begin
    touched <= VLEN'(active_q) << base2;
    if (rst || valid) snapshot <= 0;
    else if (reads[1] && initial_read[1]) begin
      snapshot <= 1;
      merged <= rd[2];
      dirty <= 0;
    end else if (reads[3]) begin
      for (int n = 0; n < VLEN; n++) begin
        if (touched[n]) begin
          merged[n]  <= dut.fx_hi_mid_q[(((n+1)<<sew)-1)%Beat];
          dirty[n/8] <= 1;
        end
      end
    end
  end
  always_comb
    if (watch && mask_result) begin
      if (feed && !first) assert (snapshot || |(reads[1:0] & initial_read));
      if (reads[0] && !initial_read[0]) assert (snapshot || (reads[1] && initial_read[1]));
      if (reads[1] && !initial_read[1]) assert (snapshot);
      if (|reads[4:2] || wb) assert (snapshot);
      if (snapshot) assert (dut.cm_data_q == merged && dut.cm_be_q == dirty);
      for (int k = 0; k <= 2; k++) if (reads[k]) assert (idx[k] < (VLEN / Beat));
      if (reads[2]) assert ((active_q >> (Beat >> sew)) == 0);
      if (reads[2]) assert ({dut.cm_group_q, dut.cm_low_q} == $clog2(VLEN)'(base2));
      if (reads[3]) assert (VLEN'(dut.cm_select_q) << (dut.cm_group_ex_q * Beat) == touched);
    end

  // The last read is followed by seven clocks to the registered write,
  // eleven for vsmul. A masked beat consumes the same slot. The monitor
  // stays armed through idle and can restart on the last write itself.
  logic [1:0][VLEN-1:0] previous;
  always @(posedge clk) begin
    if (rst || valid) begin
      watch <= !rst && valid && (idle || finishing) && clean && select_fx;
      pre <= 1;
      done <= 0;
      {word, sew, rm, lm, vl, start} <= {insn, width, rounding, grouping, length, restart};
      arg <= scalar;
      if (insn[14:12] == 3)
        arg <= {{59{(insn[31:26] inside {16, 17, 32, 33}) && insn[19]}}, insn[19:15]};
      feed <= 0;
      reads <= 0;
      ends <= 0;
      wb <= 0;
      wrote <= 0;
      overflow <= 0;
    end else begin
      pre <= 0;
      if (pre) begin
        done  <= start >= vl;
        feed  <= start < vl;
        beat  <= first_beat;
        first <= 1;
      end else if (feed) begin
        feed  <= !last;
        beat  <= beat + 7'd1;
        first <= 0;
      end
      if (wb && final_beat) done <= 1;
      reads <= {reads[7:5], reads[4] && frac, reads[3:0], feed};
      ends <= {ends[7:0], feed && last};
      wb <= reads[tap];
      final_beat <= ends[tap];
      wrote <= wb && (mask_result ? final_beat : extend_op || (|expected_be));
      overflow <= wb && (|(expected_be & dut.fx_sat));
    end
    previous <= rd[1:0];
    initial_read <= {initial_read[0], first};
    if (reads[1] && initial_read[1]) mask_q <= rd[3];
    idx[0] <= beat;
    for (int k = 1; k <= 8; k++) idx[k] <= idx[k-1];
    idx[9] <= idx[tap];
    active_q <= act;
    enables[3] <= bytes;
    for (int k = 4; k <= 8; k++) enables[k] <= enables[k-1];
    enables[9] <= enables[tap];
    addr_q <= mask_result ? vd : dest;
    en_q <= mask_result ? dirty : Bytes'(expected_be) << (upper ? Beat : 0);
    data_q <= mask_result ? merged : {(1 + Half) {dut.fx_result}};
  end

  // The second half uses the preceding response, except that narrowing
  // always takes the next complete pair of source beats.
  wire odd = Half && idx[1][0];
  wire [8*Beat-1:0] a = odd ? previous[0][VLEN-1-:8*Beat] : rd[0][8*Beat-1:0];
  wire [8*Beat-1:0] b = scalar_form ? {Lanes{repeated}} :
      odd ? previous[1][VLEN-1-:8*Beat] : rd[1][8*Beat-1:0];
  wire [16*Beat-1:0] wide = Half ? (16 * Beat)'(rd[0]) : {rd[2], rd[0]};

  // Check ownership even for the fractional form in the product stream.
  always_comb begin
    if (dut.fractional) begin
      assert (dut.grp_mul_op == (Lanes == 8));
      assert (dut.fx_op == (Lanes != 8));
    end
    assert (!(dut.fx_op && dut.grp_mul_op));
    if (watch) begin
      assert (fixed_form(word, sew) && vl <= capacity(lm, sew));
      assert ({dut.insn_q,dut.sew_q,dut.rm_q,dut.lmul_q,dut.vl_q,dut.vstart_q,dut.scalar_q} ==
              {word,sew,rm,lm,vl,start,arg});
      assert (dut.fx_op && dut.fractional == frac && dut.narrow == clip);
      assert (dut.fx_aw_q == sew + 2'(clip));
      assert (dut.extend_op == extend_op && dut.carry_op == carry && dut.carry_mask == mask_result);
      if (carry || extend_op) assert (!sat && dut.fx_sat == 0);
      assert (drained && !ready && !dut.o_final_read);
      assert (dut.state == (pre ? 1 : done ? 0 : feed ? 37 : 38));
      assert (dut.fx_read == feed && dut.fx_pipe_q == reads && dut.fx_valid_q == wb);
      assert (we == wrote && sat == overflow && (!sat || we));
      assert (idle == (done && !wrote) && finishing == (done && wrote));
      if (pre) assert (!done && !feed && !wrote && dut.rd_first_q);
      assert (ra[3] == 0);
      if (pre || done) assert (reads == 0 && !wb && !feed);
      if (!pre && !feed && !done) assert (|(reads & ends) || (wb && final_beat));
      if (feed) begin
        assert (beat <= last_beat && last_beat <= 15 && dut.rd_last_q == last_beat);
        assert (dut.rd_beat_q == beat && dut.rd_first_q == first);
        if (extend_op)
          assert (ra[0] == 5'(src_a + ((beat >> Half) >> ratio)));
          else assert (ra[0] == 5'(src_a + (clip ? (beat << (1 - Half)) : (beat >> Half))));
        if (mask_result) assert (ra[2] == vd);
        assert (ra[1] == 5'(src_b + (beat >> Half)) && ra[3] == 0);
        if (clip && !Half) assert (ra[2] == ra[0] + 5'd1);
        if (Half && beat[0]) assert (reads[0] && !idx[0][0]);
      end
      if (Half && reads[0] && idx[0][0]) assert (reads[1] && !idx[1][0]);
      if (reads[0]) begin
        if (extend_op) assert (dut.ext_slot_q == (3 + Half)'(idx[0]));
        assert (dut.r1_q.first == initial_read[0] && dut.r1_q.last == ends[0]);
        assert (dut.r1_q.vd == vd + 5'(idx[0] >> Half));
        assert (dut.r1_q.lane == LaneBits'(Half && idx[0][0]));
        assert (!dut.r1_q.wide && dut.r1_q.sew == sew);
        assert (dut.r1_q.base == 16'(idx[0]) << ($clog2(Beat) - sew));
        assert ({dut.r1_q.start, dut.r1_q.vl, dut.r1_q.vm} == {start, vl, word[25] || carry});
        assert (dut.r1_q.scalar_b == scalar_form && dut.r1_q.scalar == repeated);
        if (frac)
          assert (!dut.r1_q.swap_ac && !dut.r1_q.swap_ab && dut.r1_q.mul_op == vec_pkg::VM_MULH);
      end
      if (reads[1]) begin
        assert (dut.ex_q.first == initial_read[1] && dut.ex_q.last == ends[1]);
        assert (dut.ex_q.vd == vd + 5'(idx[1] >> Half));
        assert (dut.ex_q.lane == LaneBits'(Half && idx[1][0]));
        assert (!dut.ex_q.wide && dut.ex_q.sew == sew);
        assert (dut.ex_q.base == 16'(idx[1]) << ($clog2(Beat) - sew));
        assert ({dut.ex_q.start, dut.ex_q.vl, dut.ex_q.vm} == {start, vl, word[25] || carry});
        assert (dut.ex_q.scalar_b == scalar_form && dut.ex_q.scalar == repeated);
        if (frac)
          assert (!dut.ex_q.swap_ac && !dut.ex_q.swap_ab && dut.ex_q.mul_op == vec_pkg::VM_MULH);
      end
      if (reads[1]) begin
        if (odd) assert (dut.regs_q[1:0] == previous);
        assert (dut.beat_b == b && dut.fx_cin == cin);
        if (extend_op) begin
          assert (dut.ext_slot_ex_q == (3 + Half)'(idx[1]));
          assert (dut.operands[0] == (odd ? previous[0] : rd[0]));
        end
        if (clip)
          assert (dut.fx_src == wide);
          else assert (dut.beat_a == a && dut.fx_src[8*Beat-1:0] == a);
        if (!initial_read[1]) assert (dut.mask0_q == mask_q);
      end
      if (reads[0] && !initial_read[0])
        assert ((reads[1] && initial_read[1]) || dut.mask0_q == mask_q);
      if (feed && !first) assert ((|(reads[1:0] & initial_read)) || dut.mask0_q == mask_q);
      if (reads[2]) assert (dut.act_q == active_q);
      if (!frac) assert (!reads[8:5]);
      for (int k = 2; k <= 8; k++)
      if (reads[k]) begin
        assert (dut.fx_last_pipe_q[k-2] == ends[k]);
        assert (!dut.gm_tag_q[k-2][LaneBits+9]);
        assert (dut.gm_tag_q[k-2][LaneBits+:7] == {sew, 5'(vd + (idx[k] >> Half))});
        assert (dut.gm_tag_q[k-2][0] == (Half && idx[k][0]));
      end
      for (int k = 3; k <= 8; k++) if (reads[k]) assert (dut.be_q[k-2] == enables[k]);
      for (int k = 0; k <= 8; k++)
      if (reads[k] && ends[k]) assert (!feed && (reads & ((9'd1 << k) - 9'd1)) == 0);
      if (wb) begin
        assert (dut.fx_vd_q == dest && dut.fx_upper_q == upper);
        assert (dut.fx_be_q == expected_be && dut.fx_last_q == final_beat);
        if (final_beat) assert (!feed && reads == 0);
      end
      if (wrote)
        assert (wa == addr_q && be == en_q && (extend_op || mask_result || |en_q) &&
                         data == data_q);
    end
  end
  always_comb
    if (watch) begin
      assert (dut.u_mul.i_valid == (frac && reads[1]));
      if (frac && reads[1]) begin
        assert (dut.u_mul.i_op == vec_pkg::VM_MULH && dut.u_mul.i_sew == sew);
        assert (dut.u_mul.i_x == a[63:0] && dut.u_mul.i_y == b[63:0]);
      end
      assert (dut.u_mul.i_rst == rst);
      assert (dut.fx_products[127:0] == dut.u_mul.o_wide);
    end
  for (genvar l = 1; l < Lanes; l++) begin : g_mul
    always_comb
      if (watch) begin
        assert (dut.gen_mul[l].u_mul.i_valid == (frac && reads[1]));
        if (frac && reads[1]) begin
          assert (dut.gen_mul[l].u_mul.i_op == vec_pkg::VM_MULH);
          assert (dut.gen_mul[l].u_mul.i_sew == sew);
          assert (dut.gen_mul[l].u_mul.i_x == a[64*l+:64]);
          assert (dut.gen_mul[l].u_mul.i_y == b[64*l+:64]);
        end
        assert (dut.gen_mul[l].u_mul.i_rst == rst);
        assert (dut.fx_products[128*l+:128] == dut.gen_mul[l].u_mul.o_wide);
      end
  end
endmodule
