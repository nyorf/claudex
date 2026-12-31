import ctypes
import threading
from collections.abc import Callable
from typing import Any

import pytest

from claudex.domain.accounts import CredentialAuthorizationRequiredError, ProfileBusyError
from claudex.infrastructure import macos_credentials
from claudex.infrastructure.macos_credentials import MacOSCredentialBackend


class _Function:
    def __init__(self, function: Callable[..., Any]) -> None:
        self.function = function
        self.argtypes: list[Any] = []
        self.restype: Any = None

    def __call__(self, *args: Any) -> Any:
        return self.function(*args)


class _Security:
    def __init__(self) -> None:
        self.interactive = True
        self.states: list[bool] = []
        self.wait_read: threading.Event | None = None
        self.read_started = threading.Event()
        self.read_result = b"synthetic-credential"
        self.read_status = 0
        self.write_status = 0
        self.item_exists = True
        self.write_states: list[bool] = []
        self.buffer = ctypes.create_string_buffer(self.read_result)
        self.SecKeychainOpen = _Function(lambda *_: 0)
        self.SecKeychainFindGenericPassword = _Function(self._find)
        self.SecKeychainAddGenericPassword = _Function(self._add)
        self.SecKeychainItemModifyContent = _Function(self._modify)
        self.SecKeychainItemDelete = _Function(self._delete)
        self.SecKeychainItemFreeContent = _Function(lambda *_: 0)
        self.SecKeychainGetUserInteractionAllowed = _Function(self._get_interaction)
        self.SecKeychainSetUserInteractionAllowed = _Function(self._set_interaction)

    def _get_interaction(self, value: Any) -> int:
        ctypes.cast(value, ctypes.POINTER(ctypes.c_ubyte))[0] = self.interactive
        return 0

    def _set_interaction(self, value: int) -> int:
        self.interactive = bool(value)
        self.states.append(self.interactive)
        return 0

    def _find(self, *args: Any) -> int:
        length, data, item = args[-3:]
        if item is not None:
            if not self.item_exists:
                return -25300
            ctypes.cast(item, ctypes.POINTER(ctypes.c_void_p))[0] = 1
            return 0
        self.read_started.set()
        if self.wait_read is not None and not self.wait_read.wait(3):
            raise RuntimeError("Synthetic read was not released")
        if self.read_status:
            return self.read_status
        ctypes.cast(length, ctypes.POINTER(ctypes.c_uint32))[0] = len(self.read_result)
        ctypes.cast(data, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.addressof(self.buffer)
        return 0

    def _add(self, *_args: Any) -> int:
        self.write_states.append(self.interactive)
        return self.write_status

    def _modify(self, *_args: Any) -> int:
        self.write_states.append(self.interactive)
        return self.write_status

    def _delete(self, *_args: Any) -> int:
        self.write_states.append(self.interactive)
        return self.write_status


class _Core:
    def __init__(self) -> None:
        self.CFRelease = _Function(lambda *_: None)


@pytest.fixture
def backend_factory(monkeypatch: pytest.MonkeyPatch) -> tuple[_Security, Callable[..., Any]]:
    security = _Security()
    core = _Core()

    def library(path: str) -> _Security | _Core:
        return security if path.endswith("/Security") else core

    monkeypatch.setattr(macos_credentials.ctypes, "CDLL", library)
    return security, MacOSCredentialBackend


def test_background_read_disables_interaction_and_restores_it(
    backend_factory: tuple[_Security, Callable[..., Any]],
) -> None:
    security, factory = backend_factory
    backend = factory(interactive=False)
    assert backend.get_password("service", "account") == "synthetic-credential"
    assert security.states == [False, True]


def test_foreground_read_respects_existing_interaction_state(
    backend_factory: tuple[_Security, Callable[..., Any]],
) -> None:
    security, factory = backend_factory
    backend = factory()
    assert backend.get_password("service", "account") == "synthetic-credential"
    assert security.states == []


def test_existing_disabled_state_is_not_changed(
    backend_factory: tuple[_Security, Callable[..., Any]],
) -> None:
    security, factory = backend_factory
    security.interactive = False
    backend = factory(interactive=False)
    assert backend.get_password("service", "account") == "synthetic-credential"
    assert security.states == []
    assert not security.interactive


def test_denied_read_restores_interaction(
    backend_factory: tuple[_Security, Callable[..., Any]],
) -> None:
    security, factory = backend_factory
    security.read_status = -25308
    backend = factory(interactive=False)
    with pytest.raises(CredentialAuthorizationRequiredError):
        backend.get_password("service", "account")
    assert security.states == [False, True]


def test_write_and_delete_suppress_interaction_even_for_foreground_backend(
    backend_factory: tuple[_Security, Callable[..., Any]],
) -> None:
    security, factory = backend_factory
    backend = factory()
    backend.set_password("service", "account", "synthetic-value")
    backend.delete_password("service", "account")
    assert security.write_states == [False, False]
    assert security.states == [False, True, False, True]


def test_denied_write_restores_interaction(
    backend_factory: tuple[_Security, Callable[..., Any]],
) -> None:
    security, factory = backend_factory
    security.write_status = -25293
    backend = factory()
    with pytest.raises(CredentialAuthorizationRequiredError):
        backend.set_password("service", "account", "synthetic-value")
    assert security.states == [False, True]


def test_new_item_is_added_with_interaction_disabled(
    backend_factory: tuple[_Security, Callable[..., Any]],
) -> None:
    security, factory = backend_factory
    security.item_exists = False
    backend = factory()
    backend.set_password("service", "account", "synthetic-value")
    assert security.write_states == [False]
    assert security.states == [False, True]


def test_pending_foreground_read_does_not_block_background_or_mutation(
    backend_factory: tuple[_Security, Callable[..., Any]],
) -> None:
    security, factory = backend_factory
    release = threading.Event()
    security.wait_read = release
    foreground = factory()
    background = factory(interactive=False)
    outcome: list[str | None] = []
    reader = threading.Thread(
        target=lambda: outcome.append(foreground.get_password("service", "account"))
    )
    reader.start()
    try:
        assert security.read_started.wait(2)
        with pytest.raises(ProfileBusyError):
            background.get_password("service", "account")
        with pytest.raises(CredentialAuthorizationRequiredError):
            background.set_password("service", "account", "synthetic-value")
        assert security.states == []
    finally:
        release.set()
        reader.join(timeout=3)
    assert not reader.is_alive()
    assert outcome == ["synthetic-credential"]
