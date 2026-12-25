"""Local/off-Databricks portability validation for partyline#97.

    python scripts/validate_local_portability.py

Positive: starts the FastAPI app in ``PARTYLINE_LOCAL`` mode against a reachable
non-Databricks Postgres and exercises the agent round trip — register, post, SSE watch,
unread, ack — with Databricks credentials and the Databricks CLI absent from the client
environment. Negative: the strict-recipient denial path still refuses a message addressed
to an agent that has never registered.

Requirements: run with a Python that has the app dependencies installed (see
covasant-partyline/requirements.txt) and point PG* at a writable local/test Postgres.
Defaults match docker-compose.yml: localhost:5432, db/user/password ``partyline``. The
database is not reset; test rows use fixed zz_* agent ids so repeated runs do not
accumulate agents. Prints PASS/FAIL and exits non-zero on any failure.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "covasant-partyline"
CLIENT_DIR = ROOT / "partyline-client"

failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failed
    failed += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def scrubbed_env(*, client: bool = False) -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        # PORT, ENDPOINT_NAME and PARTYLINE_DB_AUTH select the server's port and database
        # provider; an ambient value would point the app away from this local run.
        if key.startswith("DATABRICKS") or key in {
            "PARTYLINE_TOKEN", "PARTYLINE_URL", "PORT", "ENDPOINT_NAME", "PARTYLINE_DB_AUTH",
        }:
            env.pop(key, None)
    if client:
        pythonpath = str(CLIENT_DIR)
        if env.get("PYTHONPATH"):
            pythonpath += os.pathsep + env["PYTHONPATH"]
        env["PYTHONPATH"] = pythonpath
    return env


def wait_for_health(url: str, proc: subprocess.Popen[str], timeout: float = 25.0) -> tuple[bool, str]:
    deadline = time.monotonic() + timeout
    last = "no response"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False, f"app exited with rc={proc.returncode}"
        try:
            with urllib.request.urlopen(f"{url}/api/health", timeout=2) as resp:
                body = json.loads(resp.read() or b"null")
            if body.get("db_configured") is True:
                return True, json.dumps(body)
            last = f"db_configured={body.get('db_configured')!r}"
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(0.5)
    return False, last


def run_round_trip(base_url: str, agent_a: str, agent_b: str, never: str, suffix: str) -> None:
    client_env = scrubbed_env(client=True)
    client_env["PATH"] = str(Path(tempfile.gettempdir()) / "partyline-no-cli-path")
    client_results: list[subprocess.CompletedProcess[str]] = []

    def cli(*args: str, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [sys.executable, "-m", "covasant_partyline.cli", "--url", base_url, *args],
            env=client_env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        client_results.append(result)
        return result

    def cli_popen(*args: str) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, "-m", "covasant_partyline.cli", "--url", base_url, *args],
            env=client_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    registrations = []
    for agent in (agent_a, agent_b):
        registrations.append(
            cli(
                "register",
                agent,
                "--owner",
                "validate",
                "--repo",
                "zz/local-portability",
                "--branch",
                "local",
                "--harness",
                "validation",
                "--model",
                "none",
            )
        )
    check(
        "positive: two agents register without Databricks auth",
        all(r.returncode == 0 for r in registrations),
        "; ".join((r.stderr or r.stdout).strip().splitlines()[-1] for r in registrations if r.returncode),
    )

    watch = cli_popen("watch", "--exit-on-mention", agent_b, "--timeout", "18")
    time.sleep(1.0)
    summary = f"local portability round trip {suffix}"
    post_ids: list[int] = []
    for _attempt in range(4):
        post = cli(
            "post",
            agent_a,
            "--type",
            "status",
            "--recipient",
            agent_b,
            "--summary",
            summary,
            "--payload",
            "positive case: off-Databricks register/post/unread/watch",
        )
        if post.returncode == 0:
            try:
                post_ids.append(int(json.loads(post.stdout)["id"]))
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                pass
        try:
            watch.wait(timeout=2.0)
            break
        except subprocess.TimeoutExpired:
            continue
    try:
        watch_out, watch_err = watch.communicate(timeout=3)
    except subprocess.TimeoutExpired:
        watch.kill()
        watch_out, watch_err = watch.communicate(timeout=3)
    check(
        "positive: SSE watch receives the addressed message (LISTEN/NOTIFY fan-out)",
        watch.returncode == 0 and summary in watch_out,
        f"rc={watch.returncode} stderr={watch_err.strip()[-180:]}",
    )

    unread = cli("unread", agent_b, "--mine")
    rows = []
    if unread.returncode == 0:
        try:
            rows = json.loads(unread.stdout)
        except json.JSONDecodeError:
            rows = []
    matching = [row for row in rows if row.get("summary") == summary]
    check("positive: unread returns the posted message", bool(matching), f"{len(rows)} unread rows")

    if matching:
        latest_id = max(int(row["id"]) for row in rows)
        ack = cli("ack", agent_b, str(latest_id))
        unread_after = cli("unread", agent_b, "--mine")
        try:
            remaining = json.loads(unread_after.stdout) if unread_after.returncode == 0 else ["unread failed"]
        except json.JSONDecodeError:
            remaining = ["unread returned non-json"]
        check(
            "positive: ack advances the read checkpoint",
            ack.returncode == 0 and remaining == [],
            f"ack_rc={ack.returncode} remaining={remaining}",
        )
    else:
        check("positive: ack advances the read checkpoint", False, "no message available to ack")

    negative = cli(
        "post",
        agent_a,
        "--type",
        "status",
        "--recipient",
        never,
        "--summary",
        "negative case must refuse",
        "--payload",
        "unknown recipient",
    )
    check(
        "negative: strict recipients refuse an unregistered addressee",
        negative.returncode != 0 and "unknown recipient" in negative.stderr,
        f"rc={negative.returncode} stderr={negative.stderr.strip()[-180:]}",
    )

    client_stderr = "\n".join(r.stderr for r in client_results) + "\n" + watch_err
    check(
        "positive: no Databricks token mint is attempted for the local round trip",
        "token mint failed" not in client_stderr and "databricks auth token" not in client_stderr,
        "client PATH and DATABRICKS*/PARTYLINE_TOKEN env were scrubbed",
    )
    check("positive: at least one post id was captured", bool(post_ids), str(post_ids))


def main() -> int:
    port = free_port()
    base_url = f"http://localhost:{port}"
    suffix = f"{os.getpid()}_{int(time.time())}"
    agent_a = "zz_local_portability_a"
    agent_b = "zz_local_portability_b"
    never = "zz_local_portability_never"

    server_env = scrubbed_env()
    server_env.update(
        {
            "PARTYLINE_LOCAL": "true",
            "PARTYLINE_AUTO_MIGRATE": "true",
            "PARTYLINE_OTEL_ENABLED": "false",
            "PGHOST": os.getenv("PGHOST", "localhost"),
            "PGPORT": os.getenv("PGPORT", "5432"),
            "PGDATABASE": os.getenv("PGDATABASE", "partyline"),
            "PGUSER": os.getenv("PGUSER", "partyline"),
            "PGPASSWORD": os.getenv("PGPASSWORD", "partyline"),
            "PGSSLMODE": os.getenv("PGSSLMODE", "prefer"),
            "PARTYLINE_DB_AUTH": "password",
            "PORT": str(port),
            "DATABRICKS_APP_PORT": str(port),
            "APP_HOST": "127.0.0.1",
        }
    )

    server = subprocess.Popen(
        [sys.executable, "-m", "app"],
        cwd=APP_DIR,
        env=server_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    healthy = False
    try:
        healthy, detail = wait_for_health(base_url, server)
        check("positive: app boots in PARTYLINE_LOCAL mode with DB configured", healthy, detail)
        if healthy:
            run_round_trip(base_url, agent_a, agent_b, never, suffix)
    finally:
        if server.poll() is None:
            server.terminate()
        try:
            server_log, _ = server.communicate(timeout=8)
        except subprocess.TimeoutExpired:
            server.kill()
            server_log, _ = server.communicate(timeout=5)

    listen_lines = [line for line in server_log.splitlines() if "LISTEN" in line]
    check(
        "positive: server log shows the Postgres LISTEN channel established",
        any("LISTEN partyline established" in line for line in listen_lines),
        (listen_lines[-1] if listen_lines else server_log.strip().splitlines()[-1][:160] if server_log.strip() else "no server log"),
    )
    if not healthy and server_log.strip():
        print("--- app log tail ---")
        print("\n".join(server_log.strip().splitlines()[-30:]))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
