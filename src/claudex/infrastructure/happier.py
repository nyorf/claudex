import os
import re
import shlex
import shutil
import subprocess  # nosec B404
import sys
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

from claudex.config.launch import gateway_environment
from claudex.infrastructure.gateway_settings import (
    GatewaySettingsError,
    GatewaySnapshot,
    _file_info,
    _locked,
    _matches_snapshot,
    _read,
    _write,
)
from claudex.infrastructure.terminal import _selection


def require_happier_platform() -> None:
    if sys.platform not in {"darwin", "linux"}:
        raise GatewaySettingsError("The Happier integration is available on macOS and Linux.")


def home_project_gateway_conflict(snapshot: GatewaySnapshot) -> bool:
    try:
        settings = _read(Path.home() / ".claude" / "settings.json")
    except GatewaySettingsError, OSError, RuntimeError:
        return False
    env = settings.get("env") if settings is not None else None
    if not isinstance(env, dict):
        return False
    token = env.get("ANTHROPIC_AUTH_TOKEN")
    gateway_env = snapshot.settings["env"]
    return (
        isinstance(token, str)
        and bool(token)
        and token != gateway_env["ANTHROPIC_AUTH_TOKEN"]
        and env.get("ANTHROPIC_BASE_URL") == gateway_env["ANTHROPIC_BASE_URL"]
    )


def _happier_settings(
    state_dir: Path, port: int, snapshot: GatewaySnapshot, helper: tuple[str, ...]
) -> tuple[dict, str, str]:
    if not helper or not Path(helper[0]).is_absolute():
        raise GatewaySettingsError("Claudex needs an installed executable to configure Happier.")
    model, effort, _ = _selection(snapshot)
    settings = deepcopy(snapshot.settings)
    env: dict[str, str] = settings["env"]
    if env.get("ANTHROPIC_BASE_URL") != f"http://127.0.0.1:{port}":
        raise GatewaySettingsError("The Happier gateway URL is invalid. Restart the proxy.")
    token = env.pop("ANTHROPIC_AUTH_TOKEN")
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("CLAUDE_CODE_EFFORT_LEVEL", None)
    fingerprint = sha256(token.encode("ascii")).hexdigest()
    settings["model"] = model
    settings["apiKeyHelper"] = shlex.join(
        [
            *helper,
            "_desktop-credential",
            "--state-dir",
            str(state_dir),
            "--port",
            str(port),
            "--fingerprint",
            fingerprint,
            "--require-gateway-url",
        ]
    )
    return settings, effort, fingerprint


def configure_happier(
    state_dir: Path, port: int, snapshot: GatewaySnapshot, helper: tuple[str, ...]
) -> Path:
    require_happier_platform()
    state_dir = state_dir.expanduser().absolute()
    settings, effort, fingerprint = _happier_settings(state_dir, port, snapshot, helper)
    parent = state_dir / "happier"
    legacy = parent / f"{port}-{fingerprint}"
    binding = sha256(snapshot.binding.encode()).hexdigest()
    with (
        _locked(parent, "configure.lock", private=True),
    ):
        use_legacy = False
        if legacy.exists():
            with _locked(legacy, "settings.lock", private=True):
                marker = _read(legacy / "recovery-binding.json", private=True)
                use_legacy = marker is None or marker == {"binding": snapshot.binding}
        config = legacy if use_legacy else parent / f"{port}-binding-{binding}"
        with _locked(config, "settings.lock", private=True):
            marker = _read(config / "recovery-binding.json", private=True)
            if marker is not None and marker != {"binding": snapshot.binding}:
                raise GatewaySettingsError(
                    "This Happier configuration was recovered for another gateway. "
                    "Choose a different configuration or resume it explicitly."
                )
            path = config / "settings.json"
            _file_info(path, private=True)
            existing = _read(path, private=True)
            if existing is not None:
                if "theme" in existing and "theme" not in settings:
                    settings["theme"] = existing["theme"]
                previous = deepcopy(existing)
                previous["apiKeyHelper"] = settings["apiKeyHelper"]
                previous_env = previous.get("env")
                if (
                    isinstance(previous_env, dict)
                    and previous_env.get("CLAUDE_CODE_EFFORT_LEVEL") == effort
                ):
                    previous_env.pop("CLAUDE_CODE_EFFORT_LEVEL")
                if previous != settings:
                    raise GatewaySettingsError(
                        "Happier's Claudex settings changed. Restore them before configuring again."
                    )
            if existing != settings:
                _write(path, settings)
    return config


def _check_legacy_helper(value: object, state_dir: Path, port: int) -> None:
    if not isinstance(value, str):
        raise GatewaySettingsError("The Happier credential helper is not managed by Claudex.")
    try:
        parts = shlex.split(value)
    except ValueError:
        raise GatewaySettingsError("The Happier credential helper is invalid.") from None
    if len(parts) < 9:
        raise GatewaySettingsError("The Happier credential helper is not managed by Claudex.")
    command, state_flag, saved_state, port_flag, saved_port, flag, fingerprint, url_flag = parts[
        -8:
    ]
    if (
        not Path(parts[0]).is_absolute()
        or command != "_desktop-credential"
        or state_flag != "--state-dir"
        or Path(saved_state).expanduser().absolute() != state_dir
        or port_flag != "--port"
        or saved_port != str(port)
        or flag != "--fingerprint"
        or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None
        or url_flag != "--require-gateway-url"
    ):
        raise GatewaySettingsError("The Happier credential helper is not managed by Claudex.")


def _validate_recovery_config(parent: Path, config: Path, port: int) -> None:
    valid_name = re.fullmatch(rf"{port}-(?:binding-)?[0-9a-f]{{64}}", config.name)
    if config.parent != parent or valid_name is None:
        raise GatewaySettingsError("Choose a Claudex-managed Happier configuration directory.")
    if not config.exists():
        raise GatewaySettingsError("The Happier configuration directory does not exist.")


def recover_happier(
    state_dir: Path,
    port: int,
    snapshot: GatewaySnapshot,
    helper: tuple[str, ...],
    config: Path,
    *,
    allow_shared: bool = False,
) -> int:
    require_happier_platform()
    state_dir = state_dir.expanduser().absolute()
    config = config.expanduser().absolute()
    parent = state_dir / "happier"
    _validate_recovery_config(parent, config, port)

    settings, effort, _ = _happier_settings(state_dir, port, snapshot, helper)
    with (
        _locked(state_dir / "gateways", "gateway.lock", private=True),
        _locked(parent, "configure.lock", private=True),
        _locked(config, "settings.lock", private=True),
    ):
        record = _read(state_dir / "gateways" / f"{port}.json", private=True)
        token = snapshot.settings["env"]["ANTHROPIC_AUTH_TOKEN"]
        if (
            record is None
            or record.get("binding") != snapshot.binding
            or record.get("token") != token
            or not _matches_snapshot(record, snapshot)
        ):
            raise GatewaySettingsError(
                "The saved gateway changed. Check the profile and try again."
            )
        path = config / "settings.json"
        existing = _read(path, private=True)
        if existing is None:
            raise GatewaySettingsError("The Happier settings file does not exist.")
        _check_legacy_helper(existing.get("apiKeyHelper"), state_dir, port)
        if "theme" in existing and "theme" not in settings:
            settings["theme"] = existing["theme"]
        previous = deepcopy(existing)
        previous["apiKeyHelper"] = settings["apiKeyHelper"]
        previous_env = previous.get("env")
        if (
            isinstance(previous_env, dict)
            and previous_env.get("CLAUDE_CODE_EFFORT_LEVEL") == effort
        ):
            previous_env.pop("CLAUDE_CODE_EFFORT_LEVEL")
        if previous != settings:
            raise GatewaySettingsError(
                "Happier's settings differ from the selected gateway. Review them before recovery."
            )
        count = sum(1 for _ in config.glob("projects/*/*.jsonl"))
        marker_path = config / "recovery-binding.json"
        marker = _read(marker_path, private=True)
        if marker is not None and (
            set(marker) != {"binding"} or not isinstance(marker.get("binding"), str)
        ):
            raise GatewaySettingsError("The Happier recovery binding is invalid.")
        binding = sha256(snapshot.binding.encode()).hexdigest()
        changed_binding = (marker is not None and marker["binding"] != snapshot.binding) or (
            marker is None
            and "-binding-" in config.name
            and config.name != f"{port}-binding-{binding}"
        )
        if existing != settings or changed_binding:
            if count > 1 and not allow_shared:
                raise GatewaySettingsError(
                    f"This Happier configuration contains {count} transcripts. "
                    "Confirm that all sessions may use the selected profile."
                )
            backup = config / "settings.before-recovery.json"
            if _read(backup, private=True) is None:
                _write(backup, existing)
        if marker != {"binding": snapshot.binding}:
            _write(marker_path, {"binding": snapshot.binding})
        if existing != settings:
            _write(path, settings)
    return count


def claude_path(claude_bin: str) -> Path:
    executable = shutil.which(claude_bin)
    if executable is None:
        raise GatewaySettingsError(
            "Claude Code was not found. Install it or set CLAUDEX_CLAUDE_BIN."
        )
    return Path(executable).absolute()


def happier_path() -> str:
    configured = os.environ.get("CLAUDEX_HAPPIER_BIN")
    executable = shutil.which(configured or "happier")
    if executable is None and configured is None:
        candidate = Path.home() / ".happier" / "bin" / "happier"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            executable = str(candidate)
    if executable is None:
        raise GatewaySettingsError("Happier was not found. Install Happier and try again.")
    return executable


def launch_happier(config: Path, executable: str, claude: Path, port: int) -> int:
    return _launch_happier(config, [executable, "claude", "--auth", "native"], claude, port)


def resume_happier(config: Path, executable: str, claude: Path, port: int, session_id: str) -> int:
    return _launch_happier(config, [executable, "resume", session_id], claude, port)


def _launch_happier(config: Path, command: list[str], claude: Path, port: int) -> int:
    env = gateway_environment(os.environ, {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}"})
    env.pop("ANTHROPIC_OAUTH_TOKEN", None)
    env["CLAUDE_CONFIG_DIR"] = str(config)
    env["HAPPIER_CLAUDE_PATH"] = str(claude)
    try:
        result = subprocess.run(  # noqa: S603  # nosec B603
            command, env=env, check=False
        )
    except OSError:
        raise GatewaySettingsError("Could not start Happier. Check its installation.") from None
    return 128 - result.returncode if result.returncode < 0 else result.returncode
