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

// The subset test of riscv_pkg, composed as the capability unit composes it
// for YSS and YBLD (rvy_cap_unit.sv), against the SystemVerilog generated
// from the CHERI Alliance Sail model (sailref/rvy_entry.sail, group 5), for
// every pair of capabilities. The composition below is a copy of the unit's
// and is trusted to be one.
module rvy_sail_subset_miter (
    input logic        tag1,
    input logic [63:0] addr1,
    input logic [63:0] meta1,
    input logic        tag2,
    input logic [63:0] addr2,
    input logic [63:0] meta2
);
  t_RvyG5 r;
  sail_toplevel u_ref (
      .arg0(tag1),
      .arg1(meta1),
      .arg2(addr1),
      .arg3(tag2),
      .arg4(meta2),
      .arg5(addr2),
      .sail_return(r)
  );
  riscv_pkg::ydrv_t d1, d2;
  riscv_pkg::ybounds_t b1, b2;
  logic subset, tag_bld;
  always_comb begin
    d1 = riscv_pkg::yderive(meta1);
    d2 = riscv_pkg::yderive(meta2);
    b1 = riscv_pkg::ybounds(addr1, meta1, d1);
    b2 = riscv_pkg::ybounds(addr2, meta2, d2);
    subset = riscv_pkg::ysubset_dec(b2, meta2, b1, meta1);
    tag_bld = tag1 && !meta1[riscv_pkg::YMetaCT] && subset && !d2.malformed;
    p_yss : assert (((tag1 == tag2) && subset) == r.yss);
    p_ybld : assert ({tag_bld, meta2, addr2} == {r.ybld.tag, r.ybld.meta, r.ybld.addr});
  end
endmodule
