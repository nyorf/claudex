import json
import threading
from pathlib import Path
from unittest.mock import patch

import httpx2
import pytest

from claudex.infrastructure import update_check


@pytest.mark.parametrize(
    ("channel", "action"),
    [
        ("homebrew", "brew upgrade nyorf/claudex/claudex"),
        ("installer", "claudex update"),
        ("unknown", "https://github.com/nyorf/claudex/releases/latest"),
    ],
)
def test_notice_and_daily_cache(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], channel: str, action: str
) -> None:
    with (
        patch.object(update_check, "_channel", return_value=channel),
        patch.object(update_check, "_latest", return_value=(1, 2, 0)) as latest,
        patch.object(update_check.time, "time", return_value=100_000),
    ):
        update_check.notify_update(tmp_path, "1.1.0")
        update_check.notify_update(tmp_path, "1.1.0")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.count(action) == 1
    assert latest.call_count == 1
    assert json.loads((tmp_path / "update-check" / "state.json").read_text()) == {
        "checked_at": 100_000,
        "noticed_at": 100_000,
    }


def test_independent_notice_timestamp(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    directory = tmp_path / "update-check"
    directory.mkdir(mode=0o700)
    state = directory / "state.json"
    state.write_text(json.dumps({"checked_at": 1, "noticed_at": 99_999}))
    state.chmod(0o600)
    with (
        patch.object(update_check, "_channel", return_value="unknown"),
        patch.object(update_check, "_latest", return_value=(1, 2, 0)) as latest,
        patch.object(update_check.time, "time", return_value=100_000),
    ):
        update_check.notify_update(tmp_path, "1.1.0")
        assert latest.call_count == 1
        assert capsys.readouterr().err == ""
        with patch.object(update_check.time, "time", return_value=186_400):
            update_check.notify_update(tmp_path, "1.1.0")
    assert "1.2.0" in capsys.readouterr().err


def test_offline_and_corrupt_state_fail_open(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = tmp_path / "update-check"
    directory.mkdir(mode=0o700)
    state = directory / "state.json"
    state.write_text("{")
    state.chmod(0o600)
    with (
        patch.object(update_check, "_channel", return_value="unknown"),
        patch.object(update_check, "_latest", side_effect=httpx2.ConnectError("offline")),
    ):
        update_check.notify_update(tmp_path, "1.1.0")
    assert capsys.readouterr().err == ""
    assert "checked_at" in json.loads(state.read_text())


def test_concurrent_calls_do_not_duplicate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with (
        patch.object(update_check, "_channel", return_value="unknown"),
        patch.object(update_check, "_latest", return_value=(1, 2, 0)) as latest,
    ):
        threads = [
            threading.Thread(target=update_check.notify_update, args=(tmp_path, "1.1.0"))
            for _ in range(8)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert latest.call_count == 1
    assert capsys.readouterr().err.count("is available") == 1


def test_homebrew_waits_for_tap_formula() -> None:
    release = '{"tag_name": "v1.2.0"}'
    old = 'url "https://github.com/nyorf/claudex.git", tag: "v1.1.0"'
    new = 'url "https://github.com/nyorf/claudex.git", tag: "v1.2.0"'
    with patch.object(update_check, "_fetch", side_effect=[release, old, release, new]) as fetch:
        assert update_check._latest("homebrew") is None
        assert update_check._latest("homebrew") == (1, 2, 0)
    assert fetch.call_args_list[1].args[1] == (
        "https://raw.githubusercontent.com/nyorf/claudex/master/Formula/claudex.rb"
    )


@pytest.mark.parametrize("name", ["state.json", "check.lock"])
def test_unsafe_cache_entries_are_not_followed(tmp_path: Path, name: str) -> None:
    directory = tmp_path / "update-check"
    directory.mkdir(mode=0o700)
    target = tmp_path / "target"
    target.write_text("unchanged")
    (directory / name).symlink_to(target)
    with patch.object(update_check, "_latest") as latest:
        update_check.notify_update(tmp_path, "1.1.0")
    assert target.read_text() == "unchanged"
    latest.assert_not_called()


@pytest.mark.parametrize("frozen", [True, False])
def test_homebrew_receipt_and_layout(tmp_path: Path, frozen: bool) -> None:
    keg = tmp_path / "Cellar" / "claudex" / "1.1.0"
    libexec = keg / "libexec"
    libexec.mkdir(parents=True)
    executable = libexec / "claudex"
    executable.touch()
    prefix = libexec / ".venv"
    module = prefix / "lib" / "claudex" / "update_check.py"
    module.parent.mkdir(parents=True)
    module.touch()
    receipt = keg / "INSTALL_RECEIPT.json"
    receipt.write_text(
        json.dumps({"source": {"tap": "nyorf/claudex", "path": "Formula/claudex.rb"}})
    )
    with (
        patch.object(update_check.sys, "frozen", frozen, create=True),
        patch.object(update_check.sys, "executable", str(executable)),
        patch.object(update_check.sys, "prefix", str(prefix)),
        patch.object(update_check, "__file__", str(module)),
    ):
        assert update_check._homebrew()
        receipt.write_text(
            json.dumps({"source": {"tap": "someone/else", "path": "Formula/claudex.rb"}})
        )
        assert not update_check._homebrew()
