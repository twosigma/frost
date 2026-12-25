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

// Common induction relation for the standalone engine and both shim
// launch policies. Only compare state owned by the current operation.
// In particular, reset does not initialize operand or result registers.
wire [5:0] st = `REF.state_q;
wire [3:0] cls = `REF.dec_q.cls;
wire zero_product = cls == 2 && `REF.zr_q;
always @(posedge i_clk)
  if (seen) begin
    assert (st == `IMP.state_q && st <= 36 && !(st inside {13, 19, 25, 26, 27}));
    if (st != 0) begin
      assert (cls <= 14);
      // Without half arithmetic, only conversions between formats and
      // moves have a half operand or result, and none has both.
      if (`REF.dec_q.src_h) assert (cls inside {5, 12} && !`REF.dec_q.dst_h);
      if (`REF.dec_q.dst_h) assert (cls inside {5, 13});
      assert ({`REF.dec_q,`REF.rm_q,`REF.opa_q,`REF.opb_q,`REF.fli_q} ==
              {`IMP.dec_q,`IMP.rm_q,`IMP.opa_q,`IMP.opb_q,`IMP.fli_q});
      if (!PIPE) assert (`REF.opc_q == `IMP.opc_q);
      if (PIPE) begin
        assert (cls >= 5 && !(st inside {3, 5, 6, 7, 9, 10, 11, 12, 14, 15, 16, 17, 18}));
        assert (!`IMP.eff_sub_q);
      end
    end
    if (st == 1)
      assert (!is_fast_fcvt_dec(
          cls,
          `REF.dec_q.src_d,
          `REF.dec_q.src_h,
          `REF.dec_q.dst_d,
          `REF.dec_q.dst_h,
          `REF.dec_q.int_w,
          `REF.dec_q.int_u,
          `REF.dec_q.alt,
          `REF.opa_q
      ));
    if (st == 2) begin
      if (cls == 7 && !`REF.dec_q.alt) assert (`REF.f2i_special);
      if (cls == 5)
        assert ((`REF.sp_kind != 0) || `REF.ca_q.exp_zero ||
                (!((`REF.dec_q.dst_d && !`REF.dec_q.src_d) ||
                   (!`REF.dec_q.dst_d && !`REF.dec_q.dst_h && `REF.dec_q.src_h)) &&
                 (`REF.ea_q < `REF.emin_p)));
    end
    if (SHIM && st == 33) assert ({`REF.res_q, `REF.flags_q} == {`IMP.res_q, `IMP.flags_q});
    if (st inside {34, 35}) assert (cls == 6);
    if (st == 34) assert (`REF.fast_i2f_abs_q == `IMP.fast_i2f_abs_q);
    if (st == 35)
      assert ({`REF.fast_i2f_lz_q,`REF.fast_i2f_norm_q} ==
              {`IMP.fast_i2f_lz_q,`IMP.fast_i2f_norm_q});
    if (st inside {2,3,4,5,6,7,8,9,10,11,12,14,15,16,17,18,20,21,22,23,24,28,29,30,31,32,36}) begin
      assert (cls inside {0, 1, 2, 3, 4, 5, 7, 14});
      assert ({`REF.ca_q,`REF.ea_q,`REF.f2i_edge_q,`REF.f2i_over_q} ==
              {`IMP.ca_q,`IMP.ea_q,`IMP.f2i_edge_q,`IMP.f2i_over_q});
      if (!PIPE)
        assert ({`REF.cb_q,`REF.cc_q,`REF.eb_q,`REF.ec_q} ==
                {`IMP.cb_q,`IMP.cc_q,`IMP.eb_q,`IMP.ec_q});
      if (st != 2) begin
        assert ({`REF.sr_q,`REF.eff_sub_q,`REF.tiny_q,`REF.inexact_q,`REF.zero_res_q} ==
                {`IMP.sr_q,`IMP.eff_sub_q,`IMP.tiny_q,`IMP.inexact_q,`IMP.zero_res_q});
        assert ({`REF.x_q,`REF.ex_q,`REF.sx_q,`REF.zx_q,`REF.r_q} ==
                {`IMP.x_q,`IMP.ex_q,`IMP.sx_q,`IMP.zx_q,`IMP.r_q});
        if (cls == 2) assert (`REF.zr_q == `IMP.zr_q);
        if (st == 7) assert (`REF.zr_q == `IMP.zr_q);
        if (!(st inside {3, 4, 6})) begin
          if (zero_product && st inside {7,9,10,28,32} && `REF.r_q == 0 &&
              (st == 7 || `REF.zx_q)) begin
            if (st == 32) assert (`REF.zero_res_q);
          end else assert (`REF.e_q == `IMP.e_q);
        end
      end
    end
    if (st == 18) assert (cls == 4 || (!PIPE && cls == 3));
    if (st == 17) assert (cls == 4 || (!PIPE && cls == 3));
    if (st inside {14, 15, 16} || (st == 8 && `REF.ret_q == 1)) assert (cls == 4);
    if (st inside {11, 12}) assert (cls == 3);
    if (st == 8 && `REF.ret_q == 0) assert (cls == 0 || cls == 2);
    if (st == 4) assert (cls inside {0, 3, 4, 5, 7, 14});
    if (st inside {3, 5}) assert (cls == 1 || cls == 2);
    if (st inside {2, 3, 4, 5, 6} && cls <= 3) begin
      assert (`REF.cb_q == `REF.classify(`REF.opb_q, `REF.dec_q.src_d, 1'b0));
      assert (`REF.cc_q == `REF.classify(`REF.opc_q, `REF.dec_q.src_d, 1'b0));
    end
    if (st == 6) assert (cls == 2 && `REF.zr_q && !`REF.r_q);
    if (st == 7) begin
      assert (cls inside {0, 2, 3, 4});
      if (cls == 4) assert (`REF.zx_q && !`REF.zr_q);
      if (zero_product) assert (!`REF.r_q && !`REF.x_q[112]);
    end
    if (cls == 2) begin
      if (st inside {3, 5}) assert (!`REF.zr_q);
      if (st == 8 && `REF.ret_q == 0) assert (!`REF.zr_q);
      assert (!(st inside {4, 11, 12, 14, 15, 16, 17, 18, 20, 21, 22, 23, 24, 36}));
      if (st == 8) assert (`REF.ret_q == 0 || `REF.ret_q == 3);
      if (zero_product) begin
        if (st inside {7, 9}) begin
          assert (!`REF.r_q && (`REF.zx_q == (`REF.x_q == 0)));
        end
        if (st inside {10, 28}) assert (`REF.zx_q == (`REF.r_q == 0));
        if (st inside {8, 29, 30, 31}) assert (`REF.r_q != 0);
        if (st inside {29, 30}) assert (!`REF.r_q[112]);
        if (st == 8) assert (!`REF.sh_x_q && !`REF.r_q[112]);
        if (st == 32 && !`REF.r_q) assert (`REF.zx_q && `REF.zero_res_q);
      end
    end
    if (st inside {20, 21, 36}) assert (cls == 7 || cls == 14);
    if (st inside {22, 23, 24}) assert (cls == 7);
    if (st inside {8, 36}) begin
      assert ({`REF.sh_cnt_q,`REF.sh_x_q,`REF.sh_collapse_q,`REF.ret_q} ==
              {`IMP.sh_cnt_q,`IMP.sh_x_q,`IMP.sh_collapse_q,`IMP.ret_q});
      if (PIPE) assert (!`REF.sh_x_q && `REF.ret_q != 0);
      if (st == 8 && `REF.ret_q == 2) assert (cls == 7 || cls == 14);
    end
    if (st inside {12, 15, 16, 17, 18} || (st == 8 && `REF.ret_q == 1))
      assert ({`REF.q_q, `REF.cnt_q} == {`IMP.q_q, `IMP.cnt_q});
    if (st == 16) assert (`REF.qlast_q == `IMP.qlast_q);
    if (SHIM && st == 18) assert (`REF.rem_nz_q == `IMP.rem_nz_q);
    if (st inside {21, 30}) assert (`REF.round_up_q == `IMP.round_up_q);
    if (st inside {23, 24}) assert (`REF.oor_q == `IMP.oor_q);
  end
if (!PIPE) begin : g_product
  // In the safety tasks the only cut in this multiplier is at the
  // unsigned '*' in each tile. Each edge can choose any feasible value
  // (and many infeasible ones) independently. Equal operand pairs share
  // a choice. The original products always satisfy the zero and range
  // rules, including the short, zero-padded top tiles. Keep the actual
  // offsets, reduction registers, latency and product consumers.
  (* keep *) wire [247:0] ref_terms, imp_terms;
  for (genvar i = 0; i < 2; i++) begin : g_a
    for (genvar j = 0; j < 2; j++) begin : g_b
      localparam int Base = 62 * (i * 2 + j);
      localparam logic [61:0] Max = ((62'd1 << (i ? 26 : 27)) - 1) * ((62'd1 << (j ? 18 : 35)) - 1);
      wire [26:0] a = `REF.u_sig_mul.gen_a_tiles[i].a_tile;
      wire [34:0] b = `REF.u_sig_mul.gen_a_tiles[i].gen_b_tiles[j].b_tile;
      wire [26:0] c = `IMP.g_fma_div.u_sig_mul.gen_a_tiles[i].a_tile;
      wire [34:0] d = `IMP.g_fma_div.u_sig_mul.gen_a_tiles[i].gen_b_tiles[j].b_tile;
      wire [61:0] choice = raw_terms[Base+:62];
      assign ref_terms[Base+:62] = !a || !b ? 0 : !choice || choice > Max ? 1 : choice;
      assign imp_terms[Base+:62] = {a, b} == {c, d} ? ref_terms[Base+:62] : other_terms[Base+:62];
      always @(posedge i_clk)
        if (seen && st == 2) begin
          assert ({a, b} == {c, d});
          if (i) assert (!a[26]);
          if (j) assert (!b[34:18]);
        end
    end
  end
  always @(posedge i_clk)
    if (seen) begin
      if (st inside {2, 3, 5})
        assert ({`REF.mul_a_q, `REF.mul_b_q} == {`IMP.mul_a_q, `IMP.mul_b_q});
      if (st == 3)
        for (int t = 0; t < 4; t++)
        assert (`REF.u_sig_mul.pipe_terms[0][t] == `IMP.g_fma_div.u_sig_mul.pipe_terms[0][t]);
      if (st == 5) begin
        assert (`REF.cnt_q == `IMP.cnt_q && `REF.cnt_q <= 1);
        if (`REF.cnt_q == 1)
          for (int t = 0; t < 2; t++)
          assert (`REF.u_sig_mul.pipe_terms[1][t] == `IMP.g_fma_div.u_sig_mul.pipe_terms[1][t]);
          else assert (`REF.mul_prod == `IMP.mul_prod);
      end
      if (st == 17 && cls == 3) assert (`REF.div_rem_q == `IMP.div_rem_q);
      if (st == 12)
        assert ({`REF.div_rem_q,`REF.div_d1_q,`REF.div_d3_q} ==
                {`IMP.div_rem_q,`IMP.g_fma_div.div_d1_q,`IMP.g_fma_div.div_d3_q});
    end
end
