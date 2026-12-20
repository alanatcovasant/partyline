"""Read-only Partyline server-side cost report from system.billing.usage.

Discovers the live app, Lakebase project/endpoint, and bundle jobs, then aggregates
usage quantity and effective-list-price estimates. This is intentionally a report,
not an invoice: contractual discounts/commitments are not represented.

Usage:
  python scripts/report_partyline_costs.py --profile dev-eastus2 \
    --warehouse-id c545189b52109ea7 --days 30
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import pathlib
import sys
from collections import defaultdict
from decimal import Decimal

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("provision_cost_attribution", ROOT / "scripts" / "provision_cost_attribution.py")
cost = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cost)

APP_NAME = "mcp-covasant-partyline"
JOB_BASE_NAMES = ("partyline_example_progress", "partyline_retention")


def sql_literal(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def execute_rows(w, warehouse_id: str, sql: str) -> tuple[list[str], list[list]]:
    resp = cost.execute_sql_statement(w, warehouse_id, sql)
    columns = [c.name for c in resp.manifest.schema.columns] if resp.manifest and resp.manifest.schema else []
    return columns, list(resp.result.data_array or []) if resp.result else []


def discover(w, endpoint_name: str, extra_job_ids: list[str]) -> dict[str, object]:
    app = w.apps.get(name=APP_NAME)
    project_name = cost.project_name_from_endpoint(endpoint_name)
    project = w.postgres.get_project(name=project_name)
    endpoint = w.postgres.get_endpoint(name=endpoint_name)
    # Billing uses the physical endpoint uid (ep-...), not the logical id "primary".
    endpoint_id = str(endpoint.uid or endpoint.endpoint_id or endpoint_name.rsplit("/", 1)[-1])

    job_rows = []
    for job in w.jobs.list(expand_tasks=False):
        name = getattr(job.settings, "name", "") if job.settings else ""
        if name in JOB_BASE_NAMES or any(name.endswith(f"] {base}") for base in JOB_BASE_NAMES):
            job_rows.append((str(job.job_id), name))
    for job_id in extra_job_ids:
        if all(job_id != existing for existing, _ in job_rows):
            job_rows.append((str(job_id), "manual-job-id"))

    return {
        "app_id": str(app.id),
        "app_name": app.name,
        "project_uid": str(project.uid),
        "project_name": project_name,
        "endpoint_id": endpoint_id,
        "jobs": sorted(job_rows),
    }


def usage_sql(ids: dict[str, object], days: int, workspace_id: int) -> str:
    job_ids = [job_id for job_id, _ in ids["jobs"]]  # type: ignore[index]
    predicates = [
        f"usage_metadata.app_id = {sql_literal(ids['app_id'])}",
        f"lower(COALESCE(usage_metadata.app_name, '')) = {sql_literal(str(ids['app_name']).lower())}",
        f"usage_metadata.project_id = {sql_literal(ids['project_uid'])}",
        f"usage_metadata.endpoint_id = {sql_literal(ids['endpoint_id'])}",
    ]
    if job_ids:
        predicates.append("usage_metadata.job_id IN (" + ",".join(sql_literal(x) for x in job_ids) + ")")
    return f"""
SELECT
  billing_origin_product,
  sku_name,
  usage_type,
  usage_unit,
  usage_metadata.usage_policy_id,
  usage_metadata.budget_policy_id,
  custom_tags,
  sum(cast(usage_quantity as double)) AS quantity,
  count(*) AS rows,
  min(usage_start_time) AS first_usage,
  max(usage_end_time) AS last_usage
FROM system.billing.usage
WHERE workspace_id = {int(workspace_id)}
  AND usage_date >= date_sub(current_date(), {int(days)})
  AND ({' OR '.join(predicates)})
GROUP BY ALL
ORDER BY billing_origin_product, usage_type, sku_name
"""


def price_rows_sql(sku_names: list[str]) -> str:
    if not sku_names:
        return ""
    return """
SELECT sku_name, price_start_time, price_end_time, usage_unit, pricing
FROM system.billing.list_prices
WHERE sku_name IN ({})
ORDER BY sku_name, price_start_time DESC
""".format(",".join(sql_literal(s) for s in sorted(sku_names)))


def price_value(pricing) -> Decimal | None:
    """Extract effective-list default price, falling back to list default."""
    if isinstance(pricing, str):
        pricing = json.loads(pricing)
    if not isinstance(pricing, dict):
        return None
    effective = pricing.get("effective_list") or {}
    value = effective.get("default") or pricing.get("default")
    return Decimal(str(value)) if value is not None else None


def latest_prices(rows: list[list]) -> dict[str, Decimal]:
    """Choose the current effective row per SKU from list_prices rows."""
    chosen: dict[str, Decimal] = {}
    seen: set[str] = set()
    for sku, _start, end, _unit, pricing in rows:
        if sku in seen or end not in (None, "null"):
            continue
        value = price_value(pricing)
        if value is not None:
            chosen[sku] = value
            seen.add(sku)
    return chosen


def classify(row: dict[str, object]) -> str:
    product = str(row.get("billing_origin_product") or "UNKNOWN")
    usage_type = str(row.get("usage_type") or "")
    if product == "APPS":
        return "Databricks App compute"
    if product == "LAKEBASE" and usage_type == "COMPUTE_TIME":
        return "Lakebase compute"
    if product == "LAKEBASE" and usage_type == "STORAGE_SPACE":
        return "Lakebase storage"
    if product == "JOBS":
        return "Serverless jobs"
    return f"{product} {usage_type}".strip()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", default="dev-eastus2")
    parser.add_argument("--warehouse-id", required=True)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--endpoint", default=cost.DEFAULT_ENDPOINT)
    parser.add_argument("--job-id", action="append", default=[], help="extra job id to include; repeatable")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args()

    from databricks.sdk import WorkspaceClient

    workspace_host, account_id = cost.profile_host(args.profile)
    w = WorkspaceClient(config=cost.sdk_config(workspace_host, cost.cli_token(args.profile), account_id))
    ids = discover(w, args.endpoint, args.job_id)

    cols, rows = execute_rows(w, args.warehouse_id, usage_sql(ids, args.days, w.get_workspace_id()))
    usage_rows = [dict(zip(cols, row, strict=False)) for row in rows]
    sku_names = sorted({str(r["sku_name"]) for r in usage_rows})
    _, price_rows = execute_rows(w, args.warehouse_id, price_rows_sql(sku_names)) if sku_names else ([], [])
    prices = latest_prices(price_rows)

    grouped = defaultdict(lambda: {"quantity": Decimal("0"), "cost": Decimal("0"), "unpriced_quantity": Decimal("0"), "rows": 0, "unit": "", "sku": "", "type": ""})
    details = []
    for row in usage_rows:
        label = classify(row)
        qty = Decimal(str(row["quantity"] or "0"))
        sku = str(row["sku_name"])
        price = prices.get(sku)
        amount = qty * price if price is not None else None
        item = {
            "label": label,
            "sku": sku,
            "usage_type": row["usage_type"],
            "quantity": float(qty),
            "unit": row["usage_unit"],
            "rows": row["rows"],
            "first_usage": row["first_usage"],
            "last_usage": row["last_usage"],
            "usage_policy_id": row.get("usage_policy_id"),
            "budget_policy_id": row.get("budget_policy_id"),
            "custom_tags": row.get("custom_tags"),
            "list_price": float(price) if price is not None else None,
            "estimated_usd": float(amount) if amount is not None else None,
        }
        details.append(item)
        g = grouped[label]
        g["quantity"] += qty
        g["rows"] += int(row["rows"] or 0)
        g["unit"] = str(row["usage_unit"])
        g["sku"] = sku
        g["type"] = str(row["usage_type"])
        if amount is not None:
            g["cost"] += amount
        else:
            g["unpriced_quantity"] += qty

    total_cost = sum((g["cost"] for g in grouped.values()), Decimal("0"))
    report = {
        "window_days": args.days,
        "discovered": ids,
        "groups": {
            label: {
                "quantity": float(g["quantity"]),
                "unit": g["unit"],
                "rows": g["rows"],
                "estimated_usd": float(g["cost"]),
                "unpriced_quantity": float(g["unpriced_quantity"]),
                "daily_average_usd": float(g["cost"] / Decimal(args.days)),
                "monthly_projection_usd": float(g["cost"] / Decimal(args.days) * Decimal(30)),
            }
            for label, g in sorted(grouped.items())
        },
        "total_estimated_usd": float(total_cost),
        "daily_average_usd": float(total_cost / Decimal(args.days)),
        "monthly_projection_usd": float(total_cost / Decimal(args.days) * Decimal(30)),
        "details": details,
        "pricing_note": "effective-list-price estimate; contractual discounts/commitments are not represented",
    }

    if args.json:
        print(json.dumps(report, indent=2, default=str))
        return 0

    print(f"Partyline server-side cost report ({args.days}-day billing window)")
    print(f"discovered app={ids['app_name']}/{ids['app_id']} project={ids['project_name']} uid={ids['project_uid']}")
    print(f"jobs={', '.join(f'{name}({jid})' for jid, name in ids['jobs']) or 'none discovered'}")
    print("")
    print(f"{'component':28} {'quantity':>12} {'unit':>5} {'est USD':>10} {'USD/day':>9} {'share':>7}")
    for label, g in sorted(grouped.items(), key=lambda kv: kv[1]["cost"], reverse=True):
        share = (g["cost"] / total_cost * Decimal(100)) if total_cost else Decimal("0")
        print(
            f"{label:28} {float(g['quantity']):12.3f} {g['unit']:>5} "
            f"{float(g['cost']):10.2f} {float(g['cost'] / Decimal(args.days)):9.2f} {float(share):6.1f}%"
        )
    for label in ("Databricks App compute", "Lakebase compute", "Lakebase storage", "Serverless jobs"):
        if label not in grouped:
            print(f"{label:28} {0.0:12.3f} {'DBU':>5} {0.0:10.2f} {0.0:9.2f} {0.0:6.1f}%")
    print(f"{'TOTAL':28} {'':12} {'':5} {float(total_cost):10.2f} {float(total_cost / Decimal(args.days)):9.2f} {100.0:6.1f}%")
    print("")
    unpriced = [(label, g) for label, g in grouped.items() if g["unpriced_quantity"]]
    for label, g in unpriced:
        print(f"WARNING: {label} has {float(g['unpriced_quantity']):.3f} {g['unit']} with no current list price; omitted from estimate")
    print("Note: effective-list-price estimate only; system billing ingestion lags, so the current partial day is incomplete.")
    print("Historical rows are included regardless of attribution; use validate_cost_attribution.py for live tag coverage.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
