"""The open-ocean wheel must not ship its own ``ocean_resources`` package.

Installed next to the real ``ocean-resources`` distribution, a shipped copy
shadows it on ``sys.path`` and the consumer's pinned-provider check fails.
"""
import email
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.slow
def test_wheel_ships_tools_but_not_ocean_resources(tmp_path):
    # Build from a clean copy: an in-tree build/ directory can carry stale packages into the wheel.
    source = tmp_path / "src"
    shutil.copytree(ROOT, source, ignore=shutil.ignore_patterns(
        ".git", ".worktrees", "build", "dist", "*.egg-info", "__pycache__", ".pytest_cache", "LOCK*"))
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "-q", "-w", str(tmp_path / "out"),
                    str(source)], check=True, timeout=600)
    (wheel,) = (tmp_path / "out").glob("open_ocean-*.whl")
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        metadata = email.message_from_bytes(archive.read(next(n for n in names if n.endswith(".dist-info/METADATA"))))
    assert not any(name.startswith("ocean_resources/") for name in names)
    assert "tools/ocean_lifecycle.py" in names
    assert any(requirement.startswith("ocean-resources@ git+https://github.com/open201miles/201miles-resources@v0.2.0")
               or requirement.startswith("ocean-resources @ git+https://github.com/open201miles/201miles-resources@v0.2.0")
               for requirement in metadata.get_all("Requires-Dist"))
