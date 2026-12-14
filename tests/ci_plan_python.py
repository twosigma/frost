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


"""Run a CI planner with the exported image's pure Python packages.

Usage: python3 -I -S tests/ci_plan_python.py IMAGE.tar PLANNER.py [args...]

The simulation planner imports the registry, pytest's expression parser
and PyYAML. It doesn't run a simulator or need native extensions. Read just
the pip layers of the Buildx export and put their Python sources on an
isolated import path.
"""

import json
from pathlib import Path
import runpy
import sys
import tarfile
import tempfile
import zipfile


def planner_packages(image: Path, bundle: Path) -> None:
    """Copy Python sources from the image's pip installs into an importable zip."""
    with tarfile.open(image) as archive, zipfile.ZipFile(bundle, "w") as packages:
        manifest = archive.extractfile("manifest.json")
        assert manifest is not None
        (entry,) = json.load(manifest)
        config = archive.extractfile(entry["Config"])
        assert config is not None
        # History includes metadata-only instructions with no corresponding layer.
        commands = (
            step["created_by"]
            for step in json.load(config)["history"]
            if not step.get("empty_layer")
        )
        for command, name in zip(commands, entry["Layers"], strict=True):
            if "python3 -m pip install" not in command:
                continue
            data = archive.extractfile(name)
            assert data is not None
            with tarfile.open(fileobj=data, mode="r|*") as layer:
                for member in layer:
                    _, sep, module = member.name.partition("/site-packages/")
                    if sep and module.endswith(".py") and member.isfile():
                        source = layer.extractfile(member)
                        assert source is not None
                        packages.writestr(module, source.read())


if __name__ == "__main__":
    if not sys.flags.isolated or not sys.flags.no_site:
        raise SystemExit("Run with python3 -I -S to exclude host packages")
    with tempfile.TemporaryDirectory() as tmp:
        bundle = Path(tmp) / "packages.zip"
        planner_packages(Path(sys.argv.pop(1)), bundle)
        planner = Path(sys.argv.pop(1)).resolve()
        sys.path.extend([str(planner.parent), str(bundle)])
        runpy.run_path(str(planner), run_name="__main__")
