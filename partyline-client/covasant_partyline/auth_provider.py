"""Provider-agnostic client auth token resolution (#118); stdlib only.

Select with `PARTYLINE_AUTH_PROVIDER` (env) or `authProvider` in `.partyline/config.json`:
- `databricks`: mint via `databricks auth token -p <profile>` (default for Databricks Apps).
- `bearer` / `static`: read `PARTYLINE_TOKEN` (or `PARTYLINE_BEARER_TOKEN`).
- `command`: run `PARTYLINE_AUTH_COMMAND` (or config `authCommand`); accepts raw token or
  JSON containing `access_token`, `id_token`, or `token`.
- `gcp-id-token`: run `gcloud auth print-identity-token [--audiences=$PARTYLINE_AUTH_AUDIENCE]`.
- `none`: return None (tokenless local dev).
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
from typing import Mapping


VALID_PROVIDERS = frozenset({"databricks", "bearer", "static", "command", "gcp-id-token", "none"})


def resolve_provider(
    *,
    url: str = "",
    cfg: Mapping[str, object] | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Return the explicit provider name if configured, else None (auto)."""
    e = env if env is not None else os.environ
    raw = (e.get("PARTYLINE_AUTH_PROVIDER") or (cfg or {}).get("authProvider") or "").strip().lower()
    if raw:
        if raw not in VALID_PROVIDERS:
            raise ValueError(
                f"PARTYLINE_AUTH_PROVIDER={raw!r} is invalid; expected one of {sorted(VALID_PROVIDERS)}"
            )
        return raw
    if url.startswith(("http://localhost", "http://127.")):
        return "none"
    return None


def _parse_token_output(stdout: str) -> str:
    text = stdout.strip()
    if not text:
        raise ValueError("auth command produced empty output")
    if text.startswith("{"):
        data = json.loads(text)
        for key in ("access_token", "id_token", "token"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        raise ValueError("auth command JSON missing access_token / id_token / token")
    return text.splitlines()[0].strip()


def mint_command_token(command: str | list[str], timeout: float = 30) -> str:
    argv = shlex.split(command) if isinstance(command, str) else list(command)
    if not argv:
        raise ValueError("auth command is empty")
    out = subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    ).stdout
    return _parse_token_output(out)


def resolve_token(
    provider: str,
    *,
    url: str = "",
    cfg: Mapping[str, object] | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 30,
) -> str | None:
    """Mint or fetch a bearer token for an explicit non-Databricks provider."""
    e = env if env is not None else os.environ
    if provider == "none":
        return None
    if provider in ("bearer", "static"):
        tok = (e.get("PARTYLINE_TOKEN") or e.get("PARTYLINE_BEARER_TOKEN") or "").strip()
        return tok or None
    if provider == "command":
        cmd = (e.get("PARTYLINE_AUTH_COMMAND") or (cfg or {}).get("authCommand") or "").strip()
        if not cmd:
            raise ValueError("auth provider 'command' requires PARTYLINE_AUTH_COMMAND (or config authCommand)")
        return mint_command_token(cmd, timeout=timeout)
    if provider == "gcp-id-token":
        argv = ["gcloud", "auth", "print-identity-token"]
        aud = (e.get("PARTYLINE_AUTH_AUDIENCE") or (cfg or {}).get("authAudience") or url).strip()
        if aud:
            argv.append(f"--audiences={aud}")
        return mint_command_token(argv, timeout=timeout)
    return None
