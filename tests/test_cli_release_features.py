import sys
from dataclasses import replace
from pathlib import Path

import pytest

from claudex import cli
from claudex.config.launch import plan_launch
from claudex.config.models import load_historical_model_map, load_model_map
from claudex.config.saved_models import historical_launches
from claudex.infrastructure.catalog import CatalogModel
from claudex.infrastructure.gateway_settings import (
    GatewayLaunch,
    GatewaySettingsError,
    GatewaySnapshot,
)


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ([], True),
        (["cli"], True),
        (["desktop"], True),
        (["cli", "-p", "prompt"], False),
        (["cli", "--output-format=json", "prompt"], False),
        (["cli", "--version"], False),
        (["models", "--example"], False),
        (["models", "--rebase-defaults", "v1.1.0"], False),
        (["configure", "desktop", "--export"], False),
        (["configure", "happier", "--remove-discovery-helper"], False),
    ],
)
def test_update_notice_eligibility(
    monkeypatch: pytest.MonkeyPatch, arguments: list[str], expected: bool
) -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        monkeypatch.setattr(stream, "isatty", lambda: True)
    args = cli._parse_args(arguments)
    assert cli._interactive_update(args) is expected
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert cli._interactive_update(args) is False


def test_rebase_preview_uses_map_without_starting_the_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "custom.yaml"
    monkeypatch.setattr(
        sys, "argv", ["claudex", "models", "--rebase-defaults", "1.1.0", "--map", str(path)]
    )

    def preview(selected: Path, baseline: str) -> str:
        assert selected == path and baseline == "1.1.0"
        return "default: claudex-opus\n"

    monkeypatch.setattr(cli, "rebase_model_map", preview)
    assert cli.main() == 0
    assert capsys.readouterr().out == "default: claudex-opus\n"
    assert not path.exists()


def test_historical_launch_uses_the_served_windows_and_route_subset() -> None:
    baseline = load_historical_model_map("1.1.0")
    catalog = {
        "gpt-6.2-sol": CatalogModel("gpt-6.2-sol", 500_000, 872_000),
        "gpt-6.2-astra": CatalogModel("gpt-6.2-astra", 272_000, 872_000),
        "gpt-6-luna": CatalogModel("gpt-6-luna", 272_000),
    }
    launch = plan_launch(baseline, "fable", catalog, profile="personal")
    published = launch.persistent_settings(
        "http://127.0.0.1:8765", "test-bearer", "high", environ={}
    )
    assert launch in historical_launches(launch.model, "personal", published)
    published["modelPicker"]["options"][0]["label"] = "Unrecognized route label"
    assert historical_launches(launch.model, "personal", published) == ()


@pytest.mark.parametrize("preferred", [True, False])
@pytest.mark.parametrize("selection", ["fable", "gpt-6.2-astra"])
def test_v120_saved_launch_recognizes_both_bundled_fable_targets(
    preferred: bool, selection: str
) -> None:
    baseline = replace(load_historical_model_map("1.2.0"), follows_bundled=True)
    catalog = {
        "gpt-6.2-sol": CatalogModel("gpt-6.2-sol", 500_000, 872_000),
        "gpt-6.2-astra": CatalogModel("gpt-6.2-astra", 272_000, 872_000),
        "gpt-6-luna": CatalogModel("gpt-6-luna", 272_000, 872_000),
    }
    if preferred:
        catalog["gpt-6.3-astra"] = CatalogModel("gpt-6.3-astra", 272_000, 872_000)
    old = plan_launch(baseline, selection, catalog, profile="personal")
    published = old.persistent_settings("http://127.0.0.1:8765", "test-bearer", "high", environ={})
    assert old in historical_launches(old.model, "personal", published)
    published["modelPicker"]["options"][0]["label"] = "Unrecognized route label"
    assert historical_launches(old.model, "personal", published) == ()


@pytest.mark.parametrize("selection", ("fable", "gpt-6.2-astra"))
def test_saved_launch_recognizes_the_current_maps_previous_astra_catalog(
    tmp_path: Path, selection: str
) -> None:
    bundled = load_model_map(tmp_path / "models.yaml")
    prior_catalog = {
        "gpt-6.2-sol": CatalogModel("gpt-6.2-sol", 500_000),
        "gpt-6.2-astra": CatalogModel("gpt-6.2-astra", 272_000, 872_000),
        "gpt-6-luna": CatalogModel("gpt-6-luna", 272_000),
    }
    prior = plan_launch(bundled, selection, prior_catalog, profile="personal")
    published = prior.persistent_settings(
        "http://127.0.0.1:8765", "test-bearer", "high", environ={}
    )
    assert prior in historical_launches(prior.model, "personal", published, current_default=bundled)


def test_live_options_use_the_served_aliases(tmp_path: Path) -> None:
    recipe = GatewayLaunch("personal", "claudex-fable", "high", tmp_path / "models.yaml", False)
    snapshot = GatewaySnapshot(
        {"availableModels": ["claudex-fable", "claude-fable"]},
        "binding",
        recipe,
        route_aliases={"gpt-6.2-astra": "claudex-fable"},
        route_families={"fable": "claudex-fable"},
    )
    cli._check_live_options(cli._parse_args(["serve", "--model", "fable"]), snapshot)
    with pytest.raises(GatewaySettingsError, match="different launch options"):
        cli._check_live_options(cli._parse_args(["serve", "--model", "gpt-6.3-astra"]), snapshot)


def test_background_launch_reports_managed_settings_conflict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = GatewaySnapshot({}, "new-binding", None, predecessor=("old-binding", "digest"))

    def conflict(*_: object) -> None:
        raise GatewaySettingsError("Claude setting model changed.")

    monkeypatch.setattr(cli, "refresh_managed_claude", conflict)
    cli._refresh_managed_cli(snapshot, 8765)
    assert "claudex configure --port 8765" in capsys.readouterr().err
