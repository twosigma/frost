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
