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


// The file reserves identity zero. Every other input bit is independent.
// Subtracting one clears the first set bit and sets all bits below it.
// Isolate the bit that was cleared, then check the numerical result by
// decoding it back to a singleton with no dependence on the DUT one-hot.
module imsic_priority_case #(
    parameter int unsigned NUM_IDS = 63
) (
    input logic [NUM_IDS:1] i_mask
);
  localparam int unsigned Width = NUM_IDS + 1;
  logic [NUM_IDS:0] mask, expected, onehot;
  logic [$clog2(Width)-1:0] top;
  assign mask = {i_mask, 1'b0};
  assign expected = mask & ~(mask - 1'b1);
  imsic_priority #(
      .NUM_IDS(NUM_IDS)
  ) dut (
      .i_candidates(mask),
      .o_top(top),
      .o_onehot(onehot)
  );

  always_comb begin
    p_selection : assert (onehot == expected);
    p_empty : assert ((top == 0) == (mask == 0));
    p_identity : assert (mask == 0 || (Width'(1) << top) == expected);
    c_empty : cover (mask == 0 && onehot == 0 && top == 0);
    c_first : cover (&i_mask && top == 1 && onehot[1]);
    c_last : cover (top == NUM_IDS && onehot[NUM_IDS]);
  end
  if (NUM_IDS > 64) begin : gen_boundary
    always_comb begin
      c_both : cover (mask[63] && mask[64] && top == 63 && onehot[63]);
      c_next : cover (mask[64] && mask[NUM_IDS] && top == 64 && onehot[64]);
    end
  end
endmodule

// Each projection of the free vector ranges over its entire legal domain.
module imsic_priority_formal (
    input logic [2047:1] i_candidates
);
  imsic_priority_case #(.NUM_IDS(63)) cpu (.i_mask(i_candidates[63:1]));
  imsic_priority_case #(.NUM_IDS(191)) three_words (.i_mask(i_candidates[191:1]));
  imsic_priority_case #(.NUM_IDS(511)) eight_words (.i_mask(i_candidates[511:1]));
  imsic_priority_case #(.NUM_IDS(2047)) maximum (.i_mask(i_candidates));
endmodule
