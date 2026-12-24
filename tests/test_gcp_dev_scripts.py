"""The GCP dev scripts, run for real against a fake gcloud (#125, #119).

No network and no GCP project: the fake keeps IAM bindings in a file, so a script's own
verification reads back what it wrote. DENY_ROLES makes `add-iam-policy-binding` fail for a role
the way a missing setIamPolicy permission does.
"""

import json
import os
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).parent.parent
BOOTSTRAP = ROOT / "scripts" / "bootstrap_iam_dev.sh"
DEPLOY = ROOT / "scripts" / "deploy_cloud_run_dev.sh"
RUN_SA = "partyline-dev-run@aura-518012.iam.gserviceaccount.com"
WRITER = "roles/artifactregistry.writer"
ACCESSOR = "roles/secretmanager.secretAccessor"

FAKE_GCLOUD = '''
import json, os, pathlib, sys

state = pathlib.Path(os.environ["FAKE_STATE"])
args = sys.argv[1:]
with (state / "calls.jsonl").open("a") as f:
    f.write(json.dumps(args) + "\\n")

bindings_file = state / "bindings.json"
bindings = json.loads(bindings_file.read_text()) if bindings_file.exists() else []
flag = lambda name: next((a.split("=", 1)[1] for a in args if a.startswith(name + "=")), None)
sa_file = state / "sa"

for i, a in enumerate(args):
    if a.endswith("-iam-policy-binding"):
        entry = [args[i + 1], flag("--member"), flag("--role")]
        if entry[2] in os.environ.get("DENY_ROLES", "").split(","):
            sys.exit("ERROR: PERMISSION_DENIED: setIamPolicy denied for " + entry[0])
        if a.startswith("add"):
            bindings.append(entry)
        else:
            bindings.remove(entry)
        bindings_file.write_text(json.dumps(bindings))
        print("bindings: (the whole policy)")
        sys.exit(0)
    if a == "get-iam-policy":
        print(json.dumps({"bindings": [
            {"role": r, "members": [m]} for t, m, r in bindings if t == args[i + 1]]}))
        sys.exit(0)

if args[:2] == ["iam", "service-accounts"]:
    if args[2] == "create":
        sa_file.touch()
    elif args[2] == "describe" and not sa_file.exists():
        sys.exit("ERROR: NOT_FOUND")
sys.exit(0)
'''


class Gcloud:
    def __init__(self, tmp_path):
        self.state = tmp_path
        self.binary = tmp_path / "gcloud"
        self.binary.write_text(f"#!{sys.executable}\n{FAKE_GCLOUD}")
        self.binary.chmod(0o755)

    def run(self, script, *args, **env):
        (self.state / "calls.jsonl").write_text("")
        return subprocess.run(
            ["bash", str(script), *args],
            cwd=ROOT,
            env={**os.environ, "GCLOUD": str(self.binary), "FAKE_STATE": str(self.state), **env},
            capture_output=True,
            text=True,
            timeout=120,
        )

    def calls(self, word):
        lines = (self.state / "calls.jsonl").read_text().splitlines()
        return [c for c in map(json.loads, lines) if word in c]

    def roles(self):
        path = self.state / "bindings.json"
        return {role for _, _, role in json.loads(path.read_text())} if path.exists() else set()

    def grant(self, target, member, role):
        """A binding someone else made, such as the project owner."""
        path = self.state / "bindings.json"
        current = json.loads(path.read_text()) if path.exists() else []
        path.write_text(json.dumps([*current, [target, member, role]]))


@pytest.fixture
def gcloud(tmp_path):
    return Gcloud(tmp_path)


def test_bootstrap_grants_everything_including_iam_db_login(gcloud):
    result = gcloud.run(BOOTSTRAP)
    assert result.returncode == 0, result.stdout + result.stderr
    assert {"roles/cloudsql.client", "roles/cloudsql.instanceUser", ACCESSOR, WRITER} <= gcloud.roles()


def test_one_denied_binding_does_not_stop_the_rest(gcloud):
    result = gcloud.run(BOOTSTRAP, DENY_ROLES=WRITER)
    assert result.returncode == 1
    assert {"roles/cloudsql.client", ACCESSOR, "roles/iam.serviceAccountUser"} <= gcloud.roles()
    assert f"FAIL {WRITER}" in result.stdout
    assert "PERMISSION_DENIED" in result.stdout + result.stderr


def test_binding_made_by_an_owner_is_accepted_without_permission_to_set_it(gcloud):
    gcloud.grant("partyline-dev-db-password", f"serviceAccount:{RUN_SA}", ACCESSOR)
    result = gcloud.run(BOOTSTRAP, DENY_ROLES=ACCESSOR)
    assert result.returncode == 0, result.stdout + result.stderr


def test_verify_reports_gaps_and_changes_nothing(gcloud):
    result = gcloud.run(BOOTSTRAP, "--verify")
    assert result.returncode == 1
    assert f"FAIL {ACCESSOR}" in result.stdout
    assert not gcloud.calls("create")
    assert not gcloud.roles()

    assert gcloud.run(BOOTSTRAP).returncode == 0
    assert gcloud.run(BOOTSTRAP, "--verify").returncode == 0


def test_dry_run_makes_no_calls(gcloud):
    result = gcloud.run(BOOTSTRAP, "--dry-run")
    assert result.returncode == 0
    assert "roles/cloudsql.instanceUser" in result.stdout
    assert (gcloud.state / "calls.jsonl").read_text() == ""


def test_undo_removes_what_exists_after_a_partial_apply(gcloud):
    gcloud.run(BOOTSTRAP, DENY_ROLES=WRITER)
    result = gcloud.run(BOOTSTRAP, "--undo")
    assert result.returncode == 0, result.stdout + result.stderr
    assert gcloud.roles() == set()


DEPLOY_ENV = {
    "PROJECT": "aura-518012",
    "REGION": "us-east4",
    "CLOUDSQL_INSTANCE": "aura-518012:us-east4:partyline-dev",
    "DB_SECRET": "partyline-dev-db-password",
}


def test_deploy_runs_as_the_runtime_service_account(gcloud):
    (gcloud.state / "sa").touch()
    result = gcloud.run(DEPLOY, **DEPLOY_ENV)
    assert result.returncode == 0, result.stdout + result.stderr
    (call,) = gcloud.calls("deploy")
    assert f"--service-account={RUN_SA}" in call


def test_deploy_refuses_before_building_when_the_runtime_account_is_missing(gcloud):
    result = gcloud.run(DEPLOY, **DEPLOY_ENV)
    assert result.returncode == 2
    assert RUN_SA in result.stderr
    assert not gcloud.calls("submit")
    assert not gcloud.calls("deploy")
