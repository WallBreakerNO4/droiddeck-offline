"""Command line interface for the offline DroidDeck pipeline."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .apk import find_build_tools, inspect_apk
from .assets import stage_offline_bundle
from .builder import BuildRequest, build_apk, build_env
from .catalog import (
    parse_catalog,
    parse_verification_state,
    plan_watch,
    record_verification_success,
    resolve_manual_pr,
    utc_day,
    verification_release_entries,
)
from .config import load_channels, load_pin
from .errors import ConfigError, OfflineError, ReleaseError
from .fetch import ResourceStore, fetch_resources
from .models import BuildMetadata, Catalog, Channel, ChannelConfig, ManualPr, Pin, ReleaseRef
from .release import (
    ReleaseTarget,
    list_releases,
    make_release_metadata,
    plan_retention,
    prune_releases,
    publish_release,
    target_from_env,
    watch_release_entries,
    write_release_materials,
)
from .signing import SigningSecrets, sign_apk
from .source import apply_patches, export_upstream, patch_digest

_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_SAFE_TAG = re.compile(r"^[A-Za-z0-9._-]+$")


def project_root() -> Path:
    configured = os.environ.get("DROIDDECK_OFFLINE_ROOT")
    if configured:
        return Path(configured).expanduser().resolve()
    cwd = Path.cwd().resolve()
    if (cwd / "config" / "pinned.json").is_file():
        return cwd
    package_root = Path(__file__).resolve().parents[2]
    if (package_root / "config" / "pinned.json").is_file():
        return package_root
    return cwd


def default_cache_dir() -> Path:
    value = os.environ.get("DROIDDECK_OFFLINE_CACHE")
    return Path(value).expanduser() if value else Path.home() / ".cache" / "droiddeck-offline"


def _outside_repo(path: Path, root: Path, label: str) -> Path:
    resolved = path.expanduser().resolve()
    repo = root.resolve()
    if resolved == repo or resolved.is_relative_to(repo):
        raise ConfigError(f"{label} must be outside the source repository: {resolved}")
    return resolved


def _configs(root: Path) -> tuple[Pin, dict[Channel, ChannelConfig]]:
    config = root / "config"
    return load_pin(config / "pinned.json"), load_channels(config / "channels.json")


def _gh_api(token: str) -> Callable[[str], Any]:
    def api(path: str) -> Any:
        env = dict(os.environ)
        env["GH_TOKEN"] = token
        env.pop("GITHUB_TOKEN", None)
        result = subprocess.run(["gh", "api", path], text=True, capture_output=True, env=env)
        if result.returncode != 0:
            raise ReleaseError(result.stderr.strip()[:400] or f"gh api {path} failed")
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise ReleaseError(f"invalid JSON from gh api {path}: {exc}") from exc

    return api


def _gh_run(token: str) -> Callable[..., subprocess.CompletedProcess[str]]:
    def run(command: list[str], *, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        prepared = dict(env)
        prepared["GH_TOKEN"] = token
        prepared.pop("GITHUB_TOKEN", None)
        return subprocess.run(command, text=True, capture_output=True, env=prepared)

    return run


def _fetch_text(url: str, dest: Path | None = None) -> str:
    if dest is not None and dest.is_file():
        return dest.read_text(encoding="utf-8")
    local = Path(url)
    if local.is_file():
        return local.read_text(encoding="utf-8")
    result = subprocess.run(
        ["curl", "-4", "-fsSL", "--http1.1", "--retry", "5", "--retry-all-errors", "--retry-delay", "2", url],
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        raise ConfigError(f"cannot download {url}: {result.stderr.strip()[:300]}")
    if dest is not None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(result.stdout, encoding="utf-8")
    return result.stdout


def cmd_verify_config(args: argparse.Namespace) -> int:
    root = project_root()
    pin, channels = _configs(root)
    from .source import patch_files

    patches = patch_files(root / "patches")
    summary = {
        "upstream": {
            "tag": pin.upstream.tag,
            "version": pin.upstream.version,
            "version_code": pin.upstream.version_code,
            "commit": pin.upstream.commit,
        },
        "stable_package": channels[Channel.STABLE].package,
        "preview_package": channels[Channel.PREVIEW].package,
        "tests_package": channels[Channel.TESTS].package,
        "patches": [p.name for p in patches],
        "patch_digest": patch_digest(root / "patches"),
        "rootfs": pin.rootfs.version,
        "proton": pin.proton.version,
        "steam": {"channel": pin.steam.channel, "version": pin.steam.version, "parts": len(pin.steam.parts)},
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def cmd_fetch(args: argparse.Namespace) -> int:
    root = project_root()
    pin, _ = _configs(root)
    cache = _outside_repo(Path(args.cache_dir) if args.cache_dir else default_cache_dir(), root, "cache directory")
    store = ResourceStore(cache, repo_root=root)
    fetched = fetch_resources(pin, store, progress=lambda message: print(message, file=sys.stderr))
    print(
        json.dumps(
            {
                "cache": str(cache),
                "rootfs": str(fetched.rootfs),
                "proton": str(fetched.proton),
                "packs": {key: str(value) for key, value in fetched.packs.items()},
                "steam_parts": len(fetched.steam_parts),
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _prepare_tree(
    root: Path,
    pin: Pin,
    work: Path,
    cache: Path,
    *,
    commit: str,
    ref: str | None,
    repo_url: str | None,
    force: bool,
) -> tuple[Path, list[str]]:
    source = work / "source"
    if source.exists():
        if not force:
            raise ConfigError(f"work tree already exists: {source} (pass --force to replace it)")
        shutil.rmtree(source)
    export_upstream(pin.upstream.repo, commit, source, cache, repo_url=repo_url, ref=ref)
    applied = apply_patches(source, root / "patches")
    return source, applied


def cmd_export(args: argparse.Namespace) -> int:
    root = project_root()
    pin, _ = _configs(root)
    work = _outside_repo(Path(args.work_dir), root, "work directory")
    cache = _outside_repo(Path(args.cache_dir) if args.cache_dir else default_cache_dir(), root, "cache directory")
    source, applied = _prepare_tree(
        root, pin, work, cache,
        commit=args.commit or pin.upstream.commit,
        ref=args.ref,
        repo_url=args.repo_url,
        force=args.force,
    )
    print(json.dumps({"tree": str(source), "applied": applied, "commit": args.commit or pin.upstream.commit}, indent=2))
    return 0


def _default_release_tag(cfg: ChannelConfig, channel: Channel, version: str, commit: str, pr: int) -> str:
    if channel is Channel.STABLE:
        return f"{cfg.tag_prefix}{version}-{commit[:12]}"
    if channel is Channel.PREVIEW:
        today = datetime.now(timezone.utc).strftime("%Y%m%d")
        return f"{cfg.tag_prefix}{today}-{commit[:12]}"
    if pr <= 0:
        raise ConfigError("tests builds require --pr")
    return f"{cfg.tag_prefix}pr{pr}-{commit[:12]}"


def _build_metadata(
    pin: Pin,
    channel: Channel,
    cfg: ChannelConfig,
    *,
    package: str,
    commit: str,
    version: str,
    version_code: int,
    upstream_tag: str,
    tag: str | None,
    pr: int,
) -> BuildMetadata:
    if not _SHA40.fullmatch(commit):
        raise ConfigError(f"source commit must be a 40-char lowercase SHA: {commit!r}")
    release_tag = tag or _default_release_tag(cfg, channel, version, commit, pr)
    if not _SAFE_TAG.fullmatch(release_tag):
        raise ConfigError(f"invalid release tag: {release_tag!r}")
    return BuildMetadata(
        channel=channel,
        package=package,
        commit=commit,
        tag=release_tag,
        version=version,
        version_code=version_code,
        upstream_tag=upstream_tag,
        pr=pr,
    )


def cmd_build(args: argparse.Namespace) -> int:
    root = project_root()
    pin, channels = _configs(root)
    channel = Channel(args.channel)
    cfg = channels[channel]
    package = args.package or cfg.package
    commit = args.commit or pin.upstream.commit
    version = args.version or pin.upstream.version
    version_code = args.version_code if args.version_code is not None else pin.upstream.version_code
    pr = args.pr or 0
    upstream_tag = args.upstream_tag or (
        f"pr-{pr}" if channel is Channel.TESTS and pr else (version if args.version or channel is Channel.STABLE else pin.upstream.tag)
    )
    metadata = _build_metadata(
        pin,
        channel,
        cfg,
        package=package,
        commit=commit,
        version=version,
        version_code=version_code,
        upstream_tag=upstream_tag,
        tag=args.tag,
        pr=pr,
    )
    work = _outside_repo(Path(args.work_dir), root, "work directory")
    cache = _outside_repo(Path(args.cache_dir) if args.cache_dir else default_cache_dir(), root, "cache directory")
    out_dir = _outside_repo(Path(args.out_dir) if args.out_dir else work / "out", root, "output directory")
    work.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    store = ResourceStore(cache, repo_root=root)
    fetched = fetch_resources(pin, store, progress=lambda message: print(message, file=sys.stderr))
    source, applied = _prepare_tree(
        root, pin, work, cache, commit=commit, ref=args.ref, repo_url=args.repo_url, force=args.force
    )
    staged = stage_offline_bundle(source, pin, fetched, channel, package, metadata=metadata)
    request = BuildRequest(
        channel=channel.value,
        package=package,
        commit=commit,
        tag=metadata.tag,
        version=metadata.version,
        version_code=metadata.version_code,
        pr=pr,
        upstream_tag=metadata.upstream_tag,
    )
    if args.skip_build:
        if not args.apk:
            raise ConfigError("--skip-build requires --apk")
        apk = Path(args.apk).expanduser().resolve()
    else:
        command = shlex.split(args.build_command) if args.build_command else ["bash", "tools/build_local.sh"]
        env = build_env(request)
        result = build_apk(source, command, env=env, log_path=work / "build.log")
        apk = result.apk
    report = inspect_apk(
        apk,
        expected_package=package,
        require_signed=False,
        pin=pin,
        channel=channel,
        expected_version=metadata.version,
        expected_version_code=metadata.version_code,
        expected_commit=metadata.commit,
        expected_tag=metadata.tag,
        expected_upstream_tag=metadata.upstream_tag,
        expected_pr=metadata.pr,
    )
    bundle = {
        "schema": 1,
        "channel": channel.value,
        "package": package,
        "commit": commit,
        "tag": metadata.tag,
        "upstream_tag": metadata.upstream_tag,
        "applied_patches": applied,
        "patch_digest": patch_digest(root / "patches"),
        "offline_manifest_sha256": report.manifest_sha256,
        "apk": str(apk),
        "apk_sha256": report.apk_sha256,
        "apk_size": report.apk_size,
        "version_code": report.version_code,
        "version_name": report.version_name,
        "resources": {
            "rootfs": pin.rootfs.version,
            "proton": pin.proton.version,
            "steam": pin.steam.version,
            "steam_channel": pin.steam.channel,
            "proot_pack": pin.packs["proot"].sha256,
            "directaudio_pack": pin.packs["directaudio"].sha256,
        },
        "staged_files": list(staged.files),
    }
    (out_dir / "build-meta.json").write_text(json.dumps(bundle, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(bundle, indent=2, sort_keys=True))
    return 0


def cmd_stage(args: argparse.Namespace) -> int:
    root = project_root()
    pin, channels = _configs(root)
    channel = Channel(args.channel)
    cfg = channels[channel]
    package = args.package or cfg.package
    commit = args.commit or pin.upstream.commit
    version = args.version or pin.upstream.version
    version_code = args.version_code if args.version_code is not None else pin.upstream.version_code
    pr = args.pr or 0
    upstream_tag = args.upstream_tag or (
        f"pr-{pr}" if channel is Channel.TESTS and pr else (version if args.version or channel is Channel.STABLE else pin.upstream.tag)
    )
    metadata = _build_metadata(
        pin,
        channel,
        cfg,
        package=package,
        commit=commit,
        version=version,
        version_code=version_code,
        upstream_tag=upstream_tag,
        tag=args.tag,
        pr=pr,
    )
    tree = Path(args.source_tree).expanduser().resolve()
    if not (tree / "app" / "build.gradle").is_file():
        raise ConfigError(f"not an upstream source tree: {tree}")
    if not (tree / "app/src/main/java/com/droiddeck/launcher/offline/OfflineBundle.kt").is_file():
        raise ConfigError("source tree is missing the offline patches; run export first")
    cache = _outside_repo(Path(args.cache_dir) if args.cache_dir else default_cache_dir(), root, "cache directory")
    store = ResourceStore(cache, repo_root=root)
    fetched = fetch_resources(pin, store, progress=lambda message: print(message, file=sys.stderr))
    staged = stage_offline_bundle(tree, pin, fetched, channel, package, metadata=metadata)
    print(
        json.dumps(
            {
                "tree": str(tree),
                "channel": channel.value,
                "package": package,
                "tag": metadata.tag,
                "upstream_tag": metadata.upstream_tag,
                "version": metadata.version,
                "version_code": metadata.version_code,
                "commit": metadata.commit,
                "manifest_sha256": staged.manifest_sha256,
                "files": list(staged.files),
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    root = project_root()
    pin, channels = _configs(root)
    channel = Channel(args.channel)
    package = args.package or channels[channel].package
    report = inspect_apk(
        Path(args.apk).expanduser().resolve(),
        expected_package=package,
        expected_signer_sha256=args.signer_sha256,
        require_signed=args.require_signed,
        tools=Path(args.build_tools) if args.build_tools else None,
        pin=pin,
        channel=channel,
        expected_version=args.version,
        expected_version_code=args.version_code,
        expected_commit=args.commit,
        expected_tag=args.tag,
        expected_upstream_tag=args.upstream_tag,
        expected_pr=args.pr,
    )
    print(
        json.dumps(
            {
                "package": report.package_name,
                "version_code": report.version_code,
                "version_name": report.version_name,
                "commit": args.commit or pin.upstream.commit,
                "tag": args.tag or pin.upstream.tag,
                "signer_sha256": list(report.signer_sha256),
                "manifest_sha256": report.manifest_sha256,
                "apk_sha256": report.apk_sha256,
                "apk_size": report.apk_size,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _target() -> ReleaseTarget:
    return target_from_env(os.environ)


def cmd_sign(args: argparse.Namespace) -> int:
    root = project_root()
    pin, channels = _configs(root)
    channel = Channel(args.channel)
    cfg = channels[channel]
    package = args.package or cfg.package
    apk_in = Path(args.apk_in).expanduser().resolve()
    apk_out = Path(args.apk_out).expanduser().resolve()
    # Inspect against trusted configuration and planned metadata before any secret or key is loaded.
    before = inspect_apk(
        apk_in,
        expected_package=package,
        require_signed=False,
        pin=pin,
        channel=channel,
        expected_version=args.version,
        expected_version_code=args.version_code,
        expected_commit=args.commit,
        expected_tag=args.tag,
        expected_upstream_tag=args.upstream_tag,
        expected_pr=args.pr,
    )
    if before.signer_sha256:
        raise ReleaseError("input APK is already signed")
    secrets = SigningSecrets.from_env(cfg.signing_secret_prefix)
    tools = find_build_tools(Path(args.build_tools) if args.build_tools else None)
    result = sign_apk(
        apk_in,
        apk_out,
        secrets,
        tools,
        expected_package=package,
        expected_signer_sha256=args.expected_signer_sha256,
    )
    after = inspect_apk(
        apk_out,
        expected_package=package,
        expected_signer_sha256=result.signer_sha256,
        require_signed=True,
        tools=tools,
        pin=pin,
        channel=channel,
        expected_version=args.version,
        expected_version_code=args.version_code,
        expected_commit=args.commit,
        expected_tag=args.tag,
        expected_upstream_tag=args.upstream_tag,
        expected_pr=args.pr,
    )
    print(
        json.dumps(
            {
                "channel": channel.value,
                "apk": str(apk_out),
                "signer_sha256": result.signer_sha256,
                "apk_sha256": result.apk_sha256,
                "apk_size": result.size,
                "manifest_sha256": after.manifest_sha256,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    root = project_root()
    pin, channels = _configs(root)
    channel = Channel(args.channel)
    cfg = channels[channel]
    apk = Path(args.apk).expanduser().resolve()
    upstream_tag = args.upstream_tag or pin.upstream.tag
    if args.allow_unsigned and args.signer_sha256:
        raise ConfigError("--allow-unsigned and --signer-sha256 are mutually exclusive")
    if not args.allow_unsigned and not args.signer_sha256:
        raise ConfigError("signed publishing requires --signer-sha256; use --allow-unsigned for an unsigned prerelease")
    report = inspect_apk(
        apk,
        expected_package=cfg.package,
        expected_signer_sha256=args.signer_sha256,
        require_signed=not args.allow_unsigned,
        pin=pin,
        channel=channel,
        expected_version=args.version,
        expected_version_code=args.version_code,
        expected_commit=args.commit,
        expected_tag=args.tag,
        expected_upstream_tag=upstream_tag,
        expected_pr=args.pr or 0,
    )
    target = _target()
    api = _gh_api(target.token)
    runner = _gh_run(target.token)
    if args.allow_unsigned and report.signer_sha256:
        raise ReleaseError("unsigned prerelease publishing requires an unsigned APK")
    signer = report.signer_sha256[0] if report.signer_sha256 else None
    meta = make_release_metadata(
        channel=channel,
        package=cfg.package,
        commit=args.commit,
        tag=args.tag,
        upstream_tag=upstream_tag,
        upstream_version=args.upstream_version or report.version_name,
        version=report.version_name,
        version_code=report.version_code,
        pr=args.pr or 0,
        apk_sha256=report.apk_sha256,
        apk_size=report.apk_size,
        signer_sha256=signer,
        manifest_sha256=report.manifest_sha256,
        resources={
            "rootfs": pin.rootfs.version,
            "proton": pin.proton.version,
            "steam": pin.steam.version,
            "steam_channel": pin.steam.channel,
        },
    )
    out_dir = Path(args.out_dir).expanduser().resolve()
    if out_dir.is_relative_to(root):
        raise ConfigError("publish output directory must be outside the source repository")
    meta_path, notes_path, sums_path = write_release_materials(out_dir, apk, meta)
    title = args.title or f"DroidDeck Offline {channel.value} {report.version_name}"
    if signer is None and "unsigned" not in title.lower():
        title += " [unsigned prerelease]"
    publish_release(
        target,
        tag=args.tag,
        title=title,
        notes_file=notes_path,
        files=[apk, meta_path, sums_path],
        channel=channel,
        api=api,
        runner=runner,
        signer_sha256=signer,
        unsigned=signer is None,
    )
    deleted = prune_releases(target, channels, api=api, runner=runner)
    print(
        json.dumps(
            {
                "release": f"https://github.com/{target.repo}/releases/tag/{args.tag}",
                "tag": args.tag,
                "apk_sha256": report.apk_sha256,
                "signed": signer is not None,
                "signer_sha256": signer,
                "pruned": deleted,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    root = project_root()
    _, channels = _configs(root)
    target = _target()
    api = _gh_api(target.token)
    if args.dry_run:
        doomed = plan_retention(list_releases(target.repo, api=api), channels)
    else:
        doomed = prune_releases(target, channels, api=api, runner=_gh_run(target.token))
    print(json.dumps({"deleted": doomed, "repo": target.repo}, indent=2, sort_keys=True))
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    root = project_root()
    pin, channels = _configs(root)
    if args.stable and args.pr:
        raise ConfigError("--stable and --pr are mutually exclusive")
    if args.stable:
        catalog = Catalog(
            stable=ReleaseRef(
                commit=pin.upstream.commit,
                tag=pin.upstream.tag,
                version=pin.upstream.version,
                version_code=pin.upstream.version_code,
                title=f"DroidDeck {pin.upstream.version}",
            ),
            preview=None,
            generated_at=0,
        )
    else:
        catalog = parse_catalog(_fetch_text(args.catalog_file or pin.upstream.catalog_url))
    manual: ManualPr | None = None
    verified: list[dict[str, str]] = []
    if args.verified_file:
        try:
            text = Path(args.verified_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"cannot read verification state file {args.verified_file}: {exc}") from exc
        verified = verification_release_entries(parse_verification_state(text))
    local = args.releases_file is not None
    if local:
        releases = json.loads(Path(args.releases_file).read_text(encoding="utf-8"))
        if not isinstance(releases, list):
            raise ConfigError("releases file must contain a JSON list")
        existing = watch_release_entries(releases) + verified
    else:
        target = _target()
        api = _gh_api(target.token)
        releases = list_releases(target.repo, api=api)
        existing = watch_release_entries(releases) + verified
        if args.pr:
            pr_data = api(f"repos/Droid-Deck/DroidDeck/pulls/{args.pr}")
            if not isinstance(pr_data, dict) or pr_data.get("state") != "open":
                raise ConfigError(f"pull request #{args.pr} is not open")
            manual = resolve_manual_pr(args.pr, api=lambda path: pr_data)
    if local and args.pr:
        manual = ManualPr(number=args.pr, commit=args.pr_commit or "", title=f"PR #{args.pr}")
        if len(manual.commit) != 40:
            raise ConfigError("--pr-commit is required with --pr in local watch mode")
    now = utc_day(args.now) if args.now else int(__import__("time").time())
    actions = plan_watch(catalog=catalog, pin=pin, channels=channels, existing=existing, now=now, pr=manual)
    print(
        json.dumps(
            [
                {
                    "channel": action.channel.value,
                    "commit": action.commit,
                    "tag": action.tag,
                    "package": action.package,
                    "version": action.version,
                    "upstream_tag": action.upstream_tag or action.version,
                    "upstream_version": action.version,
                    "version_code": action.version_code,
                    "pr": action.pr,
                    "title": action.title,
                    "reason": action.reason,
                    "environment": channels[action.channel].environment,
                    "manual_approval": channels[action.channel].manual_approval,
                }
                for action in actions
            ],
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def cmd_record_verified(args: argparse.Namespace) -> int:
    path = Path(args.file).expanduser()
    verified_at = args.verified_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    changed = record_verification_success(
        path,
        channel=Channel(args.channel),
        tag=args.tag,
        commit=args.commit,
        verified_at=verified_at,
    )
    print(
        json.dumps(
            {
                "file": str(path),
                "channel": args.channel,
                "tag": args.tag,
                "commit": args.commit,
                "changed": changed,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ddoffline", description="DroidDeck offline APK pipeline")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("verify-config").set_defaults(func=cmd_verify_config)
    fetch = sub.add_parser("fetch")
    fetch.add_argument("--cache-dir")
    fetch.set_defaults(func=cmd_fetch)

    export = sub.add_parser("export")
    export.add_argument("--work-dir", required=True)
    export.add_argument("--cache-dir")
    export.add_argument("--commit")
    export.add_argument("--ref")
    export.add_argument("--repo-url")
    export.add_argument("--force", action="store_true")
    export.set_defaults(func=cmd_export)

    build = sub.add_parser("build")
    build.add_argument("--channel", choices=[c.value for c in Channel], default="stable")
    build.add_argument("--package")
    build.add_argument("--commit")
    build.add_argument("--ref")
    build.add_argument("--repo-url")
    build.add_argument("--version")
    build.add_argument("--version-code", type=int)
    build.add_argument("--tag")
    build.add_argument("--upstream-tag")
    build.add_argument("--pr", type=int, default=0)
    build.add_argument("--work-dir", required=True)
    build.add_argument("--cache-dir")
    build.add_argument("--out-dir")
    build.add_argument("--build-command")
    build.add_argument("--skip-build", action="store_true")
    build.add_argument("--apk")
    build.add_argument("--force", action="store_true")
    build.set_defaults(func=cmd_build)

    stage = sub.add_parser("stage")
    stage.add_argument("--source-tree", required=True)
    stage.add_argument("--cache-dir")
    stage.add_argument("--channel", choices=[c.value for c in Channel], default="stable")
    stage.add_argument("--package")
    stage.add_argument("--commit")
    stage.add_argument("--tag")
    stage.add_argument("--upstream-tag")
    stage.add_argument("--version")
    stage.add_argument("--version-code", type=int)
    stage.add_argument("--pr", type=int, default=0)
    stage.set_defaults(func=cmd_stage)

    inspect = sub.add_parser("inspect")
    inspect.add_argument("--apk", required=True)
    inspect.add_argument("--channel", choices=[c.value for c in Channel], default="stable")
    inspect.add_argument("--package")
    inspect.add_argument("--signer-sha256")
    inspect.add_argument("--require-signed", action="store_true")
    inspect.add_argument("--build-tools")
    inspect.add_argument("--commit")
    inspect.add_argument("--tag")
    inspect.add_argument("--upstream-tag")
    inspect.add_argument("--version")
    inspect.add_argument("--version-code", type=int)
    inspect.add_argument("--pr", type=int, default=0)
    inspect.set_defaults(func=cmd_inspect)

    sign = sub.add_parser("sign")
    sign.add_argument("--channel", choices=[c.value for c in Channel], required=True)
    sign.add_argument("--apk-in", required=True)
    sign.add_argument("--apk-out", required=True)
    sign.add_argument("--package")
    sign.add_argument("--expected-signer-sha256")
    sign.add_argument("--build-tools")
    sign.add_argument("--allow-resign", action="store_true")
    sign.add_argument("--commit")
    sign.add_argument("--tag")
    sign.add_argument("--upstream-tag")
    sign.add_argument("--version")
    sign.add_argument("--version-code", type=int)
    sign.add_argument("--pr", type=int, default=0)
    sign.set_defaults(func=cmd_sign)

    publish = sub.add_parser("publish")
    publish.add_argument("--channel", choices=[c.value for c in Channel], required=True)
    publish.add_argument("--apk", required=True)
    publish.add_argument("--tag", required=True)
    publish.add_argument("--title")
    publish.add_argument("--commit", required=True)
    publish.add_argument("--upstream-tag")
    publish.add_argument("--upstream-version")
    publish.add_argument("--version")
    publish.add_argument("--version-code", type=int)
    publish.add_argument("--pr", type=int, default=0)
    publish.add_argument("--signer-sha256")
    publish.add_argument("--allow-unsigned", action="store_true", help="publish a validated unsigned APK as a prerelease")
    publish.add_argument("--out-dir", required=True)
    publish.set_defaults(func=cmd_publish)

    prune = sub.add_parser("prune")
    prune.add_argument("--dry-run", action="store_true")
    prune.set_defaults(func=cmd_prune)

    watch = sub.add_parser("watch")
    watch.add_argument("--stable", action="store_true", help="plan only the stable build pinned in config/pinned.json")
    watch.add_argument("--pr", type=int, default=0)
    watch.add_argument("--now")
    watch.add_argument("--catalog-file")
    watch.add_argument("--releases-file")
    watch.add_argument("--verified-file", help="JSON record of versions already verified by scheduled runs")
    watch.add_argument("--pr-commit")
    watch.set_defaults(func=cmd_watch)

    record = sub.add_parser("record-verified")
    record.add_argument("--file", required=True)
    record.add_argument("--channel", choices=[c.value for c in Channel], required=True)
    record.add_argument("--tag", required=True)
    record.add_argument("--commit", required=True)
    record.add_argument("--verified-at")
    record.set_defaults(func=cmd_record_verified)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    except OfflineError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
