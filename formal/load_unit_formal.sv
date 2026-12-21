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

// RV64 LB/LBU, LH/LHU and LW/LWU. LD bypasses this block in the queue.
module load_unit_formal;
  (* anyseq *) logic [63:0] address, beat;
  (* anyseq *) logic [1:0] size;
  (* anyseq *) logic zero_extend;
  logic [63:0] result;

  load_unit dut (
      .i_is_load_byte(size == 0),
      .i_is_load_halfword(size == 1),
      .i_is_load_unsigned(zero_extend),
      .i_data_memory_address(address),
      .i_data_memory_read_data(beat),
      .o_data_loaded_from_memory(result)
  );

  // Shift the addressed byte to the bottom before interpreting the value.
  // Subtracting 2**Bits for negative operands gives the RV64 result modulo 2**64.
  wire [63:0] shifted = beat >> (8 * address[2:0]);
  for (genvar s = 0; s < 3; s++) begin : gen_size
    localparam int Bytes = 1 << s;
    localparam int Bits = 8 * Bytes;
    localparam logic [63:0] Sign = 64'd1 << (Bits - 1);
    wire [63:0] lane = shifted & (2 * Sign - 1);
    wire [63:0] expected = !zero_extend && lane >= Sign ? lane - 2 * Sign : lane;
    for (genvar offset = 0; offset < 8; offset += Bytes) begin : gen_address
      wire selected = size == s && address[2:0] == offset;
      always_comb if (selected) assert (result == expected);

      for (genvar u = 0; u < 2; u++) begin : gen_extension
        wire correct = selected && zero_extend == u && result == expected;
        always_comb begin
          cover (correct && beat == 64'h55aa_55aa_55aa_55aa);
          cover (correct && lane == Sign - 1);
          cover (correct && lane == Sign);
        end
      end
    end
  end
endmodule
