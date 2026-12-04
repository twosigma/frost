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

// Copyright (c) 2026 John Goodacre.
// Licensed under the Apache License, Version 2.0; see rvy_entry.sail.
//
// Primitives the generated reference calls but Sail 0.19.1 neither emits nor
// ships in lib/sv. Included by fix_sailref.sh after sail_modules.sv.

// Subtraction of two variable-width bitvectors of equal length, modulo
// 2**length (Sail's sub_vec).
function automatic sail_bits sub_vec(sail_bits x, sail_bits y);
  logic [SAIL_BITS_WIDTH-1:0] mask;
  mask = ~({SAIL_BITS_WIDTH{1'b1}} << x.sb_size);
  return '{x.sb_size, (x.sb_bits - y.sb_bits) & mask};
endfunction
