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

// The seven production predicates for each parity share a programming word.
// Cocotb supplies the previous fetch response and the window hit indication.
module imem_sideband_scalar_bank_tb (
    input  logic        i_write_clk,
    input  logic [ 1:0] i_write_enable,
    input  logic [ 2:0] i_write_address,
    input  logic [31:0] i_write_word,
    input  logic        i_read_clk,
    input  logic        i_read_enable,
    input  logic [ 2:0] i_read_address,
    input  logic        i_read_overlay_hit,
    input  logic [63:0] i_slow_words,
    output logic [13:0] o_read_data
);
  import riscv_pkg::*;
  localparam int unsigned ScalarBits[7] = '{
      ImemSbIsCompressedLo,
      ImemSbIsCompressedHi,
      ImemSbEvenLocalPairValid,
      ImemSbPairableNativeLo,
      ImemSbPairableCompressedHi,
      ImemSbPairableNativeHi,
      ImemSbSlot2StartValidLo
  };
  logic [ImemSidebandWidth-1:0] write_sideband;
  assign write_sideband = imem_make_sideband(i_write_word);

  for (genvar bank = 0; bank < 2; bank++) begin : gen_bank
    logic [ImemSidebandWidth-1:0] slow_sideband;
    assign slow_sideband = imem_make_sideband(i_slow_words[32*bank+:32]);
    for (genvar pred = 0; pred < 7; pred++) begin : gen_predicate
      imem_sideband_scalar_bank #(
          .SIDEBAND_BIT(ScalarBits[pred]),
          .ADDR_WIDTH(3),
          .STORAGE_ADDR_WIDTH(2),
          .INIT_ADDR_WIDTH(5),
          .INIT_FILE("sb.mem"),
          .IS_ODD_BANK(bank == 1)
      ) u_bank (
          .i_write_clk,
          .i_write_enable(i_write_enable[bank]),
          .i_write_address,
          .i_write_data(write_sideband[ScalarBits[pred]]),
          .i_read_clk,
          .i_read_enable,
          .i_read_address,
          .i_read_overlay_hit,
          .i_slow_read_data(slow_sideband[ScalarBits[pred]]),
          .o_read_data(o_read_data[7*bank+pred])
      );
    end
  end
endmodule
