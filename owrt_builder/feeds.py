"""Deterministic feed preparation used while building a source snapshot.

The function in this module is synchronous by design.  A Web endpoint or
scheduled worker can run it in a background task and forward ``status`` events
without sharing an event loop with git or make.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Callable, Mapping, Sequence

from .sources import StatusCallback, _emit


class FeedError(RuntimeError):
    """A feed could not be prepared in the staging source."""


@dataclass(frozen=True)
class FeedSpec:
    name: str
    url: str
    destination: str
    branch: str | None = None
    depth: int | None = 1
    source_subdir: str | None = None
    clone_destination: str | None = None
    commit: str | None = None
    exclude_subdirs: tuple[str, ...] = ()


@dataclass(frozen=True)
class GoCompatibilityReport:
    """The Go toolchain and module requirements found in a source tree."""

    toolchain: tuple[int, int, int] | None
    modules: Mapping[str, tuple[int, int, int]]


# Go package sources are not downloaded while an immutable source snapshot is
# prepared.  When a module manifest is already present in a feed, however, it
# is cheap and useful to reject an incompatible toolchain before publishing
# the snapshot.  Restrict the scan to directories with an OpenWrt Go package
# Makefile; this avoids treating unrelated repository tooling as a build
# dependency.
GO_TOOLCHAIN_MAKEFILE = Path("feeds/packages/lang/golang/golang/Makefile")
GO_PACKAGE_ROOTS: tuple[Path, ...] = (Path("package"), Path("feeds/packages"))
_GO_PACKAGE_MARKER = re.compile(
    r"(?m)^\s*(?:GO_PKG\s*[:?+]?=|PKG_BUILD_DEPENDS\s*[:?+]?=.*\bgolang/host\b)"
)
_GO_VERSION_ASSIGNMENT = re.compile(
    r"(?m)^\s*GO_VERSION_(MAJOR_MINOR|PATCH)\s*[:?+]?=\s*([^#\s]*)"
)
_GO_DIRECTIVE = re.compile(r"^\s*go\s+([0-9]+(?:\.[0-9]+){1,2})(?:\s+//.*)?\s*$")
_GO_SCAN_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".github",
        "vendor",
        "test",
        "tests",
        "testdata",
        "example",
        "examples",
        "fixtures",
        "node_modules",
        "build_dir",
        "staging_dir",
        "tmp",
        "dl",
    }
)


# These are the repositories used by the source snapshot preparer.  A feed
# without an explicit branch follows the repository's default branch; the
# resulting HEAD is recorded when the source snapshot is published.  The two
# OpenWrt package feeds use ``source_subdir`` so only the selected official
# package directory is installed into the source tree.  A reviewed commit
# overrides the moving branch for packages incompatible with the release's
# toolchain; all other feeds continue following their configured branch.
FEED_SPECS: tuple[FeedSpec, ...] = (
    FeedSpec("kenzo", "https://github.com/kenzok8/openwrt-packages.git", "package/kenzo"),
    FeedSpec("rtp2httpd", "https://github.com/stackia/rtp2httpd.git", "package/rtp2httpd"),
    FeedSpec(
        "streamrelay",
        "https://github.com/codercaizh/streamrelay-openwrt.git",
        "package/streamrelay",
        commit="8c91b73ef5546a33287805a3f774c3205de299cd",
        # This independent SDK recipe re-registers the same packages but
        # expects CI-generated files absent from an in-tree firmware build.
        exclude_subdirs=("openwrt",),
    ),
    FeedSpec(
        "cloudflarespeedtest",
        "https://github.com/stevenjoezhang/luci-app-cloudflarespeedtest.git",
        "package/luci-app-cloudflarespeedtest",
    ),
    FeedSpec(
        "passwall-packages",
        "https://github.com/Openwrt-Passwall/openwrt-passwall-packages.git",
        "package/passwall-packages",
    ),
    FeedSpec(
        "passwall-luci",
        "https://github.com/Openwrt-Passwall/openwrt-passwall.git",
        "package/passwall-luci",
    ),
    # Official Nikki v1.27.0, shipping stable Mihomo v1.19.35.
    FeedSpec(
        "nikki-upstream",
        "https://github.com/nikkinikki-org/OpenWrt-nikki.git",
        "package/nikki-upstream",
        commit="2f47af550bc2562f103b4966f494e456b0e0b931",
    ),
    # Use dae's official OpenWrt service and LuCI. Select the official ARM64
    # binary below so the flash image does not need either optional Geo DB.
    FeedSpec(
        "dae-universe-core",
        "https://github.com/daeuniverse/openwrt-packages.git",
        "feeds/packages/net/dae",
        source_subdir="dae",
        clone_destination="staging/upstream/dae-core",
        commit="2feceaca37f9f54754a95a574a86220f508854ac",
    ),
    FeedSpec(
        "dae-universe-luci",
        "https://github.com/daeuniverse/openwrt-packages.git",
        "feeds/luci/applications/luci-app-dae",
        source_subdir="luci-app-dae",
        clone_destination="staging/upstream/dae-luci",
        commit="2feceaca37f9f54754a95a574a86220f508854ac",
    ),
    FeedSpec(
        "dae-universe-luci-lib",
        "https://github.com/daeuniverse/openwrt-packages.git",
        "feeds/luci/libs/luci-lib-daeuniverse",
        source_subdir="luci-lib-daeuniverse",
        clone_destination="staging/upstream/dae-luci-lib",
        commit="2feceaca37f9f54754a95a574a86220f508854ac",
    ),
    # Restore the original builder's Go upgrade path.  This branch follows
    # current Go 1.27 patches instead of ImmortalWrt 25.12's Go 1.26 default.
    FeedSpec(
        "golang",
        "https://github.com/sbwml/packages_lang_golang.git",
        "feeds/packages/lang/golang",
        branch="27.x",
    ),
    # Plugins come from their actual upstream maintainers, rather than
    # bundled copies in ImmortalWrt or the catch-all community package feed.
    FeedSpec(
        "lucky-upstream",
        "https://github.com/gdy666/luci-app-lucky.git",
        "package/lucky-upstream",
        branch="main",
    ),
    FeedSpec(
        "pushbot-upstream",
        "https://github.com/zzsj0928/luci-app-pushbot.git",
        "package/luci-app-pushbot",
        branch="master",
    ),
    FeedSpec(
        "frp-upstream",
        "https://github.com/openwrt/packages.git",
        "feeds/packages/net/frp",
        branch="master",
        depth=1,
        source_subdir="net/frp",
        clone_destination="staging/upstream/frp-packages",
    ),
    FeedSpec(
        "frpc-luci-upstream",
        "https://github.com/openwrt/luci.git",
        "feeds/luci/applications/luci-app-frpc",
        branch="master",
        depth=1,
        source_subdir="applications/luci-app-frpc",
        clone_destination="staging/upstream/frpc-luci",
    ),
    FeedSpec(
        "openwrt-packages-tailscale",
        "https://github.com/openwrt/packages.git",
        "feeds/packages/net/tailscale",
        branch="master",
        depth=1,
        source_subdir="net/tailscale",
        clone_destination="staging/upstream/openwrt-packages",
    ),
    FeedSpec(
        "openwrt-luci-tailscale-community",
        "https://github.com/openwrt/luci.git",
        "feeds/luci/applications/luci-app-tailscale-community",
        branch="master",
        depth=1,
        source_subdir="applications/luci-app-tailscale-community",
        clone_destination="staging/upstream/openwrt-luci",
    ),
)


PASSWALL_CORE_PACKAGES: tuple[str, ...] = (
    "xray-core",
    "v2ray-geodata",
    "sing-box",
    "chinadns-ng",
    "dns2socks",
    "hysteria",
    "ipt2socks",
    "microsocks",
    "naiveproxy",
    "shadowsocks-libev",
    "shadowsocks-rust",
    "shadowsocksr-libev",
    "simple-obfs",
    "tcping",
    "trojan-plus",
    "tuic-client",
    "v2ray-plugin",
    "xray-plugin",
    "geoview",
    "shadow-tls",
)

# These custom repositories are checked out below ``package/`` so that their
# package trees are visible to OpenWrt's package scanner.  Standard feeds can
# also expose older copies of some of these packages.  ``scripts/feeds install``
# creates symlinks for those copies; leaving the links in place makes package
# discovery order dependent and can silently select the standard implementation
# instead of the requested checkout.  The official Tailscale package links are
# intentionally not listed: they are the selected source and must remain.
CUSTOM_PACKAGE_OVERRIDES: Mapping[str, tuple[str, ...]] = {
    "passwall-luci": ("luci-app-passwall",),
    "nikki-upstream": ("nikki", "luci-app-nikki", "mihomo-meta", "mihomo-alpha"),
    "rtp2httpd": ("rtp2httpd", "luci-app-rtp2httpd"),
    # Keep the official ``tailscale`` and ``luci-app-tailscale-community``
    # links.  Only the legacy LuCI app can shadow the current official app.
    "tailscale": ("luci-app-tailscale",),
    "lucky-upstream": ("lucky", "luci-app-lucky"),
    "pushbot-upstream": ("luci-app-pushbot",),
    "frp-upstream": ("frpc", "frps"),
    "frpc-luci-upstream": ("luci-app-frpc",),
}


def _default_run(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    capture_output: bool = True,
    text: bool = True,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(args),
        cwd=str(cwd) if cwd is not None else None,
        capture_output=capture_output,
        text=text,
        check=check,
    )


def _run_git(
    args: Sequence[str], *, cwd: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str:
    run = runner or _default_run
    try:
        result = run(["git", *args], cwd=cwd)
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        raise FeedError(f"git {' '.join(args)} failed: {detail}") from exc
    return (result.stdout or "").strip()


def _run_command(
    args: Sequence[str],
    *,
    cwd: Path,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str:
    run = runner or _default_run
    try:
        result = run(list(args), cwd=cwd)
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        raise FeedError(f"{' '.join(args)} failed: {detail}") from exc
    return (result.stdout or "").strip()


def _safe_destination(root: Path, relative: str) -> Path:
    destination = (root / relative).resolve()
    root_resolved = root.resolve()
    if destination != root_resolved and root_resolved not in destination.parents:
        raise FeedError(f"feed destination escapes source: {relative}")
    return destination


def _feed_source_path(clone_root: Path, relative: str) -> Path:
    """Resolve a checked-out source subdirectory without allowing traversal."""

    source_relative = Path(relative)
    if (
        source_relative.is_absolute()
        or not source_relative.parts
        or any(part in {"", ".", ".."} for part in source_relative.parts)
    ):
        raise FeedError(f"feed source subdirectory is invalid: {relative!r}")
    return _safe_destination(clone_root, relative)


def _clone_feed(
    source_root: Path,
    feed: FeedSpec,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str:
    if feed.commit is not None and not re.fullmatch(r"[0-9a-f]{40}", feed.commit):
        raise FeedError(f"feed {feed.name} commit must be a full lowercase Git SHA")
    clone_destination = _safe_destination(
        source_root, feed.clone_destination or feed.destination
    )
    destination = _safe_destination(source_root, feed.destination)
    if feed.source_subdir and (
        clone_destination == destination
        or clone_destination in destination.parents
        or destination in clone_destination.parents
    ):
        raise FeedError(
            f"feed {feed.name} clone and install destinations must not overlap"
        )
    if feed.source_subdir:
        # Validate the relative path before creating or removing any clone.
        _feed_source_path(clone_destination, feed.source_subdir)
    clone_destination.parent.mkdir(parents=True, exist_ok=True)
    if clone_destination.exists() or clone_destination.is_symlink():
        if clone_destination.is_symlink() or clone_destination.is_file():
            clone_destination.unlink()
        else:
            shutil.rmtree(clone_destination)
    if feed.commit is not None:
        clone_destination.mkdir()
        _run_git(["init", "--quiet"], cwd=clone_destination, runner=runner)
        _run_git(["remote", "add", "origin", feed.url], cwd=clone_destination, runner=runner)
        args = ["fetch", "--depth=1", "--no-tags"]
        if feed.source_subdir:
            args.append("--filter=blob:none")
            _run_git(
                ["sparse-checkout", "set", "--no-cone", feed.source_subdir],
                cwd=clone_destination, runner=runner,
            )
        _run_git([*args, "origin", feed.commit], cwd=clone_destination, runner=runner)
        _run_git(["checkout", "--detach", feed.commit], cwd=clone_destination, runner=runner)
    else:
        args = ["clone", "--single-branch"]
        if feed.depth:
            args.extend(["--depth", str(feed.depth)])
        if feed.branch:
            args.extend(["--branch", feed.branch])
        if feed.source_subdir:
            args.extend(["--filter=blob:none", "--sparse"])
        _run_git([*args, feed.url, str(clone_destination)], runner=runner)
        if feed.source_subdir:
            _run_git(
                ["sparse-checkout", "set", "--no-cone", feed.source_subdir],
                cwd=clone_destination, runner=runner,
            )
    commit = _run_git(["rev-parse", "HEAD"], cwd=clone_destination, runner=runner)
    if not commit or any(ch.isspace() for ch in commit):
        raise FeedError(f"feed {feed.name} did not produce a usable HEAD")
    if feed.commit is not None and commit != feed.commit:
        raise FeedError(f"feed {feed.name} HEAD {commit} does not match {feed.commit}")
    if feed.source_subdir:
        source = _feed_source_path(clone_destination, feed.source_subdir)
        if not source.is_dir() or source.is_symlink():
            raise FeedError(
                f"feed {feed.name} source subdirectory is missing: {feed.source_subdir}"
            )
        if destination.exists() or destination.is_symlink():
            if destination.is_symlink() or destination.is_file():
                destination.unlink()
            else:
                shutil.rmtree(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, destination, symlinks=True)
    for relative in feed.exclude_subdirs:
        excluded = _feed_source_path(destination, relative)
        if excluded.is_dir():
            shutil.rmtree(excluded)
    return commit


def _parse_go_version(raw: str, *, context: str) -> tuple[int, int, int]:
    """Parse a Go version used by a Makefile or a module directive."""

    parts = raw.strip().split(".")
    if len(parts) not in (2, 3) or any(not part.isdigit() for part in parts):
        raise FeedError(f"invalid Go version {raw!r} in {context}")
    values = [int(part) for part in parts]
    if values[0] < 1 or values[1] < 0 or (len(values) == 3 and values[2] < 0):
        raise FeedError(f"invalid Go version {raw!r} in {context}")
    return values[0], values[1], values[2] if len(values) == 3 else 0


def _go_version_text(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


def _go_package_marker(makefile: Path) -> bool:
    try:
        content = makefile.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise FeedError(f"unable to read Go package Makefile: {makefile}: {exc}") from exc
    return bool(_GO_PACKAGE_MARKER.search(content))


def _go_package_directories(source_root: Path) -> tuple[Path, ...]:
    """Find OpenWrt package directories which explicitly use the Go helper."""

    result: list[Path] = []
    seen: set[Path] = set()
    for relative_root in GO_PACKAGE_ROOTS:
        package_root = source_root / relative_root
        if not package_root.is_dir() or package_root.is_symlink():
            continue
        for current, directories, files in os.walk(package_root, topdown=True, followlinks=False):
            current_path = Path(current)
            directories[:] = [
                name
                for name in directories
                if name not in _GO_SCAN_EXCLUDED_DIRS
                and not (current_path / name).is_symlink()
            ]
            if "Makefile" not in files:
                continue
            makefile = current_path / "Makefile"
            if _go_package_marker(makefile):
                resolved = current_path.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    result.append(current_path)
    return tuple(result)


def _go_module_files(source_root: Path) -> tuple[Path, ...]:
    """Return module manifests belonging to the reviewed Go package trees."""

    result: list[Path] = []
    seen: set[Path] = set()
    for package_root in _go_package_directories(source_root):
        for current, directories, files in os.walk(package_root, topdown=True, followlinks=False):
            current_path = Path(current)
            directories[:] = [
                name
                for name in directories
                if name not in _GO_SCAN_EXCLUDED_DIRS
                and not (current_path / name).is_symlink()
            ]
            if "go.mod" not in files:
                continue
            module = current_path / "go.mod"
            if module.is_symlink() or not module.is_file():
                continue
            resolved = module.resolve()
            if resolved not in seen:
                seen.add(resolved)
                result.append(module)
    return tuple(sorted(result, key=lambda path: path.as_posix()))


def _go_toolchain_version(source_root: Path) -> tuple[int, int, int] | None:
    """Read the compiler version declared by the cloned OpenWrt Go feed."""

    makefile = source_root / GO_TOOLCHAIN_MAKEFILE
    if not makefile.is_file() or makefile.is_symlink():
        return None
    try:
        content = makefile.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise FeedError(f"unable to read Go toolchain Makefile: {makefile}: {exc}") from exc
    values = {name: value for name, value in _GO_VERSION_ASSIGNMENT.findall(content)}
    major_minor = values.get("MAJOR_MINOR")
    if major_minor:
        patch = values.get("PATCH", "")
        return _parse_go_version(
            f"{major_minor}.{patch}" if patch else major_minor,
            context=str(makefile.relative_to(source_root)),
        )
    # Official ImmortalWrt 25.12 uses a versioned Go toolchain and declares
    # GO_DEFAULT_VERSION in the sibling golang-values.mk.  Retain support for
    # that format when inspecting trees without the project's Go upgrade.
    values_file = makefile.parent.parent / "golang-values.mk"
    if values_file.is_file():
        content = values_file.read_text(encoding="utf-8", errors="replace")
        match = re.search(r"(?m)^\s*GO_DEFAULT_VERSION\s*[:?+]?=\s*([0-9]+\.[0-9]+(?:\.[0-9]+)?)", content)
        if match:
            return _parse_go_version(match.group(1), context=str(values_file.relative_to(source_root)))
    raise FeedError(f"Go toolchain version not found in {makefile} or {values_file}")


def _go_module_requirement(module: Path) -> tuple[int, int, int] | None:
    try:
        content = module.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise FeedError(f"unable to read Go module manifest: {module}: {exc}") from exc
    for line in content.splitlines():
        match = _GO_DIRECTIVE.match(line)
        if match:
            return _parse_go_version(match.group(1), context=str(module))
    return None


def validate_go_compatibility(
    source_root: str | os.PathLike[str],
    *,
    status: StatusCallback | None = None,
) -> GoCompatibilityReport:
    """Reject prepared Go packages that require a newer compiler.

    Only ``go.mod`` files below OpenWrt package directories whose Makefile
    opts into ``golang/host`` or defines ``GO_PKG`` are considered.  This
    deliberately excludes vendored, test, example, and generated trees.  A
    feed package's remote source archive may not exist until the later
    ``make download`` stage; such a module is checked when its manifest is
    available in the prepared tree.
    """

    root = Path(source_root).resolve()
    modules: dict[str, tuple[int, int, int]] = {}
    for module in _go_module_files(root):
        requirement = _go_module_requirement(module)
        if requirement is not None:
            modules[str(module.relative_to(root))] = requirement

    toolchain = _go_toolchain_version(root)
    if modules and toolchain is None:
        paths = ", ".join(sorted(modules))
        raise FeedError(f"Go toolchain metadata is missing for module(s): {paths}")

    if toolchain is not None:
        incompatible = [
            (path, requirement)
            for path, requirement in sorted(modules.items())
            if requirement > toolchain
        ]
        if incompatible:
            details = "; ".join(
                f"{path} requires Go >= {_go_version_text(requirement)}"
                for path, requirement in incompatible
            )
            raise FeedError(
                f"Go toolchain {_go_version_text(toolchain)} is incompatible: {details}"
            )

    if toolchain is None:
        _emit(status, "feeds", "Go compatibility check skipped: no Go package modules found")
    elif modules:
        _emit(
            status,
            "feeds",
            f"Go compatibility check passed: {_go_version_text(toolchain)}",
            toolchain=_go_version_text(toolchain),
            modules=modules,
        )
    else:
        _emit(
            status,
            "feeds",
            f"Go compatibility check passed: {_go_version_text(toolchain)}; no module manifests found",
            toolchain=_go_version_text(toolchain),
            modules={},
        )
    return GoCompatibilityReport(toolchain=toolchain, modules=modules)


_RUST_PREFETCH_MARKER = "# openwrt_package: locked Cargo prefetch for Passwall source tarball"
_RUST_PREFETCH_HOOK = r"""# openwrt_package: locked Cargo prefetch for Passwall source tarball
# ImmortalWrt compiles Rust packages offline. This upstream tarball is not vendored.
define Build/Compile
	+cd "$(PKG_BUILD_DIR)" && \
		($(CARGO_PKG_VARS) $(CARGO) fetch --locked --offline --target $(RUSTC_TARGET_ARCH) >/dev/null 2>&1 || \
		 $(CARGO_PKG_VARS) $(CARGO) fetch --locked --target $(RUSTC_TARGET_ARCH))
	$(call Build/Compile/Cargo)
endef
"""


def _prepare_passwall_rust_dependencies(
    root: Path, status: StatusCallback | None
) -> None:
    """Leave the offline compile intact, populating only this package's cache."""
    helper = root / "include/rust-package.mk"
    recipe = root / "package/passwall-packages/shadowsocks-rust/Makefile"
    if not helper.is_file() or not recipe.is_file():
        return
    if not re.search(r"(?m)^CARGO_PKG_ARGS\s*[:+?]?=.*--offline", helper.read_text(encoding="utf-8")):
        return

    original = recipe.read_text(encoding="utf-8")
    if (
        _RUST_PREFETCH_MARKER in original
        or re.search(r"(?m)^(?:define\s+Build/Compile\s*$|PKG_SOURCE_PROTO\s*[:+?]?=.*cargo-vendor)", original)
        or not re.search(r"(?m)^PKG_SOURCE_URL\s*[:+?]?=\s*https://codeload\.github\.com/shadowsocks/shadowsocks-rust/", original)
    ):
        return
    include = "include $(RUST_MK_DIR)/rust-package.mk\n"
    if original.count(include) != 1:
        raise FeedError("unexpected Passwall shadowsocks-rust Makefile: missing Rust helper include")
    recipe.write_text(original.replace(include, include + "\n" + _RUST_PREFETCH_HOOK, 1), encoding="utf-8")
    _emit(status, "feed", "prepared locked Cargo prefetch for Passwall shadowsocks-rust")


def _remove_core_passwall(source_root: Path, status: StatusCallback | None) -> None:
    net_dir = source_root / "feeds/packages/net"
    removed: list[str] = []
    for package in PASSWALL_CORE_PACKAGES:
        path = net_dir / package
        if path.exists() or path.is_symlink():
            if path.is_symlink() or path.is_file():
                path.unlink()
            else:
                shutil.rmtree(path)
            removed.append(package)
    luci_passwall = source_root / "feeds/luci/applications/luci-app-passwall"
    if luci_passwall.exists() or luci_passwall.is_symlink():
        if luci_passwall.is_symlink() or luci_passwall.is_file():
            luci_passwall.unlink()
        else:
            shutil.rmtree(luci_passwall)
        removed.append("luci-app-passwall")
    if removed:
        _emit(status, "feed", "removed core passwall packages", removed=removed)


def _remove_custom_conflicts(source_root: Path, status: StatusCallback | None) -> None:
    """Remove installed feed links for packages supplied by custom repos.

    The removal is deliberately performed after ``feeds install``.  Removing
    the package from the feed tree before that command leaves stale entries in
    the generated feed indexes, while removing the links afterwards makes the
    package scanner see the checked-out custom tree deterministically.
    """

    removed: list[str] = []
    package_feeds = source_root / "package/feeds"
    for _feed_name, package_names in CUSTOM_PACKAGE_OVERRIDES.items():
        for package_name in package_names:
            if not package_feeds.is_dir():
                continue
            # Feed names vary between OpenWrt branches (packages, luci,
            # routing, ...), so do not assume a particular owner feed here.
            for feed_dir in sorted(package_feeds.iterdir()):
                if not feed_dir.is_dir() or feed_dir.is_symlink():
                    continue
                candidate = feed_dir / package_name
                if not (candidate.exists() or candidate.is_symlink()):
                    continue
                if candidate.is_symlink() or candidate.is_file():
                    candidate.unlink()
                else:
                    shutil.rmtree(candidate)
                removed.append(str(candidate.relative_to(source_root)))

    # Passwall's core packages are removed from ``feeds/packages/net`` before
    # install.  Older feed indexes can still leave dangling package/feeds
    # links behind; clear only dangling links and leave unrelated feeds alone.
    if package_feeds.is_dir():
        for candidate in package_feeds.rglob("*"):
            if candidate.is_symlink() and not candidate.exists():
                candidate.unlink()
                removed.append(str(candidate.relative_to(source_root)))
    if removed:
        _emit(status, "feed", "replaced conflicting standard-feed packages", removed=removed)


def _ensure_feed_link(source_root: Path, feed: FeedSpec) -> None:
    """Ensure a synced official package is visible through ``package/feeds``.

    ``scripts/feeds install`` normally creates this link from its generated
    index.  The index can predate a package copied into a feed, though, so
    create or correct the exact relative link after installation as a small
    safety net.  This is derived from the feed target and applies to any
    ``feeds/<feed>/.../<package>`` source-subdirectory sync.
    """

    if not feed.source_subdir:
        return
    destination = _safe_destination(source_root, feed.destination)
    if not destination.is_dir() or destination.is_symlink():
        raise FeedError(f"synced feed package is missing: {destination}")
    parts = Path(feed.destination).parts
    if len(parts) < 3 or parts[0] != "feeds":
        raise FeedError(
            f"synced feed destination must be under feeds/<feed>: {feed.destination}"
        )
    feed_name = parts[1]
    package_name = parts[-1]
    # Keep this path unresolved so an incorrect existing symlink can be
    # replaced instead of being followed (and rejected as outside root).
    link = source_root / "package" / "feeds" / feed_name / package_name
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink():
        if link.resolve() == destination:
            return
        link.unlink()
    elif link.exists():
        if link.is_dir():
            shutil.rmtree(link)
        else:
            link.unlink()
    link.symlink_to(os.path.relpath(destination, link.parent))


def _ensure_synced_feed_links(
    source_root: Path, feeds: Sequence[FeedSpec]
) -> None:
    """Make all source-subdirectory feed packages visible to OpenWrt."""

    for feed in feeds:
        _ensure_feed_link(source_root, feed)


def _native_feed_update(
    source_root: Path,
    *,
    status: StatusCallback | None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None,
) -> None:
    scripts_feeds = source_root / "scripts/feeds"
    if not scripts_feeds.is_file():
        raise FeedError(f"OpenWrt feeds script missing: {scripts_feeds}")
    _emit(status, "feeds", "updating default OpenWrt feeds")
    _run_command(["./scripts/feeds", "update", "-a"], cwd=source_root, runner=runner)


def _native_feed_install(
    source_root: Path,
    *,
    status: StatusCallback | None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None,
) -> None:
    _emit(status, "feeds", "installing OpenWrt feeds")
    _run_command(["./scripts/feeds", "install", "-a", "-f"], cwd=source_root, runner=runner)


def _native_package_metadata(
    source_root: Path,
    *,
    status: StatusCallback | None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None,
) -> None:
    """Run the OpenWrt metadata target and require both generated files."""

    _emit(status, "metadata", "generating native package metadata")
    # OpenWrt's toplevel makefile names this target prepare-tmpinfo; it runs
    # package-metadata.pl and produces both files consumed by scan_catalog.
    _run_command(["make", "prepare-tmpinfo"], cwd=source_root, runner=runner)
    missing = [
        str(path.relative_to(source_root))
        for path in (source_root / "tmp/.packageinfo", source_root / "tmp/.config-package.in")
        if not path.is_file()
    ]
    if missing:
        raise FeedError("native metadata target did not produce: " + ", ".join(missing))


def _git_commits(
    source_root: Path,
    feeds: Sequence[FeedSpec],
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None,
) -> dict[str, str]:
    """Record actual HEAD for every default and custom feed repository."""

    result: dict[str, str] = {}
    candidates: list[tuple[str, Path]] = []
    feeds_root = source_root / "feeds"
    if feeds_root.is_dir():
        for path in sorted(feeds_root.iterdir()):
            # OpenWrt's base feed links back into the main worktree, so the
            # upstream SHA identifies it. Skip the temporary feed indexes too.
            if path.name == "base" or path.name.startswith(".") or path.name.endswith(".tmp"):
                continue
            if path.is_dir() or path.is_symlink():
                candidates.append((f"default:{path.name}", path))
    for feed in feeds:
        path = _safe_destination(source_root, feed.destination)
        candidates.append((feed.name, path))
    seen: set[Path] = set()
    for name, path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved in seen or not path.exists():
            continue
        seen.add(resolved)
        try:
            commit = _run_git(["rev-parse", "HEAD"], cwd=path, runner=runner)
        except FeedError:
            # A package tree can be a plain local directory rather than a git
            # repo.  It must not be represented as a fake commit.
            continue
        if commit:
            result[name] = commit
    return result


def prepare_feeds_sync(
    source_root: str | os.PathLike[str],
    *,
    status: StatusCallback | None = None,
    feed_specs: Sequence[FeedSpec] = FEED_SPECS,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    require_native: bool = True,
    pinned_tailscale: tuple[str, str] | None = None,
    require_metadata: bool = True,
) -> dict[str, str]:
    """Prepare all project feeds inside an un-published source staging tree.

    The caller is responsible for publishing the containing source snapshot.
    Therefore a failed clone or patch cannot affect the currently published
    source.  The return value records actual HEAD commits for the snapshot
    manifest.
    """

    root = Path(source_root).resolve()
    if not root.is_dir():
        raise FeedError(f"source root does not exist: {root}")
    commits: dict[str, str] = {}
    cloned_commits: dict[str, str] = {}
    upstream_clone_destinations: list[Path] = []
    try:
        _emit(status, "feeds", "preparing project feeds", root=str(root))
        if require_native:
            # Keep this ordering aligned with OpenWrt's source workflow:
            # default feed indexes first, then project repos/patches, then
            # feed installation and metadata generation.
            _native_feed_update(root, status=status, runner=runner)
        for feed in feed_specs:
            _emit(status, "feed", f"cloning {feed.name}", feed=feed.name)
            cloned_commits[feed.name] = _clone_feed(root, feed, runner=runner)
            if feed.clone_destination:
                upstream_clone_destinations.append(
                    _safe_destination(root, feed.clone_destination)
                )
        if any(feed.name == "dae-universe-core" for feed in feed_specs):
            from .upstream_versions import install_dae_arm64_recipe

            install_dae_arm64_recipe(root)
            _emit(status, "feed", "Using dae v2.1.3 official ARM64 binary with optional Geo DBs")
        if any(feed.name == "openwrt-packages-tailscale" for feed in feed_specs):
            from .upstream_versions import sync_latest_tailscale

            options = {"pinned": pinned_tailscale} if pinned_tailscale is not None else {}
            release = sync_latest_tailscale(root, go_version=_go_toolchain_version(root), **options)
            cloned_commits["tailscale-source"] = release["commit"]
            _emit(
                status, "feed",
                f"Tailscale {release['version']} (requires Go {release['go_required']}); "
                f"selected Go {release['go_toolchain']}",
                upstream_release=release,
            )
        # The selected package directories have already been copied into the
        # source feed tree.  Do not publish the full upstream repositories or
        # their .git metadata in the immutable source snapshot.
        for clone_destination in upstream_clone_destinations:
            if clone_destination.is_symlink() or clone_destination.is_file():
                clone_destination.unlink()
            elif clone_destination.is_dir():
                shutil.rmtree(clone_destination)
            parent = clone_destination.parent
            while parent != root and parent.is_dir():
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
        _prepare_passwall_rust_dependencies(root, status)
        _remove_core_passwall(root, status)
        if require_native:
            _native_feed_install(root, status=status, runner=runner)
            _remove_custom_conflicts(root, status)
            _ensure_synced_feed_links(root, feed_specs)
        validate_go_compatibility(root, status=status)
        if require_native:
            if require_metadata:
                _native_package_metadata(root, status=status, runner=runner)
        commits = _git_commits(root, feed_specs, runner=runner)
        # A sparse source checkout is copied into a plain feed directory, so
        # preserve the repository HEAD captured before that copy replaced it.
        commits.update(cloned_commits)
        _emit(status, "feeds", "feeds prepared", feed_commits=commits)
        if require_metadata:
            missing = [
                str(path.relative_to(root))
                for path in (root / "tmp/.packageinfo", root / "tmp/.config-package.in")
                if not path.is_file()
            ]
            if missing:
                raise FeedError("authoritative package catalog unavailable: " + ", ".join(missing))
        return commits
    except FeedError:
        raise
    except Exception as exc:
        raise FeedError(f"feed preparation failed: {exc}") from exc


__all__ = [
    "FEED_SPECS",
    "FeedError",
    "FeedSpec",
    "CUSTOM_PACKAGE_OVERRIDES",
    "GO_PACKAGE_ROOTS",
    "GO_TOOLCHAIN_MAKEFILE",
    "GoCompatibilityReport",
    "PASSWALL_CORE_PACKAGES",
    "prepare_feeds_sync",
    "validate_go_compatibility",
]
