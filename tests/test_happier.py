import json
import os
import shlex
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudex import cli
from claudex.config.launch import Launch
from claudex.domain.models import ModelRoute
from claudex.infrastructure.gateway_settings import (
    GatewayLaunch,
    GatewaySettingsError,
    GatewaySettingsStore,
    GatewaySnapshot,
)
from claudex.infrastructure.happier import (
    configure_happier,
    recover_happier,
    refresh_happier,
    remove_discovery_helper,
)


def _snapshot(state: Path, *, binding: str = "binding-a", port: int = 8765) -> GatewaySnapshot:
    store = GatewaySettingsStore(state)
    token = store.load(port, binding)
    route = ModelRoute("gpt-synthetic", "Synthetic", 872_000, {"high": "high"})
    launch = Launch("claudex-opus", {"claudex-opus": route}, 872_000, "test")
    settings = launch.persistent_settings(f"http://127.0.0.1:{port}", token, "high", environ={})
    store.publish(port, binding, token, settings, happier_token="h" * 48)
    return store.snapshot(port)


def _legacy(
    state: Path, port: int, name: str, snapshot: GatewaySnapshot, *, helper: str | None = None
) -> Path:
    config = state / "happier" / name
    config.parent.mkdir(mode=0o700, exist_ok=True)
    config.mkdir(mode=0o700)
    settings = deepcopy(snapshot.settings)
    settings["env"].pop("ANTHROPIC_AUTH_TOKEN")
    settings["env"].pop("ANTHROPIC_API_KEY", None)
    settings["env"].pop("CLAUDE_CODE_EFFORT_LEVEL", None)
    settings["apiKeyHelper"] = helper or shlex.join(
        [
            sys.executable,
            "_desktop-credential",
            "--state-dir",
            str(state),
            "--port",
            str(port),
            "--fingerprint",
            "a" * 64,
            "--require-gateway-url",
        ]
    )
    settings["theme"] = "dark"
    (config / "settings.json").write_text(json.dumps(settings))
    (config / "settings.json").chmod(0o600)
    return config


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
def test_configure_canonical_port_and_refresh_legacy_sessions(tmp_path: Path) -> None:
    state = tmp_path / "state"
    snapshot = _snapshot(state)
    config = configure_happier(state, 8765, snapshot)
    assert config == state / "happier" / "8765"
    settings = json.loads((config / "settings.json").read_text())
    assert settings["env"]["ANTHROPIC_AUTH_TOKEN"] == "h" * 48
    assert settings["apiKeyHelper"].startswith("/bin/sh ")
    assert (config / "settings.json").stat().st_mode & 0o777 == 0o600

    legacy = _legacy(state, 8765, "8765-" + "a" * 64, snapshot)
    bound = _legacy(state, 8765, "8765-binding-" + "b" * 64, snapshot)
    project = legacy / "projects" / "project"
    project.mkdir(parents=True)
    transcript = project / "session.jsonl"
    transcript.write_text("transcript")
    unrelated = state / "happier" / "different"
    unrelated.mkdir(mode=0o700)
    refresh_happier(state, 8765, snapshot)
    for directory in (legacy, bound):
        updated = json.loads((directory / "settings.json").read_text())
        assert updated["env"]["ANTHROPIC_AUTH_TOKEN"] == "h" * 48
        assert updated["apiKeyHelper"].startswith("/bin/sh ")
        assert updated["theme"] == "dark"
        assert json.loads((directory / "settings.before-recovery.json").read_text())["apiKeyHelper"]
        assert (directory / "settings.before-recovery.json").stat().st_mode & 0o777 == 0o600
    assert transcript.read_text() == "transcript"
    assert not (unrelated / "settings.json").exists()
    refresh_happier(state, 8765, snapshot)


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
def test_restarts_update_routes_and_keep_other_ports_and_original_backup(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    config = configure_happier(tmp_path, 8765, snapshot)
    legacy = _legacy(tmp_path, 8765, "8765-" + "b" * 64, snapshot)
    original = (legacy / "settings.json").read_bytes()
    other = _legacy(tmp_path, 8766, "8766-" + "a" * 64, _snapshot(tmp_path, port=8766))
    untouched = (other / "settings.json").read_bytes()
    refresh_happier(tmp_path, 8765, snapshot)
    store = GatewaySettingsStore(tmp_path)
    for index, window in enumerate((475_000, 872_000)):
        binding = f"new-route-{index}"
        primary = store.load(8765, binding)
        settings = deepcopy(snapshot.settings)
        settings["env"]["ANTHROPIC_AUTH_TOKEN"] = primary
        settings["modelSettings"]["claudex-opus"]["autoCompactWindow"] = window
        store.publish(8765, binding, primary, settings, happier_token=store.happier_token(8765))
        current = store.snapshot(8765)
        refresh_happier(tmp_path, 8765, current)
        assert configure_happier(tmp_path, 8765, current) == config
        for directory in (legacy, config):
            updated = json.loads((directory / "settings.json").read_bytes())
            assert updated["modelSettings"]["claudex-opus"]["autoCompactWindow"] == window
            assert updated["env"]["ANTHROPIC_AUTH_TOKEN"] == snapshot.happier_token
        assert json.loads((legacy / "settings.before-recovery.json").read_bytes()) == json.loads(
            original
        )
        assert (other / "settings.json").read_bytes() == untouched


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
def test_refresh_skips_conflicting_configs_and_recovery_reports_them(tmp_path: Path) -> None:
    state = tmp_path / "state"
    snapshot = _snapshot(state)
    good = _legacy(state, 8765, "8765-" + "a" * 64, snapshot)
    custom = _legacy(state, 8765, "8765-" + "b" * 64, snapshot, helper="/custom/helper")
    other = _legacy(state, 8765, "8765-" + "c" * 64, snapshot)
    old = json.loads((other / "settings.json").read_text())
    old["env"]["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:18765"
    (other / "settings.json").write_text(json.dumps(old))
    before = (custom / "settings.json").read_text()
    with pytest.raises(GatewaySettingsError, match="Could not refresh 2"):
        refresh_happier(state, 8765, snapshot)
    assert json.loads((good / "settings.json").read_text())["apiKeyHelper"].startswith("/bin/sh ")
    assert (custom / "settings.json").read_text() == before
    assert json.loads((other / "settings.json").read_text()) == old
    with pytest.raises(GatewaySettingsError, match="not managed"):
        recover_happier(state, 8765, snapshot, custom)
    with pytest.raises(GatewaySettingsError, match="another gateway"):
        recover_happier(state, 8765, snapshot, other)


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
@pytest.mark.parametrize(
    "name",
    [
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_CUSTOM_HEADERS",
        "ANTHROPIC_OAUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
    ],
)
def test_configure_preserves_legacy_foreign_credentials(tmp_path: Path, name: str) -> None:
    state = tmp_path / "state"
    snapshot = _snapshot(state)
    conflict = _legacy(state, 8765, "8765-" + "a" * 64, snapshot)
    settings_file = conflict / "settings.json"
    settings = json.loads(settings_file.read_text())
    settings["env"][name] = "foreign-credential"
    settings_file.write_text(json.dumps(settings))
    good = _legacy(state, 8765, "8765-" + "b" * 64, snapshot)
    warnings: list[str] = []
    assert (
        configure_happier(state, 8765, snapshot, warn=warnings.append) == state / "happier" / "8765"
    )
    assert len(warnings) == 1 and "Could not refresh 1" in warnings[0]
    assert "foreign-credential" not in warnings[0]
    assert json.loads(settings_file.read_text()) == settings
    assert json.loads((good / "settings.json").read_text())["apiKeyHelper"].startswith("/bin/sh ")
    with pytest.raises(GatewaySettingsError, match="different credential"):
        recover_happier(state, 8765, snapshot, conflict)


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
def test_refresh_rejects_stale_snapshot_and_symlinks(tmp_path: Path) -> None:
    state = tmp_path / "state"
    old = _snapshot(state)
    config = configure_happier(state, 8765, old)
    before = (config / "settings.json").read_text()
    new = _snapshot(state, binding="binding-b")
    with pytest.raises(GatewaySettingsError, match="saved gateway changed"):
        refresh_happier(state, 8765, old)
    assert (config / "settings.json").read_text() == before
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    (state / "happier" / ("8765-" + "d" * 64)).symlink_to(outside, target_is_directory=True)
    with pytest.raises(GatewaySettingsError, match="Could not refresh 1"):
        refresh_happier(state, 8765, new)
    assert not list(outside.iterdir())
    assert (
        json.loads((config / "settings.json").read_text())["env"]["ANTHROPIC_AUTH_TOKEN"]
        == "h" * 48
    )


def test_resume_happier_passes_original_session_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claudex.infrastructure.happier import resume_happier

    seen = {}

    def run(command, *, env, check):
        seen.update(command=command, env=env)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("claudex.infrastructure.happier.subprocess.run", run)
    assert resume_happier(tmp_path, "/test/happier", Path("/test/claude"), 8765, "session") == 0
    assert seen["command"] == ["/test/happier", "resume", "session"]
    assert seen["env"]["CLAUDE_CONFIG_DIR"] == str(tmp_path)
    assert seen["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8765"


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
def test_resume_cli_recovers_original_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    snapshot = _snapshot(state)
    store = GatewaySettingsStore(state)
    token = snapshot.settings["env"]["ANTHROPIC_AUTH_TOKEN"]
    launch = GatewayLaunch("work", "claudex-opus", "high", tmp_path / "map.yaml", False)
    store.publish(8765, "binding-a", token, snapshot.settings, launch, happier_token="h" * 48)
    snapshot = store.snapshot(8765)
    legacy = _legacy(state, 8765, "8765-" + "a" * 64, snapshot)
    project = legacy / "projects" / "example"
    project.mkdir(parents=True)
    (project / "session.jsonl").write_text("history")
    calls = []
    monkeypatch.setenv("CLAUDEX_STATE_DIR", str(state))
    monkeypatch.setattr(cli, "happier_path", lambda: "/test/happier")
    monkeypatch.setattr(cli, "claude_path", lambda _: Path("/test/claude"))
    monkeypatch.setattr(cli, "_desktop_helper_command", lambda: (sys.executable,))
    monkeypatch.setattr(cli, "_check_other_port", lambda *_: None)
    monkeypatch.setattr(cli, "_ensure_saved_happier_gateway", lambda *_: snapshot)
    monkeypatch.setattr(cli, "resume_happier", lambda *args: calls.append(args) or 0)
    args = [
        "claudex",
        "happier",
        "--resume",
        "session",
        "--config-dir",
        str(legacy),
        "--port",
        "8765",
        "--profile",
    ]
    monkeypatch.setattr(sys, "argv", [*args, "wrong"])
    assert cli.main() == 1
    assert "different profile" in capsys.readouterr().err
    assert not calls
    monkeypatch.setattr(sys, "argv", [*args, "work"])
    assert cli.main() == 0
    assert calls == [(legacy, "/test/happier", Path("/test/claude"), 8765, "session")]
    assert (project / "session.jsonl").read_text() == "history"
    assert json.loads((legacy / "settings.json").read_text())["apiKeyHelper"].startswith("/bin/sh ")


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
def test_happier_uses_private_settings_without_exposing_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = _snapshot(tmp_path / "state folder")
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
    assert settings["env"]["ANTHROPIC_AUTH_TOKEN"] == "h" * 48
    assert settings["apiKeyHelper"].startswith("/bin/sh ")
    assert "h" * 48 not in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
@pytest.mark.parametrize(
    ("case", "warn"),
    [
        ("different", True),
        ("same", False),
        ("ordinary", False),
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
    snapshot = _snapshot(state)
    token = snapshot.happier_token
    assert token is not None
    store = GatewaySettingsStore(state)
    home_settings = tmp_path / ".claude" / "settings.json"
    old_token = "stale-synthetic-token"
    env = {
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:8765",
        "ANTHROPIC_AUTH_TOKEN": old_token,
    }
    if case == "same":
        env["ANTHROPIC_AUTH_TOKEN"] = token
    elif case == "ordinary":
        env["ANTHROPIC_AUTH_TOKEN"] = snapshot.settings["env"]["ANTHROPIC_AUTH_TOKEN"]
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


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
def test_discovery_helper_guard_and_rollback(tmp_path: Path) -> None:
    state = tmp_path / "space ' $HOME ; (directory)"
    snapshot = _snapshot(state)
    config = configure_happier(state, 8765, snapshot)
    settings_path = config / "settings.json"
    settings = json.loads(settings_path.read_text())
    command = shlex.split(settings["apiKeyHelper"])
    helper = Path(command[1])
    assert command[0] == "/bin/sh"
    assert helper.stat().st_mode & 0o777 == 0o600
    base = "http://127.0.0.1:8765"
    for url in (
        None,
        "",
        "http://127.0.0.1:8766",
        "https://127.0.0.1:8765",
        "http://user@127.0.0.1:8765",
        "http://example.org:8765",
        base + "/",
        base + "?query",
        base + "#fragment",
    ):
        result = subprocess.run(  # noqa: S603
            command, env={} if url is None else {"ANTHROPIC_BASE_URL": url}, capture_output=True
        )
        assert result.returncode != 0
        assert result.stdout == b""
    result = subprocess.run(  # noqa: S603
        ["/bin/sh", "-c", settings["apiKeyHelper"]],
        env={"ANTHROPIC_BASE_URL": base},
        capture_output=True,
    )
    assert result.returncode == 0
    assert result.stdout.decode().strip() == snapshot.happier_token
    assert snapshot.happier_token not in settings["apiKeyHelper"]
    before = settings_path.stat().st_mtime_ns
    helper_before = helper.stat().st_mtime_ns
    refresh_happier(state, 8765, snapshot)
    assert settings_path.stat().st_mtime_ns == before
    assert helper.stat().st_mtime_ns == helper_before
    helper.unlink()
    refresh_happier(state, 8765, snapshot)
    assert helper.exists()
    assert settings_path.stat().st_mtime_ns == before
    assert remove_discovery_helper(state, 8765) == 1
    restored = json.loads(settings_path.read_text())
    assert "apiKeyHelper" not in restored
    assert restored["env"]["ANTHROPIC_AUTH_TOKEN"] == snapshot.happier_token
    assert helper.exists()
    assert remove_discovery_helper(state, 8765) == 0


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
def test_upgrade_token_only_settings_and_rollback_with_missing_helper(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    config = configure_happier(tmp_path, 8765, snapshot)
    path = config / "settings.json"
    original = json.loads(path.read_text())
    helper = Path(shlex.split(original.pop("apiKeyHelper"))[1])
    helper.unlink()
    original["theme"] = "dark"
    path.write_text(json.dumps(original))
    refresh_happier(tmp_path, 8765, snapshot)
    updated = json.loads(path.read_text())
    assert updated.pop("apiKeyHelper") == shlex.join(("/bin/sh", str(helper)))
    assert updated == original
    backup = config / "settings.before-discovery.json"
    assert json.loads(backup.read_text()) == original
    assert backup.stat().st_mode & 0o777 == 0o600
    helper.unlink()
    assert remove_discovery_helper(tmp_path, 8765) == 1
    assert json.loads(path.read_text()) == original


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
def test_modified_discovery_helper_leaves_settings_unchanged(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    config = configure_happier(tmp_path, 8765, snapshot)
    path = config / "settings.json"
    settings = json.loads(path.read_text())
    helper = Path(shlex.split(settings["apiKeyHelper"])[1])
    helper.write_text("changed")
    with pytest.raises(GatewaySettingsError):
        configure_happier(tmp_path, 8765, snapshot)
    assert json.loads(path.read_text()) == settings


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
def test_refresh_no_existing_config_does_not_create_helper(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    (tmp_path / "happier").mkdir(mode=0o700)
    refresh_happier(tmp_path, 8765, snapshot)
    parent = tmp_path / "happier"
    assert not (parent / "discovery").exists()
    assert not (parent / "8765").exists()
    (parent / "8765").mkdir(mode=0o700)
    with pytest.raises(GatewaySettingsError, match="Could not refresh"):
        refresh_happier(tmp_path, 8765, snapshot)
    assert not (parent / "discovery").exists()
    assert not (parent / "8765" / "settings.json").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
def test_legacy_only_refresh_preserves_transcript_and_backup(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    config = _legacy(tmp_path, 8765, "8765-" + "a" * 64, snapshot)
    old = json.loads((config / "settings.json").read_text())
    transcript = config / "projects" / "project" / "session.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("history")
    refresh_happier(tmp_path, 8765, snapshot)
    new = json.loads((config / "settings.json").read_text())
    assert new["apiKeyHelper"].startswith("/bin/sh ")
    assert json.loads((config / "settings.before-discovery.json").read_text()) == old
    assert json.loads((config / "settings.before-recovery.json").read_text()) == old
    assert not (tmp_path / "happier" / "8765").exists()
    assert transcript.read_text() == "history"
    assert remove_discovery_helper(tmp_path, 8765) == 1
    assert transcript.read_text() == "history"


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
@pytest.mark.parametrize("unsafe", ["symlink", "hardlink", "permissions"])
def test_discovery_refuses_unsafe_helper(tmp_path: Path, unsafe: str) -> None:
    snapshot = _snapshot(tmp_path)
    config = configure_happier(tmp_path, 8765, snapshot)
    path = config / "settings.json"
    before = path.read_bytes()
    helper = Path(shlex.split(json.loads(before)["apiKeyHelper"])[1])
    if unsafe == "symlink":
        target = tmp_path / "outside"
        helper.replace(target)
        helper.symlink_to(target)
    elif unsafe == "hardlink":
        os.link(helper, tmp_path / "outside")
    else:
        helper.chmod(0o644)
    with pytest.raises(GatewaySettingsError):
        configure_happier(tmp_path, 8765, snapshot)
    assert path.read_bytes() == before


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
def test_removing_helper_preserves_unknown_and_other_port(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    config = configure_happier(tmp_path, 8765, snapshot)
    other = _legacy(tmp_path, 8766, "8766-" + "a" * 64, _snapshot(tmp_path, port=8766))
    before = (other / "settings.json").read_bytes()
    settings = json.loads((config / "settings.json").read_text())
    settings["apiKeyHelper"] = "/custom/helper"
    (config / "settings.json").write_text(json.dumps(settings))
    with pytest.raises(GatewaySettingsError):
        remove_discovery_helper(tmp_path, 8765)
    assert json.loads((config / "settings.json").read_text()) == settings
    assert (other / "settings.json").read_bytes() == before


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
def test_managed_helper_requires_matching_token(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    config = configure_happier(tmp_path, 8765, snapshot)
    path = config / "settings.json"
    settings = json.loads(path.read_text())
    settings["env"].pop("ANTHROPIC_AUTH_TOKEN")
    path.write_text(json.dumps(settings))
    before = path.read_bytes()
    with pytest.raises(GatewaySettingsError, match="managed credential"):
        configure_happier(tmp_path, 8765, snapshot)
    with pytest.raises(GatewaySettingsError):
        remove_discovery_helper(tmp_path, 8765)
    assert path.read_bytes() == before


@pytest.mark.skipif(sys.platform == "win32", reason="Happier integration requires POSIX")
def test_retry_after_settings_write_failure_preserves_existing_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claudex.infrastructure import happier

    snapshot = _snapshot(tmp_path)
    config = _legacy(tmp_path, 8765, "8765-" + "a" * 64, snapshot)
    path = config / "settings.json"
    before = path.read_bytes()
    write = happier._write

    def fail_settings(destination: Path, data: dict) -> None:
        if destination == path:
            raise OSError("synthetic write failure")
        write(destination, data)

    monkeypatch.setattr(happier, "_write", fail_settings)
    with pytest.raises(GatewaySettingsError):
        refresh_happier(tmp_path, 8765, snapshot)
    assert path.read_bytes() == before
    monkeypatch.setattr(happier, "_write", write)
    refresh_happier(tmp_path, 8765, snapshot)
    assert json.loads(path.read_text())["apiKeyHelper"].startswith("/bin/sh ")
