import json
import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from pathlib import Path

import pytest

import claudex.observability.openai_trace as trace
from claudex.infrastructure.windows_security import make_private


def _open_trace(directory: Path) -> AbstractContextManager[trace.TraceSink]:
    return trace.open_trace(directory, make_private=make_private if os.name == "nt" else None)


def _records(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_trace_records_scalar_events_in_private_files(tmp_path: Path) -> None:
    directory = tmp_path / "trace"
    with _open_trace(directory) as sink:
        sink("request_started", request_id="local-1", output_tokens=None, streaming=True)
        sink("request_finished", request_id="local-1", input_tokens=14)

    records = _records(directory / "openai.jsonl")
    assert [record["event"] for record in records] == [
        "trace_started",
        "request_started",
        "request_finished",
        "trace_finished",
    ]
    assert [record["sequence"] for record in records] == [1, 2, 3, 4]
    assert records[0]["schema_version"] == 2
    assert len({record["capture_id"] for record in records}) == 1
    assert records[1]["output_tokens"] is None
    assert records[-1]["dropped_records"] == 0
    if os.name != "nt":
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert stat.S_IMODE((directory / "openai.jsonl").stat().st_mode) == 0o600


def test_trace_rejects_existing_directory_and_relative_path(tmp_path: Path) -> None:
    with pytest.raises(trace.TraceSetupError), _open_trace(tmp_path):
        pass
    with pytest.raises(trace.TraceSetupError), _open_trace(Path("relative")):
        pass


def test_trace_protects_windows_paths_before_writing(tmp_path: Path) -> None:
    directory = tmp_path / "trace"
    calls: list[Path] = []

    def protect(path: Path) -> None:
        if path.is_file():
            assert path.stat().st_size == 0
        calls.append(path)

    with trace.open_trace(directory, make_private=protect):
        pass
    assert calls == [directory, directory / "openai.jsonl"]


def test_trace_preserves_concurrent_records(tmp_path: Path) -> None:
    directory = tmp_path / "trace"
    with _open_trace(directory) as sink, ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda number: sink("attempt", attempt=number), range(100)))

    records = _records(directory / "openai.jsonl")
    assert len(records) == 102
    assert [record["sequence"] for record in records] == list(range(1, 103))
    assert {record["attempt"] for record in records[1:-1]} == set(range(100))


def test_trace_rotates_and_keeps_private_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trace, "_MAX_BYTES", 600)
    directory = tmp_path / "trace"
    with _open_trace(directory) as sink:
        for index in range(12):
            sink("event", number=index, padding="x" * 80)

    paths = [directory / "openai.jsonl", directory / "openai.jsonl.1", directory / "openai.jsonl.2"]
    assert all(path.exists() for path in paths)
    assert all(path.stat().st_size <= 600 for path in paths)
    assert _records(paths[0])[-1]["event"] == "trace_finished"
    if os.name != "nt":
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in paths)


def test_trace_reports_queue_loss_without_blocking_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(trace, "_QUEUE_SIZE", 1)
    started = threading.Event()
    entered = threading.Event()
    release = threading.Event()
    original = trace._TraceWriter._record

    def slow_record(
        self: trace._TraceWriter,
        sequence: int,
        timestamp: str,
        event: str,
        fields: dict[str, trace.TraceValue],
    ) -> None:
        if event == "request_started":
            entered.set()
            assert release.wait(3)
        original(self, sequence, timestamp, event, fields)
        if event == "trace_started":
            started.set()

    monkeypatch.setattr(trace._TraceWriter, "_record", slow_record)
    directory = tmp_path / "trace"
    with _open_trace(directory) as sink:
        assert started.wait(3)
        sink("request_started")
        assert entered.wait(3)
        for _ in range(5):
            sink("attempt")
        release.set()

    records = _records(directory / "openai.jsonl")
    assert records[-1]["event"] == "trace_finished"
    assert records[-1]["dropped_records"] == 4
    assert "could not record every OpenAI diagnostic event" in capsys.readouterr().err


def test_trace_disk_failure_does_not_raise_from_sink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail_record(
        self: trace._TraceWriter,
        sequence: int,
        timestamp: str,
        event: str,
        fields: dict[str, trace.TraceValue],
    ) -> None:
        raise OSError("sensitive details")

    monkeypatch.setattr(trace._TraceWriter, "_record", fail_record)
    with _open_trace(tmp_path / "trace") as sink:
        sink("request_started")
    captured = capsys.readouterr()
    assert "could not record every OpenAI diagnostic event" in captured.err
    assert "sensitive details" not in captured.err
