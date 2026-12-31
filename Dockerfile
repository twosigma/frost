# Copyright 2026 Two Sigma Open Source, LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# TestRIG's random instruction generator, QuickCheckVEngine
# (tests/test_testrig.py), builds in its own stage so the Haskell toolchain
# stays out of the image. Ubuntu supplies GHC, and cabal-install uses a
# checksummed upstream archive. The Hackage index state fixes the versions
# of the engine's library dependencies.
FROM ubuntu:26.04 AS qcvengine
ARG GHC_VERSION=9.10.3
ARG QCVENGINE_COMMIT=5e15965a819ca1be9f14d2e8e319e98fd89a557f
ARG QCVENGINE_HACKAGE_INDEX_STATE=2026-10-01T00:00:00Z
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates git ghc curl xz-utils libgmp-dev libffi-dev libnuma-dev zlib1g-dev \
    && rm -rf /var/lib/apt/lists/* \
    && ghc --numeric-version | grep -Fx "${GHC_VERSION}"
ARG CABAL_VERSION=3.18.2.0
ARG CABAL_SHA256=b4f4c83135da77cfc18ccd6056398ca714a2dad86d5f635621ffdda8f9afe587
RUN curl -fL -o /tmp/cabal.tar.xz https://github.com/haskell/cabal/releases/download/cabal-install-v${CABAL_VERSION}/cabal-install-${CABAL_VERSION}-x86_64-linux-unknown.tar.xz \
    && echo "${CABAL_SHA256}  /tmp/cabal.tar.xz" | sha256sum -c - \
    && tar -xJf /tmp/cabal.tar.xz -C /usr/local/bin cabal && rm /tmp/cabal.tar.xz \
    && cabal --version
RUN git clone https://github.com/CTSRD-CHERI/QuickCheckVEngine.git /tmp/qcvengine \
    && cd /tmp/qcvengine \
    && git checkout ${QCVENGINE_COMMIT} \
    && cabal update --index-state=${QCVENGINE_HACKAGE_INDEX_STATE} \
    && cabal build --index-state=${QCVENGINE_HACKAGE_INDEX_STATE} QCVEngine \
    && install -D -m 0755 "$(cabal list-bin QCVEngine)" /opt/qcvengine/QCVEngine \
    && install -D -m 0644 LICENSE /opt/qcvengine/LICENSE

# TestRIG uses the upstream RVFI-DII implementation and vector model together
# with the CHERI Alliance register operations in Integer Pointer Mode.
FROM ubuntu:26.04 AS sail_riscv
ARG SAIL_RISCV_VERSION=0.17.1-frost-rvy
ARG SAIL_RISCV_COMMIT=23337e32c831e3cb569f5c3ffd7e3bfea1c62524
ARG SAIL_RISCV_SHA256=488bbbee740ff8826750feffe64f79cf8f29e838cf8c853336a7d3df12d15069
ARG SAIL_CHERI_COMMIT=f76bb1985d22a779e1131002617d06ddb9cbee3b
ARG SAIL_CHERI_SHA256=b6b43641b34160637bb147f77578de20cdee11f3fc939c3a8d80cc16f2ef8448
ARG SAIL_VERSION=0.20.3
ARG SAIL_SHA256=8d7cd75624ece407d7001ad32905a13ae111d5cc1a055404f21510e113207e3f
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates clang cmake curl g++ libgmp-dev make python3 zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
# Use checksummed tarballs for the compiler and both models. Upstream
# dependencies are fetched here so that CMake can build offline.
RUN <<'SAIL_SOURCES'
set -eu
fetch_archive() {
    curl -fsSL --retry 3 "$2" -o source.tar.gz
    echo "$3  source.tar.gz" | sha256sum -c -
    mkdir "$1"
    tar -xzf source.tar.gz -C "$1" --strip-components=1
    rm source.tar.gz
}
fetch_archive sail "https://github.com/rems-project/sail/releases/download/${SAIL_VERSION}-binary/sail-Linux-x86_64.tar.gz" "$SAIL_SHA256"
fetch_archive upstream "https://codeload.github.com/riscv/sail-riscv/tar.gz/${SAIL_RISCV_COMMIT}" "$SAIL_RISCV_SHA256"
fetch_archive alliance "https://codeload.github.com/CHERI-Alliance/sail-riscv/tar.gz/${SAIL_CHERI_COMMIT}" "$SAIL_CHERI_SHA256"
fetch_archive elfio https://codeload.github.com/serge1/ELFIO/tar.gz/9814eaaa7623e05b1e2dd11794eb6404afac9040 \
    eebb4a1392eccec5f926d7ff06fdc1106a70c93b01ae04e04bb3ce9dfef5cd8e
fetch_archive asio https://codeload.github.com/chriskohlhoff/asio/tar.gz/refs/tags/asio-1-36-0 \
    0310a76b27e1854f09f696b30de57dc490b5e1b17faed1eb8c9a2891f956e52b
fetch_archive berkeley_softfloat https://codeload.github.com/ucb-bar/berkeley-softfloat-3/tar.gz/afdc157e71f0d97508301ac0965defead49c679b \
    fe5b8f89b44a706c16d1b780dbc8ea119f6e341c3b8d3b3e0952e0e98ba5a829
fetch_archive jsoncons https://codeload.github.com/danielaparker/jsoncons/tar.gz/refs/tags/v1.10.0 \
    c829350a2eece662beb378143e2ab1c1cbb07d703687bf168626665a8a7d8bc1
mkdir cli11_hpp
curl -fsSL --retry 3 https://github.com/CLIUtils/CLI11/releases/download/v2.6.2/CLI11.hpp -o cli11_hpp/CLI11.hpp
echo "227a16fe5f9f8ada80c3c409492475536f597e7bd83a6c26eacc3c8c149a9295  cli11_hpp/CLI11.hpp" | sha256sum -c -
SAIL_SOURCES
ENV PATH=/build/sail/bin:${PATH}
RUN --network=none --mount=type=bind,source=scripts/prepare_sail.py,target=/tmp/prepare_sail.py \
    python3 /tmp/prepare_sail.py upstream alliance \
    && cmake -S upstream -B out -DCMAKE_BUILD_TYPE=Release -DBUILD_RELEASE=ON \
        -DCMAKE_C_COMPILER=clang -DCMAKE_CXX_COMPILER=clang++ -DCMAKE_CXX_FLAGS_RELEASE="-O1" \
        -DFETCHCONTENT_SOURCE_DIR_CLI11_HPP=/build/cli11_hpp -DFETCHCONTENT_SOURCE_DIR_JSONCONS=/build/jsoncons \
        -DFETCHCONTENT_SOURCE_DIR_BERKELEY_SOFTFLOAT=/build/berkeley_softfloat \
        -DFETCHCONTENT_SOURCE_DIR_ELFIO=/build/elfio -DFETCHCONTENT_SOURCE_DIR_ASIO=/build/asio/asio \
    && cmake --build out --target sail_riscv_sim --parallel 4 \
    && install -Ds -m 0755 out/c_emulator/sail_riscv_sim /opt/sail/bin/sail_riscv_sim \
    && /opt/sail/bin/sail_riscv_sim --version | grep -Fx "${SAIL_RISCV_VERSION}" \
    && /opt/sail/bin/sail_riscv_sim --help | grep -F -- '--rvfi-dii' \
    && mkdir -p /opt/sail/share/doc/sail-riscv \
    && cp upstream/LICENCE upstream/dependencies/softfloat/COPYING.txt /opt/sail/share/doc/sail-riscv/ \
    && cp alliance/LICENCE /opt/sail/share/doc/sail-riscv/CHERI-Alliance-LICENCE \
    && cp sail/LICENSE /opt/sail/share/doc/sail-riscv/Sail-LICENSE \
    && cp sail/THIRD_PARTY_FILES.md /opt/sail/share/doc/sail-riscv/Sail-THIRD_PARTY_FILES.md \
    && cp upstream/dependencies/CLI11/LICENSE /opt/sail/share/doc/sail-riscv/CLI11-LICENSE \
    && cp upstream/dependencies/elfio/LICENSE.txt /opt/sail/share/doc/sail-riscv/ELFIO-LICENSE \
    && cp upstream/dependencies/jsoncons/LICENSE /opt/sail/share/doc/sail-riscv/jsoncons-LICENSE \
    && cp upstream/dependencies/asio/COPYING upstream/dependencies/asio/LICENSE_1_0.txt /opt/sail/share/doc/sail-riscv/ \
    && cd / && rm -rf /build

# The riscv-vector-tests generator (tests/test_riscv_vector_tests.py) is a Go
# program, so it builds in its own stage and the Go toolchain stays out of the
# image. The Go release is checksummed, the suite and its test environment are
# pinned by commit, and go.sum pins the Go modules the generator needs. Only the
# suite tree with its built generator and merger is copied forward; the final
# image builds the suite's Spike-based patcher (pspike) against its own Spike.
FROM ubuntu:26.04 AS riscv_vector_tests
ARG GO_VERSION=1.24.4
ARG GO_SHA256=77e5da33bb72aeaef1ba4418b6fe511bc4d041873cbf82e5aa6318740df98717
ARG RISCV_VECTOR_TESTS_COMMIT=f76bff121dce91b6b23e1d37be77a5e44af914c3
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates git curl make gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fL -o /tmp/go.tar.gz https://dl.google.com/go/go${GO_VERSION}.linux-amd64.tar.gz \
    && echo "${GO_SHA256}  /tmp/go.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/go.tar.gz -C /usr/local && rm /tmp/go.tar.gz
ENV PATH=/usr/local/go/bin:$PATH GOFLAGS=-mod=readonly
RUN git clone https://github.com/chipsalliance/riscv-vector-tests.git /opt/riscv-vector-tests \
    && cd /opt/riscv-vector-tests \
    && git checkout ${RISCV_VECTOR_TESTS_COMMIT} \
    && git submodule update --init --depth 1 \
    && go version | grep -F "go${GO_VERSION} " \
    && make build \
    && rm -rf .git env/riscv-test-env/.git

# The RVY compiler, which builds programs for capability pointers, builds in
# its own stage: a change to another tool does not rebuild it, and only its
# install tree goes into the image. It is the CHERI Alliance LLVM fork that
# Capabilities Limited maintains, which has no binary release, at one commit of
# its branch rvy-0910-upstream. It has the RISC-V target only and the tools
# FROST's builds call, linked into one program, plus compiler-rt's builtins for
# the two capability ABIs in sw/common/arch.mk.
FROM ubuntu:26.04 AS rvy_llvm
ARG RVY_LLVM_VERSION=0fe2e9c432335ff4f98ce92d5e92cc083d1becd0
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates git cmake ninja-build g++ python3 \
    && rm -rf /var/lib/apt/lists/*
# One RUN, so that the source and build trees stay out of the build cache.
# Linking takes the most memory, so it is limited to two links at a time. The
# one program (LLVM's driver) holds exactly the tools the distribution list
# names, and their links, such as ld.lld and llvm-strip, install with it.
RUN git init -q /tmp/rvy-llvm \
    && cd /tmp/rvy-llvm \
    && git remote add origin https://github.com/Capabilities-Limited/cheri-alliance-llvm-project.git \
    && git fetch -q --depth 1 origin ${RVY_LLVM_VERSION} \
    && git checkout -q FETCH_HEAD \
    && test "$(git rev-parse HEAD)" = "${RVY_LLVM_VERSION}" \
    && cmake -G Ninja -S llvm -B build \
        -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_INSTALL_PREFIX=/opt/rvy-llvm \
        -DLLVM_ENABLE_PROJECTS="clang;lld" \
        -DLLVM_TARGETS_TO_BUILD=RISCV \
        -DLLVM_DEFAULT_TARGET_TRIPLE=riscv64-unknown-elf \
        -DLLVM_PARALLEL_LINK_JOBS=2 \
        -DLLVM_TOOL_LLVM_DRIVER_BUILD=ON \
        -DLLVM_DISTRIBUTION_COMPONENTS="llvm-driver;clang;lld;llvm-ar;llvm-nm;llvm-objcopy;llvm-objdump;llvm-size;clang-resource-headers" \
        -DLLVM_TOOL_DSYMUTIL_BUILD=OFF -DLLVM_TOOL_LLVM_CGDATA_BUILD=OFF \
        -DLLVM_TOOL_LLVM_CXXFILT_BUILD=OFF -DLLVM_TOOL_LLVM_DEBUGINFOD_BUILD=OFF \
        -DLLVM_TOOL_LLVM_DEBUGINFOD_FIND_BUILD=OFF -DLLVM_TOOL_LLVM_DWP_BUILD=OFF \
        -DLLVM_TOOL_LLVM_GSYMUTIL_BUILD=OFF -DLLVM_TOOL_LLVM_IFS_BUILD=OFF \
        -DLLVM_TOOL_LLVM_LIBTOOL_DARWIN_BUILD=OFF -DLLVM_TOOL_LLVM_LIPO_BUILD=OFF \
        -DLLVM_TOOL_LLVM_ML_BUILD=OFF -DLLVM_TOOL_LLVM_MT_BUILD=OFF \
        -DLLVM_TOOL_LLVM_PROFDATA_BUILD=OFF -DLLVM_TOOL_LLVM_RC_BUILD=OFF \
        -DLLVM_TOOL_LLVM_READOBJ_BUILD=OFF -DLLVM_TOOL_LLVM_SYMBOLIZER_BUILD=OFF \
        -DLLVM_TOOL_SANCOV_BUILD=OFF -DCLANG_TOOL_CLANG_INSTALLAPI_BUILD=OFF \
        -DCLANG_TOOL_CLANG_SCAN_DEPS_BUILD=OFF \
        -DCLANG_ENABLE_STATIC_ANALYZER=OFF -DCLANG_ENABLE_ARCMT=OFF \
        -DLLVM_INCLUDE_TESTS=OFF -DLLVM_INCLUDE_EXAMPLES=OFF -DLLVM_INCLUDE_BENCHMARKS=OFF \
        -DLLVM_ENABLE_ZLIB=OFF -DLLVM_ENABLE_ZSTD=OFF -DLLVM_ENABLE_LIBXML2=OFF \
        -DLLVM_ENABLE_LIBEDIT=OFF \
    && cmake --build build --parallel $(nproc) --target install-distribution-stripped \
    && for abi in rv64ymac:l64pc128 rv64ymafdc:l64pc128d; do \
        flags="-march=${abi%:*}_zicsr_zifencei_zylg -mabi=${abi#*:} -mno-relax -ffreestanding -fno-stack-protector -O2" \
        && cmake -G Ninja -S compiler-rt/lib/builtins -B build-${abi%:*} \
            -DCMAKE_BUILD_TYPE=Release -DCMAKE_SYSTEM_NAME=Generic \
            -DCMAKE_TRY_COMPILE_TARGET_TYPE=STATIC_LIBRARY -DLLVM_RUNTIMES_BUILD=ON \
            -DCMAKE_INSTALL_PREFIX=/opt/rvy-llvm/lib/rvy-builtins/${abi%:*}-${abi#*:} \
            -DCMAKE_C_COMPILER=/opt/rvy-llvm/bin/clang -DCMAKE_ASM_COMPILER=/opt/rvy-llvm/bin/clang \
            -DCMAKE_AR=/opt/rvy-llvm/bin/llvm-ar -DCMAKE_RANLIB=/opt/rvy-llvm/bin/llvm-ranlib \
            -DCMAKE_NM=/opt/rvy-llvm/bin/llvm-nm \
            -DCMAKE_C_COMPILER_TARGET=riscv64-unknown-elf -DCMAKE_ASM_COMPILER_TARGET=riscv64-unknown-elf \
            -DCMAKE_C_FLAGS="$flags" -DCMAKE_ASM_FLAGS="$flags" \
            -DCOMPILER_RT_DEFAULT_TARGET_ONLY=ON -DCOMPILER_RT_BAREMETAL_BUILD=ON \
            -DCOMPILER_RT_OS_DIR=baremetal -DLLVM_ENABLE_PER_TARGET_RUNTIME_DIR=OFF \
            -DCOMPILER_RT_BUILTINS_ENABLE_PIC=OFF -DCOMPILER_RT_BUILD_CRT=OFF \
            -DCOMPILER_RT_INCLUDE_TESTS=OFF \
        && cmake --build build-${abi%:*} --parallel $(nproc) --target install \
        || exit 1; \
    done \
    && for project in llvm clang lld compiler-rt; do \
        install -D -m 0644 $project/LICENSE.TXT /opt/rvy-llvm/share/doc/rvy-llvm/$project-LICENSE.TXT \
        || exit 1; \
    done \
    && cd / && rm -rf /tmp/rvy-llvm \
    && for tool in clang clang-cpp ld.lld llvm-ar llvm-nm llvm-objcopy llvm-objdump llvm-size llvm-strip; do \
        /opt/rvy-llvm/bin/$tool --version > /dev/null || exit 1; \
    done \
    && /opt/rvy-llvm/bin/clang --version | grep -F "${RVY_LLVM_VERSION}" \
    && printf 'int main(void) { return 0; }\n' > /tmp/main.c \
    && /opt/rvy-llvm/bin/clang --target=riscv64-unknown-elf -march=rv64ymac_zicsr_zifencei_zylg \
        -mabi=l64pc128 -nostdlib -fuse-ld=lld -Wl,-e,main /tmp/main.c -o /tmp/main.elf \
    && rm /tmp/main.c /tmp/main.elf

# Development and CI image. The core tools use pinned upstream releases.
FROM ubuntu:26.04

# Disable interactive package prompts.
ENV DEBIAN_FRONTEND=noninteractive

# cocotb 2.1 requires Verilator 5.036 or newer.
ARG VERILATOR_VERSION=5.054

ARG Z3_VERSION=5.3.2

ARG BOOLECTOR_VERSION=3.2.4

# LLVM supplies clang, clang-format and clang-tidy from the same release.
ARG LLVM_VERSION=23.1.4
ARG LLVM_SHA256=25d814fda50d5fb0084b42be09605d8b1595d49d5e2e03a3345d7e112ff6f9f3

# Install system dependencies
RUN apt-get update && apt-get install -y \
    # Python
    python3 \
    python3-venv \
    python3-pip \
    # Build tools (shared by Verilator, Yosys, and Boolector)
    make \
    git \
    xxd \
    gawk \
    autoconf \
    flex \
    bison \
    g++ \
    pkg-config \
    # Python, GCC and QEMU source-build dependencies
    ca-certificates \
    libbz2-dev \
    liblzma-dev \
    libsqlite3-dev \
    libzstd-dev \
    uuid-dev \
    libgdbm-dev \
    libgmp-dev \
    libmpfr-dev \
    libmpc-dev \
    libglib2.0-dev \
    libpixman-1-dev \
    libssl-dev \
    libncurses-dev \
    texinfo \
    # Downloads and archive extraction
    curl \
    xz-utils \
    # Verilator build dependencies
    help2man \
    perl \
    libfl2 \
    libfl-dev \
    zlib1g-dev \
    # Yosys build dependencies
    tcl-dev \
    libreadline-dev \
    libffi-dev \
    libboost-all-dev \
    # Cleanup apt cache
    && rm -rf /var/lib/apt/lists/*

# Build a released native GCC; Ubuntu's gcc-16 package is a prerelease.
ARG GCC_VERSION=16.2.0
ARG GCC_SHA256=e6738e29597f733270731aa90600f37ffdc045079dfc27ec7e8192cc81085c3e
RUN curl -fL -o /tmp/gcc.tar.xz https://ftp.gnu.org/gnu/gcc/gcc-${GCC_VERSION}/gcc-${GCC_VERSION}.tar.xz \
    && echo "${GCC_SHA256}  /tmp/gcc.tar.xz" | sha256sum -c - \
    && tar -xJf /tmp/gcc.tar.xz -C /tmp \
    && mkdir /tmp/gcc-build \
    && cd /tmp/gcc-build \
    && /tmp/gcc-${GCC_VERSION}/configure --prefix=/opt/gcc \
        --enable-languages=c,c++ --disable-multilib --disable-bootstrap \
    && make -j$(nproc) \
    && make install-strip \
    && ln -sf /opt/gcc/bin/gcc /opt/gcc/bin/cc \
    && ln -sf /opt/gcc/bin/g++ /opt/gcc/bin/c++ \
    && echo /opt/gcc/lib64 > /etc/ld.so.conf.d/frost-gcc.conf \
    && ldconfig \
    && rm -rf /tmp/gcc*
ENV PATH="/opt/gcc/bin:${PATH}"

# cocotb embeds Python, so install the shared library and register it with ld.so.
# Keep /usr/bin/python3 for distribution utilities; repo commands use /usr/local.
ARG PYTHON_VERSION=3.14.9
ARG PYTHON_SHA256=e02d9ac21cebda6e46435369744a92c65cc7cd8669697694122cf97ffacd1e53
RUN curl -fL -o /tmp/python.tar.xz https://www.python.org/ftp/python/${PYTHON_VERSION}/Python-${PYTHON_VERSION}.tar.xz \
    && echo "${PYTHON_SHA256}  /tmp/python.tar.xz" | sha256sum -c - \
    && tar -xJf /tmp/python.tar.xz -C /tmp \
    && cd /tmp/Python-${PYTHON_VERSION} \
    && ./configure --enable-shared --with-ensurepip=install \
    && make -j$(nproc) \
    && make install \
    && ldconfig \
    && rm -rf /tmp/Python-* /tmp/python.tar.xz

# Install the three tools used by the repo and Clang's builtin headers/runtime.
# These upstream executables statically link LLVM; the archive's other tools
# and shared LLVM libraries would add several GB to every CI image transfer.
RUN curl -fL -o /tmp/llvm.tar.xz https://github.com/llvm/llvm-project/releases/download/llvmorg-${LLVM_VERSION}/LLVM-${LLVM_VERSION}-Linux-X64.tar.xz \
    && echo "${LLVM_SHA256}  /tmp/llvm.tar.xz" | sha256sum -c - \
    && mkdir -p /opt/llvm \
    && tar -xJf /tmp/llvm.tar.xz -C /opt/llvm --strip-components=1 --wildcards \
        '*/bin/clang' '*/bin/clang++' '*/bin/clang-[0-9]*' \
        '*/bin/clang-format' '*/bin/clang-tidy' '*/lib/clang/*' \
    && rm /tmp/llvm.tar.xz
ENV PATH="/opt/llvm/bin:${PATH}"
# Ubuntu also has a prerelease GCC directory without C++ libraries. Tell both
# native Clang drivers to use the complete, released GCC installed above.
RUN echo '--gcc-toolchain=/opt/gcc' > /opt/llvm/bin/clang.cfg \
    && cp /opt/llvm/bin/clang.cfg /opt/llvm/bin/clang++.cfg \
    && clang --version | grep -F "version ${LLVM_VERSION}" \
    && clang-tidy --version | grep -F "version ${LLVM_VERSION}" \
    && clang-format --version | grep -F "version ${LLVM_VERSION}"

ARG PIP_VERSION=26.2.2
ARG CMAKE_VERSION=4.4.4
ARG MESON_VERSION=1.12.1
ARG NINJA_VERSION=1.13.2
RUN python3 -m pip install --no-cache-dir \
    "pip==${PIP_VERSION}" "cmake==${CMAKE_VERSION}" "meson==${MESON_VERSION}" "ninja==${NINJA_VERSION}"

# Install Verible (SystemVerilog formatter and linter)
ARG VERIBLE_VERSION=0.0-4296-g0f262651
ARG VERIBLE_SHA256=8569defb891d2316067613ea00442af28a7a09d405d95b54c0c91f9942d26635
RUN curl -fL -o /tmp/verible.tar.gz https://github.com/chipsalliance/verible/releases/download/v${VERIBLE_VERSION}/verible-v${VERIBLE_VERSION}-linux-static-x86_64.tar.gz \
    && echo "${VERIBLE_SHA256}  /tmp/verible.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/verible.tar.gz -C /usr/local --strip-components=1 \
    && rm /tmp/verible.tar.gz

# Build Verilator from source
RUN git clone https://github.com/verilator/verilator.git /tmp/verilator \
    && cd /tmp/verilator \
    && git checkout v${VERILATOR_VERSION} \
    && autoconf \
    && ./configure \
    && make -j$(nproc) \
    && make install \
    && rm -rf /tmp/verilator

# Build Yosys from source (0.67+ uses CMake). Yosys and SymbiYosys are
# released together. Each version is declared beside its build, so changing
# it rebuilds only from that layer on.
ARG YOSYS_VERSION=0.70
RUN git clone https://github.com/YosysHQ/yosys.git /tmp/yosys \
    && cd /tmp/yosys \
    && git checkout v${YOSYS_VERSION} \
    && git submodule update --init --recursive \
    && cmake -S . -B build -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_C_COMPILER=clang -DCMAKE_CXX_COMPILER=clang++ \
        -DYOSYS_USE_BUNDLED_LIBS=ON \
    && cmake --build build --parallel $(nproc) \
    && cmake --install build --strip \
    && rm -rf /tmp/yosys

# Build SymbiYosys from source. Keep it aligned with Yosys; older SBY used the
# removed ABC -fast option.
ARG SBY_VERSION=0.70
RUN git clone https://github.com/YosysHQ/sby.git /tmp/sby \
    && cd /tmp/sby \
    && git checkout v${SBY_VERSION} \
    && make install \
    && rm -rf /tmp/sby

# yosys-smtbmc needs the Z3 CLI.
RUN git clone https://github.com/Z3Prover/z3.git /tmp/z3 \
    && cd /tmp/z3 \
    && git checkout z3-${Z3_VERSION} \
    && cmake -S . -B build -DCMAKE_BUILD_TYPE=Release \
    && cmake --build build --parallel $(nproc) \
    && cmake --install build --strip \
    && rm -rf /tmp/z3

# Build Lingeling directly rather than through contrib/setup-lingeling.sh, so
# it gets -Wno-error=incompatible-pointer-types (needed with GCC 14+) and C17
# instead of GCC 15+'s C23 default. Boolector requires the CMake policy
# compatibility setting. Its btor2tools parser uses the pinned release commit.
ARG BTOR2TOOLS_COMMIT=e6941e37e056084ab6e51c5c1eee6233089a330d
RUN git clone https://github.com/Boolector/boolector.git /tmp/boolector \
    && cd /tmp/boolector \
    && git checkout ${BOOLECTOR_VERSION} \
    && mkdir -p deps/install/lib deps/install/include \
    && cd deps \
    && git clone https://github.com/arminbiere/lingeling.git \
    && cd lingeling \
    && git checkout 89a167d0d2efe98d983c87b5b84175b40ea55842 \
    && ./configure.sh -fPIC \
    && sed -i 's/^CFLAGS=\(.*\)/CFLAGS=\1 -std=gnu17 -Wno-error=incompatible-pointer-types/' makefile \
    && make -j$(nproc) \
    && cp liblgl.a ../install/lib/ \
    && cp lglib.h ../install/include/ \
    && cd /tmp/boolector \
    && sed -i "s/^COMMIT_ID=.*/COMMIT_ID=\"${BTOR2TOOLS_COMMIT}\"/" contrib/setup-btor2tools.sh \
    && ./contrib/setup-btor2tools.sh \
    && CMAKE_POLICY_VERSION_MINIMUM=3.5 ./configure.sh \
    && cd build \
    && make -j$(nproc) \
    && make install \
    && rm -rf /tmp/boolector

# Permit a bind-mounted checkout owned by the invoking host user.
RUN git config --global --add safe.directory /workspace

# OpenOCD is Ubuntu's package (apt layer below). That layer fails unless the
# package reports this upstream release, and ``frost.py doctor`` checks it too.
ARG OPENOCD_VERSION=0.12.0

# Host packages for the Buildroot Linux image build (OpenSBI, the test
# userspace, and the NIC module built against Debian's kernel headers; no
# kernel is compiled here), the QEMU boot check, and the OpenOCD debug tests.
# The same packages serve ``load_software.py <board> linux_boot``. liblz4-dev
# supplies lz4.h for Verilator's FST trace writer, which WAVES=1 compiles into
# every model. Keep the layer late to preserve the expensive tool-build cache
# above.
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    patch \
    cpio \
    rsync \
    bc \
    file \
    unzip \
    wget \
    bzip2 \
    ccache \
    libssl-dev \
    libelf-dev \
    libncurses-dev \
    device-tree-compiler \
    libfdt-dev \
    liblz4-dev \
    openocd \
    libslirp-dev \
    && rm -rf /var/lib/apt/lists/* \
    && openocd_banner="$(openocd --version 2>&1)" \
    && printf '%s\n' "$openocd_banner" | grep -Fx "Open On-Chip Debugger ${OPENOCD_VERSION}"

# Python's ensurepip does not install setuptools or wheel, and QEMU's offline
# build environment needs both to install its bundled qemu.qmp wheel.
ARG SETUPTOOLS_VERSION=84.2.1
ARG WHEEL_VERSION=0.48.0
RUN python3 -m pip install --no-cache-dir \
    "setuptools==${SETUPTOOLS_VERSION}" "wheel==${WHEEL_VERSION}"

# QEMU's RISC-V system emulator and its bundled OpenSBI, for CI's Linux boot check.
ARG QEMU_VERSION=11.1.2
ARG QEMU_SHA256=731b5681e4bb18be313231579b8efd0296c5b015fa36dc533874b639ba838016
RUN curl -fL -o /tmp/qemu.tar.xz https://download.qemu.org/qemu-${QEMU_VERSION}.tar.xz \
    && echo "${QEMU_SHA256}  /tmp/qemu.tar.xz" | sha256sum -c - \
    && tar -xJf /tmp/qemu.tar.xz -C /tmp \
    && cd /tmp/qemu-${QEMU_VERSION} \
    && ./configure --target-list=riscv64-softmmu --disable-docs --disable-werror \
        --disable-gtk --disable-sdl --disable-opengl --disable-virglrenderer \
        --disable-download \
    && make -j$(nproc) \
    && make install \
    && qemu-system-riscv64 --version | grep -F "${QEMU_VERSION}" \
    && test -f /usr/local/share/qemu/opensbi-riscv64-generic-fw_dynamic.bin \
    && rm -rf /tmp/qemu*

# Python test and pre-commit dependencies. Ruff and mypy live in the pinned
# pre-commit hook environments, so the lint gate has only one version of each.
ARG COCOTB_VERSION=2.1.0
ARG PYTEST_VERSION=9.1.1
ARG PYTEST_COV_VERSION=7.1.0
ARG PRE_COMMIT_VERSION=4.7.0
ARG CLICK_VERSION=8.5.0
RUN python3 -m pip install --no-cache-dir \
    "cocotb==${COCOTB_VERSION}" \
    "pytest==${PYTEST_VERSION}" \
    "pytest-cov==${PYTEST_COV_VERSION}" \
    "pre-commit==${PRE_COMMIT_VERSION}" \
    "click==${CLICK_VERSION}"

# Spike is pinned so architecture-test reference signatures are reproducible.
# The fp_engine_equiv bench links the SoftFloat library it installs
# (libsoftfloat.so and include/softfloat).
# Its bundled libfdt needs C17: C23 makes memchr preserve const qualifiers.
# ``dtc`` comes from the apt layer. Keep this late to preserve earlier
# tool-build caches.
ARG SPIKE_VERSION=02b1dc182164bb73b19b050676dd89f0834f8b2e
RUN git clone https://github.com/riscv-software-src/riscv-isa-sim.git /tmp/riscv-isa-sim \
    && cd /tmp/riscv-isa-sim \
    && git checkout ${SPIKE_VERSION} \
    && mkdir build \
    && cd build \
    && CFLAGS="-O2 -std=gnu17" ../configure --prefix=/usr/local \
    && make -j$(nproc) \
    && make install \
    && strip --strip-debug /usr/local/bin/spike /usr/local/bin/spike-log-parser \
        /usr/local/bin/xspike /usr/local/bin/termios-xspike \
        /usr/local/lib/libriscv.so /usr/local/lib/libcustomext.so \
        /usr/local/lib/libsoftfloat.so \
    && rm -rf /tmp/riscv-isa-sim

# sv2v converts SystemVerilog for the portable Ethernet synthesis check, which
# uses Yosys's read_verilog frontend. Keep this release identical to the pin in
# tests/net10g/synthesize.py, which uses this binary only when its version
# matches that pin and otherwise downloads the pinned archive. ``unzip`` comes
# from the apt layer above. Keep this late to preserve earlier tool-build
# caches.
ARG SV2V_VERSION=0.0.13
ARG SV2V_SHA256=552799a1d76cd177b9b4cc63a3e77823a3d2a6eb4ec006569288abeff28e1ff8
RUN curl -fL -o /tmp/sv2v-Linux.zip https://github.com/zachjs/sv2v/releases/download/v${SV2V_VERSION}/sv2v-Linux.zip \
    && echo "${SV2V_SHA256}  /tmp/sv2v-Linux.zip" | sha256sum -c - \
    && unzip -j /tmp/sv2v-Linux.zip sv2v-Linux/sv2v -d /usr/local/bin \
    && mkdir -p /usr/local/share/doc/sv2v \
    && unzip -j /tmp/sv2v-Linux.zip sv2v-Linux/LICENSE sv2v-Linux/NOTICE \
        -d /usr/local/share/doc/sv2v \
    && chmod 0755 /usr/local/bin/sv2v \
    && chmod 0444 /usr/local/share/doc/sv2v/* \
    && rm -f /tmp/sv2v-Linux.zip

# One RISC-V toolchain for bare-metal apps, OpenSBI and Linux. Bare-metal
# Makefiles explicitly disable PIE and use FROST's startup/runtime; OpenSBI
# retains its PIE link and Linux userspace uses musl. Keep this archive aligned
# with frost_rv64_defconfig and the external tree's toolchain hash.
ARG BOOTLIN_RISCV64_MUSL_VERSION=2026.08-1
ARG BOOTLIN_RISCV64_MUSL_SHA256=f8d96c08c00141280103aaf17ed7c19ccbc9b79a35baf94ede05e7f97f37182a
RUN curl -fL -o /tmp/bootlin-riscv64.tar.xz \
        https://toolchains.bootlin.com/downloads/releases/toolchains/riscv64-lp64d/tarballs/riscv64-lp64d--musl--bleeding-edge-${BOOTLIN_RISCV64_MUSL_VERSION}.tar.xz \
    && echo "${BOOTLIN_RISCV64_MUSL_SHA256}  /tmp/bootlin-riscv64.tar.xz" | sha256sum -c - \
    && tar -xJf /tmp/bootlin-riscv64.tar.xz -C /opt \
    && rm -f /tmp/bootlin-riscv64.tar.xz \
    && ln -s /opt/riscv64-lp64d--musl--bleeding-edge-${BOOTLIN_RISCV64_MUSL_VERSION} /opt/riscv64-linux-musl

# Shared compiler prefix. Buildroot downloads the same release itself so
# native Vivado loaders can build the userspace too.
ENV PATH="/opt/riscv64-linux-musl/bin:${PATH}"
ENV RISCV_PREFIX=riscv64-linux-
ENV FROST_LINUX_CROSS_COMPILE=riscv64-linux-
ENV FROST_LINUX_TOOLCHAIN_PATH=/opt/riscv64-linux-musl

# Reproducible VS Code extension build/test/package tooling.
ARG NODE_VERSION=26.12.1
ARG NPM_VERSION=12.2.1
ARG NODE_SHA256=6170b2d474e1c626f43cff3adc118df9fe3b573258a4fc3d850c8dbc6b079bbd
RUN curl -fL -o /tmp/node.tar.xz https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz \
    && echo "${NODE_SHA256}  /tmp/node.tar.xz" | sha256sum -c - \
    && tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1 \
    && rm /tmp/node.tar.xz \
    && npm install --global --ignore-scripts "npm@${NPM_VERSION}"

# The same reference serves ELF probes and both RVFI-DII jobs.
COPY --from=sail_riscv /opt/sail/ /usr/local/
RUN sail_riscv_sim --help | grep -F -- '--rvfi-dii'
COPY --from=qcvengine /opt/qcvengine/QCVEngine /usr/local/bin/QCVEngine
COPY --from=qcvengine /opt/qcvengine/LICENSE /usr/local/share/doc/qcvengine/LICENSE
RUN ! ldd /usr/local/bin/QCVEngine | grep -F "not found"

# riscv-vector-tests (tests/test_riscv_vector_tests.py): the suite tree with its
# generator and merger from the stage above, plus pspike, the Spike-based
# patcher that records each test's expected results. pspike links against the
# Spike installed earlier in this image.
COPY --from=riscv_vector_tests /opt/riscv-vector-tests /opt/riscv-vector-tests
RUN g++ -std=c++17 -O2 -I/usr/local/include -L/usr/local/lib \
        /opt/riscv-vector-tests/pspike/pspike.cc -lriscv -lfesvr -Wl,-rpath,/usr/local/lib \
        -o /opt/riscv-vector-tests/build/pspike \
    && strip --strip-debug /opt/riscv-vector-tests/build/pspike \
    && ! ldd /opt/riscv-vector-tests/build/pspike | grep -F "not found" \
    && chmod -R a+rX /opt/riscv-vector-tests

# Buildroot rejects Ubuntu 26.04's uutils install (upstream issue #12166).
# GNU install is supplied by coreutils alongside it; select that implementation
# for the native host-package and target-rootfs installs at container runtime.
RUN update-alternatives --install /usr/bin/install install /usr/bin/gnuinstall 100

# Only the fixed coverage/VPI ABI is eligible. Build outside the checkout
# with the same inputs for the image and the isolated qualification run.
ARG FROST_VERILATOR_PREBUILT_RT=0
RUN <<'FROST_RT'
set -eu
[ "$FROST_VERILATOR_PREBUILT_RT" = 1 ] || exit 0
# Archive owners can coincide with the UID that runs the build.
if [ "$(id -u)" = 0 ]; then
    chown root:root /usr/local/bin /usr/local/share
    find /usr/local/include -type d -exec chown root:root {} +
    find /opt/llvm ! -uid 0 -exec chown -h root:root {} +
    chmod 0755 /usr/local/bin /usr/local/share /usr/local/include
fi
env -i PATH=/opt/llvm/bin:/usr/bin:/bin LC_ALL=C /usr/local/bin/python3 -I - <<'PY'
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()

base = Path("/opt/frost-verilator-rt")
cwd = base / "empty"
cwd.mkdir(mode=0o555, parents=True)
out = base / "v2"
out.mkdir()
# The compiler cannot populate its working directory or the include trees.
credentials = {}
if os.getuid() == 0:
    os.chown(out, 65534, 65534)
    credentials = dict(user=65534, group=65534, extra_groups=[])

inc = Path("/usr/local/share/verilator/include")
driver = Path("/opt/llvm/bin/clang++")
resource = "/opt/llvm/lib/clang/23"
env = {"PATH": "/opt/llvm/bin:/usr/bin:/bin", "LC_ALL": "C"}
flags = [
    "--no-default-config", "--gcc-toolchain=/opt/gcc", "-resource-dir=" + resource,
    "--target=x86_64-unknown-linux-gnu", "-march=x86-64", "--sysroot=/",
    "-stdlib=libstdc++", "-Os", f"-I{inc}", f"-I{inc}/vltstd",
    "-DVERILATOR=1", "-DVM_COVERAGE=1", "-DVM_SC=0", "-DVM_TIMING=0",
    "-DVM_TRACE=0", "-DVM_TRACE_FST=0", "-DVM_TRACE_VCD=0", "-DVM_TRACE_SAIF=0",
    "-DVM_VPI=1", "-faligned-new", "-fcf-protection=none", "-Wno-bool-operation",
    "-Wno-int-in-bool-context", "-Wno-shadow", "-Wno-sign-compare",
    "-Wno-subobject-linkage", "-Wno-tautological-compare", "-Wno-uninitialized",
    "-Wno-unused-but-set-parameter", "-Wno-unused-but-set-variable",
    "-Wno-unused-parameter", "-Wno-unused-variable", "-Wno-unknown-warning-option",
    "-Wno-parentheses-equality", "-std=gnu++17",
]
# Measure the isolated driver's effective search order, including system paths.
probe = subprocess.run(
    [driver, *flags, "-v", "-E", "-x", "c++", "/dev/null", "-o", "/dev/null"],
    check=True, cwd=cwd, env=env, **credentials, stderr=subprocess.PIPE, text=True,
).stderr
target, = re.findall(r"^Target: (.+)$", probe, re.M)
gcc, = re.findall(r"^Selected GCC installation: (.+)$", probe, re.M)
builtin, = re.findall(r" -resource-dir (\S+)", probe)
start = probe.index("#include <...> search starts here:\n")
search = probe[start:probe.index("End of search list.", start)].splitlines()[1:]
if builtin != resource or target != "x86_64-unknown-linux-gnu" or not search:
    raise ValueError(probe)
manifest = {
    "schema": 2, "cwd": str(cwd), "env": env, "driver": str(driver),
    "resource": builtin, "target": target, "gcc": gcc,
    "search": [name.strip() for name in search], "flags": flags,
    "abi": "Verilator 5.054 / Clang 23.1.4 / libstdc++ 16.2.0 / x86_64-linux-gnu",
    "inputs": {str(p): digest(p) for p in (
        driver, driver.with_name("clang++.cfg"), inc / "verilated.mk",
        Path("/usr/local/bin/verilator"), Path("/usr/local/bin/verilator_bin"),
        Path("/usr/bin/make"),
    )},
    "objects": {},
}
roots = [inc, Path(resource), Path("/opt/gcc"), Path("/usr/include"), Path("/usr/local/include")]
for suffix in ("", "_dpi", "_vpi", "_cov", "_covergroup", "_threads"):
    name = "verilated" + suffix
    src, obj, dep = inc / (name + ".cpp"), out / (name + ".o"), out / (name + ".d")
    args = ["-MD", "-MF", str(dep), "-c", "-o", str(obj), str(src)]
    subprocess.run([driver, *flags, *args], check=True, cwd=cwd, env=env, **credentials)
    files = sorted(set(dep.read_text().replace("\\\n", " ").split()[1:]))
    if str(src) not in files:
        raise ValueError(src)
    for path in files:
        p = Path(path)
        if not any(p.resolve(strict=True).is_relative_to(root) for root in roots):
            raise ValueError(path)
        manifest["inputs"][path] = digest(p)
    manifest["objects"][obj.name] = {"args": args, "files": files, "sha256": digest(obj)}
    dep.unlink()
# Pin each spelling and link hop, including ancestors traversed before "..".
paths = manifest["paths"] = {}
def pin(path):
    name = str(path)
    if name in paths:
        return
    real = path.resolve(strict=True)
    link = os.readlink(path) if path.is_symlink() else None
    paths[name] = [str(real), link]
    pin(path.parent)
    pin(real)
    if link:
        pin(path.parent / link)

# Include probes can observe names without reading a file. Visit even directories
# reached through symlinks, once per real path.
directories = manifest["directories"] = {}
def inventory(path):
    pin(path)
    path = path.resolve(strict=True)
    if str(path) in directories:
        return
    entries = list(os.scandir(path))
    names = sorted((e.name, e.is_symlink(), e.is_dir()) for e in entries)
    directories[str(path)] = hashlib.sha256(json.dumps(names).encode()).hexdigest()
    for entry in entries:
        if entry.is_symlink():
            pin(Path(entry.path))
        if entry.is_dir():
            inventory(Path(entry.path))

for name in manifest["search"]:
    inventory(Path(name))
(out / "manifest.json").touch()
for path in [cwd, Path(gcc), Path(resource), *out.iterdir(), *map(Path, manifest["inputs"])]:
    pin(path)
(out / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n")
for path in [*out.iterdir(), out]:
    if os.getuid() == 0:
        os.chown(path, 0, 0)
    path.chmod(0o555 if path == out else 0o444)
PY
FROST_RT

# The RVY compiler from its stage above. The builds of programs for capability
# pointers take it from FROST_RVY_LLVM. It stays off PATH, so clang is still
# the LLVM release installed above. Keep this late, so that a new compiler
# rebuilds no tool layer.
COPY --from=rvy_llvm /opt/rvy-llvm /opt/rvy-llvm
ENV FROST_RVY_LLVM=/opt/rvy-llvm
RUN linked_libraries="$(ldd /opt/rvy-llvm/bin/llvm)" \
    && ! printf '%s\n' "$linked_libraries" | grep -F "not found"

# Embed the exact inputs used by frost.py doctor and install the entrypoint.
# Fix timestamps in this layer so checkouts and fresh runners produce the
# same layer when the tool layers and these inputs match. Mount the context
# on the existing /mnt directory so BuildKit needs no new mountpoint files.
RUN --mount=type=bind,target=/mnt \
    install -d -m 0755 /workspace /usr/local/share/frost-image-inputs \
    && install -m 0444 /mnt/Dockerfile /usr/local/share/frost-image-inputs/Dockerfile \
    && install -m 0444 /mnt/docker_entrypoint.py /usr/local/share/frost-image-inputs/docker_entrypoint.py \
    && install -D -m 0444 /mnt/scripts/prepare_sail.py /usr/local/share/frost-image-inputs/scripts/prepare_sail.py \
    && install -m 0755 /mnt/docker_entrypoint.py /usr/local/bin/docker_entrypoint.py \
    && chmod 0755 /usr/local/bin \
    && chmod 0755 /usr/local/lib /usr/local/share /usr/local/include \
    && touch -m -d @0 /workspace /usr/local/bin /usr/local/share \
        /usr/local/bin/docker_entrypoint.py /usr/local/share/frost-image-inputs \
        /usr/local/share/frost-image-inputs/scripts /usr/local/share/frost-image-inputs/scripts/prepare_sail.py \
        /usr/local/share/frost-image-inputs/Dockerfile \
        /usr/local/share/frost-image-inputs/docker_entrypoint.py
# Use the bind-mounted repository as the workspace.
WORKDIR /workspace
ENTRYPOINT ["/usr/local/bin/docker_entrypoint.py"]

# Default to a shell when no command is supplied.
CMD ["/bin/bash"]

# Usage:
#   docker build -t frost .
#   ./scripts/frost.py doctor
#   ./scripts/frost.py check
#   ./scripts/frost.py cocotb hello_world
#   ./scripts/frost.py shell
