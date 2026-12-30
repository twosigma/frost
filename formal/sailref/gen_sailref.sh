#!/bin/bash
# Copyright (c) 2026 John Goodacre.
# Licensed under the Apache License, Version 2.0; see rvy_entry.sail.
#
# Generate the SystemVerilog reference from the sail-riscv model with RVY.
#   gen_sailref.sh SAIL_BIN MODEL_DIR CONFIG_JSON OUT_DIR [variant ...]
# One sail run per entry function of rvy_entry.sail (SAIL_GROUPS names them:
# g1 ... g6 for the groups, c_<clause> for one clause, e.g. c_ybndswi); the
# sources are the model's files up to cheri/cheri_cap_common.sail, in the
# order of the core module of model/riscv.sail_project (only those the
# entries need). rvy_entry.sail is generated: extract_clauses.py.
# MODEL_DIR must be writable: sail leaves a z3_problems file in its working
# directory. A heavy job: run it under the project's lock.
set -u
SAIL=$1; MODEL=$2; CONFIG=$3; OUT=$4; shift 4
HERE=$(cd "$(dirname "$0")" && pwd)
MANIFEST=${SAILREF_MANIFEST:-"$HERE/sailref_manifest.json"}
if [ "${SAILREF_SKIP_INPUT_CHECK:-0}" -eq 0 ]; then
  python3 -I "$HERE/check_sailref.py" verify-inputs \
    --sailref-dir "$HERE" --manifest "$MANIFEST" --model "$MODEL" \
    --config "$CONFIG" || exit 1
fi
VARIANTS=${*:-nounion}
SRCS="prelude/prelude.sail prelude/errors.sail core/xlen.sail core/flen.sail core/vlen.sail
 cheri/cheri_prelude.sail cheri/cheri_types.sail cheri/cheri_prelude_64.sail cheri/cheri_prelude_128.sail
 cheri/cheri_prelude_xlen.sail core/mem_addrtype.sail cheri/cheri_mem_metadata.sail
 core/arithmetic.sail core/range_util.sail cheri/cheri_cap_common.sail"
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
  for g in ${SAIL_GROUPS:-g1 g4 g5 g3a g6}; do
    t0=$(date +%s.%N)
    timeout ${SAIL_TIMEOUT:-420} "$SAIL" --strict-var --strict-bitvector --require-version 0.20.3 --config "$CONFIG" \
      --sv $flags --sv-toplevel rvy_ref_$g --sv-output-dir "$d" -o rvy_ref_$g \
      $SRCS "$d/rvy_entry.sail" > "$d/rvy_ref_$g.sail.log" 2>&1
    rc=$?; t1=$(date +%s.%N)
    sz=$(wc -c < "$d/rvy_ref_$g.sv" 2>/dev/null || echo 0)
    echo "sailref variant=$v group=$g rc=$rc wall_s=$(awk "BEGIN{printf \"%.1f\", $t1-$t0}") sv_bytes=$sz"
    [ $rc -ne 0 ] && rc_all=1
  done
done
exit $rc_all
