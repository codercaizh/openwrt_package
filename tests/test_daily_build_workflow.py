from __future__ import annotations

from pathlib import Path

from owrt_builder.devices import load_catalog


ROOT = Path(__file__).resolve().parents[1]


def test_daily_build_matrix_covers_all_supported_devices() -> None:
    workflow = (ROOT / ".github/workflows/daily-build.yml").read_text(encoding="utf-8")
    assert '    - cron: "0 15 * * *"' in workflow
    assert "workflow_dispatch:" in workflow
    assert "fail-fast: false" in workflow
    assert "max-parallel: 10" in workflow
    assert "uses: ./.github/workflows/build.yml" in workflow

    matrix_lines = [
        line.strip()
        for line in workflow.splitlines()
        if line.strip().startswith("device: [")
    ]
    assert len(matrix_lines) == 1
    matrix_devices = [
        name.strip() for name in matrix_lines[0].split("[", 1)[1].split("]", 1)[0].split(",")
    ]
    catalog = load_catalog(ROOT / "configs/devices.toml")
    resolved = [catalog.resolve(device).key for device in matrix_devices]
    assert len(resolved) == len(set(resolved)), "matrix must not duplicate a device"
    assert set(resolved) == set(catalog.devices), "matrix must cover every supported device"


def test_build_workflow_shares_host_tools_and_keeps_target_toolchains_device_scoped() -> None:
    workflow = (ROOT / ".github/workflows/owrt-firmware.yml").read_text(encoding="utf-8")
    publisher = (ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8")
    assert "refs/heads/immortalwrt-master" in workflow
    assert "github.repository == 'codercaizh/openwrt_package'" in workflow
    assert "restore-keys:" not in workflow
    assert "uses: actions/cache@v4" not in workflow
    assert "contents: read" in workflow and "actions: read" in workflow
    assert "actions: write" not in workflow and "contents: write" not in workflow
    for layer in ("source", "host", "toolchain", "dl"):
        assert f".owrt/cache/transfer/{layer}.tar.zst" in workflow
        assert f"family: {layer}" in publisher
    assert "needs: build" in publisher
    download, publish = publisher.split("      - name: Publish device toolchain", 1)
    assert "merge-multiple: true" in download
    assert "id: check-bundle" in download and "transfer/plan.json" in download
    assert publish.count("steps.check-bundle.outcome == 'success'") == 3
    assert "group: owrt-master-cache-writes" in publisher and "queue: max" in publisher
    assert "actions: write" in publisher and "contents: write" not in publisher
    validation = (ROOT / ".github/workflows/config-review-build.yml").read_text()
    assert "needs: cache-cold" in validation
    assert validation.count("device: n60pro") == 2
    assert "needs.cache-cold.outputs.feed_pins" in validation
    catalog = load_catalog(ROOT / "configs/devices.toml")
    assert {catalog.source_for(device).branch for device in catalog.devices.values()} == {"master"}


def test_github_actions_only_cache_restore_is_opt_in() -> None:
    workflows = ROOT / ".github/workflows"
    daily = (workflows / "daily-build.yml").read_text()
    dispatch = (workflows / "build.yml").read_text()
    firmware = (workflows / "owrt-firmware.yml").read_text()
    review = (workflows / "config-review-build.yml").read_text()

    cache_input = (
        "      use_cache:\n"
        "        description: Restore existing GitHub build caches\n"
        "        type: boolean\n"
        "        default: false\n"
    )
    assert daily.count(cache_input) == 1
    assert dispatch.count(cache_input) == 2  # Manual and reusable entry points
    assert firmware.count(cache_input) == 1
    assert "use_cache: ${{ github.event_name == 'workflow_dispatch' && inputs.use_cache }}" in daily
    assert "use_cache: ${{ inputs.use_cache }}" in dispatch
    assert "OWRT_RESTORE_CACHE: ${{ inputs.use_cache }}" in firmware
    assert "github.event_name == 'schedule'" in firmware
    publish = dispatch.split("  publish:\n", 1)[1]
    assert "inputs.use_cache" not in publish
    assert "needs.build.result == 'success'" in publish
    assert '"schedule"' in publish
    assert "Report no new eligible cache layers" in publish
    for step in firmware.split("      - ")[1:]:
        if "uses: actions/cache/restore@" in step:
            assert "env.OWRT_RESTORE_CACHE == 'true'" in step
        if any(label in step for label in ("id: plan", "id: cache-stage", "id: cache-bundle")):
            assert "env.OWRT_ACTIVE_CACHE == 'true'" in step
            assert "env.OWRT_RESTORE_CACHE" not in step
    assert 'else\n            ./owrt build "$OWRT_DEVICE"' in firmware
    assert review.count("      use_cache: true") == 2
