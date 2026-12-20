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

// vec_ordered_add uses a hidden bit, fraction and three rounding bits.
// The three fp_fma_pipe counters share the same 217-bit window width.
module fp_pipe_lzc_formal (
    input logic [216:0] i_value
);
  for (genvar k = 0; k < 3; k++) begin : gen_format
    localparam int unsigned Width = k == 0 ? 27 : k == 1 ? 56 : 217;
    wire [Width-1:0] value = i_value[Width-1:0];
    logic [8:0] count, expected;
    fp_pipe_lzc #(
        .WIDTH(Width)
    ) dut (
        .i_value(value),
        .o_count(count)
    );

    always_comb begin
      // Scan from the bottom so the highest one wins, including multi-bit inputs.
      expected = 9'(Width);
      for (int bit_idx = 0; bit_idx < Width; bit_idx++) begin
        if (value[bit_idx]) expected = 9'(Width - 1 - bit_idx);
      end
      assert (count == expected);
      cover (value == '0 && count == Width);
      cover (value == (Width'(1) << (Width - 1)) && count == 0);
      cover (value == 1 && count == Width - 1);
      cover (value == (Width'(1) << (Width / 2) | 1) && count == Width - 1 - Width / 2);
    end
  end
endmodule
