import json
import re
import sys
import time
from pathlib import Path
from typing import Any

import httpx2

from claudex.infrastructure.gateway_settings import (
    GatewaySettingsError,
    _file_info,
    _locked,
    _read,
    _write,
)
from claudex.infrastructure.update import UpdateError, _installer_path

_RELEASE_URL = "https://github.com/nyorf/claudex/releases/latest"
_API_URL = "https://api.github.com/repos/nyorf/claudex/releases/latest"
_FORMULA_URL = "https://raw.githubusercontent.com/nyorf/claudex/master/Formula/claudex.rb"
_DAY = 24 * 60 * 60
_VERSION = re.compile(r"v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)\Z")
_FORMULA_TAG = re.compile(
    r'^\s*url "https://github\.com/nyorf/claudex\.git", tag: "(v[0-9]+\.[0-9]+\.[0-9]+)"',
    re.MULTILINE,
)


def _version(value: object) -> tuple[int, int, int] | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    match = _VERSION.fullmatch(value)
    return tuple(map(int, match.groups())) if match else None  # type: ignore[return-value]


def _homebrew() -> bool:
    try:
        if getattr(sys, "frozen", False):
            executable = Path(sys.executable).resolve(strict=True)
            if executable.name != "claudex" or executable.parent.name != "libexec":
                return False
            keg = executable.parent.parent
        else:
            prefix = Path(sys.prefix).resolve(strict=True)
            if prefix.name != ".venv" or prefix.parent.name != "libexec":
                return False
            if not Path(__file__).resolve(strict=True).is_relative_to(prefix):
                return False
            keg = prefix.parent.parent
        if keg.parent.name != "claudex":
            return False
        receipt: Any = json.loads((keg / "INSTALL_RECEIPT.json").read_text(encoding="utf-8"))
        source = receipt["source"]
        return source["tap"] == "nyorf/claudex" and Path(source["path"]).name == "claudex.rb"
    except OSError, ValueError, KeyError, TypeError:
        return False


def _channel() -> str:
    if _homebrew():
        return "homebrew"
    try:
        _installer_path()
        return "installer"
    except UpdateError:
        return "unknown"


def _fetch(client: httpx2.Client, url: str) -> str:
    with client.stream("GET", url, headers={"User-Agent": "claudex-update-check"}) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > 100_000:
                raise ValueError("Update response is too large")
    return body.decode("utf-8")


def _latest(channel: str) -> tuple[int, int, int] | None:
    with httpx2.Client(timeout=1.5, trust_env=False, follow_redirects=False) as client:
        release: Any = json.loads(_fetch(client, _API_URL))
        latest = _version(release.get("tag_name")) if isinstance(release, dict) else None
        if latest is None or channel != "homebrew":
            return latest
        match = _FORMULA_TAG.search(_fetch(client, _FORMULA_URL))
        offered = _version(match.group(1)) if match else None
        return latest if offered is not None and offered >= latest else None


def _recent(value: object, now: float) -> bool:
    return isinstance(value, (int, float)) and 0 <= now - value < _DAY


def notify_update(state_dir: Path, version: str) -> None:
    current = _version(version)
    if current is None:
        return
    try:
        directory = state_dir / "update-check"
        with _locked(directory, "check.lock", private=True, timeout=0.1):
            path = directory / "state.json"
            _file_info(path, private=True)
            try:
                state = _read(path, private=True) or {}
            except GatewaySettingsError:
                state = {}
            now = time.time()
            if _recent(state.get("checked_at"), now):
                return
            state["checked_at"] = now
            _write(path, state)
            channel = _channel()
            latest = _latest(channel)
            if latest is None or latest <= current or _recent(state.get("noticed_at"), now):
                return
            state["noticed_at"] = now
            _write(path, state)
            available = ".".join(map(str, latest))
            action = {
                "homebrew": "Run brew upgrade nyorf/claudex/claudex.",
                "installer": "Run claudex update.",
                "unknown": f"Visit {_RELEASE_URL}.",
            }[channel]
            print(f"Claudex {available} is available. {action}", file=sys.stderr)
    except OSError, ValueError, TypeError, GatewaySettingsError, httpx2.HTTPError:
        return
