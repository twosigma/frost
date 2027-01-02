#!/usr/bin/env bash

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

# A short, independent run without RVY. Reuse models only within this job.
set -euo pipefail
step() {
    local name=$1 start=$SECONDS
    shift
    printf 'Starting %s\n' "$name"
    "$@"
    printf 'Finished %s in %d seconds\n' "$name" "$((SECONDS - start))"
}

test "${FROST_RVY:-}" = 0
test -x "$FROST_RVY_LLVM/bin/clang"
test -z "${FROST_VERILATOR_EXTRA_ARGS:-}"
test -z "${FROST_PURECAP+x}"
test -z "${FROST_CI_PROFILE+x}"
test -z "${EXTRA_CFLAGS+x}"
test -z "${RVY_DIRECTED_ASFLAGS+x}"
unset FROST_SIM_MODELS FROST_SIM_IMPORT
export FROST_COCOTB_MEM_CONFIG=bram FROST_VERILATOR_THREADS=1
export ROOT="$PWD"
cache=$(mktemp -d "$PWD/tests/.rvy-off-XXXXXXXX")
trap 'rm -rf -- "$cache"' EXIT
export FROST_COCOTB_LOCAL_CACHE="$cache" FROST_COCOTB_LOCAL_SHARE_ALL=1
FROST_SIM_SCOPE="rvy-off-$(git rev-parse HEAD)"
export FROST_SIM_SCOPE
step clean make -C tests clean
step slang-frost python3 -B tests/slang_frontend.py --top frost
step slang-cpu_top python3 -B tests/slang_frontend.py --top cpu_top
step lint verilator --lint-only -Wno-UNOPTFLAT -Wno-MODDUP --top-module frost -f hw/rtl/frost.f
cd tests
step yosys python3 -B - <<'PY'
from test_run_yosys import YosysRunner
YosysRunner().run_synthesis(synth_command="synth -run begin:begin", capture_output=False).check_returncode()
PY

bench() {
    make clean
    ./test_run_cocotb.py "$1"
}

benches=(
    hello_world csr_test id_stage reorder_buffer debug_module coherence_store_buffer
    rvy_directed_rvy0_csr_envcfg_y rvy_directed_rvy0_csr_medeleg
    rvy_directed_rvy0_csr_pmm rvy_directed_rvy0_csr_svyrg
)
for name in "${benches[@]}"; do
    step "$name" bench "$name"
done
