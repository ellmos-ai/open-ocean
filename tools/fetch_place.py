"""Fetch + Place for `module:` components (architecture/INSTALLER-TARGET.md).

Pattern PORTED from sovereign-private's pilot installer
(_dev/pilot/install_sovereign.py:install_module / git_clone), not imported --
open-ocean has no dependency on that repository, and the port deliberately
drops one behaviour: install_sovereign.py's git_clone() falls BACK to the
default branch when the pinned `--branch <ref>` does not exist, so a broken
pin still produces a "successful" clone of the wrong commit
(INSTALLER-REUSE-BEFUND_2026-08-07.md Sec. 5.4). This module never does that:
a pin that is not a full 40-hex commit SHA is refused before any git command
runs (status "unpinnable"), and any git failure after that point removes
whatever partial directory it created rather than leaving it checked out on
whatever `git fetch` happened to land on.

Scope, updated 2026-08-19: at the time this module was first written, the
catalog carried no SHA pins at all -- `version` on every git-repository module
was a semver string ("0.1.0" etc.), not a commit hash, so "unpinnable" was the
correct, honest outcome for every Ring 1 module. `.MODULES/_scripts/
build_catalog.py` now computes a separate, builder-owned `commit_sha` field
(13/22 current git-repository modules pinned, including Ring 1's
WikiStub-Seed) -- `resolve_pin_for_module()` prefers that field, falling back
to `version` only when `version` itself happens to already be a full 40-hex
SHA (the pre-existing behaviour, kept so older/synthetic catalogs without a
`commit_sha` field still work exactly as before). A module with neither field
holding a valid SHA is still, correctly, "unpinnable" -- e.g. Ring 1's
build-your-users-mind and project-docs-template, which the catalog itself
does not pin (no fallback to a branch either way; see the "unpinnable" outcome
in plan_and_fetch(), which reports both raw fields for that reason). The
mechanic itself (valid SHA -> exact commit; invalid SHA -> loud failure,
nothing left behind) is proven by tests/test_fetch_place.py against a
disposable local throwaway git repository, mirroring the isolated test
technique INSTALLER-REUSE-BEFUND Sec. 5.4 itself used to find the bug being
avoided here.

Deliberately NOT this module's job:
  - writing into .MODULES/ (the shared catalog tree) -- E5 "Stores bleiben
    kanonisch": fetched modules land under a separate ocean-dev --workspace,
    never back into the canonical catalog.
  - resolving *which* components need fetching -- that is
    resolve_bundles.py's Resolve/Verify job; this module consumes its output
    (a ResolvedComponent with kind == "module") and does not re-verify hashes.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeGuard

try:
    from .gui_release import INSTALLED_ARCHIVE, RECEIPT, VerifiedGuiRelease, verify_installed_gui
except ImportError:  # direct transaction CLI
    from gui_release import INSTALLED_ARCHIVE, RECEIPT, VerifiedGuiRelease, verify_installed_gui

SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class FetchError(RuntimeError):
    """A git operation failed after a valid SHA pin was already accepted."""


def is_git_sha(value: Any) -> TypeGuard[str]:
    """`bool` return already made every `if is_git_sha(x): ...` branch
    correct at runtime; typed as a TypeGuard so a type checker knows it too
    -- `x` narrows to `str` in the guarded branch instead of staying
    `Unknown | None` all the way to a later call that requires `str`."""
    return isinstance(value, str) and bool(SHA_RE.match(value))


def force_rmtree(path: Path) -> None:
    """shutil.rmtree() alone cannot remove a git checkout's object files on
    Windows -- git marks blobs read-only, and plain rmtree raises
    PermissionError (WinError 5) on them. Found empirically running this
    module's own real-git tests on this host, not assumed.

    First fix attempt chmod'd every entry to write-only (stat.S_IWRITE,
    0o200) before removing -- fine on Windows (chmod barely affects
    directory traversal there), but WRONG on POSIX: a directory with mode
    0o200 has neither read nor execute, so shutil.rmtree can no longer list
    or descend into it, silently leaves it behind under `ignore_errors=True`,
    and the caller never finds out. Caught by the Mac Studio foreign-host
    smoke test (2026-08-18) -- both fetch-cleanup and rollback left a `.git`
    directory behind there, exactly this failure mode, exactly why that
    smoke test exists. Fixed by granting full owner rwx (0o700) instead of
    only the write bit, on both directories and files, before removing --
    this keeps traversal working on POSIX while still clearing Windows'
    read-only attribute (chmod 0o700 sets FILE_ATTRIBUTE_READONLY off too)."""
    if path.is_symlink():
        raise OSError(f"refusing to recursively remove symlink: {path}")
    if not path.exists():
        return
    try:
        path.chmod(0o700)
    except OSError:
        pass
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            try:
                (Path(root) / name).chmod(0o700)
            except OSError:
                pass
    shutil.rmtree(path)
    if path.exists() or path.is_symlink():
        raise OSError(f"recursive removal reported success but target remains: {path}")


@dataclass
class FetchOutcome:
    ref: str                # "module:<id>"
    action: str              # see _ACTIONS below
    detail: dict[str, Any] = field(default_factory=dict)
    created_identity: tuple[int, int] | None = field(default=None, repr=False)

    def as_dict(self) -> dict[str, Any]:
        return {"ref": self.ref, "action": self.action, "detail": self.detail}


def place_gui_release(release: VerifiedGuiRelease, workspace: Path, *, apply: bool) -> FetchOutcome:
    """Place a verified distribution using the existing module journal identity."""
    dest = workspace / "modules" / "ellmos-system-gui"
    detail = {"dest": str(dest.resolve(strict=False)), "source_commit": release.source_commit,
              "archive_sha256": release.archive_sha256}
    if dest.exists() or dest.is_symlink():
        verify_installed_gui(dest, release.source_commit, release.archive_sha256)
        return FetchOutcome("module:ellmos-system-gui", "present-pinned-provider", detail)
    if not apply:
        return FetchOutcome("module:ellmos-system-gui", "planned", detail)
    # Never mutate an existing directory; staging stays inside the module store.
    if workspace.is_symlink() or (workspace / "modules").is_symlink():
        raise FetchError("GUI module store must not be a symbolic link")
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".gui-stage-", dir=dest.parent))
    try:
        for name, data in release.payload.items():
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        (staging / RECEIPT).write_text(json.dumps(release.receipt(), indent=2) + "\n", encoding="utf-8")
        (staging / INSTALLED_ARCHIVE).write_bytes(release.archive_bytes)
        verify_installed_gui(staging, release.source_commit, release.archive_sha256)
        # Reserve the exact destination exclusively on Windows AND POSIX.
        # POSIX rename can replace an existing empty directory, so it is not
        # a sufficient never-overwrite boundary for a concurrent placement.
        dest.mkdir(exist_ok=False)
        try:
            for name in (*release.payload, RECEIPT, INSTALLED_ARCHIVE):
                target = dest / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as handle:
                    handle.write((staging / name).read_bytes())
            verify_installed_gui(dest, release.source_commit, release.archive_sha256)
        except Exception:
            force_rmtree(dest)  # this call exclusively created the directory
            raise
    finally:
        if staging.exists():
            force_rmtree(staging)
    return FetchOutcome("module:ellmos-system-gui", "placed", detail)


_ACTIONS = {
    "present": "already present locally (Resolve found it under the catalog's resolved_source) -- nothing to fetch",
    "no-catalog-entry": "Resolve could not find this module in the catalog at all -- Fetch has no source to act on",
    "unfetchable-source-type": "catalog entry exists but its source_of_truth.type is not git-repository -- "
                                "not something this module knows how to fetch (e.g. local-directory missing "
                                "on disk is a broken catalog entry, not a fetch target)",
    "unpinnable": "neither the catalog's commit_sha field nor its version field is a full 40-hex commit SHA "
                  "-- refusing to fetch rather than silently falling back to a branch (the bug this module "
                  "exists to not repeat)",
    "planned": "dry-run: this is what --apply would do (no git command has been run)",
    "fetched": "git fetch+checkout at the pinned SHA succeeded",
    "present-pinned-provider": "the exact OCEAN-bound provider commit, identity, repository, and capabilities are already present",
    "runtime-provider-requires-binding": "a runtime.host module requires an exact component binding and provider-manifest verification",
    "skipped-present-in-workspace": "the workspace destination for this module already exists -- never overwrite",
    "placed": "a Resolve-found module with no exact binding was copied into this workspace's modules/ tree so "
              "the runtime never has to import it from wherever Resolve originally found it "
              "(e.g. an OneDrive mirror -- T-20260902-313385481)",
    "failed": "a git command failed; any partial destination directory was removed",
}

_PLACE_IGNORE = shutil.ignore_patterns(
    ".git", "__pycache__", "*.pyc", ".venv", "venv", "node_modules", ".pytest_cache",
)


def _tree_hash(root: Path) -> str:
    """Deterministic content hash of a directory tree: every non-ignored
    file's relative path and bytes, in sorted order, over the exact same
    _PLACE_IGNORE filter shutil.copytree() applies -- what is hashed is
    exactly what would have been copied. Independent of mtimes, permission
    bits, or filesystem walk order; two trees with equal hashes are
    byte-identical (ignored paths aside). Used to prove a pre-existing
    workspace placement still matches its resolved source instead of
    trusting it unverified (T-20260903-113508213 Blocker 3)."""
    digest = hashlib.sha256()
    for current_dir, dirnames, filenames in os.walk(root):
        ignored = _PLACE_IGNORE(current_dir, dirnames + filenames)
        dirnames[:] = sorted(name for name in dirnames if name not in ignored)
        for name in sorted(filenames):
            if name in ignored:
                continue
            file_path = Path(current_dir) / name
            relative = file_path.relative_to(root).as_posix()
            digest.update(relative.encode("utf-8"))
            digest.update(b"\x00")
            digest.update(file_path.read_bytes())
            digest.update(b"\x00")
    return digest.hexdigest()


def resolve_pin_for_module(catalog_entry: dict[str, Any]) -> tuple[str | None, Any]:
    """Returns (sha_or_none, raw_version_field). A separate, focused catalog
    read rather than extending resolve_bundles.resolve_module()'s detail dict
    -- that function is tested and stable; this need (the raw, unfiltered
    pin fields) is specific to Fetch and does not belong in Resolve's output
    contract.

    Prefers the builder-computed `commit_sha` field
    (.MODULES/_scripts/build_catalog.py) over `version`: `version` stays a
    human-facing semver string, `commit_sha` is the actual pin, so there is
    no doubling of meaning between the two fields. `version` is still used as
    a pin *fallback* when it happens to already be a full 40-hex SHA itself
    -- the behaviour this function had before `commit_sha` existed, kept so
    a catalog entry (or test fixture) that only ever set `version` to a SHA
    keeps working unchanged. Neither field holding a valid SHA still means
    unpinnable -- this never widens what counts as pinnable, it only adds a
    second, preferred place to find a pin. The returned `raw_version_field`
    is deliberately still `version` specifically (not `commit_sha`) --
    callers that report "unpinnable" add the raw `commit_sha` themselves
    (see plan_and_fetch) so both fields are visible in that outcome's detail
    without changing this function's tested return shape."""
    raw_commit_sha = catalog_entry.get("commit_sha")
    raw_version = catalog_entry.get("version")
    if is_git_sha(raw_commit_sha):
        return raw_commit_sha, raw_version
    if is_git_sha(raw_version):
        return raw_version, raw_version
    return None, raw_version


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def _run_git_workspace_proof(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    """Read workspace Git identity without ambient GIT_* or user/system config."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    # A deterministic platform normalization keeps a checkout created with
    # the caller's usual autocrlf setting clean without trusting that setting
    # for repository identity or status evidence.
    autocrlf = "true" if os.name == "nt" else "input"
    return subprocess.run(
        ["git", "-c", f"core.autocrlf={autocrlf}", *args], cwd=cwd, env=env,
        capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )


def _unredirected_directory_identity(path: Path) -> tuple[int, int]:
    info = path.lstat()
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if (
        not stat.S_ISDIR(info.st_mode)
        or path.is_symlink()
        or getattr(info, "st_file_attributes", 0) & reparse_flag
    ):
        raise FetchError(f"not an unredirected directory: {path}")
    return info.st_dev, info.st_ino


def _normalized_repository(value: str) -> str:
    return value.strip().replace("\\", "/").rstrip("/").removesuffix(".git").casefold()


def verify_bound_provider(dest: Path, binding: dict[str, Any]) -> dict[str, Any]:
    """Prove that an existing placement satisfies one exact OCEAN binding."""
    if dest.is_symlink() or not dest.is_dir():
        raise FetchError(f"bound provider placement is not a regular directory: {dest}")
    head = _run_git(["rev-parse", "HEAD"], cwd=dest)
    observed_head = head.stdout.strip() if head.returncode == 0 else None
    if observed_head != binding.get("commit"):
        raise FetchError(
            f"bound provider HEAD {observed_head!r} does not match pinned commit "
            f"{binding.get('commit')!r}"
        )
    status = _run_git(["status", "--porcelain=v1", "--untracked-files=all"], cwd=dest)
    if status.returncode != 0:
        raise FetchError("bound provider worktree state could not be verified")
    if status.stdout.strip():
        raise FetchError("bound provider has uncommitted or untracked changes")
    # Verify the recorded origin. Desktop packages can rewrite its transport
    # to a bundled mirror while retaining the pinned public repository.
    remote = _run_git_workspace_proof(
        ["config", "--local", "--no-includes", "--get-all", "remote.origin.url"], cwd=dest,
    )
    urls = remote.stdout.splitlines()
    observed_repository = urls[0] if remote.returncode == 0 and len(urls) == 1 else None
    if (
        not observed_repository
        or _normalized_repository(observed_repository)
        != _normalized_repository(str(binding.get("repository") or ""))
    ):
        raise FetchError(
            f"bound provider repository {observed_repository!r} does not match "
            f"{binding.get('repository')!r}"
        )
    manifest_path = dest / str(binding.get("provider_manifest") or "")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FetchError(f"bound provider manifest is unreadable: {manifest_path}: {exc}") from exc
    if manifest.get("schema") != "ellmos.module.v2":
        raise FetchError(f"bound provider manifest has unsupported schema: {manifest.get('schema')!r}")
    if manifest.get("id") != binding.get("catalog_id"):
        raise FetchError(
            f"bound provider ID {manifest.get('id')!r} does not match "
            f"catalog ID {binding.get('catalog_id')!r}"
        )
    declared = set(manifest.get("provides") or [])
    required = list(binding.get("required_provides") or [])
    missing = sorted(set(required) - declared)
    if missing:
        raise FetchError(f"bound provider does not declare required capabilities: {missing}")
    return {
        "head": observed_head,
        "repository": observed_repository,
        "provider_id": manifest["id"],
        "verified_provides": required,
        "manifest": str(manifest_path),
    }


def _safe_catalog_id(value: Any) -> bool:
    reserved_windows_names = {
        "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
        *(f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)),
    }
    return (
        isinstance(value, str) and bool(value) and value not in {".", ".."}
        and "/" not in value and "\\" not in value and "\0" not in value
        and not any(ord(char) < 32 or char in '<>:"|?*' for char in value)
        and not value.endswith((".", " "))
        and value.split(".", 1)[0].upper() not in reserved_windows_names
    )


def verify_fetched_workspace_module(
    dest: Path, workspace: Path, catalog_id: str, repository: str, commit: str,
) -> dict[str, str]:
    """Verify a newly fetched, unbound non-runtime module before resolution.

    This proof is deliberately narrower than the v2 provider binding used by
    runtime.host: it verifies only exact catalog Git identity and the fresh
    checkout's workspace placement. Existing directories are never adopted.
    """
    if not _safe_catalog_id(catalog_id):
        raise FetchError("unsafe catalog module ID for workspace placement")
    try:
        workspace_root = Path(workspace).resolve(strict=True)
        if not workspace_root.is_dir():
            raise FetchError("workspace is not a directory")
        modules_root = workspace_root / "modules"
        if modules_root.resolve(strict=False) != modules_root:
            raise FetchError("workspace modules path is redirected")
        expected_dest = modules_root / catalog_id
        _unredirected_directory_identity(dest)
        resolved_dest = dest.resolve(strict=True)
        if os.path.normcase(str(resolved_dest)) != os.path.normcase(str(expected_dest)):
            raise FetchError("fetched module is not the exact direct child of workspace/modules")
        git_dir = resolved_dest / ".git"
        if git_dir.is_symlink() or not git_dir.is_dir():
            raise FetchError("fetched module does not own a standalone Git repository")
        resolved_git_dir = git_dir.resolve(strict=True)
        if os.path.normcase(str(resolved_git_dir)) != os.path.normcase(str(git_dir)):
            raise FetchError("fetched module Git directory is redirected outside its checkout")
        _unredirected_directory_identity(git_dir)
        actual_git_dir = _run_git_workspace_proof(["rev-parse", "--absolute-git-dir"], cwd=resolved_dest)
        if (
            actual_git_dir.returncode != 0
            or Path(actual_git_dir.stdout.strip()).resolve(strict=True) != resolved_git_dir
        ):
            raise FetchError("fetched module Git directory is not its own repository")
        top = _run_git_workspace_proof(["rev-parse", "--show-toplevel"], cwd=resolved_dest)
        if (
            top.returncode != 0
            or os.path.normcase(str(Path(top.stdout.strip()).resolve(strict=True)))
            != os.path.normcase(str(resolved_dest))
        ):
            raise FetchError("fetched module Git root does not match its workspace placement")
    except (OSError, RuntimeError) as exc:
        raise FetchError(f"workspace module path could not be verified: {exc}") from exc

    head = _run_git_workspace_proof(["rev-parse", "HEAD"], cwd=resolved_dest)
    if head.returncode != 0 or head.stdout.strip() != commit:
        raise FetchError("fetched module HEAD does not match the catalog commit pin")
    status = _run_git_workspace_proof(["status", "--porcelain=v1", "--untracked-files=all"], cwd=resolved_dest)
    if status.returncode != 0 or status.stdout.strip():
        raise FetchError("fetched workspace module is not clean")
    origin = _run_git_workspace_proof(["remote", "get-url", "origin"], cwd=resolved_dest)
    observed_repository = origin.stdout.strip() if origin.returncode == 0 else None
    if (
        not observed_repository
        or _normalized_repository(observed_repository) != _normalized_repository(repository)
    ):
        raise FetchError("fetched module origin does not match the catalog repository")
    return {
        "head": head.stdout.strip(),
        "repository": observed_repository,
        "workspace_path": str(resolved_dest),
        "git_root": str(resolved_dest),
        "clean": "true",
    }


def fetch_module_at_sha(repository_url: str, sha: str, dest: Path, *, dry_run: bool) -> FetchOutcome:
    """Clone exactly `sha` from `repository_url` into `dest` via a shallow
    fetch-by-commit (no branch name involved at any point, so there is no
    branch to silently fall back to). `dest` must not already exist -- callers
    enforce "never overwrite" before calling this, matching the write-side
    Activate policy for skills."""
    if not is_git_sha(sha):
        raise FetchError(f"refusing to fetch {repository_url!r}: {sha!r} is not a 40-hex commit SHA")
    if dest.exists():
        raise FetchError(f"refusing to fetch into {dest}: destination already exists (never overwrite)")
    if dry_run:
        return FetchOutcome("", "planned", {"repository": repository_url, "sha": sha, "dest": str(dest)})

    dest.mkdir(parents=True)
    created_identity: tuple[int, int] | None = None
    try:
        steps = [
            ["init", "-q"],
            ["remote", "add", "origin", repository_url],
            ["fetch", "--depth", "1", "origin", sha],
            ["checkout", "-q", "FETCH_HEAD"],
        ]
        for step in steps:
            proc = _run_git(step, cwd=dest)
            if proc.returncode != 0:
                raise FetchError(
                    f"git {' '.join(step)} failed (exit {proc.returncode}) for {repository_url}@{sha}: "
                    f"{proc.stderr.strip()}"
                )
        head = _run_git(["rev-parse", "HEAD"], cwd=dest)
        landed_sha = head.stdout.strip() if head.returncode == 0 else None
        if landed_sha != sha:
            raise FetchError(
                f"post-checkout HEAD {landed_sha!r} does not match the pinned SHA {sha!r} -- "
                "refusing to leave a mismatched checkout in place"
            )
        created_identity = _unredirected_directory_identity(dest)
    except FetchError as exc:
        try:
            force_rmtree(dest)
        except OSError as cleanup_exc:
            raise FetchError(f"{exc}; cleanup of partial destination {dest} failed: {cleanup_exc}") from cleanup_exc
        raise
    return FetchOutcome(
        "", "fetched", {"repository": repository_url, "sha": sha, "dest": str(dest), "head": landed_sha},
        created_identity=created_identity,
    )


def _remove_failed_workspace_fetch(
    dest: Path, workspace: Path, catalog_id: str, repository: str, commit: str,
    created_identity: tuple[int, int] | None,
) -> None:
    """Remove only the same clean checkout created by this fetch transaction."""
    if created_identity is None:
        raise FetchError("created checkout identity is unavailable; refusing cleanup")
    workspace_root = Path(workspace).resolve(strict=True)
    modules_root = workspace_root / "modules"
    _unredirected_directory_identity(modules_root)
    if modules_root.resolve(strict=True) != modules_root:
        raise FetchError("workspace modules path is redirected; refusing cleanup")
    expected_dest = modules_root / catalog_id
    if os.path.normcase(str(dest)) != os.path.normcase(str(expected_dest)):
        raise FetchError("checkout path changed; refusing cleanup")
    if _unredirected_directory_identity(dest) != created_identity:
        raise FetchError("checkout identity changed; refusing cleanup")
    if os.path.normcase(str(dest.resolve(strict=True))) != os.path.normcase(str(expected_dest)):
        raise FetchError("checkout path is redirected; refusing cleanup")
    git_dir = dest / ".git"
    _unredirected_directory_identity(git_dir)
    if git_dir.resolve(strict=True) != git_dir:
        raise FetchError("checkout Git directory is redirected; refusing cleanup")
    actual_git_dir = _run_git_workspace_proof(["rev-parse", "--absolute-git-dir"], cwd=dest)
    top = _run_git_workspace_proof(["rev-parse", "--show-toplevel"], cwd=dest)
    head = _run_git_workspace_proof(["rev-parse", "HEAD"], cwd=dest)
    status = _run_git_workspace_proof(["status", "--porcelain=v1", "--untracked-files=all"], cwd=dest)
    origin = _run_git_workspace_proof(["remote", "get-url", "origin"], cwd=dest)
    observed_origin = origin.stdout.strip() if origin.returncode == 0 else None
    if (
        actual_git_dir.returncode != 0
        or Path(actual_git_dir.stdout.strip()).resolve(strict=True) != git_dir.resolve(strict=True)
        or top.returncode != 0
        or os.path.normcase(str(Path(top.stdout.strip()).resolve(strict=True)))
        != os.path.normcase(str(dest.resolve(strict=True)))
        or head.returncode != 0 or head.stdout.strip() != commit
        or status.returncode != 0 or status.stdout.strip()
        or not observed_origin
        or _normalized_repository(observed_origin) != _normalized_repository(repository)
    ):
        raise FetchError("checkout no longer matches the clean fetched pin; refusing cleanup")
    force_rmtree(dest)


def _place_resolved_module(comp: Any, dest_root: Path, *, apply: bool) -> FetchOutcome:
    """A `module` component Resolve found already present on disk with no exact
    binding -- typically via the shared modules catalog's `resolved_source`,
    which for most modules still points into the OneDrive mirror rather than a
    local clone (Plan D: OneDrive is a read copy, never a runtime path).
    Importing straight from there makes the OCEAN runtime depend on OneDrive
    being mounted and hydrated at every process start -- the exact failure
    this function removes (T-20260902-313385481: a logon-time start hit
    OneDrive not yet ready and the child died ~21s later). Copies the
    resolved source into this workspace's own modules/ tree -- the same
    destination shape plan_and_fetch already uses for exact-bound providers
    just below -- and repoints comp.detail["local_path"] there, so a runtime
    built from this component's PYTHONPATH never touches the original
    source again. A destination that already exists is left untouched
    (never-overwrite, same policy as the bound-provider and unbound-git
    branches of plan_and_fetch)."""
    catalog_id = comp.detail.get("catalog_id")
    raw_local_path = comp.detail.get("local_path")
    if not catalog_id or not raw_local_path:
        return FetchOutcome(comp.ref, "present", {"present_locally": True})
    dest = dest_root / catalog_id
    if not apply:
        # "planned" (not "present"), and "dest" (not "would_place_at"): this
        # IS a prospective write, in the same family as the bound-provider
        # and unbound-git "planned" outcomes below -- using their vocabulary
        # is what lets preflight_activation_log()'s existing
        # module_actions={"planned"} filter (ocean_dev.py) already cover
        # this branch too, instead of a second, parallel filter someone has
        # to remember to keep in sync (T-20260903-113508213 Blocker 2).
        return FetchOutcome(comp.ref, "planned", {"present_locally": True, "dest": str(dest)})
    source = Path(raw_local_path)
    if not dest.exists():
        if not source.is_dir():
            return FetchOutcome(
                comp.ref, "failed", {"reason": f"resolved source vanished before Place: {source}"},
            )
        try:
            shutil.copytree(source, dest, ignore=_PLACE_IGNORE)
        except OSError as exc:
            try:
                force_rmtree(dest)
            except OSError:
                pass
            return FetchOutcome(comp.ref, "failed", {"error": str(exc)})
    else:
        # T-20260903-113508213 Blocker 3: a pre-existing destination used to
        # be accepted unverified -- a "verified" transaction could then run
        # stale or modified code without anyone noticing. Tree-hash both
        # sides (same _PLACE_IGNORE filter the copy itself uses, so what is
        # compared is exactly what would have been copied) and fail closed
        # on any mismatch instead of trusting whatever is already there.
        if not source.is_dir():
            return FetchOutcome(
                comp.ref, "failed", {"reason": f"resolved source vanished before Place: {source}"},
            )
        source_hash = _tree_hash(source)
        dest_hash = _tree_hash(dest)
        if source_hash != dest_hash:
            return FetchOutcome(
                comp.ref, "failed",
                {"reason": f"workspace placement at {dest} no longer matches its resolved source {source}"},
            )
    comp.detail["local_path"] = str(dest.resolve(strict=False))
    return FetchOutcome(comp.ref, "placed", {"source": raw_local_path, "dest": comp.detail["local_path"]})


def plan_and_fetch(
    components: list[Any], catalog_path: Path, workspace: Path, *, apply: bool,
) -> list[FetchOutcome]:
    """For every kind == "module" ResolvedComponent: decide + (if apply) do.
    Reads the catalog itself only to resolve the pin (see
    resolve_pin_for_module) -- membership/presence was already decided by
    resolve_bundles.resolve_module() and is trusted here via component.status
    and component.detail, not re-derived."""
    catalog: dict[str, Any] = {}
    if catalog_path.is_file():
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    modules_by_id = {m["id"]: m for m in catalog.get("modules", [])}

    outcomes: list[FetchOutcome] = []
    dest_root = workspace / "modules"
    for comp in components:
        if comp.kind != "module":
            continue
        binding = comp.detail.get("binding")
        # Already resolved ellmos-core fixtures and installations use their existing local adapter.
        local_ellmos_core = (
            comp.ref == "module:ellmos-core"
            and comp.detail.get("catalog_id") == "ellmos-core"
            and comp.detail.get("package") == "ellmos-core"
            and comp.status == "resolved"
            and comp.detail.get("present_locally") is True
        )
        if (
            "runtime.host" in (comp.detail.get("provides") or [])
            and not isinstance(binding, dict)
            and not local_ellmos_core
        ):
            outcomes.append(FetchOutcome(
                comp.ref,
                "runtime-provider-requires-binding",
                {"reason": "runtime.host requires an exact v2 provider-manifest binding"},
            ))
            continue
        if isinstance(binding, dict):
            catalog_id = comp.detail.get("catalog_id")
            entry = modules_by_id.get(catalog_id, {})
            if not entry:
                outcomes.append(FetchOutcome(
                    comp.ref,
                    "no-catalog-entry",
                    {"reason": "exact bound catalog record is absent", **dict(comp.detail)},
                ))
                continue
            if comp.detail.get("source_type") != "git-repository":
                outcomes.append(FetchOutcome(
                    comp.ref, "unfetchable-source-type", dict(comp.detail)
                ))
                continue
            sha = binding.get("commit")
            repository_url = comp.detail.get("repository")
            placement_id = binding.get("placement_id")
            if not is_git_sha(sha):
                outcomes.append(FetchOutcome(
                    comp.ref,
                    "unpinnable",
                    {"pin_source": "component-binding", "raw_commit_sha": sha},
                ))
                continue
            if (
                not isinstance(placement_id, str)
                or not placement_id
                or placement_id in {".", ".."}
                or "/" in placement_id
                or "\\" in placement_id
                or comp.ref != f"module:{placement_id}"
            ):
                outcomes.append(FetchOutcome(
                    comp.ref,
                    "failed",
                    {"reason": "unsafe or mismatched component-binding placement_id"},
                ))
                continue
            if (
                not repository_url
                or _normalized_repository(str(repository_url))
                != _normalized_repository(str(binding.get("repository") or ""))
            ):
                outcomes.append(FetchOutcome(
                    comp.ref,
                    "failed",
                    {"reason": "catalog repository does not match component binding"},
                ))
                continue
            dest = dest_root / placement_id
            if dest.exists() or dest.is_symlink():
                try:
                    proof = verify_bound_provider(dest, binding)
                except FetchError as exc:
                    outcomes.append(FetchOutcome(
                        comp.ref,
                        "failed",
                        {"error": str(exc), "dest": str(dest), "never_overwritten": True},
                    ))
                    continue
                binding["provider_verified"] = True
                binding["verification"] = proof
                comp.status = "resolved"
                comp.detail["local_path"] = str(dest.resolve(strict=False))
                comp.detail["present_locally"] = True
                comp.detail["provides"] = sorted(
                    set(comp.detail.get("provides") or [])
                    | set(binding.get("required_provides") or [])
                )
                outcomes.append(FetchOutcome(
                    comp.ref,
                    "present-pinned-provider",
                    {"dest": str(dest), "pin_source": "component-binding", **proof},
                ))
                continue
            try:
                outcome = fetch_module_at_sha(
                    str(repository_url), sha, dest, dry_run=not apply
                )
            except FetchError as exc:
                outcomes.append(FetchOutcome(comp.ref, "failed", {"error": str(exc)}))
                continue
            outcome.ref = comp.ref
            outcome.detail.update({
                "catalog_id": catalog_id,
                "placement_id": placement_id,
                "pin_source": "component-binding",
                "required_provides": list(binding.get("required_provides") or []),
            })
            if apply:
                try:
                    proof = verify_bound_provider(dest, binding)
                except FetchError as exc:
                    try:
                        force_rmtree(dest)
                    except OSError as cleanup_exc:
                        exc = FetchError(f"{exc}; cleanup failed: {cleanup_exc}")
                    outcomes.append(FetchOutcome(comp.ref, "failed", {"error": str(exc)}))
                    continue
                binding["provider_verified"] = True
                binding["verification"] = proof
                comp.status = "resolved"
                comp.detail["local_path"] = str(dest.resolve(strict=False))
                comp.detail["present_locally"] = True
                comp.detail["provides"] = sorted(
                    set(comp.detail.get("provides") or [])
                    | set(binding.get("required_provides") or [])
                )
                outcome.detail.update(proof)
            outcomes.append(outcome)
            continue
        if comp.status == "resolved":
            outcomes.append(_place_resolved_module(comp, dest_root, apply=apply))
            continue
        catalog_id = comp.detail.get("catalog_id")
        if not _safe_catalog_id(catalog_id) or comp.ref != f"module:{catalog_id}":
            outcomes.append(FetchOutcome(comp.ref, "no-catalog-entry", dict(comp.detail)))
            continue
        if comp.detail.get("source_type") != "git-repository":
            outcomes.append(FetchOutcome(comp.ref, "unfetchable-source-type", dict(comp.detail)))
            continue
        entry = modules_by_id.get(catalog_id, {})
        sha, raw_version = resolve_pin_for_module(entry)
        repository_url = comp.detail.get("repository")
        if sha is None:
            outcomes.append(FetchOutcome(
                comp.ref, "unpinnable",
                {
                    "catalog_id": catalog_id, "raw_version": raw_version,
                    "raw_commit_sha": entry.get("commit_sha"), "repository": repository_url,
                },
            ))
            continue
        source = entry.get("source_of_truth") if isinstance(entry.get("source_of_truth"), dict) else {}
        catalog_repository = source.get("repository")
        if source.get("type") != "git-repository":
            outcomes.append(FetchOutcome(
                comp.ref, "unfetchable-source-type", {"catalog_id": catalog_id, "source_type": source.get("type")},
            ))
            continue
        component_repository = comp.detail.get("repository")
        if (
            not isinstance(catalog_repository, str) or not catalog_repository.strip()
            or not isinstance(component_repository, str)
            or _normalized_repository(component_repository) != _normalized_repository(catalog_repository)
        ):
            outcomes.append(FetchOutcome(
                comp.ref,
                "failed",
                {
                    "reason": "component repository does not match the exact pinned catalog source",
                    "catalog_repository": catalog_repository,
                    "component_repository": component_repository,
                },
            ))
            continue
        workspace_root = Path(workspace).resolve(strict=False)
        modules_root = workspace_root / "modules"
        # Cleanup and proof compare against the resolved workspace; a symlinked workspace (macOS /var) must match.
        dest = modules_root / catalog_id
        if modules_root.resolve(strict=False) != modules_root:
            outcomes.append(FetchOutcome(comp.ref, "failed", {"reason": "workspace modules path is redirected"}))
            continue
        if dest.exists() or dest.is_symlink():
            outcomes.append(FetchOutcome(comp.ref, "skipped-present-in-workspace", {"dest": str(dest)}))
            continue
        try:
            outcome = fetch_module_at_sha(catalog_repository, sha, dest, dry_run=not apply)
        except FetchError as exc:
            outcomes.append(FetchOutcome(comp.ref, "failed", {"error": str(exc)}))
            continue
        outcome.ref = comp.ref
        outcome.detail.update({"catalog_id": catalog_id, "pin_source": "module-catalog"})
        if apply and outcome.action == "fetched":
            try:
                proof = verify_fetched_workspace_module(dest, workspace_root, catalog_id, catalog_repository, sha)
            except FetchError as exc:
                try:
                    _remove_failed_workspace_fetch(
                        dest, workspace_root, catalog_id, catalog_repository, sha, outcome.created_identity,
                    )
                    cleanup = "removed-owned-checkout"
                except (FetchError, OSError) as cleanup_exc:
                    exc = FetchError(f"{exc}; cleanup refused or failed: {cleanup_exc}")
                    cleanup = "preserved-checkout"
                outcomes.append(FetchOutcome(
                    comp.ref, "failed", {"error": str(exc), "unresolved": True, "cleanup": cleanup},
                ))
                continue
            outcome.detail["verification"] = proof
            comp.status = "resolved"
            comp.detail["local_path"] = proof["workspace_path"]
            comp.detail["present_locally"] = True
        outcomes.append(outcome)
    return outcomes
