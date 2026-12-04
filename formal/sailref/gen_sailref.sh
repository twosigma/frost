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
# Generate the SystemVerilog reference from the CHERI Alliance Sail model.
#   gen_sailref.sh SAIL_BIN MODEL_DIR CONFIG_JSON OUT_DIR [variant ...]
# One sail run per entry function of rvy_entry.sail (SAIL_GROUPS names them:
# g1 ... g5 for the groups, c_<clause> for one clause, e.g. c_ybndswi); the
# sources are the model's files up to cheri/cheri_cap_common.sail, in the
# model's own order. rvy_entry.sail is generated: extract_clauses.py.
# MODEL_DIR must be writable: sail leaves a z3_problems file in its working
# directory. A heavy job: run it under the project's lock.
set -u
SAIL=$1; MODEL=$2; CONFIG=$3; OUT=$4; shift 4
HERE=$(cd "$(dirname "$0")" && pwd)
VARIANTS=${*:-nounion}
SRCS="prelude.sail riscv_errors.sail range_util.sail riscv_xlen.sail riscv_flen.sail riscv_vlen.sail
 cheri/cheri_prelude.sail cheri/cheri_types.sail cheri/cheri_prelude_64.sail cheri/cheri_prelude_128.sail
 cheri/cheri_prelude_xlen.sail prelude_mem_addrtype.sail cheri/cheri_mem_metadata.sail prelude_mem.sail
 arithmetic.sail cheri/cheri_cap_common.sail"
mkdir -p "$OUT"
cd "$MODEL" || exit 2
rc_all=0
for v in $VARIANTS; do
  d=$OUT/$v; mkdir -p "$d"
  base='--sv-comb --sv-no-strings --sv-nomem --sv-no-write-flush --sv-no-assert-fatal --sv-bits-size 192'
  attr='$[sv_toplevel { finish = false }]'
  case $v in
    nounion)  flags="$base --sv-no-unions" ;;
    unpacked) flags="$base --sv-never-pack-unions" ;;
    padding)  flags="$base --sv-padding" ;;
    packed)   flags=$base ;;
    *) echo "unknown variant $v"; exit 2 ;;
  esac
  sed "s|^RVY_ATTR_[A-Z0-9]*\$|$attr|" "$HERE/rvy_entry.sail" > "$d/rvy_entry.sail"
  for g in ${SAIL_GROUPS:-g1 g4 g5 g3a}; do
    t0=$(date +%s.%N)
    timeout ${SAIL_TIMEOUT:-420} "$SAIL" --strict-var --strict-bitvector --require-version 0.19.1 --config "$CONFIG" \
      --sv $flags --sv-toplevel rvy_ref_$g --sv-output-dir "$d" -o rvy_ref_$g \
      $SRCS "$d/rvy_entry.sail" > "$d/rvy_ref_$g.sail.log" 2>&1
    rc=$?; t1=$(date +%s.%N)
    sz=$(wc -c < "$d/rvy_ref_$g.sv" 2>/dev/null || echo 0)
    echo "sailref variant=$v group=$g rc=$rc wall_s=$(awk "BEGIN{printf \"%.1f\", $t1-$t0}") sv_bytes=$sz"
    [ $rc -ne 0 ] && rc_all=1
  done
done
exit $rc_all
