#!/usr/bin/env bash
# Deploy the Partyline image to a DEV Cloud Run service (ADR 2026-12-21-multi-host-portability,
# Decision 2 and the Cloud Run column of the contract table; issue #119).
#
# NOT RUN YET: needs `gcloud auth login` and a confirmed project. This script deploys only. It does
# not create the Cloud SQL instance, the database user, or the Secret Manager secret. Provisioning is a
# separate step.
#
# Required env:
#   PROJECT             GCP project ID (confirm; the local default is unverified)
#   REGION              e.g. us-east1 (confirm)
#   CLOUDSQL_INSTANCE   project:region:instance
#   DB_SECRET           Secret Manager secret name holding the DB password
# Optional env:
#   SERVICE (partyline-dev)  REPO (partyline)  DB_USER (partyline)  DB_NAME (partyline)  GCLOUD (gcloud)
#   RUN_SA (partyline-dev-run@$PROJECT.iam.gserviceaccount.com)  runtime identity; its roles come from
#          scripts/bootstrap_iam_dev.sh. Without it Cloud Run uses the default compute account, which
#          can read neither the database nor the secret.
#
# Dev shape and its limits:
#   - DB auth is PARTYLINE_DB_AUTH=password, password from Secret Manager. The app also serves
#     gcp-iam (#126); this script moves to it once the instance flag and IAM database user exist.
#   - Ingress is IAM-only (--no-allow-unauthenticated): only principals with run.invoker can call it.
#     App-level auth is #117 and is not built, so do not widen access before #117 lands.
#   - Scaling is manual --scaling=1, not min/max instances (ADR Decision 2).
#   - The image tag is the git HEAD SHA. Commit before deploying, or the tag won't match the code.
set -euo pipefail

: "${PROJECT:?set PROJECT}" "${REGION:?set REGION}" "${CLOUDSQL_INSTANCE:?set CLOUDSQL_INSTANCE (project:region:instance)}" "${DB_SECRET:?set DB_SECRET}"
SERVICE="${SERVICE:-partyline-dev}"
REPO="${REPO:-partyline}"
DB_USER="${DB_USER:-partyline}"
DB_NAME="${DB_NAME:-partyline}"
RUN_SA="${RUN_SA:-partyline-dev-run@$PROJECT.iam.gserviceaccount.com}"
GC="${GCLOUD:-gcloud}"

if [ -n "$(git status --porcelain)" ]; then
  echo "WARNING: uncommitted changes; the image tag ($(git rev-parse --short HEAD)) will not include them." >&2
fi
TAG="$(git rev-parse --short HEAD)"
IMAGE="$REGION-docker.pkg.dev/$PROJECT/$REPO/partyline:$TAG"

if ! "$GC" auth print-access-token >/dev/null 2>&1; then
  echo "gcloud is not logged in. Run: gcloud auth login" >&2
  exit 2
fi
if ! "$GC" secrets describe "$DB_SECRET" --project "$PROJECT" >/dev/null 2>&1; then
  echo "secret '$DB_SECRET' not found in project $PROJECT (provisioning step, not this script)" >&2
  exit 2
fi
if ! "$GC" iam service-accounts describe "$RUN_SA" --project "$PROJECT" >/dev/null 2>&1; then
  echo "runtime service account '$RUN_SA' not found; run scripts/bootstrap_iam_dev.sh first" >&2
  exit 2
fi

# Artifact Registry repo (idempotent)
"$GC" artifacts repositories describe "$REPO" --project "$PROJECT" --location "$REGION" >/dev/null 2>&1 || \
  "$GC" artifacts repositories create "$REPO" --project "$PROJECT" --location "$REGION" --repository-format=docker

# Build in Cloud Build and push, so no local Docker is needed on this path
"$GC" builds submit --project "$PROJECT" --region "$REGION" --tag "$IMAGE" .

# Deploy. Cloud Run injects PORT, which the app reads.
"$GC" run deploy "$SERVICE" \
  --project "$PROJECT" --region "$REGION" \
  --image "$IMAGE" \
  --service-account="$RUN_SA" \
  --no-allow-unauthenticated \
  --scaling=1 \
  --no-cpu-throttling \
  --timeout=3600 \
  --add-cloudsql-instances="$CLOUDSQL_INSTANCE" \
  --set-env-vars="PARTYLINE_DB_AUTH=password,PGHOST=/cloudsql/$CLOUDSQL_INSTANCE,PGPORT=5432,PGUSER=$DB_USER,PGDATABASE=$DB_NAME,PGSSLMODE=require" \
  --set-secrets="PGPASSWORD=$DB_SECRET:latest"

echo "Deployed $SERVICE ($IMAGE). Validate with: scripts/validate_container.sh <service-url> (positive cases; the negative cases need a Cloud Run job)."
