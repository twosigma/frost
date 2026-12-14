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

# Atomic ECC scrub writeback test, with the program in BRAM.
# The DDR pattern is at the rounded +2 GiB relocation boundary from BRAM.
override APP_TUNE_FLAGS += -mcmodel=large
SRC_C := main.c
# Fixed low image. Inherited build settings must not move the reset code
# or put the program on top of a fixed DDR test address.
BRAM_ONLY := 1
include ../../common/common.mk
