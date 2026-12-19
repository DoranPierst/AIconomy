"""Global silent exception and native fault catcher for windowless (`console=False`) desktop builds."""
from __future__ import annotations

import contextlib
import datetime as dt
import faulthandler
import pathlib
import sys
import threading
import time
import traceback
from types import TracebackType
from typing import IO, Any, Callable

from .security import redact_secrets
from .storage import LOG_DB_FILENAME, LogDatabase

CRASH_LOG_FILENAME = "aiconomy-crash.log"
MAX_CRASH_LOG_BYTES = 512 * 1024
DEDUPE_WINDOW_SECONDS = 5.0

_guard_lock = threading.Lock()
_installed = False
_prev_sys_hook: Callable[[type[BaseException], BaseException, TracebackType | None], Any] | None = None
_prev_thread_hook: Callable[[threading.ExceptHookArgs], Any] | None = None
_fault_stream: IO[str] | None = None
_active_data_dir: pathlib.Path | None = None
_active_win_provider: Callable[[], Any] | None = None
_recent_signatures: dict[str, float] = {}


def _rotate_crash_log_if_needed(log_path: pathlib.Path) -> None:
    with contextlib.suppress(OSError):
        if log_path.is_file() and log_path.stat().st_size >= MAX_CRASH_LOG_BYTES:
            backup = log_path.with_name(f"{log_path.name}.1")
            log_path.replace(backup)


def record_unhandled_exception(
    exc_type: type[BaseException],
    exc_value: BaseException,
    exc_tb: TracebackType | None,
    *,
    data_dir: pathlib.Path | None = None,
    win: Any = None,
    thread_name: str = "",
    dedupe_window_s: float = DEDUPE_WINDOW_SECONDS,
) -> bool:
    """Redact, deduplicate, and persist an unhandled Python/Qt or worker-thread exception.

    Returns True if recorded, False if ignored (`SystemExit`/`KeyboardInterrupt`) or deduplicated.
    """
    if issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
        return False

    eff_dir = data_dir or _active_data_dir
    if eff_dir is None:
        return False
    eff_win = win if win is not None else (_active_win_provider() if callable(_active_win_provider) else None)

    extra_secrets: tuple[str, ...] | list[str] = ()
    if eff_win is not None and hasattr(eff_win, "vault"):
        with contextlib.suppress(Exception):
            extra_secrets = eff_win.vault.all_unlocked_values()

    tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb)).strip()
    first_msg = str(exc_value or exc_type.__name__).strip().splitlines()[0] if str(exc_value) else exc_type.__name__
    t_prefix = f"[{thread_name}] " if thread_name and thread_name != "MainThread" else ""
    lang = str(getattr(eff_win, "lang", "en") or "en")
    hdr = "Beklenmeyen çalışma hatası" if lang == "tr" else "Unexpected runtime error"
    raw_summary = f"{hdr}: {t_prefix}{exc_type.__name__}: {first_msg}"[:240]

    safe_summary = redact_secrets(raw_summary, extra_secrets=extra_secrets)
    safe_tb = redact_secrets(tb_text or raw_summary, extra_secrets=extra_secrets)
    sig = f"{thread_name}|{exc_type.__name__}|{safe_summary}"

    now_mono = time.monotonic()
    with _guard_lock:
        last_ts = _recent_signatures.get(sig)
        if last_ts is not None and (now_mono - last_ts) < max(0.0, dedupe_window_s):
            return False
        _recent_signatures[sig] = now_mono
        if len(_recent_signatures) > 128:
            cutoff = now_mono - max(30.0, dedupe_window_s * 2)
            for k in [k for k, v in _recent_signatures.items() if v < cutoff]:
                _recent_signatures.pop(k, None)

        eff_dir.mkdir(parents=True, exist_ok=True)
        crash_path = eff_dir / CRASH_LOG_FILENAME
        _rotate_crash_log_if_needed(crash_path)
        stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with contextlib.suppress(OSError):
            with open(crash_path, "a", encoding="utf-8") as fh:
                fh.write(f"\n=== [{stamp}] {safe_summary} ===\n{safe_tb}\n")
                fh.flush()

    logged_via_win = False
    if eff_win is not None and hasattr(eff_win, "logs"):
        with contextlib.suppress(Exception):
            eff_win.logs.add("ERR", "Runtime Guard", safe_summary, safe_tb)
            logged_via_win = True
            if hasattr(eff_win, "_refresh_logs_tab"):
                from PySide6.QtCore import QTimer

                QTimer.singleShot(0, eff_win, eff_win._refresh_logs_tab)

    if not logged_via_win:
        with contextlib.suppress(Exception):
            db = LogDatabase(eff_dir / LOG_DB_FILENAME)
            db.add("ERR", "Runtime Guard", safe_summary, safe_tb)

    return True


def install_crash_guard(
    data_dir: pathlib.Path,
    win_provider: Callable[[], Any] | None = None,
    *,
    enable_faulthandler: bool = True,
) -> pathlib.Path:
    """Install global `sys.excepthook`, `threading.excepthook`, and optional `faulthandler` crash file."""
    global _installed, _prev_sys_hook, _prev_thread_hook, _fault_stream, _active_data_dir, _active_win_provider

    data_dir.mkdir(parents=True, exist_ok=True)
    crash_path = data_dir / CRASH_LOG_FILENAME

    with _guard_lock:
        _active_data_dir = data_dir
        _active_win_provider = win_provider
        _recent_signatures.clear()

        if enable_faulthandler and _fault_stream is None:
            _rotate_crash_log_if_needed(crash_path)
            with contextlib.suppress(Exception):
                stream = open(crash_path, "a", encoding="utf-8")
                faulthandler.enable(file=stream, all_threads=True)
                _fault_stream = stream

        if not _installed:
            _prev_sys_hook = sys.excepthook
            _prev_thread_hook = threading.excepthook

            def _sys_hook(
                exc_type: type[BaseException],
                exc_value: BaseException,
                exc_tb: TracebackType | None,
            ) -> None:
                record_unhandled_exception(exc_type, exc_value, exc_tb, thread_name="MainThread")
                if _prev_sys_hook is not None and sys.stderr is not None:
                    with contextlib.suppress(Exception):
                        _prev_sys_hook(exc_type, exc_value, exc_tb)

            def _thread_hook(args: threading.ExceptHookArgs) -> None:
                t_name = getattr(args.thread, "name", "") or "WorkerThread"
                if args.exc_value is not None:
                    record_unhandled_exception(
                        args.exc_type,
                        args.exc_value,
                        args.exc_traceback,
                        thread_name=t_name,
                    )

            sys.excepthook = _sys_hook
            threading.excepthook = _thread_hook
            _installed = True

    return crash_path


def uninstall_crash_guard() -> None:
    """Restore original exception hooks and close the `faulthandler` file handle cleanly."""
    global _installed, _prev_sys_hook, _prev_thread_hook, _fault_stream, _active_data_dir, _active_win_provider

    with _guard_lock:
        if _installed:
            if _prev_sys_hook is not None:
                sys.excepthook = _prev_sys_hook
            if _prev_thread_hook is not None:
                threading.excepthook = _prev_thread_hook
            _prev_sys_hook = None
            _prev_thread_hook = None
            _installed = False

        if _fault_stream is not None:
            with contextlib.suppress(Exception):
                faulthandler.disable()
            with contextlib.suppress(Exception):
                _fault_stream.close()
            _fault_stream = None

        _active_data_dir = None
        _active_win_provider = None
        _recent_signatures.clear()
