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

"""Run the generic physical address maps, including the 56-bit build boundary.

Run the matrix with ``pytest -v test_pmap.py`` after cleaning tests/ in the image.
The individual cpu_top_pmap_* registry targets expose each configuration directly.
"""

import pytest

from test_run_cocotb import CocotbRunner


@pytest.mark.cocotb
@pytest.mark.slow
@pytest.mark.parametrize("bits", [32, 55, 56])
def test_cpu_top_pmap(bits: int) -> None:
    """Run the cpu_top physical address map matrix."""
    runner = CocotbRunner.for_test(f"cpu_top_pmap_{bits}")
    run = runner.run_simulation(check=False)
    assert not runner.check_for_failures(run)
