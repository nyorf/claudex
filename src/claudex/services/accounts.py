import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import httpx2
from anyio import to_thread

from claudex.domain.accounts import (
    AccountError,
    ChatGPTTokens,
    CredentialMutationUncertainError,
    ProfileBindingChangedError,
    ProfileRevisionConflictError,
    ReauthenticationRequiredError,
    Registration,
)
from claudex.infrastructure.credentials import (
    CredentialStore,
    InvalidStoredCredentialsError,
    ProfileIndex,
    ProfileStore,
    finish_before_cancelling,
)
from claudex.infrastructure.oauth import (
    ExpiredRefreshError,
    InvalidIdentityError,
    InvalidTokenResponseError,
    OAuthClient,
)

_REFRESH_MARGIN = 60
_PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}\Z")
_SNAPSHOT_ATTEMPTS = 3


def _validate_profile(profile: str) -> None:
    if not _PROFILE_NAME.fullmatch(profile):
        raise AccountError(
            "Use up to 48 lowercase letters, digits, hyphens, or underscores for the profile name. "
            "Start with a letter or digit.",
            status_code=400,
        )


def _version(index: ProfileIndex, profile: str) -> tuple[str | None, str | None, bool]:
    registration_id = index.profiles.get(profile)
    return (
        registration_id,
        index.revisions.get(profile) if registration_id is not None else index.removal_revision,
        profile in index.mutating,
    )


class AccountManager:
    def __init__(
        self,
        state_dir: Path,
        *,
        client: httpx2.AsyncClient,
        credentials: CredentialStore | None = None,
        oauth: OAuthClient | None = None,
    ) -> None:
        self._profiles = ProfileStore(state_dir)
        self._credentials = credentials if credentials is not None else CredentialStore()
        self._oauth = oauth if oauth is not None else OAuthClient(client)

    @asynccontextmanager
    async def _snapshot(
        self,
        profile: str,
        *,
        pinned: str | None = None,
        allow_missing: bool = False,
        allow_uncertain: bool = False,
        allow_invalid: bool = False,
        strict: bool = False,
    ) -> AsyncIterator[tuple[ProfileIndex, Registration | None]]:
        for _ in range(_SNAPSHOT_ATTEMPTS):
            async with self._profiles.lock(f"profile-{profile}"):
                index = await self._profiles.ensure_current()
                if index is None:
                    raise ReauthenticationRequiredError("Sign in to a ChatGPT profile first.")
                version = _version(index, profile)
                registration_id = version[0]
                if pinned is not None and registration_id != pinned:
                    raise ProfileBindingChangedError()
                if registration_id is None and not allow_missing:
                    raise ReauthenticationRequiredError(
                        "This ChatGPT profile is unknown. Sign in first."
                    )
                if version[2] and not allow_uncertain:
                    raise CredentialMutationUncertainError()
            registration, error = await self._read_credential(registration_id)
            async with self._profiles.lock(f"profile-{profile}"):
                current = await self._read_index()
                if pinned is not None and current.profiles.get(profile) != pinned:
                    raise ProfileBindingChangedError()
                if _version(current, profile) != version:
                    if strict:
                        raise ProfileRevisionConflictError()
                    continue
                if error is not None and not (
                    allow_invalid and isinstance(error, InvalidStoredCredentialsError)
                ):
                    raise error
                yield current, registration
                return
        raise ProfileRevisionConflictError()

    async def _read_credential(
        self, registration_id: str | None
    ) -> tuple[Registration | None, AccountError | None]:
        if registration_id is None:
            return None, None
        try:
            return await to_thread.run_sync(self._credentials.read, registration_id), None
        except AccountError as exc:
            return None, exc

    async def _change_index(
        self,
        profile: str,
        registration_id: str | None,
        *,
        mutating: bool,
        new_registration: str | None = None,
        remove: bool = False,
        clear_selected: bool = False,
    ) -> None:
        async with self._profiles.lock("index"):
            index = await self._read_index()
            if index.profiles.get(profile) != registration_id:
                raise ProfileBindingChangedError()
            profiles = dict(index.profiles)
            revisions = dict(index.revisions)
            pending = set(index.mutating)
            if remove:
                profiles.pop(profile, None)
                revisions.pop(profile, None)
                pending.discard(profile)
            else:
                if new_registration is not None:
                    profiles[profile] = new_registration
                revisions[profile] = uuid4().hex
                if mutating:
                    pending.add(profile)
                else:
                    pending.discard(profile)
            selected = index.selected
            if clear_selected and selected == profile:
                selected = None
            await to_thread.run_sync(
                self._profiles.write,
                replace(
                    index,
                    profiles=profiles,
                    revisions=revisions,
                    mutating=frozenset(pending),
                    removal_revision=uuid4().hex if remove else index.removal_revision,
                    selected=selected,
                ),
            )

    async def login(self, profile: str) -> None:
        _validate_profile(profile)
        await self._profiles.initialize()
        async with self._snapshot(
            profile, allow_missing=True, allow_uncertain=True, strict=True
        ) as snapshot:
            index, previous = snapshot
            version = _version(index, profile)
            host_id = index.host_id
        registration = await self._oauth.register(host_id, previous)
        async with self._profiles.lock(f"profile-{profile}"):
            index = await self._read_index()
            if _version(index, profile) != version:
                raise ProfileRevisionConflictError()
            await finish_before_cancelling(
                self._commit_login(profile, version[0], previous, registration)
            )
        if registration.tokens is None:
            raise ReauthenticationRequiredError(
                "ChatGPT plan usage was not granted. Sign in again and allow plan usage."
            )

    async def _commit_login(
        self,
        profile: str,
        registration_id: str | None,
        previous: Registration | None,
        registration: Registration,
    ) -> None:
        if previous is not None and registration.tokens is None and previous.tokens is not None:
            return
        new_id = uuid4().hex if previous is None else registration_id
        assert new_id is not None
        if registration_id is not None:
            await self._change_index(profile, registration_id, mutating=True)
        try:
            await to_thread.run_sync(self._credentials.write, new_id, registration)
            await self._change_index(
                profile,
                registration_id,
                mutating=False,
                new_registration=new_id,
                clear_selected=previous is None,
            )
        except AccountError:
            if new_id != registration_id:
                with suppress(AccountError):
                    index = await self._read_index()
                    if index.profiles.get(profile) != new_id:
                        await to_thread.run_sync(self._credentials.delete, new_id)
            if registration_id is not None:
                raise CredentialMutationUncertainError() from None
            raise

    async def logout(self, profile: str) -> bool:
        return await self._sign_out(profile, remove=False)

    async def remove(self, profile: str) -> bool:
        return await self._sign_out(profile, remove=True)

    async def _sign_out(self, profile: str, *, remove: bool) -> bool:
        _validate_profile(profile)
        async with self._snapshot(
            profile, allow_uncertain=remove, allow_invalid=remove, strict=True
        ) as (index, registration):
            registration_id = _profile_id(index, profile)
            return await finish_before_cancelling(
                self._commit_sign_out(profile, registration_id, registration, remove=remove)
            )

    async def _commit_sign_out(
        self,
        profile: str,
        registration_id: str,
        registration: Registration | None,
        *,
        remove: bool,
    ) -> bool:
        await self._change_index(profile, registration_id, mutating=True)
        tokens = registration.tokens if registration else None
        revoked = (
            await self._oauth.revoke(registration, tokens)
            if registration is not None and tokens is not None
            else registration is not None
        )
        if registration is not None and tokens is not None:
            await self._write_mutating(registration_id, replace(registration, tokens=None))
        if remove:
            try:
                await to_thread.run_sync(self._credentials.delete, registration_id)
            except AccountError:
                raise CredentialMutationUncertainError() from None
        try:
            await self._change_index(
                profile, registration_id, mutating=False, remove=remove, clear_selected=True
            )
        except AccountError:
            raise CredentialMutationUncertainError() from None
        return revoked

    async def profiles(self) -> list[str]:
        index = await to_thread.run_sync(self._profiles.read)
        return sorted(index.profiles) if index else []

    async def selected(self) -> str | None:
        index = await to_thread.run_sync(self._profiles.read)
        return index.selected if index else None

    async def select(self, profile: str) -> None:
        _validate_profile(profile)
        async with self._snapshot(profile, strict=True) as (index, registration):
            _connected_tokens(_require_registration(registration))
            async with self._profiles.lock("index"):
                current = await self._read_index()
                if _version(current, profile) != _version(index, profile):
                    raise ProfileRevisionConflictError()
                await finish_before_cancelling(
                    to_thread.run_sync(self._profiles.write, replace(current, selected=profile))
                )

    def provider(self, profile: str) -> ProfileTokenProvider:
        _validate_profile(profile)
        registration_id = _profile_id(self._profiles.read(), profile)
        return ProfileTokenProvider(self, profile, registration_id)

    async def _read_index(self) -> ProfileIndex:
        index = await to_thread.run_sync(self._profiles.read)
        if index is None:
            raise ReauthenticationRequiredError("Sign in to a ChatGPT profile first.")
        return index

    async def _token(self, profile: str, registration_id: str, refresh_if: str | None) -> str:
        async with self._snapshot(profile, pinned=registration_id) as (_, registration):
            registration = _require_registration(registration)
            tokens = _connected_tokens(registration)
            if tokens.identity_pending_since is not None or _should_refresh(tokens, refresh_if):
                tokens = await finish_before_cancelling(
                    self._update_token(profile, registration_id, registration, tokens, refresh_if)
                )
            now = time.time()
            unusable = tokens.expires_at <= now or refresh_if == tokens.access_token
            if unusable and now < tokens.refresh_after:
                raise AccountError(
                    "ChatGPT has not opened its token refresh window yet. Try again shortly.",
                    status_code=503,
                )
            if unusable:
                raise ReauthenticationRequiredError(
                    "ChatGPT rejected the access token. Sign in again."
                )
            return tokens.access_token

    async def _update_token(
        self,
        profile: str,
        registration_id: str,
        registration: Registration,
        tokens: ChatGPTTokens,
        refresh_if: str | None,
    ) -> ChatGPTTokens:
        if tokens.identity_pending_since is not None:
            tokens = await self._verify_pending(profile, registration_id, registration, tokens)
            registration = replace(registration, tokens=tokens)
        if not _should_refresh(tokens, refresh_if):
            return tokens
        await self._change_index(profile, registration_id, mutating=True)
        try:
            updated = await self._oauth.refresh(registration, tokens)
        except (ExpiredRefreshError, InvalidIdentityError, InvalidTokenResponseError) as error:
            await self._write_mutating(registration_id, replace(registration, tokens=None))
            await self._finish_mutation(profile, registration_id)
            raise ReauthenticationRequiredError(str(error)) from None
        except AccountError:
            raise CredentialMutationUncertainError() from None
        await self._write_mutating(registration_id, replace(registration, tokens=updated))
        await self._finish_mutation(profile, registration_id)
        if updated.identity_pending_since is not None:
            return await self._verify_pending(
                profile, registration_id, replace(registration, tokens=updated), updated
            )
        return updated

    async def _verify_pending(
        self,
        profile: str,
        registration_id: str,
        registration: Registration,
        tokens: ChatGPTTokens,
    ) -> ChatGPTTokens:
        try:
            verified = await self._oauth.confirm_refreshed_identity(registration, tokens)
        except InvalidIdentityError as error:
            await self._change_index(profile, registration_id, mutating=True)
            await self._write_mutating(registration_id, replace(registration, tokens=None))
            await self._finish_mutation(profile, registration_id)
            raise ReauthenticationRequiredError(str(error)) from None
        await self._change_index(profile, registration_id, mutating=True)
        await self._write_mutating(registration_id, replace(registration, tokens=verified))
        await self._finish_mutation(profile, registration_id)
        return verified

    async def _write_mutating(self, registration_id: str, registration: Registration) -> None:
        try:
            await to_thread.run_sync(self._credentials.write, registration_id, registration)
        except AccountError:
            raise CredentialMutationUncertainError() from None

    async def _finish_mutation(self, profile: str, registration_id: str) -> None:
        try:
            await self._change_index(profile, registration_id, mutating=False)
        except AccountError:
            raise CredentialMutationUncertainError() from None


class ProfileTokenProvider:
    def __init__(self, manager: AccountManager, profile: str, registration_id: str) -> None:
        self._manager = manager
        self._profile = profile
        self._registration_id = registration_id

    async def access_token(self, *, refresh_if: str | None = None) -> str:
        return await self._manager._token(self._profile, self._registration_id, refresh_if)

    @property
    def registration_id(self) -> str:
        return self._registration_id


def _profile_id(index: ProfileIndex | None, profile: str) -> str:
    if index is None or profile not in index.profiles:
        raise ReauthenticationRequiredError("This ChatGPT profile is unknown. Sign in first.")
    return index.profiles[profile]


def _require_registration(registration: Registration | None) -> Registration:
    if registration is None:
        raise ReauthenticationRequiredError("This profile has no saved sign-in. Sign in again.")
    return registration


def _connected_tokens(registration: Registration) -> ChatGPTTokens:
    if registration.tokens is None:
        raise ReauthenticationRequiredError("This ChatGPT profile needs a new sign-in.")
    return registration.tokens


def _should_refresh(tokens: ChatGPTTokens, refresh_if: str | None) -> bool:
    now = time.time()
    return now >= tokens.refresh_after and (
        tokens.expires_at <= now + _REFRESH_MARGIN or refresh_if == tokens.access_token
    )
