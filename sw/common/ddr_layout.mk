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

# The DDR layout of an RVY design, read by the software builds and, through
# ddr_layout.py, ddr_layout.tcl and ddr_layout.h, by the host tools and the
# programs that probe the end of memory.
#
# An RVY design with its tag controller keeps one tag bit per 16-byte granule
# of DDR in a table in DDR's top 1/128 (riscv_pkg::RvyTagTableBytes), where
# every access faults. Programs, their heaps, device trees and boot images end
# below the table. ddr_layout.py and ddr_layout.tcl read the line below.
override FROST_TAG_GRANULE_BYTES := 16

# 1 for a build of a program for such a design, else empty. A FROST_PURECAP
# program runs only on an RVY design. FROST_RVY_EXTERNAL_TAGS=1 designs keep
# the tags outside DDR and have no table. Recursive: a build's own settings
# count wherever it includes this file.
override FROST_TAG_TABLE = $(if $(filter 1,$(FROST_RVY) $(FROST_PURECAP)),$(if $(filter 1,$(FROST_RVY_EXTERNAL_TAGS)),,1))

# Shell arithmetic: the bytes of a DDR bank of $(1) bytes below its table.
frost_ddr_data_bytes = (($(1)) - ($(1)) / (8 * $(FROST_TAG_GRANULE_BYTES)))

# __frost_ddr_usable_bytes for a build that links the linker scripts' own
# 1 GiB window rather than common.mk's. $(1), when set, is a simulation's
# backing and takes the window's place. On a 1 or 2 GiB bank with a table the
# result ends below the table. An empty result keeps the script's own value.
frost_ddr_capacity_error = FROST_DDR_CAPACITY_LOG2_BYTES must be 30..37 (1..128 GiB; 512 MiB is unsupported)
frost_bank_log2 = $(or $(strip $(FROST_DDR_CAPACITY_LOG2_BYTES)),30)
frost_default_window_bytes = $(if $(and $(filter 1,$(words $(frost_bank_log2))),$(filter 30 31 32 33 34 35 36 37,$(frost_bank_log2))),$(if $(filter 1-30 1-31,$(FROST_TAG_TABLE)-$(frost_bank_log2)),$(shell window=$$(($(call frost_ddr_data_bytes,1 << $(frost_bank_log2)))); backing=$$(($(or $(strip $(1)),1 << 30))); printf '0x%x' $$((backing < window ? backing : window))),$(strip $(1))),$(error $(frost_ddr_capacity_error)))
