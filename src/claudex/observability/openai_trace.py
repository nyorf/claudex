import json
import os
import queue
import stat
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, TextIO, TypedDict
from uuid import uuid4


class ToolResultSize(TypedDict):
    input_item_index: int
    tool_name: str
    result_hmac: str | None
    output_json_bytes: int
    text_utf8_bytes: int
    image_count: int
    estimated_text_tokens: int


type TraceValue = str | int | bool | None | list[ToolResultSize]

_MAX_BYTES = 5 * 1024 * 1024
_MAX_RECORD_BYTES = 16 * 1024
_BACKUPS = 2
_QUEUE_SIZE = 1024
_WARNING = "Claudex could not record every OpenAI diagnostic event. Check the trace file.\n"
_STOP = object()


class TraceSink(Protocol):
    def __call__(self, event: str, /, **fields: TraceValue) -> None: ...


class TraceSetupError(Exception):
    pass


class _TraceWriter:
    def __init__(self, directory: Path, output: TextIO) -> None:
        self._directory = directory
        self._output = output
        self._capture_id = uuid4().hex
        self._queue: queue.Queue[tuple[int, str, str, dict[str, TraceValue]] | object] = (
            queue.Queue(maxsize=_QUEUE_SIZE)
        )
        self._lock = threading.Lock()
        self._sequence = 0
        self._dropped = 0
        self._warned = False
        self._closed = False
        self._thread = threading.Thread(
            target=self._write, name="claudex-openai-trace", daemon=True
        )
        self._thread.start()

    def __call__(self, event: str, /, **fields: TraceValue) -> None:
        with self._lock:
            if self._closed:
                return
            self._sequence += 1
            try:
                self._queue.put_nowait(
                    (self._sequence, datetime.now(UTC).isoformat(), event, fields)
                )
            except queue.Full:
                self._dropped += 1

    def close(self) -> None:
        with self._lock:
            self._closed = True
        try:
            self._queue.put(_STOP, timeout=2)
        except queue.Full:
            self._warn()
            return
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            self._warn()

    def _warn(self) -> None:
        if self._warned:
            return
        self._warned = True
        with suppress(OSError):
            sys.stderr.write(_WARNING)

    def _write(self) -> None:
        try:
            while True:
                item = self._queue.get()
                if item is _STOP:
                    self._finish()
                    return
                assert isinstance(item, tuple)
                sequence, timestamp, event, fields = item
                if self._dropped:
                    self._warn()
                self._record(sequence, timestamp, event, fields)
        except OSError, ValueError, TypeError, UnicodeError:
            self._warn()
        finally:
            with suppress(OSError):
                self._output.close()

    def _finish(self) -> None:
        with self._lock:
            self._sequence += 1
            sequence = self._sequence
            dropped = self._dropped
        self._record(
            sequence, datetime.now(UTC).isoformat(), "trace_finished", {"dropped_records": dropped}
        )

    def _record(
        self, sequence: int, timestamp: str, event: str, fields: dict[str, TraceValue]
    ) -> None:
        record: dict[str, TraceValue] = {
            **fields,
            "capture_id": self._capture_id,
            "sequence": sequence,
            "timestamp": timestamp,
            "event": event,
        }
        encoded = json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n"
        if len(encoded) > _MAX_RECORD_BYTES:
            with self._lock:
                self._dropped += 1
            self._warn()
            return
        if self._output.tell() + len(encoded) > _MAX_BYTES:
            self._rotate()
        self._output.write(encoded)
        self._output.flush()

    def _rotate(self) -> None:
        self._output.close()
        for index in range(_BACKUPS, 0, -1):
            target = self._directory / f"openai.jsonl.{index}"
            source = self._directory / (
                "openai.jsonl" if index == 1 else f"openai.jsonl.{index - 1}"
            )
            if os.path.lexists(target):
                _check_file(target)
                target.unlink()
            if os.path.lexists(source):
                _check_file(source)
                source.replace(target)
        self._output = _new_file(self._directory / "openai.jsonl")


def _check_file(path: Path) -> None:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or bool(getattr(info, "st_file_attributes", 0) & 0x400)
        or (sys.platform != "win32" and stat.S_IMODE(info.st_mode) != 0o600)
        or (hasattr(os, "getuid") and info.st_uid != os.getuid())
    ):
        raise OSError


def _new_file(path: Path) -> TextIO:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        return os.fdopen(descriptor, "w", encoding="utf-8", newline="\n")
    except BaseException:
        os.close(descriptor)
        raise


@contextmanager
def open_trace(
    directory: Path, *, make_private: Callable[[Path], None] | None = None
) -> Iterator[TraceSink]:
    if not directory.is_absolute():
        raise TraceSetupError("Choose an absolute path for a new OpenAI trace directory.")
    if sys.platform == "win32" and make_private is None:
        raise TraceSetupError("OpenAI tracing requires private Windows directory permissions.")
    output: TextIO | None = None
    try:
        directory.mkdir(mode=0o700)
        if make_private is not None:
            make_private(directory)
        info = directory.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0) & 0x400)
            or (sys.platform != "win32" and stat.S_IMODE(info.st_mode) != 0o700)
            or (hasattr(os, "getuid") and info.st_uid != os.getuid())
        ):
            raise OSError
        path = directory / "openai.jsonl"
        output = _new_file(path)
        if make_private is not None:
            make_private(path)
    except OSError:
        if output is not None:
            output.close()
        raise TraceSetupError(
            "Claudex could not create a private OpenAI trace directory. Choose a new path."
        ) from None
    writer = _TraceWriter(directory, output)
    writer("trace_started", schema_version=2)
    try:
        yield writer
    finally:
        writer.close()
