from dataclasses import replace
from typing import Any

from claudex.config.launch import Launch, bundled_fable_fallback, plan_launch
from claudex.config.models import (
    HISTORICAL_MODEL_MAP_VERSIONS,
    ModelConfigError,
    ModelMap,
    load_historical_model_map,
)
from claudex.infrastructure.catalog import CatalogModel


def historical_launches(
    model: str, profile: str, settings: dict[str, Any], *, current_default: ModelMap | None = None
) -> tuple[Launch, ...]:
    published = _published_routes(settings)
    if not published:
        return ()
    checker = settings["env"].get("CLAUDE_CODE_AUTO_MODE_MODEL")
    candidates = []
    baselines = [
        load_historical_model_map(version)
        for version in HISTORICAL_MODEL_MAP_VERSIONS
        if version != "1.2.0"
    ]
    baselines.append(replace(load_historical_model_map("1.2.0"), follows_bundled=True))
    if current_default is not None and current_default.follows_bundled:
        baselines.insert(0, current_default)
    for baseline in baselines:
        catalog = _historical_catalog(baseline, published)
        if catalog is None:
            continue
        try:
            launch = plan_launch(baseline, model, catalog, profile=profile)
        except ModelConfigError:
            continue
        if launch.auto_mode_model != checker:
            continue
        if {
            name: (route.label, route.context_window) for name, route in launch.routes.items()
        } == published and launch not in candidates:
            candidates.append(launch)
    return tuple(candidates)


def _published_routes(settings: dict[str, Any]) -> dict[str, tuple[str, int]]:
    try:
        options = settings["modelPicker"]["options"]
        rows = settings["modelSettings"]
        maximum = int(settings["env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"])
        published = {}
        for option in options:
            name, label = option["model"], option["label"]
            declared = rows[name]["autoCompactWindow"]
            window = maximum if declared == "auto" else declared
            if not isinstance(name, str) or not isinstance(label, str):
                return {}
            if type(window) is not int or not 1 <= window <= maximum <= 2_000_000:
                return {}
            published[name] = (label, window)
    except KeyError, TypeError, ValueError:
        return {}
    return published if len(published) == len(options) else {}


def _historical_catalog(
    baseline: ModelMap, published: dict[str, tuple[str, int]]
) -> dict[str, CatalogModel] | None:
    catalog = {}
    for name, (label, window) in published.items():
        route = baseline.routes.get(name)
        if route is None:
            return None
        if baseline.follows_bundled and name == "claudex-fable" and label != route.label:
            route = bundled_fable_fallback(baseline)
        if label != route.label:
            return None
        entry = CatalogModel(route.model, window)
        if catalog.setdefault(route.model, entry) != entry:
            return None
    return catalog
