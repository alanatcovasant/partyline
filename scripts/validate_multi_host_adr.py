"""Offline validation for the multi-host portability ADR contracts (#115).

    python scripts/validate_multi_host_adr.py

Requirements: Python 3.10+ and the `jsonschema` package. No network access, Databricks
credentials, cloud credentials, Docker, or a live deployment are needed.

The script validates positive/negative client configuration examples against
editors/vscode/partyline-config.schema.json, exercises importable reference
implementations of the client runtime merge/policy rules, server-auth startup policy, and
database startup policy, and checks that the ADR retains required platform/security
guardrails. Negative fixtures carry expected error
substrings so a fixture cannot pass merely because it failed for an unrelated reason.

Prints PASS/FAIL per case and exits non-zero on any failure.
"""

from __future__ import annotations

import ipaddress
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
CLIENT_POLICY_FIXTURES = ROOT / "fixtures/multi-host/client-policy"

DATABRICKS_MARKER_KEYS = (
    "DATABRICKS_APP_NAME",
    "DATABRICKS_APP_URL",
    "DATABRICKS_APP_PORT",
)
VALID_AUTH_MODES = {"databricks-proxy", "oidc", "bearer", "iap", "azure-easyauth", "aws-alb", "none"}
FEDERATED_AUTH_MODES = {"oidc", "iap", "azure-easyauth", "aws-alb"}
VALID_DB_MODES = {"password", "lakebase", "gcp-iam", "azure-entra", "aws-rds-iam"}
VALID_SSLMODES = {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}

failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failed
    failed += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def truthy(env: dict[str, str], key: str) -> bool:
    return env.get(key, "").strip().lower() in {"1", "true", "yes", "on"}


def boolean_env(env: dict[str, str], key: str, errors: list[str], *, default: bool = False) -> bool:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    errors.append(f"{key} must be a boolean")
    return default


def loopback_host(host: str) -> bool:
    h = host.strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    return h in {"localhost", "127.0.0.1", "::1"}


def https_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
        # Accessing .port is what surfaces malformed/out-of-range port text in urlparse.
        parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
    )


def csv_values(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def databricks_runtime_detected(env: dict[str, str]) -> bool:
    """Strong runtime detection: at least two independent app-specific markers."""
    return sum(bool(env.get(key)) for key in DATABRICKS_MARKER_KEYS) >= 2


def validate_bearer_entries(entries: list[str], errors: list[str], source: str) -> None:
    labels: set[str] = set()
    tokens: set[str] = set()
    if not entries:
        errors.append(f"bearer token source {source} has no token entries")
        return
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
        if not re.fullmatch(r"[A-Za-z0-9._~+/\-]+=*", token):
            errors.append("bearer token does not use the RFC 6750 b64token alphabet")
        if label:
            if label in labels:
                errors.append(f"duplicate bearer token label: {label}")
            labels.add(label)
        if token in tokens:
            errors.append("duplicate bearer token value")
        tokens.add(token)


def bearer_file_entries(text: str) -> list[str]:
    entries: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line and not line.startswith("#"):
            entries.append(line)
    return entries


def validate_authz_configuration(env: dict[str, str], modes: list[str], errors: list[str]) -> None:
    if not (set(modes) & FEDERATED_AUTH_MODES):
        return

    principals_raw = env.get("PARTYLINE_AUTHZ_ALLOWED_PRINCIPALS", "")
    domains_raw = env.get("PARTYLINE_AUTHZ_ALLOWED_DOMAINS", "")
    principals = csv_values(principals_raw)
    domains = csv_values(domains_raw)
    if principals_raw and any(not part.strip() for part in principals_raw.split(",")):
        errors.append("PARTYLINE_AUTHZ_ALLOWED_PRINCIPALS must not contain empty entries")
    if domains_raw and any(not part.strip() for part in domains_raw.split(",")):
        errors.append("PARTYLINE_AUTHZ_ALLOWED_DOMAINS must not contain empty entries")
    allow_any = truthy(env, "PARTYLINE_AUTHZ_ALLOW_ANY_VERIFIED")

    if not principals and not domains and not allow_any:
        errors.append(
            "federated auth requires PARTYLINE_AUTHZ_ALLOWED_PRINCIPALS, "
            "PARTYLINE_AUTHZ_ALLOWED_DOMAINS, or explicit PARTYLINE_AUTHZ_ALLOW_ANY_VERIFIED"
        )
    if allow_any and (principals or domains):
        errors.append("PARTYLINE_AUTHZ_ALLOW_ANY_VERIFIED cannot be combined with principal/domain allowlists")

    federated_count = len(set(modes) & FEDERATED_AUTH_MODES)
    for entry in principals:
        if entry.startswith("sub:"):
            remainder = entry[4:]
            if not remainder:
                errors.append("PARTYLINE_AUTHZ_ALLOWED_PRINCIPALS sub: entries require a non-empty subject")
            elif "#" in remainder:
                issuer, sep, subject = remainder.partition("#")
                if not sep or not issuer or not subject:
                    errors.append("issuer-qualified sub entries must use sub:<issuer>#<subject>")
                elif not https_url(issuer):
                    errors.append(
                        "issuer-qualified sub entries require an HTTPS issuer without query, fragment, or userinfo"
                    )
            elif federated_count > 1:
                errors.append("unqualified sub: principals are invalid when multiple federated verifiers are enabled")
        elif entry.startswith("email:"):
            email = entry[6:]
            if not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
                errors.append(f"invalid PARTYLINE_AUTHZ_ALLOWED_PRINCIPALS email entry: {entry!r}")
        else:
            errors.append("PARTYLINE_AUTHZ_ALLOWED_PRINCIPALS entries must use explicit sub: or email: prefixes")

    for domain in domains:
        labels = domain.split(".")
        valid_domain = (
            not domain.startswith("*.")
            and len(domain) <= 253
            and bool(labels)
            and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
        )
        if not valid_domain:
            errors.append(f"invalid PARTYLINE_AUTHZ_ALLOWED_DOMAINS entry: {domain!r}")


def validate_port_configuration(env: dict[str, str], errors: list[str]) -> None:
    for key in ("PORT", "DATABRICKS_APP_PORT"):
        raw = env.get(key)
        if not raw:
            continue
        try:
            port = int(raw)
        except ValueError:
            errors.append(f"{key} must be an integer")
            continue
        if not 1 <= port <= 65535:
            errors.append(f"{key} must be between 1 and 65535")


def validate_sse_configuration(env: dict[str, str], errors: list[str]) -> None:
    raw_heartbeat = env.get("PARTYLINE_SSE_HEARTBEAT_SECONDS")
    heartbeat = 15
    if raw_heartbeat:
        try:
            heartbeat = int(raw_heartbeat)
        except ValueError:
            errors.append("PARTYLINE_SSE_HEARTBEAT_SECONDS must be an integer")
            heartbeat = 15
        else:
            if not 1 <= heartbeat <= 30:
                errors.append("PARTYLINE_SSE_HEARTBEAT_SECONDS must be between 1 and 30")

    raw_max = env.get("PARTYLINE_SSE_MAX_CONNECTION_SECONDS")
    maximum = 3300
    if raw_max:
        try:
            maximum = int(raw_max)
        except ValueError:
            errors.append("PARTYLINE_SSE_MAX_CONNECTION_SECONDS must be an integer")
            maximum = 3300
        else:
            if not 30 <= maximum <= 3600:
                errors.append("PARTYLINE_SSE_MAX_CONNECTION_SECONDS must be between 30 and 3600")

    if raw_heartbeat and raw_max and maximum <= heartbeat:
        errors.append("PARTYLINE_SSE_MAX_CONNECTION_SECONDS must be greater than PARTYLINE_SSE_HEARTBEAT_SECONDS")


def validate_trusted_proxy_cidrs(raw: str, errors: list[str]) -> None:
    networks = csv_values(raw)
    if not networks:
        errors.append("unsigned proxy headers require PARTYLINE_TRUSTED_PROXY_CIDRS outside Databricks")
        return
    for network in networks:
        try:
            parsed = ipaddress.ip_network(network, strict=False)
        except ValueError:
            errors.append(f"invalid PARTYLINE_TRUSTED_PROXY_CIDRS entry: {network!r}")
            continue
        if parsed.prefixlen == 0:
            errors.append("PARTYLINE_TRUSTED_PROXY_CIDRS must not use a zero-length wildcard prefix")


def server_policy_errors(env: dict[str, str], files: dict[str, str] | None = None) -> list[str]:
    """Reference implementation of the ADR's fail-closed HTTP startup policy.

    This validates configuration shape only, not JWT signatures or network reachability.
    It is importable and side-effect-free so implementation tests in #117 can reuse the
    same expected outcomes. ``files`` is an optional in-memory map used for bearer-file
    fixtures; no host filesystem access is performed.
    """
    errors: list[str] = []
    files = files or {}
    validate_port_configuration(env, errors)
    validate_sse_configuration(env, errors)
    boolean_env(env, "PARTYLINE_LOCAL", errors)
    boolean_env(env, "PARTYLINE_ALLOW_UNAUTHENTICATED", errors)
    boolean_env(env, "PARTYLINE_TRUST_PROXY_HEADERS", errors)
    boolean_env(env, "PARTYLINE_AUTHZ_ALLOW_ANY_VERIFIED", errors)

    databricks_marker = databricks_runtime_detected(env)
    raw_modes_present = "PARTYLINE_AUTH_MODE" in env
    raw_modes = env.get("PARTYLINE_AUTH_MODE", "").strip()
    local_mode = truthy(env, "PARTYLINE_LOCAL")

    if raw_modes_present and not raw_modes:
        modes = []
        errors.append("PARTYLINE_AUTH_MODE is set but empty")
    elif raw_modes:
        raw_mode_parts = raw_modes.split(",")
        modes = [m.strip() for m in raw_mode_parts if m.strip()]
        if any(not part.strip() for part in raw_mode_parts):
            errors.append("PARTYLINE_AUTH_MODE must not contain empty entries")
    elif local_mode and databricks_marker:
        modes = []
        errors.append(
            "PARTYLINE_LOCAL conflicts with detected Databricks Apps runtime; set PARTYLINE_AUTH_MODE explicitly"
        )
    elif local_mode:
        modes = ["none"]
    elif databricks_marker:
        modes = ["databricks-proxy"]
    else:
        modes = []
        errors.append("PARTYLINE_AUTH_MODE must be set outside Databricks/local development")

    unknown = sorted(set(modes) - VALID_AUTH_MODES)
    if unknown:
        errors.append(f"unknown PARTYLINE_AUTH_MODE value(s): {', '.join(unknown)}")
    if len(set(modes)) != len(modes):
        errors.append("duplicate PARTYLINE_AUTH_MODE entries")
    if "none" in modes and len(modes) > 1:
        errors.append("none cannot be combined with authenticated modes")

    if "databricks-proxy" in modes and not databricks_marker:
        errors.append("databricks-proxy requires a detectable Databricks Apps runtime")

    host = env.get("APP_HOST", "0.0.0.0")
    if not host.strip():
        errors.append("APP_HOST must not be empty")
    if "none" in modes and not loopback_host(host):
        if not local_mode and not truthy(env, "PARTYLINE_ALLOW_UNAUTHENTICATED"):
            errors.append("none on a non-loopback bind requires PARTYLINE_LOCAL or explicit override")

    validate_authz_configuration(env, modes, errors)

    if "oidc" in modes:
        issuer = env.get("PARTYLINE_OIDC_ISSUER", "")
        if not issuer:
            errors.append("oidc requires PARTYLINE_OIDC_ISSUER")
        elif not https_url(issuer):
            errors.append("PARTYLINE_OIDC_ISSUER must be an HTTPS URL without query, fragment, or userinfo")
        raw_audiences = env.get("PARTYLINE_OIDC_AUDIENCE", "")
        audiences = csv_values(raw_audiences)
        if not audiences:
            errors.append("oidc requires PARTYLINE_OIDC_AUDIENCE")
        elif any(not part.strip() for part in raw_audiences.split(",")):
            errors.append("PARTYLINE_OIDC_AUDIENCE must not contain empty entries")
        jwks_url = env.get("PARTYLINE_OIDC_JWKS_URL", "")
        if jwks_url and not https_url(jwks_url):
            errors.append("PARTYLINE_OIDC_JWKS_URL must be an HTTPS URL without query, fragment, or userinfo")

    if "iap" in modes:
        iap_audience = env.get("PARTYLINE_IAP_AUDIENCE", "")
        if not iap_audience:
            errors.append("iap requires PARTYLINE_IAP_AUDIENCE")
        elif not re.fullmatch(
            r"/projects/\d+/(?:locations/[a-z0-9-]+/services/[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?|global/backendServices/\d+)",
            iap_audience,
        ):
            errors.append("PARTYLINE_IAP_AUDIENCE must be a Cloud Run or backend-service signed-header audience")

    if "azure-easyauth" in modes:
        issuer = env.get("PARTYLINE_AZURE_EASYAUTH_ISSUER", "")
        if not issuer:
            errors.append("azure-easyauth requires PARTYLINE_AZURE_EASYAUTH_ISSUER")
        elif not https_url(issuer):
            errors.append("PARTYLINE_AZURE_EASYAUTH_ISSUER must be an HTTPS URL")
        if not env.get("PARTYLINE_AZURE_EASYAUTH_AUDIENCE"):
            errors.append("azure-easyauth requires PARTYLINE_AZURE_EASYAUTH_AUDIENCE")
        jwks_url = env.get("PARTYLINE_AZURE_EASYAUTH_JWKS_URL", "")
        if jwks_url and not https_url(jwks_url):
            errors.append("PARTYLINE_AZURE_EASYAUTH_JWKS_URL must be an HTTPS URL")

    if "aws-alb" in modes:
        signer = env.get("PARTYLINE_ALB_SIGNER_ARN", "")
        if not signer:
            errors.append("aws-alb requires PARTYLINE_ALB_SIGNER_ARN")
        elif not re.fullmatch(
            r"arn:aws:elasticloadbalancing:[a-z0-9-]+:\d{12}:loadbalancer/app/[A-Za-z0-9](?:[A-Za-z0-9-]{0,30}[A-Za-z0-9])?/[A-Za-z0-9]+",
            signer,
        ):
            errors.append("PARTYLINE_ALB_SIGNER_ARN must be an Application Load Balancer ARN")
        issuer = env.get("PARTYLINE_ALB_ISSUER", "")
        if not issuer:
            errors.append("aws-alb requires PARTYLINE_ALB_ISSUER")
        elif not https_url(issuer):
            errors.append("PARTYLINE_ALB_ISSUER must be an HTTPS URL")
        if not env.get("PARTYLINE_ALB_CLIENT_ID"):
            errors.append("aws-alb requires PARTYLINE_ALB_CLIENT_ID")

    if "bearer" in modes:
        raw_tokens = env.get("PARTYLINE_BEARER_TOKENS", "")
        token_file = env.get("PARTYLINE_BEARER_TOKENS_FILE", "")
        if not raw_tokens and not token_file:
            errors.append("bearer requires PARTYLINE_BEARER_TOKENS or PARTYLINE_BEARER_TOKENS_FILE")
        if raw_tokens and token_file:
            errors.append("PARTYLINE_BEARER_TOKENS and PARTYLINE_BEARER_TOKENS_FILE are mutually exclusive")
        if raw_tokens:
            if any(not part.strip() for part in raw_tokens.split(",")):
                errors.append("PARTYLINE_BEARER_TOKENS must not contain empty entries")
            validate_bearer_entries(csv_values(raw_tokens), errors, "PARTYLINE_BEARER_TOKENS")
        if token_file:
            if token_file not in files:
                errors.append(f"bearer token file is missing or unreadable: {token_file}")
            else:
                validate_bearer_entries(bearer_file_entries(files[token_file]), errors, token_file)

    if truthy(env, "PARTYLINE_TRUST_PROXY_HEADERS") and not databricks_marker:
        validate_trusted_proxy_cidrs(env.get("PARTYLINE_TRUSTED_PROXY_CIDRS", ""), errors)

    if "GITHUB_WEBHOOK_SECRET" in env and not env.get("GITHUB_WEBHOOK_SECRET", "").strip():
        errors.append("GITHUB_WEBHOOK_SECRET must be non-empty when set; omit it to disable webhook ingestion")

    return errors


CLIENT_AUTH_COMMON_FIELDS = {"provider", "allowCleartext"}
CLIENT_PROVIDER_FIELDS = {
    "databricks": {"profile"},
    "gcloud": {"audience", "impersonateServiceAccount"},
    "azure": {"resource", "scope"},
    "bearer": {"tokenEnv", "tokenFile"},
    "exec": {"command"},
    "none": {"allowInsecureNonLoopback"},
}
CLIENT_AUTH_STRING_FIELDS = {
    "profile",
    "audience",
    "impersonateServiceAccount",
    "resource",
    "scope",
    "tokenEnv",
    "tokenFile",
}
CLIENT_AUTH_BOOLEAN_FIELDS = {"allowCleartext", "allowInsecureNonLoopback"}


def merge_client_configs(user: dict[str, object], clone: dict[str, object]) -> dict[str, object]:
    """Reference implementation of user/clone merge semantics.

    Top-level keys merge independently with clone winning. ``auth`` is deliberately
    wholesale: a clone auth object does not inherit provider-specific leftovers from the
    user-level object.
    """
    merged: dict[str, object] = dict(user)
    for key, value in clone.items():
        if key == "auth":
            continue
        merged[key] = value
    if "auth" in clone:
        merged["auth"] = clone["auth"]
    elif "auth" in user:
        merged["auth"] = user["auth"]
    else:
        merged.pop("auth", None)
    return merged


def effective_databricks_profile(user: dict[str, object], clone: dict[str, object]) -> str:
    """Reference implementation of the ADR's exact Databricks profile precedence."""
    auth: object = clone.get("auth") if "auth" in clone else user.get("auth")
    if isinstance(auth, dict):
        nested = auth.get("profile")
        if isinstance(nested, str) and nested:
            return nested
    for source in (clone, user):
        for key in ("databricksProfile", "profile"):
            value = source.get(key)
            if isinstance(value, str) and value:
                return value
    return ""


def parse_client_url(raw_url: str) -> tuple[object | None, list[str]]:
    errors: list[str] = []
    try:
        parsed = urlparse(raw_url)
    except ValueError:
        return None, ["client url is malformed"]
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        errors.append("client url must be an http(s) URL with a host")
    try:
        parsed.port
    except ValueError:
        errors.append("client url has an invalid port")
    if parsed.username is not None or parsed.password is not None:
        errors.append("client url must not embed username/password userinfo")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        errors.append("client url must be an origin with at most a trailing slash")
    return parsed, errors


def infer_client_provider(config: dict[str, object], parsed_url: object | None) -> tuple[str, list[str]]:
    if parsed_url is not None and loopback_host(str(parsed_url.hostname or "")):
        return "none", []
    if (
        config.get("databricksProfile")
        or config.get("profile")
        or (parsed_url is not None and str(parsed_url.hostname or "").lower().endswith(".databricksapps.com"))
    ):
        return "databricks", []
    return "", ["client auth cannot be inferred for a non-loopback non-Databricks URL"]


def ambient_partyline_token_is_usable(provider: str, explicit_auth: bool, token_env: str) -> bool:
    """Whether ambient PARTYLINE_TOKEN may be sent for this resolution."""
    return (not explicit_auth and provider == "databricks") or (provider == "bearer" and token_env == "PARTYLINE_TOKEN")


def client_token_file_errors(text: str) -> list[str]:
    """Validate the ADR's client bearer-token file content shape."""
    trimmed = text.strip()
    if not trimmed:
        return ["client bearer token file is empty"]
    if any(ch.isspace() for ch in trimmed):
        return ["client bearer token file must contain exactly one token with no embedded whitespace"]
    if not re.fullmatch(r"[A-Za-z0-9._~+/\-]+=*", trimmed):
        return ["client bearer token file does not use the RFC 6750 b64token alphabet"]
    return []


def client_policy_errors(
    user: dict[str, object],
    clone: dict[str, object],
    env: dict[str, str],
    *,
    url_explicit: bool,
    files: dict[str, str] | None = None,
) -> list[str]:
    """Reference implementation of the ADR's effective client runtime policy.

    It validates cross-file/runtime invariants that per-file JSON Schema cannot express.
    It intentionally does not read host files or execute credential helpers.
    """
    errors: list[str] = []
    files = files or {}
    config = merge_client_configs(user, clone)
    auth = config.get("auth")
    explicit_auth = "auth" in config
    if explicit_auth and not isinstance(auth, dict):
        errors.append("client auth must be an object")
        auth_obj = {}
    else:
        auth_obj = auth if isinstance(auth, dict) else {}
    if isinstance(auth_obj, dict):
        for key in sorted(CLIENT_AUTH_STRING_FIELDS & set(auth_obj)):
            if not isinstance(auth_obj[key], str):
                errors.append(f"{key} must be a string")
            elif not auth_obj[key]:
                errors.append(f"{key} must not be empty")
        for key in sorted(CLIENT_AUTH_BOOLEAN_FIELDS & set(auth_obj)):
            if not isinstance(auth_obj[key], bool):
                errors.append(f"{key} must be a boolean")
    raw_url = str(config.get("url") or "")

    if explicit_auth and (not url_explicit or not raw_url):
        errors.append("an auth block requires an explicitly configured effective URL")

    parsed_url = None
    if raw_url:
        parsed_url, url_errors = parse_client_url(raw_url)
        errors.extend(url_errors)
    elif not explicit_auth:
        errors.append("client url is required for offline policy resolution")
        return errors

    if explicit_auth:
        raw_provider = auth_obj.get("provider")
        provider = raw_provider if isinstance(raw_provider, str) else ""
        if provider not in CLIENT_PROVIDER_FIELDS:
            errors.append(f"unknown client auth provider: {provider or '<missing>'}")
            provider = ""
    elif parsed_url is not None:
        provider, infer_errors = infer_client_provider(config, parsed_url)
        errors.extend(infer_errors)
    else:
        provider = ""

    if provider:
        allowed = set(CLIENT_AUTH_COMMON_FIELDS) | CLIENT_PROVIDER_FIELDS[provider]
        if provider == "none":
            allowed = {"provider", "allowInsecureNonLoopback"}
        for key in sorted(set(auth_obj) - allowed):
            errors.append(f"field {key} is not valid for client auth provider {provider}")

    if parsed_url is not None:
        host = str(parsed_url.hostname or "")
        is_loopback = loopback_host(host)
        scheme = str(parsed_url.scheme or "")
        credentialed = provider in {"databricks", "gcloud", "azure", "bearer", "exec"}

        if provider and credentialed and not is_loopback and scheme != "https":
            if scheme == "http" and auth_obj.get("allowCleartext") is True:
                pass
            else:
                errors.append("credentialed non-loopback client access requires https or explicit allowCleartext")
        if provider == "none" and not is_loopback and auth_obj.get("allowInsecureNonLoopback") is not True:
            errors.append("provider=none non-loopback access requires allowInsecureNonLoopback")

    if provider == "gcloud" and not auth_obj.get("audience"):
        errors.append("provider=gcloud requires audience")
    if provider == "azure":
        has_resource = bool(auth_obj.get("resource"))
        has_scope = bool(auth_obj.get("scope"))
        if has_resource == has_scope:
            errors.append("provider=azure requires exactly one of resource or scope")
    if provider == "exec":
        command = auth_obj.get("command")
        if (
            not isinstance(command, list)
            or not command
            or any(not isinstance(part, str) or not part for part in command)
        ):
            errors.append("provider=exec requires a non-empty argv command array")
    if provider == "bearer":
        token_env = auth_obj.get("tokenEnv") if isinstance(auth_obj.get("tokenEnv"), str) else ""
        token_file = auth_obj.get("tokenFile") if isinstance(auth_obj.get("tokenFile"), str) else ""
        if token_env and token_file:
            errors.append("tokenEnv and tokenFile are mutually exclusive")
        if token_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token_env):
            errors.append("tokenEnv must be an environment variable name")
        if token_file in files:
            errors.extend(client_token_file_errors(files[token_file]))
        if not token_env and not token_file:
            token_env = "PARTYLINE_TOKEN"
    else:
        token_env = ""

    raw_exec_timeout = env.get("PARTYLINE_AUTH_EXEC_TIMEOUT_SECONDS")
    if raw_exec_timeout:
        try:
            timeout = int(raw_exec_timeout)
        except ValueError:
            errors.append("PARTYLINE_AUTH_EXEC_TIMEOUT_SECONDS must be an integer")
        else:
            if not 1 <= timeout <= 120:
                errors.append("PARTYLINE_AUTH_EXEC_TIMEOUT_SECONDS must be between 1 and 120")

    raw_refresh_margin = env.get("PARTYLINE_AUTH_TOKEN_REFRESH_MARGIN_SECONDS")
    if raw_refresh_margin:
        try:
            if int(raw_refresh_margin) <= 0:
                errors.append("PARTYLINE_AUTH_TOKEN_REFRESH_MARGIN_SECONDS must be positive")
        except ValueError:
            errors.append("PARTYLINE_AUTH_TOKEN_REFRESH_MARGIN_SECONDS must be an integer")

    # Keep the ambient-token rule executable even though the warning itself is runtime behavior.
    if (
        env.get("PARTYLINE_TOKEN")
        and provider
        and not ambient_partyline_token_is_usable(provider, explicit_auth, token_env)
    ):
        # This is a warning in production, not a startup error, so no error is appended.
        pass

    return errors


def strict_unquote(value: str, field: str, errors: list[str]) -> str:
    if re.search(r"%(?![0-9A-Fa-f]{2})", value):
        errors.append(f"DATABASE_URL has malformed percent-encoding in {field}")
    try:
        return unquote(value, errors="strict")
    except UnicodeDecodeError:
        errors.append(f"DATABASE_URL has non-UTF-8 percent-encoding in {field}")
        return unquote(value)


def parse_database_url(raw_url: str, errors: list[str]) -> dict[str, object]:
    result: dict[str, object] = {
        "host": "",
        "port": None,
        "user": "",
        "password": "",
        "database": "",
        "sslmode": "",
    }
    try:
        parsed = urlparse(raw_url)
    except ValueError:
        errors.append("DATABASE_URL is malformed")
        return result
    if parsed.scheme not in {"postgres", "postgresql"}:
        errors.append("DATABASE_URL must use postgres:// or postgresql://")
    if not parsed.hostname:
        errors.append("DATABASE_URL must include a host")
    else:
        result["host"] = parsed.hostname
    try:
        result["port"] = parsed.port
    except ValueError:
        errors.append("DATABASE_URL has an invalid port")
    result["user"] = strict_unquote(parsed.username or "", "user", errors)
    result["password"] = strict_unquote(parsed.password or "", "password", errors)
    result["database"] = strict_unquote(parsed.path.lstrip("/"), "database", errors)
    if not result["user"]:
        errors.append("DATABASE_URL must include a user")
    if not result["database"]:
        errors.append("DATABASE_URL must include a database name")
    if re.search(r"%(?![0-9A-Fa-f]{2})", parsed.query):
        errors.append("DATABASE_URL has malformed percent-encoding in query")
    try:
        query = parse_qs(parsed.query, keep_blank_values=True, errors="strict")
    except UnicodeDecodeError:
        errors.append("DATABASE_URL has non-UTF-8 percent-encoding in query")
        query = parse_qs(parsed.query, keep_blank_values=True)
    if query.get("sslmode"):
        if len(query["sslmode"]) > 1:
            errors.append("DATABASE_URL must not contain duplicate sslmode parameters")
        result["sslmode"] = query["sslmode"][-1]
        if not result["sslmode"]:
            errors.append("DATABASE_URL sslmode must not be empty")
    return result


def db_policy_errors(env: dict[str, str]) -> list[str]:
    """Reference implementation of the ADR's database configuration contract.

    It validates resolution and shape only; it does not mint cloud tokens or test network
    connectivity. It is importable and side-effect-free so implementation tests in #116
    can reuse these outcomes.
    """
    errors: list[str] = []
    boolean_env(env, "PARTYLINE_LOCAL", errors)
    boolean_env(env, "PARTYLINE_AUTO_MIGRATE", errors, default=True)
    boolean_env(env, "PARTYLINE_DB_ALLOW_INSECURE_NONLOOPBACK", errors)

    raw_mode_present = "PARTYLINE_DB_AUTH" in env
    raw_mode = env.get("PARTYLINE_DB_AUTH", "").strip()
    if raw_mode_present and not raw_mode:
        errors.append("PARTYLINE_DB_AUTH is set but empty")
    raw_url = env.get("DATABASE_URL", "").strip()
    url_parts: dict[str, object] = {}
    if raw_url:
        url_parts = parse_database_url(raw_url, errors)
        discrete = [k for k in ("PGHOST", "PGPORT", "PGDATABASE", "PGUSER") if env.get(k)]
        if discrete:
            errors.append("DATABASE_URL is mutually exclusive with " + ", ".join(discrete))

    url_password = str(url_parts.get("password") or "")
    password_material = bool(env.get("PGPASSWORD") or url_password)
    if raw_mode:
        mode = raw_mode
        if mode not in VALID_DB_MODES:
            errors.append(f"unknown PARTYLINE_DB_AUTH value: {mode}")
    elif raw_mode_present:
        mode = ""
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
    if mode in {"gcp-iam", "azure-entra", "aws-rds-iam"} and password_material:
        errors.append(f"{mode} must not use static PGPASSWORD or a password embedded in DATABASE_URL")

    host = str(url_parts.get("host") or env.get("PGHOST", ""))
    port: int | None = None
    if raw_url:
        port = url_parts.get("port") if isinstance(url_parts.get("port"), int) else None
        if url_password and env.get("PGPASSWORD") and env["PGPASSWORD"] != url_password:
            errors.append("PGPASSWORD conflicts with the password embedded in DATABASE_URL")
        url_sslmode = str(url_parts.get("sslmode") or "")
        if url_sslmode and env.get("PGSSLMODE") and env["PGSSLMODE"] != url_sslmode:
            errors.append("PGSSLMODE conflicts with sslmode in DATABASE_URL")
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
        except ValueError:
            errors.append("PGPORT must be an integer")

    if port == 6432:
        errors.append("port 6432 is prohibited as an intentionally conservative transaction-pooler guardrail")
    lowered_host = host.lower()
    if "-pooler." in lowered_host:
        errors.append("Lakebase read_write_pooled_host is transaction-mode PgBouncer; use status.hosts.host")

    sslmode = env.get("PGSSLMODE") or str(url_parts.get("sslmode") or "") or "require"
    if sslmode not in VALID_SSLMODES:
        errors.append("PGSSLMODE has an invalid value")
    elif host and not loopback_host(host) and sslmode in {"disable", "allow", "prefer"}:
        if not truthy(env, "PARTYLINE_DB_ALLOW_INSECURE_NONLOOPBACK"):
            errors.append(
                "cleartext or opportunistic PostgreSQL transport off loopback requires "
                "PARTYLINE_DB_ALLOW_INSECURE_NONLOOPBACK"
            )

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
    examples = sorted(CLIENT_EXAMPLES.glob("*.json"))
    check("client examples present", len(examples) >= 20, f"{len(examples)} files")
    for path in examples:
        data = json.loads(path.read_text(encoding="utf-8"))
        errors = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
        is_valid = not errors
        want_valid = not path.stem.endswith("-negative")
        kind = "positive" if want_valid else "negative"
        detail = "valid" if is_valid else "; ".join(e.message for e in errors[:2])
        check(f"client schema {kind}: {path.stem}", is_valid == want_valid, detail)

    legacy = json.loads((CLIENT_EXAMPLES / "databricks-legacy.json").read_text(encoding="utf-8"))
    check(
        "backward compatibility: legacy config has databricksProfile and no auth block",
        "databricksProfile" in legacy and "auth" not in legacy,
    )
    documented = json.loads((CLIENT_EXAMPLES / "legacy-documented-keys.json").read_text(encoding="utf-8"))
    check(
        "backward compatibility: documented profile/teamsWebhookUrl/agent_id keys validate",
        not list(validator.iter_errors(documented)),
    )


def expected_error_detail(errors: list[str], expected: list[str]) -> tuple[bool, str]:
    joined = "; ".join(errors)
    missing = [needle for needle in expected if needle not in joined]
    if missing:
        return False, "missing expected error(s): " + " | ".join(missing) + "; got: " + joined
    return True, joined


def evaluate_policy_fixture(errors: list[str], want_valid: bool, expected: list[str]) -> tuple[bool, str]:
    """Evaluate one policy fixture and enforce precise negative expectations."""
    got_valid = not errors
    ok = got_valid == want_valid
    detail = "accepted" if got_valid else "; ".join(errors)
    if want_valid and expected:
        return False, "positive fixture must not declare expect_errors"
    if not want_valid:
        if not expected or any(not needle.strip() for needle in expected):
            return False, "negative fixture must declare non-empty expect_errors"
        if not got_valid:
            expected_ok, detail = expected_error_detail(errors, expected)
            ok = ok and expected_ok
        else:
            ok = False
            detail = "expected errors but fixture was accepted"
    return ok, detail


def validate_server_policy_fixtures() -> None:
    fixtures = sorted(SERVER_FIXTURES.glob("*.json"))
    check("server policy fixtures present", len(fixtures) >= 24, f"{len(fixtures)} files")
    for path in fixtures:
        fixture = json.loads(path.read_text(encoding="utf-8"))
        env = {str(k): str(v) for k, v in fixture.get("env", {}).items()}
        files = {str(k): str(v) for k, v in fixture.get("files", {}).items()}
        errors = server_policy_errors(env, files)
        want_valid = bool(fixture.get("expect_valid"))
        expected = [str(x) for x in fixture.get("expect_errors", [])]
        ok, detail = evaluate_policy_fixture(errors, want_valid, expected)
        kind = "positive" if want_valid else "negative"
        check(f"server startup policy {kind}: {path.stem}", ok, detail)


def validate_db_policy_fixtures() -> None:
    fixtures = sorted(DB_FIXTURES.glob("*.json"))
    check("database policy fixtures present", len(fixtures) >= 16, f"{len(fixtures)} files")
    for path in fixtures:
        fixture = json.loads(path.read_text(encoding="utf-8"))
        env = {str(k): str(v) for k, v in fixture.get("env", {}).items()}
        errors = db_policy_errors(env)
        want_valid = bool(fixture.get("expect_valid"))
        expected = [str(x) for x in fixture.get("expect_errors", [])]
        ok, detail = evaluate_policy_fixture(errors, want_valid, expected)
        kind = "positive" if want_valid else "negative"
        check(f"database startup policy {kind}: {path.stem}", ok, detail)


def validate_client_policy_fixtures() -> None:
    fixtures = sorted(CLIENT_POLICY_FIXTURES.glob("*.json"))
    check("client policy fixtures present", len(fixtures) >= 10, f"{len(fixtures)} files")
    for path in fixtures:
        fixture = json.loads(path.read_text(encoding="utf-8"))
        user = fixture.get("user", {})
        clone = fixture.get("clone", {})
        if not isinstance(user, dict) or not isinstance(clone, dict):
            check(f"client runtime policy fixture shape: {path.stem}", False, "user/clone must be objects")
            continue
        env = {str(k): str(v) for k, v in fixture.get("env", {}).items()}
        files = {str(k): str(v) for k, v in fixture.get("files", {}).items()}
        errors = client_policy_errors(user, clone, env, url_explicit=bool(fixture.get("urlExplicit")), files=files)
        want_valid = bool(fixture.get("expect_valid"))
        expected = [str(x) for x in fixture.get("expect_errors", [])]
        ok, detail = evaluate_policy_fixture(errors, want_valid, expected)
        kind = "positive" if want_valid else "negative"
        check(f"client runtime policy {kind}: {path.stem}", ok, detail)
        if "expect_profile" in fixture:
            actual_profile = effective_databricks_profile(user, clone)
            check(
                f"client runtime profile precedence: {path.stem}",
                actual_profile == fixture["expect_profile"],
                f"got {actual_profile!r}, want {fixture['expect_profile']!r}",
            )

    check(
        "ambient PARTYLINE_TOKEN compatibility rule is executable",
        ambient_partyline_token_is_usable("databricks", False, "")
        and ambient_partyline_token_is_usable("bearer", True, "PARTYLINE_TOKEN")
        and not ambient_partyline_token_is_usable("gcloud", True, "")
        and not ambient_partyline_token_is_usable("databricks", True, "")
        and not ambient_partyline_token_is_usable("bearer", True, ""),
    )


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
        "AWS ALB verifier": "aws-alb",
        "Azure EasyAuth verifier": "azure-easyauth",
        "authorization principal contract": "PARTYLINE_AUTHZ_ALLOWED_PRINCIPALS",
        "trusted-agent model": "fleet-trusted",
        "database auth contract": "PARTYLINE_DB_AUTH",
        "database URL contract": "DATABASE_URL",
        "client legacy profile compatibility": "databricksProfile",
        "client cleartext acknowledgement": "allowCleartext",
        "forwarded-header spoofing discussion": "X-Forwarded",
        "trusted proxy CIDR boundary": "PARTYLINE_TRUSTED_PROXY_CIDRS",
        "SSE heartbeat contract": "PARTYLINE_SSE_HEARTBEAT_SECONDS",
        "SSE maximum connection contract": "PARTYLINE_SSE_MAX_CONNECTION_SECONDS",
        "Cloud Run revision-drain rollout contract": "deletes those no-traffic revisions",
        "Cloud Run traffic tag cleanup contract": "traffic tags on superseded revisions",
        "MCP session replacement contract": "reinitializes the MCP session",
        "expand/contract migration contract": "expand/contract",
        "production dump/restore cutover": "dump/restore",
        "Lakebase pooled-host prohibition": "read_write_pooled_host",
        "Cloud SQL managed pooling prohibition": "Managed Connection Pooling",
        "sequence grants": "ON ALL SEQUENCES",
        "partyline schema grant precision": "IN SCHEMA partyline",
        "migration compatibility isolation": "isolated copy/restored database",
        "OIDC discovery issuer validation": "discovered metadata's",
        "webhook disabled fail-closed contract": "returns 404",
        "webhook bounded-payload contract": "25 MiB",
        "explicit update-mask deployment rule": "update mask",
        "ALB header expiry contract": "header `exp`",
        "IAP programmatic audience contract": "programmatic_clients",
        "IAP serverless authorization boundary": "X-Serverless-Authorization",
        "OIDC algorithm allowlist": "alg=none",
        "SIGTERM stream-cancellation ordering": "lifespan cleanup",
        "cross-file client merge invariant": "cross-file",
        "Cloud SQL IAM database username constraint": "at most 63 characters",
        "client token refresh-margin contract": "PARTYLINE_AUTH_TOKEN_REFRESH_MARGIN_SECONDS",
        "ambient token compatibility contract": "not a universal override",
        "CSRF ambient edge-auth contract": "Sec-Fetch-Site",
        "Cognito machine-token precision": "ordinary Cognito client-credentials tokens",
        "Cloud SQL least-privilege login scope": "sqlservice.login",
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


def main() -> int:
    validate_client_schema()
    validate_client_policy_fixtures()
    validate_server_policy_fixtures()
    validate_db_policy_fixtures()
    validate_adr_content()
    print(f"{'PASS' if not failed else 'FAIL'}  multi-host ADR validation summary ({failed} failures)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
