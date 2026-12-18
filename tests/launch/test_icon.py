# SPDX-License-Identifier: GPL-3.0-or-later

import hashlib
import json
import plistlib
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

from launchviatunnel.config import load_config
from launchviatunnel.launch.stubs import desired_stubs, plan_stubs
from launchviatunnel.paths import resolve_paths
from launchviatunnel.run import run_program, system_program

_LVT = Path(sys.executable).with_name("lvt").absolute()
_INFO = Path("Contents/Info.plist")
_ICNS = Path("Contents/Resources/Launcher.icns")
_SOURCE_KEY = "LaunchViaTunnelIconSource"


@pytest.fixture
def launcher(standins):
    paths = resolve_paths()
    source = standins.app()
    launched = paths.launcher_app("Editor via Exit")
    paths.config_dir.mkdir(parents=True)

    def configure(
        *, mode="badged", badge=None, source_bundle=source, launcher_mode=None
    ):
        config = (
            '[exit.home]\nhosts = ["fixture"]\n'
            f"[app.editor]\nbundle = [{json.dumps(str(source_bundle), ensure_ascii=False)}]\n"
            'launcher_app = "Editor via Exit"\n'
        )
        if mode is not None:
            config += f'icon = "{mode}"\n'
        if badge is not None:
            config += f'badge = "{badge}"\n'
        if launcher_mode is not None:
            config += f'launcher_mode = "{launcher_mode}"\n'
        paths.config.write_text(config)

    return paths, source, launched, configure


def _apply(*args, code=0):
    result = subprocess.run(
        [_LVT, "apply", *args],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == code, result.stderr
    return result.stderr


def _icon_calls(standins):
    return [
        call
        for call in standins.state.read().get("calls", [])
        if call["program"] in ("osascript", "iconutil")
    ]


def _read_info(bundle):
    return plistlib.loads((bundle / _INFO).read_bytes())


def _assert_badged(bundle, source, badge):
    info = _read_info(bundle)
    assert info["CFBundleIdentifier"] == "launchviatunnel-test.launcher.editor"
    assert info["CFBundleIconFile"] == _ICNS.name
    assert info[_SOURCE_KEY] == {
        "path": str(source.resolve()),
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "badge": badge,
    }
    assert (bundle / _ICNS).is_file()


def _assert_plain(bundle):
    info = _read_info(bundle)
    assert "CFBundleIconFile" not in info
    assert _SOURCE_KEY not in info
    assert not (bundle / _ICNS.parent).exists()


def test_badged_apply_compares_badge_source_path_and_bytes(standins, launcher):
    paths, source, bundle, configure = launcher
    source_icon = source / "Contents/Resources/Example.icns"
    source_info = _read_info(source)
    source_info["CFBundleIconFile"] = "Example"
    (source / _INFO).write_bytes(plistlib.dumps(source_info))
    configure()

    def compare():
        (stub,) = desired_stubs(paths, load_config(paths.config), lvt=_LVT.resolve())
        return stub.compare()

    assert compare() == "missing"
    assert f"create {bundle}" in _apply("--dry-run")
    assert not bundle.exists() and _icon_calls(standins) == []
    _apply()
    first, second = _icon_calls(standins)
    assert first["program"] == "osascript"
    args = first["args"]
    assert args[:2] == ["-l", "JavaScript"]
    assert Path(args[2]).name == "launcher-icon.js"
    assert Path(args[2]).is_file()
    assert args[3] == str(source_icon.resolve())
    assert args[5] == "LVT"
    assert second["program"] == "iconutil"
    assert second["args"][:4] == ["-c", "icns", args[4], "-o"]
    _assert_badged(bundle, source_icon, "LVT")
    assert (bundle / _ICNS).read_bytes() == source_icon.read_bytes()
    assert compare() == "equal"

    mtime = (bundle / _ICNS).stat().st_mtime_ns
    assert f"unchanged {bundle}" in _apply()
    assert (bundle / _ICNS).stat().st_mtime_ns == mtime
    assert len(_icon_calls(standins)) == 2

    source_icon.write_bytes(b"new source image")
    assert compare() == "different"
    assert f"replace {bundle}" in _apply("--dry-run")
    assert len(_icon_calls(standins)) == 2
    _apply()
    _assert_badged(bundle, source_icon, "LVT")
    assert len(_icon_calls(standins)) == 4

    renamed_icon = source_icon.rename(source_icon.with_name("New.icns"))
    source_info["CFBundleIconFile"] = renamed_icon.name
    (source / _INFO).write_bytes(plistlib.dumps(source_info))
    assert compare() == "different"
    _apply()
    _assert_badged(bundle, renamed_icon, "LVT")
    assert len(_icon_calls(standins)) == 6

    configure(badge="NEW")
    _apply()
    _assert_badged(bundle, renamed_icon, "NEW")
    assert _icon_calls(standins)[-2]["args"][-1] == "NEW"
    assert f"unchanged {bundle}" in _apply()
    assert len(_icon_calls(standins)) == 8


def test_switching_launcher_modes_preserves_badged_icon(standins, launcher):
    _, source, bundle, configure = launcher
    configure(badge="NEW")
    _apply()
    icon = bundle / _ICNS
    contents = icon.read_bytes()
    source_icon = source / "Contents/Resources/Example.icns"
    for mode in ("gateway", "native"):
        configure(badge="NEW", launcher_mode=mode)
        assert f"replace {bundle}" in _apply()
        _assert_badged(bundle, source_icon, "NEW")
        assert ("LSUIElement" in _read_info(bundle)) is (mode == "native")
        assert icon.read_bytes() == contents
        assert f"unchanged {bundle}" in _apply()
        assert len(_icon_calls(standins)) == 2


def test_plain_default_and_switching_icon_off_and_back_on(standins, launcher):
    _, source, bundle, configure = launcher
    outside_home = source.parent.parent.parent / "Outside.app"
    configure(mode=None, badge="NEW", source_bundle=outside_home)
    _apply()
    _assert_plain(bundle)
    assert _icon_calls(standins) == []

    configure()
    _apply()
    source_icon = source / "Contents/Resources/Example.icns"
    _assert_badged(bundle, source_icon, "LVT")

    configure(mode="plain", badge="NEW", source_bundle=outside_home)
    assert f"replace {bundle}" in _apply()
    _assert_plain(bundle)
    assert len(_icon_calls(standins)) == 2

    configure()
    _apply()
    _assert_badged(bundle, source_icon, "LVT")
    assert len(_icon_calls(standins)) == 4


@pytest.mark.parametrize("tool", ["osascript", "iconutil"])
def test_failed_redraw_keeps_existing_icon_and_can_retry(standins, launcher, tool):
    _, source, bundle, configure = launcher
    configure()
    _apply()
    installed = {
        path: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in (bundle / _INFO, bundle / _ICNS, bundle / "Contents/MacOS/launcher")
    }

    configure(badge="NEW")
    standins.state.update("replies", **{tool: {"code": 1, "stderr": "drawing failed"}})
    warning = _apply()
    assert "Warning:" in warning and tool in warning and "drawing failed" in warning
    assert {
        path: (path.read_bytes(), path.stat().st_mtime_ns) for path in installed
    } == installed
    assert not list(bundle.parent.glob(".lvt-*"))

    standins.state.update("replies", **{tool: {"code": 0}})
    _apply()
    _assert_badged(bundle, source / "Contents/Resources/Example.icns", "NEW")


def test_first_render_failure_installs_plain_launcher(standins, launcher):
    _, _, bundle, configure = launcher
    configure()
    standins.state.update("replies", osascript={"code": 1})
    assert "Warning:" in _apply()
    _assert_plain(bundle)
    assert [call["program"] for call in _icon_calls(standins)] == ["osascript"]


@pytest.mark.parametrize("preserve", [False, True])
def test_missing_icon_source_reports_stable_fallback_and_retries(launcher, preserve):
    _, source, bundle, configure = launcher
    configure()
    if preserve:
        _apply()
    plist = source / _INFO
    original = plist.read_bytes()
    info = _read_info(source)
    del info["CFBundleIconFile"]
    plist.write_bytes(plistlib.dumps(info))
    configure(badge="NEW")
    if not preserve:
        assert f"create {bundle}" in _apply()

    mtime = (bundle / _INFO).stat().st_mtime_ns
    assert f"unchanged {bundle}" in _apply("--dry-run")
    result = _apply()
    assert f"unchanged {bundle}" in result
    assert "Warning:" in result and "CFBundleIconFile" in result
    assert (bundle / _INFO).stat().st_mtime_ns == mtime

    script = bundle / "Contents/MacOS/launcher"
    script.chmod(0o600)
    assert f"replace {bundle}" in _apply()
    icon = source / "Contents/Resources/Example.icns"
    if preserve:
        _assert_badged(bundle, icon, "LVT")
    else:
        _assert_plain(bundle)

    plist.write_bytes(original)
    assert f"replace {bundle}" in _apply()
    _assert_badged(bundle, icon, "NEW")


def test_icon_file_name_cannot_escape_the_source_resources(standins, launcher):
    _, source, bundle, configure = launcher
    configure()
    info = _read_info(source)
    info["CFBundleIconFile"] = "../Resources/Example.icns"
    (source / _INFO).write_bytes(plistlib.dumps(info))
    assert "plain CFBundleIconFile name" in _apply()
    _assert_plain(bundle)
    assert _icon_calls(standins) == []


def test_unreadable_source_info_warns_and_leaves_plain_launcher(standins, launcher):
    _, source, bundle, configure = launcher
    configure()
    (source / _INFO).write_text("not a property list")
    assert "Could not read" in _apply()
    _assert_plain(bundle)
    assert _icon_calls(standins) == []


def test_badged_icon_symlink_cannot_escape_test_home(standins, launcher):
    _, source, bundle, configure = launcher
    configure()
    source_icon = source / "Contents/Resources/Example.icns"
    source_icon.unlink()
    source_icon.symlink_to(standins.root / "outside.icns")
    assert "must resolve inside test HOME" in _apply(code=86)
    assert not bundle.exists() and _icon_calls(standins) == []


def _png(size):
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    rows = (b"\0" + b"\x82\xe2\xc0\xff" * size) * size
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


@pytest.mark.macos
def test_real_icon_tools_render_and_pack_the_launcher(standins, launcher):
    paths, source, bundle, configure = launcher
    source_icon = source / "Contents/Resources/Example.icns"
    iconset = paths.home / "Source.iconset"
    iconset.mkdir()
    for size in (16, 32, 128, 256, 512):
        (iconset / f"icon_{size}x{size}.png").write_bytes(_png(size))
        (iconset / f"icon_{size}x{size}@2x.png").write_bytes(_png(size * 2))

    def iconutil(*args):
        result = run_program(
            [system_program("iconutil"), *args], timeout=20, capture_output=True
        )
        assert result.returncode == 0, result.stderr

    iconutil("-c", "icns", str(iconset), "-o", str(source_icon))
    configure()
    desired = desired_stubs(paths, load_config(paths.config), lvt=_LVT.resolve())
    (change,) = plan_stubs(paths, desired)
    assert change.action == "create"
    warning = change.perform()
    assert not warning, warning
    _assert_badged(bundle, source_icon, "LVT")
    installed = bundle / _ICNS
    assert installed.read_bytes().startswith(b"icns")
    assert installed.read_bytes() != source_icon.read_bytes()
    unpacked = paths.home / "Rendered.iconset"
    iconutil("-c", "iconset", str(installed), "-o", str(unpacked))
    assert (unpacked / "icon_128x128.png").is_file()
    assert any(call["program"] == "osascript" for call in _icon_calls(standins))
