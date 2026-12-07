"""Authentication latch shared by the MAPI, S3 and SSH clients.

After the first authentication failure a client stops contacting the system: every later call
raises AuthLatched until the credential changes, the service restarts with a different credential,
or an operator-confirmed reset. Keycloak locks users after repeated failures, and a revoked S3 key
or SSH key won't start working by retrying. With a state directory the latch survives restarts; it
is keyed by a salted fingerprint of the credential, never the secret itself.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
from typing import Iterable, Optional


class AuthLatched(Exception):
    """Raised instead of contacting the system once an authentication failure has been seen."""


class Latch:
    def __init__(self, name: str, material: Iterable[Optional[str]], state_dir: Optional[str]):
        self.name = name
        self._material = "\0".join(m or "" for m in material).encode("utf-8")
        self._path = os.path.join(state_dir, f"latch-{name}.json") if state_dir else None
        self.latched = False
        self.reason: Optional[str] = None
        self._load()

    def _fingerprint(self, salt: bytes) -> str:
        return hashlib.pbkdf2_hmac("sha256", self._material, salt, 100_000).hex()

    def _load(self) -> None:
        if not self._path or not os.path.exists(self._path):
            return
        try:
            with open(self._path, encoding="utf-8") as fh:
                saved = json.load(fh)
            if self._fingerprint(bytes.fromhex(saved["salt"])) == saved["fingerprint"]:
                self.latched, self.reason = True, saved.get("reason", "earlier authentication failure")
        except (OSError, ValueError, KeyError):
            self.latched, self.reason = True, "unreadable latch state file"   # fail safe

    def trip(self, reason: str) -> AuthLatched:
        self.latched, self.reason = True, reason
        if self._path:
            salt = secrets.token_bytes(16)
            tmp = self._path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"salt": salt.hex(), "fingerprint": self._fingerprint(salt), "reason": reason}, fh)
            os.replace(tmp, self._path)
        return AuthLatched(f"{self.name}: {reason}; no further requests will be sent until the "
                           "credential is fixed (restart, or reset_auth_latch)")

    def check(self) -> None:
        if self.latched:
            raise AuthLatched(f"{self.name}: requests stopped after an authentication failure "
                              f"({self.reason}); fix the credential, then restart the service or "
                              "call reset_auth_latch")

    def reset(self) -> None:
        self.latched, self.reason = False, None
        if self._path and os.path.exists(self._path):
            os.remove(self._path)
