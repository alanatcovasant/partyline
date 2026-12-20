"""Partyline serverless billing-attribution wiring.

The important invariant is not just that jobs carry metadata tags: serverless
billing rows only inherit tags from an attached account budget/usage policy.
These tests pin the policy taxonomy, the preserving grant merge, and the bundle
plumbing that attaches the policy to the app and jobs.
"""

import ast
import configparser
import importlib.util
import pathlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import yaml
from databricks.sdk.service.iam import GrantRule

ROOT = pathlib.Path(__file__).resolve().parent.parent
_P = ROOT / "scripts" / "provision_cost_attribution.py"
_s = importlib.util.spec_from_file_location("provision_cost_attribution", _P)
m = importlib.util.module_from_spec(_s)
_s.loader.exec_module(m)

_R = ROOT / "scripts" / "report_partyline_costs.py"
_rs = importlib.util.spec_from_file_location("report_partyline_costs", _R)
report = importlib.util.module_from_spec(_rs)
_rs.loader.exec_module(report)


def test_policy_taxonomy_is_partyline_first():
    assert m.POLICY_NAME == "partyline"
    assert m.POLICY_TAGS == {"party_product": "partyline"}
    assert all(k.startswith("party") and v.startswith("party") for k, v in m.POLICY_TAGS.items())


def test_bundle_job_name_matches_dev_prefix_and_prod():
    assert m.bundle_job_name("partyline_retention", "alan.dennis@covasant.com") == "[dev alan_dennis] partyline_retention"
    assert m.job_name_matches("partyline_retention", "partyline_retention", "alan.dennis@covasant.com")
    assert m.job_name_matches("[dev alan_dennis] partyline_retention", "partyline_retention", "alan.dennis@covasant.com")
    assert not m.job_name_matches("[dev someone_else] partyline_retention", "partyline_retention", "alan.dennis@covasant.com")


def test_check_app_policy_is_read_only_and_reports_drift():
    current = MagicMock()
    current.effective_budget_policy_id = "old-policy"
    current.budget_policy_id = None
    w = MagicMock()
    w.apps.get.return_value = current

    assert m.check_app_policy(w, "mcp-covasant-partyline", "policy-1") == "drift"
    w.apps.update.assert_not_called()


def test_check_app_policy_recognizes_attached_app_without_update():
    current = MagicMock()
    current.effective_budget_policy_id = "policy-1"
    current.budget_policy_id = "policy-1"
    w = MagicMock()
    w.apps.get.return_value = current

    assert m.check_app_policy(w, "mcp-covasant-partyline", "policy-1") == "attached"
    w.apps.update.assert_not_called()


def test_no_apps_update_writer_exists_in_cost_provisioner():
    # Regression guard for the 2026-12-20 live incident: a minimal Apps update body
    # erased the Lakebase/secret resource bindings. The bundle is the only app writer.
    src = (ROOT / "scripts/provision_cost_attribution.py").read_text()
    assert "apps.update" not in src


def test_endpoint_project_name_parse_positive_and_negative():
    assert m.project_name_from_endpoint("projects/partyline/branches/production/endpoints/primary") == "projects/partyline"
    for bad in ("partyline", "projects/partyline/endpoints/primary"):
        try:
            m.project_name_from_endpoint(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected malformed endpoint name to fail: {bad}")


def test_find_account_profile_matches_workspace_account(tmp_path):
    cfg = configparser.ConfigParser()
    cfg["other"] = {"host": "https://accounts.azuredatabricks.net", "account_id": "wrong"}
    cfg["aura-account"] = {"host": "https://accounts.azuredatabricks.net", "account_id": "acct-1"}
    cfg["dev-eastus2"] = {"host": "https://adb.example.net", "account_id": "acct-1"}
    path = tmp_path / ".databrickscfg"
    with path.open("w") as fh:
        cfg.write(fh)

    assert m.find_account_profile("acct-1", config_path=path) == "aura-account"


def test_find_account_profile_rejects_workspace_only_config(tmp_path):
    cfg = configparser.ConfigParser()
    cfg["dev-eastus2"] = {"host": "https://adb.example.net", "account_id": "acct-1"}
    path = tmp_path / ".databrickscfg"
    with path.open("w") as fh:
        cfg.write(fh)

    try:
        m.find_account_profile("acct-1", config_path=path)
    except RuntimeError as exc:
        assert "no account profile" in str(exc)
    else:
        raise AssertionError("a workspace-only profile must not be accepted as an account profile")


def test_merge_grant_preserves_existing_roles_and_principals():
    existing = [
        GrantRule(role="roles/budgetPolicy.user", principals=["users/a@example.com"]),
        GrantRule(role="roles/budgetPolicy.manager", principals=["users/owner@example.com"]),
    ]
    merged = m.merge_grant(existing, m.BUDGET_POLICY_USER_ROLE, "servicePrincipals/sp-1")
    by_role = {r.role: r.principals for r in merged}
    assert by_role[m.BUDGET_POLICY_USER_ROLE] == ["users/a@example.com", "servicePrincipals/sp-1"]
    assert by_role["roles/budgetPolicy.manager"] == ["users/owner@example.com"]


def test_merge_grant_is_noop_when_principal_already_has_user_role():
    existing = [GrantRule(role=m.BUDGET_POLICY_USER_ROLE, principals=["users/a@example.com"])]
    assert m.merge_grant(existing, m.BUDGET_POLICY_USER_ROLE, "users/a@example.com") is None


def test_desired_job_tags_are_strictly_party_prefixed_and_preserve_unrelated_tags():
    tags = m.desired_job_tags("partyline_retention", {"product": "partyline", "activity": "partyline_retention", "owner": "alan"})
    assert tags == {"owner": "alan", "party_product": "partyline", "party_activity": "partyline_retention"}
    assert tags["owner"] == "alan"  # unrelated pre-existing operator metadata is preserved
    assert all(key.startswith("party") for key in ("party_product", "party_activity"))
    assert tags["party_product"].startswith("party") and tags["party_activity"].startswith("party")
    assert "product" not in tags and "activity" not in tags


def test_desired_project_tags_preserves_unrelated_keys_and_removes_legacy_aliases():
    tags = m.desired_project_tags({"product": "partyline", "activity": "database", "environment": "dev"})
    assert tags == {"environment": "dev", "party_product": "partyline"}
    assert "product" not in tags and "activity" not in tags


def test_job_tag_update_removes_merged_legacy_keys_then_writes_desired_map():
    w = MagicMock()
    desired = {"party_product": "partyline", "party_activity": "partyline_retention"}
    m.update_job_cost_attribution(w, 123, {"tags": desired, "budget_policy_id": "policy-1"}, {"product": "partyline"})

    assert w.jobs.update.call_count == 2
    first = w.jobs.update.call_args_list[0].kwargs
    second = w.jobs.update.call_args_list[1].kwargs
    assert first["fields_to_remove"] == ["tags"]
    assert second["new_settings"].tags == desired
    assert second["new_settings"].budget_policy_id == "policy-1"


def test_job_tag_update_restores_original_tags_when_rewrite_fails():
    w = MagicMock()
    original = {"product": "partyline", "activity": "retention"}
    desired = {"party_product": "partyline", "party_activity": "partyline_retention"}
    w.jobs.update.side_effect = [None, RuntimeError("rewrite failed"), None]

    try:
        m.update_job_cost_attribution(w, 123, {"tags": desired}, original)
    except RuntimeError:
        pass
    else:
        raise AssertionError("the rewrite failure must propagate")
    restore = w.jobs.update.call_args_list[2].kwargs
    assert restore["new_settings"].tags == original


def test_ensure_budget_policy_updates_tag_drift():
    existing = MagicMock()
    existing.policy_name = "partyline"
    existing.policy_id = "policy-1"
    existing.custom_tags = []
    account = MagicMock()
    account.budget_policy.list.return_value = [existing]

    assert m.ensure_budget_policy(account, "partyline", m.POLICY_TAGS) == "policy-1"
    account.budget_policy.update.assert_called_once()
    kwargs = account.budget_policy.update.call_args.kwargs
    assert kwargs["policy_id"] == "policy-1"
    assert {t.key: t.value for t in kwargs["policy"].custom_tags} == m.POLICY_TAGS
    account.budget_policy.create.assert_not_called()


def test_ensure_budget_policy_noops_when_tags_match():
    class Tag:
        def __init__(self, key, value):
            self.key = key
            self.value = value

    existing = MagicMock()
    existing.policy_name = "partyline"
    existing.policy_id = "policy-1"
    existing.custom_tags = [Tag(k, v) for k, v in m.POLICY_TAGS.items()]
    account = MagicMock()
    account.budget_policy.list.return_value = [existing]

    assert m.ensure_budget_policy(account, "partyline", m.POLICY_TAGS) == "policy-1"
    account.budget_policy.update.assert_not_called()
    account.budget_policy.create.assert_not_called()


def test_sdk_config_forces_partyline_user_agent_and_bounded_retries():
    cfg = m.sdk_config("https://accounts.azuredatabricks.net", "fake-token", "acct")
    assert cfg.auth_type == "pat"
    assert cfg.retry_timeout_seconds == 30
    assert cfg.http_timeout_seconds == 60
    assert cfg.user_agent.startswith("partyline/")


def test_execute_sql_statement_polls_pending_instead_of_returning_empty():
    from databricks.sdk.service.sql import StatementState

    def response(state):
        return SimpleNamespace(status=SimpleNamespace(state=state, error=None), statement_id="stmt-1")

    w = MagicMock()
    w.statement_execution.execute_statement.return_value = response(StatementState.PENDING)
    w.statement_execution.get_statement.side_effect = [
        response(StatementState.RUNNING),
        response(StatementState.SUCCEEDED),
    ]

    out = m.execute_sql_statement(w, "warehouse-1", "select 1", timeout_seconds=10)
    assert out.status.state == StatementState.SUCCEEDED
    assert w.statement_execution.get_statement.call_count == 2


def test_execute_sql_statement_times_out_and_cancels_running_work():
    from databricks.sdk.service.sql import StatementState

    running = SimpleNamespace(status=SimpleNamespace(state=StatementState.RUNNING, error=None), statement_id="stmt-1")
    w = MagicMock()
    w.statement_execution.execute_statement.return_value = running

    try:
        m.execute_sql_statement(w, "warehouse-1", "select 1", timeout_seconds=0)
    except TimeoutError:
        pass
    else:
        raise AssertionError("a still-running statement must not be treated as an empty result")
    w.statement_execution.cancel_execution.assert_called_once_with("stmt-1")


def test_budget_policy_variable_is_required_not_blank():
    data = yaml.safe_load((ROOT / "databricks.yml").read_text())
    var = data["variables"]["partyline_budget_policy_id"]
    # A blank default can silently omit the field in a hand-run bundle deploy; requiring
    # the variable makes that unsafe path fail fast instead of detaching cost attribution.
    assert "default" not in var


def test_bundle_attaches_policy_to_app_and_both_jobs():
    app = yaml.safe_load((ROOT / "resources/covasant_partyline_app.app.yml").read_text())
    example = yaml.safe_load((ROOT / "resources/example_progress_job.job.yml").read_text())
    retention = yaml.safe_load((ROOT / "resources/retention_job.job.yml").read_text())
    expected = "${var.partyline_budget_policy_id}"
    assert app["resources"]["apps"]["covasant_partyline"]["budget_policy_id"] == expected
    assert example["resources"]["jobs"]["example_progress_job"]["budget_policy_id"] == expected
    assert retention["resources"]["jobs"]["retention_job"]["budget_policy_id"] == expected
    assert example["resources"]["jobs"]["example_progress_job"]["tags"] == {
        "party_product": "partyline",
        "party_activity": "partyline_example",
    }
    assert retention["resources"]["jobs"]["retention_job"]["tags"] == {
        "party_product": "partyline",
        "party_activity": "partyline_retention",
    }


def test_deploy_script_provisions_policy_and_feeds_it_to_the_bundle():
    src = (ROOT / "deploy.sh").read_text()
    assert "scripts/provision_cost_attribution.py" in src
    assert src.count("--var=\"partyline_budget_policy_id=${POLICY_ID}\"") == 2
    assert "DATABRICKS_USER_AGENT_EXTRA" in src
    assert "partyline/${BASE_VERSION}" in src
    assert src.count("PARTYLINE_REQUIRE_APP_ATTACHMENT=1") == 1


def test_every_repo_sdk_client_construction_is_product_tagged():
    offenders = []
    for path in sorted(ROOT.rglob("*.py")):
        if any(part in {".venv", "__pycache__", "node_modules"} for part in path.parts):
            continue
        try:
            tree = ast.parse(path.read_text(errors="ignore"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            func_name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if func_name not in {"WorkspaceClient", "AccountClient"}:
                continue
            products = [kw.value for kw in node.keywords if kw.arg == "product"]
            splats = [kw.value for kw in node.keywords if kw.arg is None]
            tagged = any(isinstance(v, ast.Constant) and v.value == "partyline" for v in products)
            delegated = any(isinstance(v, ast.Call) and getattr(v.func, "id", "") == "sdk_product_kwargs" for v in splats)
            configured = any(
                kw.arg == "config"
                and isinstance(kw.value, ast.Call)
                and (
                    getattr(kw.value.func, "id", "") == "sdk_config"
                    or (isinstance(kw.value.func, ast.Attribute) and kw.value.func.attr == "sdk_config")
                )
                for kw in node.keywords
            )
            if not (tagged or delegated or configured):
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert offenders == []


def test_report_usage_sql_is_workspace_scoped():
    sql = report.usage_sql(
        {
            "app_id": "app-1",
            "app_name": "mcp-covasant-partyline",
            "project_uid": "project-1",
            "endpoint_id": "ep-1",
            "jobs": [("123", "job")],
        },
        30,
        7405607474919121,
    )
    assert "WHERE workspace_id = 7405607474919121" in sql
    assert "usage_metadata.job_id IN ('123')" in sql


def test_report_price_value_prefers_effective_list_and_falls_back_to_default():
    assert report.price_value({"effective_list": {"default": "0.26"}, "default": "0.52"}) == report.Decimal("0.26")
    assert report.price_value({"effective_list": {"default": None}, "default": "0.95"}) == report.Decimal("0.95")


def test_report_latest_prices_rejects_closed_price_rows():
    rows = [
        ["sku-open", "2026-01-01", None, "DBU", '{"default":"1.0"}'],
        ["sku-closed", "2026-01-01", "2026-02-01", "DBU", '{"default":"2.0"}'],
    ]
    assert report.latest_prices(rows) == {"sku-open": report.Decimal("1.0")}


def test_cost_validator_contains_positive_and_negative_deployed_cases():
    src = (ROOT / "scripts" / "validate_cost_attribution.py").read_text()
    assert "PASS" in src and "FAIL" in src
    assert "positive" in src and "negative" in src
    assert "LEGACY_PLATFORM_POLICY" in src
    assert "aura-platform" in src
    assert "party_activity" in src
    assert "generic product/activity tag keys" in src
    assert "custom_tags['party_product']" in src
    assert "w.get_workspace_id()" in src
