"""Prepare the fixed resource path consumed by the Ocean desktop bundle."""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from tools.desktop_backend import (
    INPUT_FILES,
    RESOURCE_SCHEMA,
    DesktopRuntimeError,
    _git,
    _package_path,
    _sha256,
)
from tools.ocean_lifecycle import _read_json, _write_json_atomic


def _keep_git_repository_after_packaging(git: Path, repo: Path, commit: str) -> None:
    # NSIS copies resource files and creates their parent directories. A
    # detached, shallow source can have an empty refs/ tree, which Git still
    # requires to recognize the repository after that copy.
    git_dir = repo / ".git"
    if not git_dir.is_dir() or git_dir.resolve(strict=True) != git_dir:
        raise DesktopRuntimeError(f"Die Paketquelle {repo.name} benötigt ein eigenes Git-Verzeichnis.")
    objects = git_dir / "objects"
    if (
        (objects / "info" / "alternates").exists()
        or (objects / "info" / "http-alternates").exists()
        or any((objects / "pack").glob("*.promisor"))
    ):
        raise DesktopRuntimeError(
            f"Die Paketquelle {repo.name} benötigt einen vollständigen, unabhängigen Git-Objektspeicher."
        )
    ref = "refs/ocean-desktop/package"
    if (git_dir / ref).resolve(strict=False) != git_dir / ref:
        raise DesktopRuntimeError(f"Die Git-Referenz der Paketquelle {repo.name} ist umgeleitet.")
    _git(git, repo, "update-ref", ref, commit)
    if not (git_dir / ref).is_file():
        raise DesktopRuntimeError(f"Die Paketquelle {repo.name} benötigt eine Git-Referenz als Datei.")


def prepare_resources(resources: Path) -> dict:
    resources = resources.resolve(strict=True)
    git = _package_path(resources, "git/cmd/git.exe")
    _package_path(resources, "python/python.exe")
    ocean_source = _package_path(resources, "ocean")
    composition = _package_path(resources, "composition")
    recipe = _package_path(composition, "recipe")
    bach = _package_path(composition, "bach")
    mirrors_dir = _package_path(composition, "module-mirrors")

    catalog = _read_json(composition / "modules.template.json")
    bindings = _read_json(composition / "bindings.template.json")
    modules = catalog["modules"]
    rows = {item["id"]: item for item in modules}
    if len(rows) != len(modules):
        raise DesktopRuntimeError("Der Paketkatalog enthält doppelte Modulkennungen.")
    source = _package_path(ocean_source, "tools/desktop_backend.py")
    output = resources / "desktop_backend.py"
    index_path = composition / "desktop-runtime.json"
    if any(path.resolve(strict=False) != path for path in (output, index_path)):
        raise DesktopRuntimeError("Die Ausgabe des Ocean-Pakets darf nicht umgeleitet sein.")

    input_hashes = {name: _sha256(_package_path(composition, name)) for name in INPUT_FILES}
    kit = _read_json(_package_path(bach, "system/gui/kit_manifest.json"))
    gui_commit = kit["pinned_source_commit"]
    if not re.fullmatch(r"[a-f0-9]{40}", gui_commit) or input_hashes["gui.zip"] != kit["release_archive_sha256"]:
        raise DesktopRuntimeError("Das gemeinsame GUI-Archiv stimmt nicht mit dem BACH-Pin überein.")

    bach_commit = _git(git, bach, "rev-parse", "HEAD")
    if bach_commit != rows["bach"]["commit_sha"] or bach_commit != bindings["bindings"]["module:bach"]["commit"]:
        raise DesktopRuntimeError("Die BACH-Quelle stimmt nicht mit Katalog und Bindung überein.")
    ocean_commit = _git(git, ocean_source, "rev-parse", "HEAD")
    recipe_commit = _git(git, recipe, "rev-parse", "HEAD")
    packaged_repos = [(ocean_source, ocean_commit), (recipe, recipe_commit), (bach, bach_commit)]
    mirrors = {}
    for entry in sorted(mirrors_dir.iterdir()):
        if not entry.is_dir():
            continue
        mirror = _package_path(mirrors_dir, entry.name)
        commit = _git(git, mirror, "rev-parse", "HEAD")
        if commit != rows[entry.name]["commit_sha"]:
            raise DesktopRuntimeError(f"Die Paketquelle stimmt nicht mit dem Modulkatalog überein: {entry.name}.")
        mirrors[entry.name] = commit
        packaged_repos.append((mirror, commit))
    if not mirrors:
        raise DesktopRuntimeError("Das Ocean-Paket enthält keine lokalen Modulquellen.")

    for repo, commit in packaged_repos:
        _keep_git_repository_after_packaging(git, repo, commit)

    index = {
        "schema": RESOURCE_SCHEMA,
        "ocean_commit": ocean_commit,
        "bach_commit": bach_commit,
        "recipe_commit": recipe_commit,
        "gui_source_commit": gui_commit,
        "public_module_pins": mirrors,
        "input_sha256": input_hashes,
    }
    shutil.copyfile(source, output)
    _write_json_atomic(index_path, index)
    return index


def main() -> int:
    parser = argparse.ArgumentParser(description="Bereitet die mitgelieferte Ocean-Desktop-Laufzeit vor.")
    parser.add_argument("--resources", required=True, type=Path)
    args = parser.parse_args()
    try:
        index = prepare_resources(args.resources)
    except (RuntimeError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"Ocean-Desktop-Paket: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"schema": index["schema"], "ocean": index["ocean_commit"],
                      "modules": len(index["public_module_pins"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
