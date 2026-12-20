"""Validate Partyline Databricks cost attribution on a deployed target.

Positive cases prove the partyline budget/usage policy exists and is the effective
policy on the app, jobs, and Lakebase project; negative cases prove the old state
(inheriting the shared aura-platform policy / carrying Aura or empty tags) is gone.
Every check prints PASS/FAIL; the process exits non-zero on any failure.

Usage:
  python scripts/validate_cost_attribution.py --profile dev-eastus2 \
    --policy-id fca6de5d-0fc4-3a98-b098-d77a7207b4fc

Optional billing-row confirmation (use after enough time for usage ingestion):
  python scripts/validate_cost_attribution.py --profile dev-eastus2 --policy-id <id> \
    --warehouse-id <wh> --billing-since 2026-12-20T14:40:00Z
"""

from __future__ import annotations

import argparse
import importlib.util
import pathlib
import sys
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("provision_cost_attribution", ROOT / "scripts" / "provision_cost_attribution.py")
cost = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cost)

LEGACY_PLATFORM_POLICY = "71a0652c-b355-3785-bf4d-90b2eaa7b991"
APP_NAME = "mcp-covasant-partyline"
JOB_BASE_NAMES = ("partyline_example_progress", "partyline_retention")

results: list[tuple[bool, str, str]] = []


def record(ok: bool, polarity: str, label: str, detail: str = "") -> None:
    results.append((ok, polarity, label, detail))
    print(f"{'PASS' if ok else 'FAIL'} {polarity}: {label}{(' — ' + detail) if detail else ''}")


def tags_in(pairs) -> dict[str, str]:
    return {str(t.key): str(t.value) for t in (pairs or [])}


def http_status(url: str, token: str) -> int:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", default="dev-eastus2")
    parser.add_argument("--policy-id", required=True)
    parser.add_argument("--endpoint", default=cost.DEFAULT_ENDPOINT)
    parser.add_argument("--example-sp-display-name", default="covasant-partyline-example-job")
    parser.add_argument("--warehouse-id", default="")
    parser.add_argument("--billing-since", default="", help="optional UTC timestamp/date for billing-row confirmation")
    args = parser.parse_args()

    from databricks.sdk import AccountClient, WorkspaceClient

    workspace_host, account_id = cost.profile_host(args.profile)
    workspace_token = cost.cli_token(args.profile)
    w = WorkspaceClient(config=cost.sdk_config(workspace_host, workspace_token, account_id))
    account_profile = cost.find_account_profile(account_id)
    account_host, _ = cost.profile_host(account_profile)
    account = AccountClient(config=cost.sdk_config(account_host, cost.cli_token(account_profile), account_id))

    # Positive 1: the dedicated policy exists and carries only the strict party-prefixed tag.
    try:
        policy = account.budget_policy.get(policy_id=args.policy_id)
        tags = tags_in(policy.custom_tags)
        record(
            policy.policy_name == cost.POLICY_NAME and tags == cost.POLICY_TAGS,
            "positive",
            "dedicated partyline policy exists with party-prefixed billing tag",
            f"name={policy.policy_name} tags={tags}",
        )
        record(
            not any(k.startswith("aura_") for k in tags),
            "negative",
            "partyline policy does not carry Aura tenant/project tags",
            f"tags={tags}",
        )
    except Exception as exc:
        record(False, "positive", "dedicated partyline policy exists", f"{type(exc).__name__}: {exc}")
        policy = None

    # Positive 2: runtime principals can USE the policy. Effective-policy checks below
    # make this mostly redundant, but a direct grant check catches a future fallback
    # before it silently reverts cost attribution to the shared default.
    try:
        me = w.current_user.me().user_name
        app_sp = w.apps.get(name=APP_NAME).service_principal_client_id
        rs_name = f"accounts/{account_id}/budgetPolicies/{args.policy_id}/ruleSets/default"
        rule_set = account.access_control.get_rule_set(name=rs_name, etag="")
        grants = {
            principal
            for rule in (rule_set.grant_rules or [])
            if rule.role == "roles/budgetPolicy.user"
            for principal in (rule.principals or [])
        }
        wanted = {f"users/{me}", f"servicePrincipals/{app_sp}"}
        example_hits = list(w.service_principals.list(filter=f'displayName eq "{args.example_sp_display_name}"'))
        example_app_id = getattr(example_hits[0], "application_id", None) if example_hits else None
        record(
            bool(example_app_id),
            "positive",
            "example-job service principal is provisioned",
            f"display_name={args.example_sp_display_name} application_id={example_app_id or 'not-found'}",
        )
        if example_app_id:
            wanted.add(f"servicePrincipals/{example_app_id}")
        record(
            wanted <= grants,
            "positive",
            "deploying user, app SP, and example-job SP can USE the partyline policy",
            f"missing={sorted(wanted - grants)} example_sp={example_app_id or 'not-found'}",
        )
    except Exception as exc:
        record(False, "positive", "budget policy USE grants can be read", f"{type(exc).__name__}: {exc}")

    # Positive/negative app state. Resource presence is a regression check for the
    # full-replacement Apps update incident: cost attachment must never drop bindings.
    try:
        app = w.apps.get(name=APP_NAME)
        effective = getattr(app, "effective_budget_policy_id", None)
        configured = getattr(app, "budget_policy_id", None)
        record(
            effective == args.policy_id and configured == args.policy_id,
            "positive",
            "app effective/configured budget policy is partyline",
            f"configured={configured} effective={effective}",
        )
        resource_names = sorted(r.name for r in (app.resources or []))
        record(
            "partyline_db" in resource_names and "github_webhook_secret" in resource_names,
            "positive",
            "app Lakebase/secret resource bindings remain present",
            f"resources={resource_names}",
        )
        record(
            effective != LEGACY_PLATFORM_POLICY,
            "negative",
            "app no longer inherits the shared aura-platform policy",
            f"effective={effective}",
        )
        status = http_status(app.url.rstrip("/") + "/api/agents", workspace_token)
        record(status == 200, "positive", "app REST smoke check returns HTTP 200", f"GET /api/agents -> {status}")
    except Exception as exc:
        record(False, "positive", "app attachment and health can be read", f"{type(exc).__name__}: {exc}")

    # Jobs: serverless job cost is currently near zero, but the attachment is part of
    # complete coverage and is cheap hygiene.
    me = w.current_user.me().user_name
    jobs = list(w.jobs.list(expand_tasks=False))
    for base in JOB_BASE_NAMES:
        matches = [j for j in jobs if cost.job_name_matches(getattr(j.settings, "name", ""), base, me)]
        if not matches:
            record(False, "positive", f"job {base} exists for this deployer")
            continue
        for job in matches:
            name = job.settings.name
            configured = getattr(job.settings, "budget_policy_id", None)
            effective = getattr(job, "effective_budget_policy_id", None)
            record(
                configured == args.policy_id and effective == args.policy_id,
                "positive",
                f"job {name} effective/configured budget policy is partyline",
                f"configured={configured} effective={effective}",
            )
            record(
                effective != LEGACY_PLATFORM_POLICY,
                "negative",
                f"job {name} no longer inherits aura-platform",
                f"effective={effective}",
            )
            tags = dict(getattr(job.settings, "tags", None) or {})
            expected_activity = cost.JOB_ACTIVITIES[base]
            record(
                tags.get("party_product") == "partyline" and tags.get("party_activity") == expected_activity,
                "positive",
                f"job {name} carries strict party-prefixed metadata tags",
                f"tags={tags}",
            )
            record(
                "product" not in tags and "activity" not in tags,
                "negative",
                f"job {name} no longer carries generic product/activity tag keys",
                f"tags={tags}",
            )

    # Lakebase project: direct custom tags are the project-level billing channel;
    # the policy attachment is the usage-policy channel.
    project_name = cost.project_name_from_endpoint(args.endpoint)
    try:
        project = w.postgres.get_project(name=project_name)
        spec_tags = tags_in(getattr(project.spec, "custom_tags", None))
        status_tags = tags_in(getattr(project.status, "custom_tags", None))
        spec_policy = getattr(project.spec, "budget_policy_id", None)
        status_policy = getattr(project.status, "budget_policy_id", None)
        record(
            spec_tags.get("party_product") == "partyline" and status_tags.get("party_product") == "partyline",
            "positive",
            "Lakebase project spec/status carry party_product=partyline",
            f"spec={spec_tags} status={status_tags}",
        )
        record(
            spec_policy == args.policy_id and status_policy == args.policy_id,
            "positive",
            "Lakebase project spec/status budget policy is partyline",
            f"spec={spec_policy} status={status_policy}",
        )
        record(
            bool(spec_tags) and not any(k.startswith("aura_") for k in spec_tags),
            "negative",
            "Lakebase project is not empty-tagged or Aura-tagged",
            f"spec={spec_tags}",
        )
        record(
            status_policy != LEGACY_PLATFORM_POLICY,
            "negative",
            "Lakebase project no longer inherits aura-platform",
            f"status={status_policy}",
        )
        record(
            "product" not in spec_tags and "activity" not in spec_tags,
            "negative",
            "Lakebase project no longer carries generic product/activity tag keys",
            f"spec={spec_tags}",
        )
    except Exception as exc:
        record(False, "positive", "Lakebase project attribution can be read", f"{type(exc).__name__}: {exc}")

    # Optional billing confirmation. Not required by default because billing ingestion
    # lags and tags apply only to usage started after attachment.
    if args.billing_since:
        if not args.warehouse_id:
            record(False, "positive", "billing confirmation requires --warehouse-id")
        else:
            since = args.billing_since.replace("'", "''")
            pid = args.policy_id.replace("'", "''")
            workspace_id = int(w.get_workspace_id())
            sql = f"""
SELECT
  count(*) AS policy_rows,
  sum(case when custom_tags['party_product'] = 'partyline' then 1 else 0 end) AS tagged_rows,
  max(usage_date)
FROM system.billing.usage
WHERE workspace_id = {workspace_id}
  AND COALESCE(usage_metadata.usage_policy_id, usage_metadata.budget_policy_id, '') = '{pid}'
  AND usage_start_time >= '{since}'
"""
            try:
                resp = cost.execute_sql_statement(w, args.warehouse_id, sql)
                row = resp.result.data_array[0] if resp.result and resp.result.data_array else ["0", "0", None]
                count = int(row[0] or 0)
                tagged = int(row[1] or 0)
                detail = f"rows={count} tagged_rows={tagged} max_date={row[2]} workspace={workspace_id}"
                record(count > 0, "positive", "billing rows carry the partyline usage policy id", detail)
                record(count > 0 and tagged == count, "positive", "those billing rows carry party_product=partyline custom tags", detail)
            except Exception as exc:
                record(False, "positive", "billing rows can be queried", f"{type(exc).__name__}: {exc}")
    else:
        print("SKIP billing-row confirmation: pass --billing-since and --warehouse-id after usage ingestion lag")

    failures = [r for r in results if not r[0]]
    print(f"SUMMARY: {len(results) - len(failures)} passed, {len(failures)} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
