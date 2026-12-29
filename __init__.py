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

"""FROST RV64GCB processor, verification, build, and software package.

The core implements machine, supervisor, and user modes, Sv39 virtual memory,
Zicntr, Zicond, Zbc, Zbkb, Zbkc, Zbkx, and Zihintpause. G includes IMAFD, Zicsr, and
Zifencei; B includes Zba, Zbb, and Zbs.
"""

from pathlib import Path as _Path

# Pytest loads this file as a top-level __init__ if the directory name is not
# a Python identifier. Package imports supply the version export.
if __name__ == "__init__" and not _Path(__file__).parent.name.isidentifier():
    __all__: list[str] = []
else:
    from ._version import __version__

    __all__ = ["__version__"]
