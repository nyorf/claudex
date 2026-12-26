import json
import shlex
import sys
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudex import cli
from claudex.config.launch import Launch
from claudex.domain.models import ModelRoute
from claudex.infrastructure.gateway_settings import (
    GatewaySettingsError,
    GatewaySettingsStore,
    GatewaySnapshot,
)
from claudex.infrastructure.happier import configure_happier


def _snapshot(token: str = "s" * 48, port: int = 8765, effort: str = "high") -> GatewaySnapshot:
    route = ModelRoute("gpt-synthetic", "Synthetic", 872_000, {"high": "high", "max": "max"})
    launch = Launch("claudex-opus", {"claudex-opus": route}, 872_000, "test")
    settings = launch.persistent_settings(f"http://127.0.0.1:{port}", token, effort, environ={})
    return GatewaySnapshot(settings, "binding", None)


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
def test_happier_uses_private_settings_without_exposing_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = _snapshot()
    original_settings = deepcopy(snapshot.settings)
    monkeypatch.setenv("CLAUDEX_STATE_DIR", str(tmp_path / "state folder"))
    monkeypatch.setenv("CLAUDEX_CLAUDE_BIN", "claude")
    monkeypatch.delenv("CLAUDEX_HAPPIER_BIN", raising=False)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "unrelated-secret")
    monkeypatch.setenv("ANTHROPIC_OAUTH_TOKEN", "unrelated-oauth")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "unrelated-code-oauth")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://example.com")
    monkeypatch.setenv("ANTHROPIC_DEFAULT_OPUS_MODEL", "wrong")
    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "low")
    monkeypatch.setattr(cli, "_acquire_proxy", lambda *_: snapshot)
    monkeypatch.setattr(cli, "_desktop_helper_command", lambda: (sys.executable, "-m", "claudex"))
    monkeypatch.setattr(sys, "argv", ["claudex", "happier"])

    def which(binary: str) -> str:
        return f"/test/bin/{binary}"

    seen = {}

    def run(command: list[str], *, env: dict[str, str], check: bool) -> SimpleNamespace:
        seen["command"] = command
        seen["env"] = env
        assert check is False
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("claudex.infrastructure.happier.shutil.which", which)
    monkeypatch.setattr("claudex.infrastructure.happier.subprocess.run", run)
    assert cli.main() == 0
    assert seen["command"] == ["/test/bin/happier", "claude", "--auth", "native"]
    env = seen["env"]
    assert "ANTHROPIC_AUTH_TOKEN" not in env
    assert "ANTHROPIC_OAUTH_TOKEN" not in env
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8765"
    assert "ANTHROPIC_DEFAULT_OPUS_MODEL" not in env
    assert "CLAUDE_CODE_EFFORT_LEVEL" not in env
    assert env["HAPPIER_CLAUDE_PATH"] == "/test/bin/claude"
    directory = Path(env["CLAUDE_CONFIG_DIR"])
    settings = json.loads((directory / "settings.json").read_text())
    assert directory.stat().st_mode & 0o777 == 0o700
    assert (directory / "settings.json").stat().st_mode & 0o777 == 0o600
    assert settings["modelSettings"]["claudex-opus"]["autoCompactWindow"] == 872_000
    assert "CLAUDE_CODE_EFFORT_LEVEL" not in settings["env"]
    assert settings["modelSettings"]["claudex-opus"]["effortLevel"] == "high"
    assert snapshot.settings == original_settings
    assert "ANTHROPIC_AUTH_TOKEN" not in settings["env"]
    assert "s" * 48 not in json.dumps(settings)
    helper = shlex.split(settings["apiKeyHelper"])
    assert "_desktop-credential" in helper and "--fingerprint" in helper
    assert "--require-gateway-url" in helper
    assert "s" * 48 not in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
@pytest.mark.parametrize("effort", ["high", "max"])
def test_happier_migrates_previous_generated_effort_without_changing_other_settings(
    tmp_path: Path, effort: str
) -> None:
    snapshot = _snapshot(effort=effort)
    original_settings = deepcopy(snapshot.settings)
    config = configure_happier(tmp_path, 8765, snapshot, (sys.executable,))
    path = config / "settings.json"
    expected = json.loads(path.read_text())
    legacy = deepcopy(expected)
    legacy["theme"] = "dark"
    legacy["env"]["CLAUDE_CODE_EFFORT_LEVEL"] = effort
    path.write_text(json.dumps(legacy))

    assert configure_happier(tmp_path, 8765, snapshot, (sys.executable,)) == config
    refreshed = json.loads(path.read_text())
    expected["theme"] = "dark"
    assert refreshed == expected
    assert "CLAUDE_CODE_EFFORT_LEVEL" not in refreshed["env"]
    assert snapshot.settings == original_settings

    legacy["env"]["CLAUDE_CODE_EFFORT_LEVEL"] = "medium"
    path.write_text(json.dumps(legacy))
    with pytest.raises(GatewaySettingsError, match="settings changed"):
        configure_happier(tmp_path, 8765, snapshot, (sys.executable,))
    assert json.loads(path.read_text()) == legacy


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
def test_happier_config_detects_conflicts_and_rotated_credentials(tmp_path: Path) -> None:
    state = tmp_path / "state"
    first = configure_happier(state, 8765, _snapshot(), (sys.executable,))
    assert first == configure_happier(state, 8765, _snapshot(), (sys.executable,))
    assert first == configure_happier(state, 8765, _snapshot(), ("/other/claudex",))
    current = json.loads((first / "settings.json").read_text())
    assert shlex.split(current["apiKeyHelper"])[0] == "/other/claudex"
    second = configure_happier(state, 8765, _snapshot("n" * 48), (sys.executable,))
    assert first != second
    settings_file = first / "settings.json"
    settings = json.loads(settings_file.read_text())
    settings["model"] = "edited"
    settings_file.write_text(json.dumps(settings))
    with pytest.raises(GatewaySettingsError, match="settings changed"):
        configure_happier(state, 8765, _snapshot(), (sys.executable,))


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
@pytest.mark.parametrize("port", [8765, 18765])
def test_configure_happier_entry_point_pins_helper_to_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], port: int
) -> None:
    state = tmp_path / "state folder"
    store = GatewaySettingsStore(state)
    token = store.load(port, "registration")
    snapshot = _snapshot(token, port)
    store.publish(port, "registration", token, snapshot.settings)
    monkeypatch.setenv("CLAUDEX_STATE_DIR", str(state))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli, "ensure_gateway", lambda *_: store.snapshot(port))
    monkeypatch.setattr(cli, "_desktop_helper_command", lambda: (sys.executable, "-m", "claudex"))
    monkeypatch.setattr(cli, "claude_path", lambda _: Path("/test/claude"))
    monkeypatch.setattr(sys, "argv", ["claudex", "configure", "happier", "--port", str(port)])
    assert cli.main() == 0
    output = capsys.readouterr()
    assert token not in output.out + output.err
    assert f"ANTHROPIC_BASE_URL  http://127.0.0.1:{port}" in output.out
    assert "https://github.com/nyorf/claudex/wiki/Happier" in output.out
    config = state / "happier" / f"{port}-{sha256(token.encode()).hexdigest()}"
    assert str(config) in output.out
    settings_path = config / "settings.json"
    settings = json.loads(settings_path.read_text())
    settings["theme"] = "dark"
    settings["apiKeyHelper"] = "/old/claudex _desktop-credential"
    settings_path.write_text(json.dumps(settings))
    assert cli.main() == 0
    refreshed = capsys.readouterr()
    assert str(config) in refreshed.out
    assert token not in refreshed.out + refreshed.err
    settings = json.loads(settings_path.read_text())
    assert settings["theme"] == "dark"
    assert shlex.split(settings["apiKeyHelper"])[0] == sys.executable
    arguments = shlex.split(settings["apiKeyHelper"])
    helper_arguments = arguments[arguments.index("_desktop-credential") + 1 :]
    for wrong_url in (None, "https://api.anthropic.com", f"http://127.0.0.1:{port + 1}"):
        if wrong_url is None:
            monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
        else:
            monkeypatch.setenv("ANTHROPIC_BASE_URL", wrong_url)
        assert cli._desktop_credential(helper_arguments) == 1
        denied = capsys.readouterr()
        assert token not in denied.out + denied.err
        assert "claudex configure happier" in denied.err
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{port}")
    assert cli._desktop_credential(helper_arguments) == 0
    assert capsys.readouterr().out.strip() == token
    assert (
        cli._desktop_credential(
            ["--state-dir", str(state), "--port", str(port), "--fingerprint", "0" * 64]
        )
        == 1
    )
    denied = capsys.readouterr()
    assert token not in denied.out + denied.err


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
@pytest.mark.parametrize(
    ("case", "warn"),
    [
        ("different", True),
        ("same", False),
        ("empty", False),
        ("different_url", False),
        ("missing", False),
        ("unreadable", False),
        ("invalid", False),
    ],
)
def test_configure_happier_warns_about_conflicting_home_project_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    warn: bool,
) -> None:
    state = tmp_path / "state"
    store = GatewaySettingsStore(state)
    token = store.load(8765, "registration")
    snapshot = _snapshot(token)
    store.publish(8765, "registration", token, snapshot.settings)
    home_settings = tmp_path / ".claude" / "settings.json"
    old_token = "stale-synthetic-token"
    env = {
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:8765",
        "ANTHROPIC_AUTH_TOKEN": old_token,
    }
    if case == "same":
        env["ANTHROPIC_AUTH_TOKEN"] = token
    elif case == "empty":
        env["ANTHROPIC_AUTH_TOKEN"] = ""
    elif case == "different_url":
        env["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:18765"
    if case == "unreadable":
        home_settings.parent.write_text("not a directory")
    elif case != "missing":
        home_settings.parent.mkdir()
        home_settings.write_text("invalid" if case == "invalid" else json.dumps({"env": env}))
    original = home_settings.read_bytes() if home_settings.is_file() else None
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "different-claude-config"))
    monkeypatch.setenv("CLAUDEX_STATE_DIR", str(state))
    monkeypatch.setattr(cli, "ensure_gateway", lambda *_: store.snapshot(8765))
    monkeypatch.setattr(cli, "_desktop_helper_command", lambda: (sys.executable, "-m", "claudex"))
    monkeypatch.setattr(cli, "claude_path", lambda _: Path("/test/claude"))
    monkeypatch.setattr(sys, "argv", ["claudex", "configure", "happier"])

    assert cli.main() == 0
    output = capsys.readouterr()
    assert ("~/.claude/settings.json" in output.err) is warn
    if warn:
        assert "project subfolder" in output.err
    assert token not in output.out + output.err
    assert old_token not in output.out + output.err
    assert (home_settings.read_bytes() if home_settings.is_file() else None) == original


@pytest.mark.parametrize("arguments", [["happier"], ["configure", "happier"]])
def test_happier_rejects_unsupported_platform_before_gateway_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
) -> None:
    monkeypatch.setenv("CLAUDEX_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", ["claudex", *arguments])

    def unexpected(*_args: object, **_kwargs: object) -> None:
        pytest.fail("The unsupported platform started client or gateway work")

    monkeypatch.setattr(cli, "happier_path", unexpected)
    monkeypatch.setattr(cli, "claude_path", unexpected)
    monkeypatch.setattr(cli, "_acquire_proxy", unexpected)
    monkeypatch.setattr(cli, "ensure_gateway", unexpected)
    assert cli.main() == 1
    assert "available on macOS and Linux" in capsys.readouterr().err
    assert not (tmp_path / "state").exists()
