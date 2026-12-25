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

# Build and run the two-hart coherence protocol model. README.md lists the
# configurations, their sizes and the time and memory that they need.

CXX      := g++
CXXFLAGS := -std=c++17 -O2 -Wall -Wextra -Werror -pthread
OUT      ?= sim_build
THREADS  ?= 4

MODEL := $(OUT)/home_model
RUN   := $(MODEL) --threads $(THREADS)

.PHONY: all small full mutants clean

all: $(MODEL)

$(MODEL): home_model.cpp Makefile
	mkdir -p $(OUT)
	$(CXX) $(CXXFLAGS) -o $@ $<

# The configurations that the fast tests also run.
small: $(MODEL)
	$(RUN) --config c1 --config c6 --stages 0 --stages 1 --stages 2
	$(RUN) --config c2 --config c5 --stages 0

# The larger ones.
full: small
	$(RUN) --config c3 --stages 0 --stages 1 --stages 2
	$(RUN) --config c5 --stages 1 --stages 2
	$(RUN) --config c4 --config c2x --config c5x --stages 0
	$(RUN) --config c2 --config c4 --stages 1

# Reverse one protocol rule at a time.
mutants: $(MODEL)
	$(RUN) --controls

clean:
	rm -rf $(OUT)
