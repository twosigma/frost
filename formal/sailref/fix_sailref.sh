#!/bin/bash
# Copyright (c) 2026 John Goodacre.
# Licensed under the Apache License, Version 2.0; see rvy_entry.sail.
#
# Make one file written by `sail --sv` (0.20.3) acceptable to a synthesis
# front end. Each edit is one defect or simulation-only construct of the
# generated text; none changes what a module computes.
#   fix_sailref.sh IN.sv OUT.sv
set -eu
sed -e '/^[[:space:]]*\$finish;[[:space:]]*$/d' \
    -e '/sail_flush_writes(out_memory_writes);/d' \
    -e 's/= {[^;{}]*}\[-1:0\];/= SAIL_ZWBV;/' \
    -e 's/^`include "sail_modules.sv"$/`include "sail_modules.sv"\n`include "rvy_sail_prims.sv"/' \
    -e 's/^typedef enum \(\[[0-9]*:0\]\) {$/typedef enum logic \1 {/' \
    "$1" > "$2"
# 1. $finish in the top module's always_comb (absent when the entry carries
#    $[sv_toplevel { finish = false }]) and the memory-write flush call:
#    simulation only.
# 2. A zero-width bitvector is taken as the slice [-1:0] of a wider value,
#    which is not a legal range; the target is the zero-width type, whose
#    only value is SAIL_ZWBV.
# 3. sub_vec is called and defined nowhere: rvy_sail_prims.sv.
# 4. An enumeration is declared with a packed range but no base type
#    (`typedef enum [1:0] {`), which is not legal SystemVerilog; the base type
#    is logic of that range.
