import asyncio
import hashlib
import json
import os
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal, Protocol, cast
from uuid import uuid4

from anyio import CancelScope
from filelock import AsyncFileLock, Timeout
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from claudex.domain.accounts import AccountError, ProfileBusyError, Registration
from claudex.infrastructure.gateway_settings import GatewaySettingsError, GatewaySettingsStore

SERVICE = "org.claudex.chatgpt"
_REGISTRATION = TypeAdapter(Registration)
_CHUNK_PREFIX = "claudex-chunks-v1:"
_CHUNK_MANIFEST = re.compile(r"claudex-chunks-v1:([0-9a-f]{32}):([1-9][0-9]{0,3}):([0-9a-f]{64})\Z")
_CHUNK_SIZE = 600


class CredentialBackend(Protocol):
    def get_password(self, service: str, username: str) -> str | None: ...
    def set_password(self, service: str, username: str, password: str) -> None: ...
    def delete_password(self, service: str, username: str) -> None: ...


class InvalidStoredCredentialsError(AccountError):
    pass


class _WindowsCredentialBackend:
    def __init__(self, backend: CredentialBackend) -> None:
        self._backend = backend

    @staticmethod
    def _manifest(value: str | None) -> tuple[str, int, str] | None:
        if value is None or not value.startswith(_CHUNK_PREFIX):
            return None
        match = _CHUNK_MANIFEST.fullmatch(value)
        if match is None:
            raise InvalidStoredCredentialsError("Stored credentials are invalid. Sign in again.")
        return match[1], int(match[2]), match[3]

    @staticmethod
    def _chunk_service(service: str, generation: str, index: int) -> str:
        return f"{service}.{generation}.{index}"

    @staticmethod
    def _manifest_service(service: str, username: str) -> str:
        digest = hashlib.sha256(username.encode("utf-8")).hexdigest()
        return f"{service}.manifest.{digest}"

    def get_password(self, service: str, username: str) -> str | None:
        value = self._backend.get_password(self._manifest_service(service, username), username)
        manifest = self._manifest(value)
        if manifest is None:
            return value
        generation, count, digest = manifest
        parts = []
        for index in range(count):
            part = self._backend.get_password(
                self._chunk_service(service, generation, index), username
            )
            if part is None:
                raise InvalidStoredCredentialsError(
                    "Stored credentials are incomplete. Sign in again."
                )
            parts.append(part)
        result = "".join(parts)
        if hashlib.sha256(result.encode("utf-8")).hexdigest() != digest:
            raise InvalidStoredCredentialsError("Stored credentials are invalid. Sign in again.")
        return result

    def set_password(self, service: str, username: str, password: str) -> None:
        manifest_service = self._manifest_service(service, username)
        previous = self._manifest(self._backend.get_password(manifest_service, username))
        parts = [password[i : i + _CHUNK_SIZE] for i in range(0, len(password), _CHUNK_SIZE)] or [
            ""
        ]
        if len(parts) > 9999:
            raise InvalidStoredCredentialsError("Credentials exceed the supported size.")
        generation = uuid4().hex
        written = []
        try:
            for index, part in enumerate(parts):
                chunk_service = self._chunk_service(service, generation, index)
                self._backend.set_password(chunk_service, username, part)
                written.append(chunk_service)
            digest = hashlib.sha256(password.encode("utf-8")).hexdigest()
            self._backend.set_password(
                manifest_service, username, f"{_CHUNK_PREFIX}{generation}:{len(parts)}:{digest}"
            )
        except Exception:
            for chunk_service in written:
                with suppress(Exception):
                    self._backend.delete_password(chunk_service, username)
            raise
        if previous is not None:
            # the new manifest is already committed; cleanup cannot roll it back
            with suppress(Exception):
                self._delete_chunks(service, username, previous)

    def _delete_chunks(self, service: str, username: str, manifest: tuple[str, int, str]) -> None:
        generation, count, _ = manifest
        for index in range(count):
            chunk_service = self._chunk_service(service, generation, index)
            if self._backend.get_password(chunk_service, username) is not None:
                self._backend.delete_password(chunk_service, username)

    def delete_password(self, service: str, username: str) -> None:
        manifest_service = self._manifest_service(service, username)
        manifest = self._manifest(self._backend.get_password(manifest_service, username))
        if manifest is not None:
            self._delete_chunks(service, username, manifest)
        self._backend.delete_password(manifest_service, username)


def _os_keyring(*, interactive: bool = True) -> CredentialBackend:
    if sys.platform == "darwin":
        from claudex.infrastructure.macos_credentials import MacOSCredentialBackend

        return MacOSCredentialBackend(interactive=interactive)
    if sys.platform == "linux":
        from keyring.backends.SecretService import Keyring as SecretService

        return cast(CredentialBackend, SecretService())
    if sys.platform == "win32":
        from keyring.backends import Windows
        from keyring.backends.Windows import WinVaultKeyring

        vault = WinVaultKeyring()
        vault.persist = Windows.win32cred.CRED_PERSIST_LOCAL_MACHINE
        return _WindowsCredentialBackend(cast(CredentialBackend, vault))
    raise AccountError("This platform has no supported credential store.", status_code=503)


class CredentialStore:
    def __init__(
        self, backend: CredentialBackend | None = None, *, interactive: bool = True
    ) -> None:
        self._backend = backend
        self._interactive = interactive

    @property
    def _keyring(self) -> CredentialBackend:
        if self._backend is None:
            self._backend = _os_keyring(interactive=self._interactive)
        return self._backend

    def read(self, registration_id: str) -> Registration | None:
        with _keyring_errors():
            stored = self._keyring.get_password(SERVICE, registration_id)
        if stored is None:
            return None
        try:
            return _REGISTRATION.validate_json(stored)
        except ValidationError:
            raise InvalidStoredCredentialsError(
                "Stored credentials are invalid. Remove the profile and sign in again."
            ) from None

    def write(self, registration_id: str, registration: Registration) -> None:
        with _keyring_errors():
            self._keyring.set_password(SERVICE, registration_id, json.dumps(asdict(registration)))

    def delete(self, registration_id: str) -> None:
        from claudex.infrastructure.macos_credentials import MacOSCredentialBackend

        with _keyring_errors():
            if isinstance(self._keyring, MacOSCredentialBackend):
                # native deletion already handles missing items without reading their secrets
                self._keyring.delete_password(SERVICE, registration_id)
                return
            try:
                present = self._keyring.get_password(SERVICE, registration_id) is not None
            except InvalidStoredCredentialsError:
                present = True
            if present:
                self._keyring.delete_password(SERVICE, registration_id)


_LEGACY_REVISION = "0" * 32


@dataclass(frozen=True, slots=True)
class ProfileIndex:
    host_id: str
    profiles: dict[str, str]
    selected: str | None = None
    revisions: dict[str, str] = field(default_factory=dict)
    mutating: frozenset[str] = frozenset()
    removal_revision: str = _LEGACY_REVISION


async def finish_before_cancelling[T](operation: Awaitable[T]) -> T:
    # keep the lock until writes finish even if the server cancels the request repeatedly
    task = asyncio.ensure_future(operation)
    with CancelScope(shield=True):
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.wait({task})
                except asyncio.CancelledError:
                    continue
            if not task.cancelled():
                task.exception()
            raise
    raise asyncio.CancelledError()


class _LegacyProfileIndex(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    host_id: str = Field(min_length=1)
    profiles: dict[str, str]
    selected: str | None = None


class _StoredProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str = Field(min_length=1)
    registration_id: str = Field(min_length=1)
    revision: str = Field(pattern=r"^[0-9a-f]{32}$")
    phase: Literal["ready", "mutating"]


class _StoredProfileIndex(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal[2]
    host_id: str = Field(min_length=1)
    profiles: list[_StoredProfile]
    selected: str | None = None
    removal_revision: str = Field(pattern=r"^[0-9a-f]{32}$")


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate profile index key")
        result[key] = value
    return result


def _decode_index(raw: bytes) -> tuple[ProfileIndex, bool]:
    value = json.loads(raw, object_pairs_hook=_unique_pairs)
    if not isinstance(value, dict):
        raise ValueError("Invalid profile index")
    if "schema_version" not in value:
        legacy = _LegacyProfileIndex.model_validate(value)
        if any(
            not name or not registration_id for name, registration_id in legacy.profiles.items()
        ):
            raise ValueError("Invalid profile entry")
        _validate_profile_bindings(legacy.profiles, legacy.selected)
        return (
            ProfileIndex(
                host_id=legacy.host_id,
                profiles=legacy.profiles,
                selected=legacy.selected,
                revisions=dict.fromkeys(legacy.profiles, _LEGACY_REVISION),
            ),
            True,
        )
    if type(value["schema_version"]) is not int:
        raise ValueError("Invalid profile schema version")
    stored = _StoredProfileIndex.model_validate(value)
    profiles = {entry.name: entry.registration_id for entry in stored.profiles}
    if len(profiles) != len(stored.profiles):
        raise ValueError("Duplicate profile")
    _validate_profile_bindings(profiles, stored.selected)
    return (
        ProfileIndex(
            host_id=stored.host_id,
            profiles=profiles,
            selected=stored.selected,
            removal_revision=stored.removal_revision,
            revisions={entry.name: entry.revision for entry in stored.profiles},
            mutating=frozenset(
                entry.name for entry in stored.profiles if entry.phase == "mutating"
            ),
        ),
        False,
    )


def _encode_index(index: ProfileIndex) -> bytes:
    if set(index.revisions) != set(index.profiles) or not index.mutating <= index.profiles.keys():
        raise ValueError("Profile metadata does not match profiles")
    _validate_profile_bindings(index.profiles, index.selected)
    stored = _StoredProfileIndex(
        schema_version=2,
        host_id=index.host_id,
        removal_revision=index.removal_revision,
        profiles=[
            _StoredProfile(
                name=name,
                registration_id=registration_id,
                revision=index.revisions[name],
                phase="mutating" if name in index.mutating else "ready",
            )
            for name, registration_id in sorted(index.profiles.items())
        ],
        selected=index.selected,
    )
    return stored.model_dump_json().encode("utf-8")


def _validate_profile_bindings(profiles: dict[str, str], selected: str | None) -> None:
    if len(set(profiles.values())) != len(profiles):
        raise ValueError("Duplicate registration")
    if selected is not None and selected not in profiles:
        raise ValueError("Selected profile is missing")


def _sync_directory(directory: Path) -> None:
    if sys.platform == "win32":
        return
    descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class ProfileStore:
    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._index = directory / "profiles.json"

    @asynccontextmanager
    async def lock(self, name: str) -> AsyncIterator[None]:
        try:
            await asyncio.to_thread(self._directory.mkdir, mode=0o700, parents=True, exist_ok=True)
            async with AsyncFileLock(self._directory / f"{name}.lock", timeout=30, mode=0o600):
                yield
        except Timeout:
            raise ProfileBusyError() from None
        except OSError:
            raise AccountError("Claudex could not access profile files.", status_code=503) from None

    def _load(self) -> tuple[ProfileIndex | None, bool]:
        try:
            return _decode_index(self._index.read_bytes())
        except FileNotFoundError:
            return None, False
        except OSError, ValueError, ValidationError:
            raise AccountError(
                "Claudex could not read the profile index.", status_code=503
            ) from None

    def read(self) -> ProfileIndex | None:
        return self._load()[0]

    async def ensure_current(self) -> ProfileIndex | None:
        index, legacy = await asyncio.to_thread(self._load)
        if not legacy:
            return index
        async with self.lock("index"):
            index, legacy = await asyncio.to_thread(self._load)
            if index is not None and legacy:
                await finish_before_cancelling(asyncio.to_thread(self.write, index))
            return index

    def write(self, index: ProfileIndex) -> None:
        try:
            data = _encode_index(index)
            try:
                previous = self._index.read_bytes()
            except FileNotFoundError:
                previous = None
            if previous is not None and _decode_index(previous)[1]:
                try:
                    with GatewaySettingsStore(self._directory).running_instance():
                        self._write_index(data, previous)
                except GatewaySettingsError:
                    raise AccountError(
                        "Stop the running Claudex proxy before upgrading profiles.",
                        status_code=503,
                    ) from None
            else:
                self._write_index(data, None)
        except OSError, ValueError, ValidationError:
            raise AccountError(
                "Claudex could not save the profile index.", status_code=503
            ) from None

    def _write_index(self, data: bytes, previous: bytes | None) -> None:
        temporary_path: Path | None = None
        try:
            if previous is not None:
                backup = self._directory / f"profiles.json.v1.{uuid4().hex}.backup"
                descriptor = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "wb") as file:
                    file.write(previous)
                    file.flush()
                    os.fsync(file.fileno())
                _sync_directory(self._directory)
            with NamedTemporaryFile(dir=self._directory, delete=False, mode="wb") as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(data)
                temporary.flush()
                os.fsync(temporary.fileno())
            temporary_path.replace(self._index)
            _sync_directory(self._directory)
        finally:
            if temporary_path is not None:
                with suppress(OSError):
                    temporary_path.unlink(missing_ok=True)

    async def initialize(self) -> ProfileIndex:
        async with self.lock("index"):
            index = await asyncio.to_thread(self.read)
            if index is None:
                index = ProfileIndex(host_id=uuid4().urn, profiles={})
                await finish_before_cancelling(asyncio.to_thread(self.write, index))
            return index


@contextmanager
def _keyring_errors() -> Iterator[None]:
    try:
        yield
    except AccountError:
        raise
    except Exception:
        # backend errors may include sensitive arguments or platform details
        raise AccountError(
            "Claudex could not access the OS credential store. Unlock it and try again.",
            status_code=503,
        ) from None
