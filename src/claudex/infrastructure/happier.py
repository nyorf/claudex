import os
import re
import shlex
import shutil
import stat
import subprocess  # nosec B404
import sys
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from tempfile import NamedTemporaryFile

from claudex.config.launch import gateway_environment
from claudex.infrastructure.gateway_settings import (
    GatewaySettingsError,
    GatewaySnapshot,
    _file_info,
    _locked,
    _matches_snapshot,
    _open_regular,
    _read,
    _write,
)
from claudex.infrastructure.terminal import _selection


class HappierRefreshError(GatewaySettingsError):
    pass


def _discovery_path(state_dir: Path, port: int) -> Path:
    return state_dir / "happier" / "discovery" / str(port) / "model-discovery.sh"


def _discovery_command(state_dir: Path, port: int) -> str:
    return shlex.join(("/bin/sh", str(_discovery_path(state_dir, port))))


def _private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, exist_ok=True)
    _check_private_directory(path)


def _check_private_directory(path: Path) -> None:
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
        or info.st_uid != os.getuid()
    ):
        raise GatewaySettingsError("The Happier discovery directory is not private.")


def _read_private_settings(path: Path) -> dict | None:
    info = _file_info(path, private=True)
    if info is not None and info.st_uid != os.getuid():
        raise GatewaySettingsError("The Happier settings file is not private.")
    return _read(path, private=True)


def _discovery_script(port: int, token: object) -> bytes:
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{40,128}", token):
        raise GatewaySettingsError("The Happier credential is invalid.")
    return (
        "#!/bin/sh\n"
        "set +vx\n"
        f'[ "${{ANTHROPIC_BASE_URL-}}" = "http://127.0.0.1:{port}" ] || exit 1\n'
        f"printf '%s\\n' '{token}'\n"
    ).encode("ascii")


def _verify_discovery(path: Path, expected: bytes) -> bool:
    info = _file_info(path, private=True)
    if info is None:
        return False
    if info.st_uid != os.getuid():
        raise GatewaySettingsError("The Happier discovery helper is not private.")
    with open(path, "rb", opener=_open_regular) as file:
        if file.read(len(expected) + 1) != expected:
            raise GatewaySettingsError("The Happier discovery helper was changed.")
    return True


def _prepare_discovery(state_dir: Path, port: int, token: str) -> str:
    path = _discovery_path(state_dir, port)
    expected = _discovery_script(port, token)
    for directory in (state_dir / "happier", path.parent.parent, path.parent):
        _private_directory(directory)
    if not _verify_discovery(path, expected):
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(dir=path.parent, delete=False, mode="wb") as file:
                temporary = Path(file.name)
                os.fchmod(file.fileno(), 0o600)
                file.write(expected)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
            if not _verify_discovery(path, expected):
                raise GatewaySettingsError("The Happier discovery helper is missing.")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return _discovery_command(state_dir, port)


def _config_for_port(config: Path, port: int) -> bool:
    return (
        config.name == str(port)
        or re.fullmatch(rf"{port}-(?:binding-)?[0-9a-f]{{64}}", config.name) is not None
    )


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
    return (
        isinstance(token, str)
        and bool(token)
        and token not in (snapshot.happier_token, snapshot.settings["env"]["ANTHROPIC_AUTH_TOKEN"])
        and env.get("ANTHROPIC_BASE_URL") == snapshot.settings["env"]["ANTHROPIC_BASE_URL"]
    )


def _happier_settings(port: int, snapshot: GatewaySnapshot) -> dict:
    token = snapshot.happier_token
    if not isinstance(token, str) or not token:
        raise GatewaySettingsError("The gateway has no Happier credential. Restart the proxy.")
    model, _, _ = _selection(snapshot)
    settings = deepcopy(snapshot.settings)
    env = settings["env"]
    if env.get("ANTHROPIC_BASE_URL") != f"http://127.0.0.1:{port}":
        raise GatewaySettingsError("The Happier gateway URL is invalid. Restart the proxy.")
    env["ANTHROPIC_AUTH_TOKEN"] = token
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("CLAUDE_CODE_EFFORT_LEVEL", None)
    settings["model"] = model
    return settings


def _managed_helper(value: object, state_dir: Path, port: int) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parts = shlex.split(value)
    except ValueError:
        return False
    if len(parts) != 9 and not (len(parts) == 12 and parts[1:4] == ["-I", "-m", "claudex"]):
        return False
    command, state_flag, saved_state, port_flag, saved_port, flag, fingerprint, url_flag = parts[
        -8:
    ]
    return (
        Path(parts[0]).is_absolute()
        and command == "_desktop-credential"
        and state_flag == "--state-dir"
        and Path(saved_state) == state_dir
        and port_flag == "--port"
        and saved_port == str(port)
        and flag == "--fingerprint"
        and re.fullmatch(r"[0-9a-f]{64}", fingerprint) is not None
        and url_flag == "--require-gateway-url"
    )


def _check_managed_helper(
    helper: object, state_dir: Path, port: int, token: object, expected: str, *, legacy: bool
) -> None:
    if helper is None or helper == _discovery_command(state_dir, port):
        if token != expected:
            raise GatewaySettingsError("The Happier settings lack a managed credential.")
    elif not legacy or not _managed_helper(helper, state_dir, port):
        raise GatewaySettingsError("The Happier credential helper is not managed by Claudex.")


def _helper_environment(settings: dict, port: int) -> dict:
    env = settings.get("env")
    if not isinstance(env, dict) or env.get("ANTHROPIC_BASE_URL") != f"http://127.0.0.1:{port}":
        raise GatewaySettingsError("The Happier configuration uses another gateway.")
    conflicts = (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_OAUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_CUSTOM_HEADERS",
    )
    if any(env.get(key) for key in conflicts):
        raise GatewaySettingsError("The Happier configuration has a different credential.")
    return env


def _refresh_config(
    config: Path, state_dir: Path, port: int, settings: dict, *, create: bool = False
) -> None:
    legacy = config.name != str(port)
    if config.exists() or config.is_symlink():
        _check_private_directory(config)
    with _locked(config, "settings.lock", private=True):
        path = config / "settings.json"
        existing = _read_private_settings(path)
        if existing is None:
            if not create:
                raise GatewaySettingsError("The Happier settings file does not exist.")
            settings = deepcopy(settings)
            settings["apiKeyHelper"] = _prepare_discovery(
                state_dir, port, settings["env"]["ANTHROPIC_AUTH_TOKEN"]
            )
            _write(path, settings)
            return
        env = _helper_environment(existing, port)
        helper = existing.get("apiKeyHelper")
        expected_token = settings["env"]["ANTHROPIC_AUTH_TOKEN"]
        if env.get("ANTHROPIC_AUTH_TOKEN") and env["ANTHROPIC_AUTH_TOKEN"] != expected_token:
            raise GatewaySettingsError("The Happier configuration has a different credential.")
        _check_managed_helper(
            helper, state_dir, port, env.get("ANTHROPIC_AUTH_TOKEN"), expected_token, legacy=legacy
        )
        updated = deepcopy(existing)
        updated["apiKeyHelper"] = _prepare_discovery(state_dir, port, expected_token)
        updated.update({key: deepcopy(value) for key, value in settings.items() if key != "env"})
        updated_env = updated["env"]
        updated_env.pop("CLAUDE_CODE_EFFORT_LEVEL", None)
        updated_env.pop("CLAUDE_CODE_AUTO_MODE_MODEL", None)
        updated_env.pop("ANTHROPIC_API_KEY", None)
        updated_env.update(settings["env"])
        if updated != existing:
            if helper != _discovery_command(state_dir, port):
                backup = config / "settings.before-discovery.json"
                if _read_private_settings(backup) is None:
                    _write(backup, existing)
            if legacy:
                backup = config / "settings.before-recovery.json"
                if _read_private_settings(backup) is None:
                    _write(backup, existing)
            _write(path, updated)


def _check_snapshot(state_dir: Path, port: int, snapshot: GatewaySnapshot) -> None:
    record = _read(state_dir / "gateways" / f"{port}.json", private=True)
    if (
        record is None
        or record.get("binding") != snapshot.binding
        or record.get("token") != snapshot.settings["env"]["ANTHROPIC_AUTH_TOKEN"]
        or not _matches_snapshot(record, snapshot)
    ):
        raise GatewaySettingsError("The saved gateway changed. Check the profile and try again.")


def configure_happier(
    state_dir: Path,
    port: int,
    snapshot: GatewaySnapshot,
    *,
    warn: Callable[[str], None] | None = None,
) -> Path:
    require_happier_platform()
    state_dir = state_dir.expanduser().absolute()
    parent = state_dir / "happier"
    settings = _happier_settings(port, snapshot)
    config = parent / str(port)
    with (
        _locked(state_dir / "gateways", "gateway.lock", private=True),
        _locked(parent, "configure.lock", private=True),
    ):
        _check_snapshot(state_dir, port, snapshot)
        _refresh_config(config, state_dir, port, settings, create=True)
    try:
        refresh_happier(state_dir, port, snapshot)
    except HappierRefreshError as exc:
        if warn is not None:
            warn(str(exc))
    return config


def refresh_happier(state_dir: Path, port: int, snapshot: GatewaySnapshot) -> None:
    require_happier_platform()
    state_dir = state_dir.expanduser().absolute()
    parent = state_dir / "happier"
    if not parent.exists():
        return
    settings = _happier_settings(port, snapshot)
    with (
        _locked(state_dir / "gateways", "gateway.lock", private=True),
        _locked(parent, "configure.lock", private=True),
    ):
        _check_snapshot(state_dir, port, snapshot)
        skipped = 0
        for config in parent.iterdir():
            if not _config_for_port(config, port):
                continue
            try:
                _refresh_config(config, state_dir, port, settings)
            except GatewaySettingsError, OSError:
                skipped += 1
        if skipped:
            raise HappierRefreshError(
                f"Could not refresh {skipped} Happier configurations. "
                "Review their settings and permissions before resuming."
            )


def recover_happier(
    state_dir: Path,
    port: int,
    snapshot: GatewaySnapshot,
    config: Path,
) -> None:
    require_happier_platform()
    state_dir = state_dir.expanduser().absolute()
    config = config.expanduser().absolute()
    parent = state_dir / "happier"
    if config.parent != parent or not _config_for_port(config, port):
        raise GatewaySettingsError("Choose a Claudex-managed Happier configuration directory.")
    if not config.exists():
        raise GatewaySettingsError("The Happier configuration directory does not exist.")
    settings = _happier_settings(port, snapshot)
    with (
        _locked(state_dir / "gateways", "gateway.lock", private=True),
        _locked(parent, "configure.lock", private=True),
    ):
        _check_snapshot(state_dir, port, snapshot)
        _refresh_config(config, state_dir, port, settings)


def _remove_config_helper(config: Path, state_dir: Path, port: int) -> bool:
    _check_private_directory(config)
    with _locked(config, "settings.lock", private=True):
        path = config / "settings.json"
        settings = _read_private_settings(path)
        if settings is None or settings.get("apiKeyHelper") is None:
            return False
        if settings["apiKeyHelper"] != _discovery_command(state_dir, port):
            raise GatewaySettingsError("The Happier credential helper is not managed by Claudex.")
        env = _helper_environment(settings, port)
        expected = _discovery_script(port, env.get("ANTHROPIC_AUTH_TOKEN"))
        helper = _discovery_path(state_dir, port)
        for directory in (helper.parent.parent, helper.parent):
            if directory.exists() or directory.is_symlink():
                _check_private_directory(directory)
        _verify_discovery(helper, expected)
        del settings["apiKeyHelper"]
        _write(path, settings)
        return True


def remove_discovery_helper(state_dir: Path, port: int) -> int:
    require_happier_platform()
    state_dir = state_dir.expanduser().absolute()
    parent = state_dir / "happier"
    if not parent.exists():
        return 0
    count = 0
    skipped = 0
    with _locked(parent, "configure.lock", private=True):
        _check_private_directory(parent)
        for config in parent.iterdir():
            if not _config_for_port(config, port):
                continue
            try:
                if _remove_config_helper(config, state_dir, port):
                    count += 1
            except GatewaySettingsError, OSError:
                skipped += 1
    if skipped:
        raise GatewaySettingsError(
            f"Could not remove the discovery helper from {skipped} Happier configurations."
        )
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
