#!/bin/sh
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

# GCC can return success after refusing a .gcda file. Version diagnostics
# in particular carry no warning option and survive -Wno-missing-profile.
set -eu
log=$(mktemp)
trap 'rm -f -- "$log"' 0 1 2 15
status=0
LC_ALL=C "$@" 2>"$log" || status=$?
cat "$log" >&2
if grep -Eq '\.gcda|coverage-mismatch' "$log"; then
    echo "CoreMark profile rejected" >&2
    exit 1
fi
exit "$status"
