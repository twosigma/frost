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

// Xilinx configuration pins used by the VCU118 board wrapper.
(* blackbox *)
module STARTUPE3 #(
    parameter string PROG_USR = "FALSE",
    parameter real SIM_CCLK_FREQ = 0.0
) (
    output wire CFGCLK,
    CFGMCLK,
    EOS,
    PREQ,
    output wire [3:0] DI,
    input wire [3:0] DO,
    DTS,
    input wire FCSBO,
    FCSBTS,
    GSR,
    GTS,
    KEYCLEARB,
    PACK,
    input wire USRCCLKO,
    USRCCLKTS,
    USRDONEO,
    USRDONETS
);
endmodule
