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

// The bounds-setting helpers of riscv_pkg, composed as the capability unit
// composes them for YBNDSW, YBNDSRW and YAMASK (rvy_cap_unit.sv, stages P and
// A and the integrity check at its result), against the SystemVerilog
// generated from the CHERI Alliance Sail model (sailref/rvy_entry.sail, group
// 4), for every capability and length. The composition below is a copy of
// the unit's and is trusted to be one; rvy_cap_unit_sail_formal.sv is the
// check of the unit itself.
module rvy_sail_setbounds_miter (
    input logic        tag,
    input logic [63:0] addr,
    input logic [63:0] meta,
    input logic [63:0] len
);
  t_RvyG4 r;
  sail_toplevel u_ref (
      .arg0(tag),
      .arg1(meta),
      .arg2(addr),
      .arg3(len),
      .sail_return(r)
  );
  riscv_pkg::ydrv_t d, d_new;
  riscv_pkg::ybounds_t b1;
  riscv_pkg::ysetb_t sb, sb0;
  logic [64:0] top;
  logic [63:0] meta_new;
  logic in_bounds, tag_w, tag_rw;
  always_comb begin
    d = riscv_pkg::yderive(meta);
    b1 = riscv_pkg::ybounds(addr, meta, d);
    top = {1'b0, addr} + {1'b0, len};
    sb = riscv_pkg::ysetbounds(addr, len, top, riscv_pkg::ysb_e(len));
    in_bounds = b1.valid && (addr >= b1.base) && (top <= b1.top);
    meta_new = {meta[63:27], sb.bnd};
    d_new = riscv_pkg::yderive(meta_new);
    tag_w = tag && !meta[riscv_pkg::YMetaCT] && in_bounds && sb.exact && !d_new.malformed;
    tag_rw = tag && !meta[riscv_pkg::YMetaCT] && in_bounds && !d_new.malformed;
    // YAMASK: the encoding of [0, len).
    sb0 = riscv_pkg::ysetbounds(64'd0, len, {1'b0, len}, riscv_pkg::ysb_e(len));
    p_ybndsw : assert ({tag_w, meta_new, addr} == {r.ybndsw.tag, r.ybndsw.meta, r.ybndsw.addr});
    p_ybndsrw :
    assert ({tag_rw, meta_new, addr} == {r.ybndsrw.tag, r.ybndsrw.meta, r.ybndsrw.addr});
    p_yamask : assert (riscv_pkg::yamask(sb0) == r.yamask);
  end
endmodule
