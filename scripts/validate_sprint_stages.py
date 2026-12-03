"""Check: SprintLedger Pipeline Stages are in pipeline order with backend-true labels (#29).

    python scripts/validate_sprint_stages.py

Positive: tiles, stacked bar, and the stage filter all render from the explicit
STAGE_ORDER (workflow progression 1e -> 1d -> 1c -> 1b -> 1a -> 2 -> 2b), every
STAGE_CONFIG label matches the canonical headings in app/sprint.py, and the
Points % / Issues % share bar + per-tile percentages are wired.
Negative: no Object.entries(STAGE_CONFIG) rendering remains (it enumerates the
integer-like key "2" first), and the old inverted labels are gone.

Prints PASS/FAIL per case; exits non-zero on any failure. Static check (no server
needed); for the live visual, build the dashboard with
`npm --prefix covasant-partyline/client run build` and open the Sprint tab.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ui = (ROOT / "covasant-partyline/client/src/SprintLedger.tsx").read_text(encoding="utf-8")
backend = (ROOT / "covasant-partyline/app/sprint.py").read_text(encoding="utf-8")
failed = 0


def check(name, ok, detail=""):
    global failed
    failed += not ok
    print(("PASS" if ok else "FAIL") + f": {name}" + (f"  [{detail}]" if detail and not ok else ""))


m = re.search(r"const STAGE_ORDER = \[(.*?)\] as const;", ui, re.S)
order = re.findall(r'"([^"]+)"', m.group(1)) if m else []
check("STAGE_ORDER is the workflow progression 1e,1d,1c,1b,1a,2,2b",
      order == ["1e", "1d", "1c", "1b", "1a", "2", "2b"], str(order))
check("tiles render from STAGE_ORDER", "STAGE_ORDER.map((stKey)" in ui)
check("stage filter renders from STAGE_ORDER", "STAGE_ORDER.map((k)" in ui)
check("NEG: no Object.entries(STAGE_CONFIG) rendering remains", "Object.entries(STAGE_CONFIG).map" not in ui)

# Every UI label (minus its numeric prefix) must appear in a backend render heading.
for code, label in re.findall(r'"(1[a-e]|2b?|2)": \{ label: "([^"]+)"', ui):
    tail = re.sub(r"^[0-9a-z]+\.\s*", "", label)
    check(f"label for {code} matches app/sprint.py ({tail})", tail.lower() in backend.lower(), tail)
check("NEG: old inverted label 'Filed / Assigned' is gone", "Filed / Assigned" not in ui)
check("NEG: old inverted label 'Deployed (Pending Validation)' is gone", "Deployed (Pending Validation)" not in ui)

check("share bar segments render in STAGE_ORDER with stage colors",
      "stage-share-bar" in ui and "stage-share-segment" in ui and "backgroundColor: cfg.color" in ui)
check("Points % / Issues % toggle defaults to points",
      'useState<"points" | "issues">("points")' in ui and "Points %" in ui and "Issues %" in ui)
check("per-tile percentage readout is wired", "{stagePct(stKey)}%" in ui and "function stagePct" not in ui or "const stagePct" in ui)

print("\nALL PASS" if not failed else f"\n{failed} FAILED")
sys.exit(1 if failed else 0)
