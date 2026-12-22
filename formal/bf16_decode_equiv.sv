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

module bf16_decode_equiv (
    input logic [31:0] x,
    input logic [ 8:0] vt,
    input logic [15:0] vl,
    start
);
  import riscv_pkg::*;
  wire n = (x & 32'hfc0ff07f) == 32'h480e9057;
  wire w = (x & 32'hfc0ff07f) == 32'h48069057;
  wire vv = (x & 32'hfc00707f) == 32'hec001057;
  wire vf = (x & 32'hfc00707f) == 32'hec005057;
  wire sn = (x & 32'hfff0007f) == 32'h44800053;
  wire sw = (x & 32'hfff0007f) == 32'h40600053;
  wire enabled = VectorZvfbfmin && (n || w || ((vv || vf) && Zfbfmin && VectorZvfbfwma));
  wire [2:0] lm = vt[2:0];
  instr_op_e op, scalar;
  logic bad, scalar_bad;
  instr_decoder #(
      .VECTOR(1)
  ) id (
      .i_instr(instr_t'(x)),
      .i_cbo_inval_flush(1'b0),
      .o_instr_op(op),
      .o_illegal(bad)
  );
  instr_decoder #(
      .VECTOR(0)
  ) no_v (
      .i_instr(instr_t'(x)),
      .i_cbo_inval_flush(1'b0),
      .o_instr_op(scalar),
      .o_illegal(scalar_bad)
  );

  // Use untruncated register intervals. Fractions occupy a single
  // register but do not permit high-end widening aliases.
  int unsigned d, a, b, small_group, large_group, ds, asize;
  logic interval_bad;
  always_comb begin
    d = int'(x[11:7]);
    a = int'(x[24:20]);
    b = int'(x[19:15]);
    small_group = lm == 2 ? 4 : lm == 1 ? 2 : 1;
    large_group = lm >= 6 ? 1 : 2 * small_group;
    ds = n ? small_group : large_group;
    asize = n ? large_group : small_group;
    interval_bad = vt[8] || vt[5:3] != 1 || (lm >= 3 && lm <= 5) ||
        (d & (ds-1)) != 0 || d + ds > 32 || (a & (asize-1)) != 0 || a + asize > 32 ||
        (!x[25] && (d == 0 || a == 0 || (vv && b == 0)));
    if (vv)
      interval_bad |= (b & (small_group-1)) != 0 || b + small_group > 32 ||
          (b < d + ds && d < b + small_group);
    if (d < a + asize && a < d + ds)
      interval_bad |= !(n && d == a) && !(w && lm < 3 && d + ds == a + asize);

    assert (vector_bf16(x) == enabled);
    assert (vector_bf16_mac(x) == (enabled && (vv || vf)));
    assert (vector_bf16_narrow(x) == (enabled && n));
    if (w || n || vv || vf) begin
      assert (vector_fp_ok(x) == enabled);
      assert (bad == !enabled && scalar_bad);
      if (enabled) begin
        assert (op == (vf ? VARITH_F : VARITH));
        assert (vector_restart_ok(x) == {x[19:15] == 0, 1'b1});
      end
    end
    if (sn || sw) begin
      assert (bad == (!Zfbfmin || x[14:12] == 5 || x[14:12] == 6));
      assert (scalar_bad == bad);
      if (!bad) assert (scalar == op && op == (sn ? FCVT_BF16_S : FCVT_S_BF16));
    end
    if (x inside {32'h4a2e10d7, 32'h4a2ed0d7, 32'hea621457, 32'h402010d7}) assert (bad);
    if (x == 32'h422010d7) assert (!bad && op == VTOF);
    cover (n && !x[25] && bad == !VectorZvfbfmin);
    cover (vf && !x[25] && x[19:15] == 0 && scalar_bad);
    cover (sn && x[14:12] == 7 && bad == !Zfbfmin);
  end

  for (genvar width = 128; width <= 512; width *= 2) begin : g_vlen
    logic illegal;
    int unsigned capacity;
    vec_arith_legality #(
        .VLEN(width)
    ) geometry (
        .i_vtype(vt),
        .i_insn(x),
        .i_vl(vl),
        .i_vstart(start),
        .o_illegal(illegal)
    );
    always_comb begin
      capacity = lm == 6 ? width / 64 : lm == 7 ? width / 32 : (width / 16) * small_group;
      assert (geometry.fp_ok == vector_fp_ok(x));
      assert ((illegal || vector_partial_group(
          x[6:0], vl[1:0], start[1:0]
      )) == vector_arith_illegal(
          vt, x, width, vl, start
      ));
      if (enabled)
        assert (illegal == (interval_bad || int'(vl) > capacity || int'(start) >= capacity));
      if (x == 32'h4a2e90d7 && vt == 8 && vl == 1 && start == 0) begin
        assert (!illegal && !vector_arith_illegal(vt, x, width, vl, start));
        assert (bad == !VectorZvfbfmin && geometry.fp_ok == VectorZvfbfmin);
        cover (!illegal && bad == !VectorZvfbfmin);
      end
      if (VectorZvfbfmin) begin
        cover (w && a == 10 && d == 8 && lm == 1 && !illegal);
        cover (n && d == a && lm == 2 && start == 9 && !illegal);
      end
      if (Bf16Mac) begin
        cover (vv && a == 10 && b == 4 && d == 8 && vt == 9 && vl == 1 && start == 0 && illegal);
        cover (vf && x[19:15] == 0 && !x[25] && lm == 2 && !illegal);
      end
    end
  end
endmodule
