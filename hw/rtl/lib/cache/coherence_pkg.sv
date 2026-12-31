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

`include "coherence_types.svh"

package coherence_pkg;
  localparam int unsigned QBits = 9;
  localparam int unsigned TidBits = 6;
  // Each resident engine gets a private R transaction ID and sector address.
  localparam int unsigned HomeResults = 8;
  localparam int unsigned SectorBytes = 32;
  localparam int unsigned DataBits = 256;
  // RVY build switch as the channel types see it (coherence_types.svh), and
  // the capability tags D, R, W and G carry per sector: one per 16-byte
  // granule with RVY, none without.
  localparam bit Rvy = (`FROST_RVY_ON != 0);
  localparam int unsigned CtagBits = Rvy ? SectorBytes / 16 : 0;
  // Width of each channel payload less its physical address field: a payload
  // of FROST_COHERENCE_TYPES(P) is P plus these bits wide. Ports, links and
  // packed payload vectors take their widths from these constants.
  localparam int unsigned ChDBits = 312 + CtagBits;
  localparam int unsigned ChPBits = 30;
  localparam int unsigned ChRBits = 275 + CtagBits;
  localparam int unsigned ChWBits = 260 + CtagBits;
  localparam int unsigned ChWaBits = 11;
  localparam int unsigned ChGBits = 275 + CtagBits;
  localparam int unsigned ChCBits = 18;
  localparam int unsigned ChUBits = 15;
  // Prefetch identities: source 3, class 3, IDs 0 to PrefetchIds - 1.
  localparam int unsigned PrefetchIds = 4;
  // Hart line-client identities: a hart's source, class 3, IDs 0 to
  // HartLineIds - 1 (two for the misaligned-access engine and six for the
  // vector memory unit). They make DMARead and DMAWrite requests and share
  // the home's main completion partition with the hart and DMA identities.
  localparam int unsigned HartLineIds = 8;
  // The hart's Zicbom requester (coherence_cmo_agent): its source, class 3,
  // the ID after the line clients'. It makes only CleanBlock, FlushBlock and
  // InvalBlock requests.
  localparam int unsigned CmoId = HartLineIds;

  typedef struct packed {
    logic [1:0] src;
    logic [1:0] port_class;
    logic [3:0] id;
    logic epoch;
  } q_t;

  typedef enum logic [3:0] {
    GetS = 0,
    GetM = 1,
    LoadReserved = 2,
    Atomic = 3,
    StoreConditional = 4,
    ReadOnceIF = 5,
    ReadOncePTW = 6,
    DMARead = 7,
    DMAWrite = 8,
    Prefetch = 9,
    // A GetM from the lower record of a cbo.zero block, which writes zeros to
    // the whole 64-byte block. A home miss installs the line as dirty zeros
    // without reading memory; otherwise it is a GetM.
    GetMZero = 10,
    // Zicbom on one L2 line, from the hart's CMO requester (class 3). The
    // home holds both sectors, recalls every L1D copy (ProbeRead to clean,
    // ProbeInvalidate to flush or invalidate), writes a dirty line to memory
    // and waits for B (clean, flush), invalidates the L2 line, then answers
    // GrantAck.
    CleanBlock = 11,
    FlushBlock = 12,
    InvalBlock = 13
  } d_opcode_t;
  typedef enum logic [1:0] {
    ProbeRead = 0,
    ProbeInvalidate = 1,
    CheckSC = 2,
    ProbeSnapshot = 3
  } p_opcode_t;
  typedef enum logic [1:0] {
    ProbeAck  = 0,
    ProbeData = 1,
    CheckAck  = 2
  } r_opcode_t;
  typedef enum logic [2:0] {
    GrantS = 0,
    GrantE = 1,
    GrantM = 2,
    GrantData = 3,
    GrantAck = 4,
    GrantFail = 5,
    // A GetMZero grants Modified permission for both sectors of its 64-byte
    // line. The requester installs both zero records before sending Done,
    // whether the home found the line resident or allocated a zero fill.
    GrantMZero = 6
  } g_opcode_t;
  typedef enum logic [1:0] {
    Invalid = 0,
    Exclusive = 1,
    Shared = 2,
    Modified = 3
  } mesi_t;
  typedef enum logic [1:0] {
    Consumed = 0,
    Killed = 1,
    Error = 2
  } c_status_t;
  typedef enum logic [1:0] {
    Read = 0,
    Write = 1,
    Replace = 2,
    Check = 3
  } reason_t;

  // The main completion partition has twelve slots per hart and eight more,
  // shared by the harts' identities, their line-client identities and the
  // DMA identities; a request waits while it is full. The prefetch
  // identities use a separate partition of PrefetchIds slots.
  function automatic integer completion_count(input integer harts);
    completion_count = harts * 12 + 8 + coherence_pkg::PrefetchIds;
  endfunction
  function automatic integer fill_base(input integer harts);
    fill_base = coherence_pkg::completion_count(harts);
  endfunction
  function automatic integer put_base(input integer harts, input integer fills);
    put_base = coherence_pkg::fill_base(harts) + fills;
  endfunction
  function automatic integer home_count(input integer harts, input integer fills);
    home_count = coherence_pkg::put_base(harts, fills) + 2 * harts;
  endfunction
  // Nonzero endpoints the L1D can lend to lookahead stores (its
  // MaxBorrowedStores). Each borrowed store can hold a home fill until the
  // head store finishes, so the home needs at least 1 + this many fills.
  // Completions are kept for the hart's link instead (coherence_d_fast_path).
  function automatic integer borrowed_store_limit(input integer misses);
    borrowed_store_limit = misses >= 5 ? 3 : misses == 4 ? 2 : misses == 3 ? 1 : 0;
  endfunction
  // GetM and GetMZero both acquire Modified permission with data.
  function automatic logic is_getm(input logic [3:0] opcode);
    is_getm = opcode == coherence_pkg::GetM || opcode == coherence_pkg::GetMZero;
  endfunction
  // GrantM and GrantMZero both grant Modified permission with data.
  function automatic logic is_grantm(input logic [2:0] opcode);
    is_grantm = opcode == coherence_pkg::GrantM || opcode == coherence_pkg::GrantMZero;
  endfunction
  // A Zicbom cache-block management request.
  function automatic logic is_cmo(input logic [3:0] opcode);
    is_cmo = opcode == coherence_pkg::CleanBlock || opcode == coherence_pkg::FlushBlock ||
        opcode == coherence_pkg::InvalBlock;
  endfunction
  // A request that holds both sectors of a 64-byte line: GetMZero and the
  // Zicbom requests.
  function automatic logic holds_line(input logic [3:0] opcode);
    holds_line = opcode == coherence_pkg::GetMZero || coherence_pkg::is_cmo(opcode);
  endfunction
  function automatic logic irrevocable(input logic [3:0] opcode);
    irrevocable = coherence_pkg::is_getm(opcode) || opcode == coherence_pkg::Atomic ||
        opcode == coherence_pkg::StoreConditional;
  endfunction
  function automatic logic legal_q(input q_t q);
    if (q.src < 2) begin
      legal_q = (q.port_class == 0 && q.id < 8) ||
          (q.port_class == 1 && q.id < 2) || (q.port_class == 2 && q.id < 2) ||
          (q.port_class == 3 && (int'(q.id) < coherence_pkg::HartLineIds ||
          int'(q.id) == coherence_pkg::CmoId));
    end else begin
      legal_q = q.port_class == 3 && (q.src == 2 || int'(q.id) < coherence_pkg::PrefetchIds);
    end
  endfunction
  function automatic logic legal_opcode(input q_t q, input logic [3:0] opcode);
    if (q.src < 2) begin
      legal_opcode = (q.port_class == 0 &&
          (opcode <= coherence_pkg::StoreConditional || opcode == coherence_pkg::GetMZero)) ||
          (q.port_class == 1 && opcode == coherence_pkg::ReadOnceIF) ||
          (q.port_class == 2 && opcode == coherence_pkg::ReadOncePTW) ||
          (q.port_class == 3 && int'(q.id) < coherence_pkg::HartLineIds &&
          (opcode == coherence_pkg::DMARead || opcode == coherence_pkg::DMAWrite)) ||
          (q.port_class == 3 && int'(q.id) == coherence_pkg::CmoId &&
          coherence_pkg::is_cmo(opcode));
    end else begin
      legal_opcode = (q.src == 2 && (opcode == coherence_pkg::DMARead ||
          opcode == coherence_pkg::DMAWrite)) || (q.src == 3 && opcode == coherence_pkg::Prefetch);
    end
  endfunction
endpackage
