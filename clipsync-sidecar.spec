# -*- mode: python ; coding: utf-8 -*-
"""The Python sidecar packaged inside the desktop application.

Two shapes come out of this file, chosen by ``CLIPSYNC_SIDECAR_ONEDIR``:

* onefile (default) -- one ``clipsync-sidecar`` executable.  A launch unpacks
  the whole runtime into a *fresh* ``_MEIxxxx`` directory under the temp root.
* onedir (``CLIPSYNC_SIDECAR_ONEDIR=1``) -- a ``clipsync-sidecar/`` directory
  holding the executable and its ``_internal`` tree.  A launch starts it where
  it lies.

The difference is the unpacking.  Measured here by timing ``--help``, which
starts the interpreter and runs no application code at all: onefile 870 ms on
every run, onedir 180 ms.  On macOS that gap is wider still, because the
platform validates the code signature of every binary written to a path that
changes each time -- 8.5s against 0.15s warm on an M-series laptop, which is why
macOS has always built the directory.

The shape is the packager's choice per platform rather than this file's:

* macOS always builds the directory form (forced by the ``sys.platform`` line
  below).  ``.github/workflows/desktop.yml`` stages it as
  ``desktop/src-tauri/sidecar/`` and bundles that tree as a *resource*, which is
  then started from ``ClipSync.app/Contents/Resources/sidecar/clipsync-sidecar``.
* Windows builds the directory form too: ``desktop.yml`` sets
  ``CLIPSYNC_SIDECAR_ONEDIR=1`` for the ``windows-latest`` leg, stages
  ``dist/clipsync-sidecar/`` into ``desktop/src-tauri/sidecar/`` and bundles it
  as a resource.  PyInstaller on Windows also writes the executable as
  ``clipsync-sidecar.exe``.
* Linux still builds the onefile executable, shipped through ``externalBin`` as
  ``desktop/src-tauri/binaries/clipsync-sidecar-<target-triple>``.  Setting
  ``CLIPSYNC_SIDECAR_ONEDIR=1`` on a Linux build selects the directory form
  instead, the same way Windows does; nothing on the release path sets it today.

The host resolves the shape at startup in ``desktop/src-tauri/src/bridge.rs``
(``pick_sidecar``): it prefers ``sidecar/clipsync-sidecar[.exe]`` beside the
executable when that file exists (the resource form), and otherwise starts the
onefile executable beside the host.  macOS has its own branch that starts the
bundle resource directly.  ``scripts/build-sidecar.ps1`` and
``scripts/build-tauri.ps1`` are the local development entry points and
may choose differently from CI; ``desktop.yml`` is the authoritative release
layout.
"""

import os
import sys

# Set by the packager for the platform that ships the tree; see the docstring.
_onedir = os.environ.get("CLIPSYNC_SIDECAR_ONEDIR", "").strip() not in ("", "0", "false")
_onedir = _onedir or sys.platform == "darwin"

root = os.path.abspath(SPECPATH)
web_static = os.path.join(root, "internal", "web", "static")
a = Analysis(
    ["src/sidecar_main.py"],
    pathex=[root],
    binaries=[],
    datas=[(web_static, os.path.join("internal", "web", "static"))],
    hiddenimports=[],
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)

if _onedir:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="clipsync-sidecar",
        debug=False,
        strip=False,
        upx=False,
        console=True,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        name="clipsync-sidecar",
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="clipsync-sidecar",
        debug=False,
        strip=False,
        upx=False,
        console=True,
    )
