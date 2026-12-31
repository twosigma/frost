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

// Compile both settings of the real wrapper on each side. The script cuts
// the producers before eligibility, preserving the merge and both LUTs.
module issue_valid_side #(
    parameter bit CL_PRODUCT_WAKEUP = 1'b0
);
  tomasulo_wrapper #(
      .EARLY_LOAD_WAKEUP(1'b1),
      .CL_PRODUCT_WAKEUP(CL_PRODUCT_WAKEUP)
  ) early ();
  tomasulo_wrapper #(
      .EARLY_LOAD_WAKEUP(1'b0),
      .CL_PRODUCT_WAKEUP(CL_PRODUCT_WAKEUP)
  ) late ();
endmodule

// Replaced by the flattened portable wrappers in the proof.
(* blackbox *)
module issue_valid_portable;
endmodule

module issue_valid_pins #(
    parameter bit CL_PRODUCT_WAKEUP = 1'b0
) (
    input logic [3:0] live,
    input logic [1:0] occupied,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] tag0,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] tag1,
    input logic staged,
    input riscv_pkg::fu_complete_t load,
    input riscv_pkg::fu_complete_t store,
    input riscv_pkg::fu_complete_t misaligned,
    input logic sc_valid,
    input logic adapter_pending,
    input riscv_pkg::fu_complete_t mul_out,
    input logic tag_prepared,
    input logic admit
);
  issue_valid_portable p ();
  issue_valid_side x ();
  wire occupied1 = occupied[1];
  wire store_valid = store.valid;
  wire [1:0] p_live, x_live;
  wire riscv_pkg::cdb_broadcast_t p0, p1, x0, x1;
  wire riscv_pkg::cdb_broadcast_t p_late0, p_late1, x_late0, x_late1;
  wire [1:0] p_valid = {p1.valid, p0.valid};
  wire [1:0] x_valid = {x1.valid, x0.valid};
  wire [1:0] p_disabled = {p_late1.valid, p_late0.valid};
  wire [1:0] x_disabled = {x_late1.valid, x_late0.valid};

  // The staged indication replaces load.valid. A store completion owns
  // the result even if all the other eligibility conditions hold.
  wire [4:0] blockers = {sc_valid, misaligned.valid, adapter_pending, !staged, load.exception};
  wire eligible = blockers == 0;
  wire offer = CL_PRODUCT_WAKEUP && mul_out.valid && tag_prepared && admit;
  logic [1:0] expected;
  always_comb begin
    expected = occupied;
    if (eligible && !store.valid) begin
      case (occupied)
        2'b00:   expected = 2'b01;
        default: expected = 2'b11;
      endcase
    end
    if (offer) expected[1] = 1'b1;
    assert (p_live == {2{live != 0}});
    assert (x_live == p_live);
    assert (p_valid == expected);
    assert (x_valid == p_valid);
    if (expected[0]) assert (x0 == p0 && x0.tag == (occupied[0] ? tag0 : load.tag));
    if (CL_PRODUCT_WAKEUP) begin
      if (expected[1]) assert (x1 == p1);
      if (occupied[1] || (occupied[0] && eligible && !store.valid))
        assert (x1.tag == (occupied[1] ? tag1 : load.tag));
    end else begin
      if (expected[1]) assert (x1 == p1 && x1.tag == (occupied[1] ? tag1 : load.tag));
    end
    assert (p_disabled == occupied);
    assert (x_disabled == p_disabled);
    if (occupied[0]) assert (x_late0 == p_late0 && x_late0.tag == tag0);
    if (occupied[1]) assert (x_late1 == p_late1 && x_late1.tag == tag1);
  end

  // Cover every LUT address, including multiple live sources and lane 1
  // occupied alone. Distinct tags make the packet choice visible.
  for (genvar row = 0; row < 16; row++) begin : gen_rows
    always_comb begin
      cover (live == 4'(row) && p_live == x_live);
      if (!CL_PRODUCT_WAKEUP) begin
        cover ({store.valid, eligible, occupied} == 4'(row) && staged != load.valid &&
               tag0 != tag1 && tag0 != load.tag && tag1 != load.tag &&
               p_valid == expected && x_valid == expected &&
               p_disabled == occupied && x_disabled == occupied);
      end
    end
  end
  if (CL_PRODUCT_WAKEUP) begin : gen_product_rows
    for (genvar row = 0; row < 32; row++) begin : gen_row
      always_comb begin
        cover ({offer, store.valid, eligible, occupied} == 5'(row) && staged != load.valid &&
               tag0 != tag1 && tag0 != load.tag && tag1 != load.tag &&
               p_valid == expected && x_valid == expected &&
               p_disabled == occupied && x_disabled == occupied);
      end
    end
  end
  for (genvar n = 0; n < 5; n++) begin : gen_blocker
    always_comb begin
      cover (blockers == (5'b00001 << n) && !store.valid && occupied == 2'b01 && !offer &&
             p_valid == occupied && x_valid == occupied);
    end
  end
endmodule
