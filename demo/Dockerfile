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

# Standalone runtime image for running FROST RTL: the demonstration
# (frost-show: the ray tracer, then CoreMark), and hello_world and CoreMark
# unfiltered. Compiles checked, portable baseline x86-64 Verilator models
# (-march=x86-64) and copies only the compiled binaries and memory images into
# ubuntu:26.04.

ARG BUILD_IMAGE=frost:latest
FROM ${BUILD_IMAGE} AS build

ARG BUILD_JOBS=""

WORKDIR /src
COPY hw/rtl /src/hw/rtl
# This simulation model is referenced by the RTL filelists.
COPY hw/sim/axi_behavioral_memory.sv /src/hw/sim/axi_behavioral_memory.sv
COPY hw/sim/ddr_line_monitor.sv /src/hw/sim/ddr_line_monitor.sv
COPY hw/sim/sim_assertions.cpp /src/hw/sim/sim_assertions.cpp
COPY hw/sim/fix_verilator_mtask_ids.py /src/hw/sim/fix_verilator_mtask_ids.py
# hw/sim/native/Makefile includes this file.
COPY hw/sim/rvy_options.mk /src/hw/sim/rvy_options.mk
COPY hw/sim/native /src/hw/sim/native
COPY sw/common /src/sw/common
COPY sw/lib /src/sw/lib
COPY sw/apps/compile_app.py sw/apps/riscv_toolchain.py sw/apps/software_registry.py /src/sw/apps/
# compile_app.py takes the native build settings from this module.
COPY fpga/common/zvvm.py /src/fpga/common/zvvm.py
COPY sw/apps/hello_world /src/sw/apps/hello_world
COPY sw/apps/coremark /src/sw/apps/coremark
COPY sw/apps/raytrace /src/sw/apps/raytrace
COPY demo/run_demo.sh demo/frost_show.cpp demo/make_regions.py /src/demo/

RUN set -eux; \
    jobs="${BUILD_JOBS}"; \
    if [ -z "$jobs" ]; then \
        jobs="$(nproc 2>/dev/null || echo 1)"; \
        case "$jobs" in ''|*[!0-9]*) jobs=1 ;; *) jobs="${jobs#"${jobs%%[!0]*}"}"; [ -n "$jobs" ] || jobs=1 ;; esac; \
        if [ -r /sys/fs/cgroup/cpu.max ]; then \
            read -r quota period _rest < /sys/fs/cgroup/cpu.max || true; \
            case "${quota:-}:${period:-}" in \
                ''|:*|*:|*[!0-9]*:*|*:*[!0-9]*) ;; \
                *) if [ "$quota" -gt 0 ] && [ "$period" -gt 0 ]; then \
                    cg=$(( quota / period )); \
                    if [ "$cg" -lt 1 ]; then cg=1; fi; \
                    if [ "$cg" -lt "$jobs" ]; then jobs="$cg"; fi; \
                fi ;; \
            esac; \
        elif [ -r /sys/fs/cgroup/cpu/cpu.cfs_quota_us ] && [ -r /sys/fs/cgroup/cpu/cpu.cfs_period_us ]; then \
            read -r quota _rest < /sys/fs/cgroup/cpu/cpu.cfs_quota_us || true; \
            read -r period _rest < /sys/fs/cgroup/cpu/cpu.cfs_period_us || true; \
            case "${quota:-}:${period:-}" in \
                ''|:*|*:|*[!0-9]*:*|*:*[!0-9]*) ;; \
                *) if [ "$quota" -gt 0 ] && [ "$period" -gt 0 ]; then \
                    cg=$(( quota / period )); \
                    if [ "$cg" -lt 1 ]; then cg=1; fi; \
                    if [ "$cg" -lt "$jobs" ]; then jobs="$cg"; fi; \
                fi ;; \
            esac; \
        fi; \
        if [ "$jobs" -gt 8 ]; then jobs=8; fi; \
    else \
        case "$jobs" in ''|*[!0-9]*) jobs=1 ;; *) jobs="${jobs#"${jobs%%[!0]*}"}"; [ -n "$jobs" ] || jobs=1 ;; esac; \
    fi; \
    make -C /src/hw/sim/native stage-app APP=hello_world MEM_CONFIG=bram; \
    make -C /src/hw/sim/native stage-app APP=hello_world MEM_CONFIG=ddr; \
    make -C /src/hw/sim/native stage-app APP=coremark MEM_CONFIG=bram; \
    regions() { \
        python3 /src/demo/make_regions.py "$1" "$2" /src/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
            --prefix "${RISCV_PREFIX:-riscv64-linux-}" > "$3/regions.txt"; \
    }; \
    regions coremark /src/sw/apps/coremark/sw.elf /src/hw/sim/native/sim_build/apps/coremark_bram; \
    make -C /src/hw/sim/native stage-app APP=coremark MEM_CONFIG=ddr; \
    stage_variant() { \
        name="$1"; app="$2"; shift 2; \
        make -C "/src/sw/apps/$app" clean >/dev/null; \
        RISCV_PREFIX="${RISCV_PREFIX:-riscv64-linux-}" make -C "/src/sw/apps/$app" "$@"; \
        mkdir -p "/src/hw/sim/native/sim_build/apps/$name"; \
        cp "/src/sw/apps/$app/sw.mem" "/src/sw/apps/$app/sw64.mem" "/src/sw/apps/$app/sw_ddr.mem" \
            "/src/hw/sim/native/sim_build/apps/$name/"; \
        regions "$app" "/src/sw/apps/$app/sw.elf" "/src/hw/sim/native/sim_build/apps/$name"; \
        make -C "/src/sw/apps/$app" clean >/dev/null; \
    }; \
    stage_variant raytrace_bram raytrace RAYTRACE_SIZE=full MEM_CONFIG=bram; \
    stage_variant raytrace_small_bram raytrace RAYTRACE_SIZE=small MEM_CONFIG=bram; \
    mkdir -p /out/opt/frost-demo/bin; \
    g++ -std=c++17 -O2 -march=x86-64 -Wall -Wextra -static-libstdc++ -static-libgcc \
        -o /out/opt/frost-demo/bin/frost-show /src/demo/frost_show.cpp; \
    strip --strip-unneeded /out/opt/frost-demo/bin/frost-show; \
    for t in 1 4 8; do \
        make -C /src/hw/sim/native build \
            THREADS="$t" \
            ASSERTIONS=1 \
            SAVABLE=0 \
            PORTABLE=1 \
            STATIC_RUNTIME=1 \
            NUMBER_OF_CPU_CORES="$jobs"; \
        install -D -m 0755 \
            "/src/hw/sim/native/sim_build/model_t${t}_a1_s0_x86_64_static/frost-native" \
            "/out/opt/frost-demo/bin/frost-native-t${t}"; \
        strip --strip-unneeded "/out/opt/frost-demo/bin/frost-native-t${t}"; \
        if readelf -d "/out/opt/frost-demo/bin/frost-native-t${t}" | grep -E 'lib(stdc\+\+|gcc_s|atomic)'; then \
            echo "Unexpected dynamic C++/atomic runtime linkage in frost-native-t${t}" >&2; \
            exit 1; \
        fi; \
        rm -rf "/src/hw/sim/native/sim_build/model_t${t}_a1_s0_x86_64_static"; \
    done; \
    mkdir -p /out/opt/frost-demo/apps; \
    cp -r /src/hw/sim/native/sim_build/apps/* /out/opt/frost-demo/apps/; \
    chmod -R a+rX /out/opt/frost-demo/apps; \
    install -D -m 0755 /src/demo/run_demo.sh /out/opt/frost-demo/bin/run_demo.sh

FROM ubuntu:26.04

COPY --from=build /out/opt/frost-demo /opt/frost-demo

USER ubuntu
WORKDIR /opt/frost-demo
ENTRYPOINT ["/opt/frost-demo/bin/run_demo.sh"]
