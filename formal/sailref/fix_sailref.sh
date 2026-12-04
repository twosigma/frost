#!/bin/bash
#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

# Copyright (c) 2026 John Goodacre.
# Licensed under the Apache License, Version 2.0; see rvy_entry.sail.
#
# Make one file written by `sail --sv` (0.19.1) acceptable to a synthesis
# front end. Each edit is one defect or simulation-only construct of the
# generated text; none changes what a module computes.
#   fix_sailref.sh IN.sv OUT.sv
set -eu
sed -e '/^[[:space:]]*\$finish;[[:space:]]*$/d' \
    -e '/sail_flush_writes(out_memory_writes);/d' \
    -e 's/= {[^;{}]*}\[-1:0\];/= SAIL_ZWBV;/' \
    -e 's/^`include "sail_modules.sv"$/`include "sail_modules.sv"\n`include "rvy_sail_prims.sv"/' \
    "$1" > "$2"
# 1. $finish in the top module's always_comb (absent when the entry carries
#    $[sv_toplevel { finish = false }]) and the memory-write flush call:
#    simulation only.
# 2. A zero-width bitvector is taken as the slice [-1:0] of a wider value,
#    which is not a legal range; the target is the zero-width type, whose
#    only value is SAIL_ZWBV.
# 3. sub_vec is called and defined nowhere: rvy_sail_prims.sv.
