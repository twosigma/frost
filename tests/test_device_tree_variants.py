#    Copyright (c) 2026 John Goodacre.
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

"""The VCU118 device trees are the generator's output for each build."""

import importlib.util
import re
import shutil
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DTS_DIRECTORY = REPO_ROOT / "boards" / "vcu118" / "dts"
GENERATOR = DTS_DIRECTORY / "gen_device_tree.py"
RISCV_PKG = REPO_ROOT / "hw" / "rtl" / "cpu_and_mem" / "cpu" / "riscv_pkg.sv"

# What differs between the compiled integer tree and a compiled RVY tree.
RVY_PROPERTIES = {"model", "riscv,isa", "riscv,isa-extensions", "reg"}


def _generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("gen_device_tree", GENERATOR)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _rated_clock(generator: ModuleType, base_name: str) -> int:
    """Return the CPU clock that a base tree gives."""
    found = generator.CPU_CLOCK_PATTERN.findall((DTS_DIRECTORY / base_name).read_text())
    (clock,) = {int(value) for _, value in found}
    return clock


def _compile(source: Path, output: Path) -> bytes:
    subprocess.run(
        ["dtc", "-I", "dts", "-O", "dtb", "-o", str(output), str(source)], check=True
    )
    return output.read_bytes()


def _decompile(blob: Path) -> list[str]:
    result = subprocess.run(
        ["dtc", "-I", "dtb", "-O", "dts", str(blob)],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.splitlines()


def test_committed_trees_are_the_generated_trees() -> None:
    """Each committed tree is, byte for byte, what the generator writes."""
    generator = _generator()
    committed = {
        name: variant.committed_name
        for name, variant in generator.VARIANTS.items()
        if variant.committed_name is not None
    }
    assert committed == {
        "integer": "frost_vcu118.dts",
        "purecap": "frost_vcu118_purecap.dts",
    }
    for name, file_name in committed.items():
        assert generator.generate(name) == (DTS_DIRECTORY / file_name).read_text(), (
            f"{file_name} is stale: run gen_device_tree.py --write"
        )


def test_integer_tree_lists_no_rvy_extension() -> None:
    """With RVY off the tree is the base, whatever the Svyrg setting."""
    generator = _generator()
    base = (DTS_DIRECTORY / "frost_vcu118.dts").read_text()
    for svyrg in (False, True):
        assert generator.generate("integer", svyrg=svyrg) == base
        isa, extensions = generator.advertised("integer", svyrg=svyrg)
        assert "c" in extensions and "ssnpm" in extensions
        assert not {"y", "zylg", "zyhybrid", "svyrg"} & set(extensions)
        assert isa.startswith("rv64imafdc_")


def test_purecap_tree_advertises_the_rvy_build() -> None:
    """The purecap list is the integer list less c and ssnpm, plus the RVY names."""
    generator = _generator()
    _, integer = generator.advertised("integer")
    isa, purecap = generator.advertised("purecap", svyrg=False)
    assert set(integer) - set(purecap) == {"c", "ssnpm"}
    assert set(purecap) - set(integer) == {"y", "zca", "zylg"}
    assert isa.startswith("rv64imafdy_zfa_")
    assert "_zbs_zca_zcb_zcmop_zkt_zylg_smaia_" in isa
    assert [e for e in purecap if e in integer] == [e for e in integer if e in purecap]
    # RV64Y has no Zcd, and the purecap build has no pointer masking.
    assert not {"c", "zcd", "ssnpm", "zyhybrid"} & set(purecap)


def test_hybrid_linux_tree_keeps_compressed_floating_point() -> None:
    """Integer pointer mode has Zcd and Ssnpm: the hybrid tree lists c, zcd, ssnpm."""
    generator = _generator()
    _, purecap = generator.advertised("purecap", svyrg=False)
    isa, hybrid = generator.advertised("hybrid-linux", svyrg=False)
    assert set(hybrid) - set(purecap) == {"c", "ssnpm", "zcd", "zyhybrid"}
    assert set(purecap) <= set(hybrid)
    assert isa.startswith("rv64imafdcy_zfa_")


def test_hybrid_vector_tree_adds_the_vector_build_s_extensions() -> None:
    """The hybrid tree with V is the hybrid's changes to the integer vector tree."""
    generator = _generator()
    _, scalar = generator.advertised("integer")
    _, hybrid = generator.advertised("hybrid-linux")
    isa, vector = generator.advertised("hybrid-linux-vector")
    base = generator.read_base((DTS_DIRECTORY / "frost_vcu118_vector.dts").read_text())
    integer = {name for line in base.extension_lines for name in line}
    assert {"v", "zve64d", "zvl256b"} <= integer - set(scalar)
    assert set(scalar) <= set(hybrid) and not (set(hybrid) - set(scalar)) & integer
    assert set(vector) == integer | (set(hybrid) - set(scalar))
    assert len(vector) == len(set(vector))
    source = generator.generate("hybrid-linux-vector")
    assert '/include/ "frost_vcu118_vector.dts"' in source
    assert f'riscv,isa = "{isa}";' in source
    assert "0x00000000 0x7f000000>;" in source
    clocked = generator.with_cpu_clock("hybrid-linux-vector", 125_000_000)
    assert "/include/" not in clocked
    assert len(re.findall(r"(?:timebase|clock)-frequency = <125000000>;", clocked)) == 5


def test_single_letters_are_in_canonical_order() -> None:
    """The letters of every riscv,isa keep the standard order, "y" after "v"."""
    generator = _generator()
    for name in generator.VARIANTS:
        isa, extensions = generator.advertised(name)
        letters = isa.removeprefix("rv64").split("_")[0]
        assert list(letters) == sorted(letters, key="imafdqlcbkjtpvhy".index), name
        assert [e for e in extensions if len(e) == 1] == list(letters), name


@pytest.mark.skipif(shutil.which("dtc") is None, reason="dtc is not installed")
@pytest.mark.parametrize("clock", (100_000_000, 125_000_000, 162_500_000))
def test_hybrid_vector_tree_compiles(clock: int, tmp_path: Path) -> None:
    """The compiled tree is the integer vector tree but for the RVY properties.

    A clock other than the integer vector tree's own changes its clocks too.
    """
    generator = _generator()
    committed = tmp_path / "committed.dtb"
    _compile(DTS_DIRECTORY / "frost_vcu118_vector.dts", committed)
    source = tmp_path / "vector.dts"
    source.write_text(generator.with_cpu_clock("hybrid-linux-vector", clock))
    _compile(source, tmp_path / "vector.dtb")
    old, new = _decompile(committed), _decompile(tmp_path / "vector.dtb")
    changed = {
        after.split("=")[0].strip()
        for before, after in zip(old, new, strict=True)
        if before != after
    }
    rated = _rated_clock(generator, generator.VECTOR_BASE_NAME)
    clocks = {"timebase-frequency", "clock-frequency"} if clock != rated else set()
    assert changed == RVY_PROPERTIES | clocks


def test_svyrg_follows_one_setting_in_rvy_trees_only() -> None:
    """Svyrg is advertised by every RVY tree once its logic is merged."""
    generator = _generator()
    for name, variant in generator.VARIANTS.items():
        default_isa, default = generator.advertised(name)
        isa, extensions = generator.advertised(name, svyrg=True)
        assert ("svyrg" in default) == (variant.rvy and generator.SVYRG_RTL_MERGED)
        assert ("svyrg" in extensions) == variant.rvy
        if variant.rvy:
            assert extensions[-1] == "svyrg" and isa.endswith("_svvptc_svyrg")
            source = generator.generate(name, svyrg=True)
            assert '"svvptc", "svyrg";' in source and f'riscv,isa = "{isa}";' in source
    # The setting is on exactly when the design has the Svyrg logic, which is
    # in every RVY build and no other.
    package = RISCV_PKG.read_text()
    in_design = re.search(r"localparam bit RVYSvyrg\s*=\s*RVY;", package) is not None
    assert generator.SVYRG_RTL_MERGED == in_design


def test_rvy_memory_node_ends_below_the_tag_table() -> None:
    """An RVY tree declares the DDR4 less its top 1/128."""
    generator = _generator()
    for name in ("purecap", "hybrid-linux"):
        source = generator.generate(name)
        assert "0x00000000 0x7f000000>;" in source
        assert '/include/ "frost_vcu118.dts"' in source


@pytest.mark.skipif(shutil.which("dtc") is None, reason="dtc is not installed")
def test_compiled_rvy_trees_differ_from_the_integer_tree_as_described(
    tmp_path: Path,
) -> None:
    """A compiled RVY tree is the integer tree with four properties replaced."""
    generator = _generator()
    shutil.copy(DTS_DIRECTORY / "frost_vcu118.dts", tmp_path)
    integer_source = tmp_path / "integer.dts"
    integer_source.write_text(generator.generate("integer"))
    integer = _compile(integer_source, tmp_path / "integer.dtb")
    assert integer == _compile(
        tmp_path / "frost_vcu118.dts", tmp_path / "committed.dtb"
    )
    integer_lines = _decompile(tmp_path / "integer.dtb")
    for name in ("purecap", "hybrid-linux"):
        source = tmp_path / f"{name}.dts"
        source.write_text(generator.generate(name))
        _compile(source, tmp_path / f"{name}.dtb")
        lines = _decompile(tmp_path / f"{name}.dtb")
        assert len(lines) == len(integer_lines)
        changed = {
            new.split("=")[0].strip()
            for old, new in zip(integer_lines, lines, strict=True)
            if old != new
        }
        assert changed == RVY_PROPERTIES


def test_cpu_clock_tree_replaces_the_five_cpu_clock_properties() -> None:
    """A slower-clock tree sets the timebase and the four device clocks only."""
    generator = _generator()
    base = (DTS_DIRECTORY / "frost_vcu118.dts").read_text()
    assert len(re.findall(r"(?:timebase|clock)-frequency = <200000000>;", base)) == 5
    for name in ("integer", "purecap"):
        source = generator.with_cpu_clock(name, 100_000_000)
        assert "/include/" not in source
        assert "<200000000>" not in source
        assert (
            len(re.findall(r"(?:timebase|clock)-frequency = <100000000>;", source)) == 5
        )
        assert "spi-max-frequency = <20000000>;" in source
    with pytest.raises(generator.DescriptionError):
        generator.with_cpu_clock("purecap", 1 << 32)


@pytest.mark.skipif(shutil.which("dtc") is None, reason="dtc is not installed")
@pytest.mark.parametrize("name", ("integer", "purecap"))
def test_cpu_clock_tree_compiles_to_the_committed_tree_but_its_clocks(
    name: str, tmp_path: Path
) -> None:
    """At the rated clock the tree is the committed blob; at another, only clocks move."""
    generator = _generator()
    committed_name = generator.VARIANTS[name].committed_name
    committed = _compile(DTS_DIRECTORY / committed_name, tmp_path / "committed.dtb")
    rated = tmp_path / "rated.dts"
    rated.write_text(generator.with_cpu_clock(name, 200_000_000))
    assert _compile(rated, tmp_path / "rated.dtb") == committed
    slow = tmp_path / "slow.dts"
    slow.write_text(generator.with_cpu_clock(name, 100_000_000))
    _compile(slow, tmp_path / "slow.dtb")
    old, new = _decompile(tmp_path / "committed.dtb"), _decompile(tmp_path / "slow.dtb")
    assert len(old) == len(new)
    changed = [(a.strip(), b.strip()) for a, b in zip(old, new, strict=True) if a != b]
    assert len(changed) == 5
    for before, after in changed:
        assert before.endswith("= <0xbebc200>;") and after.endswith("= <0x5f5e100>;")
        assert before.split("=")[0] == after.split("=")[0]
        assert before.split("=")[0].strip() in ("timebase-frequency", "clock-frequency")
