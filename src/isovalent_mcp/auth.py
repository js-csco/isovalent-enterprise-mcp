"""Bearer-token authentication with read/write scopes.

Tokens are random strings handed to clients (Cursor, the CLI). The server only stores
their SHA-256 hashes, in a Kubernetes Secret mounted as a file:

    tokens:
      - name: cursor-laptop          # shows up as client_id, e.g. in logs
        sha256: 3f9c...              # sha256 of the token, hex
        scopes: [read]               # read | write (write implies read)
        expires: 2027-06-30          # optional

The file is re-read when it changes, so adding or revoking a token needs no restart
(a mounted Secret updates within about a minute).

Scopes follow the OAuth model the MCP authorization spec builds on: every request needs
`isovalent:read`; tools that change the cluster additionally require `isovalent:write`.
Swapping this verifier for a JWT/OAuth one later keeps the same scope checks.

Generate a token with:  isovalent-mcp-token <name> read|write
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import logging
import os
import secrets
import sys
from dataclasses import dataclass

import yaml
from fastmcp.server.auth import AccessToken, TokenVerifier, require_scopes

log = logging.getLogger("isovalent_mcp.auth")

SCOPE_READ = "isovalent:read"
SCOPE_WRITE = "isovalent:write"
TOKEN_PREFIX = "imcp_"

# Use on tools that change the cluster: @mcp.tool(auth=REQUIRE_WRITE)
REQUIRE_WRITE = require_scopes(SCOPE_WRITE)

_SHORT = {"read": [SCOPE_READ], "write": [SCOPE_READ, SCOPE_WRITE]}


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def normalize_scopes(scopes: list[str]) -> list[str]:
    out: list[str] = []
    for s in scopes:
        for full in _SHORT.get(s, [s]):
            if full not in out:
                out.append(full)
    if SCOPE_WRITE in out and SCOPE_READ not in out:
        out.insert(0, SCOPE_READ)
    return out


@dataclass(frozen=True)
class TokenEntry:
    name: str
    sha256: str
    scopes: list[str]
    expires: dt.date | None = None


def parse_tokens(text: str) -> list[TokenEntry]:
    data = yaml.safe_load(text) or {}
    entries = []
    for i, raw in enumerate(data.get("tokens") or []):
        try:
            digest = str(raw["sha256"]).strip().lower()
            if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError("sha256 must be 64 hex characters")
            expires = raw.get("expires")
            if isinstance(expires, str):
                expires = dt.date.fromisoformat(expires)
            entries.append(
                TokenEntry(
                    name=str(raw.get("name") or f"token-{i}"),
                    sha256=digest,
                    scopes=normalize_scopes(list(raw.get("scopes") or ["read"])),
                    expires=expires,
                )
            )
        except (KeyError, ValueError, TypeError) as exc:
            log.error("Ignoring invalid token entry #%d: %s", i, exc)
    return entries


class HashedTokenVerifier(TokenVerifier):
    """Verifies bearer tokens against SHA-256 hashes from a file (a mounted Secret)."""

    def __init__(self, path: str) -> None:
        super().__init__(required_scopes=[SCOPE_READ])
        self.path = path
        self._mtime: float | None = None
        self._entries: list[TokenEntry] = []

    def entries(self) -> list[TokenEntry]:
        try:
            mtime = os.stat(self.path).st_mtime
        except OSError:
            if self._entries:
                log.error("Token file %s disappeared; rejecting all requests", self.path)
            self._entries, self._mtime = [], None
            return []
        if mtime != self._mtime:
            with open(self.path, encoding="utf-8") as fh:
                self._entries = parse_tokens(fh.read())
            self._mtime = mtime
            log.info("Loaded %d token(s) from %s", len(self._entries), self.path)
        return self._entries

    async def verify_token(self, token: str) -> AccessToken | None:
        digest = hash_token(token)
        today = dt.date.today()
        for entry in self.entries():
            if hmac.compare_digest(digest, entry.sha256):
                if entry.expires and entry.expires < today:
                    log.warning("Rejected expired token %s", entry.name)
                    return None
                expires_at = (
                    int(dt.datetime.combine(entry.expires, dt.time.max, dt.timezone.utc).timestamp())
                    if entry.expires
                    else None
                )
                return AccessToken(
                    token=token, client_id=entry.name, scopes=entry.scopes, expires_at=expires_at
                )
        # Only a hash prefix is logged: enough to compare with tokens.yaml, useless to an attacker.
        log.warning(
            "Rejected unknown token (sha256 starts with %s; compare with tokens.yaml)", digest[:12]
        )
        return None


def auth_diagnosis(path: str, enabled: bool) -> dict:
    """Why auth is on/off, without revealing any token data (file names only)."""
    directory = os.path.dirname(path)
    files = sorted(f for f in os.listdir(directory) if not f.startswith("..")) if os.path.isdir(directory) else []
    if enabled:
        reason = "token file found at startup"
    elif os.environ.get("MCP_AUTH") is None:
        reason = ("the deployment has no MCP_AUTH env var: deploy/k8s/deployment.yaml was not "
                  "(re-)applied, so the Secret is not mounted either")
    elif not os.path.isdir(directory):
        reason = f"nothing mounted at {directory}: the deployment's tokens volume is missing"
    elif not files:
        reason = ("the tokens volume is mounted but empty: Secret mcp/isovalent-mcp-tokens did not "
                  "exist when the pod started (create it, then restart the pod)")
    elif os.path.basename(path) not in files:
        reason = f"the Secret has keys {files}, but the key must be named {os.path.basename(path)!r}"
    else:
        reason = "token file exists now but did not at startup: restart the pod"
    return {"mode": os.environ.get("MCP_AUTH", "(env not set)"), "reason": reason, "mounted_files": files}


def build_auth(mode: str, path: str) -> HashedTokenVerifier | None:
    """mode: 'auto' (on if the token file exists), 'required' (always on; no file means
    every request is rejected) or 'disabled'."""
    if mode == "disabled":
        log.warning("Authentication DISABLED (MCP_AUTH=disabled)")
        return None
    if mode == "auto" and not os.path.exists(path):
        log.warning("Authentication OFF: no token file at %s (create the Secret to enable it)", path)
        return None
    log.info("Authentication ON (tokens from %s)", path)
    return HashedTokenVerifier(path)


def new_token_cli() -> None:
    """isovalent-mcp-token <name> [read|write] [--expires YYYY-MM-DD]"""
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print("usage: isovalent-mcp-token <name> [read|write] [--expires YYYY-MM-DD]")
        sys.exit(0 if args else 1)
    name = args[0]
    scope = args[1] if len(args) > 1 and not args[1].startswith("--") else "read"
    if scope not in _SHORT:
        sys.exit("scope must be 'read' or 'write'")
    expires = args[args.index("--expires") + 1] if "--expires" in args else None
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    entry = {"name": name, "sha256": hash_token(token), "scopes": [scope]}
    if expires:
        dt.date.fromisoformat(expires)  # validate
        entry["expires"] = expires
    print("Token (give this to the client; it is shown only once):\n")
    print(f"  {token}\n")
    print("Entry for tokens.yaml in the Secret mcp/isovalent-mcp-tokens (contains only the hash):\n")
    for line in yaml.safe_dump([entry], sort_keys=False).splitlines():
        print("  " + line)
