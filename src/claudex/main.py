import asyncio
import errno
import json
import os
import secrets
import shlex
import signal
import socket
import subprocess  # nosec B404
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import (
    AbstractContextManager,
    asynccontextmanager,
    contextmanager,
    nullcontext,
    suppress,
)
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx2
import uvicorn
from anyio import to_thread

from claudex.api.gateway import create_gateway
from claudex.config.launch import Launch
from claudex.domain.accounts import TokenProvider
from claudex.infrastructure.gateway_settings import (
    GatewayLaunch,
    GatewaySettingsError,
    GatewaySettingsStore,
    GatewaySnapshot,
    refresh_managed_claude,
)
from claudex.infrastructure.happier import refresh_happier
from claudex.infrastructure.terminal import terminal_arguments
from claudex.observability.logging import cache_log_file
from claudex.observability.openai_trace import TraceSink, open_trace

DEFAULT_PORT = 8765
_LOOPBACK = "127.0.0.1"
_BACKLOG = 2048


class LaunchError(Exception):
    pass


def trace_capture(directory: Path) -> AbstractContextManager[TraceSink]:
    if sys.platform == "win32":
        from claudex.infrastructure.windows_security import make_private

        return open_trace(directory, make_private=make_private)
    return open_trace(directory)


class _LocalServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        # the launcher owns signals so it can clean up the temporary settings
        yield


@dataclass(frozen=True)
class _LocalGateway:
    url: str
    settings_path: Path
    token: str = field(repr=False)
    task: asyncio.Task[None] = field(repr=False)


@dataclass(frozen=True)
class _PersistentGateway:
    store: GatewaySettingsStore
    binding: str = field(repr=False)
    effort: str
    launch: GatewayLaunch | None = None
    reuse_only: bool = False
    previous_binding: str | None = field(default=None, repr=False)
    predecessor: GatewaySnapshot | None = field(default=None, repr=False)
    resume_snapshot: GatewaySnapshot | None = field(default=None, repr=False)
    claude_config_dir: Path | None = None


def _terminate(child: asyncio.subprocess.Process) -> None:
    with suppress(ProcessLookupError):
        child.terminate()


def _register_child_signals(
    loop: asyncio.AbstractEventLoop, child: asyncio.subprocess.Process
) -> dict[signal.Signals, Any]:
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    if sys.platform == "win32":
        signal.signal(signal.SIGINT, lambda *_: None)
        signal.signal(signal.SIGTERM, lambda *_: loop.call_soon_threadsafe(_terminate, child))
    else:
        loop.add_signal_handler(signal.SIGINT, lambda: None)
        loop.add_signal_handler(signal.SIGTERM, _terminate, child)
    return previous


def _register_stop_signals(
    loop: asyncio.AbstractEventLoop, stop: asyncio.Event
) -> dict[signal.Signals, Any]:
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    for sig in previous:
        if sys.platform == "win32":
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
        else:
            loop.add_signal_handler(sig, stop.set)
    return previous


def _restore_signals(loop: asyncio.AbstractEventLoop, previous: dict[signal.Signals, Any]) -> None:
    for sig, handler in previous.items():
        if sys.platform != "win32":
            loop.remove_signal_handler(sig)
        signal.signal(sig, handler)


async def _wait_for_start(server: _LocalServer, task: asyncio.Task[None]) -> None:
    async with asyncio.timeout(10):
        while not server.started:
            if task.done():
                await task
                raise LaunchError("The local gateway stopped before startup.")
            await asyncio.sleep(0.02)


def _bind(listener: socket.socket, port: int, backlog: int) -> str:
    try:
        if sys.platform == "win32":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((_LOOPBACK, port))
        # listening claims the port before handing the socket to Uvicorn
        listener.listen(backlog)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            raise LaunchError(f"Port {port} is already in use on {_LOOPBACK}.") from exc
        raise LaunchError(f"Cannot bind the local gateway to {_LOOPBACK}.") from exc
    _, bound_port = listener.getsockname()
    return f"http://{_LOOPBACK}:{bound_port}"


def _gateway_binding(
    registration_id: str,
    launch: Launch,
    effort: str,
    *,
    legacy: bool = False,
    unversioned: bool = False,
) -> str:
    # a stale Claude configuration must fail authentication when routing or context changes
    routes = {
        alias: asdict(replace(route, efforts=dict(route.efforts)))
        for alias, route in launch.routes.items()
    }
    configuration = {
        "registration_id": registration_id,
        "model": launch.model,
        "context_window": launch.context_window,
        "routes": routes,
        "effort": effort,
    }
    changed_ids = launch.desktop_models != {alias: alias for alias in launch.routes}
    if not legacy and (launch.aliases or launch.families or changed_ids):
        configuration.update(
            aliases=launch.aliases, families=launch.families, desktop_models=launch.desktop_models
        )
    if not legacy and not unversioned:
        configuration.update(version=2, auto_mode_model=launch.auto_mode_model)
    canonical = json.dumps(configuration, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode()).hexdigest()


@asynccontextmanager
async def _local_gateway(
    client: httpx2.AsyncClient,
    provider: TokenProvider,
    launch: Launch,
    port: int,
    persistence: _PersistentGateway | None = None,
    stop: asyncio.Event | None = None,
    *,
    openai_trace: TraceSink | None = None,
) -> AsyncIterator[_LocalGateway]:
    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener,
        TemporaryDirectory(prefix="claudex-launch-") as settings_directory,
    ):
        base_url = _bind(listener, port, _BACKLOG)
        if persistence is not None and persistence.previous_binding is not None:
            await to_thread.run_sync(
                partial(
                    persistence.store.migrate_binding,
                    expected_token=(
                        persistence.resume_snapshot.settings["env"]["ANTHROPIC_AUTH_TOKEN"]
                        if persistence.resume_snapshot is not None
                        else None
                    ),
                ),
                port,
                persistence.previous_binding,
                persistence.binding,
            )
        gateway_token = (
            secrets.token_urlsafe(32)
            if persistence is not None and persistence.predecessor is not None
            else await to_thread.run_sync(
                partial(
                    persistence.store.load,
                    reuse_only=persistence.reuse_only,
                    expected_token=(
                        persistence.resume_snapshot.settings["env"]["ANTHROPIC_AUTH_TOKEN"]
                        if persistence.resume_snapshot is not None
                        else None
                    ),
                ),
                port,
                persistence.binding,
            )
            if persistence is not None
            else secrets.token_urlsafe(32)
        )
        happier_token = (
            await to_thread.run_sync(persistence.store.happier_token, port)
            if persistence is not None and sys.platform in {"darwin", "linux"}
            else None
        )
        app = create_gateway(
            launch.routes,
            client=client,
            token_provider=provider,
            gateway_token=gateway_token,
            happier_token=happier_token,
            stop=stop.set if stop is not None else None,
            aliases={
                **launch.aliases,
                **{wire: route for route, wire in launch.desktop_models.items()},
            },
            families=launch.families,
            openai_trace=openai_trace,
        )
        server = _LocalServer(
            uvicorn.Config(
                app,
                access_log=False,
                log_config=None,
                proxy_headers=False,
                timeout_graceful_shutdown=5,
                backlog=_BACKLOG,
            )
        )
        settings_path = Path(settings_directory) / "settings.json"
        if sys.platform == "win32":
            from claudex.infrastructure.windows_security import make_private

            await to_thread.run_sync(make_private, Path(settings_directory))
        # the highest local settings scope keeps a saved gateway token from replacing this one
        fd = os.open(settings_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            if sys.platform == "win32":
                await to_thread.run_sync(make_private, settings_path)
            json.dump(launch.settings(base_url, gateway_token, environ=os.environ), file)
        if persistence is not None:
            settings = launch.persistent_settings(
                base_url, gateway_token, persistence.effort, environ=os.environ
            )
            await to_thread.run_sync(
                partial(
                    persistence.store.publish,
                    happier_token=happier_token,
                    effort_levels={
                        alias: tuple(route.efforts) for alias, route in launch.routes.items()
                    },
                    desktop_models=launch.desktop_models,
                    desktop_families=launch.desktop_families,
                    route_aliases=launch.aliases,
                    route_families=launch.families,
                    predecessor=(
                        (
                            persistence.predecessor.binding,
                            persistence.predecessor.settings["env"]["ANTHROPIC_AUTH_TOKEN"],
                        )
                        if persistence.predecessor is not None
                        else None
                    ),
                    predecessor_settings=(
                        persistence.predecessor.settings
                        if persistence.predecessor is not None
                        else None
                    ),
                    predecessor_snapshot=persistence.predecessor,
                ),
                port,
                persistence.binding,
                gateway_token,
                settings,
                persistence.launch,
            )
            if happier_token is not None:
                try:
                    snapshot = await to_thread.run_sync(persistence.store.snapshot, port)
                    await to_thread.run_sync(
                        refresh_happier, persistence.store.state_dir, port, snapshot
                    )
                except GatewaySettingsError:
                    print(
                        "Could not refresh all Happier settings. Review the affected "
                        "configuration and run claudex configure happier again.",
                        file=sys.stderr,
                        flush=True,
                    )
            previous_digest = (
                sha256(
                    persistence.predecessor.settings["env"]["ANTHROPIC_AUTH_TOKEN"].encode()
                ).hexdigest()
                if persistence.predecessor is not None
                else (
                    persistence.resume_snapshot.predecessor[1]
                    if persistence.resume_snapshot is not None
                    and persistence.resume_snapshot.predecessor is not None
                    else None
                )
            )
            if previous_digest is not None and persistence.claude_config_dir is not None:
                try:
                    await to_thread.run_sync(
                        refresh_managed_claude,
                        persistence.claude_config_dir,
                        previous_digest,
                        settings,
                    )
                except GatewaySettingsError:
                    print(
                        "Could not refresh managed Claude settings. "
                        "Review them and run claudex configure again.",
                        file=sys.stderr,
                        flush=True,
                    )
        gateway = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            try:
                await _wait_for_start(server, gateway)
            except TimeoutError as exc:
                raise LaunchError("The local gateway did not start in time.") from exc
            yield _LocalGateway(base_url, settings_path, gateway_token, gateway)
        finally:
            server.should_exit = True
            await gateway


async def run_claude(
    client: httpx2.AsyncClient,
    provider: TokenProvider,
    claude_bin: str,
    launch: Launch,
    effort: str | None,
    args: list[str],
    *,
    openai_trace: TraceSink | None = None,
) -> int:
    loop = asyncio.get_running_loop()
    async with _local_gateway(client, provider, launch, 0, openai_trace=openai_trace) as gateway:
        env = launch.environment(dict(os.environ), gateway.url, gateway.token)
        flags = (
            launch.arguments(gateway.settings_path, effort, args)
            if openai_trace is None
            else terminal_arguments(
                launch.model,
                launch.effective_effort(effort),
                gateway.settings_path,
                args,
                aliases=launch.aliases,
                families=launch.families,
            )
        )
        child = None
        signals: dict[signal.Signals, Any] = {}
        try:
            child = await asyncio.create_subprocess_exec(claude_bin, *flags, env=env)
            signals = _register_child_signals(loop, child)
            code = await child.wait()
            return 128 - code if code < 0 else code
        except FileNotFoundError as exc:
            raise LaunchError(
                "Claude Code was not found. Install it or set CLAUDEX_CLAUDE_BIN."
            ) from exc
        finally:
            if child is not None:
                _restore_signals(loop, signals)
                if child.returncode is None:
                    with suppress(ProcessLookupError):
                        child.kill()
                    await child.wait()


async def serve_gateway(
    client: httpx2.AsyncClient,
    provider: TokenProvider,
    launch: Launch,
    effort: str | None = None,
    *,
    port: int = DEFAULT_PORT,
    claude_bin: str = "claude",
    state_dir: Path | None = None,
    binding: str | None = None,
    restart: GatewayLaunch | None = None,
    expected_binding: str | None = None,
    expected_snapshot: GatewaySnapshot | None = None,
    prior_launches: tuple[Launch, ...] = (),
    claude_config_dir: Path | None = None,
    trace_directory: Path | None = None,
) -> int:
    if not 0 <= port <= 65535:
        raise LaunchError("The port must be between 0 and 65535.")
    selected_effort = launch.effective_effort(effort)
    persistence = None
    if state_dir is not None and binding:
        if port == 0:
            raise LaunchError("Saved gateway settings require a fixed port.")
        fingerprint = _gateway_binding(binding, launch, selected_effort)
        legacy_fingerprint = _gateway_binding(binding, launch, selected_effort, legacy=True)
        unversioned = _gateway_binding(binding, launch, selected_effort, unversioned=True)
        same_router = (fingerprint, unversioned, legacy_fingerprint)
        transition = False
        checker_changed = any(
            prior.auto_mode_model != launch.auto_mode_model for prior in prior_launches
        )
        if expected_binding is not None and (
            expected_binding not in same_router or checker_changed
        ):
            transition = any(
                expected_binding
                in (
                    _gateway_binding(binding, prior, selected_effort),
                    _gateway_binding(binding, prior, selected_effort, unversioned=True),
                )
                for prior in prior_launches
            )
            if (
                not transition
                or expected_snapshot is None
                or expected_snapshot.binding != expected_binding
            ):
                raise LaunchError(
                    "The saved profile or routing changed. Start the gateway with claudex serve "
                    "--profile PROFILE, then run claudex configure or claudex desktop again."
                )
        persistence = _PersistentGateway(
            store=GatewaySettingsStore(state_dir),
            binding=fingerprint,
            effort=selected_effort,
            launch=restart,
            reuse_only=expected_binding is not None,
            previous_binding=(
                expected_binding
                if expected_binding is not None
                and expected_binding != fingerprint
                and not transition
                else None
            ),
            predecessor=expected_snapshot if transition else None,
            resume_snapshot=expected_snapshot,
            claude_config_dir=claude_config_dir,
        )
    elif any(option is not None for option in (state_dir, binding, restart, expected_binding)):
        raise LaunchError("Saved gateway settings require a state directory and profile binding.")
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    signals = _register_stop_signals(loop, stop)
    try:
        instance = (
            persistence.store.running_instance() if persistence is not None else nullcontext()
        )
        log_path = state_dir / "gateways" / "cache.jsonl" if state_dir is not None else None
        capture = trace_capture(trace_directory) if trace_directory is not None else nullcontext()
        with instance, cache_log_file(log_path), capture as trace:
            async with _local_gateway(
                client, provider, launch, port, persistence, stop, openai_trace=trace
            ) as gateway:
                if stop.is_set():
                    return 0
                arguments = [claude_bin, *launch.arguments(gateway.settings_path, effort, [])]
                command = (
                    subprocess.list2cmdline(arguments)
                    if sys.platform == "win32"
                    else shlex.join(arguments)
                )
                print(gateway.url, command, sep="\n", flush=True)
                if trace_directory is not None:
                    print(f"OpenAI trace  {trace_directory / 'openai.jsonl'}", flush=True)
                return await _wait_for_stop(gateway.task, stop)
    finally:
        _restore_signals(loop, signals)


async def _wait_for_stop(gateway: asyncio.Task[None], stop: asyncio.Event) -> int:
    stopping = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait((gateway, stopping), return_when=asyncio.FIRST_COMPLETED)
        if not stop.is_set():
            await gateway
            raise LaunchError("The local gateway stopped unexpectedly.")
        return 0
    finally:
        stopping.cancel()
        with suppress(asyncio.CancelledError):
            await stopping
