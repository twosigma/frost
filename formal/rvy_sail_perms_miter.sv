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

// The permission word of riscv_pkg (yperms_word with yderive's integrity
// result, as the capability unit forms YPERMR) against the SystemVerilog
// generated from the CHERI Alliance Sail model (sailref/rvy_entry.sail, group
// 3a), for every capability.
module rvy_sail_perms_miter (
    input logic        tag,
    input logic [63:0] addr,
    input logic [63:0] meta
);
  logic [63:0] r;
  sail_toplevel u_ref (
      .arg0(tag),
      .arg1(meta),
      .arg2(addr),
      .sail_return(r)
  );
  riscv_pkg::ydrv_t d;
  assign d = riscv_pkg::yderive(meta);
  always_comb begin
    p_ypermr : assert (riscv_pkg::yperms_word(meta, d.malformed) == r);
  end
endmodule
