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

# Copyright 2026 Two Sigma Open Source, LLC
# SPDX-License-Identifier: Apache-2.0

# Cocotb 2.1 inserts the filter in an unquoted shell assignment. Pass the
# original regex through the environment and expand it inside double quotes
# on the results recipe. The compile rules keep their ordinary environment.
ifneq ($(origin COCOTB_TEST_FILTER),undefined)
export FROST_SIM_TEST_FILTER := $(value COCOTB_TEST_FILTER)
$(COCOTB_RESULTS_FILE): private override COCOTB_TEST_FILTER := "$${FROST_SIM_TEST_FILTER}"
endif
