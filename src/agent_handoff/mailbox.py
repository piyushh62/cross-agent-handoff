"""Filesystem mailbox for offline delivery.

Layout (under the project's ``.agent-handoff`` directory)::

    mailbox/<agent>/<handoff_id>/
        package.json      validated, redacted package
        BRIEFING.md       readable briefing for the receiving agent
        diff.patch        redacted diff of tracked changes (if any)
        MANIFEST.json     sha256 of every file above

Deliveries are written to a temp directory and atomically renamed into place,
so a reader never sees a half-written handoff. Re-delivering the same
handoff with identical content is a no-op (idempotent).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path


class MailboxError(RuntimeError):
    pass


class Mailbox:
    def __init__(self, root: Path):
        self.root = root

    def _dir(self, agent: str, handoff_id: str) -> Path:
        return self.root / agent / handoff_id

    @staticmethod
    def _manifest(files: dict[str, str]) -> dict[str, str]:
        return {name: hashlib.sha256(body.encode("utf-8")).hexdigest() for name, body in sorted(files.items())}

    def matches(self, agent: str, handoff_id: str, files: dict[str, str]) -> bool:
        try:
            return self.read_manifest(agent, handoff_id) == self._manifest(files)
        except (OSError, ValueError):
            return False

    def deliver(self, agent: str, handoff_id: str, files: dict[str, str]) -> Path:
        target = self._dir(agent, handoff_id)
        manifest = self._manifest(files)
        if target.exists():
            existing = self.read_manifest(agent, handoff_id)
            if existing == manifest:
                return target  # identical re-delivery
            raise MailboxError(f"a different package for {handoff_id} is already in {agent}'s mailbox")

        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=f".{handoff_id}.", dir=target.parent))
        try:
            for name, body in files.items():
                (tmp / name).write_bytes(body.encode("utf-8"))
            (tmp / "MANIFEST.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            os.replace(tmp, target)
        except OSError:
            shutil.rmtree(tmp, ignore_errors=True)
            # Another process may have delivered the same package between our
            # existence check and the rename; identical content is success.
            if self.matches(agent, handoff_id, files):
                return target
            raise
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        return target

    def read_manifest(self, agent: str, handoff_id: str) -> dict[str, str] | None:
        p = self._dir(agent, handoff_id) / "MANIFEST.json"
        if not p.exists():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def read(self, agent: str, handoff_id: str, name: str) -> str:
        d = self._dir(agent, handoff_id)
        p = d / name
        if not p.exists():
            raise MailboxError(f"{name} missing from mailbox for {handoff_id}")
        body = p.read_bytes().decode("utf-8")
        manifest = self.read_manifest(agent, handoff_id) or {}
        expected = manifest.get(name)
        if expected and hashlib.sha256(body.encode("utf-8")).hexdigest() != expected:
            raise MailboxError(f"{name} for {handoff_id} was modified after delivery (hash mismatch)")
        return body

    def path(self, agent: str, handoff_id: str) -> Path:
        return self._dir(agent, handoff_id)

    def exists(self, agent: str, handoff_id: str) -> bool:
        return (self._dir(agent, handoff_id) / "MANIFEST.json").exists()

    def withdraw(self, agent: str, handoff_id: str) -> None:
        """Remove a delivery (used when a handoff is cancelled before ack)."""
        shutil.rmtree(self._dir(agent, handoff_id), ignore_errors=True)
