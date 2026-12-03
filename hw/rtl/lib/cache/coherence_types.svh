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

// Packed payloads use the caller's physical address width.
`ifndef FROST_COHERENCE_TYPES_SVH
`define FROST_COHERENCE_TYPES_SVH
// RVY capability tags on the line-carrying channels. A packed struct cannot
// have a conditional member, so the build switch selects the member by
// macro: with FROST_RVY=1, D, R, W and G end with ctag[1:0] (the least
// significant bits of the payload), bit g the tag of the 16-byte granule at
// bytes 16g to 16g+15 of the sector's data, meaningful with that data (on D,
// the write tags of a DMAWrite, zero for every other request); without RVY
// the member, and every use of it, is absent and each payload keeps its
// layout. RVY is on exactly when FROST_RVY is defined, as 1; leave
// it undefined for a build without RVY (cpu_top rejects any other defined
// value). FROST_RVY_ON is that choice as 0 or 1 for expressions; riscv_pkg
// derives it with the same text, and cpu_top checks that the two agree. Code
// reads the member through FROST_COH_CTAG_OF, which is 2'b00 with RVY off, and
// writes it inside FROST_COH_RVY_ONLY, which is empty with RVY off; a
// positional concatenation of a whole payload ends with ", tags" inside
// `ifdef FROST_RVY (a macro call after an expression is not something
// Verible can parse).
// FROST_COH_FIELD_OF(x, f) reads an RVY-only member f of a module's own
// struct, '0 without RVY. The selection is one `ifdef with plain definitions:
// Yosys's Verilog frontend does not expand a macro call formed by pasting.
`ifdef FROST_RVY
`define FROST_RVY_ON 1
`define FROST_COH_CTAG logic [1:0] ctag;
`define FROST_COH_CTAG_OF(x) x.ctag
`define FROST_COH_FIELD_OF(x, f) x.f
`define FROST_COH_RVY_ONLY(text) text
`else
`define FROST_RVY_ON 0
`define FROST_COH_CTAG
`define FROST_COH_CTAG_OF(x) 2'b00
`define FROST_COH_FIELD_OF(x, f) '0
`define FROST_COH_RVY_ONLY(text)
`endif
`define FROST_COHERENCE_TYPES(P) \
  typedef struct packed { \
    logic [3:0] opcode; \
    coherence_pkg::q_t q; \
    logic [P-1:0] addr; \
    logic [4:0] offset; \
    logic [2:0] size; \
    logic [31:0] mask; \
    logic aq; \
    logic non_alloc; \
    logic maintenance; \
    logic [255:0] wdata; \
    `FROST_COH_CTAG \
  } coh_d_t; \
  typedef struct packed { \
    logic [1:0] opcode; \
    logic [5:0] tid; \
    logic epoch; \
    logic [P-1:0] addr; \
    logic [1:0] requester; \
    logic [1:0] reason; \
    coherence_pkg::q_t check_q; \
    logic [4:0] offset; \
    logic [2:0] size; \
  } coh_p_t; \
  typedef struct packed { \
    logic [1:0] opcode; \
    logic [5:0] tid; \
    logic epoch; \
    logic hart; \
    logic [P-1:0] addr; \
    logic [1:0] state; \
    logic clear; \
    logic data_valid; \
    logic [255:0] data; \
    logic absorbed; \
    logic put_id; \
    logic put_epoch; \
    logic sc_valid; \
    logic error; \
    `FROST_COH_CTAG \
  } coh_r_t; \
  typedef struct packed { \
    logic hart; \
    logic put_id; \
    logic epoch; \
    logic [P-1:0] addr; \
    logic [255:0] data; \
    logic maintenance; \
    `FROST_COH_CTAG \
  } coh_w_t; \
  typedef struct packed { \
    logic hart; \
    logic put_id; \
    logic epoch; \
    logic [P-1:0] addr; \
    logic absorbed; \
    logic [5:0] tid; \
    logic error; \
  } coh_wa_t; \
  typedef struct packed { \
    logic [2:0] opcode; \
    coherence_pkg::q_t q; \
    logic [5:0] tid; \
    logic [P-1:0] addr; \
    logic [255:0] data; \
    logic error; \
    `FROST_COH_CTAG \
  } coh_g_t; \
  typedef struct packed { \
    coherence_pkg::q_t q; \
    logic [5:0] tid; \
    logic [P-1:0] addr; \
    logic [1:0] status; \
    logic write_done; \
  } coh_c_t; \
  typedef struct packed { \
    coherence_pkg::q_t q; \
    logic [5:0] tid; \
    logic [P-1:0] addr; \
  } coh_u_t;
`endif
