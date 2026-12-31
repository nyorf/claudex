import asyncio
import json
import os
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from claudex.domain.accounts import AccountError
from claudex.infrastructure.credentials import ProfileIndex, ProfileStore
from claudex.infrastructure.gateway_settings import GatewaySettingsStore


@dataclass(frozen=True, slots=True)
class _OldProfileIndex:
    host_id: str
    profiles: dict[str, str]
    selected: str | None = None


_OLD_INDEX = TypeAdapter(_OldProfileIndex)


@pytest.mark.asyncio
async def test_missing_index_is_not_initialized_by_migration(tmp_path: Path) -> None:
    directory = tmp_path / "state"
    assert await ProfileStore(directory).ensure_current() is None
    assert not directory.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("profiles", [{}, {"personal": "registration-1", "work": "registration-2"}])
async def test_migration_preserves_legacy_data_and_fences_old_parsers(
    tmp_path: Path, profiles: dict[str, str]
) -> None:
    selected = next(iter(profiles), None)
    raw = json.dumps({"host_id": "host", "profiles": profiles, "selected": selected}).encode()
    index_file = tmp_path / "profiles.json"
    index_file.write_bytes(raw)
    store = ProfileStore(tmp_path)

    legacy = store.read()
    assert legacy is not None
    assert legacy.profiles == profiles
    assert legacy.revisions == dict.fromkeys(profiles, "0" * 32)
    assert index_file.read_bytes() == raw

    first, second = await asyncio.gather(
        store.ensure_current(), ProfileStore(tmp_path).ensure_current()
    )
    assert first == second == legacy
    stored = json.loads(index_file.read_bytes())
    assert stored["schema_version"] == 2
    assert stored["host_id"] == "host"
    assert stored["selected"] == selected
    assert stored["removal_revision"] == "0" * 32
    assert {entry["name"]: entry["registration_id"] for entry in stored["profiles"]} == profiles
    with pytest.raises(ValidationError):
        _OLD_INDEX.validate_json(index_file.read_bytes())

    backups = await asyncio.to_thread(lambda: list(tmp_path.glob("profiles.json.v1.*.backup")))
    assert len(backups) == 1
    assert backups[0].read_bytes() == raw
    if sys.platform != "win32":
        assert backups[0].stat().st_mode & 0o777 == 0o600
        assert index_file.stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
async def test_mutation_metadata_round_trips_through_normal_store(
    tmp_path: Path,
) -> None:
    store = ProfileStore(tmp_path)
    async with store.lock("index"):
        store.write(
            ProfileIndex(
                host_id="host",
                profiles={"work": "reg-work", "personal": "reg-personal"},
                selected="personal",
                revisions={"work": "1" * 32, "personal": "2" * 32},
                mutating=frozenset({"work"}),
                removal_revision="3" * 32,
            )
        )
    index = store.read()
    assert index is not None
    assert index.profiles == {"work": "reg-work", "personal": "reg-personal"}
    assert index.revisions == {"work": "1" * 32, "personal": "2" * 32}
    assert index.mutating == frozenset({"work"})
    assert index.removal_revision == "3" * 32
    phases = {
        entry["name"]: entry["phase"]
        for entry in json.loads((tmp_path / "profiles.json").read_bytes())["profiles"]
    }
    assert phases == {"work": "mutating", "personal": "ready"}


@pytest.mark.parametrize(
    "raw",
    [
        b'{"host_id":"host","profiles":{},"profiles":{}}',
        b'{"host_id":"host","profiles":{"one":"reg","two":"reg"}}',
        b'{"host_id":"host","profiles":{},"selected":"missing"}',
        b'{"schema_version":2,"host_id":"host","profiles":[]}',
        b'{"schema_version":2,"host_id":"host","profiles":[],"removal_revision":"bad"}',
        b'{"schema_version":2.0,"host_id":"host","profiles":[],'
        b'"removal_revision":"00000000000000000000000000000000"}',
        b'{"schema_version":3,"host_id":"host","profiles":[],'
        b'"removal_revision":"00000000000000000000000000000000"}',
        b'{"schema_version":2,"host_id":"host","profiles":{},'
        b'"removal_revision":"00000000000000000000000000000000"}',
        b'{"removal_revision":"00000000000000000000000000000000",'
        b'"schema_version":2,"host_id":"host","profiles":[{"name":"a",'
        b'"registration_id":"reg","revision":"bad","phase":"ready"}]}',
        b'{"removal_revision":"00000000000000000000000000000000",'
        b'"schema_version":2,"host_id":"host","profiles":[{"name":"a",'
        b'"registration_id":"reg","revision":"11111111111111111111111111111111",'
        b'"phase":"unknown"}]}',
        b'{"removal_revision":"00000000000000000000000000000000",'
        b'"schema_version":2,"host_id":"host","profiles":[{"name":"a",'
        b'"registration_id":"reg","revision":"11111111111111111111111111111111",'
        b'"phase":"ready"},{"name":"a","registration_id":"other",'
        b'"revision":"22222222222222222222222222222222","phase":"ready"}]}',
    ],
)
def test_malformed_index_is_not_accepted(tmp_path: Path, raw: bytes) -> None:
    index_file = tmp_path / "profiles.json"
    index_file.write_bytes(raw)
    store = ProfileStore(tmp_path)
    with pytest.raises(AccountError):
        store.read()
    assert index_file.read_bytes() == raw


def test_inconsistent_metadata_does_not_replace_existing_index(tmp_path: Path) -> None:
    raw = b'{"host_id":"host","profiles":{"one":"registration"},"selected":"one"}'
    index_file = tmp_path / "profiles.json"
    index_file.write_bytes(raw)
    store = ProfileStore(tmp_path)
    with pytest.raises(AccountError):
        store.write(ProfileIndex(host_id="host", profiles={"one": "registration"}))
    assert index_file.read_bytes() == raw
    assert not list(tmp_path.glob("*.backup"))


def test_failed_backup_does_not_replace_legacy_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = b'{"host_id":"host","profiles":{},"selected":null}'
    index_file = tmp_path / "profiles.json"
    index_file.write_bytes(raw)
    store = ProfileStore(tmp_path)

    def failed_fsync(_fd: int) -> None:
        raise OSError("synthetic filesystem failure")

    monkeypatch.setattr(os, "fsync", failed_fsync)
    with pytest.raises(AccountError):
        store.write(ProfileIndex(host_id="host", profiles={}))
    assert index_file.read_bytes() == raw


@pytest.mark.asyncio
async def test_migration_waits_for_proxy_to_stop(tmp_path: Path) -> None:
    raw = b'{"host_id":"host","profiles":{"one":"registration"},"selected":"one"}'
    index_file = tmp_path / "profiles.json"
    index_file.write_bytes(raw)
    store = ProfileStore(tmp_path)
    with GatewaySettingsStore(tmp_path).running_instance():
        with pytest.raises(AccountError, match="Stop the running Claudex proxy"):
            await store.ensure_current()
        assert index_file.read_bytes() == raw
        assert not await asyncio.to_thread(lambda: list(tmp_path.glob("*.backup")))
    assert await store.ensure_current() == store.read()
    assert json.loads(index_file.read_bytes())["schema_version"] == 2


@pytest.mark.asyncio
async def test_cancelled_migration_keeps_index_lock_until_write_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index_file = tmp_path / "profiles.json"
    index_file.write_text('{"host_id":"host","profiles":{},"selected":null}')
    store = ProfileStore(tmp_path)
    started = threading.Event()
    release = threading.Event()
    original_write = store.write

    def blocked_write(index: ProfileIndex) -> None:
        started.set()
        if not release.wait(5):
            raise RuntimeError("test did not release write")
        original_write(index)

    monkeypatch.setattr(store, "write", blocked_write)
    task = asyncio.create_task(store.ensure_current())
    contender: asyncio.Task[None] | None = None
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        task.cancel()

        async def take_index_lock() -> None:
            async with store.lock("index"):
                return

        contender = asyncio.create_task(take_index_lock())
        await asyncio.sleep(0.1)
        assert not task.done()
        assert not contender.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        if contender is not None:
            await contender
    assert json.loads(index_file.read_bytes())["schema_version"] == 2
