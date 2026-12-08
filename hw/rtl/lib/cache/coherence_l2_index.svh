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

`ifndef FROST_COHERENCE_L2_INDEX_SVH
`define FROST_COHERENCE_L2_INDEX_SVH

// XOR bits above the whole cache capacity into the index in reverse order.
// Cache-sized strides spread streams across the upper set bits; addresses
// within one aligned capacity-sized region retain their set relationships. WB is
// log2(ways). Tags retain every bit above the original index.
// Applying l2_set to {tag, hashed_set, offset} recovers the physical index.
// The home, its completion pins, and L1D store ordering share this mapping.
`define FROST_COHERENCE_L2_INDEX(AW, OFF, SB, WB) \
  function automatic logic [(SB)-1:0] l2_set(input logic [(AW)-1:0] addr); \
    l2_set = addr[(OFF)+:(SB)]; \
    for (int bit_index = 0; bit_index < (SB) && (OFF)+(SB)+(WB)+bit_index < (AW); \
         bit_index++) \
      l2_set[(SB)-1-bit_index] = addr[(OFF)+(SB)-1-bit_index] ^ \
          addr[(OFF)+(SB)+(WB)+bit_index]; \
  endfunction

`endif
