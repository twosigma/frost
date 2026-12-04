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

// The capability helpers of riscv_pkg against the SystemVerilog generated
// from the CHERI Alliance Sail model (sailref/rvy_entry.sail, group 1), for
// every 128-bit capability: integrity (yderive's malformed), the bounds
// decode (ybounds), and the forms the capability unit gives YBASER, YTOPR and
// YLENR.
module rvy_sail_bounds_miter (
    input logic [63:0] addr,
    input logic [63:0] meta
);
  t_RvyG1 r;
  sail_toplevel u_ref (
      .arg0(meta),
      .arg1(addr),
      .sail_return(r)
  );
  riscv_pkg::ydrv_t    d;
  riscv_pkg::ybounds_t bb;
  logic [64:0] len65;
  assign d = riscv_pkg::yderive(meta);
  assign bb = riscv_pkg::ybounds(addr, meta, d);
  assign len65 = bb.top - {1'b0, bb.base};
  always_comb begin
    p_malformed : assert (d.malformed == r.malformed);
    p_valid : assert (bb.valid == r.bounds_valid);
    p_base : assert (bb.base == r.base);
    p_top : assert (bb.top == r.top);
    p_ybaser : assert (bb.base == r.ybaser);
    p_ytopr : assert ((bb.top[64] ? 64'hFFFF_FFFF_FFFF_FFFF : bb.top[63:0]) == r.ytopr);
    p_ylenr : assert ((len65[64] ? 64'hFFFF_FFFF_FFFF_FFFF : len65[63:0]) == r.ylenr);
  end
endmodule
