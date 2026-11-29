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

# Options that an RVY build cannot have. tests/Makefile and hw/sim/native/Makefile
# include this file for the arguments of FROST_VERILATOR_EXTRA_ARGS. The design
# refuses the same pairs at elaboration (cpu_ooo, cpu_top), but Verilator reports
# that stop as a warning, which -Wno-fatal would let through.
#
# The value of the last definition or parameter wins, as in Verilator. FROST_RVY
# selects RVY whenever it is defined.
rvy_option_value = $(lastword $(patsubst +define+$(1)=%,%,$(patsubst -D$(1)=%,%,$(filter \
	+define+$(1)=% -D$(1)=%,$(FROST_VERILATOR_EXTRA_ARGS)))))
RVY_OPTION_DEFINED := $(filter +define+FROST_RVY +define+FROST_RVY=% -DFROST_RVY \
	-DFROST_RVY=%,$(FROST_VERILATOR_EXTRA_ARGS))
ifneq ($(RVY_OPTION_DEFINED),)
ifneq ($(filter-out 0,$(call rvy_option_value,FROST_MOV_LOAD_STEER)),)
$(error FROST_RVY=1 cannot be built with FROST_MOV_LOAD_STEER=1: a load must not take its \
	authority from the source of the move that writes its base)
endif
ifneq ($(filter-out 0,$(patsubst -GVECTOR=%,%,$(lastword $(filter \
	-GVECTOR=%,$(FROST_VERILATOR_EXTRA_ARGS))))),)
$(error FROST_RVY=1 cannot be built with the vector unit (VECTOR=1): vector accesses have \
	no capability checks)
endif
endif
