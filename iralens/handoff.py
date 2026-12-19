# -*- coding: utf-8 -*-
"""Private, durable records for human verification handoffs.

The public record never contains an answer or cookies. A separate, owner-only
response file carries them briefly between processes; it is removed when the
original browser consumes it. The original operation must stay alive to resume.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import math
import json
import os
import re
import stat
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from .config import ConfigSecurityError, home_dir
from .errors import HumanVerificationRequiredError, InvalidInputError, VerificationRequiredError
from .security import scrub_url_credentials

DEFAULT_HANDOFF_MODE = "ask"
HANDOFF_MODES = ("off", "ask", "on")
DEFAULT_HANDOFF_TIMEOUT = 900.0
INSTRUCTION = "Solve this challenge, or click done after solving it in your own browser."
PENDING = "pending"
RESOLVED = "resolved"
SUCCEEDED = "succeeded"
FAILED = "failed"
ABORTED = "aborted"
TIMED_OUT = "timed_out"
_HANDOFF_ID = re.compile(r"^[a-f0-9]{32}$")
_LOCKS: Dict[str, threading.RLock] = {}
_LOCK_GUARD = threading.Lock()

try:  # POSIX inter-process locking; Windows has msvcrt instead.
    import fcntl
except ImportError:  # pragma: no cover - platform dependent
    fcntl = None  # type: ignore[assignment]
    try:
        import msvcrt
    except ImportError:  # pragma: no cover - platform dependent
        msvcrt = None  # type: ignore[assignment]


def normalize_handoff_mode(value: Any) -> str:
    """Canonicalize the public switch; ``on`` is an alias for ``ask``."""
    if value is None:
        return DEFAULT_HANDOFF_MODE
    if isinstance(value, str):
        mode = value.strip().lower()
        if mode == "on":
            return "ask"
        if mode in ("off", "ask"):
            return mode
    raise ValueError("handoff must be off, ask, or on")


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _deadline(timestamp: str) -> float:
    try:
        return datetime.datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _expires(seconds: float) -> str:
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=max(0.0, seconds))).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def safe_report(data: Dict[str, Any]) -> Dict[str, Any]:
    """Keep public diagnostics, never tokens, cookie state or provider internals."""
    out: Dict[str, Any] = {}
    for key, value in data.items():
        key = str(key)
        if key.lower() in ("answer", "token", "cookies", "storage_state", "sitekey", "callback", "api_key", "password", "secret", "authorization"):
            continue
        if isinstance(value, str):
            out[key] = scrub_url_credentials(value)
        elif isinstance(value, dict):
            out[key] = safe_report(value)
        elif isinstance(value, (list, tuple)):
            out[key] = [safe_report(item) if isinstance(item, dict) else scrub_url_credentials(item) if isinstance(item, str) else item
                        for item in value if isinstance(item, (dict, str, int, float, bool)) or item is None]
        elif isinstance(value, (int, float, bool)) or value is None:
            out[key] = value
    return out


def safe_challenge(data: Dict[str, Any]) -> Dict[str, Any]:
    """The public challenge shape: no sitekey, callback, token, or credentials."""
    out: Dict[str, Any] = {}
    for key in ("kind", "provider", "marker", "page_url", "http_status"):
        value = data.get(key)
        if key == "http_status":
            out[key] = value if isinstance(value, int) and not isinstance(value, bool) else None
        else:
            out[key] = scrub_url_credentials(value) if isinstance(value, str) else ""
    return out


def _private_dir(path: Path) -> None:
    if path.is_symlink():
        raise ConfigSecurityError(f"challenge directory must not be a symlink: {path}")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        os.chmod(path, stat.S_IRWXU)


def _check(path: Path) -> None:
    if path.is_symlink():
        raise ConfigSecurityError(f"challenge path must not be a symlink: {path}")
    if path.parent.is_symlink():
        raise ConfigSecurityError(f"challenge directory must not be a symlink: {path.parent}")


def _atomic(path: Path, data: bytes) -> None:
    _check(path)
    fd, name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(name)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        if os.name != "nt":
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    finally:
        if tmp.exists():
            tmp.unlink()


def _json(path: Path) -> Dict[str, Any]:
    _check(path)
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ConfigSecurityError("invalid challenge record")
    return value


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    _atomic(path, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))


def _thread_lock(path: Path) -> threading.RLock:
    with _LOCK_GUARD:
        return _LOCKS.setdefault(str(path), threading.RLock())


class ChallengeStore:
    """Atomic handoff records and cross-process response signalling."""

    def __init__(self, directory: Optional[Path] = None) -> None:
        self.directory = Path(directory) if directory is not None else home_dir() / "challenges"

    def _directory(self, handoff_id: str) -> Path:
        if not isinstance(handoff_id, str) or not _HANDOFF_ID.fullmatch(handoff_id):
            raise InvalidInputError("invalid handoff_id", hint="use the id returned by the challenge")
        _private_dir(self.directory)
        path = self.directory / handoff_id
        if path.is_symlink():
            raise ConfigSecurityError(f"challenge directory must not be a symlink: {path}")
        return path

    @contextmanager
    def _locked(self, handoff_id: str, *, create: bool = False) -> Iterator[Path]:
        path = self._directory(handoff_id)
        if create:
            _private_dir(path)
        elif not path.is_dir():
            raise InvalidInputError("unknown handoff_id", hint="use `iralens challenges list` to find it")
        lock_path = path / ".lock"
        _check(lock_path)
        with _thread_lock(lock_path):
            fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                if os.name != "nt":
                    os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                elif msvcrt is not None:  # pragma: no cover - Windows
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"\0")
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                yield path
            finally:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:  # pragma: no cover - Windows
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                os.close(fd)

    @staticmethod
    def _record(path: Path) -> Dict[str, Any]:
        data = _json(path / "challenge.json")
        if not data:
            raise InvalidInputError("unknown or incomplete handoff_id", hint="the challenge record is missing")
        return data

    @staticmethod
    def _remove_response(path: Path) -> None:
        response = path / ".response"
        _check(response)
        if response.exists():
            response.unlink()

    def create(self, challenge: Dict[str, Any], screenshot: bytes, *, timeout: float = DEFAULT_HANDOFF_TIMEOUT,
               screenshot_warnings: Optional[List[str]] = None) -> Dict[str, Any]:
        if challenge.get("kind") not in ("captcha", "bot_challenge"):
            raise InvalidInputError("human handoff only applies to captcha and bot_challenge")
        if not screenshot.startswith(b"\x89PNG\r\n\x1a\n"):
            raise InvalidInputError("a PNG screenshot is required for human handoff")
        try:
            timeout = float(timeout)
        except (TypeError, ValueError) as exc:
            raise InvalidInputError("handoff timeout must be a finite non-negative number") from exc
        if not math.isfinite(timeout) or timeout < 0:
            raise InvalidInputError("handoff timeout must be a finite non-negative number")
        handoff_id = uuid.uuid4().hex
        with self._locked(handoff_id, create=True) as path:
            now = utc_now()
            data = {
                "handoff_id": handoff_id,
                "status": PENDING,
                "challenge": safe_challenge(challenge),
                "screenshot_path": str((path / "screenshot.png").absolute()),
                "screenshot_warnings": [scrub_url_credentials(str(w)) for w in (screenshot_warnings or [])],
                "instruction": INSTRUCTION,
                "resume_hint": f"Call challenge_resolve(handoff_id='{handoff_id}', answer=... or done=true), "
                               "or challenge_abort; after resolution the original operation continues.",
                "created_at": now,
                "expires_at": _expires(timeout),
                "updated_at": now,
                "outcome": "detected",
                "solver": "human-operator",
            }
            _atomic(path / "screenshot.png", screenshot)
            _write_json(path / "challenge.json", data)
        return data

    def get(self, handoff_id: str) -> Dict[str, Any]:
        with self._locked(handoff_id) as path:
            data = self._record(path)
            if data.get("status") == PENDING and time.time() >= _deadline(data.get("expires_at", "")):
                data.update(status=TIMED_OUT, outcome="failed", updated_at=utc_now(),
                            note="human verification timed out")
                self._remove_response(path)
                _write_json(path / "challenge.json", data)
            return data

    def screenshot(self, handoff_id: str) -> bytes:
        with self._locked(handoff_id) as path:
            self._record(path)
            screenshot = path / "screenshot.png"
            _check(screenshot)
            if not screenshot.is_file():
                raise InvalidInputError("handoff screenshot is unavailable")
            with screenshot.open("rb") as handle:
                data = handle.read(5 * 1024 * 1024 + 1)
            if len(data) > 5 * 1024 * 1024 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
                raise InvalidInputError("handoff screenshot is unavailable")
            return data

    def list(self) -> List[Dict[str, Any]]:
        _private_dir(self.directory)
        result = []
        for path in sorted(self.directory.iterdir()):
            if path.is_dir() and not path.is_symlink() and _HANDOFF_ID.fullmatch(path.name):
                try:
                    result.append(self.get(path.name))
                except (InvalidInputError, ConfigSecurityError, OSError, ValueError):
                    continue
        return sorted(result, key=lambda row: str(row.get("created_at", "")), reverse=True)

    def resolve(self, handoff_id: str, *, answer: Optional[str] = None, done: Optional[bool] = None,
                cookies: Optional[List[Dict[str, Any]]] = None,
                storage_state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if answer is not None and (not isinstance(answer, str) or not answer.strip()):
            raise InvalidInputError("answer must be a non-empty string")
        if done is not None and not isinstance(done, bool):
            raise InvalidInputError("done must be true or false")
        if answer is not None and done is not None:
            raise InvalidInputError("provide answer or done, not both")
        if answer is None and not done and cookies is None and storage_state is None:
            raise InvalidInputError("provide an answer or done=true")
        if cookies is not None and (not isinstance(cookies, list) or any(not isinstance(c, dict) for c in cookies)):
            raise InvalidInputError("cookies must be a list of cookie objects")
        if storage_state is not None and not isinstance(storage_state, dict):
            raise InvalidInputError("storage_state must be an object")
        with self._locked(handoff_id) as path:
            data = self._record(path)
            if data.get("status") == PENDING and time.time() >= _deadline(data.get("expires_at", "")):
                data.update(status=TIMED_OUT, outcome="failed", updated_at=utc_now(), note="human verification timed out")
                self._remove_response(path)
                _write_json(path / "challenge.json", data)
            if data.get("status") != PENDING:
                if data.get("status") in (RESOLVED, SUCCEEDED) and data.get("resolution") == ("answer" if answer is not None else "done"):
                    if answer is not None:
                        fingerprint = _json(path / ".fingerprint")
                        if fingerprint.get("digest") != hmac.new(handoff_id.encode(), answer.encode(), hashlib.sha256).hexdigest():
                            raise InvalidInputError("challenge has already been resolved with a different answer")
                    return data  # idempotent acknowledgement; never echo the answer
                raise InvalidInputError(f"challenge is already {data.get('status')}")
            response: Dict[str, Any] = {}
            if answer is not None:
                response["answer"] = answer
                _write_json(path / ".fingerprint", {"digest": hmac.new(handoff_id.encode(), answer.encode(), hashlib.sha256).hexdigest()})
            if cookies is not None:
                response["cookies"] = cookies
            if storage_state is not None:
                response["storage_state"] = storage_state
            if response:
                _write_json(path / ".response", response)
            data.update(status=RESOLVED, resolution="answer" if answer is not None else "done",
                        resolved_at=utc_now(), updated_at=utc_now())
            _write_json(path / "challenge.json", data)
            return data

    def abort(self, handoff_id: str) -> Dict[str, Any]:
        with self._locked(handoff_id) as path:
            data = self._record(path)
            if data.get("status") in (ABORTED, TIMED_OUT, FAILED, SUCCEEDED):
                return data
            if data.get("status") == RESOLVED:
                raise InvalidInputError("challenge has already been resolved")
            data.update(status=ABORTED, outcome="failed", updated_at=utc_now(), note="operator aborted human verification")
            self._remove_response(path)
            _write_json(path / "challenge.json", data)
            return data

    def consume(self, handoff_id: str) -> Dict[str, Any]:
        """Read and erase the private response exactly once; never expose it publicly."""
        with self._locked(handoff_id) as path:
            data = self._record(path)
            if data.get("status") not in (RESOLVED, SUCCEEDED):
                return {}
            response = _json(path / ".response")
            self._remove_response(path)
            return response

    def finish(self, handoff_id: str, *, success: bool, note: str = "",
               report: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._locked(handoff_id) as path:
            data = self._record(path)
            if data.get("status") in (ABORTED, TIMED_OUT):
                return data
            if data.get("status") not in (RESOLVED, SUCCEEDED, FAILED):
                raise InvalidInputError("challenge must be resolved before its outcome is recorded")
            data.update(status=SUCCEEDED if success else FAILED,
                        outcome="solved" if success else "failed", updated_at=utc_now())
            if note:
                data["note"] = scrub_url_credentials(note)
            if success:
                reported_stamp = report.get("read_after_operator_verification_at") if report else None
                if isinstance(reported_stamp, str) and reported_stamp:
                    try:
                        datetime.datetime.fromisoformat(reported_stamp.replace("Z", "+00:00"))
                    except ValueError:
                        reported_stamp = None
                else:
                    reported_stamp = None
                data["read_after_operator_verification_at"] = data.get("read_after_operator_verification_at") or reported_stamp or utc_now()
            else:
                data.pop("read_after_operator_verification_at", None)
            if report:
                data["report"] = safe_report(report)
            self._remove_response(path)
            _write_json(path / "challenge.json", data)
            return data

    def wait(self, handoff_id: str, *, timeout: Optional[float] = None, poll_interval: float = 0.1) -> Dict[str, Any]:
        """Wait for a resolution or stop; the original record's deadline always wins."""
        if timeout is not None:
            try:
                timeout = float(timeout)
            except (TypeError, ValueError) as exc:
                raise InvalidInputError("handoff wait timeout must be a finite non-negative number") from exc
            if not math.isfinite(timeout) or timeout < 0:
                raise InvalidInputError("handoff wait timeout must be a finite non-negative number")
        deadline = time.monotonic() + timeout if timeout is not None else None
        while True:
            data = self.get(handoff_id)
            if data.get("status") != PENDING:
                return data
            if deadline is not None and time.monotonic() >= deadline:
                # The facade's shorter wait must not alter a longer record's deadline.
                return data
            delay = max(0.01, min(poll_interval, 0.5))
            if deadline is not None:
                delay = min(delay, max(0.01, deadline - time.monotonic()))
            time.sleep(delay)

    @staticmethod
    def error(record: Dict[str, Any]) -> HumanVerificationRequiredError:
        return HumanVerificationRequiredError(
            handoff_id=str(record["handoff_id"]), screenshot_path=str(record["screenshot_path"]),
            challenge=dict(record["challenge"]), resume_hint=str(record.get("resume_hint") or ""),
            instruction=str(record.get("instruction") or INSTRUCTION),
            expires_at=str(record.get("expires_at") or ""),
            screenshot_warnings=list(record.get("screenshot_warnings") or []),
        )

    @staticmethod
    def fallback(record: Dict[str, Any], *, reason: str = "") -> VerificationRequiredError:
        challenge = safe_challenge(record.get("challenge") or {})
        report = {**challenge, "solver": "human-operator", "outcome": "failed",
                  "handoff_id": record.get("handoff_id", ""), "note": reason or record.get("note", ""),
                  "screenshot_path": record.get("screenshot_path", "")}
        return VerificationRequiredError(
            "the site still requires interactive verification",
            hint="try a different source; the human handoff did not clear this challenge",
            detail=scrub_url_credentials(reason or str(record.get("note") or "human verification did not complete")),
            verdict=report, url=str(challenge.get("page_url") or ""),
        )


HandoffStore = ChallengeStore
