"""Idempotent provisioning of Partyline serverless cost attribution.

Ensures three things, in order:

1. the account-level serverless budget/usage policy named ``partyline`` exists and
   carries partyline-first billing tags;
2. the principals that run Partyline workloads can USE that policy (otherwise an
   attached policy never becomes effective and its tags never reach billing);
3. the Lakebase project carries the same direct custom tags plus the policy id.

``deploy.sh`` runs this before ``databricks bundle deploy`` and passes the printed
policy id into the bundle, which attaches it to the app and jobs declaratively. The
script is safe to re-run; the policy id is printed as the LAST stdout line so the
deploy script can capture it.

The budget-policy API is account-scoped. The workspace profile used for deployment
authenticates to a workspace, not to the account host, so this script discovers an
account profile in ~/.databrickscfg whose account_id matches the workspace profile.
Override with PARTYLINE_ACCOUNT_PROFILE (or DATABRICKS_ACCOUNT_PROFILE) when needed.
"""

from __future__ import annotations

import configparser
import json
import os
import pathlib
import subprocess
import sys
import time
from typing import Iterable

POLICY_NAME = os.getenv("PARTYLINE_BUDGET_POLICY_NAME", "partyline")
PRODUCT_VERSION = os.getenv("PARTYLINE_PRODUCT_VERSION", "0.0.0")
DEFAULT_ENDPOINT = "projects/partyline/branches/production/endpoints/primary"
APP_NAME = os.getenv("APP_NAME", "mcp-covasant-partyline")

# Keep this deliberately small: one stable billing dimension. The resource type and
# resource id are already present in usage_metadata, so a per-component policy would
# only multiply account-level policy objects without adding information.
POLICY_TAGS = {
    "party_product": "partyline",
}

BUDGET_POLICY_USER_ROLE = "roles/budgetPolicy.user"


def sdk_product_kwargs() -> dict[str, str]:
    """User-agent attribution for every SDK control-plane call made by this tooling."""
    return {"product": "partyline", "product_version": PRODUCT_VERSION}


def cli_token(profile: str) -> str:
    """Mint a token with the CLI using an explicit profile.

    The SDK's own databricks-cli auth sometimes times out while detecting the CLI
    version, then retries token minting by host. This machine has many profiles for
    the same workspace, so that fallback fails with "multiple profiles match". Calling
    the CLI directly keeps the profile explicit and makes these short-lived scripts
    deterministic. Request/control-plane attribution still comes from product= below.
    """
    proc = subprocess.run(
        ["databricks", "auth", "token", "-p", profile, "-o", "json"],
        check=False,
        capture_output=True,
        text=True,
        timeout=45,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"databricks auth token -p {profile} failed: {proc.stderr.strip()}")
    return json.loads(proc.stdout)["access_token"]


def profile_host(profile: str, *, config_path: pathlib.Path | None = None) -> tuple[str, str]:
    cfg = configparser.ConfigParser()
    cfg.read(config_path or pathlib.Path.home() / ".databrickscfg")
    if not cfg.has_section(profile):
        raise RuntimeError(f"profile {profile!r} not found in ~/.databrickscfg")
    return cfg.get(profile, "host"), cfg.get(profile, "account_id", fallback="")


def sdk_config(host: str, token: str, account_id: str):
    """Databricks SDK Config with explicit token auth, attribution, and bounded retries."""
    from databricks.sdk.core import Config
    from databricks.sdk.credentials_provider import pat_auth

    # RESOURCE_EXHAUSTED (notably the account policy quota) is retried by the SDK.
    # Cap that retry so a hard account-capacity blocker fails loudly in seconds
    # instead of looking like a hung deployment. The public client constructors do
    # not expose these Config fields, so construct Config explicitly. pat_auth is
    # important: DATABRICKS_CONFIG_PROFILE is set to the workspace profile during
    # deploys and otherwise contaminates even token-authenticated account clients.
    return Config(
        host=host,
        token=token,
        account_id=account_id,
        credentials_strategy=pat_auth,
        product="partyline",
        product_version=PRODUCT_VERSION,
        http_timeout_seconds=60,
        retry_timeout_seconds=30,
    )


def execute_sql_statement(w, warehouse_id: str, statement: str, *, timeout_seconds: int = 120):
    """Execute a SQL statement and wait through warehouse startup/queueing.

    The Statement Execution API returns PENDING/RUNNING when its initial wait window
    expires; treating that response as an empty result makes cost reports and billing
    validators silently false-negative. Poll to completion, cancel on timeout, and
    raise the warehouse error state rather than hiding it.
    """
    from databricks.sdk.service.sql import StatementState

    resp = w.statement_execution.execute_statement(
        warehouse_id=warehouse_id,
        statement=statement,
        wait_timeout="10s",
    )
    deadline = time.monotonic() + timeout_seconds
    running = {StatementState.PENDING, StatementState.RUNNING}
    while resp.status.state in running:
        if time.monotonic() >= deadline:
            try:
                w.statement_execution.cancel_execution(resp.statement_id)
            except Exception:
                pass
            raise TimeoutError(f"SQL statement {resp.statement_id} did not finish within {timeout_seconds}s")
        time.sleep(2)
        resp = w.statement_execution.get_statement(resp.statement_id)
    if resp.status.state != StatementState.SUCCEEDED:
        detail = getattr(resp.status, "error", None) or resp.status.state
        raise RuntimeError(f"SQL statement {resp.statement_id} did not succeed: {detail}")
    return resp


def _tags_in(pairs: Iterable) -> dict[str, str]:
    return {str(t.key): str(t.value) for t in (pairs or [])}


def _policy_tag_objects(tags: dict[str, str]):
    from databricks.sdk.service.compute import CustomPolicyTag

    return [CustomPolicyTag(key=k, value=v) for k, v in sorted(tags.items())]


def _project_tag_objects(tags: dict[str, str]):
    from databricks.sdk.service.postgres import ProjectCustomTag

    return [ProjectCustomTag(key=k, value=v) for k, v in sorted(tags.items())]


def find_account_profile(
    account_id: str,
    *,
    config_path: pathlib.Path | None = None,
    explicit: str | None = None,
) -> str:
    """Return the ~/.databrickscfg profile for the account host owning ``account_id``.

    Workspace profiles cannot drive the account OAuth endpoint directly here: a
    workspace OAuth token is rejected by accounts.azuredatabricks.net with "Unable to
    load OAuth Config". The account profile is therefore a deploy prerequisite, just
    like the workspace profile. ``explicit`` wins when supplied.
    """
    path = config_path or pathlib.Path.home() / ".databrickscfg"
    cfg = configparser.ConfigParser()
    cfg.read(path)

    def valid(profile: str) -> bool:
        host = cfg.get(profile, "host", fallback="")
        acct = cfg.get(profile, "account_id", fallback="")
        return "accounts." in host and acct == account_id

    if explicit:
        if cfg.has_section(explicit) and valid(explicit):
            return explicit
        raise RuntimeError(
            f"account profile {explicit!r} is missing from {path} or does not target account {account_id}"
        )

    matches = sorted(s for s in cfg.sections() if valid(s))
    if not matches:
        raise RuntimeError(
            f"no account profile for account {account_id} found in {path}; set PARTYLINE_ACCOUNT_PROFILE "
            "to a profile whose host is the Databricks account console"
        )
    return matches[0]


def ensure_budget_policy(account, name: str, tags: dict[str, str]) -> str:
    """Create or update the account budget policy; return its id."""
    from databricks.sdk.service.billing import BudgetPolicy, Filter

    existing = None
    for policy in account.budget_policy.list(filter_by=Filter(policy_name=name), page_size=100):
        if policy.policy_name == name:
            existing = policy
            break

    desired = _policy_tag_objects(tags)
    if existing and _tags_in(existing.custom_tags) == tags:
        print(f"[ok] budget policy {name} exists with partyline tags ({existing.policy_id})", file=sys.stderr)
        return existing.policy_id

    if existing:
        print(f"[~] updating budget policy {name} tags ({existing.policy_id})", file=sys.stderr)
        # Send a clean mutable-policy body rather than deep-copying the GET response:
        # the path already carries policy_id, and response-only fields should not be
        # round-tripped into a replacement-style update. Preserve workspace bindings.
        replacement = BudgetPolicy(
            policy_name=name,
            custom_tags=desired,
            binding_workspace_ids=getattr(existing, "binding_workspace_ids", None),
        )
        account.budget_policy.update(policy_id=existing.policy_id, policy=replacement)
        return existing.policy_id

    print(f"[+] creating budget policy {name}", file=sys.stderr)
    created = account.budget_policy.create(policy=BudgetPolicy(policy_name=name, custom_tags=desired))
    policy_id = getattr(created, "policy_id", None)
    if not policy_id:
        raise RuntimeError("budget_policy.create returned no policy_id")
    return policy_id


def merge_grant(grant_rules, role: str, principal: str):
    """Return grant rules with ``principal`` added to ``role``, or None if already present."""
    from databricks.sdk.service.iam import GrantRule

    merged = []
    role_seen = False
    for rule in grant_rules or []:
        principals = list(rule.principals or [])
        if rule.role == role:
            role_seen = True
            if principal in principals:
                return None
            principals.append(principal)
        merged.append(GrantRule(role=rule.role, principals=principals))
    if not role_seen:
        merged.append(GrantRule(role=role, principals=[principal]))
    return merged


def ensure_policy_users(account, policy_id: str, principals: Iterable[str]) -> None:
    """Grant budgetPolicy.user to each principal, preserving every pre-existing grant."""
    from databricks.sdk.service.iam import RuleSetUpdateRequest

    principals = sorted(set(p for p in principals if p))
    if not principals:
        print("[!] no runtime principals resolved; skipping budget-policy grants", file=sys.stderr)
        return

    name = f"accounts/{account.config.account_id}/budgetPolicies/{policy_id}/ruleSets/default"
    rule_set = account.access_control.get_rule_set(name=name, etag="")
    grant_rules = list(rule_set.grant_rules or [])
    changed = False
    for principal in principals:
        merged = merge_grant(grant_rules, BUDGET_POLICY_USER_ROLE, principal)
        if merged is not None:
            grant_rules = merged
            changed = True
    if not changed:
        print(f"[ok] budget policy grants already cover {len(principals)} principal(s)", file=sys.stderr)
        return
    account.access_control.update_rule_set(
        name=name,
        rule_set=RuleSetUpdateRequest(name=name, grant_rules=grant_rules, etag=rule_set.etag),
    )
    print(f"[ok] granted budgetPolicy.user to {', '.join(principals)}", file=sys.stderr)


def runtime_principals(w, app_name: str, example_sp_app_id: str | None = None) -> list[str]:
    """Principals that run Partyline workloads and therefore need policy USE."""
    principals = []
    me = w.current_user.me()
    if getattr(me, "user_name", None):
        principals.append(f"users/{me.user_name}")
    try:
        app_sp = w.apps.get(name=app_name).service_principal_client_id
    except Exception as exc:
        # First-ever deploy: the app (and its SP) does not exist until the bundle creates it.
        # deploy.sh reruns this script after deployment to fill this grant in.
        print(f"[!] app SP unresolved for {app_name}; skipping that grant for now: {exc}", file=sys.stderr)
    else:
        if app_sp:
            principals.append(f"servicePrincipals/{app_sp}")
    if example_sp_app_id:
        principals.append(f"servicePrincipals/{example_sp_app_id}")
    return sorted(set(principals))


def project_name_from_endpoint(endpoint_name: str) -> str:
    parts = endpoint_name.split("/")
    if len(parts) != 6 or parts[0] != "projects" or parts[2] != "branches" or parts[4] != "endpoints":
        raise ValueError(f"ENDPOINT_NAME is not a full endpoint resource name: {endpoint_name!r}")
    return "/".join(parts[:2])


def bundle_job_name(base: str, user_name: str) -> str:
    """The development-mode bundle job name for ``base`` owned by ``user_name``."""
    local = "".join(ch if ch.isalnum() else "_" for ch in (user_name or "").split("@")[0])
    return f"[dev {local}] {base}" if local else base


def job_name_matches(name: str, base: str, user_name: str) -> bool:
    return name == base or name == bundle_job_name(base, user_name)


def check_app_policy(w, app_name: str, policy_id: str) -> str:
    """Read-only app attachment check.

    Do NOT patch the app here: the Apps update API is full-resource replacement in
    practice — a minimal ``App(name, budget_policy_id=...)`` body erased this app's
    Lakebase/secret resource bindings during live validation (2026-12-20). The bundle
    is the only safe writer because it sends the complete desired resource config.
    """
    try:
        current = w.apps.get(name=app_name)
    except Exception as exc:
        print(f"[!] app {app_name} not found/readable; bundle deploy will create it: {exc}", file=sys.stderr)
        return "missing"
    if getattr(current, "effective_budget_policy_id", None) == policy_id:
        print(f"[ok] app {app_name} effective budget policy is {policy_id}", file=sys.stderr)
        return "attached"
    print(
        f"[!] app {app_name} is not attached to {policy_id}; bundle deploy must reconcile it declaratively",
        file=sys.stderr,
    )
    return "drift"


JOB_ACTIVITIES = {
    "partyline_example_progress": "partyline_example",
    "partyline_retention": "partyline_retention",
}


def desired_job_tags(base: str, current: dict[str, str] | None = None) -> dict[str, str]:
    """Party-prefixed job metadata tags, preserving unrelated pre-existing keys.

    The legacy ``product``/``activity`` keys predate the strict taxonomy. Remove those
    two generic aliases when reconciling, but do not discard unrelated operator tags.
    """
    tags = dict(current or {})
    tags.pop("product", None)
    tags.pop("activity", None)
    tags["party_product"] = "partyline"
    tags["party_activity"] = JOB_ACTIVITIES[base]
    return tags


def update_job_cost_attribution(w, job_id: int, updates: dict, current_tags: dict[str, str]) -> None:
    """Apply job attribution updates, replacing tag keys that Jobs update would otherwise merge.

    Jobs ``update`` treats map entries as a merge: sending ``tags`` without the legacy
    keys does not delete them. Tag reconciliation therefore removes the top-level tags
    field first, then writes the desired complete map in the same operation as any other
    attribution field. If the rewrite fails, best-effort restore the original tags rather
    than leaving the job untagged.
    """
    from databricks.sdk.service.jobs import JobSettings

    if "tags" not in updates:
        w.jobs.update(job_id=job_id, new_settings=JobSettings(**updates))
        return

    desired_tags = dict(updates["tags"])
    other_updates = {k: v for k, v in updates.items() if k != "tags"}
    removed = False
    try:
        w.jobs.update(job_id=job_id, fields_to_remove=["tags"])
        removed = True
        w.jobs.update(job_id=job_id, new_settings=JobSettings(tags=desired_tags, **other_updates))
    except Exception:
        if removed:
            try:
                w.jobs.update(job_id=job_id, new_settings=JobSettings(tags=dict(current_tags)))
            except Exception as restore_exc:
                print(f"[!] failed to restore original tags on job {job_id}: {restore_exc}", file=sys.stderr)
        raise


def ensure_job_policies(w, user_name: str, policy_id: str, base_names=("partyline_example_progress", "partyline_retention")) -> None:
    """Attach the policy and strict party-prefixed tags to existing bundle job copies."""

    wanted = {base: False for base in base_names}
    for job in w.jobs.list(expand_tasks=False):
        settings = job.settings
        name = getattr(settings, "name", "") if settings else ""
        for base in base_names:
            if not job_name_matches(name, base, user_name):
                continue
            wanted[base] = True
            current_tags = dict(getattr(settings, "tags", None) or {})
            tags = desired_job_tags(base, current_tags)
            policy_ok = (
                getattr(settings, "budget_policy_id", None) == policy_id
                or getattr(job, "effective_budget_policy_id", None) == policy_id
            )
            tags_ok = current_tags == tags
            if policy_ok and tags_ok:
                print(f"[ok] job {name} already attached to {policy_id} with partyline tags", file=sys.stderr)
                continue
            updates = {}
            if not policy_ok:
                updates["budget_policy_id"] = policy_id
            if not tags_ok:
                updates["tags"] = tags
            update_job_cost_attribution(w, job.job_id, updates, current_tags)
            print(f"[ok] reconciled job {name} ({job.job_id}) cost attribution: {sorted(updates)}", file=sys.stderr)
    missing = [base for base, seen in wanted.items() if not seen]
    if missing:
        print(f"[!] jobs not present yet; bundle deploy will create them: {', '.join(missing)}", file=sys.stderr)


def desired_project_tags(
    current: dict[str, str] | None = None, required: dict[str, str] | None = None
) -> dict[str, str]:
    """Project billing tags, preserving unrelated operator metadata.

    As with job metadata, generic pre-taxonomy ``product``/``activity`` aliases are
    removed; unrelated keys are not ours to delete.
    """
    tags = dict(current or {})
    tags.pop("product", None)
    tags.pop("activity", None)
    tags.update(required or POLICY_TAGS)
    return tags


def ensure_project_attribution(w, project_name: str, policy_id: str, tags: dict[str, str]) -> None:
    """Attach direct custom tags and the budget policy to the Lakebase project."""
    from databricks.sdk.service import postgres as pg

    project = w.postgres.get_project(name=project_name)
    spec = project.spec
    current_tags = _tags_in(getattr(spec, "custom_tags", None))
    desired_tags = desired_project_tags(current_tags, tags)
    current_policy = getattr(spec, "budget_policy_id", None)
    if current_tags == desired_tags and current_policy == policy_id:
        print(f"[ok] Lakebase project {project_name} attribution matches", file=sys.stderr)
        return

    mask = pg.FieldMask()
    mask.paths = ["spec.custom_tags", "spec.budget_policy_id"]
    updated = pg.Project(
        spec=pg.ProjectSpec(
            custom_tags=_project_tag_objects(desired_tags),
            budget_policy_id=policy_id,
        )
    )
    print(f"[~] reconciling Lakebase project {project_name} attribution", file=sys.stderr)
    operation = w.postgres.update_project(name=project_name, project=updated, update_mask=mask)
    wait = getattr(operation, "wait", None)
    if callable(wait):
        wait()


def main() -> None:
    endpoint_name = os.getenv("ENDPOINT_NAME", DEFAULT_ENDPOINT)
    project_name = project_name_from_endpoint(endpoint_name)
    example_sp_app_id = os.getenv("PARTYLINE_SP_APP_ID") or None

    from databricks.sdk import AccountClient, WorkspaceClient

    workspace_profile = os.getenv("DATABRICKS_CONFIG_PROFILE")
    if not workspace_profile:
        raise RuntimeError("DATABRICKS_CONFIG_PROFILE is required so the intended workspace is explicit")
    workspace_host, account_id = profile_host(workspace_profile)
    if not account_id:
        raise RuntimeError(f"workspace profile {workspace_profile!r} does not expose account_id")
    w = WorkspaceClient(config=sdk_config(workspace_host, cli_token(workspace_profile), account_id))
    account_profile = find_account_profile(
        account_id,
        explicit=os.getenv("PARTYLINE_ACCOUNT_PROFILE") or os.getenv("DATABRICKS_ACCOUNT_PROFILE"),
    )
    account_host, _ = profile_host(account_profile)
    account = AccountClient(config=sdk_config(account_host, cli_token(account_profile), account_id))
    print(f"[ok] using account profile {account_profile} for account {account_id}", file=sys.stderr)

    policy_id = ensure_budget_policy(account, POLICY_NAME, POLICY_TAGS)
    principals = runtime_principals(w, APP_NAME, example_sp_app_id)
    ensure_policy_users(account, policy_id, principals)
    ensure_project_attribution(w, project_name, policy_id, POLICY_TAGS)
    user_name = next((p.split("/", 1)[1] for p in principals if p.startswith("users/")), "")
    require_app_attachment = bool(os.getenv("PARTYLINE_REQUIRE_APP_ATTACHMENT"))
    app_state = "missing"
    # Effective-policy resolution can lag the bundle deploy by a few seconds on a
    # first-ever app. Only the authoritative post-deploy run waits; the pre-deploy
    # provisioning pass deliberately remains a single best-effort read.
    for attempt in range(6 if require_app_attachment else 1):
        app_state = check_app_policy(w, APP_NAME, policy_id)
        if app_state == "attached" or not require_app_attachment:
            break
        if attempt < 5:
            print("[~] waiting for app effective budget policy to reconcile", file=sys.stderr)
            time.sleep(5)
    if require_app_attachment and app_state != "attached":
        raise RuntimeError(f"app {APP_NAME} is not attached to the partyline budget policy ({app_state})")
    ensure_job_policies(w, user_name, policy_id)

    # LAST stdout line = policy id (deploy.sh captures it into the bundle variable).
    print(policy_id)


if __name__ == "__main__":
    main()
