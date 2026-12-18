import hashlib
import subprocess
from pathlib import Path

import pytest

from droiddeck_offline.errors import ConfigError, PatchError
from droiddeck_offline.source import apply_patches, export_upstream, patch_digest

ROOT = Path(__file__).resolve().parents[1]
PATCHES = ROOT / "patches"


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, check=True)
    return result.stdout.strip()


def _fixture_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "origin"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.test")
    _git(repo, "config", "user.name", "Test")
    (repo / "hello.txt").write_text("hello\n", encoding="utf-8")
    (repo / "sub").mkdir()
    (repo / "sub" / "file.txt").write_text("one\ntwo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    return repo, _git(repo, "rev-parse", "HEAD")


def test_export_upstream_extracts_exact_commit_and_patch_applies(tmp_path: Path) -> None:
    origin, commit = _fixture_repo(tmp_path)
    work = tmp_path / "work"
    cache = tmp_path / "cache"
    exported = export_upstream(
        "local/fixture",
        commit,
        work,
        cache,
        repo_url=f"file://{origin}",
    )
    assert exported.commit == commit
    assert (work / "hello.txt").read_text(encoding="utf-8") == "hello\n"
    assert (work / ".git").is_dir()
    assert _git(work, "rev-parse", "HEAD") == commit

    patches = tmp_path / "patches"
    patches.mkdir()
    (patches / "0001-change.patch").write_text(
        """diff --git a/hello.txt b/hello.txt
--- a/hello.txt
+++ b/hello.txt
@@ -1 +1 @@
-hello
+hello offline
diff --git a/new.txt b/new.txt
new file mode 100644
--- /dev/null
+++ b/new.txt
@@ -0,0 +1 @@
+new file
""",
        encoding="utf-8",
    )
    apply_patches(work, patches)
    assert (work / "hello.txt").read_text(encoding="utf-8") == "hello offline\n"
    assert (work / "new.txt").read_text(encoding="utf-8") == "new file\n"
    # Applying again fails instead of silently doing nothing.
    with pytest.raises(PatchError):
        apply_patches(work, patches)


def test_export_rejects_bad_commit_and_existing_destination(tmp_path: Path) -> None:
    origin, commit = _fixture_repo(tmp_path)
    with pytest.raises(ConfigError):
        export_upstream("local/fixture", "main", tmp_path / "w", tmp_path / "c", repo_url=f"file://{origin}")
    dest = tmp_path / "w"
    dest.mkdir()
    (dest / "keep").write_text("x", encoding="utf-8")
    with pytest.raises(ConfigError):
        export_upstream("local/fixture", commit, dest, tmp_path / "c", repo_url=f"file://{origin}")


def test_patch_series_is_ordered_and_hashed() -> None:
    digest = patch_digest(PATCHES)
    assert len(digest) == 64
    names = sorted(p.name for p in PATCHES.glob("*.patch"))
    assert names[0].startswith("0001-")
    assert names[-1].startswith("0006-")
    combined = b"".join((PATCHES / name).read_bytes() for name in names)
    assert digest == hashlib.sha256(combined).hexdigest()
    assert b"OFFLINE_BUILD" in combined
    assert b"DD_OFFLINE_STEAM_DIR" in combined
    assert b"disabled in this offline build" in combined
    assert b"fetchRelease(this)" in combined


def test_patch_files_reject_unsafe_paths(tmp_path: Path) -> None:
    patches = tmp_path / "patches"
    patches.mkdir()
    (patches / "0001-evil.patch").write_text(
        "diff --git a/../../etc/passwd b/../../etc/passwd\n--- a/../../etc/passwd\n+++ b/../../etc/passwd\n",
        encoding="utf-8",
    )
    target = tmp_path / "tree"
    target.mkdir()
    with pytest.raises(PatchError):
        apply_patches(target, patches)
