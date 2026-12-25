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

"""Build options of the vector units, read from the design under test."""

from typing import Any


def vector_option(dut: Any, name: str) -> bool:
    """Return whether an optional feature is built into the design.

    A design without the parameter does not have the feature.
    """
    handle = getattr(dut, name, None)
    return handle is not None and bool(int(handle.value))
