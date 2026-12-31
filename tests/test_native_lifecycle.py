"""Reliability tests for native mode: shutdown flush and fork safety."""

from __future__ import annotations

import io
import json
import os
import select
import subprocess
import sys
import textwrap
import threading
import time
import warnings
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import structguru
from structguru import _runtime


@pytest.mark.parametrize("operation", ["configure", "shutdown"])
@pytest.mark.parametrize("path", ["fused", "console", "stream"])
@pytest.mark.parametrize("overflow", ["block", "drop"])
def test_retired_writer_rejections_remain_observable(
    operation: str, path: str, overflow: str
) -> None:
    entered, release = threading.Event(), threading.Event()
    stream = io.StringIO()
    _runtime.configure(
        target="memory",
        overflow=overflow,
        colors=False,
        format="console" if path == "console" else "json",
        stream_sink=stream if path == "stream" else None,
    )
    state = _runtime.current_runtime()
    assert state is not None
    before = structguru.lifecycle_metrics()["rejected"]
    structguru.logger.info("accepted")
    errors: list[BaseException] = []

    class PausedMessage:
        def __str__(self) -> str:
            entered.set()
            assert release.wait(3)
            return "late"

    def produce() -> None:
        try:
            structguru.logger.info(PausedMessage())
        except BaseException as error:
            errors.append(error)

    producer = threading.Thread(target=produce, daemon=True)
    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        producer.start()
        try:
            assert entered.wait(2)
            if operation == "shutdown":
                structguru.shutdown()
            else:
                structguru.configure(target="memory")
        finally:
            release.set()
            producer.join(3)
    assert not producer.is_alive()
    assert not errors
    assert not captured
    assert state.writer.metrics()["written"] == 1
    assert state.writer.metrics()["dropped"] == 0
    assert structguru.lifecycle_metrics() == {"rejected": before + 1}
    if path == "stream":
        # The synchronous stream follows the native writer's outcome.
        assert [json.loads(line)["message"] for line in stream.getvalue().splitlines()] == [
            "accepted"
        ]
    structguru.shutdown()
    snapshot = structguru.lifecycle_metrics()
    structguru.logger.info("disabled")
    assert structguru.writer_metrics() is None
    assert structguru.lifecycle_metrics() == snapshot
    snapshot["rejected"] = -1
    structguru.configure(target="memory")
    structguru.set_level("DEBUG")
    structguru.update(level="INFO")
    log = structguru.Logger()
    token = log.add(io.StringIO())
    log.remove(token)
    structguru.logger.info("recovered")
    structguru.flush()
    assert structguru.lifecycle_metrics() == {"rejected": before + 1}
    assert [json.loads(line)["message"] for line in _runtime.drain_messages()] == ["recovered"]


@pytest.mark.parametrize("operation", ["shutdown", "_atexit_close"])
def test_shutdown_drains_callback_logs_and_disables_runtime(operation: str) -> None:
    # A subprocess bounds lifecycle deadlocks, including final interpreter cleanup.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""
            import json, sys, threading, warnings
            import structguru as sg
            from structguru import _runtime
            entered, release = threading.Event(), threading.Event()
            def callback(line):
                entered.set()
                assert release.wait(3)
                sg.logger.info('nested')
            sg.configure(target='memory', callable_sinks=[callback])
            state = _runtime.current_runtime()
            sg.logger.info('accepted')
            assert entered.wait(2)
            original_stop = _runtime._callable_dispatcher.stop
            def stop(*, drain, stall_timeout=None):
                release.set()
                return original_stop(drain=drain, stall_timeout=stall_timeout)
            _runtime._callable_dispatcher.stop = stop
            with warnings.catch_warnings(record=True) as captured:
                getattr(_runtime, sys.argv[1])()
                assert _runtime.current_runtime() is None
                sg.logger.info('late')
                assert not captured, captured
            assert [json.loads(line)['message'] for line in state.writer.messages()] == [
                'accepted', 'nested'
            ]
            assert sg.writer_metrics() is None
            assert sg.lifecycle_metrics() == {'rejected': 0}
        """),
            operation,
        ],
        capture_output=True,
        text=True,
        timeout=6,
    )
    assert result.returncode == 0, result.stderr


def test_earlier_atexit_handler_sees_disabled_runtime() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""
            import atexit, os, warnings
            def late():
                import structguru as sg
                with warnings.catch_warnings(record=True) as captured:
                    sg.logger.info('late handler')
                    if sg.get_config() is not None or captured:
                        os._exit(42)
            atexit.register(late)
            import structguru as sg
            sg.configure(target='memory')
            sg.logger.info('accepted')
        """),
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("operation", ["shutdown", "configure"])
@pytest.mark.parametrize("format", ["json", "console"])
def test_retirement_wakes_full_queue_producer_and_counts_rejection(
    operation: str, format: str
) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""
            import sys, threading, warnings
            from dataclasses import replace
            import structguru as sg
            from structguru import _runtime
            sg.configure(target='memory', format=sys.argv[2], maxsize=1)
            state = _runtime.current_runtime()
            state.writer.close()
            writer = _runtime._RUST._NativeStringWriter(1, paused=True)
            _runtime._runtime = replace(state, writer=writer)
            sg.logger.info('accepted')
            assert writer.metrics()['depth'] == 1
            entered, done = threading.Event(), threading.Event()
            errors = []
            def produce():
                entered.set()
                try:
                    sg.logger.info('waiting')
                except BaseException as error:
                    errors.append(error)
                finally:
                    done.set()
            producer = threading.Thread(target=produce, daemon=True)
            with warnings.catch_warnings(record=True) as captured:
                producer.start()
                assert entered.wait(2)
                assert not done.wait(0.05), 'full paused queue did not block'
                if sys.argv[1] == 'configure':
                    sg.configure(target='memory')
                else:
                    sg.shutdown()
                producer.join(3)
                assert not producer.is_alive()
                assert not errors, errors
                assert not captured, captured
            assert writer.metrics()['written'] == 1
            assert writer.metrics()['dropped'] == 0
            assert sg.lifecycle_metrics() == {'rejected': 1}
            sg.configure(target='memory')
            sg.logger.info('recovered')
            sg.flush()
            assert sg.writer_metrics()['written'] == 1
            assert sg.lifecycle_metrics() == {'rejected': 1}
            sg.shutdown()
        """),
            operation,
            format,
        ],
        capture_output=True,
        text=True,
        timeout=7,
    )
    assert result.returncode == 0, result.stderr


def test_full_queue_is_not_reclassified_when_writer_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _runtime.configure(target="memory", overflow="drop", format="console")
    state = _runtime.current_runtime()
    assert state is not None and _runtime._RUST is not None
    state.writer.close()
    writer = _runtime._RUST._NativeStringWriter(1, paused=True)
    assert writer.enqueue_outcome("accepted", False) == "accepted"
    before = structguru.lifecycle_metrics()

    class ClosingWriter:
        def __getattr__(self, name: str):
            return getattr(writer, name)

        def log(self, *args):
            outcome = writer.log(*args)
            structguru.shutdown()
            return outcome

        def log_capture(self, *args):
            outcome = writer.log_capture(*args)
            structguru.shutdown()
            return outcome

    monkeypatch.setattr(_runtime, "_runtime", replace(state, writer=ClosingWriter()))
    _runtime._reset_drop_count()
    with pytest.warns(UserWarning, match="queue full"):
        structguru.logger.info("overflow")
    assert writer.metrics()["dropped"] == 1
    assert writer.metrics()["written"] == 1
    assert structguru.lifecycle_metrics() == before


def _paused_one_slot_writer(monkeypatch: pytest.MonkeyPatch, **changes: Any) -> Any:
    """Configure drop mode on a paused one-slot writer: the first record fills it."""
    _runtime.configure(target="memory", overflow="drop", **changes)
    state = _runtime.current_runtime()
    assert state is not None and _runtime._RUST is not None
    state.writer.close()
    writer = _runtime._RUST._NativeStringWriter(1, paused=True)
    monkeypatch.setattr(_runtime, "_runtime", replace(state, writer=writer))
    _runtime._reset_drop_count()
    return writer


def test_queue_dropped_record_still_reaches_stream_callable_and_sentry_sinks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An overflow drop in drop mode is a loss for the writer's destination only.

    The stream sink, the callable sinks, and the Sentry hook still receive the
    record, and the callable queue does not count it as dropped.
    """
    stream = io.StringIO()
    lines: list[str] = []
    events: list[str] = []
    writer = _paused_one_slot_writer(
        monkeypatch,
        stream_sink=stream,
        callable_sinks=[lines.append],
        sentry_processor=lambda _logger, method, event: events.append(event["event"]),
    )
    try:
        with pytest.warns(UserWarning, match="queue full"):
            structguru.logger.info("accepted")
            structguru.logger.info("dropped by the native queue")
        assert _runtime._callable_dispatcher.flush(stall_timeout=3) == 0
    finally:
        writer.resume()
        writer.close()

    assert writer.metrics()["dropped"] == 1
    expected = ["accepted", "dropped by the native queue"]
    assert [json.loads(line)["message"] for line in lines] == expected
    assert stream.getvalue().count("dropped by the native queue") == 1
    assert events == expected
    metrics = _runtime.writer_metrics()
    assert metrics is not None and metrics["callable_dropped"] == 0


def test_queue_full_warning_is_emitted_for_the_first_and_every_thousandth_drop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The queue-full warning is rate-limited to the first drop and every 1000th."""
    writer = _paused_one_slot_writer(monkeypatch)
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            structguru.logger.info("accepted")
            for _ in range(2500):
                structguru.logger.info("dropped")
    finally:
        writer.resume()
        writer.close()

    # The writer's own warning, as distinct from the callable queue's.
    drops = [
        int(str(warning.message).split("dropped ")[1].split(" ")[0])
        for warning in caught
        if "native logging dropped" in str(warning.message)
    ]
    assert drops == [1, 1000, 2000], [str(warning.message) for warning in caught]
    assert writer.metrics()["dropped"] == 2500


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_lifecycle_metrics_start_fresh_in_forked_child() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""
            import os, signal, warnings
            import structguru as sg
            from structguru import _runtime
            sg.configure(target='memory')
            _runtime.current_runtime().writer.close()
            with warnings.catch_warnings(record=True) as captured:
                sg.logger.info('closed writer')
                assert not captured
            assert sg.lifecycle_metrics() == {'rejected': 1}
            sg.configure(target='memory')
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', DeprecationWarning)
                pid = os.fork()
            if pid == 0:
                signal.alarm(3)
                if sg.lifecycle_metrics() != {'rejected': 0}:
                    os._exit(42)
                sg.logger.info('child')
                sg.flush()
                os._exit(0 if sg.writer_metrics()['written'] == 1 else 43)
            _, status = os.waitpid(pid, 0)
            assert os.waitstatus_to_exitcode(status) == 0, status
            assert sg.lifecycle_metrics() == {'rejected': 1}
            sg.shutdown()
        """),
        ],
        capture_output=True,
        text=True,
        timeout=6,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("operation", ["flush", "before_fork"])
def test_final_native_drain_includes_callback_logs(
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, release = threading.Event(), threading.Event()
    order: list[str] = []

    def callback(line: str) -> None:
        entered.set()
        assert release.wait(3)
        structguru.logger.info("callback record")
        order.append("callback")

    _runtime.configure(target="memory", callable_sinks=[callback])
    state = _runtime.current_runtime()
    assert state is not None

    class WriterProbe:
        def __getattr__(self, name: str):
            return getattr(state.writer, name)

        def flush(self, stall_timeout: float | None = None) -> int:
            order.append("native flush")
            return state.writer.flush(stall_timeout=stall_timeout)

    monkeypatch.setattr(_runtime, "_runtime", replace(state, writer=WriterProbe()))
    structguru.logger.info("outer record")
    assert entered.wait(2)
    dispatcher = _runtime._callable_dispatcher
    original_flush = dispatcher.flush

    def release_and_drain(stall_timeout: float | None = None) -> int:
        release.set()
        return original_flush(stall_timeout)

    monkeypatch.setattr(dispatcher, "flush", release_and_drain)
    try:
        operation_fn = structguru.flush if operation == "flush" else _runtime._before_fork
        operation_fn()
        assert order == ["callback", "native flush"]
        assert any("callback record" in line for line in state.writer.messages())
    finally:
        release.set()
        _runtime.shutdown()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
@pytest.mark.parametrize("held", ["root", "ids", "logger", "bridge"])
def test_child_sink_operations_replace_inherited_locks(held: str) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent(f"""
            import io, os, signal, threading, warnings
            from structguru import configure, flush, shutdown, core, _handlers
            from structguru.integrations import stdlib
            configure(target='null')
            log = core.Logger()
            token = log.add(io.StringIO())
            clone = log.bind(child=True)
            bridge = stdlib.install_stdlib_bridge()
            locks = {{'root': _handlers._root_attach_lock, 'ids': _handlers._id_counter_lock,
                     'logger': log._lock, 'bridge': stdlib._bridge_lock}}
            entered, release = threading.Event(), threading.Event()
            def hold():
                with locks[{held!r}]:
                    entered.set()
                    release.wait()
            holder = threading.Thread(target=hold)
            holder.start()
            assert entered.wait(2)
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', DeprecationWarning)
                pid = os.fork()
            if pid == 0:
                signal.signal(signal.SIGALRM, lambda *_: os._exit(42))
                signal.alarm(3)
                try:
                    assert clone._lock is log._lock
                    clone.remove(token)
                    stream = io.StringIO()
                    new_token = log.add(stream)
                    log.error('child record')
                    flush()
                    assert 'child record' in stream.getvalue()
                    clone.remove(new_token)
                    stdlib.uninstall_stdlib_bridge(bridge)
                    shutdown()
                except BaseException:
                    os._exit(1)
                os._exit(0)
            _, status = os.waitpid(pid, 0)
            release.set()
            holder.join(2)
            stdlib.uninstall_stdlib_bridge(bridge)
            log.remove(token)
            shutdown()
            assert os.waitstatus_to_exitcode(status) == 0, status
        """),
        ],
        capture_output=True,
        text=True,
        timeout=8,
    )
    assert result.returncode == 0, result.stderr


def test_close_drains_buffered_records() -> None:
    """flush() must drain queued records to the sink before they are read."""
    _runtime.configure(service="svc", target="memory")
    try:
        structguru.logger.info("last message")
        _runtime.flush_native()
        assert any("last message" in line for line in _runtime.drain_messages())
    finally:
        _runtime.shutdown()


def test_metrics_track_enqueue_and_write() -> None:
    _runtime.configure(service="svc", target="memory")
    try:
        for _ in range(5):
            structguru.logger.info("m")
        _runtime.flush_native()
        metrics = _runtime.writer_metrics()
        assert metrics is not None
        assert metrics["enqueued"] == 5
        assert metrics["written"] == 5
        assert metrics["dropped"] == 0
    finally:
        _runtime.shutdown()


def test_block_overflow_never_drops_under_backpressure() -> None:
    """A small bounded queue in block mode must apply backpressure, not drop."""
    _runtime.configure(service="svc", target="memory", maxsize=4, overflow="block")
    try:
        for _ in range(200):
            structguru.logger.info("m")
        _runtime.flush_native()
        metrics = _runtime.writer_metrics()
        assert metrics is not None
        assert metrics["enqueued"] == 200
        assert metrics["written"] == 200
        assert metrics["dropped"] == 0
    finally:
        _runtime.shutdown()


def test_drop_emits_rate_limited_warning() -> None:
    _runtime._reset_drop_count()
    with pytest.warns(UserWarning, match="dropped"):
        _runtime._note_drop()


def test_disable_during_in_flight_formatting_never_raises() -> None:
    """A record that started before shutdown may be retired, but cannot crash."""
    formatting_started = threading.Event()
    resume_formatting = threading.Event()
    errors: list[BaseException] = []

    class SlowMessage:
        def __str__(self) -> str:
            formatting_started.set()
            assert resume_formatting.wait(timeout=2)
            return "in flight"

    _runtime.configure(target="null")

    def emit() -> None:
        try:
            structguru.logger.info(SlowMessage())
        except BaseException as exc:  # capture the exact regression, including AssertionError
            errors.append(exc)

    producer = threading.Thread(target=emit)
    producer.start()
    assert formatting_started.wait(timeout=1)
    _runtime.shutdown()
    resume_formatting.set()
    producer.join(timeout=2)

    assert not producer.is_alive()
    assert errors == []


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires os.fork (POSIX)")
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_native_writer_survives_fork() -> None:
    """After fork, the child respawns its writer and logs without deadlocking.

    The parent's background writer thread does not exist in the child; if the
    child tried to use or join it, this test would hang (caught by the select
    timeout). The registered ``after_in_child`` hook must swap in a fresh writer.

    CPython 3.12+ warns that forking a multi-threaded process may deadlock the
    child. That is exactly the prefork-server situation this test exercises, so
    ``os.fork()`` cannot be swapped for ``subprocess`` or a ``spawn`` context
    without losing the inherited writer thread; the warning is filtered instead.
    """
    _runtime.configure(service="svc", target="memory")
    try:
        structguru.logger.info("parent log")
        read_fd, write_fd = os.pipe()
        pid = os.fork()
        if pid == 0:  # child
            try:
                structguru.logger.info("child log")
                _runtime.flush_native()
                logged = any("child log" in line for line in _runtime.drain_messages())
                os.write(write_fd, b"1" if logged else b"0")
            except BaseException:
                os.write(write_fd, b"E")
            finally:
                os._exit(0)

        # parent
        os.close(write_fd)
        ready, _, _ = select.select([read_fd], [], [], 5.0)
        assert ready, "child deadlocked after fork (no writer respawn)"
        result = os.read(read_fd, 1)
        os.close(read_fd)
        os.waitpid(pid, 0)
        assert result == b"1", f"child failed to log natively after fork: {result!r}"
    finally:
        _runtime.shutdown()


def test_flush_returns_while_other_threads_keep_logging(tmp_path: Path) -> None:
    """flush() waits for records enqueued before it, not for a quiet moment.

    Waiting for an empty queue never completes while several threads keep
    logging to a sink slower than they are, which stalled the pre-fork drain
    for tens of seconds.
    """
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""
            import os, sys, threading, time
            import structguru as sg
            from structguru import _runtime

            _runtime.configure(
                service="svc",
                target="stdout",
                file_path=os.path.join(sys.argv[1], "app.log"),
                level="INFO",
                maxsize=64,
            )
            stop = threading.Event()

            def produce():
                while not stop.is_set():
                    sg.logger.info("busy record with a payload", a=1, b="two")

            threads = [threading.Thread(target=produce, daemon=True) for _ in range(4)]
            for thread in threads:
                thread.start()
            time.sleep(0.3)
            started = time.perf_counter()
            _runtime.flush()
            elapsed = time.perf_counter() - started
            stop.set()
            for thread in threads:
                thread.join(5)
            metrics = _runtime.writer_metrics()
            assert metrics["dropped"] == 0, metrics
            assert elapsed < 5, f"flush under load took {elapsed:.1f}s"
            _runtime.shutdown()
        """),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_fork_is_bounded_while_other_threads_keep_logging(tmp_path: Path) -> None:
    """The pre-fork drain must not block a prefork server under logging load."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""
            import os, sys, threading, time
            import structguru as sg
            from structguru import _runtime

            _runtime.configure(
                service="svc",
                target="stdout",
                file_path=os.path.join(sys.argv[1], "app.log"),
                level="INFO",
                maxsize=64,
            )
            stop = threading.Event()

            def produce():
                while not stop.is_set():
                    sg.logger.info("busy record with a payload", a=1, b="two")

            threads = [threading.Thread(target=produce, daemon=True) for _ in range(4)]
            for thread in threads:
                thread.start()
            time.sleep(0.3)
            started = time.perf_counter()
            pid = os.fork()
            if pid == 0:
                try:
                    sg.logger.info("child")
                    _runtime.flush()
                    os._exit(0)
                except BaseException:
                    os._exit(7)
            elapsed = time.perf_counter() - started
            stop.set()
            for thread in threads:
                thread.join(5)
            _, status = os.waitpid(pid, 0)
            assert os.waitstatus_to_exitcode(status) == 0, status
            assert elapsed < 5, f"fork under load took {elapsed:.1f}s"
            _runtime.shutdown()
        """),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_forked_child_stdout_writer_ignores_parent_blocked_in_write() -> None:
    """A parent worker blocked writing to stdout must not stall the child's writer.

    After the pre-fork flush, the parent's fd 1 becomes a full pipe nobody reads,
    so its worker is blocked inside a stdout write at fork time. The child points
    fd 1 at ``/dev/null``; any hang there comes from inherited stdout state.
    """
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""
            import os, signal, threading, time, warnings
            warnings.simplefilter("ignore", DeprecationWarning)
            read_end, write_end = os.pipe()
            os.dup2(write_end, 1)
            draining = threading.Event()
            draining.set()

            def drain():
                while draining.is_set():
                    os.read(read_end, 65536)

            def block_stdout_worker():
                # Runs after structguru's pre-fork flush: stop draining and queue
                # more than a pipe's worth of records so the worker blocks mid-write.
                draining.clear()
                for _ in range(1000):
                    sg.logger.info("x" * 200)
                time.sleep(0.3)

            # Before-fork hooks run in reverse order, so this runs after structguru's.
            os.register_at_fork(before=block_stdout_worker)
            threading.Thread(target=drain, daemon=True).start()
            import structguru as sg

            sg.configure(service="svc", target="stdout", maxsize=2048)
            pid = os.fork()
            if pid == 0:
                signal.alarm(5)
                os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
                sg.logger.info("child")
                sg.flush()
                os._exit(0 if sg.writer_metrics()["written"] == 1 else 3)
            _, status = os.waitpid(pid, 0)
            os.write(2, f"child wait status {status}".encode())
            # The parent's worker stays blocked on the pipe; skip the exit drain.
            os._exit(0 if os.waitstatus_to_exitcode(status) == 0 else 1)
        """),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_forked_child_disables_logging_when_writer_cannot_restart(tmp_path: Path) -> None:
    """A child whose replacement writer fails is disabled, never left hanging."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""
            import os, signal, sys, warnings
            warnings.simplefilter("ignore", DeprecationWarning)
            import structguru as sg
            from structguru import _runtime

            path = os.path.join(sys.argv[1], "app.log")
            sg.configure(service="svc", file_path=path, maxsize=4)
            sg.logger.info("parent")
            sg.flush()
            # The parent keeps its open lock file; the child's reopen fails,
            # even for root.
            os.remove(path + ".lock")
            os.mkdir(path + ".lock")
            parent_dispatcher = _runtime._callable_dispatcher
            pid = os.fork()
            if pid == 0:
                signal.alarm(5)
                if _runtime.current_runtime() is not None:
                    os._exit(3)
                if _runtime._callable_dispatcher is parent_dispatcher:
                    os._exit(4)
                for i in range(8):  # more than maxsize: nothing may block
                    sg.logger.info("child", i=i)
                sg.flush()
                sg.configure(service="svc", target="memory")
                sg.logger.info("reconfigured")
                sg.flush()
                os._exit(0 if sg.writer_metrics()["written"] == 1 else 5)
            _, status = os.waitpid(pid, 0)
            assert os.waitstatus_to_exitcode(status) == 0, status
            sg.logger.info("parent after fork")
            sg.shutdown()
        """),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "Exception ignored" not in result.stderr
    assert result.stderr.count("logging is disabled in this forked process") == 1
    messages = [json.loads(line)["message"] for line in (tmp_path / "app.log").open()]
    assert messages == ["parent", "parent after fork"]


def test_fork_restart_diagnostic_omits_exception_text(capfd: pytest.CaptureFixture[str]) -> None:
    class SensitiveError(OSError):
        def __str__(self) -> str:
            raise AssertionError("diagnostics must not stringify exceptions")

    _runtime._report_fork_respawn_failure(SensitiveError("SYNTHETIC_TOKEN"))
    diagnostic = capfd.readouterr().err
    assert "logging is disabled in this forked process" in diagnostic
    assert "SensitiveError" in diagnostic
    assert "SYNTHETIC_TOKEN" not in diagnostic


def test_shutdown_abandons_a_callable_sink_that_never_returns() -> None:
    """A sink stuck forever must not hold shutdown (and interpreter exit) open."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""
            import threading, time, warnings
            import structguru as sg
            from structguru import _runtime

            _runtime._CALLABLE_STALL_TIMEOUT = 0.3
            never = threading.Event()
            entered = threading.Event()

            def hang(line):
                entered.set()
                never.wait()

            _runtime.configure(
                service="svc", target="memory", level="INFO", callable_sinks=[hang]
            )
            sg.logger.info("stuck")
            sg.logger.info("queued behind the stuck delivery")
            assert entered.wait(5)
            started = time.perf_counter()
            with warnings.catch_warnings(record=True) as captured:
                warnings.simplefilter("always")
                _runtime.shutdown()
            elapsed = time.perf_counter() - started
            assert elapsed < 5, f"shutdown blocked for {elapsed:.1f}s"
            assert any("abandoned" in str(w.message) for w in captured), captured
            assert _runtime.current_runtime() is None
            # Release the sink while the interpreter is alive: the abandoned
            # worker must unwind without delivering anything else. Waking a
            # Python thread during interpreter finalization aborts inside
            # CPython, which is why the sink is never left parked here.
            never.set()
            time.sleep(0.2)
            # Logging still works after the stalled generation is abandoned.
            _runtime.configure(service="svc", target="memory", level="INFO")
            sg.logger.info("after recovery")
            _runtime.flush()
            assert any(
                "after recovery" in line for line in _runtime.drain_messages()
            )
            _runtime.shutdown()
        """),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_abandonment_warning_reaches_stderr_without_a_catcher() -> None:
    # A subprocess has no catch_warnings recorder, so this exercises the
    # display path. That path must still reach stderr when the pipe has room.
    env = os.environ.copy()
    env["STRUCTGURU_AUTOCONFIGURE"] = "0"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""
                from structguru import _runtime

                _runtime._note_writer_abandoned(2)
                _runtime._note_abandoned(0)
            """),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert "abandoned 2 native record(s)" in result.stderr
    assert "callable sink delivery" not in result.stderr


@pytest.mark.skipif(os.name != "posix", reason="non-blocking pipe flags are Unix-specific")
def test_flush_returns_when_stdout_and_stderr_share_a_full_pipe(tmp_path: Path) -> None:
    """A full shared pipe must not hold flush() after the stall limit.

    The native write blocks, the drain times out, and the abandonment warning
    would otherwise write to that same pipe. Records still queued are
    discarded. Once a reader resumes, only the write already in progress finishes.
    """
    ready = tmp_path / "ready"
    go = tmp_path / "go"
    result_path = tmp_path / "result"
    env = os.environ.copy()
    env["STRUCTGURU_AUTOCONFIGURE"] = "0"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                """
                import os
                import sys
                import time

                import structguru as sg
                from structguru import _runtime

                ready, go, result = sys.argv[1:]
                _runtime._CALLABLE_STALL_TIMEOUT = 0.3
                sg.configure(target="stdout")
                # Fill fd 1, then put it back into blocking mode. A non-blocking
                # duplicate would share the open-file description and make the
                # worker's own writes fail instead of block. The bytes stay
                # buffered either way.
                was_blocking = os.get_blocking(1)
                os.set_blocking(1, False)
                try:
                    chunk = b"x" * 65536
                    while True:
                        try:
                            os.write(1, chunk)
                        except BlockingIOError:
                            break
                finally:
                    os.set_blocking(1, was_blocking)

                for message in ("INFLIGHT", "QUEUED-B", "QUEUED-C"):
                    sg.logger.info(message)
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    metrics = sg.writer_metrics()
                    if metrics is not None and metrics["dequeued"] == 1:
                        break
                    time.sleep(0.01)
                else:
                    raise SystemExit(
                        f"worker did not block in the first write: {sg.writer_metrics()}"
                    )

                started = time.monotonic()
                sg.flush()
                elapsed = time.monotonic() - started
                metrics = sg.writer_metrics()
                assert metrics is not None
                with open(ready, "w") as status:
                    status.write(
                        f"elapsed={elapsed:.3f} dequeued={metrics['dequeued']} "
                        f"depth={metrics['depth']} written={metrics['written']} "
                        f"enqueued={metrics['enqueued']}\\n"
                    )
                deadline = time.monotonic() + 5
                while not os.path.exists(go) and time.monotonic() < deadline:
                    time.sleep(0.01)
                if not os.path.exists(go):
                    raise SystemExit("reader did not start")
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    metrics = sg.writer_metrics()
                    assert metrics is not None
                    if metrics["written"] >= 1:
                        break
                    time.sleep(0.01)
                time.sleep(0.2)
                metrics = sg.writer_metrics()
                assert metrics is not None
                with open(result, "w") as status:
                    status.write(
                        f"written={metrics['written']} dequeued={metrics['dequeued']} "
                        f"depth={metrics['depth']}\\n"
                    )
                sg.shutdown()
                """
            ),
            str(ready),
            str(go),
            str(result_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
    )
    assert proc.stdout is not None
    try:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if ready.exists() and "enqueued=" in ready.read_text(encoding="utf-8"):
                break
            if proc.poll() is not None:
                break
            time.sleep(0.02)
        if not ready.exists() or "enqueued=" not in ready.read_text(encoding="utf-8"):
            proc.kill()
            tail = proc.stdout.read()[-2000:]
            proc.wait(timeout=5)
            raise AssertionError(
                "flush did not return before the deadline\n" + tail.decode("utf-8", "replace")
            )

        output: list[bytes] = []

        def _read() -> None:
            assert proc.stdout is not None
            output.append(proc.stdout.read())

        reader = threading.Thread(target=_read)
        reader.start()
        go.write_text("go", encoding="utf-8")
        assert proc.wait(timeout=8) == 0
        reader.join(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    ready_text = ready.read_text(encoding="utf-8")
    elapsed = float(ready_text.split("elapsed=", 1)[1].split()[0])
    assert elapsed < 3, ready_text
    assert "dequeued=1" in ready_text
    assert "depth=0" in ready_text
    assert "written=0" in ready_text
    assert "enqueued=3" in ready_text

    result_text = result_path.read_text(encoding="utf-8")
    assert "written=1" in result_text, result_text
    assert "dequeued=1" in result_text, result_text
    assert "depth=0" in result_text, result_text
    assert output, "the pipe was not read after the stall"
    rendered = b"".join(output).decode("utf-8", "replace")
    assert "QUEUED-B" not in rendered
    assert "QUEUED-C" not in rendered


# Run inside a subprocess after structguru is configured: stderr becomes a pipe
# that nobody reads until the script drains it at the end. Filling it first
# makes every later write wait there.
_FULL_STDERR = """
    import os

    read_end, write_end = os.pipe()
    os.set_blocking(write_end, False)
    try:
        while True:
            os.write(write_end, b"x" * 65536)
    except BlockingIOError:
        pass
    finally:
        os.set_blocking(write_end, True)
    os.dup2(write_end, 2)
    os.close(write_end)
"""

# Let any thread still waiting on stderr finish, so the interpreter can exit.
_DRAIN_STDERR = """
    os.set_blocking(read_end, False)
    try:
        while os.read(read_end, 1 << 20):
            pass
    except BlockingIOError:
        pass
"""


@pytest.mark.skipif(os.name != "posix", reason="relies on Unix pipe semantics")
def test_sink_error_warning_on_a_full_stderr_neither_stops_delivery_nor_holds_shutdown(
    tmp_path: Path,
) -> None:
    """A diagnostic waiting on a full stderr must not stop the delivery thread.

    The warning for a raising sink is issued on the delivery thread. If it
    waited on stderr, that thread would stop delivering to every other sink and
    would hold the warnings lock that ``shutdown()`` needs for its own warning.
    """
    result = tmp_path / "result"
    env = os.environ.copy()
    env["STRUCTGURU_AUTOCONFIGURE"] = "0"
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                """
                import json
                import sys
                import threading
                import time

                import structguru as sg
                from structguru import _runtime

                _runtime._CALLABLE_STALL_TIMEOUT = 0.3
                delivered = []

                def raising(line):
                    raise ValueError("synthetic")

                def healthy(line):
                    delivered.append(json.loads(line)["message"])

                _runtime.configure(
                    target="memory", overflow="drop", callable_sinks=[raising, healthy]
                )
                """
            )
            + textwrap.dedent(_FULL_STDERR)
            + textwrap.dedent(
                """
                sg.logger.info("first")
                sg.logger.info("second")
                deadline = time.monotonic() + 3
                while delivered != ["first", "second"] and time.monotonic() < deadline:
                    time.sleep(0.01)
                metrics = sg.writer_metrics()
                returned = threading.Event()

                def stop():
                    _runtime.shutdown()
                    returned.set()

                threading.Thread(target=stop, daemon=True).start()
                with open(sys.argv[1], "w") as status:
                    json.dump(
                        {
                            "delivered": delivered,
                            "callable_errors": metrics["callable_errors"],
                            "shutdown_returned": returned.wait(3),
                        },
                        status,
                    )
                """
            )
            + textwrap.dedent(_DRAIN_STDERR),
            str(result),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    status = json.loads(result.read_text(encoding="utf-8"))
    assert status["delivered"] == ["first", "second"]
    assert status["callable_errors"] == 2
    assert status["shutdown_returned"] is True


@pytest.mark.skipif(os.name != "posix", reason="relies on Unix pipe semantics")
def test_drop_warning_on_a_full_stderr_does_not_block_the_logging_call(tmp_path: Path) -> None:
    """Drop mode keeps caller latency flat: its first-drop warning cannot wait on stderr."""
    result = tmp_path / "result"
    env = os.environ.copy()
    env["STRUCTGURU_AUTOCONFIGURE"] = "0"
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                """
                import json
                import sys
                import time
                from dataclasses import replace

                import structguru as sg
                from structguru import _runtime

                _runtime._CALLABLE_STALL_TIMEOUT = 0.3
                _runtime.configure(target="memory", overflow="drop")
                state = _runtime.current_runtime()
                state.writer.close()
                # A paused one-slot writer: the first record fills the queue.
                writer = _runtime._RUST._NativeStringWriter(1, paused=True)
                _runtime._runtime = replace(state, writer=writer)
                """
            )
            + textwrap.dedent(_FULL_STDERR)
            + textwrap.dedent(
                """
                sg.logger.info("accepted")
                started = time.monotonic()
                sg.logger.info("dropped by the native queue")
                elapsed = time.monotonic() - started
                metrics = sg.writer_metrics()
                with open(sys.argv[1], "w") as status:
                    json.dump({"elapsed": elapsed, "dropped": metrics["dropped"]}, status)
                """
            )
            + textwrap.dedent(_DRAIN_STDERR),
            str(result),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    status = json.loads(result.read_text(encoding="utf-8"))
    assert status["dropped"] == 1
    assert status["elapsed"] < 2, status


@pytest.mark.skipif(os.name != "posix", reason="non-blocking pipe flags are Unix-specific")
def test_non_blocking_full_stdout_waits_for_room_instead_of_dropping(tmp_path: Path) -> None:
    """A non-blocking fd 1 whose pipe is full must not lose records in block mode.

    A parent process or a pipe transport can leave O_NONBLOCK on stdout. The
    write then fails with EAGAIN instead of waiting; the sink used to count an
    error and discard the record without a warning.
    """
    result = tmp_path / "result"
    env = os.environ.copy()
    env["STRUCTGURU_AUTOCONFIGURE"] = "0"
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                """
                import json
                import os
                import sys
                import threading
                import time

                import structguru as sg

                read_end, write_end = os.pipe()
                os.dup2(write_end, 1)
                os.close(write_end)
                # Fill the pipe and leave fd 1 non-blocking.
                os.set_blocking(1, False)
                try:
                    while True:
                        os.write(1, b"x" * 4096)
                except BlockingIOError:
                    pass

                lines = []

                def drain():
                    os.set_blocking(read_end, False)
                    data = b""
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        try:
                            data += os.read(read_end, 65536)
                        except BlockingIOError:
                            time.sleep(0.005)
                        # The filler is all "x"; records start at the first brace.
                        lines[:] = data.lstrip(b"x").splitlines()
                        if len(lines) >= 3:
                            return

                sg.configure(target="stdout", overflow="block")
                for index in range(3):
                    sg.logger.info("probe {index}", index=index)
                reader = threading.Thread(target=drain)
                reader.start()
                reader.join(6)
                sg.flush()
                metrics = sg.writer_metrics()
                with open(sys.argv[1], "w") as status:
                    json.dump(
                        {
                            "records": [json.loads(line)["message"] for line in lines],
                            "written": metrics["written"],
                            "sink_errors": metrics["sink_errors"],
                        },
                        status,
                    )
                """
            ),
            str(result),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    status = json.loads(result.read_text(encoding="utf-8"))
    assert status["records"] == ["probe 0", "probe 1", "probe 2"]
    assert status["written"] == 3
    assert status["sink_errors"] == 0


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX pipe semantics")
def test_bridge_and_fork_diagnostics_skip_full_stderr() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                """
    import logging
    from structguru import _runtime
    from structguru.integrations.stdlib import StructguruHandler
    logging.raiseExceptions = True
    """
                + _FULL_STDERR
                + """
    record = logging.LogRecord("test", 40, "", 1, "%d", ("invalid",), None)
    StructguruHandler().handle(record)
    _runtime._report_fork_respawn_failure(ValueError("invalid"))
    """
                + _DRAIN_STDERR
            ),
        ],
        timeout=5,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
def test_child_filter_and_file_path_are_process_local(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""
        import os
        import structguru as sg
        sg.configure(file_path="original.jsonl", rate_limit_max=1,
                     rate_limit_period=3600, max_record_bytes=512)
        sg.logger.info("oversize", data="x" * 512)
        assert sg.writer_metrics()["records_truncated"] == 1
        sg.logger.info("repeat", source="parent")
        sg.logger.info("repeat")
        os.mkdir("child")
        os.chdir("child")
        pid = os.fork()
        if not pid:
            try:
                assert sg.writer_metrics()["rate_limited"] == 0
                assert sg.writer_metrics()["records_truncated"] == 0
                sg.logger.info("repeat", source="child")
                sg.shutdown()
            except BaseException:
                os._exit(1)
            os._exit(0)
        assert os.waitpid(pid,0)[1] == 0
        assert sg.writer_metrics()["rate_limited"] == 1
        sg.shutdown()
    """),
        ],
        cwd=tmp_path,
        timeout=10,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    records = (tmp_path / "original.jsonl").read_text().splitlines()
    assert json.loads(records[0])["message"] == "<record truncated>"
    assert [json.loads(line)["source"] for line in records[1:]] == ["parent", "child"]
    assert not (tmp_path / "child" / "original.jsonl").exists()


def test_warning_without_pollable_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    from structguru import _diagnostics

    output = io.StringIO()
    monkeypatch.setattr(sys, "stderr", output)
    monkeypatch.setattr(_diagnostics, "_warning_is_intercepted", lambda: False)
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        _diagnostics._warn("stream warning", stacklevel=1)
    assert "UserWarning: stream warning" in output.getvalue()


def test_stalled_diagnostic_releases_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    from structguru import _diagnostics

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def stalled() -> None:
        started.set()
        release.wait(5)
        finished.set()

    monkeypatch.setattr(_diagnostics, "_WARNING_WRITE_TIMEOUT", 0.01)
    try:
        _diagnostics._write_bounded(stalled)
        assert started.wait(1)
        assert not finished.is_set()
    finally:
        release.set()
    assert finished.wait(1)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_child_restarts_stream_and_queue_warning_counters() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""
                import os, warnings
                import structguru as sg
                from structguru import _runtime

                class Broken:
                    def write(self, line):
                        raise OSError("synthetic")

                sg.configure(target="null", stream_sink=Broken())
                def first_failures():
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always")
                        sg.logger.info("record")
                        _runtime._note_drop()
                        assert sg.writer_metrics()["stream_errors"] == 1
                        assert any("stream sink write failed 1" in str(w.message) for w in caught)
                        assert any("dropped 1 record" in str(w.message) for w in caught)

                first_failures()
                pid = os.fork()
                if pid == 0:
                    assert sg.writer_metrics()["stream_errors"] == 0
                    first_failures()
                    sg.shutdown()
                    os._exit(0)
                assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
                assert sg.writer_metrics()["stream_errors"] == 1
            """),
        ],
        capture_output=True,
        text=True,
        timeout=8,
    )
    assert result.returncode == 0, result.stderr
