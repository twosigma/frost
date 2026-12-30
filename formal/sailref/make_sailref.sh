#!/bin/bash
# Copyright (c) 2026 John Goodacre.
# Licensed under the Apache License, Version 2.0; see rvy_entry.sail.
#
# Rebuild generated/ from the Sail model: generate each entry function of
# rvy_entry.sail with the purecap profile, repair the text for a synthesis
# front end, drop the modules the entry does not reach, and copy Sail's own
# SystemVerilog library beside it. Each entry is generated again with the
# hybrid profile (rv64_rvy_hybrid.json, the purecap profile with Zyhybrid
# supported); the two texts must differ only in the constant
# cheri_has_zyhybrid, which the file written then selects by
# FROST_RVY_HYBRID, so one file is the reference of both builds. Each file written starts with a provenance
# header: the generated files keep the model's BSD-2-Clause licence and the
# copied ones Sail's, not this project's.
#   make_sailref.sh [--update-manifest] SAIL_PREFIX MODEL_DIR
# SAIL_PREFIX is a Sail 0.20.3 installation (bin/sail, share/sail/lib/sv);
# MODEL_DIR is a writable copy of the model's `model` directory. A heavy job:
# run it under the project's lock. Generate rvy_entry.sail with
# extract_clauses.py before compiling the reference. By default every model
# source, both configuration JSON files, the entry header and all generator
# scripts are checked against sailref_manifest.json before Sail runs; pass
# --update-manifest when intentionally regenerating from a new model revision.
# SAIL_GROUPS overrides the entry functions made (default g1 g3a g4 g5 g6,
# what the proofs read). Use SAIL_GROUPS only without --update-manifest.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
MANIFEST=${SAILREF_MANIFEST:-"$HERE/sailref_manifest.json"}
UPDATE_MANIFEST=0
if [ "${1:-}" = "--update-manifest" ]; then
  UPDATE_MANIFEST=1
  shift
fi
if [ "$UPDATE_MANIFEST" -eq 1 ] && [ "${SAIL_GROUPS+x}" = "x" ]; then
  echo "make_sailref: --update-manifest cannot be used with SAIL_GROUPS" >&2
  exit 2
fi
SAIL_PREFIX=$1; MODEL=$2
COMMIT=$(sed -n 's|^// rvy-model-commit: ||p' "$HERE/rvy_entry.sail")
if [ "$UPDATE_MANIFEST" -eq 0 ]; then
  python3 -I "$HERE/check_sailref.py" verify-inputs \
    --sailref-dir "$HERE" --manifest "$MANIFEST" --model "$MODEL" \
    --config "$HERE/rv64_rvy_purecap.json" \
    --config "$HERE/rv64_rvy_hybrid.json"
fi
required_libs=$(python3 -I "$HERE/check_sailref.py" required-outputs --libs)
required_outputs=$(python3 -I "$HERE/check_sailref.py" required-outputs)
default_groups=$(python3 -I "$HERE/check_sailref.py" required-outputs --groups)
for lib in $required_libs; do
  if [ ! -f "$SAIL_PREFIX/share/sail/lib/sv/$lib" ]; then
    echo "make_sailref: missing Sail library file $lib" >&2
    exit 1
  fi
done
entry_groups=${SAIL_GROUPS:-$default_groups}
INPUTS_SHA=$(python3 -I "$HERE/check_sailref.py" print-digest --sailref-dir "$HERE" --manifest "$MANIFEST" --field inputs_sha256)
MODEL_SHA=$(python3 -I "$HERE/check_sailref.py" print-digest --sailref-dir "$HERE" --manifest "$MANIFEST" --model "$MODEL" --field model_sources_sha256)
PURECAP_SHA=$(python3 -I "$HERE/check_sailref.py" print-digest --sailref-dir "$HERE" --manifest "$MANIFEST" --field config:rv64_rvy_purecap.json)
HYBRID_SHA=$(python3 -I "$HERE/check_sailref.py" print-digest --sailref-dir "$HERE" --manifest "$MANIFEST" --field config:rv64_rvy_hybrid.json)
OUT=$(mktemp -d)
STAGE=$(mktemp -d "$HERE/.sailref_stage.XXXXXX")
OLD_GEN=""
MANIFEST_TMP=""
cleanup() {
  if [ -n "$OLD_GEN" ] && [ -d "$OLD_GEN" ] && [ ! -e "$HERE/generated" ]; then
    mv "$OLD_GEN" "$HERE/generated"
    OLD_GEN=""
  fi
  rm -rf -- "$OUT" "$STAGE"
  if [ -n "$MANIFEST_TMP" ]; then
    rm -f -- "$MANIFEST_TMP"
  fi
  if [ -n "$OLD_GEN" ]; then
    rm -rf -- "$OLD_GEN"
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
SAILREF_SKIP_INPUT_CHECK=1 SAILREF_MANIFEST="$MANIFEST" SAIL_GROUPS=$entry_groups "$HERE/gen_sailref.sh" "$SAIL_PREFIX/bin/sail" "$MODEL" "$HERE/rv64_rvy_purecap.json" "$OUT" nounion
SAILREF_SKIP_INPUT_CHECK=1 SAILREF_MANIFEST="$MANIFEST" SAIL_GROUPS=$entry_groups "$HERE/gen_sailref.sh" "$SAIL_PREFIX/bin/sail" "$MODEL" "$HERE/rv64_rvy_hybrid.json" "$OUT/hybrid" nounion
if [ "$UPDATE_MANIFEST" -eq 0 ] && [ -d "$HERE/generated" ]; then
  cp -p "$HERE/generated"/* "$STAGE/"
fi
for f in "$SAIL_PREFIX"/share/sail/lib/sv/*.sv; do
  n=$(basename "$f")
  {
    echo "// COPIED by formal/sailref/make_sailref.sh from the Sail 0.20.3 compiler's"
    echo "// SystemVerilog library, share/sail/lib/sv/$n, unchanged below this header."
    echo "// Sail is under the BSD two-clause licence of its LICENSE file."
    echo "// SPDX-License-Identifier: BSD-2-Clause"
    cat "$f"
  } > "$STAGE/$n"
done
for g in $entry_groups; do
  "$HERE/fix_sailref.sh" "$OUT/nounion/rvy_ref_$g.sv" "$OUT/$g.sv"
  python3 -I "$HERE/fix_globals.py" "$OUT/$g.sv" "$OUT/$g.fixed.sv"
  python3 -I "$HERE/prune_sailref.py" "$OUT/$g.fixed.sv" "$OUT/$g.pruned.sv" \
    "rvy_ref_$g" sail_toplevel initialize_registers
  "$HERE/fix_sailref.sh" "$OUT/hybrid/nounion/rvy_ref_$g.sv" "$OUT/$g.hyb.sv"
  python3 -I "$HERE/fix_globals.py" "$OUT/$g.hyb.sv" "$OUT/$g.hyb.fixed.sv"
  python3 -I "$HERE/prune_sailref.py" "$OUT/$g.hyb.fixed.sv" "$OUT/$g.hyb.pruned.sv" \
    "rvy_ref_$g" sail_toplevel initialize_registers
  python3 -I "$HERE/merge_hybrid.py" "$OUT/$g.pruned.sv" "$OUT/$g.hyb.pruned.sv" "$OUT/$g.merged.sv"
  {
    echo "// GENERATED by formal/sailref/make_sailref.sh from the Sail reference model"
    echo "// with RVY at commit $COMMIT (rvy-model-commit of"
    echo "// rvy_entry.sail), model-sources sha256 $MODEL_SHA,"
    echo "// generator-inputs sha256 $INPUTS_SHA, entry rvy_ref_$g,"
    echo "// rv64_rvy_purecap.json sha256 $PURECAP_SHA,"
    echo "// rv64_rvy_hybrid.json sha256 $HYBRID_SHA:"
    echo "// Sail 0.20.3 \`sail --sv\`, then fix_sailref.sh,"
    echo "// fix_globals.py, prune_sailref.py and merge_hybrid.py."
    echo "// Do not edit; rerun make_sailref.sh. The model is under the BSD two-clause"
    echo "// licence of its LICENCE file, and so is this text."
    echo "// SPDX-License-Identifier: BSD-2-Clause"
    cat "$OUT/$g.merged.sv"
  } > "$STAGE/rvy_ref_$g.sv"
done
for req in $required_outputs; do
  if [ ! -f "$STAGE/$req" ]; then
    echo "make_sailref: missing staged output $req" >&2
    exit 1
  fi
done
if [ "$UPDATE_MANIFEST" -eq 1 ]; then
  MANIFEST_TMP=$(mktemp "$(dirname "$MANIFEST")/.sailref_manifest.XXXXXX")
  python3 -I "$HERE/check_sailref.py" stamp \
    --sailref-dir "$HERE" --generated-dir "$STAGE" \
    --manifest "$MANIFEST" --output "$MANIFEST_TMP" --model "$MODEL"
fi
if [ -d "$HERE/generated" ]; then
  OLD_GEN=$(mktemp -d "$HERE/.sailref_old.XXXXXX")
  rmdir "$OLD_GEN"
  mv "$HERE/generated" "$OLD_GEN"
fi
if ! mv "$STAGE" "$HERE/generated"; then
  if [ -n "$OLD_GEN" ] && [ -d "$OLD_GEN" ]; then
    mv "$OLD_GEN" "$HERE/generated"
    OLD_GEN=""
  fi
  exit 1
fi
STAGE=""
if [ "$UPDATE_MANIFEST" -eq 1 ]; then
  mv -f "$MANIFEST_TMP" "$MANIFEST"
  MANIFEST_TMP=""
fi
