# Copyright (c) 2026 John Goodacre.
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

# Use the same default and validation in direct Make builds, model producers,
# native simulation and the cocotb runner. Quote flags such as -GFOO=1'b1.
ifneq ($(MAKECMDGOALS),clean)
rvy_selector := $(dir $(lastword $(MAKEFILE_LIST)))../../tests/sim_rvy.py
rvy_quote = '$(subst ','"'"',$(1))'
rvy_args := $(shell python3 -B $(call rvy_quote,$(rvy_selector)) \
    $(call rvy_quote,$(FROST_VERILATOR_EXTRA_ARGS)) \
    $(call rvy_quote,$(origin FROST_RVY)) $(call rvy_quote,$(FROST_RVY)))
ifneq ($(.SHELLSTATUS),0)
$(error Cannot resolve RVY simulation options)
endif
override export FROST_VERILATOR_EXTRA_ARGS := $(rvy_args)
endif

# Options that a purecap-only build cannot have. tests/Makefile and hw/sim/native/Makefile
# include this file for the arguments of FROST_VERILATOR_EXTRA_ARGS. The design
# refuses the same pair at elaboration (cpu_ooo), but Verilator reports
# that stop as a warning, which -Wno-fatal would let through.
#
# Preserve command order, including chained definitions and both -D spellings.
rvy_defines := $(foreach arg,$(FROST_VERILATOR_EXTRA_ARGS),$(strip \
    $(subst +, ,$(patsubst +define+%,%,$(filter +define+%,$(arg)))) \
    $(patsubst -D%,%,$(filter -D%,$(arg))) \
    $(patsubst --D%,%,$(filter --D%,$(arg)))))
rvy_option_value = $(lastword $(patsubst $(1)=%,%,$(filter $(1)=%,$(rvy_defines))))
RVY_OPTION_DEFINED := $(filter FROST_RVY=1,$(rvy_defines))
RVY_HYBRID_OPTION_DEFINED := $(filter FROST_RVY_HYBRID=1,$(rvy_defines))
ifneq ($(RVY_OPTION_DEFINED),)
ifeq ($(RVY_HYBRID_OPTION_DEFINED),)
ifneq ($(filter-out 0,$(call rvy_option_value,FROST_MOV_LOAD_STEER)),)
$(error In a purecap-only build FROST_RVY=1 cannot be built with FROST_MOV_LOAD_STEER=1: a load must not take its \
	authority from the source of the move that writes its base)
endif
endif
endif
