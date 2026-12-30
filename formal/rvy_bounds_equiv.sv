/*
 *    Copyright (c) 2026 John Goodacre.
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

// riscv_pkg's capability value, derived fields and bounds decode (ymake, ydrv,
// yderive, ybounds and the root and zero constants) against the reference
// decode and integrity check of rvy_cap_reference, for every address, every
// metadata word and both tag values. There are no assumptions.
module rvy_bounds_equiv (
    input logic             [63:0] addr,
    input logic             [63:0] meta,
    input logic                    tag,
    input riscv_pkg::ydrv_t        fields
);
  rvy_cap_reference::ref_bounds_t ref_b;
  assign ref_b = rvy_cap_reference::ref_decode(addr, meta);

  riscv_pkg::yval_t    v;
  riscv_pkg::ydrv_t    d;
  riscv_pkg::ybounds_t b;
  riscv_pkg::yval_t    v_int;
  riscv_pkg::ydrv_t    d_root;
  assign v = riscv_pkg::ymake(addr, meta, tag);
  assign d = riscv_pkg::ydrv(v);
  assign b = riscv_pkg::ybounds(v.addr, v.meta, d);
  assign v_int = riscv_pkg::ymake(addr, 64'd0, 1'b0);
  assign d_root = riscv_pkg::yderive(riscv_pkg::YRootMeta);

  // Check both speculative corrections before selection and integrity
  // masking, even for arbitrary stored fields. Shift down, adjust the
  // prefix and shift back to provide a reference for the masked adders.
  riscv_pkg::ycand_t candidates;
  logic [6:0] shift;
  logic [64:0] high, bottom, limit, b0, b1, t0, t1;
  always_comb begin
    candidates = riscv_pkg::ybounds_cand(addr, meta, fields);
    shift = 7'(fields.e) + 7'd14;
    high = {1'b0, addr} >> shift;
    bottom = 65'({meta[13:3], meta[26] ? meta[2:0] : 3'b0}) << fields.e;
    limit = 65'({fields.t_msb, meta[25:17], meta[26] ? meta[16:14] : 3'b0}) << fields.e;
    b0 = ((high + 65'(fields.b_hi)) << shift) | bottom;
    b1 = ((high - 65'(!fields.b_hi)) << shift) | bottom;
    t0 = ((high + 65'(fields.t_hi)) << shift) | limit;
    t1 = ((high - 65'(!fields.t_hi)) << shift) | limit;
    if (fields.e < 51) begin
      if ((t0[64:63] - {1'b0, b0[63]}) > 2'b01) t0[64] = !t0[64];
      if ((t1[64:63] - {1'b0, b1[63]}) > 2'b01) t1[64] = !t1[64];
    end
    p_candidates :
    assert (candidates == {t0, t1, b0[63:0], b1[63:0], (14'(addr >> fields.e) < fields.r)});
  end

  always_comb begin
    // The value holds its architectural fields unchanged, and its width is
    // the one the carriers are sized from.
    p_fields : assert (v.addr == addr && v.meta == meta && v.ctag == tag);
    p_drv_width : assert ($bits(riscv_pkg::ydrv_t) == riscv_pkg::YDrvW);
    p_val_width : assert ($bits(riscv_pkg::yval_t) == riscv_pkg::YValW);
    // An integer, zero metadata and no tag, is zero above the address.
    p_integer_is_zero_extended : assert (v_int[riscv_pkg::YValW-1:64] == '0);
    // The constants: zero metadata and the Infinite capability decode to the
    // same derived fields; the Infinite capability is the reference's (P set
    // only with Zyhybrid), passes integrity and has bounds [0, 2^64].
    p_zero_derived : assert (riscv_pkg::yderive(64'd0) == riscv_pkg::YDrvZero);
    p_root_derived : assert (d_root == riscv_pkg::YDrvZero);
    p_root_meta : assert (riscv_pkg::YRootMeta == rvy_cap_reference::RefRootMeta);
    p_root_wellformed : assert (!rvy_cap_reference::ref_mal(riscv_pkg::YRootMeta));
    p_root_value :
    assert (riscv_pkg::YRootVal == riscv_pkg::ymake(64'd0, riscv_pkg::YRootMeta, 1'b1));
    if (meta == riscv_pkg::YRootMeta) begin
      p_root_bounds : assert (b.valid && b.base == 64'd0 && b.top == {1'b1, 64'd0});
    end
    // The derived fields.
    p_malformed : assert (d.malformed == ref_b.mal);
    if (!ref_b.mal) begin
      p_exponent : assert (d.e == ref_b.e);
      p_t_msb : assert (d.t_msb == ref_b.t[13:12]);
      p_r : assert (d.r == ref_b.r);
      p_t_hi : assert (d.t_hi == ref_b.t_hi);
      p_b_hi : assert (d.b_hi == ref_b.b_hi);
    end
    // The decoded bounds.
    p_valid : assert (b.valid == !ref_b.mal);
    p_base : assert (b.base == ref_b.base);
    p_top : assert (b.top == ref_b.top);
  end
endmodule : rvy_bounds_equiv
