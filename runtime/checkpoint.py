"""Locked, atomic local state files for workflows with durable side effects."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import tempfile

from runtime.session import SessionViolation


class CheckpointError(SessionViolation):
    pass


class DurableState:
    """Hold an exclusive process lock until close; never replace unreadable state."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = None
        self._loaded = False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._lock = self.path.with_name(self.path.name + '.lock').open('a+b')
            fcntl.flock(self._lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.close()
            raise CheckpointError('Durable workflow state is locked or unavailable') from exc

    def load(self) -> dict | None:
        self._require_lock()
        try:
            if not self.path.exists():
                value = None
            else:
                value = json.loads(self.path.read_text(encoding='utf-8'))
                if not isinstance(value, dict):
                    raise ValueError('Expected state object')
        except (OSError, ValueError) as exc:
            raise CheckpointError('Durable workflow state cannot be read; retained for diagnosis') from exc
        self._loaded = True
        return value

    def save(self, payload: dict) -> None:
        self._require_lock()
        if not self._loaded:
            raise CheckpointError('Read durable state before replacing it')
        temporary = None
        try:
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2)
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.path.parent,
                                             prefix=self.path.name + '.', delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(encoded + '\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            temporary = None
            descriptor = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except (OSError, TypeError, ValueError) as exc:
            raise CheckpointError('Durable workflow checkpoint failed; no further input is safe') from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _require_lock(self):
        if self._lock is None:
            raise CheckpointError('Durable workflow state is closed')

    def close(self):
        if self._lock is not None:
            self._lock.close()
            self._lock = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
