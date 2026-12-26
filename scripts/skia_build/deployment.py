"""Copy the application-owned native QML module beside the Skia sidecar."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys

MODULE = Path("qml/Krok/SubtitleSkia")
LIBRARIES = {"win32": "subtitle_skia_preview.dll", "darwin": "libsubtitle_skia_preview.dylib",
             "linux": "libsubtitle_skia_preview.so"}


def _module_files(native_dir: Path, platform: str) -> tuple[Path, str, list[str]]:
    library = LIBRARIES[platform]
    data = ["qmldir", "subtitle_skia_preview.qmltypes"]
    if platform == "win32":
        data.append("icudtl.dat")
    source = native_dir / MODULE
    missing = [str(source / name) for name in [*data, library] if not (source / name).is_file()]
    if missing:
        raise FileNotFoundError("Skia 预览模块构建产物缺失：" + "、".join(missing))
    return source, library, data


def deploy_preview_module(
    native_dir: Path,
    destination: Path,
    platform: str = sys.platform,
    qt_root: Path | None = None,
) -> None:
    print(f"Skia preview deployment: platform={platform} native_dir={native_dir} destination={destination}")
    source, library, data = _module_files(native_dir, platform)
    print(f"Skia preview source module: {source}")
    print("Skia preview source files:", {name: (source / name).stat().st_size for name in [*data, library]})
    # Linux resolves the module from the sidecar's sibling qml directory.
    # The executable and plugin live at the app root; bundled Qt libraries live
    # in PyInstaller's _internal tree.
    target = destination / MODULE
    target.mkdir(parents=True, exist_ok=True)
    for name in [*data, library]:
        shutil.copy2(source / name, target / name)
        print(f"Deployed Skia QML module file: {source / name} -> {target / name} ({(target / name).stat().st_size} bytes)")
    if platform == "linux":
        contents = destination / "_internal" if (destination / "_internal").is_dir() else destination
        qt_lib = contents / "PyQt6" / "Qt6" / "lib"
        if not qt_lib.is_dir():
            raise FileNotFoundError(f"应用包内未找到 PyQt6 Qt 库目录：{qt_lib}")
        relative = Path(os.path.relpath(qt_lib, target)).as_posix()
        subprocess.run(["patchelf", "--set-rpath", f"$ORIGIN/{relative}", str(target / library)], check=True)
        print(f"Skia preview Qt library directory: {qt_lib}")
        print(f"Skia preview plugin RUNPATH target: $ORIGIN/{relative}")
        print("Skia preview qmldir:", (target / "qmldir").read_text(encoding="utf-8", errors="replace").strip())
        concurrent = "libQt6Concurrent.so.6"
        bundled = qt_lib / concurrent
        if not bundled.exists():
            sdk_candidates = sorted((qt_root / "lib").glob("libQt6Concurrent.so.6*")) if qt_root else []
            if not sdk_candidates:
                raise FileNotFoundError(f"Qt SDK 中缺少 Skia 预览插件依赖：{concurrent}")
            shutil.copy2(sdk_candidates[0], bundled)
            print(f"Bundled {concurrent} from {sdk_candidates[0]}")
        print(f"Skia preview plugin RUNPATH: $ORIGIN/{relative}")
    print(f"Skia preview deployed module directory: {target}")
    print("Skia preview deployed files:", {path.name: path.stat().st_size for path in sorted(target.iterdir()) if path.is_file()})
    print(f"Skia preview module deployed: {target}")


BUNDLED_QT_LIB = Path("Contents/Frameworks/PyQt6/Qt6/lib")


def _macho_rpaths(binary: Path) -> list[str]:
    lines = subprocess.run(["otool", "-l", str(binary)], check=True, capture_output=True,
                           text=True).stdout.splitlines()
    return [lines[i + 2].split()[1] for i, line in enumerate(lines)
            if line.strip() == "cmd LC_RPATH" and i + 2 < len(lines)]


def _macho_rpath_frameworks(binary: Path) -> list[str]:
    lines = subprocess.run(["otool", "-L", str(binary)], check=True, capture_output=True,
                           text=True).stdout.splitlines()[1:]
    names = (line.split()[0] for line in lines if line.strip())
    return [name.split("/", 2)[1] for name in names
            if name.startswith("@rpath/") and name.split("/", 2)[1].endswith(".framework")]


def _bind_macos_plugin_to_bundled_qt(plugin: Path, app: Path, qt_root: Path | None) -> None:
    """Make the in-process plugin use the app's PyQt6 Qt, never the build SDK.

    The plugin is linked with the SDK's absolute rpath. Left in place it either
    fails on users' machines or, where the SDK exists, loads a second Qt copy
    whose QML type registry the app's engine never sees.
    """
    qt_lib = app / BUNDLED_QT_LIB
    if not (qt_lib / "QtCore.framework").is_dir():
        raise FileNotFoundError(f"应用包内未找到 PyQt6 Qt 框架目录：{qt_lib}")
    for name in sorted(set(_macho_rpath_frameworks(plugin))):
        if (qt_lib / name).exists():
            continue
        # Same pinned Qt 6.11.0 as PyQt6-Qt6 (AGENTS.md §8.8); PyInstaller only
        # collects frameworks the Python bindings import.
        sdk_framework = qt_root / "lib" / name if qt_root else None
        if sdk_framework is None or not sdk_framework.is_dir():
            raise FileNotFoundError(f"Skia 预览插件依赖的 {name} 不在应用包内，也无法从 Qt SDK 补齐")
        shutil.copytree(sdk_framework, qt_lib / name, symlinks=True,
                        ignore=shutil.ignore_patterns("Headers", "*.prl", "*_debug*"))
        print(f"Bundled {name} from {sdk_framework}")
    for rpath in _macho_rpaths(plugin):
        subprocess.run(["install_name_tool", "-delete_rpath", rpath, str(plugin)], check=True)
    relative = Path(os.path.relpath(qt_lib, plugin.parent)).as_posix()
    subprocess.run(["install_name_tool", "-add_rpath", f"@loader_path/{relative}", str(plugin)], check=True)
    print("Skia preview plugin rpaths:", _macho_rpaths(plugin))
    print(subprocess.run(["otool", "-L", str(plugin)], check=True, capture_output=True, text=True).stdout)


def deploy_macos_bundle_module(native_dir: Path, app: Path, qt_root: Path | None = None,
                               *, bind_qt: bool = True) -> None:
    """Deploy into a .app so it can be signed.

    Contents/MacOS may only hold code, and code directories may not hold plain
    data files. Like PyInstaller's own Qt QML layout, the plugin lives in
    Contents/Frameworks/qml and its data files live in Contents/Resources/qml,
    linked back into the module directory with relative symlinks.
    """
    source, library, data = _module_files(native_dir, "darwin")
    contents = app / "Contents"
    code_dir = contents / "Frameworks" / MODULE
    data_dir = contents / "Resources" / MODULE
    code_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source / library, code_dir / library)
    for name in data:
        shutil.copy2(source / name, data_dir / name)
        link = code_dir / name
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(os.path.relpath(data_dir / name, code_dir))
    if bind_qt:
        _bind_macos_plugin_to_bundled_qt(code_dir / library, app, qt_root)
    print(f"Skia preview module deployed: {code_dir}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("native_dir", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--macos-bundle", action="store_true",
                        help="destination is a .app bundle; use the signable bundle layout")
    parser.add_argument("--qt-root", type=Path, help="Qt SDK used to build the native plugin")
    options = parser.parse_args()
    if options.macos_bundle:
        deploy_macos_bundle_module(options.native_dir, options.destination, options.qt_root)
    else:
        deploy_preview_module(options.native_dir, options.destination, qt_root=options.qt_root)


if __name__ == "__main__":
    main()
