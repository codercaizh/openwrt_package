from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from owrt_builder.feeds import (
    CUSTOM_PACKAGE_OVERRIDES,
    FEED_SPECS,
    FeedSpec,
    FeedError,
    _clone_feed,
    _ensure_synced_feed_links,
    _remove_custom_conflicts,
    _prepare_passwall_rust_dependencies,
    prepare_feeds_sync,
    validate_go_compatibility,
    _go_toolchain_version,
)


def _write_go_feed(root: Path, version: str = "1.27.0") -> None:
    major_minor, _, patch = version.partition(".")
    minor, _, patch = patch.partition(".")
    feed = root / "feeds/packages/lang/golang/golang/Makefile"
    feed.parent.mkdir(parents=True)
    feed.write_text(
        f"GO_VERSION_MAJOR_MINOR:={major_minor}.{minor}\n"
        f"GO_VERSION_PATCH:={patch}\n",
        encoding="utf-8",
    )


def _write_go_package(root: Path, relative: str, requirement: str) -> Path:
    package = root / relative
    package.mkdir(parents=True)
    (package / "Makefile").write_text(
        "PKG_BUILD_DEPENDS:=golang/host\nGO_PKG:=example.invalid/module\n",
        encoding="utf-8",
    )
    module = package / "go.mod"
    module.write_text(
        f"module example.invalid/module\n\ngo {requirement}\n",
        encoding="utf-8",
    )
    return module


def test_golang_feed_restores_original_upgrade_path() -> None:
    golang = next(feed for feed in FEED_SPECS if feed.name == "golang")
    assert golang.url == "https://github.com/sbwml/packages_lang_golang.git"
    assert golang.destination == "feeds/packages/lang/golang"
    assert golang.branch == "27.x"


def test_official_go_default_version_format(tmp_path: Path) -> None:
    base = tmp_path / "feeds/packages/lang/golang"
    (base / "golang").mkdir(parents=True)
    (base / "golang/Makefile").write_text(
        "PKG_VERSION:=$(GO_DEFAULT_VERSION)\n", encoding="utf-8"
    )
    (base / "golang-values.mk").write_text(
        "GO_DEFAULT_VERSION:=1.26\n", encoding="utf-8"
    )
    assert _go_toolchain_version(tmp_path) == (1, 26, 0)


def test_tailscale_recipe_tracks_upstream() -> None:
    tailscale = next(
        feed for feed in FEED_SPECS if feed.name == "openwrt-packages-tailscale"
    )
    community = next(
        feed for feed in FEED_SPECS if feed.name == "openwrt-luci-tailscale-community"
    )

    assert tailscale.url == "https://github.com/openwrt/packages.git"
    assert tailscale.destination == "feeds/packages/net/tailscale"
    assert tailscale.depth == 1
    assert tailscale.branch == "master"
    assert tailscale.source_subdir == "net/tailscale"
    assert tailscale.clone_destination == "staging/upstream/openwrt-packages"
    assert tailscale.commit is None
    assert community.url == "https://github.com/openwrt/luci.git"
    assert community.destination == "feeds/luci/applications/luci-app-tailscale-community"
    assert community.depth == 1
    assert community.branch == "master"
    assert community.source_subdir == "applications/luci-app-tailscale-community"
    assert community.clone_destination == "staging/upstream/openwrt-luci"
    assert community.commit is None


def test_dae_luci_syncs_pinned_upstream_packages(tmp_path: Path) -> None:
    feeds = {feed.name: feed for feed in FEED_SPECS}
    expected = {
        "dae-universe-luci": ("applications", "luci-app-dae"),
        "dae-universe-luci-lib": ("libs", "luci-lib-daeuniverse"),
    }
    for name, (kind, package) in expected.items():
        feed = feeds[name]
        assert feed.url == "https://github.com/daeuniverse/openwrt-packages.git"
        assert feed.commit == "2feceaca37f9f54754a95a574a86220f508854ac"
        assert feed.source_subdir == package
        assert feed.destination == f"feeds/luci/{kind}/{package}"
        destination = tmp_path / feed.destination
        destination.mkdir(parents=True)
        _remove_custom_conflicts(tmp_path, None)
        _ensure_synced_feed_links(tmp_path, [feed])
        assert (tmp_path / "package" / "feeds" / "luci" / package).resolve() == destination


def test_tailscale_override_removes_legacy_feed_links(tmp_path: Path) -> None:
    feed_root = tmp_path / "package/feeds"
    packages = feed_root / "packages"
    luci = feed_root / "luci"
    packages.mkdir(parents=True)
    luci.mkdir(parents=True)
    official_tailscale = tmp_path / "feeds/packages/net/tailscale"
    official_tailscale.mkdir(parents=True)
    (official_tailscale / "Makefile").write_text("official recipe\n", encoding="utf-8")
    official_community = tmp_path / "feeds/luci/applications/luci-app-tailscale-community"
    official_community.mkdir(parents=True)
    (official_community / "Makefile").write_text("official luci recipe\n", encoding="utf-8")
    legacy_target = tmp_path / "feed-targets/luci-app-tailscale"
    legacy_target.mkdir(parents=True)
    for feed_dir, name, target in (
        (packages, "tailscale", official_tailscale),
        (luci, "luci-app-tailscale", legacy_target),
        (luci, "luci-app-tailscale-community", official_community),
    ):
        target.parent.mkdir(parents=True, exist_ok=True)
        (feed_dir / name).symlink_to(target)

    _remove_custom_conflicts(tmp_path, None)

    # Simulate a stale feed index that did not create the two newly synced
    # official package links; the post-install safety net must recreate them.
    (packages / "tailscale").unlink()
    (luci / "luci-app-tailscale-community").unlink()
    _ensure_synced_feed_links(
        tmp_path,
        [
            next(feed for feed in FEED_SPECS if feed.name == "openwrt-packages-tailscale"),
            next(feed for feed in FEED_SPECS if feed.name == "openwrt-luci-tailscale-community"),
        ],
    )

    assert (packages / "tailscale").is_symlink()
    assert (packages / "tailscale").resolve() == official_tailscale
    assert (luci / "luci-app-tailscale-community").is_symlink()
    assert (luci / "luci-app-tailscale-community").resolve() == official_community
    assert not (luci / "luci-app-tailscale").exists()
    assert not (luci / "luci-app-tailscale").is_symlink()
    assert CUSTOM_PACKAGE_OVERRIDES["tailscale"] == ("luci-app-tailscale",)


def test_sparse_feed_sync_copies_only_source_subdir_and_returns_repo_head(tmp_path: Path) -> None:
    source = tmp_path / "upstream"
    source.mkdir()
    (source / "net/tailscale/files").mkdir(parents=True)
    (source / "net/tailscale/Makefile").write_text("official\n", encoding="utf-8")
    (source / "net/tailscale/files/tailscaled.init").write_text("init\n", encoding="utf-8")
    (source / "other-package/Makefile").parent.mkdir(parents=True)
    (source / "other-package/Makefile").write_text("not selected\n", encoding="utf-8")
    subprocess.run(["git", "init", "--quiet", "-b", "master"], cwd=source, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=source, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=source, check=True)
    subprocess.run(["git", "add", "."], cwd=source, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "upstream"], cwd=source, check=True)
    expected = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=source, check=True, capture_output=True, text=True
    ).stdout.strip()

    target = tmp_path / "source/feeds/packages/net/tailscale"
    spec = FeedSpec(
        "official-tailscale",
        str(source),
        "feeds/packages/net/tailscale",
        branch="master",
        depth=1,
        source_subdir="net/tailscale",
        clone_destination="staging/upstream/packages",
    )
    git_calls: list[list[str]] = []

    def recording_runner(args: list[str], *, cwd: Path | None = None):
        git_calls.append(args)
        return subprocess.run(
            args,
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        )

    actual = _clone_feed(tmp_path / "source", spec, runner=recording_runner)

    assert actual == expected
    clone_args = next(args for args in git_calls if args[:2] == ["git", "clone"])
    assert "--depth" in clone_args
    assert "--filter=blob:none" in clone_args
    assert "--sparse" in clone_args
    assert ["git", "sparse-checkout", "set", "--no-cone", "net/tailscale"] in git_calls
    assert (target / "Makefile").read_text(encoding="utf-8") == "official\n"
    assert (target / "files/tailscaled.init").read_text(encoding="utf-8") == "init\n"
    assert not (target / "other-package").exists()
    assert not (tmp_path / "source/staging/upstream/packages/other-package").exists()

    prepared_root = tmp_path / "prepared"
    prepared_root.mkdir()
    prepared_commits = prepare_feeds_sync(
        prepared_root,
        feed_specs=[spec],
        require_native=False,
        require_metadata=False,
    )
    assert prepared_commits == {"official-tailscale": expected}
    assert (prepared_root / "feeds/packages/net/tailscale/Makefile").is_file()
    assert not (prepared_root / "staging/upstream/packages").exists()


def test_pinned_sparse_feed_ignores_newer_branch_head(tmp_path: Path) -> None:
    upstream = tmp_path / "upstream"
    recipe = upstream / "net/tailscale/Makefile"
    recipe.parent.mkdir(parents=True)
    recipe.write_text("PKG_VERSION:=1.102.3\n", encoding="utf-8")

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=upstream, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "--quiet", "-b", "master")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("add", ".")
    git("commit", "--quiet", "-m", "compatible recipe")
    pinned = git("rev-parse", "HEAD")
    recipe.write_text("PKG_VERSION:=1.104.1\n", encoding="utf-8")
    git("commit", "--quiet", "-am", "requires newer Go")
    assert git("rev-parse", "HEAD") != pinned

    root = tmp_path / "prepared"
    root.mkdir()
    spec = FeedSpec(
        "tailscale",
        upstream.as_uri(),  # Use real shallow Git transport, not a local copy.
        "feeds/packages/net/tailscale",
        branch="master",
        source_subdir="net/tailscale",
        clone_destination="staging/upstream/packages",
        commit=pinned,
    )
    commits = prepare_feeds_sync(
        root, feed_specs=[spec], require_native=False, require_metadata=False
    )
    assert commits == {"tailscale": pinned}
    assert (root / spec.destination / "Makefile").read_text() == "PKG_VERSION:=1.102.3\n"
    assert not (root / "staging/upstream/packages").exists()


def test_streamrelay_sdk_recipe_is_not_scanned_in_firmware(tmp_path: Path) -> None:
    from dataclasses import replace

    upstream = tmp_path / "upstream"
    upstream.mkdir()
    sdk = upstream / "openwrt"
    sdk.mkdir()
    (upstream / "Makefile").write_text("in-tree recipe\n")
    (sdk / "Makefile").write_text("standalone SDK recipe\n")
    subprocess.run(["git", "init", "--quiet", "-b", "main"], cwd=upstream, check=True)
    subprocess.run(["git", "add", "."], cwd=upstream, check=True)
    subprocess.run(
        ["git", "-c", "user.email=test@example.invalid", "-c", "user.name=Test",
         "commit", "--quiet", "-m", "two packaging recipes"], cwd=upstream, check=True
    )
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=upstream, text=True).strip()
    spec = next(f for f in FEED_SPECS if f.name == "streamrelay")
    root = tmp_path / "prepared"
    root.mkdir()
    _clone_feed(root, replace(spec, url=upstream.as_uri(), commit=head))
    package = root / spec.destination
    assert [p.relative_to(package).as_posix() for p in package.rglob("Makefile")] == ["Makefile"]
    assert (package / "Makefile").read_text() == "in-tree recipe\n"
    assert (sdk / "Makefile").is_file()


def test_go_compatibility_checks_reviewed_modules_only(tmp_path: Path) -> None:
    _write_go_feed(tmp_path)
    module = _write_go_package(tmp_path, "package/passwall-packages/xray-core", "1.27")

    # These manifests must not affect the source compatibility decision.
    vendor = module.parent / "vendor" / "unrelated"
    vendor.mkdir(parents=True)
    (vendor / "go.mod").write_text("module vendor\n\ngo 1.99\n", encoding="utf-8")
    testdata = module.parent / "testdata"
    testdata.mkdir()
    (testdata / "go.mod").write_text("module testdata\n\ngo 1.99\n", encoding="utf-8")
    unrelated = tmp_path / "package/unrelated-tool"
    unrelated.mkdir(parents=True)
    (unrelated / "go.mod").write_text("module unrelated\n\ngo 1.99\n", encoding="utf-8")

    report = validate_go_compatibility(tmp_path)

    assert report.toolchain == (1, 27, 0)
    assert report.modules == {"package/passwall-packages/xray-core/go.mod": (1, 27, 0)}


def test_go_compatibility_rejects_module_newer_than_toolchain(tmp_path: Path) -> None:
    _write_go_feed(tmp_path, "1.27.0")
    _write_go_package(tmp_path, "package/passwall-packages/xray-core", "1.28")

    with pytest.raises(
        FeedError,
        match=r"Go toolchain 1\.27\.0 is incompatible: .*xray-core/go\.mod requires Go >= 1\.28\.0",
    ):
        validate_go_compatibility(tmp_path)


def test_go_module_requires_toolchain_metadata(tmp_path: Path) -> None:
    _write_go_package(tmp_path, "package/passwall-packages/xray-core", "1.27")

    with pytest.raises(FeedError, match="Go toolchain metadata is missing"):
        validate_go_compatibility(tmp_path)


def test_plugin_repos_are_upstream_not_immortalwrt_bundled() -> None:
    selected = {spec.name: spec for spec in FEED_SPECS}
    assert selected["lucky-upstream"].url == "https://github.com/gdy666/luci-app-lucky.git"
    assert selected["pushbot-upstream"].url == "https://github.com/zzsj0928/luci-app-pushbot.git"
    assert selected["passwall-luci"].url == "https://github.com/Openwrt-Passwall/openwrt-passwall.git"
    nikki = selected["nikki-upstream"]
    assert nikki.url == "https://github.com/nikkinikki-org/OpenWrt-nikki.git"
    assert nikki.destination == "package/nikki-upstream"
    assert nikki.commit == "2f47af550bc2562f103b4966f494e456b0e0b931"
    assert {"nikki", "luci-app-nikki", "mihomo-meta"} <= set(CUSTOM_PACKAGE_OVERRIDES[nikki.name])
    assert selected["frp-upstream"].source_subdir == "net/frp"
    assert selected["frpc-luci-upstream"].source_subdir == "applications/luci-app-frpc"

@pytest.mark.parametrize("already_cached", [False, True])
def test_passwall_unvendored_source_prefetches_locked_dependencies(
    tmp_path: Path, already_cached: bool
) -> None:
    recipe = tmp_path / "package/passwall-packages/shadowsocks-rust/Makefile"
    recipe.parent.mkdir(parents=True)
    include = tmp_path / "include"
    include.mkdir()
    (include / "rust-package.mk").write_text(
        "CARGO_PKG_ARGS = $(if $(PKG_SKIP_DOWNLOAD),,--offline) --locked\n"
        "CARGO_PKG_VARS = CARGO_HOME=$(CURDIR)/cargo-home\n"
        "RUSTC_TARGET_ARCH = aarch64-unknown-linux-musl\n"
        "define Build/Compile/Cargo\n"
        "\t$(CARGO_PKG_VARS) $(CARGO) compile $(CARGO_PKG_ARGS)\n"
        "endef\n"
        "Build/Compile=$(call Build/Compile/Cargo)\n"
    )
    recipe.write_text(
        "PKG_SOURCE_URL:=https://codeload.github.com/shadowsocks/shadowsocks-rust/tar.gz/v1.25.0?\n"
        "RUST_MK_DIR=include\n"
        "CARGO=./cargo\n"
        "PKG_BUILD_DIR=.\n"
        "include $(RUST_MK_DIR)/rust-package.mk\n"
        "all:\n\t$(Build/Compile)\n"
    )
    cargo = tmp_path / "cargo"
    cargo.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        '[ "$CARGO_HOME" = "$PWD/cargo-home" ]\n'
        'printf "%s\\n" "$*" >> commands\n'
        'case "$*" in\n'
        "  'fetch --locked --offline --target aarch64-unknown-linux-musl') test -f cached ;;\n"
        "  'fetch --locked --target aarch64-unknown-linux-musl') touch cached ;;\n"
        "  'compile --offline --locked') test -f cached ;;\n"
        "  *) exit 2 ;;\n"
        "esac\n"
    )
    cargo.chmod(0o755)
    if already_cached:
        (tmp_path / "cached").touch()

    _prepare_passwall_rust_dependencies(tmp_path, None)
    patched = recipe.read_text()
    _prepare_passwall_rust_dependencies(tmp_path, None)
    assert recipe.read_text() == patched
    subprocess.run(["make", "-f", str(recipe)], cwd=tmp_path, check=True)
    assert (tmp_path / "commands").read_text().splitlines() == [
        "fetch --locked --offline --target aarch64-unknown-linux-musl",
        *([] if already_cached else ["fetch --locked --target aarch64-unknown-linux-musl"]),
        "compile --offline --locked",
    ]


def test_passwall_vendored_recipe_is_left_untouched(tmp_path: Path) -> None:
    recipe = tmp_path / "package/passwall-packages/shadowsocks-rust/Makefile"
    recipe.parent.mkdir(parents=True)
    helper = tmp_path / "include/rust-package.mk"
    helper.parent.mkdir()
    helper.write_text("CARGO_PKG_ARGS = --offline\n")
    vendored = "PKG_SOURCE_PROTO:=cargo-vendor-github\n"
    recipe.write_text(vendored)
    _prepare_passwall_rust_dependencies(tmp_path, None)
    assert recipe.read_text() == vendored
