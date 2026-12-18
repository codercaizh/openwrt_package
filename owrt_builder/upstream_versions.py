"""Keep the OpenWrt Tailscale recipe on the latest stable upstream release.

The package's init/config files and build flags still come from OpenWrt.  Only
the source version, release and checksum change when its recipe lags upstream.
All network work happens during source preparation, before snapshot publication.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import urllib.request


class UpstreamVersionError(RuntimeError):
    """An upstream release cannot be used with the selected toolchain."""


_TAILSCALE_REPO = "https://github.com/tailscale/tailscale"


def _latest_tailscale_tag() -> str:
    request = urllib.request.Request(
        f"{_TAILSCALE_REPO}/releases/latest",
        headers={"User-Agent": "owrt-builder"},
        method="HEAD",
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        release_url = response.geturl()
    prefix = f"{_TAILSCALE_REPO}/releases/tag/"
    tag = release_url.removeprefix(prefix)
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise UpstreamVersionError("latest Tailscale release did not resolve to a stable version tag")
    return tag


def _tailscale_tag_commit(tag: str) -> str:
    ref = f"refs/tags/{tag}"
    peeled_ref = ref + "^{}"
    result = subprocess.run(
        ["git", "ls-remote", "--exit-code", f"{_TAILSCALE_REPO}.git", ref, peeled_ref],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode:
        raise UpstreamVersionError(f"cannot resolve Tailscale {tag}: {result.stderr.strip()}")
    refs = {}
    for line in result.stdout.splitlines():
        sha, _, name = line.partition("\t")
        refs[name] = sha
    commit = refs.get(peeled_ref, refs.get(ref, ""))
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise UpstreamVersionError(f"Tailscale {tag} has no valid Git commit")
    return commit


def _download(url: str, destination: Path) -> str:
    digest = hashlib.sha256()
    request = urllib.request.Request(url, headers={"User-Agent": "owrt-builder"})
    with urllib.request.urlopen(request, timeout=60) as response, destination.open("wb") as output:
        while block := response.read(1024 * 1024):
            digest.update(block)
            output.write(block)
    return digest.hexdigest()


def sync_latest_tailscale(
    source_root: Path, *, go_version: tuple[int, int, int] | None,
    pinned: tuple[str, str] | None = None,
) -> dict[str, str]:
    """Download, check and select the latest stable Tailscale source.

    Return its actual Git commit for the snapshot fingerprint, so a new
    release creates a new snapshot even if the OpenWrt recipe hasn't changed.
    A newer Go requirement fails here, before a long firmware compilation.
    """

    makefile = source_root / "feeds/packages/net/tailscale/Makefile"
    recipe = makefile.read_text(encoding="utf-8")
    if pinned is None:
        tag = _latest_tailscale_tag()
        commit = _tailscale_tag_commit(tag)
    else:
        tag, commit = pinned
        if _tailscale_tag_commit(tag) != commit:
            raise UpstreamVersionError(f"Tailscale tag {tag} moved after it was pinned")
    version = tag[1:]

    with tempfile.TemporaryDirectory(prefix=".tailscale-release-", dir=source_root) as directory:
        archive = Path(directory) / f"tailscale-{version}.tar.gz"
        checksum = _download(
            f"https://codeload.github.com/tailscale/tailscale/tar.gz/{tag}", archive
        )
        with tarfile.open(archive, "r:gz") as tar:
            module = tar.extractfile(f"tailscale-{version}/go.mod")
            if module is None:
                raise UpstreamVersionError(f"Tailscale {tag} has no go.mod")
            manifest = module.read().decode("utf-8")
    match = re.search(r"(?m)^go (\d+\.\d+(?:\.\d+)?)\s*$", manifest)
    if not match:
        raise UpstreamVersionError(f"Tailscale {tag} has no Go version requirement")
    requirement = match.group(1)
    required = tuple(int(part) for part in requirement.split("."))
    required = (*required, 0) if len(required) == 2 else required
    if go_version is None or required > go_version:
        compiler = ".".join(map(str, go_version)) if go_version else "unknown"
        raise UpstreamVersionError(
            f"Tailscale {version} requires Go >= {requirement}; selected Go is {compiler}"
        )

    def assignment(name: str) -> str:
        matches = re.findall(rf"(?m)^{name}:=([^\s]+)\s*$", recipe)
        if len(matches) != 1:
            raise UpstreamVersionError(f"expected one {name} assignment in {makefile}")
        return matches[0]

    current = assignment("PKG_VERSION")
    current_checksum = assignment("PKG_HASH")
    current_release = assignment("PKG_RELEASE")
    if current == version and current_checksum != checksum:
        raise UpstreamVersionError(f"Tailscale {version} source checksum differs from OpenWrt recipe")
    for name, value in {
        "PKG_VERSION": version,
        "PKG_RELEASE": current_release if current == version else "1",
        "PKG_HASH": checksum,
    }.items():
        recipe = re.sub(rf"(?m)^{name}:=[^\r\n]+", f"{name}:={value}", recipe)
    temporary = makefile.with_suffix(".tmp")
    temporary.write_text(recipe, encoding="utf-8")
    temporary.replace(makefile)
    result = {
        "version": version, "commit": commit, "sha256": checksum,
        "go_required": requirement, "go_toolchain": ".".join(map(str, go_version)),
    }
    (makefile.parent / ".owrt-upstream.json").write_text(
        json.dumps(result, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    return result


def main() -> None:
    from .feeds import _go_toolchain_version

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_root", type=Path, help="unpublished OpenWrt source directory")
    args = parser.parse_args()
    result = sync_latest_tailscale(
        args.source_root, go_version=_go_toolchain_version(args.source_root)
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()


# dae's official Linux release ships a static ARM64 binary together with example
# config and Geo DBs. Package only the executable and config for this target.
_DAE_ARM64_RECIPE = """\
include $(TOPDIR)/rules.mk

PKG_NAME:=dae
PKG_VERSION:=2.1.3
PKG_RELEASE:=1
PKG_SOURCE:=dae-$(PKG_VERSION)-linux-arm64.zip
PKG_SOURCE_URL:=https://github.com/daeuniverse/dae/releases/download/v$(PKG_VERSION)/
PKG_SOURCE_URL_FILE:=dae-linux-arm64.zip
PKG_HASH:=b2c2bf2508d4fe07c43cc80ec6c73ea47cb5acf5ab93175c45320e09d2e1073c
PKG_LICENSE:=AGPL-3.0-only

include $(INCLUDE_DIR)/package.mk

define Package/dae
  SECTION:=net
  CATEGORY:=Network
  TITLE:=eBPF-based transparent proxy
  URL:=https://github.com/daeuniverse/dae
  DEPENDS:=@aarch64 +ca-bundle +jsonfilter +kmod-sched-core +kmod-sched-bpf +kmod-veth +kmod-xdp-sockets-diag
endef

define Build/Prepare
\tmkdir -p $(PKG_BUILD_DIR)
\tunzip -oq $(DL_DIR)/$(PKG_SOURCE) dae-linux-arm64 example.dae -d $(PKG_BUILD_DIR)
endef

define Build/Compile
endef

define Package/dae/conffiles
/etc/config/dae
/etc/dae/config.dae
endef

define Package/dae/install
\t$(INSTALL_DIR) $(1)/usr/bin $(1)/etc/init.d $(1)/etc/config $(1)/etc/dae
\t$(INSTALL_BIN) $(PKG_BUILD_DIR)/dae-linux-arm64 $(1)/usr/bin/dae
\t$(INSTALL_BIN) ./files/dae.init $(1)/etc/init.d/dae
\t$(INSTALL_CONF) ./files/dae.config $(1)/etc/config/dae
\t$(INSTALL_CONF) $(PKG_BUILD_DIR)/example.dae $(1)/etc/dae/config.dae
\t$(INSTALL_DIR) $(1)/etc/uci-defaults
\t$(INSTALL_BIN) ./files/dae.uci-defaults $(1)/etc/uci-defaults/90-dae-autostart
endef

$(eval $(call BuildPackage,dae))
"""


def install_dae_arm64_recipe(source_root: Path) -> None:
    package = source_root / "feeds/packages/net/dae"
    for filename in ("Makefile", "files/dae.init", "files/dae.config", "files/dae.uci-defaults"):
        if not (package / filename).is_file():
            raise UpstreamVersionError(f"missing official dae packaging file: {filename}")
    (package / "Makefile").write_text(_DAE_ARM64_RECIPE, encoding="utf-8")
