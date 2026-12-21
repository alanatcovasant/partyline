"""Offline validation for the multi-host portability ADR contracts (#115).

    python scripts/validate_multi_host_adr.py

Requirements: Python 3.10+ and the `jsonschema` package (present in the repo virtualenv).
No network access, Databricks credentials, cloud credentials, Docker, or live deployment are
needed.

Positive cases: legacy Databricks client config and new gcloud/azure/bearer/exec/none-loopback
configs validate against editors/vscode/partyline-config.schema.json; reference server-env
fixtures for Databricks compatibility, loopback local mode, bearer, OIDC, and explicit trusted
proxy boundaries satisfy the fail-closed startup policy. Negative cases: non-loopback
provider=none without override, missing provider-specific client settings, unknown providers,
untrusted proxy mode/headers, missing server auth, and incomplete bearer/OIDC settings are
rejected. The script also checks that the ADR still contains the required platform guardrails
and Mermaid sequence diagrams.

Prints PASS/FAIL per case and exits non-zero on any failure.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

try:
    import jsonschema
except ImportError:  # pragma: no cover - environment diagnostic path
    print("FAIL  jsonschema package available (install with: python -m pip install jsonschema)")
    sys.exit(1)

ROOT = Path(__file__).resolve().parents[1]
ADR = ROOT / "docs/adr/2026-12-21-multi-host-portability.md"
SCHEMA = ROOT / "editors/vscode/partyline-config.schema.json"
CLIENT_EXAMPLES = ROOT / "editors/vscode/config-examples"
SERVER_FIXTURES = ROOT / "fixtures/multi-host/server-policy"
DB_FIXTURES = ROOT / "fixtures/multi-host/db-policy"

failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failed
    failed += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def truthy(env: dict[str, str], key: str) -> bool:
    return env.get(key, "").strip().lower() in {"1", "true", "yes", "on"}


def loopback_host(host: str) -> bool:
    h = host.strip().lower()
    return h in {"localhost", "127.0.0.1", "::1", "[::1]"}


def server_policy_errors(env: dict[str, str]) -> list[str]:
    """Reference implementation of the ADR's fail-closed startup policy.

    This is deliberately small and dependency-free: it validates configuration shape only,
    not JWT signatures or network reachability. Implementation tests in #117 should reuse the
    same expected outcomes.
    """
    errors: list[str] = []
    valid_modes = {"databricks-proxy", "oidc", "bearer", "iap", "none"}
    raw_modes = env.get("PARTYLINE_AUTH_MODE", "").strip()
    databricks_marker = bool(env.get("DATABRICKS_APP_PORT") or env.get("DATABRICKS_APP_NAME"))

    if raw_modes:
        modes = [m.strip() for m in raw_modes.split(",") if m.strip()]
        if not modes:
            errors.append("PARTYLINE_AUTH_MODE is set but empty")
    elif truthy(env, "PARTYLINE_LOCAL") and databricks_marker:
        modes = []
        errors.append(
            "PARTYLINE_LOCAL conflicts with detected Databricks Apps runtime; set PARTYLINE_AUTH_MODE explicitly"
        )
    elif truthy(env, "PARTYLINE_LOCAL"):
        modes = ["none"]
    elif databricks_marker:
        modes = ["databricks-proxy"]
    else:
        modes = []
        errors.append("PARTYLINE_AUTH_MODE must be set outside Databricks/local development")

    unknown = sorted(set(modes) - valid_modes)
    if unknown:
        errors.append(f"unknown PARTYLINE_AUTH_MODE value(s): {', '.join(unknown)}")
    if len(set(modes)) != len(modes):
        errors.append("duplicate PARTYLINE_AUTH_MODE entries")
    if "none" in modes and len(modes) > 1:
        errors.append("none cannot be combined with authenticated modes")

    if "databricks-proxy" in modes and not databricks_marker:
        errors.append("databricks-proxy requires a detectable Databricks Apps runtime")

    host = env.get("APP_HOST", "0.0.0.0")
    if "none" in modes and not loopback_host(host):
        if not truthy(env, "PARTYLINE_LOCAL") and not truthy(env, "PARTYLINE_ALLOW_UNAUTHENTICATED"):
            errors.append("none on a non-loopback bind requires PARTYLINE_LOCAL or explicit override")

    if "oidc" in modes:
        if not env.get("PARTYLINE_OIDC_ISSUER"):
            errors.append("oidc requires PARTYLINE_OIDC_ISSUER")
        if not env.get("PARTYLINE_OIDC_AUDIENCE"):
            errors.append("oidc requires PARTYLINE_OIDC_AUDIENCE")

    if "iap" in modes and not env.get("PARTYLINE_IAP_AUDIENCE"):
        errors.append("iap requires PARTYLINE_IAP_AUDIENCE")

    if "bearer" in modes:
        raw_tokens = env.get("PARTYLINE_BEARER_TOKENS", "")
        token_file = env.get("PARTYLINE_BEARER_TOKENS_FILE", "")
        if not raw_tokens and not token_file:
            errors.append("bearer requires PARTYLINE_BEARER_TOKENS or PARTYLINE_BEARER_TOKENS_FILE")
        if raw_tokens and token_file:
            errors.append("PARTYLINE_BEARER_TOKENS and PARTYLINE_BEARER_TOKENS_FILE are mutually exclusive")
        if raw_tokens:
            entries = [entry.strip() for entry in raw_tokens.split(",")]
            labels: set[str] = set()
            tokens: set[str] = set()
            for entry in entries:
                label, sep, token = entry.partition(":")
                if not entry or (sep and not token):
                    errors.append("bearer token entries must be token or label:token")
                    continue
                if not sep:
                    token = entry
                    label = ""
                elif not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", label):
                    errors.append(f"invalid bearer token label: {label!r}")
                if not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token):
                    errors.append("bearer token does not use the RFC 6750 b64token alphabet")
                if label:
                    if label in labels:
                        errors.append(f"duplicate bearer token label: {label}")
                    labels.add(label)
                if token in tokens:
                    errors.append("duplicate bearer token value")
                tokens.add(token)

    if truthy(env, "PARTYLINE_TRUST_PROXY_HEADERS") and not databricks_marker:
        if not env.get("PARTYLINE_TRUSTED_PROXY_CIDRS", "").strip():
            errors.append("unsigned proxy headers require PARTYLINE_TRUSTED_PROXY_CIDRS outside Databricks")

    return errors


def db_policy_errors(env: dict[str, str]) -> list[str]:
    """Reference implementation of the ADR's database configuration contract.

    It validates resolution and shape only; it does not mint cloud tokens or test network
    connectivity. Implementation tests in #116 should reuse these outcomes.
    """
    errors: list[str] = []
    valid_db_modes = {"password", "lakebase", "gcp-iam", "azure-entra", "aws-rds-iam"}
    raw_mode = env.get("PARTYLINE_DB_AUTH", "").strip()
    raw_url = env.get("DATABASE_URL", "").strip()

    url_user = ""
    url_password = ""
    url_database = ""
    url_sslmode = ""
    url_port: int | None = None
    if raw_url:
        parsed = urlparse(raw_url)
        if parsed.scheme not in {"postgres", "postgresql"}:
            errors.append("DATABASE_URL must use postgres:// or postgresql://")
        if not parsed.hostname:
            errors.append("DATABASE_URL must include a host")
        try:
            url_port = parsed.port
        except ValueError:
            errors.append("DATABASE_URL has an invalid port")
        url_user = unquote(parsed.username or "")
        url_password = unquote(parsed.password or "")
        url_database = unquote(parsed.path.lstrip("/"))
        if not url_user:
            errors.append("DATABASE_URL must include a user")
        if not url_database:
            errors.append("DATABASE_URL must include a database name")
        query = parse_qs(parsed.query)
        if query.get("sslmode"):
            url_sslmode = query["sslmode"][-1]

    password_material = bool(env.get("PGPASSWORD") or url_password)
    if raw_mode:
        mode = raw_mode
        if mode not in valid_db_modes:
            errors.append(f"unknown PARTYLINE_DB_AUTH value: {mode}")
    elif env.get("ENDPOINT_NAME"):
        mode = "lakebase"
    elif truthy(env, "PARTYLINE_LOCAL") or password_material:
        mode = "password"
    else:
        mode = ""
        errors.append("PARTYLINE_DB_AUTH cannot be resolved; set it explicitly")

    if mode == "lakebase":
        endpoint = env.get("ENDPOINT_NAME", "")
        if not endpoint:
            errors.append("lakebase auth requires ENDPOINT_NAME")
        elif not re.fullmatch(r"projects/[^/]+/branches/[^/]+/endpoints/[^/]+", endpoint):
            errors.append("ENDPOINT_NAME must be projects/<project>/branches/<branch>/endpoints/<endpoint>")
    if mode == "password" and not password_material:
        errors.append("password auth requires PGPASSWORD or a password embedded in DATABASE_URL")

    if raw_url:
        discrete = [k for k in ("PGHOST", "PGPORT", "PGDATABASE", "PGUSER") if env.get(k)]
        if discrete:
            errors.append("DATABASE_URL is mutually exclusive with " + ", ".join(discrete))
        if url_password and env.get("PGPASSWORD") and env["PGPASSWORD"] != url_password:
            errors.append("PGPASSWORD conflicts with the password embedded in DATABASE_URL")
        if url_sslmode and env.get("PGSSLMODE") and env["PGSSLMODE"] != url_sslmode:
            errors.append("PGSSLMODE conflicts with sslmode in DATABASE_URL")
        if url_port == 6432:
            errors.append("port 6432 is a transaction-pooler port, not an application runtime port")
    else:
        if not env.get("PGHOST"):
            errors.append("PGHOST is required when DATABASE_URL is absent")
        if mode != "lakebase" and not env.get("PGDATABASE"):
            errors.append("PGDATABASE is required outside lakebase when DATABASE_URL is absent")
        if not env.get("PGUSER"):
            errors.append("PGUSER is required when DATABASE_URL is absent")
        raw_port = env.get("PGPORT", "5432")
        try:
            port = int(raw_port)
            if not 1 <= port <= 65535:
                errors.append("PGPORT must be between 1 and 65535")
            elif port == 6432:
                errors.append("port 6432 is a transaction-pooler port, not an application runtime port")
        except ValueError:
            errors.append("PGPORT must be an integer")

    sslmode = env.get("PGSSLMODE", url_sslmode or "require")
    if sslmode not in {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}:
        errors.append("PGSSLMODE has an invalid value")
    margin = env.get("PARTYLINE_DB_TOKEN_REFRESH_MARGIN_SECONDS")
    if margin:
        try:
            if int(margin) <= 0:
                errors.append("PARTYLINE_DB_TOKEN_REFRESH_MARGIN_SECONDS must be positive")
        except ValueError:
            errors.append("PARTYLINE_DB_TOKEN_REFRESH_MARGIN_SECONDS must be an integer")
    return errors


def validate_client_schema() -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    try:
        jsonschema.Draft7Validator.check_schema(schema)
        check("client schema is valid draft-07 JSON Schema", True)
    except jsonschema.SchemaError as exc:
        check("client schema is valid draft-07 JSON Schema", False, str(exc))
        return

    validator = jsonschema.Draft7Validator(schema)
    expected = {
        "databricks-legacy.json": True,
        "gcloud-oidc.json": True,
        "azure-oidc.json": True,
        "bearer-file.json": True,
        "bearer-env.json": True,
        "exec-helper.json": True,
        "none-loopback.json": True,
        "none-nonloopback-override.json": True,
        "none-nonloopback-negative.json": False,
        "none-missing-url-negative.json": False,
        "gcloud-missing-audience-negative.json": False,
        "exec-missing-command-negative.json": False,
        "unknown-provider-negative.json": False,
    }
    for name, want_valid in expected.items():
        path = CLIENT_EXAMPLES / name
        if not path.is_file():
            check(f"client example exists: {name}", False, str(path))
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        errors = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
        is_valid = not errors
        kind = "positive" if want_valid else "negative"
        detail = "valid" if is_valid else "; ".join(e.message for e in errors[:2])
        check(f"client schema {kind}: {name}", is_valid == want_valid, detail)

    legacy = json.loads((CLIENT_EXAMPLES / "databricks-legacy.json").read_text(encoding="utf-8"))
    check(
        "backward compatibility: legacy config has databricksProfile and no auth block",
        "databricksProfile" in legacy and "auth" not in legacy,
    )


def validate_server_policy_fixtures() -> None:
    fixtures = sorted(SERVER_FIXTURES.glob("*.json"))
    check("server policy fixtures present", len(fixtures) >= 12, f"{len(fixtures)} files")
    for path in fixtures:
        fixture = json.loads(path.read_text(encoding="utf-8"))
        env = {str(k): str(v) for k, v in fixture.get("env", {}).items()}
        errors = server_policy_errors(env)
        got_valid = not errors
        want_valid = bool(fixture.get("expect_valid"))
        kind = "positive" if want_valid else "negative"
        detail = "accepted" if got_valid else "; ".join(errors)
        check(f"server startup policy {kind}: {path.stem}", got_valid == want_valid, detail)


def validate_db_policy_fixtures() -> None:
    fixtures = sorted(DB_FIXTURES.glob("*.json"))
    check("database policy fixtures present", len(fixtures) >= 10, f"{len(fixtures)} files")
    for path in fixtures:
        fixture = json.loads(path.read_text(encoding="utf-8"))
        env = {str(k): str(v) for k, v in fixture.get("env", {}).items()}
        errors = db_policy_errors(env)
        got_valid = not errors
        want_valid = bool(fixture.get("expect_valid"))
        kind = "positive" if want_valid else "negative"
        detail = "accepted" if got_valid else "; ".join(errors)
        check(f"database startup policy {kind}: {path.stem}", got_valid == want_valid, detail)


def validate_adr_content() -> None:
    text = ADR.read_text(encoding="utf-8") if ADR.is_file() else ""
    check("ADR file exists", bool(text), str(ADR))
    if not text:
        return

    required = {
        "Cloud Run manual single-replica guardrail": "--scaling=1",
        "Cloud Run autoscaling substitution guardrail": "Do not substitute service-level",
        "Cloud Run CPU throttling guardrail": "--no-cpu-throttling",
        "Cloud Run SSE timeout": "3600",
        "Azure PgBouncer guardrail": "PgBouncer",
        "AWS RDS Proxy guardrail": "RDS Proxy",
        "AWS App Runner exclusion": "120-second",
        "server auth contract": "PARTYLINE_AUTH_MODE",
        "database auth contract": "PARTYLINE_DB_AUTH",
        "database URL contract": "DATABASE_URL",
        "client legacy profile compatibility": "databricksProfile",
        "forwarded-header spoofing discussion": "X-Forwarded",
        "trusted proxy CIDR boundary": "PARTYLINE_TRUSTED_PROXY_CIDRS",
        "SSE heartbeat contract": "PARTYLINE_SSE_HEARTBEAT_SECONDS",
        "SSE maximum connection contract": "PARTYLINE_SSE_MAX_CONNECTION_SECONDS",
        "Cloud Run revision-drain rollout contract": "deletes those no-traffic revisions",
        "Cloud Run traffic tag cleanup contract": "traffic tags on superseded revisions",
        "MCP session replacement contract": "reinitializes the MCP session",
        "Databricks child issue": "#116",
        "server auth child issue": "#117",
        "client auth child issue": "#118",
        "GCP child issue": "#119",
        "Azure/AWS child issue": "#120",
    }
    flat_text = re.sub(r"\s+", " ", text)
    for label, needle in required.items():
        flat_needle = re.sub(r"\s+", " ", needle)
        check(f"ADR contains {label}", flat_needle in flat_text, needle)

    diagrams = re.findall(r"```mermaid\s*\n(.*?)```", text, flags=re.DOTALL | re.MULTILINE)
    sequence_count = sum(1 for d in diagrams if d.lstrip().startswith("sequenceDiagram"))
    check("ADR contains at least three Mermaid sequence diagrams", sequence_count >= 3, f"{sequence_count} found")
    check(
        "ADR diagrams cover auth, SSE reconnect, and DB credentials",
        sequence_count >= 3
        and any("Credential verifier" in d for d in diagrams)
        and any("stream closes" in d and "catch-up unread" in d for d in diagrams)
        and any("DBCredentialProvider" in d and "LISTEN" in d for d in diagrams),
    )


validate_client_schema()
validate_server_policy_fixtures()
validate_db_policy_fixtures()
validate_adr_content()
print(f"{'PASS' if not failed else 'FAIL'}  multi-host ADR validation summary ({failed} failures)")
sys.exit(1 if failed else 0)
