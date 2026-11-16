#!/usr/bin/env python
# coding:utf-8
"""Build ``xeHentai/web/static/tailwind.css`` from the Jinja templates.

Uses the Tailwind CSS **standalone** CLI, so no Node.js toolchain is needed:
the binary is downloaded once into ``.cache/tailwindcss/<version>/`` and
reused afterwards. The generated stylesheet is committed, so a normal run of
xeHentai never needs this script -- only re-run it after changing the
Tailwind classes used by the templates, inline page scripts or view modules.

    python scripts/build_tailwind.py
"""

import hashlib
import os
import platform
import stat
import subprocess
import sys
import urllib.request

VERSION = "3.4.19"

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_INPUT_CSS = os.path.join(_PROJECT_ROOT, "xeHentai", "web", "static", "tailwind.src.css")
_OUTPUT_CSS = os.path.join(_PROJECT_ROOT, "xeHentai", "web", "static", "tailwind.css")
_CACHE_DIR = os.path.join(_PROJECT_ROOT, ".cache", "tailwindcss", VERSION)
_RELEASE_URL = (
    "https://github.com/tailwindlabs/tailwindcss/releases/download/v%s/" % VERSION
)

# Classes are also assembled from string literals in the view modules and in
# the inline page scripts, so scan those too -- not just the templates.
_CONTENT = ",".join(
    (
        "./xeHentai/web/templates/**/*.j2",
        "./xeHentai/web/static/**/*.js",
        "./xeHentai/web/*.py",
    )
)


def _asset_name() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = {
        "x86_64": "x64",
        "amd64": "x64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }.get(machine)
    if arch is None:
        raise SystemExit("Unsupported architecture: %s" % machine)
    if system == "windows":
        return "tailwindcss-windows-%s.exe" % arch
    if system == "darwin":
        return "tailwindcss-macos-%s" % arch
    if system == "linux":
        return "tailwindcss-linux-%s" % arch
    raise SystemExit("Unsupported platform: %s" % system)


def _fetch(url: str) -> bytes:
    with urllib.request.urlopen(url) as resp:
        return resp.read()


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _download_binary(asset: str) -> str:
    """Download *asset* into the cache (verifying its published checksum)."""
    os.makedirs(_CACHE_DIR, exist_ok=True)
    target = os.path.join(_CACHE_DIR, asset)

    if os.path.exists(target):
        return target

    print("Downloading %s ..." % asset)
    binary = _fetch(_RELEASE_URL + asset)

    checksums = _fetch(_RELEASE_URL + "sha256sums.txt").decode("utf-8")
    expected = None
    for line in checksums.splitlines():
        parts = line.split()
        if len(parts) == 2 and os.path.basename(parts[1].lstrip("*")) == asset:
            expected = parts[0]
            break
    if expected is None:
        raise SystemExit("No checksum published for %s" % asset)

    actual = hashlib.sha256(binary).hexdigest()
    if actual != expected:
        raise SystemExit(
            "Checksum mismatch for %s: expected %s, got %s"
            % (asset, expected, actual)
        )

    with open(target, "wb") as fh:
        fh.write(binary)
    if os.name != "nt":
        os.chmod(target, os.stat(target).st_mode | stat.S_IXUSR | stat.S_IXGRP)
    return target


def main() -> int:
    binary = _download_binary(_asset_name())
    cmd = [
        binary,
        "-i", _INPUT_CSS,
        "-o", _OUTPUT_CSS,
        "--content", _CONTENT,
        "--minify",
    ]
    print("Building %s" % os.path.relpath(_OUTPUT_CSS, _PROJECT_ROOT))
    subprocess.run(cmd, cwd=_PROJECT_ROOT, check=True)
    print("Done: %d bytes" % os.path.getsize(_OUTPUT_CSS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
