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
    $(call rvy_quote,$(origin FROST_RVY)) $(call rvy_quote,$(FROST_RVY)) \
    $(call rvy_quote,$(origin FROST_RVY_HYBRID)) $(call rvy_quote,$(FROST_RVY_HYBRID)))
ifneq ($(.SHELLSTATUS),0)
$(error Cannot resolve RVY simulation options)
endif
override export FROST_VERILATOR_EXTRA_ARGS := $(rvy_args)
endif

# Standalone top-level benches also need the matching RVY parameter.
rvy_defines := $(foreach arg,$(FROST_VERILATOR_EXTRA_ARGS),$(strip \
    $(subst +, ,$(patsubst +define+%,%,$(filter +define+%,$(arg)))) \
    $(patsubst -D%,%,$(filter -D%,$(arg))) \
    $(patsubst --D%,%,$(filter --D%,$(arg)))))
RVY_OPTION_DEFINED := $(filter FROST_RVY=1,$(rvy_defines))
