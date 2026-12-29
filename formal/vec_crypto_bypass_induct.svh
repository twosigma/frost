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

// verilog_syntax: parse-as-module-body

// Inductive invariant for vec_crypto_bypass_formal (two dependent crypto
// retirements through the production VIQ and vec_crypto_exec). Included
// inside g_products when !COVER_MODE; uses pure assertions only.

localparam int unsigned IndLanes = VLEN / 64;
localparam int unsigned IndLaneBits = $clog2(IndLanes);
localparam int unsigned IndBypW = (VLEN == 128) ? 128 : 256;

function automatic logic [255:0] ind_slice_pipe(input logic [VLEN-1:0] word_s,
                                                input logic [IndLaneBits-1:0] ln);
  if (VLEN > 128) ind_slice_pipe = 256'(word_s >> (256 * (int'(ln) >> 2)));
  else ind_slice_pipe = 256'(word_s);
endfunction

function automatic logic [4:0] ind_tag_off(input logic [7:0] m);
  if (VLEN == 128) ind_tag_off = 5'(m);
  else ind_tag_off = 5'(m >> (IndLaneBits - 2));
endfunction

function automatic logic [8:0] ind_bitpos(input logic [7:0] m);
  if (VLEN == 512) ind_bitpos = {m[0], 8'd0};
  else ind_bitpos = 9'd0;
endfunction

function automatic logic ind_lane_cover(input logic [8:0] pos_s, input logic [3:0] act_s,
                                        input logic [2:0] lane_idx, input logic c_split);
  if (c_split) ind_lane_cover = 1'b1;
  else if (VLEN == 128) ind_lane_cover = act_s[lane_idx[0]];
  else ind_lane_cover = (pos_s[8] == lane_idx[2]) && act_s[lane_idx[1:0]];
endfunction

function automatic logic [63:0] ind_lane_slice(input logic [255:0] val_s,
                                               input logic [2:0] lane_idx, input logic c_split);
  if (VLEN == 128 || c_split) ind_lane_slice = lane_idx[0] ? val_s[127:64] : val_s[63:0];
  else ind_lane_slice = val_s[64*lane_idx[1:0]+:64];
endfunction

function automatic logic [31:0] ind_aligned_mask(input logic [4:0] reg_base,
                                                 input logic [1:0] log2_n);
  case (log2_n)
    2'd0: ind_aligned_mask = 32'h0000_0001 << reg_base;
    2'd1: ind_aligned_mask = 32'h0000_0003 << {reg_base[4:1], 1'b0};
    2'd2: ind_aligned_mask = 32'h0000_000f << {reg_base[4:2], 2'b0};
    default: ind_aligned_mask = 32'h0000_00ff << {reg_base[4:3], 3'b0};
  endcase
endfunction

localparam int unsigned IndClassW = riscv_pkg::zvvm_compute_enabled(1'b1, VLEN) ? 4 : 3;
localparam logic [IndClassW-1:0] IndCrypto = 4;
function automatic logic [16+IndClassW:0] ind_meta(input logic [31:0] insn, input logic [1:0] lm,
                                                   input logic [2:0] k, input logic rev,
                                                   input logic msk);
  logic c_carry, c_bcast, c_has_vs1;
  c_carry = k == 3'd2;
  c_bcast = k == 3'd4;
  c_has_vs1 = (k == 3'd1) || (k == 3'd3) || (k == 3'd6) || (c_carry && !rev);
  ind_meta = {
    insn[24:20], insn[19:15], IndCrypto, c_carry && msk, 1'b1, c_bcast ? 2'd0 : lm, c_has_vs1, lm
  };
endfunction

function automatic logic [31:0] ind_wr_mask(input logic [31:0] insn, input logic [1:0] lm);
  ind_wr_mask = ind_aligned_mask(insn[11:7], lm);
endfunction

function automatic logic [31:0] ind_rd_mask(input logic [31:0] insn, input logic [1:0] lm,
                                            input logic [2:0] k, input logic rev, input logic msk);
  logic c_carry, c_bcast, c_has_vs1;
  c_carry = k == 3'd2;
  c_bcast = k == 3'd4;
  c_has_vs1 = (k == 3'd1) || (k == 3'd3) || (k == 3'd6) || (c_carry && !rev);
  ind_rd_mask = ind_aligned_mask(insn[24:20], c_bcast ? 2'd0 : lm) |
      (c_has_vs1 ? ind_aligned_mask(insn[19:15], lm) : 32'd0) | {31'd0, c_carry && msk};
endfunction

// Stream eligibility of the queued descriptors. The harness issues from
// vstart 0 with a nonzero vl, so only a masked carry op is non-streamable.
wire ind_streamable = !carry || !masked;
wire ind_aes = kind == 3'd0 || broadcast || kind == 3'd5;
wire ind_s4 = !split;
wire [7:0] ind_expire = ind_aes ? 8'd13 : 8'd15;
wire [7:0] ind_crypto_desc = {ind_streamable, carry, wide, broadcast, nodest, 1'b0, lmul};
wire [15:0] ind_vl_m1 = vl - 16'd1;
wire [15:0] ind_step = dual ? 16'd8 :
    ((carry && (VLEN >= 256)) || (!carry && !split)) ? 16'd4 : 16'd2;
wire [15:0] ind_last_idx = carry ?
    ((VLEN >= 256) ? {ind_vl_m1[15:2], 2'b00} : {ind_vl_m1[15:1], 1'b0}) :
    dual ? {ind_vl_m1[15:3], 3'b000} : (vl - ind_step);
wire [7:0] ind_n_reads = carry ?
    ((VLEN >= 256) ? 8'((vl + 16'd3) >> 2) : 8'((vl + 16'd1) >> 1)) :
    dual ? 8'((vl + 16'd7) >> 3) : split ? 8'(vl >> 1) : 8'(vl >> 2);
wire [7:0] ind_read_cyc = split ? ((ind_n_reads << 1) - 8'd1) : ind_n_reads;
wire [7:0] ind_drain_cyc = split ? 8'd10 : 8'd8;

wire [31:0] w_wr = ind_wr_mask(word, lmul);
wire [31:0] w_rd = ind_rd_mask(word, lmul, kind, reverse, masked);
wire [31:0] w_rw = w_rd | w_wr;
wire [31:0] c_wr = ind_wr_mask(consumer, lmul);
wire [31:0] c_rd = ind_rd_mask(consumer, lmul, kind, reverse, masked);
wire [31:0] c_rw = c_rd | c_wr;

// Expected remaining cycles in dut (READ or DRAIN).
logic [7:0] ind_rem_dut;
always_comb begin
  ind_rem_dut = 8'd0;
  if (dut.state == 2'd1) begin
    if (split) begin
      ind_rem_dut = 8'(((ind_last_idx - dut.idx_q) >> 1) << 1) + 8'd1 + 8'(dut.pause_q) +
          ind_drain_cyc;
    end else begin
      ind_rem_dut = (dual ? 8'((ind_last_idx - dut.idx_q) >> 3) :
                     (carry && VLEN == 128) ? 8'((ind_last_idx - dut.idx_q) >> 1) :
                     8'((ind_last_idx - dut.idx_q) >> 2)) + 8'd1 + ind_drain_cyc;
    end
  end else if (dut.state == 2'd2) begin
    for (int d = 0; d < 10; d++) begin
      if (dut.last_q[d]) ind_rem_dut = ind_drain_cyc - 8'(d);
    end
  end
end

wire [255:0] ind_older = 256'(dut.older_q);
wire [255:0] ind_prev = 256'(dut.prev_q);
wire [255:0] ind_wdata = 256'(data[BypW-1:0]);
wire [255:0] ind_s4al = 256'(dut.s4_align_q);
wire [255:0] ind_ar = 256'(dut.aes_align_q);
wire [255:0] ind_mid = 256'(dut.aes_mid_q);
wire [255:0] ind_early = 256'(g_products.ar);
wire [255:0] ind_raw = 256'(aes);
wire [255:0] ind_gr = 256'(g_products.gr);
wire [255:0] ind_eg = sha ? g_products.sr : kind == 3'd1 ? ind_gr : ind_ar;
wire [255:0] ind_cr = 256'(g_products.cr);

always_comb begin
  logic [3:0] exp_tail;
  logic [4:0] exp_off;
  logic [7:0] ti, m1, m2, t0, m0, t1, m1_s;
  logic is1, is2, is2_0, is2_1;
  logic [3:0] is1_ir, is2_ir;
  logic [4:0] exp_bp_sel, exp_bp_l1_sel, exp_bp_hi_sel, exp_bp_l3_sel;
  logic [2:0] port_hit;
  logic [255:0] p0, p1, p2, r0, r1, r2;
  exp_tail = 4'd0;
  exp_off = 5'd0;
  ti = 8'd0;
  m1 = 8'd0;
  m2 = 8'd0;
  t0 = 8'd0;
  m0 = 8'd0;
  t1 = 8'd0;
  m1_s = 8'd0;
  is1 = 1'b0;
  is2 = 1'b0;
  is1_ir = 4'd0;
  is2_ir = 4'd0;
  is2_0 = 1'b0;
  is2_1 = 1'b0;
  exp_bp_sel = 5'd0;
  exp_bp_l1_sel = 5'd0;
  exp_bp_hi_sel = 5'd0;
  exp_bp_l3_sel = 5'd0;
  port_hit = 3'd0;
  p0 = 256'd0;
  p1 = 256'd0;
  p2 = 256'd0;
  r0 = 256'd0;
  r1 = 256'd0;
  r2 = 256'd0;
  assert (cycle <= 8'd200);
  if (!rst) begin
    // 1. Transaction constants and issue counts.
    assert (kind <= 3'd6 && gap <= 5'd14);
    assert (vl > 16'd0 && vl <= ((16'(VLEN) << lmul) >> (wide ? 6 : 5)));
    assert (carry || vl[1:0] == 2'd0);
    assert (issued <= 2'd2);
    if (cycle <= 8'd7) assert (issued == 2'd0);
    if (cycle >= 8'd8) assert (issued >= 2'd1 && first_cycle == 8'd7);
    if (issued == 2'd2) begin
      assert (separation >= (key_hazard ? 8'd10 :
              (carry && masked) ? (ind_read_cyc + ind_drain_cyc + 8'd1) :
              split ? 8'd8 : (waw_only || ind_aes) ? 8'd2 : 8'd4));
      // A key may name any register in the older group. It cannot use
      // element forwarding and must wait for the last beat to drain.
      assert (separation >= ((key_hazard || (carry && masked)) ?
              (ind_read_cyc + ind_drain_cyc + 8'd1) :
              split ? (ind_read_cyc + 8'd1) : ind_read_cyc));
      assert (separation <= 8'd1 + ind_read_cyc + ind_drain_cyc + 8'd14);
      assert ({1'b0, 8'd8} + {1'b0, separation} <= {1'b0, cycle});
      if (idle) assert (cycle >= 8'd8 + separation + ind_read_cyc + ind_drain_cyc);
    end

    // 2. Inactive VIQ units remain quiescent.
    assert (!viq.pair_fp_q && !viq.dot_owned_q);
    assert (viq.is_vmem_q == '0);
    assert (viq.arith_may_issue);
    assert (!viq.vmem_desc_valid_q && !viq.vmem_tail_valid_q && !viq.waiting_group_clear_q);
    assert (!viq.vmu_busy_q && !viq.vmu_hazard_q && !viq.hz_cmd_q);
    assert (viq.hz_load_kept_q == 2'b00 && viq.hz_store_kept_q == 2'b00);
    assert (!viq.vhead_cdb_done_q && !viq.flush_spec_d1_q);
    assert (!viq.alloc_q_2_valid && viq.active_stream_q == '0 && !viq.stream_clear_q);
    assert (!viq.pair_fp_q && !viq.dot_owned_q && !viq.allow_join_q && !viq.allow_peer_q);

    // 3. VIQ allocation, commit staging and queue contents.
    assert (viq.alloc_q_valid == (cycle == 8'd2 || cycle == 8'd3));
    if (cycle == 8'd2) begin
      assert (viq.alloc_q_tag == 5'd1 && viq.alloc_q_is_varith && !viq.alloc_q_is_vtox &&
              !viq.alloc_q_is_vload && !viq.alloc_q_is_vcfg &&
              viq.alloc_q_insn == word && viq.alloc_q_vtype == vt);
    end
    if (cycle == 8'd3) begin
      assert (viq.alloc_q_tag == 5'd2 && viq.alloc_q_is_varith && !viq.alloc_q_is_vtox &&
              !viq.alloc_q_is_vload && !viq.alloc_q_is_vcfg &&
              viq.alloc_q_insn == consumer && viq.alloc_q_vtype == vt);
    end
    assert (viq.is_varith_q == ((cycle >= 8'd3 ? 32'h2 : 32'h0) | (cycle >= 8'd4 ? 32'h4 : 32'h0)));
    if (cycle >= 8'd2) assert (viq.insn_q[1] == word);
    if (cycle >= 8'd3) begin
      assert (viq.insn_q[2] == consumer);
      assert (viq.rob_vd_q[1] == word[11:7] && viq.rob_wlog2_q[1] == lmul &&
              viq.rob_meta_q[1] == ind_meta(
          word, lmul, kind, reverse, masked
      ));
    end
    if (cycle >= 8'd4) begin
      assert (viq.rob_vd_q[2] == consumer[11:7] && viq.rob_wlog2_q[2] == lmul &&
              viq.rob_meta_q[2] == ind_meta(consumer, lmul, kind, reverse, masked));
    end

    assert (viq.cpush_valid_q == (cycle == 8'd6 || cycle == (8'd7 + {3'd0, gap})));
    if (cycle == 8'd6) begin
      assert (viq.cpush_entry_q == {word, key, vl, vt, 16'd0, 2'd0, 3'd0});
      assert (viq.cpush_vd_q == word[11:7] && viq.cpush_wlog2_q == lmul &&
              viq.cpush_meta_q == ind_meta(
          word, lmul, kind, reverse, masked
      ));
    end else if (cycle == (8'd7 + {3'd0, gap})) begin
      assert (viq.cpush_entry_q == {consumer, key, vl, vt, 16'd0, 2'd0, 3'd0});
      assert (viq.cpush_vd_q == consumer[11:7] && viq.cpush_wlog2_q == lmul &&
              viq.cpush_meta_q == ind_meta(
          consumer, lmul, kind, reverse, masked
      ));
    end

    exp_tail = (cycle >= 8'd7 ? 4'd1 : 4'd0) + (cycle >= (8'd8 + {3'd0, gap}) ? 4'd1 : 4'd0);
    assert ({2'd0, issued} <= exp_tail);
    assert (viq.head_q == 3'(issued) && viq.tail_q == 3'(exp_tail));
    assert (viq.count_q == exp_tail - {2'd0, issued});
    assert (viq.issued_non_grp_q == (cycle == 8'd8 ||
            (issued == 2'd2 && cycle == (8'd8 + separation))));
    if (cycle >= 8'd7 && issued == 2'd0) begin
      assert (viq.viq_q[0] == {word, key, vl, vt, 16'd0, 2'd0, 3'd0});
      assert (viq.viq_class_q[0] == IndCrypto && viq.viq_crypto_q[0] == ind_crypto_desc);
      assert (viq.viq_rw_mask_q[0] == w_rw && viq.viq_wr_mask_q[0] == w_wr &&
              viq.viq_src_mask_q[0] == w_rd);
      assert (viq.head_rw_mask_q == w_rw && viq.head_wr_mask_q == w_wr &&
              viq.head_src_mask_q == w_rd);
    end
    if (cycle >= (8'd8 + {3'd0, gap}) && issued < 2'd2) begin
      assert (viq.viq_q[1] == {consumer, key, vl, vt, 16'd0, 2'd0, 3'd0});
      assert (viq.viq_class_q[1] == IndCrypto && viq.viq_crypto_q[1] == ind_crypto_desc);
      assert (viq.viq_rw_mask_q[1] == c_rw && viq.viq_wr_mask_q[1] == c_wr &&
              viq.viq_src_mask_q[1] == c_rd);
      if (issued == 2'd1)
        assert (viq.head_rw_mask_q == c_rw && viq.head_wr_mask_q == c_wr &&
                viq.head_src_mask_q == c_rd);
    end

    // 4. VIQ crypto hazard tracker and separation proof.
    assert (viq.crypto_slot_q == issued);
    assert (viq.crypto_left_q[2] == 3'd0 && viq.crypto_left_q[3] == 3'd0);
    if (issued == 2'd0) begin
      assert (viq.crypto_owner_q == '0 && viq.crypto_left_q[0] == 3'd0 &&
              viq.crypto_left_q[1] == 3'd0 && !viq.crypto_clear_q);
      assert (!viq.non_grp_busy_q);
      for (int i = 0; i < 10; i++) assert (viq.tail_wr_q[i] == 32'd0);
    end else begin
      assert (viq.crypto_vd_q[0] == 5'd16);
      // An instruction that cannot stream starts no countdown.
      assert (viq.crypto_left_q[0] ==
              (ind_streamable && cycle < ind_expire ? 3'(ind_expire - cycle) : 3'd0));
      if (issued == 2'd1) begin
        assert (viq.crypto_left_q[1] == 3'd0);
        if (!idle) begin
          assert (viq.crypto_owner_q == ind_crypto_desc);
          assert (viq.non_grp_wr_mask_q == ((dut.state == 2'd1 || !ind_streamable) ? w_wr : 32'd0));
          if (ind_streamable && dut.state == 2'd2) assert (viq.non_grp_rw_mask_q == 32'd0);
          if (split) begin
            for (int i = 0; i < 10; i++) begin
              assert (viq.tail_wr_q[i] == ((dut.state == 2'd2 && dut.last_q[i]) ? w_wr : 32'd0));
            end
          end else begin
            assert (viq.tail_wr_q[0] == 32'd0 && viq.tail_wr_q[1] == 32'd0);
            for (int i = 2; i < 10; i++) begin
              assert (viq.tail_wr_q[i] ==
                      ((ind_streamable && dut.state == 2'd2 && dut.last_q[i-2]) ? w_wr : 32'd0));
            end
          end
        end else begin
          assert (cycle >= 8'd8 + ind_read_cyc + ind_drain_cyc);
          assert (cycle <= (8'd8 + {3'd0, gap} >= 8'd8 + ind_read_cyc + ind_drain_cyc ?
                            8'd8 + {3'd0, gap} : 8'd8 + ind_read_cyc + ind_drain_cyc));
          for (int i = 0; i < 10; i++) assert (viq.tail_wr_q[i] == 32'd0);
          if (cycle == 8'd8 + ind_read_cyc + ind_drain_cyc) begin
            assert (viq.crypto_owner_q == ind_crypto_desc);
            assert (viq.non_grp_wr_mask_q == (ind_streamable ? 32'd0 : w_wr));
          end else begin
            assert (viq.crypto_owner_q == '0);
          end
        end
        if (viq.crypto_clear_q) begin
          assert (!key_hazard && (!carry || !masked));
          assert (cycle >= ((waw_only || ind_aes) ? 8'd9 : split ? 8'd15 : 8'd11));
          assert (cycle > 8'd8 + {3'd0, gap});
          assert (!idle || cycle == 8'd8 + ind_read_cyc + ind_drain_cyc);
        end
      end
    end

    // 5. dut FSM state, address generator and timing bound.
    assert (dut.state <= 2'd2);
    if (issued == 2'd0) begin
      assert (dut.state == 2'd0 && dut.last_q == '0);
      assert (dut.read_valid_q == '0 && dut.valid_q == '0 && !dut.write_valid_q &&
              dut.write_active_q == 4'b0000);
      assert (dut.split_q == '0);
      assert (token == '0 && token_ir == '0 && active == '0 && g_products.aligned == '0);
    end else begin
      assert (dut.insn_q == (issued == 2'd1 ? word : consumer));
      assert (dut.sew_q == vt[4:3]);
      assert (dut.last_idx_q == ind_last_idx);
      assert (dut.vstart_lo_q == 2'd0);
      assert (dut.vl_m1_lo_q == (carry ? ((VLEN >= 256) ? ind_vl_m1[1:0] : {1'b0, ind_vl_m1[0]}) :
              dual ? {ind_vl_m1[2], 1'b1} : ((VLEN >= 256) ? 2'd3 : 2'd1)));
      assert (dut.scalar_q == key);
      if (dut.state == 2'd1) begin
        assert (dut.idx_q <= ind_last_idx);
        assert (dual ? (dut.idx_q[2:0] == 3'd0) :
                (split || (carry && VLEN == 128)) ? !dut.idx_q[0] : dut.idx_q[1:0] == 2'd0);
        assert (dut.final_q == (dut.idx_q == ind_last_idx));
        assert (dut.first_q == (dut.idx_q == 16'd0 && !dut.pause_q));
        if (dut.idx_q == 16'd0) assert (!dut.pause_q);
        if (!split) assert (!dut.pause_q);
        exp_off = wide ? 5'(dut.idx_q >> IndLaneBits) : 5'(dut.idx_q >> (IndLaneBits + 1));
        assert (dut.raddr_q[0] == (broadcast ? (dut.first_q ? dut.insn_q[24:20] : 5'd0) :
                                   dut.insn_q[24:20] + exp_off));
        assert (dut.raddr_q[1] == dut.insn_q[19:15] + exp_off);
        assert (dut.raddr_q[2] == dut.insn_q[11:7] + exp_off);
        assert (dut.raddr_q[3] == 5'd0);
        assert (dut.last_q == 10'd0);
        if (split) begin
          assert (!(dut.read_valid_q[0] && dut.read_valid_q[1]));
          assert (dut.pause_q == dut.read_valid_q[0]);
          if (dut.pause_q) assert (!dut.first_q);
          if (dut.read_valid_q[0]) assert (dut.read0_q.high_half == !dut.idx_q[1]);
          if (dut.idx_q[1] && !dut.pause_q) begin
            assert (token[2:0] == 3'd0);
            assert (dut.read_valid_q == 2'b10 && !dut.read1_q.high_half);
          end else if (dut.idx_q[1] && dut.pause_q) begin
            assert (token[1:0] == 2'd0);
            assert (dut.read_valid_q == 2'b01 && !dut.read0_q.high_half);
          end else if (!dut.idx_q[1] && dut.pause_q) begin
            assert (token[0] && dut.read_valid_q == 2'b01 && dut.read0_q.high_half);
          end else begin
            assert (!token[0] && !dut.read_valid_q[0]);
            if (dut.idx_q == 16'd0 && (issued == 2'd1 || separation > ind_read_cyc + 8'd1))
              assert (!token[1] && dut.read_valid_q == 2'b00);
              else assert (token[1] && dut.read_valid_q == 2'b10 && dut.read1_q.high_half);
          end
        end
        // Timing exactness in READ.
        if (issued == 2'd1) begin
          assert ({1'b0, cycle} + {1'b0, ind_rem_dut} ==
                  {1'b0, 8'd8} + {1'b0, ind_read_cyc} + {1'b0, ind_drain_cyc});
        end else begin
          assert ({1'b0, cycle} + {1'b0, ind_rem_dut} ==
                  {1'b0, 8'd8} + {1'b0, separation} + {1'b0, ind_read_cyc} + {1'b0, ind_drain_cyc});
        end
      end else if (dut.state == 2'd2) begin
        assert ($onehot(dut.last_q) && (split ? dut.last_q != 10'd0 : dut.last_q[7:0] != 8'd0));
        assert (split ? 1'b1 : dut.last_q[9:8] == 2'd0);
        if (split) begin
          assert (!(dut.read_valid_q[0] && !dut.read0_q.high_half) &&
                  !(dut.read_valid_q[1] && !dut.read1_q.high_half));
        end
        for (int d = 0; d < 10; d++) begin
          if (dut.last_q[d]) begin
            assert (token[d]);
            for (int k = 0; k < d; k++) assert (!token[k]);
            if (d >= 1) assert (!dut.read_valid_q[0]);
            if (d >= 2) assert (!dut.read_valid_q[1]);
          end
        end
        if (issued == 2'd1) begin
          assert ({1'b0, cycle} + {1'b0, ind_rem_dut} ==
                  {1'b0, 8'd8} + {1'b0, ind_read_cyc} + {1'b0, ind_drain_cyc});
        end else begin
          assert ({1'b0, cycle} + {1'b0, ind_rem_dut} ==
                  {1'b0, 8'd8} + {1'b0, separation} + {1'b0, ind_read_cyc} + {1'b0, ind_drain_cyc});
        end
      end else begin
        // dut.state == IDLE
        if (split) begin
          assert (dut.last_q == 10'd0 && token == 10'd0 && token_ir == '0 && active == '0);
        end else begin
          assert (dut.last_q[7:0] == 8'd0 && $onehot0(dut.last_q[9:8]));
          assert (token[7:0] == 8'd0 && token_ir[7:0] == '0 && active[7:0] == '0);
        end
        assert (dut.read_valid_q == 2'd0 && dut.valid_q == 5'd0 && !dut.write_valid_q &&
                dut.write_active_q == 4'b0000);
        assert (dut.split_q == 2'd0);
      end
    end

    // 6. Pipeline valid / active / core / delay / writeback lockstep.
    assert (g_products.aligned == token[6:3]);
    assert (dut.valid_q == token[6:2]);
    assert (dut.aes_pipe_q == (ind_aes ? token[4:2] : 3'd0));
    assert (dut.ghash_pipe_q == (kind == 3'd1 ? token[4:2] : 3'd0));
    assert (dut.carry_pipe_q == (carry ? token[4:2] : 3'd0));
    assert (dut.sha_pipe_q == (sha ? token[4:2] : 3'd0));
    assert (dut.write_valid_q == ((|active[7]) || upper));
    assert (dut.write_active_q == (upper ? 4'b0011 : active[7]));
    assert (dut.split_q == (split ? token[8:7] : 2'd0));
    assert (dut.u_aes.s1_valid == (token[2] && ind_aes));
    assert (dut.aes_ready == (token[3] && ind_aes));
    assert (dut.aes_mid_valid_q == (token[4] && ind_aes));
    assert (dut.av == (token[5] && ind_aes));
    assert (dut.aes_valid_q == (token[6] && ind_aes));
    if (ind_aes && token[6]) assert (dut.s4_align_q == result[2][IndBypW-1:0]);
    assert (dut.u_ghash.g_valid_q == (kind == 3'd1 ? token[4:2] : 3'd0));
    assert (dut.gv == (token[5] && kind == 3'd1));
    assert (dut.gv_q == (token[6] && kind == 3'd1));
    if (kind == 3'd1 && token[6]) assert (dut.s4_align_q == result[2][IndBypW-1:0]);
    assert (dut.u_ghash.c_valid_q == (carry ? token[4:2] : 3'd0));
    assert (dut.cv == (token[5] && carry));
    assert (dut.cv4_q == (token[6] && carry));
    if (carry && token[6]) assert (dut.s4_align_q == result[2][IndBypW-1:0]);
    assert (dut.u_sha.s1_valid == (token[2] && sha));
    assert (dut.u_sha.s2_valid == (token[3] && sha));
    assert (dut.u_sha.s3_valid == (token[4] && sha));
    assert (dut.sv == (token[5] && sha));
    assert (dut.sv_q == (token[6] && sha));
    if (sha && token[6]) begin
      assert (dut.s4_align_q == result[2][IndBypW-1:0]);
      if (split) assert (dut.split_align_q == result[2][255:128]);
    end

    if (split) begin
      for (int i = 0; i < 9; i++) assert (!(token[i] && token[i+1]));
      for (int i = 0; i < 8; i++) assert (!(token[i] && token[i+2]));
      for (int i = 0; i < 7; i++) assert (!(token[i] && token[i+3]));
    end

    for (int i = 0; i < 10; i++) begin
      ti = cycle - 8'd1 - 8'(i);
      if (!split) begin
        is1 = (cycle > 8'(i)) && (ti >= 8'd8) && (ti < (8'd8 + ind_read_cyc));
        is2 = (issued == 2'd2) && (cycle > 8'(i)) && (ti >= (8'd8 + separation)) &&
              (ti < (8'd8 + separation + ind_read_cyc));
        m1 = ti - 8'd8;
        m2 = ti - (8'd8 + separation);
        if (carry) begin
          if (VLEN >= 256) begin
            for (int k = 0; k < 4; k++) begin
              is1_ir[k] = is1 && (((m1 + 8'd1) < ind_n_reads) || (2'(k) <= ind_vl_m1[1:0]));
              is2_ir[k] = is2 && (((m2 + 8'd1) < ind_n_reads) || (2'(k) <= ind_vl_m1[1:0]));
            end
          end else begin
            is1_ir = {2'b00, is1 && (((m1 + 8'd1) < ind_n_reads) || ind_vl_m1[0]), is1};
            is2_ir = {2'b00, is2 && (((m2 + 8'd1) < ind_n_reads) || ind_vl_m1[0]), is2};
          end
        end else if (dual) begin
          is1_ir = {{2{is1 && (((m1 + 8'd1) < ind_n_reads) || ind_vl_m1[2])}}, {2{is1}}};
          is2_ir = {{2{is2 && (((m2 + 8'd1) < ind_n_reads) || ind_vl_m1[2])}}, {2{is2}}};
        end else begin
          is1_ir = (VLEN >= 256) ? {4{is1}} : {2'b00, {2{is1}}};
          is2_ir = (VLEN >= 256) ? {4{is2}} : {2'b00, {2{is2}}};
        end
        assert (token[i] == (is1 || is2));
        assert (token_ir[i] == (is1_ir | is2_ir));
        if (is1) begin
          assert (tag[i] == 5'd16 + ind_tag_off(m1));
          assert (pos[i] == ind_bitpos(m1));
        end
        if (is2) begin
          assert (tag[i] == c_vd + ind_tag_off(m2));
          assert (pos[i] == ind_bitpos(m2));
        end
      end else begin
        is1 = (cycle > 8'(i)) && (ti >= 8'd8) && (ti < (8'd8 + ind_read_cyc)) &&
              (((ti - 8'd8) & 8'd3) == 8'd2);
        is2 = (issued == 2'd2) && (cycle > 8'(i)) && (ti >= (8'd8 + separation)) &&
              (ti < (8'd8 + separation + ind_read_cyc)) &&
              (((ti - (8'd8 + separation)) & 8'd3) == 8'd2);
        m1 = (ti - 8'd10) >> 2;
        m2 = (ti - (8'd10 + separation)) >> 2;
        assert (token[i] == (is1 || is2));
        assert (token_ir[i] == {2'b00, {2{token[i]}}});
        if (is1) assert (tag[i] == 5'd16 + 5'(m1 << 1) && pos[i] == 9'd0);
        if (is2) assert (tag[i] == c_vd + 5'(m2 << 1) && pos[i] == 9'd0);
      end
      if (|active[i]) assert (token[i]);
      assert ((active[i] & ~token_ir[i]) == 4'b0000);
      if (token[i]) begin
        if (!carry || !masked) assert (active[i] == token_ir[i]);
        if (is1) assert (tag[i] >= 5'd16 && tag[i] < 5'd24);
        if (is2) assert (tag[i] >= c_vd && {1'b0, tag[i]} < ({1'b0, c_vd} + 6'd8));
        assert ({1'b0, pos[i]} < 10'(VLEN));
        if (VLEN == 512)
          assert (pos[i][7:0] == 8'd0);
          else if (!split)
            assert (pos[i] == 9'd0);
            else assert (pos[i] == 9'd0 && !tag[i][0] && tag[i] <= 5'd22);
      end
    end

    if (!split) begin
      assert (dut.read_valid_q == token[1:0]);
      if (token[0]) begin
        t0 = cycle - 8'd1;
        is2_0 = (issued == 2'd2) && (t0 >= (8'd8 + separation));
        m0 = is2_0 ? (t0 - (8'd8 + separation)) : (t0 - 8'd8);
        assert (dut.read0_q.dest.addr == tag[0]);
        assert (dut.read0_q.dest.lane == IndLaneBits'(pos[0] >> 6));
        assert (dut.read0_q.dest.carry == carry && dut.read0_q.dest.wide == sha512 &&
                !dut.read0_q.dest.split && dut.read0_q.dest.dual == dual);
        assert (dut.read0_q.first == (m0 == 8'd0));
        assert (dut.read0_q.in_range == token_ir[0]);
        if (carry && masked) begin
          if (VLEN >= 256)
            assert (dut.read0_q.index == {m0[IndLaneBits:0], 2'b00});
            else assert (dut.read0_q.index == {m0[IndLaneBits+1:0], 1'b0});
        end
        assert (dut.read0_q.key == broadcast && dut.read0_q.masked == (carry && masked));
        assert (dut.read0_q.ghash == (kind == 3'd1) && (kind != 3'd1 || !dut.read0_q.gmul) &&
                dut.read0_q.sha == sha && (!carry || dut.read0_q.high == high) &&
                dut.read0_q.vx == (carry && reverse));
        if (ind_aes)
          assert (dut.read0_q.rnd == (kind == 3'd5 ? 4'd1 : 4'd2) &&
                  dut.read0_q.aes_op == (kind == 3'd5 ? vec_pkg::VA_KF1 : vec_pkg::VA_EM));
        if (sha) assert (dut.read0_q.sha_op == vec_pkg::VS_MS);
        assert (dut.scalar_pipe_q[0] == key);
      end
      if (token[1]) begin
        t1 = cycle - 8'd2;
        is2_1 = (issued == 2'd2) && (t1 >= (8'd8 + separation));
        m1_s = is2_1 ? (t1 - (8'd8 + separation)) : (t1 - 8'd8);
        assert (dut.read1_q.dest.addr == tag[1]);
        assert (dut.read1_q.dest.lane == IndLaneBits'(pos[1] >> 6));
        assert (dut.read1_q.dest.carry == carry && dut.read1_q.dest.wide == sha512 &&
                !dut.read1_q.dest.split && dut.read1_q.dest.dual == dual);
        assert (dut.read1_q.first == (m1_s == 8'd0));
        assert (dut.read1_q.in_range == token_ir[1]);
        if (carry && masked) begin
          if (VLEN >= 256)
            assert (dut.read1_q.index == {m1_s[IndLaneBits:0], 2'b00});
            else assert (dut.read1_q.index == {m1_s[IndLaneBits+1:0], 1'b0});
        end
        assert (dut.read1_q.key == broadcast && dut.read1_q.masked == (carry && masked));
        assert (dut.read1_q.ghash == (kind == 3'd1) && (kind != 3'd1 || !dut.read1_q.gmul) &&
                dut.read1_q.sha == sha && (!carry || dut.read1_q.high == high) &&
                dut.read1_q.vx == (carry && reverse));
        if (ind_aes)
          assert (dut.read1_q.rnd == (kind == 3'd5 ? 4'd1 : 4'd2) &&
                  dut.read1_q.aes_op == (kind == 3'd5 ? vec_pkg::VA_KF1 : vec_pkg::VA_EM));
        if (sha) assert (dut.read1_q.sha_op == vec_pkg::VS_MS);
        assert (dut.scalar_pipe_q[1] == key);
      end
    end else begin
      // Split SHA-512 (VLEN=128): low half and high half alternate with pause_q.
      assert (token[0] == (dut.read_valid_q[0] && dut.read0_q.high_half));
      assert (token[1] == (dut.read_valid_q[1] && dut.read1_q.high_half));
      assert (!(token[0] && token[1]));
      if (dut.read_valid_q[0]) begin
        assert (!dut.read0_q.dest.carry && dut.read0_q.dest.wide &&
                dut.read0_q.dest.split && !dut.read0_q.dest.dual);
        assert (!dut.read0_q.key && !dut.read0_q.masked && dut.read0_q.in_range == 4'b0011 &&
                !dut.read0_q.ghash && !dut.read0_q.gmul && dut.read0_q.sha &&
                dut.read0_q.sha_op == vec_pkg::VS_MS);
        if (dut.read0_q.high_half)
          assert (dut.read0_q.dest.addr == tag[0] + 5'd1 && dut.read0_q.dest.lane == '0 &&
                  pos[0] == 9'd0);
      end
      if (dut.read_valid_q[1]) begin
        assert (!dut.read1_q.dest.carry && dut.read1_q.dest.wide &&
                dut.read1_q.dest.split && !dut.read1_q.dest.dual);
        assert (!dut.read1_q.key && !dut.read1_q.masked && dut.read1_q.in_range == 4'b0011 &&
                !dut.read1_q.ghash && !dut.read1_q.gmul && dut.read1_q.sha &&
                dut.read1_q.sha_op == vec_pkg::VS_MS);
        if (dut.read1_q.high_half)
          assert (dut.read1_q.dest.addr == tag[1] + 5'd1 && dut.read1_q.dest.lane == '0 &&
                  pos[1] == 9'd0);
      end
    end

    if (token[1]) begin
      assert (dut.extract.dest.carry == carry && dut.extract.dest.wide == sha512 &&
              dut.extract.dest.split == split && dut.extract.dest.dual == dual);
      assert (dut.extract.in_range == token_ir[1]);
      assert (dut.extract.ghash == (kind == 3'd1) && (kind != 3'd1 || !dut.extract.gmul) &&
              dut.extract.sha == sha && (!carry || dut.extract.high == high));
      if (ind_aes)
        assert (dut.extract.rnd == (kind == 3'd5 ? 4'd1 : 4'd2) &&
                dut.extract.aes_op == (kind == 3'd5 ? vec_pkg::VA_KF1 : vec_pkg::VA_EM));
      if (sha) assert (dut.extract.sha_op == vec_pkg::VS_MS);
      if (carry) begin
        for (int k = 0; k < (VLEN >= 256 ? 4 : 2); k++) begin
          if (token_ir[1][k]) begin
            if (w_a_lo[1]) assert (dut.sha_input[0][64*k+:64] == sa[1][64*k+:64]);
            if (!reverse && w_b_lo[1]) assert (dut.sha_input[1][64*k+:64] == sb[1][64*k+:64]);
          end
        end
      end else if (sha) begin
        if (split) begin
          if (w_a_lo[1]) assert (dut.sha_input[0][127:0] == sa[1][127:0]);
          if (w_a_hi[1]) assert (dut.sha_input[0][255:128] == sa[1][255:128]);
          if (w_b_lo[1]) assert (dut.sha_input[1][127:0] == sb[1][127:0]);
          if (w_b_hi[1]) assert (dut.sha_input[1][255:128] == sb[1][255:128]);
          if (w_d_lo[1]) assert (dut.sha_input[2][127:0] == sd[1][127:0]);
          if (w_d_hi[1]) assert (dut.sha_input[2][255:128] == sd[1][255:128]);
        end else if (wide_256) begin
          if (w_a_lo[1]) assert (dut.sha_input[0][127:0] == sa[1][127:0]);
          if (w_b_lo[1]) assert (dut.sha_input[1][127:0] == sb[1][127:0]);
          if (w_d_lo[1]) assert (dut.sha_input[2][127:0] == sd[1][127:0]);
          if (token_ir[1][2]) begin
            if (w_a_lo[1]) assert (dut.sha_input[0][255:128] == sa[1][255:128]);
            if (w_b_lo[1]) assert (dut.sha_input[1][255:128] == sb[1][255:128]);
            if (w_d_lo[1]) assert (dut.sha_input[2][255:128] == sd[1][255:128]);
          end
        end else begin
          if (w_a_lo[1]) assert (dut.sha_input[0][127:0] == sa[1][127:0]);
          if (w_b_lo[1]) assert (dut.sha_input[1][127:0] == sb[1][127:0]);
          if (w_d_lo[1]) assert (dut.sha_input[2][127:0] == sd[1][127:0]);
        end
      end else begin
        if (!broadcast && w_a_lo[1]) assert (dut.sha_input[0][127:0] == sa[1][127:0]);
        if (!broadcast && w_a_lo[1] && dual && token_ir[1][2])
          assert (dut.sha_input[0][255:128] == sa[1][255:128]);
        if (kind != 3'd5 && w_d_lo[1]) assert (dut.sha_input[2][127:0] == sd[1][127:0]);
        if (kind != 3'd5 && w_d_lo[1] && dual && token_ir[1][2])
          assert (dut.sha_input[2][255:128] == sd[1][255:128]);
        if (kind == 3'd1 && w_b_lo[1]) assert (dut.sha_input[1][127:0] == sb[1][127:0]);
        if (kind == 3'd1 && w_b_lo[1] && dual && token_ir[1][2])
          assert (dut.sha_input[1][255:128] == sb[1][255:128]);
      end
    end

    for (int i = 0; i < 5; i++) begin
      if (token[2+i]) begin
        assert (dut.active_q[i] == active[2+i]);
        assert (dut.tag_q[i][3:0] == {carry, sha512, split, dual});
        assert (dut.tag_q[i][4+:IndLaneBits] == IndLaneBits'(pos[2+i] >> 6));
        assert (dut.tag_q[i][4+IndLaneBits+:5] == (split ? tag[2+i] + 5'd1 : tag[2+i]));
        if (split) assert (pos[2+i] == 9'd0 && tag[2+i] < 5'd31);
      end
    end

    // Substituted core payload delay alignment.
    if (ind_aes) begin
      if (token[2]) assert (aes_at3 == 256'(g_products.ar_delay[0]));
      if (token[3]) assert (aes_at4 == 256'(g_products.ar_delay[1]));
      if (token[4]) assert (result[0] == ind_mid);
      if (token[5]) assert (result[1] == ind_ar);
    end else if (kind == 3'd1) begin
      if (token[4]) assert (result[0][IndBypW-1:0] == g_products.gr_delay[0]);
      if (token[5]) assert (result[1][IndBypW-1:0] == g_products.gr_delay[1]);
    end else if (sha) begin
      if (token[4]) assert (result[0] == g_products.sr_delay[0]);
      if (token[5]) assert (result[1] == g_products.sr_delay[1]);
      if (token[6]) assert (result[2] == g_products.sr_delay[2]);
    end else begin
      if (token[3]) assert (cl1 == g_products.cr_delay[0]);
      if (token[4]) assert (result[0][IndBypW-1:0] == g_products.cr_delay[1]);
      if (token[5]) assert (result[1][IndBypW-1:0] == g_products.cr_delay[2]);
    end

    // Writeback / bypass registers alignment.
    if (we) begin
      assert (wa == expected_addr && be == enable);
      if (!(sha && (raw_a || raw_b))) assert (wa >= 5'd16);
      assert (dut.write_q.addr == expected_addr);
      assert (dut.write_q.split == split);
      if (!upper) begin
        assert (dut.write_q.carry == carry && dut.write_q.wide == sha512 &&
                dut.write_q.dual == dual);
        assert (dut.write_q.lane == IndLaneBits'(pos[7] >> 6));
      end else begin
        assert (dut.write_q.lane == '0);
      end
      if (!split && (|active[7])) begin
        assert (data[IndBypW-1:0] == result[3][IndBypW-1:0]);
      end
    end
    if (split && token[7]) begin
      assert (dut.split_addr_q == tag[7] + 5'd1 && dut.split_data_q == result[3][255:128]);
    end
    if (split && token[8]) begin
      assert (dut.split_delay_addr_q == tag[8] + 5'd1 && dut.split_delay_q == result[4][255:128]);
      assert (dut.prev_q == result[4][127:0]);
    end
    if (split && token[9]) begin
      assert (dut.older_q == result[5][127:0]);
    end
    if (!split) begin
      if (|active[8]) assert (dut.prev_q == result[4][IndBypW-1:0]);
      if (|active[9]) assert (dut.older_q == result[5][IndBypW-1:0]);
    end

    // Check the registered one-hot mux control independently of the
    // word data. The two-instruction stream has at most one match.
    if (dut.read_valid_q[1]) begin
      for (int p = 0; p < 3; p++) begin
        for (int w = 0; w < IndBypW / 64; w++) begin
          logic [4:0] hist;
          logic [6:0] hits;
          hist = w < 2 ? dut.bypass_q[1][p] : dut.bypass_hi_q[1][p];
          if (carry && w == 1) hist = dut.bypass_l1_q[1][p];
          if (carry && w == 3) hist = dut.bypass_l3_q[1][p];
          hits = {dut.aes_now_q[1][p][w/2], dut.aes_hit_q[1][p][w/2], hist};
          assert ($onehot0(hits));
          assert (dut.select_q[p][w] == {hits, !(|hits)});
        end
      end
    end
    if (split) begin
      for (int j = 0; j < 2; j++) begin
        if (dut.read_valid_q[j]) assert (dut.aes_now_q[j] == '0 && dut.aes_hit_q[j] == '0);
      end
    end

    // Pairwise disjointness across in-flight write stages and read-port bypass alignment.
    for (int i = 3; i <= 7; i++) begin
      for (int j = i + 1; j <= 7; j++) begin
        if (token[i] && token[j]) begin
          if (split)
            assert (tag[i] != tag[j]);
            else if (8'(j - i) != separation) assert (tag[i] != tag[j] || pos[i] != pos[j]);
        end
      end
    end
    if (split) begin
      for (int i = 3; i <= 9; i++)
      for (int j = i + 1; j <= 9; j++) if (token[i] && token[j]) assert (tag[i] != tag[j]);
    end
    if (dut.read_fire) begin
      if (!split) begin
        assert (addr[0] == (broadcast ? (dut.first_q ? bcast_r : 5'd0) : src_a));
        if (kind == 3'd1 || sha || (carry && !reverse)) assert (addr[1] == src_b);
        assert (addr[2] == dest);
        assert (dut.lane == IndLaneBits'(bitpos >> 6));
        for (int p = 0; p < 3; p++) begin
          assert (dut.aes_now[p] == ((ind_aes && tag[1] == addr[p] && pos[1] == bitpos) ?
                  {active[1][2], active[1][0]} : 2'd0));
          assert (dut.aes_hit[p] == ((ind_aes && tag[2] == addr[p] && pos[2] == bitpos) ?
                  {active[2][2], active[2][0]} : 2'd0));
        end
        if (token[2] && !ind_aes) begin
          if (!broadcast) assert (tag[2] != src_a || pos[2] != bitpos);
          if (kind == 3'd1 || sha || (carry && !reverse))
            assert (tag[2] != src_b || pos[2] != bitpos);
          if (!nodest) assert (tag[2] != dest || pos[2] != bitpos);
        end
        if (!broadcast) begin
          assert (
              (ind_s4 && active[3][0] && tag[3] == src_a && pos[3] == bitpos) == dut.bypass[0][4]);
          assert ((active[4][0] && tag[4] == src_a && pos[4] == bitpos) == dut.bypass[0][3]);
          assert ((active[5][0] && tag[5] == src_a && pos[5] == bitpos) == dut.bypass[0][2]);
          assert ((active[6][0] && tag[6] == src_a && pos[6] == bitpos) == dut.bypass[0][1]);
          assert ((active[7][0] && tag[7] == src_a && pos[7] == bitpos) == dut.bypass[0][0]);
          assert ((carry && active[3][1] && tag[3] == src_a && pos[3] == bitpos) ==
                  dut.bypass_l1[0][4]);
          assert ((carry && active[4][1] && tag[4] == src_a && pos[4] == bitpos) ==
                  dut.bypass_l1[0][3]);
          assert ((carry && active[5][1] && tag[5] == src_a && pos[5] == bitpos) ==
                  dut.bypass_l1[0][2]);
          assert ((carry && active[6][1] && tag[6] == src_a && pos[6] == bitpos) ==
                  dut.bypass_l1[0][1]);
          assert ((carry && active[7][1] && tag[7] == src_a && pos[7] == bitpos) ==
                  dut.bypass_l1[0][0]);
          assert ((wide_256 && ind_s4 && active[3][2] && tag[3] == src_a && pos[3] == bitpos) ==
                  dut.bypass_hi[0][4]);
          assert ((wide_256 && active[4][2] && tag[4] == src_a && pos[4] == bitpos) ==
                  dut.bypass_hi[0][3]);
          assert ((wide_256 && active[5][2] && tag[5] == src_a && pos[5] == bitpos) ==
                  dut.bypass_hi[0][2]);
          assert ((wide_256 && active[6][2] && tag[6] == src_a && pos[6] == bitpos) ==
                  dut.bypass_hi[0][1]);
          assert ((wide_256 && active[7][2] && tag[7] == src_a && pos[7] == bitpos) ==
                  dut.bypass_hi[0][0]);
          assert ((wide_256 && carry && active[3][3] && tag[3] == src_a && pos[3] == bitpos) ==
                  dut.bypass_l3[0][4]);
          assert ((wide_256 && carry && active[4][3] && tag[4] == src_a && pos[4] == bitpos) ==
                  dut.bypass_l3[0][3]);
          assert ((wide_256 && carry && active[5][3] && tag[5] == src_a && pos[5] == bitpos) ==
                  dut.bypass_l3[0][2]);
          assert ((wide_256 && carry && active[6][3] && tag[6] == src_a && pos[6] == bitpos) ==
                  dut.bypass_l3[0][1]);
          assert ((wide_256 && carry && active[7][3] && tag[7] == src_a && pos[7] == bitpos) ==
                  dut.bypass_l3[0][0]);
          if (w_a_lo_d) begin
            if (carry) begin
              assert (a[63:0] == (dut.bypass[0][0] ? result[3][63:0] :
                                  dut.bypass[0][1] ? result[2][63:0] :
                                  dut.bypass[0][2] ? result[1][63:0] :
                                  dut.bypass[0][3] ? result[0][63:0] :
                                  dut.bypass[0][4] ? value[63:0] :
                                  watch_phys[256*(int'(dut.lane)>>2)+:64]));
              if (ir_d[1])
                assert (a[127:64] == (dut.bypass_l1[0][0] ? result[3][127:64] :
                                      dut.bypass_l1[0][1] ? result[2][127:64] :
                                      dut.bypass_l1[0][2] ? result[1][127:64] :
                                      dut.bypass_l1[0][3] ? result[0][127:64] :
                                      dut.bypass_l1[0][4] ? value[127:64] :
                                      watch_phys[256*(int'(dut.lane)>>2)+64+:64]));
              if (wide_256 && ir_d[2])
                assert (a[191:128] == (dut.bypass_hi[0][0] ? result[3][191:128] :
                                       dut.bypass_hi[0][1] ? result[2][191:128] :
                                       dut.bypass_hi[0][2] ? result[1][191:128] :
                                       dut.bypass_hi[0][3] ? result[0][191:128] :
                                       dut.bypass_hi[0][4] ? value[191:128] :
                                       watch_phys[256*(int'(dut.lane)>>2)+128+:64]));
              if (wide_256 && ir_d[3])
                assert (a[255:192] == (dut.bypass_l3[0][0] ? result[3][255:192] :
                                       dut.bypass_l3[0][1] ? result[2][255:192] :
                                       dut.bypass_l3[0][2] ? result[1][255:192] :
                                       dut.bypass_l3[0][3] ? result[0][255:192] :
                                       dut.bypass_l3[0][4] ? value[255:192] :
                                       watch_phys[256*(int'(dut.lane)>>2)+192+:64]));
            end else if (wide_256) begin
              assert (a[127:0] == (dut.aes_now[0][0] ? ind_raw[127:0] :
                                   dut.aes_hit[0][0] ? aes_at3[127:0] :
                                   dut.bypass[0][0] ? result[3][127:0] :
                                   dut.bypass[0][1] ? result[2][127:0] :
                                   dut.bypass[0][2] ? result[1][127:0] :
                                   dut.bypass[0][3] ? result[0][127:0] :
                                   dut.bypass[0][4] ? value[127:0] :
                                   watch_phys[256*(int'(dut.lane)>>2)+:128]));
              if (ir_d[2])
                assert (a[255:128] == (dut.aes_now[0][1] ? ind_raw[255:128] :
                                   dut.aes_hit[0][1] ? aes_at3[255:128] :
                                   dut.bypass_hi[0][0] ? result[3][255:128] :
                                       dut.bypass_hi[0][1] ? result[2][255:128] :
                                       dut.bypass_hi[0][2] ? result[1][255:128] :
                                       dut.bypass_hi[0][3] ? result[0][255:128] :
                                       dut.bypass_hi[0][4] ? value[255:128] :
                                       watch_phys[256*(int'(dut.lane)>>2)+128+:128]));
            end else
              assert (a[127:0] == (dut.aes_now[0][0] ? ind_raw[127:0] :
                                   dut.aes_hit[0][0] ? aes_at3[127:0] :
                                   dut.bypass[0][0] ? result[3][127:0] :
                             dut.bypass[0][1] ? result[2][127:0] :
                             dut.bypass[0][2] ? result[1][127:0] :
                             dut.bypass[0][3] ? result[0][127:0] :
                             dut.bypass[0][4] ? value[127:0] :
                             watch_phys[127:0]));
          end
        end else begin
          assert (dut.bypass[0] == 5'b00000 && dut.bypass_l1[0] == 5'b00000 &&
                  dut.bypass_hi[0] == 5'b00000 && dut.bypass_l3[0] == 5'b00000);
          for (int s = 3; s <= 7; s++) if (token[s]) assert (tag[s] != bcast_r || pos[s] != 9'd0);
          if (dut.first_q && w_a_lo_d) assert (a[127:0] == watch_phys[127:0]);
        end
        if (kind == 3'd1 || sha || (carry && !reverse)) begin
          assert (
              (ind_s4 && active[3][0] && tag[3] == src_b && pos[3] == bitpos) == dut.bypass[1][4]);
          assert ((active[4][0] && tag[4] == src_b && pos[4] == bitpos) == dut.bypass[1][3]);
          assert ((active[5][0] && tag[5] == src_b && pos[5] == bitpos) == dut.bypass[1][2]);
          assert ((active[6][0] && tag[6] == src_b && pos[6] == bitpos) == dut.bypass[1][1]);
          assert ((active[7][0] && tag[7] == src_b && pos[7] == bitpos) == dut.bypass[1][0]);
          assert ((carry && active[3][1] && tag[3] == src_b && pos[3] == bitpos) ==
                  dut.bypass_l1[1][4]);
          assert ((carry && active[4][1] && tag[4] == src_b && pos[4] == bitpos) ==
                  dut.bypass_l1[1][3]);
          assert ((carry && active[5][1] && tag[5] == src_b && pos[5] == bitpos) ==
                  dut.bypass_l1[1][2]);
          assert ((carry && active[6][1] && tag[6] == src_b && pos[6] == bitpos) ==
                  dut.bypass_l1[1][1]);
          assert ((carry && active[7][1] && tag[7] == src_b && pos[7] == bitpos) ==
                  dut.bypass_l1[1][0]);
          assert ((wide_256 && ind_s4 && active[3][2] && tag[3] == src_b && pos[3] == bitpos) ==
                  dut.bypass_hi[1][4]);
          assert ((wide_256 && active[4][2] && tag[4] == src_b && pos[4] == bitpos) ==
                  dut.bypass_hi[1][3]);
          assert ((wide_256 && active[5][2] && tag[5] == src_b && pos[5] == bitpos) ==
                  dut.bypass_hi[1][2]);
          assert ((wide_256 && active[6][2] && tag[6] == src_b && pos[6] == bitpos) ==
                  dut.bypass_hi[1][1]);
          assert ((wide_256 && active[7][2] && tag[7] == src_b && pos[7] == bitpos) ==
                  dut.bypass_hi[1][0]);
          assert ((wide_256 && carry && active[3][3] && tag[3] == src_b && pos[3] == bitpos) ==
                  dut.bypass_l3[1][4]);
          assert ((wide_256 && carry && active[4][3] && tag[4] == src_b && pos[4] == bitpos) ==
                  dut.bypass_l3[1][3]);
          assert ((wide_256 && carry && active[5][3] && tag[5] == src_b && pos[5] == bitpos) ==
                  dut.bypass_l3[1][2]);
          assert ((wide_256 && carry && active[6][3] && tag[6] == src_b && pos[6] == bitpos) ==
                  dut.bypass_l3[1][1]);
          assert ((wide_256 && carry && active[7][3] && tag[7] == src_b && pos[7] == bitpos) ==
                  dut.bypass_l3[1][0]);
          if (w_b_lo_d) begin
            if (carry) begin
              assert (b[63:0] == (dut.bypass[1][0] ? result[3][63:0] :
                                  dut.bypass[1][1] ? result[2][63:0] :
                                  dut.bypass[1][2] ? result[1][63:0] :
                                  dut.bypass[1][3] ? result[0][63:0] :
                                  dut.bypass[1][4] ? value[63:0] :
                                  watch_phys[256*(int'(dut.lane)>>2)+:64]));
              if (ir_d[1])
                assert (b[127:64] == (dut.bypass_l1[1][0] ? result[3][127:64] :
                                      dut.bypass_l1[1][1] ? result[2][127:64] :
                                      dut.bypass_l1[1][2] ? result[1][127:64] :
                                      dut.bypass_l1[1][3] ? result[0][127:64] :
                                      dut.bypass_l1[1][4] ? value[127:64] :
                                      watch_phys[256*(int'(dut.lane)>>2)+64+:64]));
              if (wide_256 && ir_d[2])
                assert (b[191:128] == (dut.bypass_hi[1][0] ? result[3][191:128] :
                                       dut.bypass_hi[1][1] ? result[2][191:128] :
                                       dut.bypass_hi[1][2] ? result[1][191:128] :
                                       dut.bypass_hi[1][3] ? result[0][191:128] :
                                       dut.bypass_hi[1][4] ? value[191:128] :
                                       watch_phys[256*(int'(dut.lane)>>2)+128+:64]));
              if (wide_256 && ir_d[3])
                assert (b[255:192] == (dut.bypass_l3[1][0] ? result[3][255:192] :
                                       dut.bypass_l3[1][1] ? result[2][255:192] :
                                       dut.bypass_l3[1][2] ? result[1][255:192] :
                                       dut.bypass_l3[1][3] ? result[0][255:192] :
                                       dut.bypass_l3[1][4] ? value[255:192] :
                                       watch_phys[256*(int'(dut.lane)>>2)+192+:64]));
            end else if (wide_256) begin
              assert (b[127:0] == (dut.bypass[1][0] ? result[3][127:0] :
                                   dut.bypass[1][1] ? result[2][127:0] :
                                   dut.bypass[1][2] ? result[1][127:0] :
                                   dut.bypass[1][3] ? result[0][127:0] :
                                   dut.bypass[1][4] ? value[127:0] :
                                   watch_phys[256*(int'(dut.lane)>>2)+:128]));
              if (ir_d[2])
                assert (b[255:128] == (dut.bypass_hi[1][0] ? result[3][255:128] :
                                       dut.bypass_hi[1][1] ? result[2][255:128] :
                                       dut.bypass_hi[1][2] ? result[1][255:128] :
                                       dut.bypass_hi[1][3] ? result[0][255:128] :
                                       dut.bypass_hi[1][4] ? value[255:128] :
                                       watch_phys[256*(int'(dut.lane)>>2)+128+:128]));
            end else
              assert (b[127:0] == (dut.bypass[1][0] ? result[3][127:0] :
                             dut.bypass[1][1] ? result[2][127:0] :
                             dut.bypass[1][2] ? result[1][127:0] :
                             dut.bypass[1][3] ? result[0][127:0] :
                             dut.bypass[1][4] ? value[127:0] :
                             watch_phys[127:0]));
          end
        end else begin
          assert (dut.bypass[1] == 5'b00000 && dut.bypass_l1[1] == 5'b00000 &&
                  dut.bypass_hi[1] == 5'b00000 && dut.bypass_l3[1] == 5'b00000);
        end
        assert ((ind_s4 && active[3][0] && tag[3] == dest && pos[3] == bitpos) == dut.bypass[2][4]);
        assert ((active[4][0] && tag[4] == dest && pos[4] == bitpos) == dut.bypass[2][3]);
        assert ((active[5][0] && tag[5] == dest && pos[5] == bitpos) == dut.bypass[2][2]);
        assert ((active[6][0] && tag[6] == dest && pos[6] == bitpos) == dut.bypass[2][1]);
        assert ((active[7][0] && tag[7] == dest && pos[7] == bitpos) == dut.bypass[2][0]);
        assert ((carry && active[3][1] && tag[3] == dest && pos[3] == bitpos) ==
                dut.bypass_l1[2][4]);
        assert ((carry && active[4][1] && tag[4] == dest && pos[4] == bitpos) ==
                dut.bypass_l1[2][3]);
        assert ((carry && active[5][1] && tag[5] == dest && pos[5] == bitpos) ==
                dut.bypass_l1[2][2]);
        assert ((carry && active[6][1] && tag[6] == dest && pos[6] == bitpos) ==
                dut.bypass_l1[2][1]);
        assert ((carry && active[7][1] && tag[7] == dest && pos[7] == bitpos) ==
                dut.bypass_l1[2][0]);
        assert ((wide_256 && ind_s4 && active[3][2] && tag[3] == dest && pos[3] == bitpos) ==
                dut.bypass_hi[2][4]);
        assert ((wide_256 && active[4][2] && tag[4] == dest && pos[4] == bitpos) ==
                dut.bypass_hi[2][3]);
        assert ((wide_256 && active[5][2] && tag[5] == dest && pos[5] == bitpos) ==
                dut.bypass_hi[2][2]);
        assert ((wide_256 && active[6][2] && tag[6] == dest && pos[6] == bitpos) ==
                dut.bypass_hi[2][1]);
        assert ((wide_256 && active[7][2] && tag[7] == dest && pos[7] == bitpos) ==
                dut.bypass_hi[2][0]);
        assert ((wide_256 && carry && active[3][3] && tag[3] == dest && pos[3] == bitpos) ==
                dut.bypass_l3[2][4]);
        assert ((wide_256 && carry && active[4][3] && tag[4] == dest && pos[4] == bitpos) ==
                dut.bypass_l3[2][3]);
        assert ((wide_256 && carry && active[5][3] && tag[5] == dest && pos[5] == bitpos) ==
                dut.bypass_l3[2][2]);
        assert ((wide_256 && carry && active[6][3] && tag[6] == dest && pos[6] == bitpos) ==
                dut.bypass_l3[2][1]);
        assert ((wide_256 && carry && active[7][3] && tag[7] == dest && pos[7] == bitpos) ==
                dut.bypass_l3[2][0]);
        if (!nodest && w_d_lo_d) begin
          if (wide_256) begin
            assert (d[127:0] == (dut.aes_now[2][0] ? ind_raw[127:0] :
                                   dut.aes_hit[2][0] ? aes_at3[127:0] :
                                   dut.bypass[2][0] ? result[3][127:0] :
                                 dut.bypass[2][1] ? result[2][127:0] :
                                 dut.bypass[2][2] ? result[1][127:0] :
                                 dut.bypass[2][3] ? result[0][127:0] :
                                 dut.bypass[2][4] ? value[127:0] :
                                 watch_phys[256*(int'(dut.lane)>>2)+:128]));
            if (ir_d[2])
              assert (d[255:128] == (dut.aes_now[2][1] ? ind_raw[255:128] :
                                   dut.aes_hit[2][1] ? aes_at3[255:128] :
                                   dut.bypass_hi[2][0] ? result[3][255:128] :
                                     dut.bypass_hi[2][1] ? result[2][255:128] :
                                     dut.bypass_hi[2][2] ? result[1][255:128] :
                                     dut.bypass_hi[2][3] ? result[0][255:128] :
                                     dut.bypass_hi[2][4] ? value[255:128] :
                                     watch_phys[256*(int'(dut.lane)>>2)+128+:128]));
          end else
            assert (d[127:0] == (dut.aes_now[2][0] ? ind_raw[127:0] :
                                   dut.aes_hit[2][0] ? aes_at3[127:0] :
                                   dut.bypass[2][0] ? result[3][127:0] :
                                 dut.bypass[2][1] ? result[2][127:0] :
                                 dut.bypass[2][2] ? result[1][127:0] :
                                 dut.bypass[2][3] ? result[0][127:0] :
                                 dut.bypass[2][4] ? value[127:0] :
                                 watch_phys[127:0]));
        end
      end else begin
        exp_bp_sel = {2'b00, separation == 8'd8, separation == 8'd9, separation == 8'd10};
        port_hit   = {c_vd == 5'd16, raw_b, raw_a};
        if (issued == 2'd2 && raw_a)
          assert (dut.raddr_q[0] >= 5'd16 && dut.raddr_q[0] <= 5'd23);
          else assert (dut.raddr_q[0] >= 5'd8 && dut.raddr_q[0] <= 5'd15);
        if (issued == 2'd2 && raw_b)
          assert (dut.raddr_q[1] >= 5'd16 && dut.raddr_q[1] <= 5'd23);
          else assert (dut.raddr_q[1] >= 5'd24);
        if (issued == 2'd2 && (raw_a || raw_b))
          assert (dut.raddr_q[2] <= 5'd7);
          else assert (dut.raddr_q[2] >= 5'd16 && dut.raddr_q[2] <= 5'd23);
        for (int p = 0; p < 3; p++) begin
          assert (dut.bypass[p][4:3] == 2'b00);
          assert (dut.bypass[p] == ((issued == 2'd2 && port_hit[p]) ? exp_bp_sel : 5'b00000));
        end
        if (!dut.idx_q[1]) begin
          // LOW read (even register addresses).
          for (int p = 0; p < 3; p++) begin
            assert ((token[5] && tag[5] == dut.raddr_q[p]) == dut.bypass[p][2]);
            assert ((token[6] && tag[6] == dut.raddr_q[p]) == dut.bypass[p][1]);
            assert ((token[7] && tag[7] == dut.raddr_q[p]) == dut.bypass[p][0]);
            for (int s = 3; s <= 4; s++) if (token[s]) assert (tag[s] != dut.raddr_q[p]);
            if (watch_r == dut.raddr_q[p])
              assert (watch_arch == (dut.bypass[p][0] ? result[3][127:0] :
                                     dut.bypass[p][1] ? result[2][127:0] :
                                     dut.bypass[p][2] ? result[1][127:0] : watch_phys));
          end
        end else begin
          // HIGH read (odd register addresses, read == 1).
          assert (addr[0] == src_a + 5'd1 && addr[1] == src_b + 5'd1 && addr[2] == dest + 5'd1);
          for (int p = 0; p < 3; p++) begin
            assert ((token[7] && (tag[7] + 5'd1) == dut.raddr_q[p]) == dut.bypass[p][2]);
            assert ((token[8] && (tag[8] + 5'd1) == dut.raddr_q[p]) == dut.bypass[p][1]);
            assert ((token[9] && (tag[9] + 5'd1) == dut.raddr_q[p]) == dut.bypass[p][0]);
            for (int s = 3; s <= 6; s++) if (token[s]) assert ((tag[s] + 5'd1) != dut.raddr_q[p]);
            if (watch_r == dut.raddr_q[p])
              assert (watch_arch == (dut.bypass[p][0] ? result[5][255:128] :
                                     dut.bypass[p][1] ? result[4][255:128] :
                                     dut.bypass[p][2] ? result[3][255:128] : watch_phys));
          end
        end
      end
    end

    // 8. Registered VRF pipe/rd and bypass alignment on live read stages.
    if (!split) assert (w_a_hi == 3'd0 && w_b_hi == 3'd0 && w_d_hi == 3'd0);
    if (carry && masked && watch_r == 5'd0) assert (watch_arch[VLEN/8-1:0] == v0_mask);
    if (carry && masked && issued >= 2'd1) begin
      if ((dut.state != 2'd1 || !dut.first_q) &&
          !(dut.read_valid_q[0] && dut.read0_q.first) &&
          !(dut.read_valid_q[1] && dut.read1_q.first)) begin
        assert (dut.mask_q == v0_mask);
      end
    end
    if (broadcast && issued >= 2'd1 && watch_r == bcast_r) begin
      if ((dut.state != 2'd1 || !dut.first_q) &&
          !(dut.read_valid_q[0] && dut.read0_q.first) &&
          !(dut.read_valid_q[1] && dut.read1_q.first)) begin
        assert (dut.key_q == watch_arch[127:0]);
      end
    end
    if (!split) begin
      exp_bp_sel = {
        ind_s4 && separation == 8'd4,
        separation == 8'd5,
        separation == 8'd6,
        separation == 8'd7,
        separation == 8'd8
      };
      port_hit = {c_vd == 5'd16, raw_b, raw_a && !broadcast};
      if (token[0]) begin
        is2_0 = (issued == 2'd2) && ((cycle - 8'd1) >= (8'd8 + separation));
        exp_bp_l1_sel = (carry && token_ir[0][1]) ? exp_bp_sel : 5'b00000;
        exp_bp_hi_sel = (wide_256 && token_ir[0][2]) ? exp_bp_sel : 5'b00000;
        exp_bp_l3_sel = (wide_256 && carry && token_ir[0][3]) ? exp_bp_sel : 5'b00000;
        if (broadcast) assert (w_a_lo[0] == (watch_r == (is2_0 && raw_a ? key_reg : 5'd8)));
        for (int p = 0; p < 3; p++) begin
          assert (dut.aes_now_q[0][p] ==
                  ((ind_aes && is2_0 && port_hit[p] && separation == 2) ?
                   {token_ir[0][2], 1'b1} : 2'b00));
          assert (dut.aes_hit_q[0][p] ==
                  ((ind_aes && is2_0 && port_hit[p] && separation == 3) ?
                   {token_ir[0][2], 1'b1} : 2'b00));
          assert (dut.bypass_q[0][p] == ((is2_0 && port_hit[p]) ? exp_bp_sel : 5'b00000));
          assert (dut.bypass_l1_q[0][p] == ((is2_0 && port_hit[p]) ? exp_bp_l1_sel : 5'b00000));
          assert (dut.bypass_hi_q[0][p] == ((is2_0 && port_hit[p]) ? exp_bp_hi_sel : 5'b00000));
          assert (dut.bypass_l3_q[0][p] == ((is2_0 && port_hit[p]) ? exp_bp_l3_sel : 5'b00000));
        end
        if (carry) begin
          p0 = ind_slice_pipe(pipe[0], dut.read0_q.dest.lane);
          p1 = ind_slice_pipe(pipe[1], dut.read0_q.dest.lane);
          p2 = ind_slice_pipe(pipe[2], dut.read0_q.dest.lane);
          if (dut.bypass_q[0][0][0]) p0[63:0] = dut.prev_q[63:0];
          if (dut.bypass_q[0][0][1]) p0[63:0] = data[63:0];
          if (dut.bypass_q[0][0][2]) p0[63:0] = result[2][63:0];
          if (dut.bypass_q[0][0][3]) p0[63:0] = result[1][63:0];
          if (dut.bypass_q[0][0][4]) p0[63:0] = result[0][63:0];
          if (dut.bypass_l1_q[0][0][0]) p0[127:64] = dut.prev_q[127:64];
          if (dut.bypass_l1_q[0][0][1]) p0[127:64] = data[127:64];
          if (dut.bypass_l1_q[0][0][2]) p0[127:64] = result[2][127:64];
          if (dut.bypass_l1_q[0][0][3]) p0[127:64] = result[1][127:64];
          if (dut.bypass_l1_q[0][0][4]) p0[127:64] = result[0][127:64];
          if (wide_256) begin
            if (dut.bypass_hi_q[0][0][0]) p0[191:128] = ind_prev[191:128];
            if (dut.bypass_hi_q[0][0][1]) p0[191:128] = ind_wdata[191:128];
            if (dut.bypass_hi_q[0][0][2]) p0[191:128] = result[2][191:128];
            if (dut.bypass_hi_q[0][0][3]) p0[191:128] = result[1][191:128];
            if (dut.bypass_hi_q[0][0][4]) p0[191:128] = result[0][191:128];
            if (dut.bypass_l3_q[0][0][0]) p0[255:192] = ind_prev[255:192];
            if (dut.bypass_l3_q[0][0][1]) p0[255:192] = ind_wdata[255:192];
            if (dut.bypass_l3_q[0][0][2]) p0[255:192] = result[2][255:192];
            if (dut.bypass_l3_q[0][0][3]) p0[255:192] = result[1][255:192];
            if (dut.bypass_l3_q[0][0][4]) p0[255:192] = result[0][255:192];
          end
          if (dut.bypass_q[0][1][0]) p1[63:0] = ind_prev[63:0];
          if (dut.bypass_q[0][1][1]) p1[63:0] = ind_wdata[63:0];
          if (dut.bypass_q[0][1][2]) p1[63:0] = result[2][63:0];
          if (dut.bypass_q[0][1][3]) p1[63:0] = result[1][63:0];
          if (dut.bypass_q[0][1][4]) p1[63:0] = result[0][63:0];
          if (dut.bypass_l1_q[0][1][0]) p1[127:64] = ind_prev[127:64];
          if (dut.bypass_l1_q[0][1][1]) p1[127:64] = ind_wdata[127:64];
          if (dut.bypass_l1_q[0][1][2]) p1[127:64] = result[2][127:64];
          if (dut.bypass_l1_q[0][1][3]) p1[127:64] = result[1][127:64];
          if (dut.bypass_l1_q[0][1][4]) p1[127:64] = result[0][127:64];
          if (wide_256) begin
            if (dut.bypass_hi_q[0][1][0]) p1[191:128] = ind_prev[191:128];
            if (dut.bypass_hi_q[0][1][1]) p1[191:128] = ind_wdata[191:128];
            if (dut.bypass_hi_q[0][1][2]) p1[191:128] = result[2][191:128];
            if (dut.bypass_hi_q[0][1][3]) p1[191:128] = result[1][191:128];
            if (dut.bypass_hi_q[0][1][4]) p1[191:128] = result[0][191:128];
            if (dut.bypass_l3_q[0][1][0]) p1[255:192] = ind_prev[255:192];
            if (dut.bypass_l3_q[0][1][1]) p1[255:192] = ind_wdata[255:192];
            if (dut.bypass_l3_q[0][1][2]) p1[255:192] = result[2][255:192];
            if (dut.bypass_l3_q[0][1][3]) p1[255:192] = result[1][255:192];
            if (dut.bypass_l3_q[0][1][4]) p1[255:192] = result[0][255:192];
          end
        end else if (wide_256) begin
          p0 = ind_slice_pipe(pipe[0], dut.read0_q.dest.lane);
          p1 = ind_slice_pipe(pipe[1], dut.read0_q.dest.lane);
          p2 = ind_slice_pipe(pipe[2], dut.read0_q.dest.lane);
          if (dut.bypass_q[0][0][0]) p0[127:0] = ind_prev[127:0];
          if (dut.bypass_q[0][0][1]) p0[127:0] = ind_wdata[127:0];
          if (dut.bypass_q[0][0][2]) p0[127:0] = result[2][127:0];
          if (dut.bypass_q[0][0][3]) p0[127:0] = result[1][127:0];
          if (dut.bypass_q[0][0][4]) p0[127:0] = result[0][127:0];
          if (dut.bypass_hi_q[0][0][0]) p0[255:128] = ind_prev[255:128];
          if (dut.bypass_hi_q[0][0][1]) p0[255:128] = ind_wdata[255:128];
          if (dut.bypass_hi_q[0][0][2]) p0[255:128] = result[2][255:128];
          if (dut.bypass_hi_q[0][0][3]) p0[255:128] = result[1][255:128];
          if (dut.bypass_hi_q[0][0][4]) p0[255:128] = result[0][255:128];
          if (dut.bypass_q[0][1][0]) p1[127:0] = ind_prev[127:0];
          if (dut.bypass_q[0][1][1]) p1[127:0] = ind_wdata[127:0];
          if (dut.bypass_q[0][1][2]) p1[127:0] = result[2][127:0];
          if (dut.bypass_q[0][1][3]) p1[127:0] = result[1][127:0];
          if (dut.bypass_q[0][1][4]) p1[127:0] = result[0][127:0];
          if (dut.bypass_hi_q[0][1][0]) p1[255:128] = ind_prev[255:128];
          if (dut.bypass_hi_q[0][1][1]) p1[255:128] = ind_wdata[255:128];
          if (dut.bypass_hi_q[0][1][2]) p1[255:128] = result[2][255:128];
          if (dut.bypass_hi_q[0][1][3]) p1[255:128] = result[1][255:128];
          if (dut.bypass_hi_q[0][1][4]) p1[255:128] = result[0][255:128];
          if (dut.bypass_q[0][2][0]) p2[127:0] = ind_prev[127:0];
          if (dut.bypass_q[0][2][1]) p2[127:0] = ind_wdata[127:0];
          if (dut.bypass_q[0][2][2]) p2[127:0] = result[2][127:0];
          if (dut.bypass_q[0][2][3]) p2[127:0] = result[1][127:0];
          if (dut.bypass_q[0][2][4]) p2[127:0] = result[0][127:0];
          if (dut.bypass_hi_q[0][2][0]) p2[255:128] = ind_prev[255:128];
          if (dut.bypass_hi_q[0][2][1]) p2[255:128] = ind_wdata[255:128];
          if (dut.bypass_hi_q[0][2][2]) p2[255:128] = result[2][255:128];
          if (dut.bypass_hi_q[0][2][3]) p2[255:128] = result[1][255:128];
          if (dut.bypass_hi_q[0][2][4]) p2[255:128] = result[0][255:128];
        end else begin
          p0 = dut.bypass_q[0][0][0] ? 256'(dut.prev_q[127:0]) :
               dut.bypass_q[0][0][1] ? 256'(data[127:0]) :
               dut.bypass_q[0][0][2] ? result[2] :
               dut.bypass_q[0][0][3] ? result[1] :
               dut.bypass_q[0][0][4] ? result[0] :
               ind_slice_pipe(pipe[0], dut.read0_q.dest.lane);
          p1 = dut.bypass_q[0][1][0] ? 256'(dut.prev_q[127:0]) :
               dut.bypass_q[0][1][1] ? 256'(data[127:0]) :
               dut.bypass_q[0][1][2] ? result[2] :
               dut.bypass_q[0][1][3] ? result[1] :
               dut.bypass_q[0][1][4] ? result[0] :
               ind_slice_pipe(pipe[1], dut.read0_q.dest.lane);
          p2 = dut.bypass_q[0][2][0] ? 256'(dut.prev_q[127:0]) :
               dut.bypass_q[0][2][1] ? 256'(data[127:0]) :
               dut.bypass_q[0][2][2] ? result[2] :
               dut.bypass_q[0][2][3] ? result[1] :
               dut.bypass_q[0][2][4] ? result[0] :
               ind_slice_pipe(pipe[2], dut.read0_q.dest.lane);
        end
        for (int h = 0; h < IndBypW / 128; h++) begin
          if (dut.aes_hit_q[0][0][h]) p0[128*h+:128] = aes_at4[128*h+:128];
          if (dut.aes_now_q[0][0][h]) p0[128*h+:128] = aes_at3[128*h+:128];
          if (dut.aes_hit_q[0][2][h]) p2[128*h+:128] = aes_at4[128*h+:128];
          if (dut.aes_now_q[0][2][h]) p2[128*h+:128] = aes_at3[128*h+:128];
        end
        if (w_a_lo[0]) begin
          if (carry) begin
            for (int k = 0; k < (VLEN >= 256 ? 4 : 2); k++)
            if (token_ir[0][k]) assert (p0[64*k+:64] == sa[0][64*k+:64]);
          end else if (broadcast) begin
            if (dut.read0_q.first)
              assert (p0[127:0] == sa[0][127:0]);
              else if (dut.read_valid_q[1] && dut.read1_q.first)
                assert (rd[0][127:0] == sa[0][127:0]);
                else assert (dut.key_q == sa[0][127:0]);
            if (dut.read0_q.first) assert (sa[0][127:0] == watch_arch[127:0]);
          end else if (wide_256) begin
            assert (p0[127:0] == sa[0][127:0]);
            if (token_ir[0][2]) assert (p0[255:128] == sa[0][255:128]);
          end else assert (p0[127:0] == sa[0][127:0]);
        end
        if (carry) begin
          if (!reverse) begin
            if (w_b_lo[0]) begin
              for (int k = 0; k < (VLEN >= 256 ? 4 : 2); k++)
              if (token_ir[0][k]) assert (p1[64*k+:64] == sb[0][64*k+:64]);
            end
          end else begin
            assert (sb[0] == {key, key, key, key});
          end
          if (masked && dut.read0_q.first) assert (pipe[3][VLEN/8-1:0] == v0_mask);
          if (masked) begin
            for (int k = 0; k < (VLEN >= 256 ? 4 : 2); k++) begin
              if (VLEN >= 256)
                assert (active[0][k] == (token_ir[0][k] && (dut.read0_q.first ?
                        pipe[3][{dut.read0_q.index[IndLaneBits+2:2], 2'(k)}] :
                        (dut.read_valid_q[1] && dut.read1_q.first) ?
                        rd[3][{dut.read0_q.index[IndLaneBits+2:2], 2'(k)}] :
                        dut.mask_q[{dut.read0_q.index[IndLaneBits+2:2], 2'(k)}])));
                else
                  assert (active[0][k] == (token_ir[0][k] && (dut.read0_q.first ?
                        pipe[3][{dut.read0_q.index[IndLaneBits+2:1], 1'(k)}] :
                        (dut.read_valid_q[1] && dut.read1_q.first) ?
                        rd[3][{dut.read0_q.index[IndLaneBits+2:1], 1'(k)}] :
                        dut.mask_q[{dut.read0_q.index[IndLaneBits+2:1], 1'(k)}])));
            end
          end
        end else if (wide_256) begin
          if ((kind == 3'd1 || sha) && w_b_lo[0]) begin
            assert (p1[127:0] == sb[0][127:0]);
            if (token_ir[0][2]) assert (p1[255:128] == sb[0][255:128]);
          end
          if (kind != 3'd5 && w_d_lo[0]) begin
            assert (p2[127:0] == sd[0][127:0]);
            if (token_ir[0][2]) assert (p2[255:128] == sd[0][255:128]);
          end
        end else begin
          if ((kind == 3'd1 || sha) && w_b_lo[0]) assert (p1[127:0] == sb[0][127:0]);
          if (kind != 3'd5 && w_d_lo[0]) assert (p2[127:0] == sd[0][127:0]);
        end
      end
      if (token[1]) begin
        is2_1 = (issued == 2'd2) && ((cycle - 8'd2) >= (8'd8 + separation));
        exp_bp_l1_sel = (carry && token_ir[1][1]) ? exp_bp_sel : 5'b00000;
        exp_bp_hi_sel = (wide_256 && token_ir[1][2]) ? exp_bp_sel : 5'b00000;
        exp_bp_l3_sel = (wide_256 && carry && token_ir[1][3]) ? exp_bp_sel : 5'b00000;
        if (broadcast) assert (w_a_lo[1] == (watch_r == (is2_1 && raw_a ? key_reg : 5'd8)));
        for (int p = 0; p < 3; p++) begin
          assert (dut.aes_now_q[1][p] ==
                  ((ind_aes && is2_1 && port_hit[p] && separation == 2) ?
                   {token_ir[1][2], 1'b1} : 2'b00));
          assert (dut.aes_hit_q[1][p] ==
                  ((ind_aes && is2_1 && port_hit[p] && separation == 3) ?
                   {token_ir[1][2], 1'b1} : 2'b00));
          assert (dut.bypass_q[1][p] == ((is2_1 && port_hit[p]) ? exp_bp_sel : 5'b00000));
          assert (dut.bypass_l1_q[1][p] == ((is2_1 && port_hit[p]) ? exp_bp_l1_sel : 5'b00000));
          assert (dut.bypass_hi_q[1][p] == ((is2_1 && port_hit[p]) ? exp_bp_hi_sel : 5'b00000));
          assert (dut.bypass_l3_q[1][p] == ((is2_1 && port_hit[p]) ? exp_bp_l3_sel : 5'b00000));
        end
        if (carry) begin
          r0 = ind_slice_pipe(rd[0], dut.read1_q.dest.lane);
          r1 = ind_slice_pipe(rd[1], dut.read1_q.dest.lane);
          r2 = ind_slice_pipe(rd[2], dut.read1_q.dest.lane);
          if (dut.bypass_q[1][0][0]) r0[63:0] = dut.older_q[63:0];
          if (dut.bypass_q[1][0][1]) r0[63:0] = dut.prev_q[63:0];
          if (dut.bypass_q[1][0][2]) r0[63:0] = data[63:0];
          if (dut.bypass_q[1][0][3]) r0[63:0] = dut.s4_align_q[63:0];
          if (dut.bypass_q[1][0][4]) r0[63:0] = g_products.cr[63:0];
          if (dut.bypass_l1_q[1][0][0]) r0[127:64] = dut.older_q[127:64];
          if (dut.bypass_l1_q[1][0][1]) r0[127:64] = dut.prev_q[127:64];
          if (dut.bypass_l1_q[1][0][2]) r0[127:64] = data[127:64];
          if (dut.bypass_l1_q[1][0][3]) r0[127:64] = dut.s4_align_q[127:64];
          if (dut.bypass_l1_q[1][0][4]) r0[127:64] = g_products.cr[127:64];
          if (wide_256) begin
            if (dut.bypass_hi_q[1][0][0]) r0[191:128] = ind_older[191:128];
            if (dut.bypass_hi_q[1][0][1]) r0[191:128] = ind_prev[191:128];
            if (dut.bypass_hi_q[1][0][2]) r0[191:128] = ind_wdata[191:128];
            if (dut.bypass_hi_q[1][0][3]) r0[191:128] = ind_s4al[191:128];
            if (dut.bypass_hi_q[1][0][4]) r0[191:128] = ind_cr[191:128];
            if (dut.bypass_l3_q[1][0][0]) r0[255:192] = ind_older[255:192];
            if (dut.bypass_l3_q[1][0][1]) r0[255:192] = ind_prev[255:192];
            if (dut.bypass_l3_q[1][0][2]) r0[255:192] = ind_wdata[255:192];
            if (dut.bypass_l3_q[1][0][3]) r0[255:192] = ind_s4al[255:192];
            if (dut.bypass_l3_q[1][0][4]) r0[255:192] = ind_cr[255:192];
          end
          if (dut.bypass_q[1][1][0]) r1[63:0] = ind_older[63:0];
          if (dut.bypass_q[1][1][1]) r1[63:0] = ind_prev[63:0];
          if (dut.bypass_q[1][1][2]) r1[63:0] = ind_wdata[63:0];
          if (dut.bypass_q[1][1][3]) r1[63:0] = ind_s4al[63:0];
          if (dut.bypass_q[1][1][4]) r1[63:0] = ind_cr[63:0];
          if (dut.bypass_l1_q[1][1][0]) r1[127:64] = ind_older[127:64];
          if (dut.bypass_l1_q[1][1][1]) r1[127:64] = ind_prev[127:64];
          if (dut.bypass_l1_q[1][1][2]) r1[127:64] = ind_wdata[127:64];
          if (dut.bypass_l1_q[1][1][3]) r1[127:64] = ind_s4al[127:64];
          if (dut.bypass_l1_q[1][1][4]) r1[127:64] = ind_cr[127:64];
          if (wide_256) begin
            if (dut.bypass_hi_q[1][1][0]) r1[191:128] = ind_older[191:128];
            if (dut.bypass_hi_q[1][1][1]) r1[191:128] = ind_prev[191:128];
            if (dut.bypass_hi_q[1][1][2]) r1[191:128] = ind_wdata[191:128];
            if (dut.bypass_hi_q[1][1][3]) r1[191:128] = ind_s4al[191:128];
            if (dut.bypass_hi_q[1][1][4]) r1[191:128] = ind_cr[191:128];
            if (dut.bypass_l3_q[1][1][0]) r1[255:192] = ind_older[255:192];
            if (dut.bypass_l3_q[1][1][1]) r1[255:192] = ind_prev[255:192];
            if (dut.bypass_l3_q[1][1][2]) r1[255:192] = ind_wdata[255:192];
            if (dut.bypass_l3_q[1][1][3]) r1[255:192] = ind_s4al[255:192];
            if (dut.bypass_l3_q[1][1][4]) r1[255:192] = ind_cr[255:192];
          end
        end else if (wide_256) begin
          r0 = ind_slice_pipe(rd[0], dut.read1_q.dest.lane);
          r1 = ind_slice_pipe(rd[1], dut.read1_q.dest.lane);
          r2 = ind_slice_pipe(rd[2], dut.read1_q.dest.lane);
          if (dut.bypass_q[1][0][0]) r0[127:0] = ind_older[127:0];
          if (dut.bypass_q[1][0][1]) r0[127:0] = ind_prev[127:0];
          if (dut.bypass_q[1][0][2]) r0[127:0] = ind_wdata[127:0];
          if (dut.bypass_q[1][0][3]) r0[127:0] = ind_s4al[127:0];
          if (dut.bypass_q[1][0][4]) r0[127:0] = ind_eg[127:0];
          if (dut.bypass_hi_q[1][0][0]) r0[255:128] = ind_older[255:128];
          if (dut.bypass_hi_q[1][0][1]) r0[255:128] = ind_prev[255:128];
          if (dut.bypass_hi_q[1][0][2]) r0[255:128] = ind_wdata[255:128];
          if (dut.bypass_hi_q[1][0][3]) r0[255:128] = ind_s4al[255:128];
          if (dut.bypass_hi_q[1][0][4]) r0[255:128] = ind_eg[255:128];
          if (dut.bypass_q[1][1][0]) r1[127:0] = ind_older[127:0];
          if (dut.bypass_q[1][1][1]) r1[127:0] = ind_prev[127:0];
          if (dut.bypass_q[1][1][2]) r1[127:0] = ind_wdata[127:0];
          if (dut.bypass_q[1][1][3]) r1[127:0] = ind_s4al[127:0];
          if (dut.bypass_q[1][1][4]) r1[127:0] = ind_eg[127:0];
          if (dut.bypass_hi_q[1][1][0]) r1[255:128] = ind_older[255:128];
          if (dut.bypass_hi_q[1][1][1]) r1[255:128] = ind_prev[255:128];
          if (dut.bypass_hi_q[1][1][2]) r1[255:128] = ind_wdata[255:128];
          if (dut.bypass_hi_q[1][1][3]) r1[255:128] = ind_s4al[255:128];
          if (dut.bypass_hi_q[1][1][4]) r1[255:128] = ind_eg[255:128];
          if (dut.bypass_q[1][2][0]) r2[127:0] = ind_older[127:0];
          if (dut.bypass_q[1][2][1]) r2[127:0] = ind_prev[127:0];
          if (dut.bypass_q[1][2][2]) r2[127:0] = ind_wdata[127:0];
          if (dut.bypass_q[1][2][3]) r2[127:0] = ind_s4al[127:0];
          if (dut.bypass_q[1][2][4]) r2[127:0] = ind_eg[127:0];
          if (dut.bypass_hi_q[1][2][0]) r2[255:128] = ind_older[255:128];
          if (dut.bypass_hi_q[1][2][1]) r2[255:128] = ind_prev[255:128];
          if (dut.bypass_hi_q[1][2][2]) r2[255:128] = ind_wdata[255:128];
          if (dut.bypass_hi_q[1][2][3]) r2[255:128] = ind_s4al[255:128];
          if (dut.bypass_hi_q[1][2][4]) r2[255:128] = ind_eg[255:128];
        end else begin
          r0 = dut.bypass_q[1][0][0] ? 256'(dut.older_q[127:0]) :
               dut.bypass_q[1][0][1] ? 256'(dut.prev_q[127:0]) :
               dut.bypass_q[1][0][2] ? 256'(data[127:0]) :
               dut.bypass_q[1][0][3] ? 256'(dut.s4_align_q[127:0]) :
               dut.bypass_q[1][0][4] ? 256'(ind_eg[127:0]) :
               ind_slice_pipe(rd[0], dut.read1_q.dest.lane);
          r1 = dut.bypass_q[1][1][0] ? 256'(dut.older_q[127:0]) :
               dut.bypass_q[1][1][1] ? 256'(dut.prev_q[127:0]) :
               dut.bypass_q[1][1][2] ? 256'(data[127:0]) :
               dut.bypass_q[1][1][3] ? 256'(dut.s4_align_q[127:0]) :
               dut.bypass_q[1][1][4] ? 256'(ind_eg[127:0]) :
               ind_slice_pipe(rd[1], dut.read1_q.dest.lane);
          r2 = dut.bypass_q[1][2][0] ? 256'(dut.older_q[127:0]) :
               dut.bypass_q[1][2][1] ? 256'(dut.prev_q[127:0]) :
               dut.bypass_q[1][2][2] ? 256'(data[127:0]) :
               dut.bypass_q[1][2][3] ? 256'(dut.s4_align_q[127:0]) :
               dut.bypass_q[1][2][4] ? 256'(ind_eg[127:0]) :
               ind_slice_pipe(rd[2], dut.read1_q.dest.lane);
        end
        for (int h = 0; h < IndBypW / 128; h++) begin
          if (dut.aes_hit_q[1][0][h]) r0[128*h+:128] = ind_mid[128*h+:128];
          if (dut.aes_now_q[1][0][h]) r0[128*h+:128] = ind_early[128*h+:128];
          if (dut.aes_hit_q[1][2][h]) r2[128*h+:128] = ind_mid[128*h+:128];
          if (dut.aes_now_q[1][2][h]) r2[128*h+:128] = ind_early[128*h+:128];
        end
        if (w_a_lo[1]) begin
          if (carry) begin
            for (int k = 0; k < (VLEN >= 256 ? 4 : 2); k++)
            if (token_ir[1][k]) assert (r0[64*k+:64] == sa[1][64*k+:64]);
          end else if (broadcast) begin
            if (dut.read1_q.first)
              assert (r0[127:0] == sa[1][127:0]);
              else assert (dut.key_q == sa[1][127:0]);
            if (dut.read1_q.first) assert (sa[1][127:0] == watch_arch[127:0]);
          end else if (wide_256) begin
            assert (r0[127:0] == sa[1][127:0]);
            if (token_ir[1][2]) assert (r0[255:128] == sa[1][255:128]);
          end else assert (r0[127:0] == sa[1][127:0]);
        end
        if (carry) begin
          if (!reverse) begin
            if (w_b_lo[1]) begin
              for (int k = 0; k < (VLEN >= 256 ? 4 : 2); k++)
              if (token_ir[1][k]) assert (r1[64*k+:64] == sb[1][64*k+:64]);
            end
          end else begin
            assert (sb[1] == {key, key, key, key});
          end
          if (masked && dut.read1_q.first) assert (rd[3][VLEN/8-1:0] == v0_mask);
          if (masked) begin
            for (int k = 0; k < (VLEN >= 256 ? 4 : 2); k++) begin
              if (VLEN >= 256)
                assert (active[1][k] == (token_ir[1][k] && (dut.read1_q.first ?
                        rd[3][{dut.read1_q.index[IndLaneBits+2:2], 2'(k)}] :
                        dut.mask_q[{dut.read1_q.index[IndLaneBits+2:2], 2'(k)}])));
                else
                  assert (active[1][k] == (token_ir[1][k] && (dut.read1_q.first ?
                        rd[3][{dut.read1_q.index[IndLaneBits+2:1], 1'(k)}] :
                        dut.mask_q[{dut.read1_q.index[IndLaneBits+2:1], 1'(k)}])));
            end
          end
        end else if (wide_256) begin
          if ((kind == 3'd1 || sha) && w_b_lo[1]) begin
            assert (r1[127:0] == sb[1][127:0]);
            if (token_ir[1][2]) assert (r1[255:128] == sb[1][255:128]);
          end
          if (kind != 3'd5 && w_d_lo[1]) begin
            assert (r2[127:0] == sd[1][127:0]);
            if (token_ir[1][2]) assert (r2[255:128] == sd[1][255:128]);
          end
        end else begin
          if ((kind == 3'd1 || sha) && w_b_lo[1]) assert (r1[127:0] == sb[1][127:0]);
          if (kind != 3'd5 && w_d_lo[1]) assert (r2[127:0] == sd[1][127:0]);
        end
      end
    end else begin
      // Split SHA-512 (VLEN=128), with streaming bypass at distances 8..10.
      exp_bp_sel = {2'b00, separation == 8'd8, separation == 8'd9, separation == 8'd10};
      port_hit   = {c_vd == 5'd16, raw_b, raw_a};
      if (dut.read_valid_q[0] && !dut.read0_q.high_half) begin
        if (issued == 2'd2 && raw_a)
          assert (dut.raddr_q[0] >= 5'd17 && dut.raddr_q[0] <= 5'd24);
          else assert (dut.raddr_q[0] >= 5'd9 && dut.raddr_q[0] <= 5'd16);
        if (issued == 2'd2 && raw_b)
          assert (dut.raddr_q[1] >= 5'd17 && dut.raddr_q[1] <= 5'd24);
          else assert (dut.raddr_q[1] >= 5'd25);
        if (issued == 2'd2 && (raw_a || raw_b))
          assert (dut.raddr_q[2] >= 5'd1 && dut.raddr_q[2] <= 5'd8);
          else assert (dut.raddr_q[2] >= 5'd17 && dut.raddr_q[2] <= 5'd24);
        for (int p = 0; p < 3; p++) begin
          assert (dut.bypass_q[0][p] == ((issued == 2'd2 && port_hit[p]) ? exp_bp_sel : 5'b00000));
          assert (dut.bypass_l1_q[0][p] == 5'b00000 && dut.bypass_hi_q[0][p] == 5'b00000 &&
                  dut.bypass_l3_q[0][p] == 5'b00000);
        end
        if (token[3])
          assert (tag[3] != (dut.raddr_q[2] - 5'd1) && (tag[3] + 5'd1) != (dut.raddr_q[2] - 5'd1));
        if (watch_r == (dut.raddr_q[0] - 5'd1))
          assert ((dut.bypass_q[0][0][0] ? dut.prev_q :
                   dut.bypass_q[0][0][1] ? data[127:0] :
                   dut.bypass_q[0][0][2] ? result[2][127:0] : pipe[0]) == watch_arch);
        if (watch_r == (dut.raddr_q[1] - 5'd1))
          assert ((dut.bypass_q[0][1][0] ? dut.prev_q :
                   dut.bypass_q[0][1][1] ? data[127:0] :
                   dut.bypass_q[0][1][2] ? result[2][127:0] : pipe[1]) == watch_arch);
        if (watch_r == (dut.raddr_q[2] - 5'd1))
          assert ((dut.bypass_q[0][2][0] ? dut.prev_q :
                   dut.bypass_q[0][2][1] ? data[127:0] :
                   dut.bypass_q[0][2][2] ? result[2][127:0] : pipe[2]) == watch_arch);
      end
      if (dut.read_valid_q[1] && !dut.read1_q.high_half) begin
        assert ((dut.raddr_q[0] - 5'd1) == src_a &&
                (dut.raddr_q[1] - 5'd1) == src_b &&
                (dut.raddr_q[2] - 5'd1) == dest);
        for (int p = 0; p < 3; p++) begin
          assert (dut.bypass_q[1][p] == ((issued == 2'd2 && port_hit[p]) ? exp_bp_sel : 5'b00000));
          assert (dut.bypass_l1_q[1][p] == 5'b00000 && dut.bypass_hi_q[1][p] == 5'b00000 &&
                  dut.bypass_l3_q[1][p] == 5'b00000);
        end
        if (watch_r == (dut.raddr_q[0] - 5'd1))
          assert ((dut.bypass_q[1][0][0] ? dut.older_q :
                   dut.bypass_q[1][0][1] ? dut.prev_q :
                   dut.bypass_q[1][0][2] ? data[127:0] : rd[0]) == watch_arch);
        if (watch_r == (dut.raddr_q[1] - 5'd1))
          assert ((dut.bypass_q[1][1][0] ? dut.older_q :
                   dut.bypass_q[1][1][1] ? dut.prev_q :
                   dut.bypass_q[1][1][2] ? data[127:0] : rd[1]) == watch_arch);
        if (watch_r == (dut.raddr_q[2] - 5'd1))
          assert ((dut.bypass_q[1][2][0] ? dut.older_q :
                   dut.bypass_q[1][2][1] ? dut.prev_q :
                   dut.bypass_q[1][2][2] ? data[127:0] : rd[2]) == watch_arch);
      end
      if (token[0]) begin
        is2_0 = (issued == 2'd2) && ((cycle - 8'd1) >= (8'd8 + separation));
        for (int p = 0; p < 3; p++) begin
          assert (dut.bypass_q[0][p] == ((is2_0 && port_hit[p]) ? exp_bp_sel : 5'b00000));
          assert (dut.bypass_l1_q[0][p] == 5'b00000 && dut.bypass_hi_q[0][p] == 5'b00000 &&
                  dut.bypass_l3_q[0][p] == 5'b00000);
        end
        if (w_a_lo[0]) assert (dut.low_q[0] == sa[0][127:0]);
        if (w_a_hi[0])
          assert ((dut.bypass_q[0][0][0] ? dut.prev_q :
                   dut.bypass_q[0][0][1] ? data[127:0] :
                   dut.bypass_q[0][0][2] ? dut.split_delay_q : pipe[0]) == sa[0][255:128]);
        if (w_b_lo[0]) assert (dut.low_q[1] == sb[0][127:0]);
        if (w_b_hi[0])
          assert ((dut.bypass_q[0][1][0] ? dut.prev_q :
                   dut.bypass_q[0][1][1] ? data[127:0] :
                   dut.bypass_q[0][1][2] ? dut.split_delay_q : pipe[1]) == sb[0][255:128]);
        if (w_d_lo[0]) assert (dut.low_q[2] == sd[0][127:0]);
        if (w_d_hi[0])
          assert ((dut.bypass_q[0][2][0] ? dut.prev_q :
                   dut.bypass_q[0][2][1] ? data[127:0] :
                   dut.bypass_q[0][2][2] ? dut.split_delay_q : pipe[2]) == sd[0][255:128]);
      end
      if (token[1]) begin
        is2_1 = (issued == 2'd2) && ((cycle - 8'd2) >= (8'd8 + separation));
        for (int p = 0; p < 3; p++) begin
          assert (dut.bypass_q[1][p] == ((is2_1 && port_hit[p]) ? exp_bp_sel : 5'b00000));
          assert (dut.bypass_l1_q[1][p] == 5'b00000 && dut.bypass_hi_q[1][p] == 5'b00000 &&
                  dut.bypass_l3_q[1][p] == 5'b00000);
        end
        if (w_a_lo[1]) assert (dut.low_q[0] == sa[1][127:0]);
        if (w_a_hi[1])
          assert ((dut.bypass_q[1][0][0] ? dut.older_q :
                   dut.bypass_q[1][0][1] ? dut.prev_q :
                   dut.bypass_q[1][0][2] ? data[127:0] : rd[0]) == sa[1][255:128]);
        if (w_b_lo[1]) assert (dut.low_q[1] == sb[1][127:0]);
        if (w_b_hi[1])
          assert ((dut.bypass_q[1][1][0] ? dut.older_q :
                   dut.bypass_q[1][1][1] ? dut.prev_q :
                   dut.bypass_q[1][1][2] ? data[127:0] : rd[1]) == sb[1][255:128]);
        if (w_d_lo[1]) assert (dut.low_q[2] == sd[1][127:0]);
        if (w_d_hi[1])
          assert ((dut.bypass_q[1][2][0] ? dut.older_q :
                   dut.bypass_q[1][2][1] ? dut.prev_q :
                   dut.bypass_q[1][2][2] ? data[127:0] : rd[2]) == sd[1][255:128]);
      end
    end
  end
end

// 7. Flat per-64-bit-lane architectural vs physical relation on watch_r
// (universally quantified over watch_r in 0..31; zero barrel shifters or $anyseq).
for (genvar gl = 0; gl < IndLanes; gl++) begin : g_lane_congruence
  wire cov3 = ind_lane_cover(pos[3], active[3], 3'(gl), split);
  wire cov7 = upper || ind_lane_cover(pos[7], active[7], 3'(gl), split);
  wire [63:0] val3 = ind_lane_slice(value, 3'(gl), split);
  wire [63:0] val7 = upper ? result[5][128+64*(gl%2)+:64] : ind_lane_slice(
      result[3], 3'(gl), split
  );
  wire h4_lo = (|active[4]) && tag[4] == watch_r && ind_lane_cover(
      pos[4], active[4], 3'(gl), split
  );
  wire h5_lo = (|active[5]) && tag[5] == watch_r && ind_lane_cover(
      pos[5], active[5], 3'(gl), split
  );
  wire h6_lo = (|active[6]) && tag[6] == watch_r && ind_lane_cover(
      pos[6], active[6], 3'(gl), split
  );
  wire h7_lo = (|active[7]) && tag[7] == watch_r && ind_lane_cover(
      pos[7], active[7], 3'(gl), split
  );
  wire [63:0] v4_lo = ind_lane_slice(result[0], 3'(gl), split);
  wire [63:0] v5_lo = ind_lane_slice(result[1], 3'(gl), split);
  wire [63:0] v6_lo = ind_lane_slice(result[2], 3'(gl), split);
  wire [63:0] v7_lo = ind_lane_slice(result[3], 3'(gl), split);
  always_comb begin
    if (!rst) begin
      if (|active[3]) begin
        assert (shadow_mask[64*gl+:64] == {64{cov3}});
        if (cov3) assert (shadow_data[64*gl+:64] == val3);
      end
      if (we) begin
        assert (be[8*gl+:8] == {8{cov7}});
        if (cov7) assert (data[64*gl+:64] == val7);
      end
    end
  end
  if (VLEN == 128) begin : g_split_exp
    wire h4_hi = split && (|active[4]) && (tag[4] + 5'd1) == watch_r;
    wire h5_hi = split && (|active[5]) && (tag[5] + 5'd1) == watch_r;
    wire h6_hi = split && (|active[6]) && (tag[6] + 5'd1) == watch_r;
    wire h7_hi = split && (|active[7]) && (tag[7] + 5'd1) == watch_r;
    wire h8_hi = split && token[8] && (tag[8] + 5'd1) == watch_r;
    wire h9_hi = split && token[9] && (tag[9] + 5'd1) == watch_r;
    wire [63:0] exp_lane =
        h4_lo  ? v4_lo :
        h4_hi  ? result[0][128+64*(gl%2)+:64] :
        h5_lo  ? v5_lo :
        h5_hi  ? result[1][128+64*(gl%2)+:64] :
        h6_lo  ? v6_lo :
        h6_hi  ? result[2][128+64*(gl%2)+:64] :
        h7_lo  ? v7_lo :
        h7_hi  ? result[3][128+64*(gl%2)+:64] :
        h8_hi  ? result[4][128+64*(gl%2)+:64] :
        h9_hi  ? result[5][128+64*(gl%2)+:64] :
                 watch_phys[64*gl+:64];
    always_comb if (!rst) assert (watch_arch[64*gl+:64] == exp_lane);
  end else begin : g_nosplit_exp
    wire [63:0] exp_lane =
        h4_lo ? v4_lo :
        h5_lo ? v5_lo :
        h6_lo ? v6_lo :
        h7_lo ? v7_lo :
                watch_phys[64*gl+:64];
    always_comb if (!rst) assert (watch_arch[64*gl+:64] == exp_lane);
  end
end
