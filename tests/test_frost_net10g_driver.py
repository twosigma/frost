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

"""Check frost_net10g module builds and exercise driver code with C fixtures.

DKMS and linux/debian_kernel.py build the same module; the latter installs it
in the test initramfs. Kconfig and the kbuild Makefile also support an in-tree
build. dkms.conf repeats the Kconfig dependencies.
"""

import importlib.util
import re
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DRIVER_DIR = REPO_ROOT / "linux" / "frost-net10g"
DEBIAN_KERNEL = REPO_ROOT / "linux" / "debian_kernel.py"
DRIVER_SOURCE = DRIVER_DIR / "frost_net10g.c"
DKMS_CONF = DRIVER_DIR / "dkms.conf"
KBUILD_MAKEFILE = DRIVER_DIR / "Makefile"
KCONFIG = DRIVER_DIR / "Kconfig"
BR2_EXTERNAL = REPO_ROOT / "linux" / "buildroot-external"
BOARD_DIR = BR2_EXTERNAL / "board" / "frost"
DT_BINDING = BOARD_DIR / "frost,net10g.yaml"
PACKER = BOARD_DIR / "frost_boot_image.py"

# MODULE_LICENSE strings the kernel treats as GPL-compatible (license_is_gpl_compatible())
GPL_COMPATIBLE_LICENSES = {
    "GPL",
    "GPL v2",
    "GPL and additional rights",
    "Dual BSD/GPL",
    "Dual MIT/GPL",
    "Dual MPL/GPL",
}
SPDX = "SPDX-License-Identifier: GPL-2.0-only OR BSD-2-Clause"


def _dkms_conf() -> dict[str, str]:
    """Return dkms.conf's assignments (it is sourced by bash: KEY="value")."""
    values = {}
    for line in DKMS_CONF.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r'([A-Z_]+(?:\[\d+\])?)="([^"$`\\]*)"', line)
        assert match is not None, f"dkms.conf: not a plain assignment: {line!r}"
        values[match.group(1)] = match.group(2)
    return values


def _driver_macro(name: str) -> str:
    matches = re.findall(rf'^{name}\("([^"]*)"\);$', DRIVER_SOURCE.read_text(), re.M)
    assert len(matches) == 1, f"{name}: {matches}"
    return matches[0]


def _make_variables(makefile: Path, names: list[str], *args: str) -> dict[str, str]:
    """Return make's values of the named variables after reading makefile."""
    printer = "".join(f"\t@echo '{name}=$({name})'\n" for name in names)
    result = subprocess.run(
        ["make", "--no-print-directory", "-s", "-f", "-", *args],
        input=f"include {makefile}\n.PHONY: print-vars\nprint-vars:\n{printer}",
        capture_output=True,
        text=True,
        check=True,
    )
    return dict(line.split("=", 1) for line in result.stdout.splitlines())


def test_dkms_package_version_is_the_module_version() -> None:
    """dkms.conf's PACKAGE_VERSION is the driver's MODULE_VERSION."""
    assert _dkms_conf()["PACKAGE_VERSION"] == _driver_macro("MODULE_VERSION")


def test_dkms_conf_names_the_package_and_the_module() -> None:
    """dkms.conf builds frost_net10g.ko from this directory for every kernel.

    DKMS skips a kernel that lacks one of the Kconfig dependencies, which
    BUILD_EXCLUSIVE_CONFIG repeats.
    """
    conf = _dkms_conf()
    # DKMS sources the tree from /usr/src/<PACKAGE_NAME>-<PACKAGE_VERSION>/
    assert conf["PACKAGE_NAME"] == DRIVER_DIR.name
    assert conf["BUILT_MODULE_NAME[0]"] == DRIVER_SOURCE.stem
    # dkms rejects any other prefix
    assert conf["DEST_MODULE_LOCATION[0]"].startswith(("/kernel", "/updates", "/extra"))
    assert conf["AUTOINSTALL"] == "yes"
    # The Kconfig dependencies, which the forced module build bypasses
    depends = re.search(
        r"^config FROST_NET10G\n(?:\t.*\n)*?\tdepends on (.+)$",
        KCONFIG.read_text(),
        re.M,
    )
    assert depends is not None
    assert conf["BUILD_EXCLUSIVE_CONFIG"].split() == [
        f"CONFIG_{symbol.strip()}" for symbol in depends.group(1).split("&&")
    ]
    # One module, built by DKMS's default command in the tree's top directory
    assert not {key for key in conf if key.endswith("]") and not key.endswith("[0]")}
    assert not {"MAKE[0]", "BUILT_MODULE_LOCATION[0]"} & conf.keys()


@pytest.mark.parametrize(
    ("args", "obj_y", "obj_m"),
    [
        (["CONFIG_FROST_NET10G=y"], "frost_net10g.o", ""),
        (["CONFIG_FROST_NET10G=m"], "", "frost_net10g.o"),
        ([], "", ""),
        (["KBUILD_EXTMOD=/usr/src/frost-net10g"], "", "frost_net10g.o"),
    ],
    ids=["built-in", "in-tree-module", "not-selected", "external-module"],
)
def test_kbuild_makefile_serves_both_builds(
    args: list[str], obj_y: str, obj_m: str
) -> None:
    """In the kernel tree Kconfig selects the driver; out of tree it is a module."""
    values = _make_variables(KBUILD_MAKEFILE, ["obj-y", "obj-m"], *args)
    assert values == {"obj-y": obj_y, "obj-m": obj_m}


def test_driver_binds_the_device_tree_node() -> None:
    """The driver matches the compatible the binding documents and the packer emits."""
    source = DRIVER_SOURCE.read_text()
    table = re.search(r"of_device_id frost_of_match\[\] = \{(.*?)\n\};", source, re.S)
    assert table is not None
    assert re.findall(r'\.compatible = "([^"]+)"', table.group(1)) == ["frost,net10g"]
    # The module alias udev loads it by comes from this table
    assert "MODULE_DEVICE_TABLE(of, frost_of_match);" in source
    assert re.search(r"^    const: frost,net10g$", DT_BINDING.read_text(), re.M)
    assert 'compatible = "frost,net10g";' in PACKER.read_text()


def test_driver_license_is_gpl_compatible() -> None:
    """The module license keeps a distribution kernel free of the license taint."""
    assert _driver_macro("MODULE_LICENSE") in GPL_COMPATIBLE_LICENSES
    assert DRIVER_SOURCE.read_text().splitlines()[0] == f"// {SPDX}"
    for path in (KCONFIG, KBUILD_MAKEFILE, DKMS_CONF):
        assert path.read_text().splitlines()[0] == f"# {SPDX}", path.name


def test_driver_negotiates_full_width_nic_dma_without_breaking_legacy() -> None:
    """The kernel driver must not advertise 64-bit DMA then truncate descriptors."""
    source = DRIVER_SOURCE.read_text()
    assert "NET10G_ABI_EXTENDED_SUPPORTED" in source
    assert "dma_set_mask_and_coherent(dev, DMA_BIT_MASK(64))" in source
    assert "dma_set_mask_and_coherent(dev, DMA_BIT_MASK(32))" in source
    assert "writel(NET10G_ABI_EXTENDED, priv->base + NET10G_ABI_CTRL)" in source
    assert "writeq(priv->rx_ring_dma, priv->base + NET10G_RX_BASE64)" in source
    assert "writeq(priv->tx_ring_dma, priv->base + NET10G_TX_BASE64)" in source
    assert "readq(priv->base + NET10G_RX_BASE64)" in source
    assert "readq(priv->base + NET10G_TX_BASE64)" in source
    assert "desc->word1 = cpu_to_le32(upper_32_bits(dma));" in source
    assert "desc->word2 = cpu_to_le32(len);" in source
    assert "priv->wide_abi ? &desc->word3 : &desc->word2" in source
    assert "desc->addr = cpu_to_le32(lower_32_bits(dma));" not in source


def _debian_kernel() -> ModuleType:
    """Import linux/debian_kernel.py by path (it is a script, not a package)."""
    spec = importlib.util.spec_from_file_location("debian_kernel", DEBIAN_KERNEL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_debian_module_build_matches_the_dkms_package() -> None:
    """The boot module uses DKMS's sources, command, and module name.

    Both run make -C <kernel build dir> M=<build dir> modules.
    """
    helper = _debian_kernel()
    conf = _dkms_conf()
    assert helper.DRIVER_DIR == DRIVER_DIR
    assert helper.MODULE_NAME == DRIVER_SOURCE.stem == conf["BUILT_MODULE_NAME[0]"]
    source = DEBIAN_KERNEL.read_text()
    assert 'f"M={build}"' in source and '"modules"' in source
    # Only the kbuild Makefile and the source are needed: the Kconfig is for an
    # in-tree build, which an external module build bypasses.
    assert 'for name in ("Makefile", f"{driver.name}.c")' in source
    assert helper.MODULE_INIT_SCRIPT.startswith("etc/init.d/S")


def _define(name: str) -> str:
    matches = re.findall(
        rf"^#define {name}\s+(\S+)\s*$", DRIVER_SOURCE.read_text(), re.M
    )
    assert len(matches) == 1, f"{name}: {matches}"
    return matches[0]


def _group(pattern: str, text: str) -> str:
    match = re.search(pattern, text)
    assert match is not None, pattern
    return match.group(1)


def _ethtool_ops(source: str) -> str:
    ops = re.search(r"ethtool_ops frost_ethtool_ops = \{(.*?)\n\};", source, re.S)
    assert ops is not None
    return ops.group(1)


def test_driver_sizes_the_rings_from_ethtool() -> None:
    """Both rings, the page pool and the buffer arrays follow per-device sizes."""
    source = DRIVER_SOURCE.read_text()
    assert _define("FROST_RX_RING_DEFAULT") == "4096"
    assert _define("FROST_TX_RING_DEFAULT") == "512"
    assert _define("FROST_RING_MIN") == "64"
    assert _define("FROST_RING_MAX") == "4096"
    # The fixed-size constants are gone
    for gone in ("FROST_RING_ENTRIES", "FROST_RING_LOG2", "FROST_RING_MASK"):
        assert gone not in source
    assert ".pool_size = priv->rx_entries," in source
    assert "FROST_RING_BYTES(priv->rx_entries)" in source
    assert "FROST_RING_BYTES(priv->tx_entries)" in source
    assert (
        "kvcalloc(priv->rx_entries" in source and "kvcalloc(priv->tx_entries" in source
    )
    # SIZE holds log2(entries); the write is read back and checked
    assert "writel(ilog2(priv->rx_entries), priv->base + NET10G_RX_SIZE)" in source
    assert "writel(ilog2(priv->tx_entries), priv->base + NET10G_TX_SIZE)" in source
    assert "readl(priv->base + NET10G_RX_SIZE) != ilog2(priv->rx_entries)" in source
    assert "readl(priv->base + NET10G_TX_SIZE) != ilog2(priv->tx_entries)" in source
    ops = _ethtool_ops(source)
    assert ".get_ringparam" in ops and ".set_ringparam" in ops
    assert "priv->rx_entries = FROST_RX_RING_DEFAULT;" in source
    assert "priv->tx_entries = FROST_TX_RING_DEFAULT;" in source


def test_driver_ring_range_fits_the_nic_and_the_tx_queue_thresholds() -> None:
    """The range stays inside nic_pkg's SIZE limits and above the TX wake threshold."""
    pkg = (REPO_ROOT / "hw/rtl/peripherals/nic/nic_pkg.sv").read_text()
    lo = int(_group(r"RingSizeLog2Min = (\d+);", pkg))
    hi = int(_group(r"RingSizeLog2Max = (\d+);", pkg))
    ring_min = int(_define("FROST_RING_MIN"))
    for name in (
        "FROST_RING_MIN",
        "FROST_RING_MAX",
        "FROST_RX_RING_DEFAULT",
        "FROST_TX_RING_DEFAULT",
    ):
        size = int(_define(name))
        assert size & (size - 1) == 0, name
        assert (1 << lo) <= size <= (1 << hi), name
    # With Debian's fragment count the wake threshold needs no cap.
    # MAX_SKB_FRAGS (17) + 3 + ceil(65536 / 9216) = 28 to stop, twice that to wake
    assert 2 * (17 + 3 + -(-65536 // 9216)) < ring_min
    # Even the largest Kconfig fragment count (45) stays below usable capacity.
    assert 45 + 3 + -(-65536 // 9216) < ring_min


def test_driver_set_ringparam_rounds_up_and_restores_on_failure() -> None:
    """Resize frees at the old size, rebuilds at the new one, and falls back on failure."""
    source = DRIVER_SOURCE.read_text()
    body = re.search(r"static int frost_set_ringparam\(.*?\n\}\n", source, re.S)
    assert body is not None
    text = body.group(0)
    assert "roundup_pow_of_two(ring->rx_pending)" in text
    assert "roundup_pow_of_two(ring->tx_pending)" in text
    assert "ring->rx_pending < FROST_RING_MIN" in text and "return -EINVAL" in text
    assert "frost_reconfigure(" in text
    # A running interface goes through the stop and open paths, with the new sizes between them
    reconf = re.search(r"static int frost_reconfigure\(.*?\n\}\n", source, re.S)
    assert reconf is not None
    text = reconf.group(0)
    down = text.index("frost_down(ndev)")
    assign = text.index("priv->rx_entries = rx;", down)
    assert down < assign < text.index("err = frost_up(ndev)")
    assert "priv->rx_entries = old_rx;" in text and "priv->tx_entries = old_tx;" in text
    assert "priv->rx_fifo_limit = old_fifo;" in text
    # A stop after a failed resize must not tear down rings that are not there
    stop_match = re.search(r"static int frost_down\(.*?\n\}\n", source, re.S)
    assert stop_match is not None
    stop = stop_match.group(0)
    assert stop.index("if (!priv->hw_up)") < stop.index("frost_quiesce(priv)")
    assert "priv->hw_up = true;" in source and "priv->hw_up = false;" in stop


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)([A-Z])", r"_\1", name).lower()


def test_driver_exposes_every_hardware_counter_in_order() -> None:
    """Keep the driver, firmware and documentation aligned with the hardware counter map."""
    pkg = (REPO_ROOT / "hw/rtl/peripherals/nic/nic_pkg.sv").read_text()
    indexed = {
        name: int(index)
        for name, index in re.findall(r"localparam int unsigned (Cnt\w+) = (\d+);", pkg)
    }
    ordered = sorted(indexed, key=indexed.__getitem__)
    assert [indexed[name] for name in ordered] == list(range(len(ordered)))
    assert int(_group(r"NumCounters = (\d+);", pkg)) == len(ordered)
    assert int(_define("NET10G_COUNTERS"), 16) == int(
        _group(r"CounterBaseOffset = 12'h([0-9A-Fa-f]+);", pkg), 16
    )
    # The counters from NumBaseCounters on continue at CounterExtBaseOffset, past the pause registers
    num_base = int(_group(r"NumBaseCounters = (\d+);", pkg))
    assert int(_define("FROST_NUM_BASE_COUNTERS")) == num_base
    ext = int(_group(r"CounterExtBaseOffset = 12'h([0-9A-Fa-f]+);", pkg), 16)
    assert int(_define("NET10G_COUNTERS_EXT"), 16) == ext
    base = int(_group(r"CounterBaseOffset = 12'h([0-9A-Fa-f]+);", pkg), 16)
    registers = [
        int(value, 16)
        for value in re.findall(r"Offset = 12'h([0-9A-Fa-f]+);", pkg)
        if int(value, 16) not in (base, ext)
    ]
    first_span = range(base, base + 8 * num_base)
    ext_span = range(ext, ext + 8 * (len(ordered) - num_base))
    assert not [r for r in registers if r in first_span or r in ext_span]
    source = DRIVER_SOURCE.read_text()
    table = re.search(
        r"frost_stat_names\[\]\[ETH_GSTRING_LEN\] = \{(.*?)\n\};", source, re.S
    )
    assert table is not None
    names = re.findall(r'"(\w+)"', table.group(1))
    assert names == [_snake(name.removeprefix("Cnt")) for name in ordered]
    header = (REPO_ROOT / "sw/lib/include/nic.h").read_text()
    assert int(_group(r"#define NIC_NUM_COUNTERS (\d+)u", header)) == len(ordered)
    assert int(_group(r"#define NIC_NUM_BASE_COUNTERS (\d+)u", header)) == num_base
    assert int(_group(r"#define NIC_COUNTERS_EXT (0x[0-9A-Fa-f]+)u", header), 16) == ext
    for index, name in enumerate(names):
        assert int(_group(rf"#define NIC_CNT_{name.upper()} (\d+)u", header)) == index
    documentation = (REPO_ROOT / "hw/rtl/peripherals/nic/README.md").read_text()
    documented = re.findall(
        r"^\| (\d+) \| `(0x[0-9A-Fa-f]+)` \| `(\w+)` \|", documentation, re.M
    )
    assert [
        (int(index), int(offset, 16), name) for index, offset, name in documented
    ] == [
        (
            index,
            base + 8 * index if index < num_base else ext + 8 * (index - num_base),
            names[index],
        )
        for index in range(16, len(names))
    ]
    ops = _ethtool_ops(source)
    for hook in (".get_sset_count", ".get_strings", ".get_ethtool_stats"):
        assert hook in ops
    # The extended ABI reads the aligned doubleword at once, the legacy ABI re-reads the high half
    reader = re.search(r"static u64 frost_read_counter\(.*?\n\}\n", source, re.S)
    assert reader is not None
    assert "readq(reg)" in reader.group(0)
    assert "while (hi != readl(reg + 4))" in reader.group(0)


def test_driver_rx_fifo_limit_matches_the_nic_registers() -> None:
    """The driver's RX_FIFO_LIMIT constants are nic_pkg's."""
    pkg = (REPO_ROOT / "hw/rtl/peripherals/nic/nic_pkg.sv").read_text()
    for name, macro in (
        ("RxFifoLimitOffset", "NET10G_RX_FIFO_LIMIT"),
        ("RxFifoDepthOffset", "NET10G_RX_FIFO_DEPTH"),
    ):
        assert int(_define(macro), 16) == int(
            _group(rf"{name} = 12'h([0-9A-Fa-f]+);", pkg), 16
        )
    assert _define("FROST_FIFO_LIMIT_MIN") == _group(r"RxFifoLimitMin = (\d+);", pkg)
    assert _define("FROST_FIFO_LIMIT_DEFAULT") == _group(
        r"RxFifoLimitDefault = (\d+);", pkg
    )
    assert _define("FROST_FIFO_WORD_BYTES") == "8"


def test_driver_defaults_the_rx_fifo_to_the_built_depth_and_the_rx_ring_to_4096() -> (
    None
):
    """Sync #18: the MAC FIFO limit starts at the built depth, not the 4 KiB reset value."""
    source = DRIVER_SOURCE.read_text()
    assert (
        "priv->rx_fifo_limit = priv->rx_fifo_depth ? priv->rx_fifo_depth : "
        "FROST_FIFO_LIMIT_DEFAULT;" in source
    )
    # The reset value stays the register default, so a write is skipped only when they agree
    assert "priv->rx_fifo_limit == FROST_FIFO_LIMIT_DEFAULT" in source
    # The RX default fits the ring range and exceeds the TX default
    assert int(_define("FROST_RX_RING_DEFAULT")) <= int(_define("FROST_RING_MAX"))
    assert int(_define("FROST_RX_RING_DEFAULT")) > int(_define("FROST_TX_RING_DEFAULT"))


def test_driver_exposes_rx_fifo_bytes_as_a_devlink_runtime_parameter() -> None:
    """rx_fifo_bytes is a runtime devlink parameter validated against the built depth."""
    source = DRIVER_SOURCE.read_text()
    param = re.search(r"frost_devlink_params\[\] = \{(.*?)\n\};", source, re.S)
    assert param is not None
    assert '"rx_fifo_bytes"' in param.group(1)
    assert "DEVLINK_PARAM_TYPE_U32" in param.group(1)
    assert "BIT(DEVLINK_PARAM_CMODE_RUNTIME)" in param.group(1)
    validate = re.search(
        r"static int frost_dl_rx_fifo_validate\(.*?\n\}\n", source, re.S
    )
    assert validate is not None
    assert "priv->rx_fifo_depth * FROST_FIFO_WORD_BYTES" in validate.group(0)
    assert "FROST_FIFO_LIMIT_MIN * FROST_FIFO_WORD_BYTES" in validate.group(0)
    assert "% FROST_FIFO_WORD_BYTES" in validate.group(0)
    # The set callback uses the ring-size path, under RTNL
    setter = re.search(r"static int frost_dl_rx_fifo_set\(.*?\n\}\n", source, re.S)
    assert setter is not None
    text = setter.group(0)
    assert (
        text.index("rtnl_lock()")
        < text.index("frost_reconfigure(")
        < text.index("rtnl_unlock()")
    )
    assert "ctx->val.vu32 / FROST_FIFO_WORD_BYTES" in text
    # RESET returns the limit to its default, so every open writes it back and reads it back
    up = re.search(r"static int frost_up\(.*?\n\}\n", source, re.S)
    assert up is not None
    assert "frost_apply_fifo_limit(priv)" in up.group(0)
    apply_fn = re.search(r"static int frost_apply_fifo_limit\(.*?\n\}\n", source, re.S)
    assert apply_fn is not None
    assert (
        "writel(priv->rx_fifo_limit, priv->base + NET10G_RX_FIFO_LIMIT)"
        in apply_fn.group(0)
    )
    assert "readl_poll_timeout(priv->base + NET10G_RX_FIFO_LIMIT" in apply_fn.group(0)
    # Hardware without the register (depth reads 0) gets no parameter
    assert "if (priv->rx_fifo_depth) {\n\t\terr = frost_devlink_init(priv);" in source
    # Teardown unregisters before freeing, after the netdev is gone (devm runs in reverse order)
    init = re.search(r"static int frost_devlink_init\(.*?\n\}\n", source, re.S)
    assert init is not None
    text = init.group(0)
    assert text.index("frost_devlink_free") < text.index("frost_devlink_unregister")
    assert re.search(r"^\tselect NET_DEVLINK$", KCONFIG.read_text(), re.M)


def test_driver_pause_control_matches_the_nic_registers() -> None:
    """Ethtool -A drives PAUSE_CTRL, reopening a running interface, with autoneg refused."""
    pkg = (REPO_ROOT / "hw/rtl/peripherals/nic/nic_pkg.sv").read_text()
    assert int(_define("NET10G_PAUSE_CTRL"), 16) == int(
        _group(r"PauseCtrlOffset = 12'h([0-9A-Fa-f]+);", pkg), 16
    )
    assert (
        _define("NET10G_PAUSE_RX") == f"BIT({_group(r'PauseCtrlBitRx = (\d+);', pkg)})"
    )
    assert (
        _define("NET10G_PAUSE_TX") == f"BIT({_group(r'PauseCtrlBitTx = (\d+);', pkg)})"
    )
    # ABI_CTRL bit 5 advertises the registers (nic_csr builds the read value)
    assert _define("NET10G_ABI_PAUSE_SUPPORTED") == "BIT(5)"
    csr = (REPO_ROOT / "hw/rtl/peripherals/nic/nic_csr.sv").read_text()
    assert (
        "reg_word = {25'b0, 1'b1, 1'b1, 1'b1, 1'b1, rx_csum_q, 1'b1, wide_mode_q};"
        in csr
    )
    source = DRIVER_SOURCE.read_text()
    ops = _ethtool_ops(source)
    assert ".get_pauseparam" in ops and ".set_pauseparam" in ops
    setter = re.search(r"static int frost_set_pauseparam\(.*?\n\}\n", source, re.S)
    assert setter is not None
    text = setter.group(0)
    assert "if (!priv->pause_abi)" in text and "return -EOPNOTSUPP" in text
    assert "if (pause->autoneg)" in text and "return -EINVAL" in text
    assert "frost_reconfigure(" in text
    # Every open writes the bits back after RESET, and reads them back
    apply_fn = re.search(r"static int frost_apply_fifo_limit\(.*?\n\}\n", source, re.S)
    assert apply_fn is not None
    assert "writel(priv->pause, priv->base + NET10G_PAUSE_CTRL)" in apply_fn.group(0)
    assert "readl(priv->base + NET10G_PAUSE_CTRL) != priv->pause" in apply_fn.group(0)
    # The three pause counters are listed after the GMII ones
    assert '"rx_pause_frames"' in source and '"tx_paused_cycles"' in source


def test_driver_splits_tx_segments_only_for_old_hardware() -> None:
    """ABI_CTRL bit 6 lifts the 9216-byte segment split; hardware without it keeps it."""
    source = DRIVER_SOURCE.read_text()
    assert _define("NET10G_ABI_TX_LONG_SEGMENTS") == "BIT(6)"
    assert _define("FROST_TX_DESC_MAX") == "9216"
    probe = re.search(
        r"priv->tx_desc_max = \(readl\(base \+ NET10G_ABI_CTRL\) &\s+NET10G_ABI_TX_LONG_SEGMENTS\) \?\s+FIELD_MAX\(NET10G_DESC_LEN\) : FROST_TX_DESC_MAX;",
        source,
    )
    assert probe is not None
    # The transmit path splits by the per-device limit, never the constant
    xmit = re.search(r"static netdev_tx_t frost_start_xmit\(.*?\n\}\n", source, re.S)
    assert xmit is not None
    assert "FROST_TX_DESC_MAX" not in xmit.group(0)
    assert xmit.group(0).count("priv->tx_desc_max") == 4
    pkg = (REPO_ROOT / "hw/rtl/peripherals/nic/nic_pkg.sv").read_text()
    assert "bit 6 reads one" in pkg


def _run_driver_function(
    tmp_path: Path, declarations: str, function: str | tuple[str, ...], main: str
) -> None:
    """Execute driver helpers with kernel calls and hardware supplied by a C fixture."""
    source = DRIVER_SOURCE.read_text()
    bodies = []
    for name in (function,) if isinstance(function, str) else function:
        body = re.search(rf"static [^\n]* {name}\(.*?\n\}}\n", source, re.S)
        assert body is not None, name
        bodies.append(body.group(0))
    program = tmp_path / "driver_test.c"
    program.write_text(declarations + "\n" + "\n".join(bodies) + "\n" + main)
    executable = tmp_path / "driver_test"
    built = subprocess.run(
        ["cc", "-std=c11", "-Wall", "-Werror", str(program), "-o", str(executable)],
        capture_output=True,
        text=True,
    )
    assert built.returncode == 0, built.stderr
    ran = subprocess.run([str(executable)], capture_output=True, text=True)
    assert ran.returncode == 0, ran.stderr


def test_link_register_dump(tmp_path: Path) -> None:
    """Read only the documented control and status words in the v1 order."""
    source = DRIVER_SOURCE.read_text()
    ops = _ethtool_ops(source)
    for hook in ("get_regs_len", "get_regs"):
        assert re.search(rf"\.{hook}\s*=\s*frost_{hook},", ops)
    offsets = _group(r"(?s)(static const u32 frost_link_regs\[\] = \{.*?\};)", source)
    definitions = "\n".join(
        f"#define {name} {_define(name)}" for name in re.findall(r"NET10G_\w+", offsets)
    )
    _run_driver_function(
        tmp_path,
        definitions
        + r"""
#include <assert.h>
#include <stdint.h>
typedef uint32_t u32;
struct frost_priv { void *base; };
struct net_device { struct frost_priv priv; };
struct ethtool_regs { u32 version; };
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define netdev_priv(n) (&(n)->priv)
static unsigned char window[128];
static unsigned int reads;
static const u32 expected[] = {0x60, 0x64, 0x08, 0x68, 0x04, 0x40, 0x44};
static u32 readl(const unsigned char *p)
{
    assert(reads < ARRAY_SIZE(expected) && p == window + expected[reads]);
    return 0x80000000U | expected[reads++];
}
"""
        + offsets,
        ("frost_get_regs_len", "frost_get_regs"),
        r"""
int main(void)
{
    struct net_device dev = {{window}};
    struct ethtool_regs regs = {0};
    u32 words[ARRAY_SIZE(expected)] = {0};
    assert(frost_get_regs_len(&dev) == sizeof(words));
    frost_get_regs(&dev, &regs, words);
    assert(regs.version == 1 && reads == ARRAY_SIZE(expected));
    for (unsigned int i = 0; i < reads; i++)
        assert(words[i] == (0x80000000U | expected[i]));
}
""",
    )


def test_driver_programs_tick_from_clock_frequency(tmp_path: Path) -> None:
    """Program cycles per microsecond after reset, keeping the default for old DTs."""
    pkg = (REPO_ROOT / "hw/rtl/peripherals/nic/nic_pkg.sv").read_text()
    assert int(_define("NET10G_TICK"), 16) == int(
        _group(r"TickOffset = 12'h([0-9A-Fa-f]+);", pkg), 16
    )
    source = DRIVER_SOURCE.read_text()
    probe = _group(r"(?s)(static int frost_probe\(.*?\n\})", source)
    assert 'of_property_read_u32(dev->of_node, "clock-frequency", &clk_hz)' in probe
    assert "priv->tick = frost_tick(clk_hz);" in probe
    up = _group(r"(?s)(static int frost_up\(.*?\n\})", source)
    assert (
        up.index("NET10G_STATUS_RESET_BUSY")
        < up.index("if (priv->tick)")
        < up.index("writel(priv->tick, priv->base + NET10G_TICK)")
        < up.index("NET10G_RX_COALESCE")
        < up.index("NET10G_TX_COALESCE")
    )
    _run_driver_function(
        tmp_path,
        r"""
#include <assert.h>
#include <stdint.h>
typedef uint32_t u32;
typedef uint64_t u64;
#define USEC_PER_SEC 1000000L
#define DIV_ROUND_CLOSEST(n, d) (((n) + (d) / 2) / (d))
#define max_t(t, a, b) ((t)(a) > (t)(b) ? (t)(a) : (t)(b))
""",
        "frost_tick",
        r"""
int main(void)
{
    assert(frost_tick(322265625) == 322);
    assert(frost_tick(200000000) == 200);
    assert(frost_tick(162500000) == 163);
    assert(frost_tick(80566406) == 81);
    assert(frost_tick(UINT32_MAX) == 4295);
    assert(frost_tick(100000) == 1);
    assert(frost_tick(0) == 0);
    return 0;
}
""",
    )


def _tx_definitions() -> str:
    """Use the driver's descriptor encodings and stop/wake thresholds."""
    source = DRIVER_SOURCE.read_text()
    flags = source[
        source.index("#define NET10G_DESC_TX_FIRST") : source.index(
            "#define NET10G_DESC_CSUM_VALID"
        )
    ]
    thresholds = source[
        source.index("#define FROST_TX_DESC_MAX") : source.index(
            "/* One ring descriptor"
        )
    ]
    return flags + thresholds + f"#define FROST_RING_MIN {_define('FROST_RING_MIN')}\n"


@pytest.mark.parametrize("fragments", [17, 32, 45])
def test_tx_reap_wakes_at_descriptor_threshold(tmp_path: Path, fragments: int) -> None:
    """Check the wake boundary and frame statistics on the smallest ring."""
    _run_driver_function(
        tmp_path,
        _tx_definitions()
        + f"#define MAX_SKB_FRAGS {fragments}\n"
        + r"""
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
typedef uint32_t u32;
#define BIT(n) (1u << (n))
typedef uint64_t u64;
#define min_t(t, a, b) ((t)(a) < (t)(b) ? (t)(a) : (t)(b))
#define max_t(t, a, b) ((t)(a) > (t)(b) ? (t)(a) : (t)(b))
#define ETH_ZLEN 60
#define GSO_LEGACY_MAX_SIZE 65536
#define DIV_ROUND_UP(n, d) (((n) + (d) - 1) / (d))
struct sk_buff { unsigned int len, gso_segs, gso_size, hdr; };
struct netdev_queue { bool stopped; unsigned int completed; };
struct net_device { struct netdev_queue txq; bool running; };
struct frost_desc { u32 status; };
struct frost_buf { struct sk_buff *skb; unsigned int len; };
struct frost_priv {
    struct net_device *ndev;
    struct frost_desc tx_ring[FROST_RING_MIN];
    struct frost_buf tx_bufs[FROST_RING_MIN];
    u32 tx_clean, tx_head, tx_mask;
    bool tx_frame_err;
    unsigned int tx_packets, tx_bytes, tx_errors;
};
#define netdev_get_tx_queue(d, q) (&(d)->txq)
#define __netif_tx_lock(q, cpu) ((void)0)
#define __netif_tx_unlock(q) ((void)0)
#define frost_desc_status(p, d) ((d)->status)
#define frost_tx_unmap(p, b) ((void)0)
#define skb_is_gso(s) ((s)->gso_segs > 1)
#define skb_shinfo(s) (s)
#define skb_tcp_all_headers(s) ((s)->hdr)
#define napi_consume_skb(s, b) ((void)0)
#define u64_stats_update_begin(p) ((void)0)
#define u64_stats_update_end(p) ((void)0)
#define u64_stats_add(p, n) (*(p) += (n))
#define netif_running(d) ((d)->running)
static void __netif_txq_completed_wake(struct netdev_queue *q, unsigned int pkts,
                                       unsigned int bytes, unsigned int available,
                                       unsigned int threshold, bool down)
{
    assert(threshold == (MAX_SKB_FRAGS == 17 ? 56 : 63));
    q->completed += bytes;
    if (pkts && !down && available >= threshold)
        q->stopped = false;
}
""",
        ("frost_tx_free", "frost_tx_reap"),
        r"""
int main(void)
{
    struct net_device ndev = { .txq.stopped = true, .running = true };
    struct frost_priv priv = { .ndev = &ndev, .tx_mask = FROST_RING_MIN - 1, .tx_head = 40 };
    struct sk_buff tso = { .len = 2974, .gso_segs = 2, .gso_size = 1460, .hdr = 54 };
    struct sk_buff tiny = { .len = 42 };
    priv.tx_bufs[0] = (struct frost_buf){ .skb = &tso, .len = tso.len };
    priv.tx_bufs[1] = (struct frost_buf){ .skb = &tiny, .len = tiny.len };
    assert(frost_tx_free(&priv) < FROST_TX_STOP_DESCS);
    unsigned int threshold = MAX_SKB_FRAGS == 17 ? 56 : 63;
    unsigned int first = threshold - 1 - frost_tx_free(&priv);
    for (unsigned int i = 0; i < first; i++)
        priv.tx_ring[i].status = NET10G_DESC_DONE;
    frost_tx_reap(&priv, 64);
    assert(priv.tx_packets == 3 && priv.tx_bytes == 2 * 1514 + ETH_ZLEN);
    assert(ndev.txq.completed == tso.len + tiny.len);
    assert(frost_tx_free(&priv) == threshold - 1 && ndev.txq.stopped);
    priv.tx_ring[first].status = NET10G_DESC_DONE;
    frost_tx_reap(&priv, 64);
    assert(frost_tx_free(&priv) == threshold && !ndev.txq.stopped);
    ndev.running = false;
    ndev.txq.stopped = true;
    if (priv.tx_clean == priv.tx_head)
        priv.tx_head++;
    priv.tx_ring[priv.tx_clean].status = NET10G_DESC_DONE;
    frost_tx_reap(&priv, 64);
    assert(frost_tx_free(&priv) == (MAX_SKB_FRAGS == 17 ? 57 : 63) && ndev.txq.stopped);
    return 0;
}
""",
    )


def test_tx_unmap_matches_mapping_kind_and_skips_unmapped_descriptors(
    tmp_path: Path,
) -> None:
    """Completion and reset share exactly-once teardown of head, fragment and parameter slots."""
    _run_driver_function(
        tmp_path,
        r"""
#include <assert.h>
#include <stdbool.h>
#define DMA_TO_DEVICE 1
struct frost_priv { void *dev; };
struct frost_buf { unsigned long dma; unsigned int len; bool page_mapping; };
static int singles, pages;
static void dma_unmap_single(void *dev, unsigned long dma, unsigned int len, int dir)
{
    assert(dev && dma == 123 && len == 17 && dir == DMA_TO_DEVICE);
    singles++;
}
static void dma_unmap_page(void *dev, unsigned long dma, unsigned int len, int dir)
{
    assert(dev && dma == 456 && len == 32768 && dir == DMA_TO_DEVICE);
    pages++;
}
""",
        "frost_tx_unmap",
        r"""
int main(void)
{
    struct frost_priv priv = { .dev = &singles };
    struct frost_buf buffers[] = {
        {0, 0, false}, {123, 17, false}, {0, 0, true}, {456, 32768, true}
    };
    for (int i = 0; i < 4; i++) {
        frost_tx_unmap(&priv, &buffers[i]);
        frost_tx_unmap(&priv, &buffers[i]);
    }
    assert(singles == 1 && pages == 1);
    return 0;
}
""",
    )
    source = DRIVER_SOURCE.read_text()
    for function in ("frost_tx_reap", "frost_reset_and_free"):
        body = re.search(rf"static void {function}\(.*?\n\}}\n", source, re.S)
        assert body is not None and "frost_tx_unmap(priv, buf);" in body.group(0)


def test_tso_uses_software_for_ip_options_and_extensions(tmp_path: Path) -> None:
    """Reject possible source routes and incomplete or malformed TCP headers before TSO."""
    _run_driver_function(
        tmp_path,
        r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#define SKB_GSO_TCPV4 1
#define SKB_GSO_TCPV6 2
#define NETIF_F_GSO_MASK 3
#define ETH_HLEN 14
#define VLAN_HLEN 4
#define ETH_P_IPV6 0x86dd
#define ETH_P_IP 0x0800
#define IPPROTO_TCP 6
#define NET10G_TSO_MAX_HDR 160
#define NET10G_CTX_MSS 16383
#define NET10G_CTX_PAYLOAD 65535
#define FIELD_MAX(x) (x)
#define htons(x) (x)
typedef uint64_t netdev_features_t;
struct net_device { int unused; };
struct iphdr { unsigned char version, ihl, protocol, bytes[17]; };
struct ipv6hdr { unsigned char version, nexthdr, bytes[38]; };
static struct iphdr v4 = { .version = 4, .ihl = 5, .protocol = IPPROTO_TCP };
static struct ipv6hdr v6 = { .version = 6, .nexthdr = IPPROTO_TCP };
#define ip_hdr(skb) (&v4)
#define ipv6_hdr(skb) (&v6)
struct tcphdr { char bytes[20]; };
struct sk_buff { unsigned int len, headlen, l3, l4, hdr, protocol, encapsulation;
                 unsigned int gso_type, gso_size; };
#define skb_shinfo(skb) (skb)
#define skb_is_gso(skb) ((skb)->gso_size != 0)
#define skb_network_offset(skb) ((skb)->l3)
#define skb_headlen(skb) ((skb)->headlen)
#define skb_transport_offset(skb) ((skb)->l4)
#define vlan_get_protocol(skb) ((skb)->protocol)
static unsigned int skb_tcp_all_headers(const struct sk_buff *skb)
{
    assert(skb->headlen >= skb->l4 + sizeof(struct tcphdr));
    return skb->hdr;
}
""",
        "frost_features_check",
        r"""
int main(void)
{
    struct sk_buff skb = { .len = 3000, .headlen = 3000, .l3 = 14, .l4 = 54, .hdr = 74,
                          .protocol = ETH_P_IPV6, .gso_type = SKB_GSO_TCPV6,
                          .gso_size = 1460 };
    assert(frost_features_check(&skb, 0, 7) == 7);
    /* Same TCP packet with a 24-byte IPv6 routing header. */
    v6.nexthdr = 43;
    skb.l4 += 24;
    skb.hdr += 24;
    assert(frost_features_check(&skb, 0, 7) == 4);
    /* Ordinary VLAN-tagged IPv6 remains eligible. */
    v6.nexthdr = IPPROTO_TCP;
    skb.l3 = 18; skb.l4 = 58; skb.hdr = 78;
    assert(frost_features_check(&skb, 0, 7) == 7);
    /* IPv4 options can include a source route whose first hop differs from the peer. */
    skb.protocol = ETH_P_IP; skb.l3 = 14; skb.l4 = 42; skb.hdr = 62;
    skb.gso_type = SKB_GSO_TCPV4;
    v4.ihl = 7;
    assert(frost_features_check(&skb, 0, 7) == 4);
    v4.ihl = 5;
    assert(frost_features_check(&skb, 0, 7) == 4);
    skb.l4 = 34; skb.hdr = 54; v4.ihl = 7;
    assert(frost_features_check(&skb, 0, 7) == 4);
    v4.ihl = 5;
    assert(frost_features_check(&skb, 0, 7) == 7);
    /* Split fixed header, then split TCP options. */
    skb.headlen = skb.l4 + 12;
    assert(frost_features_check(&skb, 0, 7) == 4);
    skb.headlen = skb.l4 + 20;
    skb.hdr = skb.l4 + 24;
    assert(frost_features_check(&skb, 0, 7) == 4);
    skb.headlen = skb.hdr;
    assert(frost_features_check(&skb, 0, 7) == 7);
    /* Invalid TCP doff and too little room for the IPv4 header. */
    skb.hdr = skb.l4 + 16;
    assert(frost_features_check(&skb, 0, 7) == 4);
    skb.l4 = skb.l3 + 16;
    skb.hdr = skb.l4 + 20;
    assert(frost_features_check(&skb, 0, 7) == 4);
    /* Malformed IPv4/IPv6 headers or mismatched GSO metadata fall back. */
    skb.l4 = skb.l3 + 20; skb.hdr = skb.l4 + 20; skb.headlen = skb.hdr;
    assert(frost_features_check(&skb, 0, 7) == 7);
    skb.gso_type = SKB_GSO_TCPV6;
    assert(frost_features_check(&skb, 0, 7) == 4);
    skb.gso_type = SKB_GSO_TCPV4;
    v4.version = 6;
    assert(frost_features_check(&skb, 0, 7) == 4);
    v4.version = 4; v4.protocol = 17;
    assert(frost_features_check(&skb, 0, 7) == 4);
    v4.protocol = IPPROTO_TCP; skb.protocol = 0x88cc;
    assert(frost_features_check(&skb, 0, 7) == 4);
    skb.protocol = ETH_P_IPV6; skb.l4 = skb.l3 + 40; skb.hdr = skb.l4 + 20;
    skb.headlen = skb.hdr; skb.gso_type = SKB_GSO_TCPV6;
    assert(frost_features_check(&skb, 0, 7) == 7);
    skb.gso_type = SKB_GSO_TCPV4;
    assert(frost_features_check(&skb, 0, 7) == 4);
    skb.gso_type = SKB_GSO_TCPV6; v6.version = 4;
    assert(frost_features_check(&skb, 0, 7) == 4);
    v6.version = 6; v6.nexthdr = 43;
    assert(frost_features_check(&skb, 0, 7) == 4);
    return 0;
}
""",
    )


@pytest.mark.parametrize("fragments", [17, 45])
def test_tso_xmit_ensures_writable_tcp_header(tmp_path: Path, fragments: int) -> None:
    """A cloned TCP header can move on pull. Only the private copy may change."""
    _run_driver_function(
        tmp_path,
        _tx_definitions()
        + f"#define MAX_SKB_FRAGS {fragments}\n"
        + r"""
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
typedef uint32_t u32;
typedef uint64_t dma_addr_t;
typedef unsigned int skb_frag_t;
typedef int netdev_tx_t;
#define NETDEV_TX_OK 0
#define NETDEV_TX_BUSY 1
#define CHECKSUM_PARTIAL 3
#define GSO_LEGACY_MAX_SIZE 65536
#define ETH_HLEN 14
#define VLAN_HLEN 4
#define ETH_P_IPV6 0x86dd
#define htons(x) (x)
#define BIT(n) (1u << (n))
#define GENMASK(h, l) ((~0u >> (31 - (h))) & (~0u << (l)))
#define FIELD_PREP(m, v) (((u32)(v) << __builtin_ctz(m)) & (m))
#define FIELD_MAX(m) ((m) >> __builtin_ctz(m))
#define DIV_ROUND_UP(n, d) (((n) + (d) - 1) / (d))
#define min_t(t, x, y) ((t)(x) < (t)(y) ? (t)(x) : (t)(y))
#define unlikely(x) (x)
struct tcphdr { uint8_t prefix[16]; uint16_t check, tail; };
struct sk_buff {
    struct tcphdr *data;
    unsigned int len, headlen, l4, protocol, ip_summed, csum_offset, gso_size, nr_frags;
    skb_frag_t frags[1];
    bool fail, freed;
};
struct frost_desc { u32 param0, param1; };
struct frost_buf { struct sk_buff *skb; dma_addr_t dma; u32 len; bool page_mapping; };
struct frost_priv {
    u32 tx_head, tx_clean, tx_mask, tx_desc_max, tx_dropped;
    bool csum_abi;
    struct frost_desc tx_ring[3];
    struct frost_buf tx_bufs[3];
};
struct netdev_queue { unsigned int bytes; };
struct net_device { struct frost_priv priv; struct netdev_queue txq; };
static struct tcphdr shared, private_copy;
static unsigned int writable, calls, doorbell;

static int skb_ensure_writable(struct sk_buff *skb, unsigned int len)
{
    assert(len == skb->l4 + sizeof(struct tcphdr) && skb->data == &shared);
    calls++;
    if (skb->fail)
        return -ENOMEM;
    if (len > skb->headlen) {
        skb->frags[0] -= len - skb->headlen;
        skb->headlen = len;
    }
    writable = len;
    private_copy = shared;
    skb->data = &private_copy;
    return 0;
}
static struct tcphdr *tcp_hdr(struct sk_buff *skb)
{
    assert(writable == skb->l4 + sizeof(struct tcphdr) && skb->data == &private_copy);
    return skb->data;
}
static unsigned int tcp_hdrlen(struct sk_buff *skb)
{
    return (tcp_hdr(skb)->prefix[12] >> 4) * 4;
}
static uint16_t pseudo_sum(bool ipv6) { return ipv6 ? 0xaabb : 0x1234; }
#define csum_ipv6_magic(...) pseudo_sum(true)
#define csum_tcpudp_magic(...) pseudo_sum(false)
#define netdev_priv(d) (&(d)->priv)
#define netdev_get_tx_queue(d, q) (&(d)->txq)
#define skb_is_gso(s) ((s)->gso_size != 0)
#define skb_shinfo(s) (s)
#define skb_transport_offset(s) ((s)->l4)
#define skb_network_offset(s) ETH_HLEN
#define vlan_get_protocol(s) ((s)->protocol)
#define skb_headlen(s) ((s)->headlen)
#define skb_frag_size(f) (*(f))
#define skb_checksum_start_offset(s) 0
#define skb_checksum_help(s) 1
#define dev_kfree_skb_any(s) ((s)->freed = true)
#define u64_stats_update_begin(p) ((void)0)
#define u64_stats_inc(p) (++*(p))
#define u64_stats_update_end(p) ((void)0)
#define netif_stop_subqueue(d, q) assert(0)
#define dma_map_single(dev, ptr, size, dir) (assert((ptr) == &private_copy), (size))
#define skb_frag_dma_map(dev, f, off, size, dir) (size)
#define dma_mapping_error(dev, addr) (!(addr))
#define dma_unmap_single(...) ((void)0)
#define dma_unmap_page(...) ((void)0)
#define frost_param_post(p, d, a, b) (*(d) = (struct frost_desc){(a), (b)})
#define frost_desc_post(p, d, a, b) ((void)(d), (void)(a), (void)(b))
#define netdev_tx_sent_queue(q, n) ((q)->bytes += (n))
#define dma_wmb() ((void)0)
#define writel(v, addr) (doorbell = (v))
#define netif_subqueue_maybe_stop(d, q, free, stop, wake) \
    assert((free) >= (stop) && (wake) == (MAX_SKB_FRAGS == 17 ? 56u : 63u))
""",
        ("frost_tx_free", "frost_start_xmit"),
        r"""
int main(void)
{
    const struct tcphdr original = { .prefix[12] = 5 << 4, .check = 0xbeef };
    shared = original;
    for (int i = 0; i < 3; i++) {
        struct net_device dev = { .priv = { .tx_mask = 63, .tx_desc_max = 9216 } };
        /* A linear IPv4 head, a split IPv6 fixed header, then a failed copy. */
        struct sk_buff skb = { .data = &shared, .l4 = i ? 54 : 34, .len = 3000,
                               .protocol = i ? ETH_P_IPV6 : 0x0800, .gso_size = 1440,
                               .headlen = i ? 66 : 54, .nr_frags = 1, .fail = i == 2 };
        skb.frags[0] = skb.len - skb.headlen;
        writable = calls = doorbell = 0;
        assert(frost_start_xmit(&skb, &dev) == NETDEV_TX_OK);
        assert(calls == 1 && !memcmp(&shared, &original, sizeof(shared)));
        if (skb.fail) {
            assert(skb.freed && dev.priv.tx_dropped == 1);
            assert(!doorbell && !dev.priv.tx_head && !dev.txq.bytes);
            continue;
        }
        assert(!skb.freed && !dev.priv.tx_dropped && doorbell == 3);
        assert(private_copy.check == (i ? 0x5544 : 0xedcb));
        assert(dev.priv.tx_bufs[1].len == skb.l4 + 20);
        assert(dev.priv.tx_bufs[2].len == skb.len - skb.l4 - 20);
        assert(dev.priv.tx_bufs[2].skb == &skb && dev.txq.bytes == skb.len);
        assert((dev.priv.tx_ring[0].param0 >> 16) == skb.len - skb.l4 - 20);
        assert(!!(dev.priv.tx_ring[0].param1 & NET10G_PARAM_IP6) == !!i);
    }
    return 0;
}
""",
    )


def test_legacy_hardware_does_not_advertise_descriptor_chaining() -> None:
    """The long-segment capability identifies hardware that accepts FIRST..LAST chains."""
    source = DRIVER_SOURCE.read_text()
    assert (
        "priv->sg_abi = !!(readl(base + NET10G_ABI_CTRL) & NET10G_ABI_TX_LONG_SEGMENTS);"
        in source
    )
    assert "priv->segment_abi = priv->sg_abi && priv->csum_abi &&" in source
    assert re.search(
        r"if \(priv->sg_abi\) \{\s*ndev->hw_features \|= NETIF_F_SG;\s*ndev->features \|= NETIF_F_SG;\s*\}",
        source,
    )


@pytest.mark.parametrize("port", [0x40022000, 0x40030000], ids=["1g", "10g"])
@pytest.mark.parametrize("wide", [False, True], ids=["legacy", "extended"])
@pytest.mark.parametrize("bounce", [False, True], ids=["no-link-irq", "link-bounce"])
def test_ready_recovery(tmp_path: Path, port: int, wide: bool, bounce: bool) -> None:
    """Replay READY loss with posted descriptors, delayed RX replay and a racing close.

    Start with the first NAPI poll requested by open. Only real LINK changes
    request another poll. Time advances by dispatching pending work, so a
    missing retry leaves the direction disabled even after READY returns.
    Ring recovery stays silent while carrier is down.
    """
    source = DRIVER_SOURCE.read_text()
    registers = "\n".join(
        re.findall(r"^#define (?:NET10G_\w+|FROST_\w+_MS)\s+.+$", source, re.M)
    )
    # Bind the actual probe callback and check that open requests the first poll.
    up = _group(r"(?s)(static int frost_up\(.*?\n\})", source)
    assert up.index("priv->link_refresh = true;") < up.index("frost_schedule(priv);")
    callbacks = re.findall(r"INIT_DELAYED_WORK\(&priv->(enable_work), (\w+)\);", source)
    init = "\n".join(f"priv->{field}.work.fn = {fn};" for field, fn in callbacks)
    _run_driver_function(
        tmp_path,
        f"#define PORT {port:#x}\n#define WIDE {int(wide)}\n#define BOUNCE {int(bounce)}\n"
        + registers
        + r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
typedef uint32_t u32;
typedef uint64_t dma_addr_t;
typedef u32 __le32;
#define BIT(n) (1u << (n))
#define GENMASK(h, l) ((~0u >> (31 - (h))) & (~0u << (l)))
#define cpu_to_le32(x) (x)
#define le32_to_cpu(x) (x)
#define lower_32_bits(x) ((u32)(x))
#define upper_32_bits(x) ((u32)((x) >> 32))
#define READ_ONCE(x) (x)
#define unlikely(x) (x)
#define IFF_PROMISC 0x100
#define GFP_ATOMIC 0
#define container_of(p, type, member) ((type *)((char *)(p) - offsetof(type, member)))
#define to_delayed_work(p) container_of(p, struct delayed_work, work)
#define netdev_priv(dev) ((dev)->priv)
#define netif_carrier_ok(dev) ((dev)->carrier)
#define net_ratelimit() true
#define netdev_info(dev, fmt, rx, tx, count) do { \
    reported = (!!*(rx) * NET10G_CTRL_RX_EN) | (!!*(tx) * NET10G_CTRL_TX_EN); \
    assert((count) == (dev)->priv->reenables); \
    logs++; \
} while (0)
#define msecs_to_jiffies(ms) (ms)
#define mod_timer(...) assert(0)
#define napi_complete_done(napi, work) true
#define frost_tx_reap(p, budget) ((void)0)
#define frost_rx_reap(p, budget) 0
#define frost_rx_fill(p, gfp) ((void)0)
#define netif_tx_disable(dev) ((void)0)
#define napi_disable(napi) ((void)0)
#define timer_delete_sync(timer) ((void)0)
#define synchronize_irq(irq) ((void)0)
struct work_struct { void (*fn)(struct work_struct *); };
struct delayed_work { struct work_struct work; bool pending; };
struct napi_struct { int unused; };
struct net_device { struct frost_priv *priv; unsigned int flags; bool carrier; };
struct frost_desc { u32 word0, word1, word2, word3; };
struct frost_priv {
    struct net_device *ndev;
    uintptr_t base;
    struct napi_struct napi;
    struct delayed_work enable_work;
    unsigned long reenables;
    bool ctrl_lock, running, hw_up, link_refresh, promisc, wide_abi;
    u32 irq_gen;
    u32 rx_clean, rx_tail, tx_clean, tx_head;
};
static struct frost_priv dev;
static u32 ctrl, status, link, irq, reported;
static bool replay, stopped, race, drop_tx;
static unsigned int writes, carrier_calls, logs;
#define READ_ONCE(x) (x)
static bool xchg(bool *p, bool v) { bool old = *p; *p = v; return old; }
#define spin_lock(p) assert(!xchg(p, true))
#define spin_unlock(p) assert(xchg(p, false))
#define spin_lock_bh spin_lock
#define spin_unlock_bh spin_unlock
static void netif_carrier_on(struct net_device *n) { n->carrier = true; carrier_calls++; }
static void netif_carrier_off(struct net_device *n) { n->carrier = false; carrier_calls++; }
static inline void schedule_delayed_work(struct delayed_work *w, unsigned long delay)
{
    assert(dev.ctrl_lock && dev.running && !stopped && delay && w->work.fn);
    w->pending = true;
}
static void tick(void)
{
    struct delayed_work *w = &dev.enable_work;
    unsigned int before = writes;
    if (xchg(&w->pending, false))
        w->work.fn(&w->work);
    assert(writes - before <= 1);
}
static inline void cancel_delayed_work_sync(struct delayed_work *w)
{
    assert(!dev.ctrl_lock && !dev.running);
    /* A dequeued worker enters just as stop waits for it. */
    if (race) {
        tick();
        assert(!w->pending);
    }
    w->pending = false;
}
static void frost_reset_and_free(struct frost_priv *p)
{
    assert(!p->enable_work.pending && !p->running);
    stopped = true;
}
static u32 readl(uintptr_t reg)
{
    assert(!stopped);
    switch (reg - PORT) {
    case NET10G_CTRL: assert(dev.running && dev.ctrl_lock); return ctrl;
    case NET10G_STATUS: assert(dev.running && dev.ctrl_lock); return status;
    case NET10G_IRQ_MASK: return 0;
    case NET10G_IRQ_STATUS: return irq;
    case NET10G_LINK: return link;
    default: assert(0);
    }
}
static void writel(u32 value, uintptr_t reg)
{
    assert(!stopped);
    switch (reg - PORT) {
    case NET10G_IRQ_MASK_CLR: return;
    case NET10G_IRQ_MASK_SET: assert(dev.ctrl_lock && dev.running); return;
    case NET10G_IRQ_STATUS: irq &= ~value; return;
    case NET10G_CTRL:
        assert(dev.running && dev.ctrl_lock && !(value & NET10G_CTRL_RESET));
        assert(!(value & NET10G_CTRL_RX_EN) || (status & NET10G_STATUS_RX_READY));
        assert(!(value & NET10G_CTRL_TX_EN) || (status & NET10G_STATUS_TX_READY));
        writes++;
        if (drop_tx) /* READY can fall between sampling STATUS and writing CTRL. */
            status &= ~NET10G_STATUS_TX_READY;
        if ((replay && !(ctrl & NET10G_CTRL_RX_EN)) || !(status & NET10G_STATUS_RX_READY))
            value &= ~NET10G_CTRL_RX_EN;
        if (!(status & NET10G_STATUS_TX_READY))
            value &= ~NET10G_CTRL_TX_EN;
        ctrl = value;
        return;
    default: assert(0); /* No BASE, SIZE, ABI or TAIL writes during recovery. */
    }
}
""",
        (
            "frost_desc_post",
            "frost_desc_status",
            "frost_ctrl_value",
            "frost_reenable",
            *(fn for _, fn in callbacks),
            "frost_poll",
            "frost_set_rx_mode",
            "frost_quiesce",
            "frost_down",
        ),
        r"""
static void carrier(u32 level)
{
    link = level;
    irq |= NET10G_IRQ_LINK;
    assert(frost_poll(&dev.napi, 8) == 0);
    assert(dev.ndev->carrier == !!level && !irq);
}
struct ring { struct frost_desc desc[4]; unsigned int head; u32 base, flags; };
static void transfer(struct ring *r, u32 enable)
{
    assert((ctrl & enable) && r->head != 1); /* TAIL is 1 on both rings. */
    struct frost_desc *d = &r->desc[r->head];
    assert(!frost_desc_status(&dev, d)); /* No second use of a completed slot. */
    assert(d->word0 == r->base + 64 * r->head);
    assert((WIDE ? d->word2 : d->word1) == (64 | r->flags));
    if (WIDE)
        d->word3 = NET10G_DESC_DD;
    else
        d->word2 = NET10G_DESC_DD;
    assert(frost_desc_status(&dev, d) == NET10G_DESC_DD);
    r->head = (r->head + 1) % 4;
}
int main(void)
{
    const u32 rx = NET10G_CTRL_RX_EN, tx = NET10G_CTRL_TX_EN, both = rx | tx;
    const u32 ready = NET10G_STATUS_RX_READY | NET10G_STATUS_TX_READY;
    const u32 up = NET10G_LINK_CARRIER | BIT(0) | BIT(4) | BIT(5);
    struct net_device ndev = { .priv = &dev };
    struct frost_priv *priv = &dev;
    struct ring rings[2] = {
        {.head = 2, .base = 0x80000000},
        {.head = 2, .base = 0x80001000, .flags = NET10G_DESC_TX_FIRST | NET10G_DESC_TX_LAST}
    };
    dev = (struct frost_priv){.ndev = &ndev, .base = PORT, .wide_abi = WIDE,
        .hw_up = true, .running = true, .link_refresh = true, .rx_clean = 2,
        .tx_clean = 2, .rx_tail = 1, .tx_head = 1};
"""
        + init
        + r"""
    ctrl = both;
    status = ready;
    link = up;
    assert(frost_poll(&dev.napi, 8) == 0 && ndev.carrier);
    for (int i = 0; i < 2; i++) {
        struct ring *r = &rings[i];
        for (int j = 2; j != 1; j = (j + 1) % 4)
            frost_desc_post(priv, &r->desc[j], r->base + 64 * j, 64 | r->flags);
        transfer(&rings[i], BIT(i));
    }
    /* RX clock loss with no carrier change. Even READY can precede replay. */
    status &= ~NET10G_STATUS_RX_READY;
    ctrl &= ~rx;
    tick();
    assert(!writes && !dev.reenables);
    status = ready;
    replay = true;
    if (BOUNCE) {
        carrier(0);
        carrier(up);
    }
    for (int i = 0; i < 5; i++)
        tick();
    assert(ctrl == tx && !dev.reenables && !logs);
    replay = false;
    tick();
    assert(ctrl == both && dev.reenables == 1 && logs == 1);
    assert(reported == rx);
    assert(carrier_calls == (BOUNCE ? 3 : 1));
    transfer(&rings[0], rx);

    /* TX loses READY again during the attempt. Preserve RX and PROMISC. */
    ctrl &= ~tx;
    ndev.flags = IFF_PROMISC;
    frost_set_rx_mode(&ndev);
    assert(ctrl == (rx | NET10G_CTRL_PROMISC));
    drop_tx = true;
    tick();
    assert(ctrl == (rx | NET10G_CTRL_PROMISC) && dev.reenables == 1 && status != ready);
    drop_tx = false;
    status = ready;
    tick();
    assert(ctrl == (both | NET10G_CTRL_PROMISC) && dev.reenables == 2 && reported == tx);
    transfer(&rings[1], tx);

    /* Both clocks return together at 1G. At 10G TX can be READY first. */
    ctrl = NET10G_CTRL_PROMISC;
    status = 0;
    tick();
    assert(ctrl == NET10G_CTRL_PROMISC && dev.reenables == 2);
    status = PORT == 0x40022000 ? ready : NET10G_STATUS_TX_READY;
    replay = true;
    tick();
    assert(ctrl == (tx | NET10G_CTRL_PROMISC) && dev.reenables == 3 && reported == tx);
    status = ready;
    if (BOUNCE) {
        carrier(0);
        carrier(up);
    }
    assert(dev.reenables == 3);
    replay = false;
    tick();
    assert(ctrl == (both | NET10G_CTRL_PROMISC) && dev.reenables == 4 && logs == 4);
    assert(reported == rx);
    for (int i = 0; i < 2; i++) {
        transfer(&rings[i], BIT(i));
        assert(rings[i].head == 1);
    }
    assert(dev.rx_clean == 2 && dev.tx_clean == 2 && dev.rx_tail == 1 && dev.tx_head == 1);
    unsigned int previous = writes;
    tick();
    assert(writes == previous && carrier_calls == (BOUNCE ? 5 : 1));

    /* RX replay finishes while carrier stays down. */
    ctrl &= ~rx;
    replay = true;
    carrier(0);
    assert(ctrl == (tx | NET10G_CTRL_PROMISC) && dev.reenables == 4 && logs == 4);
    replay = false;
    tick();
    assert(!ndev.carrier && ctrl == (both | NET10G_CTRL_PROMISC));
    assert(dev.reenables == 5 && logs == 4);

    /* Stop with a retry pending or just leaving the queue. */
    ctrl &= ~rx;
    replay = true;
    tick();
    assert(dev.enable_work.pending && dev.reenables == 5);
    race = BOUNCE;
    replay = false;
    previous = writes;
    assert(!frost_down(&ndev) && stopped && !dev.hw_up);
    tick();
    assert(writes == previous && !dev.enable_work.pending);
    return 0;
}
""",
    )


def test_reconfigure_stops_tx_after_the_last_napi_completion(tmp_path: Path) -> None:
    """A completion racing with NAPI shutdown cannot leave the queue awake for ring teardown."""
    _run_driver_function(
        tmp_path,
        r"""
#include <assert.h>
#include <stdbool.h>
#define NET10G_IRQ_ALL 31
#define NET10G_IRQ_MASK_CLR 0
#define NET10G_IRQ_MASK 0
static bool napi_disabled, stopped, irq_synced;
struct frost_priv {
    int napi, refill_timer, irq, enable_work, ctrl_lock;
    char *base;
    void *ndev;
    bool running;
};
#define spin_lock_bh(lock) ((void)0)
#define spin_unlock_bh(lock) ((void)0)
static void cancel_delayed_work_sync(int *work) {}
static void napi_disable(int *napi)
{
    /* A poll that was already running completes and wakes the stopped queue. */
    stopped = false;
    napi_disabled = true;
}
static void timer_delete_sync(int *timer) { assert(napi_disabled); }
static void writel(int value, char *reg) {}
static int readl(char *reg) { return 0; }
static void synchronize_irq(int irq) { irq_synced = true; }
static void netif_tx_disable(void *ndev)
{
    assert(napi_disabled && irq_synced);
    stopped = true;
}
""",
        "frost_quiesce",
        r"""
int main(void)
{
    char reg;
    struct frost_priv priv = { .base = &reg };
    stopped = true;
    frost_quiesce(&priv);
    assert(stopped);
    return 0;
}
""",
    )


def test_poll_does_not_unmask_after_teardown_or_reconfigure(tmp_path: Path) -> None:
    """A poll paused after napi_complete_done() must not unmask a stopped or reopened NIC."""
    source = DRIVER_SOURCE.read_text()
    registers = "\n".join(
        re.findall(r"^#define (?:NET10G_\w+|FROST_\w+_MS)\s+.+$", source, re.M)
    )
    _run_driver_function(
        tmp_path,
        registers
        + r"""
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
typedef uint32_t u32;
#define BIT(n) (1u << (n))
#define GENMASK(h, l) ((~0u >> (31 - (h))) & (~0u << (l)))
#define READ_ONCE(x) (x)
#define unlikely(x) (x)
#define GFP_ATOMIC 0
#define container_of(p, type, member) ((type *)((char *)(p) - offsetof(type, member)))
#define msecs_to_jiffies(ms) (ms)
#define mod_timer(...) assert(0)
#define frost_tx_reap(p, budget) ((void)(p), (void)(budget))
#define frost_rx_reap(p, budget) ((void)(p), (void)(budget), 0)
#define frost_rx_fill(p, gfp) ((void)(p), (void)(gfp))
#define frost_reenable(p) ((void)(p))
#define netif_carrier_on(d) ((void)(d))
#define netif_carrier_off(d) ((void)(d))
#define netif_tx_disable(d) ((void)(d))
#define cancel_delayed_work_sync(w) ((void)(w))
#define napi_disable(n) ((void)(n))
#define timer_delete_sync(t) ((void)(t))
#define synchronize_irq(i) ((void)(i))
struct napi_struct { int unused; };
struct net_device { int unused; };
struct frost_priv {
    struct net_device *ndev;
    uintptr_t base;
    int irq;
    struct napi_struct napi;
    int refill_timer, enable_work;
    bool ctrl_lock, running, link_refresh;
    u32 irq_gen, rx_clean, rx_tail;
};
static u32 irq_mask, irq_status, unmask_writes;
static int race_mode;
static bool in_lock_hook;
static struct frost_priv *race_priv;
static void frost_quiesce(struct frost_priv *priv);
static bool xchg(bool *p, bool v) { bool old = *p; *p = v; return old; }
static void lock_ctrl(bool *p)
{
    /* Interleave quiesce right before unmask acquires ctrl_lock. */
    if (race_mode == 3 && !in_lock_hook && p == &race_priv->ctrl_lock && race_priv->running) {
        in_lock_hook = true;
        frost_quiesce(race_priv);
        assert(irq_mask == 0);
        in_lock_hook = false;
    }
    assert(!xchg(p, true));
}
#define spin_lock_bh(p) lock_ctrl(p)
#define spin_unlock_bh(p) assert(xchg(p, false))
static u32 readl(uintptr_t reg)
{
    switch (reg) {
    case NET10G_IRQ_MASK: return irq_mask;
    case NET10G_IRQ_STATUS: return irq_status;
    case NET10G_LINK: return NET10G_LINK_CARRIER;
    default: assert(0);
    }
}
static void writel(u32 value, uintptr_t reg)
{
    switch (reg) {
    case NET10G_IRQ_MASK_CLR: irq_mask &= ~value; return;
    case NET10G_IRQ_MASK_SET:
        assert(race_priv->ctrl_lock && race_priv->running);
        irq_mask |= value;
        unmask_writes++;
        return;
    case NET10G_IRQ_STATUS: irq_status &= ~value; return;
    default: assert(0);
    }
}
static bool napi_complete_done(struct napi_struct *napi, int work)
{
    (void)napi;
    (void)work;
    if (race_mode == 1 || race_mode == 2) {
        frost_quiesce(race_priv);
        assert(irq_mask == 0);
    }
    if (race_mode == 2) {
        spin_lock_bh(&race_priv->ctrl_lock);
        race_priv->irq_gen++;
        race_priv->running = true;
        spin_unlock_bh(&race_priv->ctrl_lock);
    }
    return true;
}
""",
        ("frost_poll", "frost_quiesce"),
        r"""
int main(void)
{
    struct net_device ndev = {0};
    struct frost_priv priv = {
        .ndev = &ndev, .base = 0, .running = true, .irq_gen = 1, .rx_tail = 1
    };
    const u32 want = NET10G_IRQ_RX | NET10G_IRQ_TX | NET10G_IRQ_LINK;
    race_priv = &priv;

    /* Normal poll unmasks RX, TX and LINK under ctrl_lock. */
    race_mode = 0;
    assert(frost_poll(&priv.napi, 64) == 0);
    assert(irq_mask == want && unmask_writes == 1 && !priv.ctrl_lock);

    /* Teardown racing after napi_complete_done() leaves IRQs masked. */
    race_mode = 1;
    assert(frost_poll(&priv.napi, 64) == 0);
    assert(irq_mask == 0 && unmask_writes == 1 && !priv.running && !priv.ctrl_lock);

    /* Teardown racing immediately before unmask takes ctrl_lock leaves IRQs masked. */
    priv.running = true;
    race_mode = 3;
    assert(frost_poll(&priv.napi, 64) == 0);
    assert(irq_mask == 0 && unmask_writes == 1 && !priv.running && !priv.ctrl_lock);

    /* Reconfigure reopening before the delayed poll resumes stays masked for the old poll. */
    priv.running = true;
    race_mode = 2;
    assert(frost_poll(&priv.napi, 64) == 0);
    assert(irq_mask == 0 && unmask_writes == 1 && priv.running && priv.irq_gen == 2);

    /* A fresh poll in the new generation unmasks normally. */
    race_mode = 0;
    assert(frost_poll(&priv.napi, 64) == 0);
    assert(irq_mask == want && unmask_writes == 2 && !priv.ctrl_lock);
    return 0;
}
""",
    )
    up = re.search(r"(?s)(static int frost_up\(.*?\n\})", source)
    assert up is not None
    assert "WRITE_ONCE(priv->irq_gen, priv->irq_gen + 1);" in up.group(1)


def test_reset_timeout_detaches_the_page_pool_from_napi() -> None:
    """Pinned DMA allocations may outlive the netdev after an unrecoverable RESET timeout."""
    source = DRIVER_SOURCE.read_text()
    body = re.search(r"static void frost_reset_and_free\(.*?\n\}\n", source, re.S)
    assert body is not None
    text = body.group(0)
    timeout = text.index("priv->broken = true;")
    detach = text.index("page_pool_disable_direct_recycling(priv->rx_pool);", timeout)
    assert timeout < detach < text.index("netif_device_detach(ndev)", timeout)
    assert detach < text.index("return;", timeout)


def test_rx_buffers_share_pages_and_sync_only_where_needed() -> None:
    """RX uses page-pool fragments, a copybreak tunable, and DMA syncs gated by dma_dev_need_sync()."""
    source = DRIVER_SOURCE.read_text()
    fill = re.search(r"static unsigned int frost_rx_fill\(.*?\n\}\n", source, re.S)
    reap = re.search(r"static int frost_rx_reap\(.*?\n\}\n", source, re.S)
    assert fill is not None and reap is not None
    # a buffer that fits in half a page comes from a fragment; the offset lands in the descriptor address
    assert "page_pool_alloc(priv->rx_pool, &off, &size," in fill.group(0)
    assert "page_pool_get_dma_addr(page) + off + FROST_RX_HEADROOM" in fill.group(0)
    # the CPU-side sync runs only when the DMA API needs it, with the fragment offset and headroom
    sync = reap.group(0).index("if (dma_dev_need_sync(priv->dev))")
    assert (
        "page_pool_dma_sync_for_cpu(priv->rx_pool, page, buf->off + FROST_RX_HEADROOM, len)"
        in reap.group(0)[sync:]
    )
    assert "dma_sync_single_for_cpu" not in source
    # copybreak copies short frames and returns the fragment at once; the tunable is bounded
    assert "len <= READ_ONCE(priv->rx_copybreak)" in reap.group(0)
    assert "ETHTOOL_RX_COPYBREAK" in source
    assert "page_pool_recycle_direct" not in source
    # the pool's device-side sync spans the whole page so the last fragment syncs both frames
    assert ".offset = 0," in source
    assert "pp.max_len = PAGE_SIZE << pp.order;" in source


def test_rx_uses_allocated_fragment_size_and_returns_each_buffer_once(
    tmp_path: Path,
) -> None:
    """Exercise RX allocation, copybreak boundaries, sync ordering and skb failures.

    The pool stub returns unequal fragments as page_pool_alloc() permits.
    Kernel reference counting and cache maintenance require kernel testing.
    """
    _run_driver_function(
        tmp_path,
        r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
typedef uint32_t u32;
typedef unsigned int gfp_t;
typedef uintptr_t dma_addr_t;
typedef unsigned int __wsum;
#define __force
#define __GFP_NOWARN 0
#define FROST_RX_HEADROOM 66
#define NET10G_RX_TAIL 0
#define NET10G_DESC_LEN 0xffff
#define NET10G_DESC_DD (1u << 16)
#define NET10G_DESC_TRUNC (1u << 17)
#define NET10G_DESC_ERR (1u << 18)
#define NET10G_DESC_ABORT (1u << 19)
#define NET10G_DESC_CSUM_VALID (1u << 20)
#define NETIF_F_RXCSUM 1
#define CHECKSUM_COMPLETE 2
#define ETH_HLEN 14
#define READ_ONCE(x) (x)
#define likely(x) (x)
#define unlikely(x) (x)
#define le32_to_cpu(x) (x)
#define page_address(p) ((p)->data)
#define u64_stats_update_begin(p) ((void)(p))
#define u64_stats_update_end(p) ((void)(p))
#define u64_stats_add(p, n) (*(p) += (n))
struct page { unsigned char data[4096]; };
struct net_device { unsigned int features; };
struct sk_buff {
    unsigned char *data;
    unsigned int len, csum, ip_summed, protocol;
    bool recycle;
};
struct frost_desc { u32 status, word2, word3; };
struct frost_buf { struct page *page; unsigned int off, len, truesize; dma_addr_t dma; };
struct frost_priv {
    struct net_device *ndev;
    void *dev, *rx_pool, *base;
    int napi, rx_syncp;
    struct frost_desc *rx_ring;
    struct frost_buf *rx_bufs;
    unsigned int rx_tail, rx_clean, rx_mask, rx_truesize, rx_buf_len, rx_copybreak;
    unsigned int rx_packets, rx_bytes, rx_errors, rx_dropped;
    bool wide_abi;
};
static struct page page;
static struct sk_buff skbs[2], *delivered[2];
static unsigned char copied[2][1518];
static unsigned int allocations, alloc_limit, skb_count, got, returned, built, copied_count;
static unsigned int syncs, wanted_len, expected_size;
static bool needs_sync, synced, fail_skb, ordered;
static struct page *page_pool_alloc(void *pool, unsigned int *off,
                                    unsigned int *size, gfp_t gfp)
{
    assert(*size == 1920);
    if (allocations == alloc_limit)
        return NULL;
    *off = allocations++ ? 1920 : 0;
    *size = *off ? 2176 : 1920;
    return &page;
}
static dma_addr_t page_pool_get_dma_addr(struct page *p) { return 0x10000; }
static void frost_desc_post(struct frost_priv *p, struct frost_desc *d,
                            dma_addr_t dma, unsigned int len)
{
    assert(dma == 0x10000 + p->rx_bufs[p->rx_tail].off + FROST_RX_HEADROOM);
    assert(len == 1518);
    d->status = 0;
}
static void dma_wmb(void) { ordered = true; }
static void writel(unsigned int value, void *addr) { assert(ordered && value == allocations); }
static u32 frost_desc_status(struct frost_priv *p, struct frost_desc *d) { return d->status; }
static void dma_rmb(void) { ordered = true; }
static bool dma_dev_need_sync(void *dev) { return needs_sync; }
static void page_pool_dma_sync_for_cpu(void *pool, struct page *p,
                                       unsigned int off, unsigned int len)
{
    assert(ordered && p == &page && len == wanted_len);
    assert(off == (syncs ? 1920 : 0) + FROST_RX_HEADROOM);
    syncs++;
    synced = true;
}
static void page_pool_put_full_page(void *pool, struct page *p, bool direct)
{
    assert(p == &page && direct);
    returned++;
}
static struct sk_buff *napi_alloc_skb(void *napi, unsigned int len)
{
    assert(ordered && (!needs_sync || synced) && len == wanted_len);
    if (fail_skb)
        return NULL;
    struct sk_buff *s = &skbs[skb_count];
    s->data = copied[skb_count++];
    copied_count++;
    return s;
}
static struct sk_buff *napi_build_skb(void *va, unsigned int size)
{
    assert(ordered && (!needs_sync || synced));
    assert(size == expected_size);
    if (fail_skb)
        return NULL;
    struct sk_buff *s = &skbs[skb_count++];
    s->data = va;
    built++;
    return s;
}
static void skb_mark_for_recycle(struct sk_buff *s) { s->recycle = true; }
static void skb_reserve(struct sk_buff *s, unsigned int len) { s->data += len; }
static void skb_put(struct sk_buff *s, unsigned int len) { s->len = len; }
static void skb_put_data(struct sk_buff *s, const void *data, unsigned int len)
{
    assert(!needs_sync || synced);
    memcpy(s->data, data, len);
    s->len = len;
}
static unsigned int eth_type_trans(struct sk_buff *s, struct net_device *dev) { return 1; }
static void napi_gro_receive(void *napi, struct sk_buff *s) { delivered[got++] = s; }
""",
        ("frost_rx_fill", "frost_rx_reap"),
        r"""
int main(void)
{
    unsigned int lengths[] = {60, 255, 256, 257, 1023, 1024, 1025, 1518};
    unsigned int thresholds[] = {0, 256, 1024};
    for (unsigned int t = 0; t < 3; t++)
    for (unsigned int l = 0; l < 8; l++)
    for (unsigned int mode = 0; mode < 16; mode++) {
        struct net_device ndev = {.features = (mode & 8) ? 0 : NETIF_F_RXCSUM};
        struct frost_desc ring[4] = {0};
        struct frost_buf bufs[4] = {0};
        struct frost_priv p = {.ndev = &ndev, .rx_ring = ring, .rx_bufs = bufs,
            .rx_mask = 3, .rx_truesize = 1920, .rx_buf_len = 1518,
            .rx_copybreak = thresholds[t], .wide_abi = !!(mode & 4)};
        memset(skbs, 0, sizeof(skbs));
        allocations = skb_count = got = returned = built = copied_count = syncs = 0;
        needs_sync = mode & 1;
        fail_skb = mode & 2;
        wanted_len = lengths[l];
        /* A partial refill publishes only the one allocated descriptor. */
        alloc_limit = 1;
        ordered = false;
        assert(frost_rx_fill(&p, 0) == 1 && p.rx_tail == 1);
        alloc_limit = 2;
        assert(frost_rx_fill(&p, 0) == 1 && p.rx_tail == 2);
        assert(frost_rx_fill(&p, 0) == 0 && p.rx_tail == 2);
        for (unsigned int i = 0; i < 2; i++) {
            unsigned int off = i ? 1920 : 0;
            memset(page.data + off + FROST_RX_HEADROOM, 0x31 + i, wanted_len);
            ring[i].status = NET10G_DESC_DD | NET10G_DESC_CSUM_VALID | wanted_len;
            ring[i].word2 = 0x12340000;
            ring[i].word3 = 0x1234;
            synced = ordered = false;
            expected_size = i ? 2176 : 1920;
            assert(frost_rx_reap(&p, 1) == 1);
            assert(bufs[i].page == NULL && p.rx_clean == i + 1);
        }
        bool copy = wanted_len <= thresholds[t];
        assert(syncs == (needs_sync ? 2 : 0));
        assert(returned == ((copy || fail_skb) ? 2 : 0));
        assert(got == (fail_skb ? 0 : 2));
        assert(p.rx_errors == 0 && p.rx_dropped == (fail_skb ? 2 : 0));
        assert(p.rx_packets == 2 && p.rx_bytes == 2 * wanted_len);
        assert(built == ((!copy && !fail_skb) ? 2 : 0));
        assert(copied_count == ((copy && !fail_skb) ? 2 : 0));
        for (unsigned int i = 0; i < got; i++) {
            struct sk_buff *s = delivered[i];
            assert(s->len == wanted_len && s->recycle == !copy);
            assert(s->ip_summed == (ndev.features ? CHECKSUM_COMPLETE : 0));
            assert(s->csum == (ndev.features ? 0x1234 : 0));
            for (unsigned int j = 0; j < wanted_len; j++)
                assert(s->data[j] == 0x31 + i);
        }
        assert(frost_rx_reap(&p, 1) == 0);
    }
    return 0;
}
""",
    )


def test_rx_copybreak_tunable_bounds(tmp_path: Path) -> None:
    """Accept both bounds and leave the threshold intact on rejected updates."""
    _run_driver_function(
        tmp_path,
        r"""
#include <assert.h>
#include <errno.h>
#include <stdint.h>
typedef uint32_t u32;
#define ETHTOOL_RX_COPYBREAK 1
#define FROST_RX_COPYBREAK_MAX 1024
#define WRITE_ONCE(x, v) ((x) = (v))
struct frost_priv { unsigned int rx_copybreak; };
struct net_device { struct frost_priv priv; };
struct ethtool_tunable { unsigned int id; };
#define netdev_priv(dev) (&(dev)->priv)
""",
        ("frost_get_tunable", "frost_set_tunable"),
        r"""
int main(void)
{
    struct net_device dev = {{256}};
    struct ethtool_tunable tuna = {ETHTOOL_RX_COPYBREAK};
    u32 values[] = {0, 256, 1024, 1025, UINT32_MAX};
    u32 saved = 256, got = 0;
    for (unsigned int i = 0; i < 5; i++) {
        int ret = frost_set_tunable(&dev, &tuna, &values[i]);
        if (values[i] <= 1024) {
            assert(ret == 0);
            saved = values[i];
        } else {
            assert(ret == -EINVAL);
        }
        assert(frost_get_tunable(&dev, &tuna, &got) == 0 && got == saved);
    }
    tuna.id++;
    assert(frost_set_tunable(&dev, &tuna, &saved) == -EOPNOTSUPP);
    assert(frost_get_tunable(&dev, &tuna, &got) == -EOPNOTSUPP);
    assert(dev.priv.rx_copybreak == saved);
    return 0;
}
""",
    )


def test_counter_reads_cross_the_pause_gap_and_support_old_hardware(
    tmp_path: Path,
) -> None:
    """Execute both read widths, absent extension registers and a carry between split reads."""
    definitions = "\n".join(
        f"#define {name} {_define(name)}"
        for name in (
            "NET10G_COUNTERS",
            "NET10G_COUNTERS_EXT",
            "FROST_NUM_BASE_COUNTERS",
        )
    )
    _run_driver_function(
        tmp_path,
        definitions
        + r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#define __iomem
#define u64 uint64_t
#define u32 uint32_t
struct frost_priv { void *base; bool wide_abi; };
static uint64_t regs[64];
static bool carry;
static unsigned int reads;
static u64 readq(const void *p)
{
    u64 value;
    memcpy(&value, p, sizeof(value));
    return value;
}
static u32 readl(const void *p)
{
    u32 value;
    if (carry) {
        static const u32 sequence[] = {0, 3, 1, 1, 3, 1};
        assert(reads < 6);
        return sequence[reads++];
    }
    memcpy(&value, p, sizeof(value));
    return value;
}
""",
        "frost_read_counter",
        r"""
int main(void)
{
    struct frost_priv priv = {.base = regs};
    for (unsigned int index = 0; index < 36; ++index) {
        unsigned int offset = index < 21 ? 0x80 + 8 * index : 0x140 + 8 * (index - 21);
        regs[offset / 8] = 0x1234567800000000ULL + index;
    }
    regs[0x130 / 8] = 0xabcdef;
    regs[0x138 / 8] = 0xfedcba;
    for (unsigned int wide = 0; wide < 2; ++wide) {
        priv.wide_abi = wide;
        for (unsigned int index = 0; index < 36; ++index)
            assert(frost_read_counter(&priv, index) == 0x1234567800000000ULL + index);
    }
    memset((char *)regs + 0x140, 0, 15 * 8);
    for (unsigned int wide = 0; wide < 2; ++wide) {
        priv.wide_abi = wide;
        for (unsigned int index = 21; index < 36; ++index)
            assert(frost_read_counter(&priv, index) == 0);
    }
    carry = true;
    priv.wide_abi = false;
    assert(frost_read_counter(&priv, 21) == 0x100000003ULL);
    assert(reads == 6);
    return 0;
}
""",
    )
