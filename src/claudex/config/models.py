import json
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode

from claudex.domain.models import ModelRoute, resolve_route

_RouteName = Annotated[str, Field(pattern=r"^claudex-[a-z0-9]+(?:-[a-z0-9]+)*$")]
_Alias = Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,128}$")]
_ProfileName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,47}$")]
_ClaudeEffort = Literal["low", "medium", "high", "xhigh", "max"]
_GptEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
_Window = Annotated[int, Field(ge=1, le=2_000_000, strict=True)]
HISTORICAL_MODEL_MAP_VERSIONS = (*(f"1.0.{patch}" for patch in range(13)), "1.1.0", "1.2.0")


class ModelConfigError(Exception):
    pass


class _UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict:
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise ConstructorError(
                    None, None, "Expected unique string keys", key_node.start_mark
                )
            result[key] = self.construct_object(value_node, deep=deep)
        return result


class _Route(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f]+$")
    aliases: list[_Alias] = Field(default_factory=list)
    model: _Alias
    context_window: _Window
    context_window_overrides: dict[_ProfileName, _Window] = Field(default_factory=dict)
    efforts: dict[_ClaudeEffort, _GptEffort] = Field(min_length=1)
    claude_default_effort: _ClaudeEffort = "high"
    default_effort: _GptEffort | None = None


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default: _RouteName
    auto_mode_model: _RouteName | None = None
    routes: dict[_RouteName, _Route] = Field(min_length=1)


@dataclass(frozen=True)
class ModelMap:
    default: str
    routes: dict[str, ModelRoute]
    aliases: dict[str, str]
    context_window_overrides: dict[str, dict[str, int]] = field(default_factory=dict)
    auto_mode_model: str | None = None
    follows_bundled: bool = False

    @property
    def families(self) -> dict[str, str]:
        result: dict[str, str] = {}
        for family in ("opus", "sonnet", "haiku", "fable"):
            target = self.aliases.get(family, f"claudex-{family}")
            if target in self.routes:
                result[family] = target
        return result

    def resolve(self, name: str | None) -> str:
        if name is None:
            return self.default
        target = resolve_route(name, self.routes, self.aliases, self.families)
        if target is not None:
            return target
        raise ModelConfigError("Unknown model. Run claudex models to see the configured routes.")


def default_models_yaml() -> str:
    return files(__package__).joinpath("models.yaml").read_text(encoding="utf-8")


def _parse_yaml(source: str) -> object:
    loader = _UniqueLoader(source)
    try:
        return loader.get_single_data()
    except yaml.YAMLError as exc:
        raise ModelConfigError(
            "Invalid model map. Compare it with claudex models --example."
        ) from exc
    finally:
        loader.dispose()


def historical_models_yaml(version: str) -> str:
    version = version.removeprefix("v")
    if version in {f"1.0.{patch}" for patch in range(5)}:
        resource = "models-v1.0.0.yaml"
    elif version in {"1.0.5", "1.0.6"}:
        resource = "models-v1.0.5.yaml"
    elif version in {f"1.0.{patch}" for patch in range(7, 13)}:
        resource = "models-v1.0.7.yaml"
    elif version == "1.1.0":
        resource = "models-v1.1.0.yaml"
    elif version == "1.2.0":
        resource = "models-v1.2.0.yaml"
    else:
        raise ModelConfigError("No bundled model map is available for that version.")
    return files(__package__).joinpath(resource).read_text(encoding="utf-8")


def _build_map(data: object, *, follows_bundled: bool = False) -> ModelMap:
    try:
        config = _Config.model_validate(data)
    except ValidationError as exc:
        raise ModelConfigError(
            "Invalid model map. Compare it with claudex models --example."
        ) from exc
    if config.default not in config.routes:
        raise ModelConfigError("The default model must name a route.")
    if config.auto_mode_model is not None and config.auto_mode_model not in config.routes:
        raise ModelConfigError("The Auto mode model must name a route in the model map.")
    aliases: dict[str, str] = {}
    routes: dict[str, ModelRoute] = {}
    for name, route in config.routes.items():
        if "claude-" in name or "anthropic" in name:
            raise ModelConfigError("Use a custom route ID without an embedded Claude model ID.")
        if route.claude_default_effort not in route.efforts:
            raise ModelConfigError("Every route needs a mapping for its default Claude effort.")
        for alias in route.aliases:
            if alias in aliases or alias in config.routes:
                raise ModelConfigError("Model aliases must be unique across routes.")
            aliases[alias] = name
        efforts: dict[str, str] = dict(route.efforts.items())
        routes[name] = ModelRoute(
            model=route.model,
            label=route.label if route.label == route.model else f"{route.label} ({route.model})",
            context_window=route.context_window,
            efforts=efforts,
            default_effort=route.default_effort,
            claude_default_effort=route.claude_default_effort,
        )
    overrides = {
        name: route.context_window_overrides
        for name, route in config.routes.items()
        if route.context_window_overrides
    }
    return ModelMap(
        config.default, routes, aliases, overrides, config.auto_mode_model, follows_bundled
    )


def load_historical_model_map(version: str) -> ModelMap:
    return _build_map(_parse_yaml(historical_models_yaml(version)))


def _canonical(data: object) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def load_model_map(path: Path, *, required: bool = False) -> ModelMap:
    try:
        source = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        if required:
            raise ModelConfigError("The requested model map does not exist.") from exc
        return _build_map(_parse_yaml(default_models_yaml()), follows_bundled=True)
    except (OSError, UnicodeError) as exc:
        raise ModelConfigError("Cannot read the model map.") from exc

    data = _parse_yaml(source)
    # validate before comparing so invalid values cannot match bundled content
    custom = _build_map(data)
    if not required:
        known = [
            default_models_yaml(),
            *(historical_models_yaml(v) for v in ("1.0.0", "1.0.5", "1.0.7", "1.1.0", "1.2.0")),
        ]
        if _canonical(data) in {_canonical(_parse_yaml(item)) for item in known}:
            return _build_map(_parse_yaml(default_models_yaml()), follows_bundled=True)
    return custom


_MISSING = object()


def _merge(base: object, user: object, current: object, path: str = "map") -> object:
    if user == base:
        return current
    if current == base or user == current:
        return user
    if isinstance(base, dict) and isinstance(user, dict) and isinstance(current, dict):
        result = {}
        for key in dict.fromkeys((*base, *user, *current)):
            merged = _merge(
                base.get(key, _MISSING),
                user.get(key, _MISSING),
                current.get(key, _MISSING),
                f"{path}.{key}",
            )
            if merged is not _MISSING:
                result[key] = merged
        return result
    raise ModelConfigError(f"Model map rebase conflict at {path}. Edit the map manually.")


def rebase_model_map(path: Path, from_version: str) -> str:
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ModelConfigError("Cannot read the model map.") from exc
    user = _parse_yaml(source)
    _build_map(user)
    base = _parse_yaml(historical_models_yaml(from_version))
    merged = _merge(base, user, _parse_yaml(default_models_yaml()))
    if isinstance(base, dict) and isinstance(user, dict) and isinstance(merged, dict):

        def aliases(data: dict) -> set[str]:
            return {
                alias for route in data["routes"].values() for alias in route.get("aliases", [])
            }

        removed = aliases(base) - aliases(user)
        for route in merged["routes"].values():
            if "aliases" in route:
                route["aliases"] = [alias for alias in route["aliases"] if alias not in removed]
    _build_map(merged)
    return yaml.safe_dump(merged, sort_keys=False, allow_unicode=True)
