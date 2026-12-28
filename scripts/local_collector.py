#!/usr/bin/env python3
"""Silent Windows background collector for Isparta bus telemetry (parallel PC + GitHub)."""

from __future__ import annotations

import argparse
import ctypes
import io
import json
import os
import subprocess
import sys
import time
import traceback
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import sync_data  # noqa: E402

TR_TZ = timezone(timedelta(hours=3))
CREATE_NO_WINDOW = 0x08000000
MAX_LOG_BYTES = 2 * 1024 * 1024
MUTEX_NAME = "Local\\OtomusmusCollectorMutex"
ERROR_ALREADY_EXISTS = 183


class LogWriter:
    """Thread-safe rotating file logger that also echoes to stdout when available."""

    def __init__(self, log_path: Path) -> None:
        self.log_path = log_path
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def _rotate_if_needed(self) -> None:
        try:
            if self.log_path.exists() and self.log_path.stat().st_size > MAX_LOG_BYTES:
                backup = self.log_path.with_suffix(self.log_path.suffix + ".1")
                if backup.exists():
                    backup.unlink()
                self.log_path.rename(backup)
        except Exception:  # noqa: BLE001
            pass

    def log(self, message: str) -> None:
        ts = datetime.now(TR_TZ).strftime("%Y-%m-%d %H:%M:%S TR")
        line = f"[{ts}] {message}"
        try:
            self._rotate_if_needed()
            with self.log_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
        except Exception:  # noqa: BLE001
            pass
        if sys.stdout is not None:
            try:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
            except Exception:  # noqa: BLE001
                pass

    def log_multiline(self, text: str) -> None:
        for line in (text or "").splitlines():
            stripped = line.rstrip()
            if stripped:
                self.log(stripped)


def acquire_single_instance_mutex() -> Any:
    if sys.platform != "win32":
        return None
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        return None
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return False
    return handle


def release_mutex(handle: Any) -> None:
    if sys.platform == "win32" and handle and handle is not False:
        try:
            ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            pass


def load_dotenv_file(env_path: Path, logger: LogWriter) -> None:
    if not env_path.exists():
        return
    loaded: list[str] = []
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and val and key not in os.environ:
                os.environ[key] = val
                loaded.append(key)
        if loaded:
            logger.log(f"[env] loaded keys from {env_path.name}: {', '.join(loaded)}")
    except Exception as exc:  # noqa: BLE001
        logger.log(f"[env] WARN failed reading {env_path}: {exc}")


def run_cmd(args: list[str], cwd: Path, timeout: int = 60) -> tuple[int, str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "env": env,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    proc = subprocess.run(args, **kwargs)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def _abort_stuck_rebase(repo_dir: Path, logger: LogWriter) -> None:
    git_dir = repo_dir / ".git"
    if (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists():
        run_cmd(["git", "rebase", "--abort"], repo_dir)
        logger.log(f"[git:{repo_dir.name}] aborted leftover rebase")
    rc_head, _, _ = run_cmd(["git", "symbolic-ref", "-q", "HEAD"], repo_dir)
    if rc_head != 0:
        rc_co, out_co, err_co = run_cmd(["git", "checkout", "main"], repo_dir)
        if rc_co == 0:
            logger.log(f"[git:{repo_dir.name}] checked out main from detached HEAD")
        else:
            logger.log(
                f"[git:{repo_dir.name}] WARN checkout main failed: {err_co or out_co}"
            )


def commit_and_push(
    repo_dir: Path, rel_path: str, commit_prefix: str, logger: LogWriter
) -> bool:
    if not (repo_dir / ".git").exists():
        logger.log(f"[git:{repo_dir.name}] WARN: not a git repo, skipping push")
        return False

    try:
        _abort_stuck_rebase(repo_dir, logger)

        rc, out, err = run_cmd(["git", "status", "--porcelain", rel_path], repo_dir)
        if rc != 0:
            logger.log(f"[git:{repo_dir.name}] WARN status failed: {err or out}")
            return False
        if not out:
            return True

        rc, out_add, err_add = run_cmd(["git", "add", rel_path], repo_dir)
        if rc != 0:
            logger.log(f"[git:{repo_dir.name}] WARN add failed: {err_add or out_add}")
            return False

        rc, _, _ = run_cmd(["git", "diff", "--cached", "--quiet"], repo_dir)
        if rc == 0:
            return True

        tr_ts = datetime.now(TR_TZ).strftime("%Y-%m-%d %H:%M TR")
        msg = f"{commit_prefix} ({tr_ts})"
        rc, out_c, err_c = run_cmd(["git", "commit", "-m", msg], repo_dir)
        if rc != 0:
            logger.log(f"[git:{repo_dir.name}] WARN commit failed: {err_c or out_c}")
            return False

        for attempt in range(1, 4):
            rc_pull, out_pull, err_pull = run_cmd(
                ["git", "pull", "--rebase", "-X", "theirs", "--autostash", "origin", "main"],
                repo_dir,
                timeout=60,
            )
            if rc_pull != 0:
                logger.log(
                    f"[git:{repo_dir.name}] WARN pull attempt {attempt}: {err_pull or out_pull}"
                )
                _abort_stuck_rebase(repo_dir, logger)
                time.sleep(3)
                continue

            rc_push, out_push, err_push = run_cmd(
                ["git", "push", "origin", "main"],
                repo_dir,
                timeout=60,
            )
            if rc_push == 0:
                logger.log(f"[git:{repo_dir.name}] pushed: {msg}")
                return True

            logger.log(
                f"[git:{repo_dir.name}] WARN push attempt {attempt}: {err_push or out_push}"
            )
            time.sleep(3)

        logger.log(
            f"[git:{repo_dir.name}] WARN push deferred (commit preserved locally)"
        )
        return False
    except Exception as exc:  # noqa: BLE001
        logger.log(f"[git:{repo_dir.name}] WARN exception: {exc}")
        return False


def load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(state_path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, state_path)
    except Exception:  # noqa: BLE001
        pass


def is_in_active_hours(now_tr: datetime) -> bool:
    cur_min = now_tr.hour * 60 + now_tr.minute
    return (5 * 60 + 50) <= cur_min <= (23 * 60 + 5)


def run_cycle(
    public_repo: Path,
    private_repo: Path,
    samples: int,
    interval: int,
    once: bool,
    force_static: bool,
    state_path: Path,
    logger: LogWriter,
) -> int:
    out_dir = public_repo / "docs" / "data"
    history_dir = private_repo / "history"
    now_tr = datetime.now(TR_TZ)
    today_tr = now_tr.strftime("%Y-%m-%d")

    state = load_state(state_path)
    buf = io.StringIO()
    static_data: dict[str, Any] | None = None
    ran_anything = False

    if force_static or state.get("last_static_date") != today_tr:
        logger.log(f"[cycle] running daily static sync for {today_tr}")
        try:
            with redirect_stdout(buf), redirect_stderr(buf):
                static_data = sync_data.sync_static(
                    4, "ALL", out_dir, history_dir, write_history=True
                )
            state["last_static_date"] = today_tr
            save_state(state_path, state)
            ran_anything = True
        except Exception as exc:  # noqa: BLE001
            logger.log(f"[cycle] ERROR static sync: {exc}")
        finally:
            logger.log_multiline(buf.getvalue())
            buf.truncate(0)
            buf.seek(0)

    if once or is_in_active_hours(now_tr):
        logger.log(f"[cycle] running live sync (samples={samples}, interval={interval}s, tag=pc)")
        try:
            with redirect_stdout(buf), redirect_stderr(buf):
                sync_data.sync_live(
                    customer_id=4,
                    route_spec="ALL",
                    out_dir=out_dir,
                    history_dir=history_dir,
                    static_data=static_data,
                    samples=samples,
                    interval=interval,
                    write_history=True,
                    source_tag="pc",
                )
            ran_anything = True
        except Exception as exc:  # noqa: BLE001
            logger.log(f"[cycle] ERROR live sync: {exc}")
        finally:
            logger.log_multiline(buf.getvalue())
            buf.truncate(0)
            buf.seek(0)
    else:
        if not ran_anything:
            return 0

    if ran_anything:
        commit_and_push(private_repo, "history", "chore(history): pc sync", logger)
        commit_and_push(public_repo, "docs/data", "chore(data): pc sync", logger)

    return 0


def parse_args() -> argparse.Namespace:
    default_public = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Silent background collector for Isparta buses.")
    parser.add_argument(
        "--public-repo",
        type=str,
        default=str(default_public),
        help="Path to public otomusmus repository.",
    )
    parser.add_argument(
        "--private-repo",
        type=str,
        default=str(default_public.parent / "otomusmus-data"),
        help="Path to private otomusmus-data repository.",
    )
    parser.add_argument(
        "--samples",
        type=int,
        default=10,
        help="Samples per live cycle (default: 10).",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=60,
        help="Seconds between samples (default: 60).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single cycle and exit.",
    )
    parser.add_argument(
        "--force-static",
        action="store_true",
        help="Force static sync even if already done today.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    app_dir = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "OtomusmusCollector"
    logger = LogWriter(app_dir / "collector.log")
    state_path = app_dir / "state.json"

    mutex = acquire_single_instance_mutex()
    if mutex is False:
        logger.log("[daemon] another OtomusmusCollector instance is already running; exiting")
        return 0

    public_repo = Path(args.public_repo).resolve()
    private_repo = Path(args.private_repo).resolve()
    load_dotenv_file(private_repo / ".env", logger)

    logger.log(
        f"[daemon] started (public={public_repo}, private={private_repo}, "
        f"samples={args.samples}, interval={args.interval}s, once={args.once})"
    )

    try:
        if args.once:
            return run_cycle(
                public_repo=public_repo,
                private_repo=private_repo,
                samples=max(1, args.samples),
                interval=max(1, args.interval),
                once=True,
                force_static=args.force_static,
                state_path=state_path,
                logger=logger,
            )

        while True:
            try:
                now_tr = datetime.now(TR_TZ)
                if not is_in_active_hours(now_tr):
                    state = load_state(state_path)
                    today_tr = now_tr.strftime("%Y-%m-%d")
                    if state.get("last_static_date") != today_tr:
                        run_cycle(
                            public_repo=public_repo,
                            private_repo=private_repo,
                            samples=max(1, args.samples),
                            interval=max(1, args.interval),
                            once=False,
                            force_static=False,
                            state_path=state_path,
                            logger=logger,
                        )
                    time.sleep(60)
                    continue

                run_cycle(
                    public_repo=public_repo,
                    private_repo=private_repo,
                    samples=max(1, args.samples),
                    interval=max(1, args.interval),
                    once=False,
                    force_static=False,
                    state_path=state_path,
                    logger=logger,
                )
            except Exception as exc:  # noqa: BLE001
                logger.log(f"[daemon] ERROR cycle exception: {exc}")
                logger.log_multiline(traceback.format_exc())
                time.sleep(30)
    finally:
        release_mutex(mutex)


if __name__ == "__main__":
    raise SystemExit(main())
