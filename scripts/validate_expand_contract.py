#!/usr/bin/env python3
"""Expand/contract gate for schema migrations (issue #129, ADR Decision 8).

Checks the migration statements in covasant-partyline/app/db.py (_MIGRATIONS):

  1. Destructive statements (DROP TABLE/COLUMN/CONSTRAINT/INDEX/..., RENAME, narrowing a type,
     SET NOT NULL) fail the gate unless the statement carries a "-- contract:" marker, which records
     that it is the contract step of a multi-release sequence, or it is in the reviewed baseline
     (scripts/expand_contract_baseline.txt) because it was applied before the gate existed.
  2. Statements must be idempotent: ADD COLUMN / CREATE TABLE / CREATE INDEX need IF NOT EXISTS;
     DROP needs IF EXISTS. The app re-runs every migration at each startup, so this is required.

This checks the statements only. The previous-revision smoke against a restored copy is a deploy-time
step, covered by scripts/validate_cutover_rehearsal.py and the #119 deploy validator.

Usage:  python3 scripts/validate_expand_contract.py
Prints one PASS/FAIL line per case; exits non-zero on any failure. Needs the app's dependencies
(run with the partyline venv: .venv/bin/python scripts/validate_expand_contract.py).
"""
from __future__ import annotations

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "covasant-partyline"))
BASELINE_FILE = ROOT / "scripts" / "expand_contract_baseline.txt"

DESTRUCTIVE = re.compile(
    r"\b(DROP\s+(TABLE|COLUMN|CONSTRAINT|INDEX|SCHEMA|VIEW|TYPE|SEQUENCE)"
    r"|RENAME\b"
    r"|ALTER\s+COLUMN\s+\S+\s+(SET\s+DATA\s+)?TYPE"
    r"|ALTER\s+COLUMN\s+\S+\s+SET\s+NOT\s+NULL)",
    re.IGNORECASE,
)
CONTRACT_MARKER = re.compile(r"--\s*contract:", re.IGNORECASE)
NEEDS_IF_NOT_EXISTS = re.compile(r"^(ALTER\s+TABLE\s+\S+\s+ADD\s+COLUMN|CREATE\s+(UNIQUE\s+)?INDEX|CREATE\s+TABLE)", re.IGNORECASE)
NEEDS_IF_EXISTS = re.compile(r"^DROP\s+(INDEX|TABLE|COLUMN|CONSTRAINT|VIEW|SCHEMA|TYPE|SEQUENCE)", re.IGNORECASE)


def normalise(statement: str) -> str:
    return " ".join(statement.split())


def load_baseline() -> set[str]:
    if not BASELINE_FILE.exists():
        return set()
    return {
        normalise(line)
        for line in BASELINE_FILE.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


def check(statements: list[str], baseline: set[str]) -> list[str]:
    problems: list[str] = []
    for statement in statements:
        norm = normalise(statement)
        if DESTRUCTIVE.search(norm) and not CONTRACT_MARKER.search(statement) and norm not in baseline:
            problems.append(f"destructive without a contract marker or baseline entry: {norm[:110]}")
        if NEEDS_IF_NOT_EXISTS.match(norm) and "IF NOT EXISTS" not in norm.upper():
            problems.append(f"not idempotent (missing IF NOT EXISTS): {norm[:110]}")
        if NEEDS_IF_EXISTS.match(norm) and "IF EXISTS" not in norm.upper():
            problems.append(f"not idempotent (missing IF EXISTS): {norm[:110]}")
    return problems


def main() -> int:
    from app.db import _MIGRATIONS  # the statements the app actually runs

    baseline = load_baseline()
    failures = 0

    def case(name: str, ok: bool, detail: str = "") -> None:
        nonlocal failures
        if ok:
            print(f"PASS {name}")
        else:
            failures += 1
            print(f"FAIL {name}" + (f" -- {detail}" if detail else ""))

    problems = check(_MIGRATIONS, baseline)
    case(f"current migrations pass the gate ({len(_MIGRATIONS)} statements, baseline {len(baseline)})",
         not problems, "; ".join(problems[:3]))

    case("additive, idempotent migration passes (positive)",
         not check(["ALTER TABLE messages ADD COLUMN IF NOT EXISTS note TEXT"], set()))

    case("contract step with a marker passes (positive)",
         not check(["ALTER TABLE messages DROP COLUMN IF EXISTS legacy_note -- contract: removed after release N+1"], set()))

    case("DROP COLUMN without a marker is rejected (negative)",
         bool(check(["ALTER TABLE messages DROP COLUMN summary"], set())))

    case("ADD COLUMN without IF NOT EXISTS is rejected (negative)",
         bool(check(["ALTER TABLE messages ADD COLUMN note TEXT"], set())))

    case("a RENAME without a marker is rejected (negative)",
         bool(check(["ALTER TABLE messages RENAME COLUMN summary TO headline"], set())))

    case("baseline matches exactly, so an edited statement is rejected (negative)",
         bool(check(["DROP INDEX IF EXISTS ux_claims_key CASCADE"], baseline)))

    print("---")
    if failures == 0:
        print("RESULT: all cases PASS")
        return 0
    print(f"RESULT: {failures} case(s) FAIL")
    return 1


if __name__ == "__main__":
    sys.exit(main())
