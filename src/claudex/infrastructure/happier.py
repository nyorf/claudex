import os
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


def configure_happier(
    state_dir: Path, port: int, snapshot: GatewaySnapshot, helper: tuple[str, ...]
) -> Path:
    require_happier_platform()
    state_dir = state_dir.expanduser().absolute()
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
    parent = state_dir / "happier"
    config = parent / f"{port}-{fingerprint}"
    with (
        _locked(parent, "configure.lock", private=True),
        _locked(config, "settings.lock", private=True),
    ):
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
    env = gateway_environment(os.environ, {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}"})
    env.pop("ANTHROPIC_OAUTH_TOKEN", None)
    env["CLAUDE_CONFIG_DIR"] = str(config)
    env["HAPPIER_CLAUDE_PATH"] = str(claude)
    try:
        result = subprocess.run(  # noqa: S603  # nosec B603
            [executable, "claude", "--auth", "native"], env=env, check=False
        )
    except OSError:
        raise GatewaySettingsError("Could not start Happier. Check its installation.") from None
    return 128 - result.returncode if result.returncode < 0 else result.returncode
