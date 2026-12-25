#!/usr/bin/env bash
# One-time IAM bindings for the Partyline DEV deploy in aura-518012 (dev only).
#
# Run by a project owner. roles/resourcemanager.projectIamAdmin alone is not enough: it covers the
# project-level bindings only. The repo binding also needs roles/artifactregistry.admin (repoAdmin
# cannot set the repo's policy), and the secret binding needs roles/secretmanager.admin.
#
# Usage:
#   scripts/bootstrap_iam_dev.sh --dry-run   print every command; make no calls
#   scripts/bootstrap_iam_dev.sh             apply the bindings, then verify each one (PASS/FAIL)
#   scripts/bootstrap_iam_dev.sh --verify    check each binding (PASS/FAIL); change nothing
#   scripts/bootstrap_iam_dev.sh --undo      remove the bindings. Leaves the SA, secret, and Cloud SQL.
#
# Env:
#   GCLOUD    gcloud binary (default: gcloud)
#   DEPLOYER  member that gets run.admin and actAs (default: user:alan.dennis@covasant.com)
#
# Idempotent: a binding that is already there is skipped, whoever made it. One refused binding does not
# stop the others. Exits non-zero if any binding is missing at the end.
set -euo pipefail

PROJECT=aura-518012
REGION=us-east4
REPO=partyline
BUILD_BUCKET=aura-518012_cloudbuild
COMPUTE_SA="serviceAccount:1055364593305-compute@developer.gserviceaccount.com"
RUN_SA_NAME=partyline-dev-run
RUN_SA_EMAIL="$RUN_SA_NAME@$PROJECT.iam.gserviceaccount.com"
RUN_SA="serviceAccount:$RUN_SA_EMAIL"
SECRET=partyline-dev-db-password
DEPLOYER="${DEPLOYER:-user:alan.dennis@covasant.com}"
GC="${GCLOUD:-gcloud}"

# Read every flag. An unknown argument is an error, never silently ignored.
DRY=0; UNDO=0; VERIFY=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY=1 ;;
    --undo) UNDO=1 ;;
    --verify) VERIFY=1 ;;
    *) echo "usage: $0 [--dry-run] [--undo] | --verify   (unknown argument: $arg)" >&2; exit 2 ;;
  esac
done
if [ "$VERIFY" -eq 1 ] && [ $((DRY + UNDO)) -gt 0 ]; then
  echo "--verify cannot be combined with --dry-run or --undo" >&2; exit 2
fi
MODE=apply
[ "$DRY" -eq 1 ] && MODE=dry-run
[ "$UNDO" -eq 1 ] && MODE=undo
[ "$VERIFY" -eq 1 ] && MODE=verify
[ "$DRY" -eq 1 ] && [ "$UNDO" -eq 1 ] && MODE="undo (dry-run)"

# Every binding, as: kind | target | member | role
#   kind is the resource type the gcloud subcommand needs (project, bucket, repo, secret, sa)
BINDINGS=(
  "bucket|gs://$BUILD_BUCKET|$COMPUTE_SA|roles/storage.objectViewer"
  "repo|$REPO|$COMPUTE_SA|roles/artifactregistry.writer"
  "project|$PROJECT|$COMPUTE_SA|roles/logging.logWriter"
  "project|$PROJECT|$RUN_SA|roles/cloudsql.client"
  "project|$PROJECT|$RUN_SA|roles/cloudsql.instanceUser"
  "secret|$SECRET|$RUN_SA|roles/secretmanager.secretAccessor"
  "project|$PROJECT|$DEPLOYER|roles/run.admin"
  "sa|$RUN_SA_EMAIL|$DEPLOYER|roles/iam.serviceAccountUser"
)

# Build the gcloud argv for a binding operation. $1 = add | remove | get, then kind, target, member, role.
argv_for() {
  local op="$1" kind="$2" target="$3" member="$4" role="$5"
  case "$kind" in
    project) printf '%s\n' "$GC" projects "$op-iam-policy-binding" "$target" ;;
    bucket)  printf '%s\n' "$GC" storage buckets "$op-iam-policy-binding" "$target" ;;
    repo)    printf '%s\n' "$GC" artifacts repositories "$op-iam-policy-binding" "$target" --project="$PROJECT" --location="$REGION" ;;
    secret)  printf '%s\n' "$GC" secrets "$op-iam-policy-binding" "$target" --project="$PROJECT" ;;
    sa)      printf '%s\n' "$GC" iam service-accounts "$op-iam-policy-binding" "$target" --project="$PROJECT" ;;
    *) echo "unknown kind: $kind" >&2; return 1 ;;
  esac
}

# Read the full IAM policy of a binding's resource as JSON.
policy_json() {
  local kind="$1" target="$2" argv=()
  case "$kind" in
    project) argv=("$GC" projects get-iam-policy "$target" --format=json) ;;
    bucket)  argv=("$GC" storage buckets get-iam-policy "$target" --format=json) ;;
    repo)    argv=("$GC" artifacts repositories get-iam-policy "$target" --project="$PROJECT" --location="$REGION" --format=json) ;;
    secret)  argv=("$GC" secrets get-iam-policy "$target" --project="$PROJECT" --format=json) ;;
    sa)      argv=("$GC" iam service-accounts get-iam-policy "$target" --project="$PROJECT" --format=json) ;;
  esac
  "${argv[@]}"
}

# 0 if the resource's policy has this exact member with this exact role, 1 if not, 2 if unreadable.
has_binding() {
  local kind="$1" target="$2" member="$3" role="$4"
  policy_json "$kind" "$target" 2>/dev/null | python3 -c '
import json, sys
member, role = sys.argv[1], sys.argv[2]
try:
    policy = json.load(sys.stdin)
except ValueError:
    sys.exit(2)
ok = any(b.get("role") == role and member in b.get("members", []) for b in policy.get("bindings", []))
sys.exit(0 if ok else 1)
' "$member" "$role"
}

# Add or remove every binding. Skips what is already in the wanted state, and carries on past a refusal:
# the caller decides the outcome from the live policy, not from the individual commands.
change_all() {
  local op="$1" spec kind target member role line argv rc err
  for spec in "${BINDINGS[@]}"; do
    IFS='|' read -r kind target member role <<<"$spec"
    argv=()
    while IFS= read -r line; do argv+=("$line"); done < <(argv_for "$op" "$kind" "$target" "$member" "$role")
    argv+=(--member="$member" --role="$role" --quiet)
    if [ "$DRY" -eq 1 ]; then
      printf '  + %s\n' "${argv[*]}"
      continue
    fi
    rc=0; has_binding "$kind" "$target" "$member" "$role" || rc=$?
    if [ "$op" = add ] && [ "$rc" -eq 0 ]; then
      echo "  already set: $role on $kind:$target"
    elif [ "$op" = remove ] && [ "$rc" -eq 1 ]; then
      echo "  not set: $role on $kind:$target"
    elif err=$("${argv[@]}" 2>&1 >/dev/null); then
      echo "  $op ok: $role on $kind:$target"
    else
      echo "  $op REFUSED: $role on $kind:$target"
      printf '%s\n' "$err" | grep -m1 ERROR | cut -c1-300 | sed 's/^/    /' || true
    fi
  done
}

# Report every binding against the live policy. $1 = present | absent, the state that counts as PASS.
verify_all() {
  local want="$1" spec kind target member role rc fails=0
  for spec in "${BINDINGS[@]}"; do
    IFS='|' read -r kind target member role <<<"$spec"
    rc=0; has_binding "$kind" "$target" "$member" "$role" || rc=$?
    if { [ "$want" = present ] && [ "$rc" -eq 0 ]; } || { [ "$want" = absent ] && [ "$rc" -eq 1 ]; }; then
      echo "PASS $role for $member on $kind:$target ($want)"
    else
      [ "$rc" -eq 2 ] && rc="policy could not be read" || rc="not $want"
      echo "FAIL $role for $member on $kind:$target ($rc)"
      fails=$((fails + 1))
    fi
  done
  if [ "$fails" -eq 0 ]; then
    echo "RESULT: all bindings PASS"
    return 0
  fi
  echo "RESULT: $fails binding(s) FAIL"
  return 1
}

echo "Partyline dev IAM bindings: project=$PROJECT region=$REGION mode=$MODE"
echo "deployer=$DEPLOYER  runtime=$RUN_SA_EMAIL"

if [ "$UNDO" -eq 1 ]; then
  echo "Removing bindings (service account, secret, and Cloud SQL are NOT deleted):"
  change_all remove
  if [ "$DRY" -eq 1 ]; then
    echo "(dry run: nothing changed)"
    exit 0
  fi
  echo "Verifying each binding is gone from the live policy:"
  verify_all absent
  exit
fi

if [ "$VERIFY" -eq 1 ]; then
  verify_all present
  exit
fi

# Preconditions. Read-only, so they also run in apply mode before anything changes.
if [ "$DRY" -eq 0 ]; then
  if ! "$GC" secrets describe "$SECRET" --project="$PROJECT" >/dev/null 2>&1; then
    echo "FAIL precondition: secret $SECRET does not exist in $PROJECT" >&2
    exit 2
  fi
fi

echo "Creating the runtime service account if missing:"
if [ "$DRY" -eq 1 ]; then
  echo "  (if missing) + $GC iam service-accounts create $RUN_SA_NAME --project=$PROJECT --display-name=\"Partyline dev (Cloud Run runtime)\""
else
  if ! "$GC" iam service-accounts describe "$RUN_SA_EMAIL" --project="$PROJECT" >/dev/null 2>&1; then
    "$GC" iam service-accounts create "$RUN_SA_NAME" --project="$PROJECT" --display-name="Partyline dev (Cloud Run runtime)"
    echo "  created $RUN_SA_EMAIL"
  else
    echo "  exists: $RUN_SA_EMAIL"
  fi
fi

echo "Applying bindings:"
change_all add

if [ "$DRY" -eq 1 ]; then
  echo "(dry run: nothing changed, nothing verified)"
  exit 0
fi

echo "Verifying each binding against the live policy:"
verify_all present
