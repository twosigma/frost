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


/*
  VRF-native Zvvm 0.9.0 matrix multiply-accumulate executor.

  Operates exclusively on engine VRF read ports 0..2 and write port 0:
    - Read 0: Matrix B panel register v[vs2 + s]
    - Read 1: Matrix A panel register v[vs1 + s]
    - Read 2: Accumulator C column register v[vd + j]
    - Write 0: Updated accumulator C column register v[vd + j]

  Integer matrix multiply (INT_EN = 1) executes vwmmacc.vv (int16),
  vqmmacc.vv (int8), and v8wmmacc.vv (int4) across all four {altfmt_B, altfmt_A}
  signedness combinations at one full C column per active cycle:
    - int8 / int4: 2 products per 27x18 signed pre-add DSP (32 MACs/cycle at
      VLEN=256, 16 MACs/cycle at VLEN=128) with carry-folded borrow correction.
    - int16: 1 17x17 signed product per DSP (16 MACs/cycle at VLEN=256,
      8 MACs/cycle at VLEN=128), reusing the same pair adders with no
      inter-pair crossbar.

  A/B registers advance at T_next_t0 - 2 to match the two-cycle registered VRF
  read latency (vec_vrf + rf_rdata_q) without extra VLEN-wide snapshot storage.
  C reads occur at t4 and writes commit at t7 (pre-edge RBW), so non-final
  passes pad short N < C_INT_INTERVAL with max(0, C_INT_INTERVAL - N) bubbles.
*/
module vec_matrix_exec #(
    parameter  int unsigned VLEN    = 256,
    parameter  bit          INT_EN  = 1'b1,
    parameter  bit          BF16_EN = 1'b0,
    localparam int unsigned Bytes   = VLEN / 8
) (
    input  logic                       i_clk,
    input  logic                       i_rst,
    input  logic                       i_valid,
    input  logic [     31:0]           i_insn,
    input  logic [      2:0]           i_lmul,
    input  logic [     15:0]           i_vl,
    input  logic [      1:0]           i_altfmt,
    input  logic [      2:0]           i_frm,
    output logic                       o_idle,
    output logic [      3:0][     4:0] o_raddr,
    input  logic [      3:0][VLEN-1:0] i_rdata,
    output logic                       o_we,
    output logic [      4:0]           o_waddr,
    output logic [ VLEN-1:0]           o_wdata,
    output logic [Bytes-1:0]           o_wbe,
    output logic                       o_flags_valid,
    output logic [      4:0]           o_flags
);

  localparam int unsigned Rows = VLEN / 32;
  localparam int unsigned Pairs = Rows / 2;
  localparam int unsigned ColBits = $clog2(Rows);
  // C read at t4 -> VRF write at t7 (distance 3); earliest next read of the
  // same column is t8 (t4 + 4) under pre-edge read-before-write VRF timing.
  localparam int unsigned CIntInterval = 4;

  if (INT_EN) begin : gen_int_exec
    typedef enum logic [2:0] {
      ST_IDLE,
      ST_EMPTY,
      ST_PRE0,
      ST_PRE1,
      ST_RUN,
      ST_DRAIN
    } state_e;

    state_e state_q;
    logic   busy_q;
    logic [4:0] vd_q, raddr0_q, raddr1_q;
    logic is_i16_q, is_i4_q, signed_a_q, signed_b_q;
    logic [2:0] lmul_m1_q, s_q;
    logic half_q;
    logic [ColBits:0] n_cols_q, slot_q;

    // Decode incoming instruction geometry on pop cycle p.
    logic [15:0] n_raw;
    logic [ColBits:0] n_clamped;
    logic [2:0] lmul_m1_d;
    assign n_raw = i_vl >> i_lmul[1:0];
    assign n_clamped = (n_raw > 16'(Rows)) ? (ColBits + 1)'(Rows) : n_raw[ColBits:0];
    always_comb begin
      unique case (i_lmul[1:0])
        2'd0:    lmul_m1_d = 3'd0;
        2'd1:    lmul_m1_d = 3'd1;
        2'd2:    lmul_m1_d = 3'd3;
        default: lmul_m1_d = 3'd7;
      endcase
    end

    // Sequencer pass geometry and next-step A/B prefetch trigger.
    logic [ColBits:0] pass_len, pass_end, prefetch_slot;
    logic is_last_pass, will_advance_ab, prefetch_next_ab;
    assign pass_len = (n_cols_q < (ColBits + 1)'(CIntInterval)) ?
        (ColBits + 1)'(CIntInterval) : n_cols_q;
    assign is_last_pass = (s_q == lmul_m1_q) && (!is_i4_q || half_q);
    assign pass_end = is_last_pass ? (n_cols_q - (ColBits + 1)'(1)) :
        (pass_len - (ColBits + 1)'(1));
    assign prefetch_slot = pass_len - (ColBits + 1)'(3);
    assign will_advance_ab = !is_last_pass && (!is_i4_q || half_q);
    assign prefetch_next_ab = (state_q == ST_RUN) && will_advance_ab && (slot_q == prefetch_slot);

    // Stage t0 beat metadata.
    logic t0_valid, t0_last;
    (* max_fanout = 32 *) logic [ColBits-1:0] t0_j;
    logic [4:0] t0_vd;
    assign t0_valid = (state_q == ST_RUN) && (slot_q < n_cols_q);
    assign t0_j     = slot_q[ColBits-1:0];
    assign t0_vd    = vd_q + 5'(t0_j);
    assign t0_last  = (state_q == ST_RUN) && is_last_pass && (slot_q == pass_end);

    // Pipeline control registers (t1..t7).
    logic t1_valid_q, t2_valid_q, t3_valid_q, t4_valid_q, t5_valid_q, t6_valid_q, w_we_q;
    logic t1_last_q, t2_last_q, t3_last_q, t4_last_q, t5_last_q, t6_last_q, w_last_q;
    logic [4:0] t1_vd_q, t2_vd_q, t3_vd_q, t4_vd_q, t5_vd_q, t6_vd_q, w_waddr_q;
    logic [VLEN-1:0] w_wdata_q;

    // Reset-bearing control state and pipeline valid bits.
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        state_q    <= ST_IDLE;
        busy_q     <= 1'b0;
        t1_valid_q <= 1'b0;
        t2_valid_q <= 1'b0;
        t3_valid_q <= 1'b0;
        t4_valid_q <= 1'b0;
        t5_valid_q <= 1'b0;
        t6_valid_q <= 1'b0;
        w_we_q     <= 1'b0;
        t1_last_q  <= 1'b0;
        t2_last_q  <= 1'b0;
        t3_last_q  <= 1'b0;
        t4_last_q  <= 1'b0;
        t5_last_q  <= 1'b0;
        t6_last_q  <= 1'b0;
        w_last_q   <= 1'b0;
      end else begin
        t1_valid_q <= t0_valid;
        t2_valid_q <= t1_valid_q;
        t3_valid_q <= t2_valid_q;
        t4_valid_q <= t3_valid_q;
        t5_valid_q <= t4_valid_q;
        t6_valid_q <= t5_valid_q;
        w_we_q     <= t6_valid_q;

        t1_last_q  <= t0_last;
        t2_last_q  <= t1_last_q;
        t3_last_q  <= t2_last_q;
        t4_last_q  <= t3_last_q;
        t5_last_q  <= t4_last_q;
        t6_last_q  <= t5_last_q;
        w_last_q   <= t6_last_q;

        unique case (state_q)
          ST_IDLE: begin
            if (i_valid) begin
              busy_q  <= 1'b1;
              state_q <= (n_clamped == '0) ? ST_EMPTY : ST_PRE0;
            end
          end
          ST_EMPTY: begin
            busy_q  <= 1'b0;
            state_q <= ST_IDLE;
          end
          ST_PRE0: state_q <= ST_PRE1;
          ST_PRE1: state_q <= ST_RUN;
          ST_RUN: begin
            if (t0_last) state_q <= ST_DRAIN;
          end
          ST_DRAIN: begin
            if (w_last_q) begin
              busy_q  <= 1'b0;
              state_q <= ST_IDLE;
            end
          end
          default: begin
            busy_q  <= 1'b0;
            state_q <= ST_IDLE;
          end
        endcase
      end
    end

    // Reset-free sequencer metadata and address registers.
    always_ff @(posedge i_clk) begin
      if (state_q == ST_IDLE && i_valid) begin
        vd_q       <= i_insn[11:7];
        raddr0_q   <= i_insn[24:20];
        raddr1_q   <= i_insn[19:15];
        is_i16_q   <= (i_insn[27:26] == 2'b01);
        is_i4_q    <= (i_insn[27:26] == 2'b11);
        signed_a_q <= !i_altfmt[0];
        signed_b_q <= !i_altfmt[1];
        lmul_m1_q  <= lmul_m1_d;
        n_cols_q   <= n_clamped;
        s_q        <= 3'd0;
        half_q     <= 1'b0;
        slot_q     <= '0;
      end else if (state_q == ST_RUN) begin
        if (prefetch_next_ab) begin
          raddr0_q <= raddr0_q + 5'd1;
          raddr1_q <= raddr1_q + 5'd1;
        end
        if (!t0_last) begin
          if (slot_q == pass_end) begin
            slot_q <= '0;
            if (is_i4_q && !half_q) begin
              half_q <= 1'b1;
            end else begin
              half_q <= 1'b0;
              s_q    <= s_q + 3'd1;
            end
          end else begin
            slot_q <= slot_q + (ColBits + 1)'(1);
          end
        end
      end

      t1_vd_q   <= t0_vd;
      t2_vd_q   <= t1_vd_q;
      t3_vd_q   <= t2_vd_q;
      t4_vd_q   <= t3_vd_q;
      t5_vd_q   <= t4_vd_q;
      t6_vd_q   <= t5_vd_q;
      w_waddr_q <= t6_vd_q;
    end

    // Selected 32-bit B column word at t0 (4:1 mux at VLEN=128, 8:1 at VLEN=256).
    logic [31:0] b_word;
    assign b_word = i_rdata[0][32*t0_j+:32];

    // Row-pair DSP array (Pairs x 4 DSP48E2: 16 at VLEN=256, 8 at VLEN=128)
    // and carry-folded t4..t6 row reduction/accumulation.
    logic [VLEN-1:0] c_next_comb;
    for (genvar p = 0; p < Pairs; p++) begin : gen_pair
      logic [31:0] a_lo_word, a_hi_word;
      assign a_lo_word = i_rdata[1][32*(2*p)+:32];
      assign a_hi_word = i_rdata[1][32*(2*p+1)+:32];

      logic [143:0] dsp_p_vec;

      for (genvar k = 0; k < 4; k++) begin : gen_dsp
        localparam int unsigned K16 = k % 2;
        localparam bit HighRow16 = (k >= 2);

        logic [3:0] a_lo_nib, a_hi_nib, b_nib;
        logic [7:0] a_lo_byte, a_hi_byte, b_byte;
        logic [15:0] a16_raw, b16_raw;
        logic signed [8:0] a_lo_s, a_hi_s, b_s;
        logic signed [16:0] a16_s, b16_s;
        logic signed [26:0] dsp_d_comb, dsp_a_comb;
        logic signed [17:0] dsp_b_comb;

        assign a_lo_nib = half_q ? a_lo_word[16+4*k+:4] : a_lo_word[4*k+:4];
        assign a_hi_nib = half_q ? a_hi_word[16+4*k+:4] : a_hi_word[4*k+:4];
        assign b_nib = half_q ? b_word[16+4*k+:4] : b_word[4*k+:4];
        assign a_lo_byte = a_lo_word[8*k+:8];
        assign a_hi_byte = a_hi_word[8*k+:8];
        assign b_byte = b_word[8*k+:8];
        assign a16_raw = HighRow16 ? a_hi_word[16*K16+:16] : a_lo_word[16*K16+:16];
        assign b16_raw = b_word[16*K16+:16];

        assign a_lo_s = is_i4_q ? $signed(
            {{5{signed_a_q && a_lo_nib[3]}}, a_lo_nib}
        ) : $signed(
            {signed_a_q && a_lo_byte[7], a_lo_byte}
        );
        assign a_hi_s = is_i4_q ? $signed(
            {{5{signed_a_q && a_hi_nib[3]}}, a_hi_nib}
        ) : $signed(
            {signed_a_q && a_hi_byte[7], a_hi_byte}
        );
        assign b_s = is_i4_q ? $signed(
            {{5{signed_b_q && b_nib[3]}}, b_nib}
        ) : $signed(
            {signed_b_q && b_byte[7], b_byte}
        );

        assign a16_s = $signed({signed_a_q && a16_raw[15], a16_raw});
        assign b16_s = $signed({signed_b_q && b16_raw[15], b16_raw});

        assign dsp_d_comb = is_i16_q ? 27'sd0 : $signed({a_hi_s, 18'd0});
        assign dsp_a_comb = is_i16_q ? $signed(
            {{10{a16_s[16]}}, a16_s}
        ) : $signed(
            {{18{a_lo_s[8]}}, a_lo_s}
        );
        assign dsp_b_comb = is_i16_q ? $signed({b16_s[16], b16_s}) : $signed({{9{b_s[8]}}, b_s});

        // Reset-free DSP48E2 pipeline: A1/D/B1 (t1) -> AD/B2 (t2) -> M (t3) -> P (t4).
        logic signed [26:0] dsp_d1_q, dsp_a1_q, dsp_ad_comb, dsp_ad_q;
        logic signed [17:0] dsp_b1_q, dsp_b2_q;
        (* use_dsp = "yes" *) logic signed [44:0] dsp_m_comb;
        logic signed [44:0] dsp_m_q, dsp_p_q;

        assign dsp_ad_comb = dsp_d1_q + dsp_a1_q;
        assign dsp_m_comb  = dsp_ad_q * dsp_b2_q;

        always_ff @(posedge i_clk) begin
          dsp_d1_q <= dsp_d_comb;
          dsp_a1_q <= dsp_a_comb;
          dsp_b1_q <= dsp_b_comb;
          dsp_ad_q <= dsp_ad_comb;
          dsp_b2_q <= dsp_b1_q;
          dsp_m_q  <= dsp_m_comb;
          dsp_p_q  <= dsp_m_q;
        end

        assign dsp_p_vec[k*36+:36] = dsp_p_q[35:0];

        logic unused_dsp_hi;
        assign unused_dsp_hi = &{1'b0, dsp_p_q[44:36]};
      end

      // Register both stages of the four-DSP reduction.
      logic [31:0] pair0_even_d, pair0_even_q;
      logic [18:0] pair1_even_d, pair1_even_q;
      logic [18:0] pair0_odd_d, pair0_odd_q;
      logic [31:0] pair1_odd_d, pair1_odd_q;
      logic [1:0] corr_odd_d, corr_odd_q;
      logic [31:0] dot_even_d, dot_odd_d, dot_even_q, dot_odd_q;

      vec_matrix_int_reduce u_reduce (
          .i_is_i16(is_i16_q),
          .i_prod(dsp_p_vec),
          .o_pair0_even(pair0_even_d),
          .o_pair1_even(pair1_even_d),
          .o_pair0_odd(pair0_odd_d),
          .o_pair1_odd(pair1_odd_d),
          .o_corr_odd(corr_odd_d),
          .i_pair0_even(pair0_even_q),
          .i_pair1_even(pair1_even_q),
          .i_pair0_odd(pair0_odd_q),
          .i_pair1_odd(pair1_odd_q),
          .i_corr_odd(corr_odd_q),
          .o_dot_even(dot_even_d),
          .o_dot_odd(dot_odd_d)
      );

      always_ff @(posedge i_clk) begin
        pair0_even_q <= pair0_even_d;
        pair1_even_q <= pair1_even_d;
        pair0_odd_q  <= pair0_odd_d;
        pair1_odd_q  <= pair1_odd_d;
        corr_odd_q   <= corr_odd_d;
        dot_even_q   <= dot_even_d;
        dot_odd_q    <= dot_odd_d;
      end

      // Stage t6: accumulate against old C column arriving on i_rdata[2].
      assign c_next_comb[32*(2*p)+:32]   = i_rdata[2][32*(2*p)+:32] + dot_even_q;
      assign c_next_comb[32*(2*p+1)+:32] = i_rdata[2][32*(2*p+1)+:32] + dot_odd_q;
    end

    always_ff @(posedge i_clk) begin
      w_wdata_q <= c_next_comb;
    end

    logic ab_read_en;
    assign ab_read_en    = (state_q == ST_PRE0) || (state_q == ST_PRE1) || (state_q == ST_RUN);
    assign o_idle        = !busy_q;
    assign o_raddr[0]    = ab_read_en ? raddr0_q : 5'd0;
    assign o_raddr[1]    = ab_read_en ? raddr1_q : 5'd0;
    assign o_raddr[2]    = t4_valid_q ? t4_vd_q : 5'd0;
    assign o_raddr[3]    = 5'd0;
    assign o_we          = w_we_q;
    assign o_waddr       = w_waddr_q;
    assign o_wdata       = w_wdata_q;
    assign o_wbe         = w_we_q ? '1 : '0;
    assign o_flags_valid = 1'b0;
    assign o_flags       = 5'd0;

    logic unused_int_only;
    assign unused_int_only = &{1'b0, BF16_EN, i_insn[31:28], i_insn[25], i_insn[14:12], i_insn[6:0],
                               i_lmul[2], i_frm, i_rdata[3]};

`ifndef SYNTHESIS
`ifndef FORMAL
    logic mx_reset_seen_q;
    initial mx_reset_seen_q = 1'b0;
    logic [CIntInterval-2:0] c_rd_valid_hist_q;
    logic [5*(CIntInterval-1)-1:0] c_rd_addr_hist_q;
    always @(posedge i_clk) begin
      if (i_rst) begin
        mx_reset_seen_q   <= 1'b1;
        c_rd_valid_hist_q <= '0;
      end else begin
        c_rd_valid_hist_q <= {c_rd_valid_hist_q[CIntInterval-3:0], t4_valid_q};
      end
      c_rd_addr_hist_q <= {c_rd_addr_hist_q[5*(CIntInterval-2)-1:0], o_raddr[2]};
    end
    always @(posedge i_clk) begin
      if (mx_reset_seen_q && !i_rst) begin
        p_mx_c_interval :
        assert (!t4_valid_q ||
                (!((t5_valid_q && (t5_vd_q == t4_vd_q)) ||
                   (t6_valid_q && (t6_vd_q == t4_vd_q)) ||
                   (w_we_q && (w_waddr_q == t4_vd_q)))))
        else $error("vec_matrix_exec: C column RAW hazard on v%0d", t4_vd_q);
        p_mx_c_distance :
        assert (w_we_q == c_rd_valid_hist_q[CIntInterval-2] &&
                (!w_we_q || (w_waddr_q == c_rd_addr_hist_q[5*(CIntInterval-2)+:5])))
        else $error("vec_matrix_exec: CIntInterval disagrees with raddr[2]-to-o_we latency");
      end
    end
`endif
`endif
  end else begin : gen_no_exec
    assign o_idle        = 1'b1;
    assign o_raddr       = '0;
    assign o_we          = 1'b0;
    assign o_waddr       = 5'd0;
    assign o_wdata       = '0;
    assign o_wbe         = '0;
    assign o_flags_valid = 1'b0;
    assign o_flags       = 5'd0;
    logic unused_disabled;
    assign unused_disabled = &{1'b0, BF16_EN, i_clk, i_rst, i_valid, i_insn, i_lmul, i_vl,
                               i_altfmt, i_frm, i_rdata};
  end

endmodule
