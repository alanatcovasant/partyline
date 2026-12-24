# Partyline dev: IAM bindings in aura-518012, by hand

This runbook gives the same result as `scripts/bootstrap_iam_dev.sh`, one step at a time, with gcloud or
the Cloud Console. Use the script when you can. Use this when you can't run bash, or when you want to see
each change before making it.

It is **dev only**. It does not touch production, Cloud SQL data, or any Aura resource.

## Who runs this

A project **owner** can run every step. Anyone else needs all of these, because each resource keeps its own
policy:

| Bindings | Role needed to set them |
|---|---|
| 3, 4, 6, 8 (project) | `roles/resourcemanager.projectIamAdmin` |
| 1 (bucket) | `roles/storage.admin` |
| 2 (Artifact Registry repo) | `roles/artifactregistry.admin`. `repoAdmin` is not enough: it can't set the repo's policy. |
| 5 (secret) | `roles/secretmanager.admin` |
| 7 (service account) | `roles/iam.serviceAccountAdmin` |

An owner can also make a single binding for someone else. The script skips any binding that already exists.

## What is already in place

Created by the deployer before this runbook:

| Resource | Name | Notes |
|---|---|---|
| Project | `aura-518012` | Billing linked. Project number `1055364593305`. |
| APIs | run, sqladmin, secretmanager, artifactregistry, cloudbuild, iam | Enabled. |
| Cloud SQL | `partyline-dev` | PostgreSQL 17, `us-east4`, zonal. Public IP on, no authorized networks. Cloud Run reaches it through the Cloud SQL connector. |
| Database | `partyline` | Owned by the app role `partyline`. |
| Secret | `partyline-dev-db-password` | Holds the app role's password. Its value is never written to a file or printed. |
| Artifact Registry | `partyline` in `us-east4` | Docker format. |
| Cloud Build bucket | `gs://aura-518012_cloudbuild` | Created by Cloud Build on first use. |

The runtime service account `partyline-dev-run` was created on 2026-12-24. Step 1 creates it if it is missing.

## What the bindings are for

Each binding is the smallest one that lets a named step work.

| # | Member | Role | On | Why |
|---|---|---|---|---|
| 1 | Compute SA `1055364593305-compute@developer.gserviceaccount.com` | `roles/storage.objectViewer` | bucket `gs://aura-518012_cloudbuild` | Cloud Build reads the uploaded source tarball from this bucket. Without it the build fails with a 403 on `storage.objectViewer`. |
| 2 | Compute SA | `roles/artifactregistry.writer` | repo `partyline` (us-east4) | Cloud Build pushes the built image here. |
| 3 | Compute SA | `roles/logging.logWriter` | project | Cloud Build writes its logs. |
| 4 | Runtime SA `partyline-dev-run@aura-518012.iam.gserviceaccount.com` | `roles/cloudsql.client` | project | The Cloud Run service connects to `partyline-dev` through the Cloud SQL connector. |
| 5 | Runtime SA | `roles/secretmanager.secretAccessor` | secret `partyline-dev-db-password` | The service reads the database password at startup. Only this one secret. |
| 6 | Deployer `user:alan.dennis@covasant.com` | `roles/run.admin` | project | Creates and updates the Cloud Run service, including who may invoke it. |
| 7 | Deployer | `roles/iam.serviceAccountUser` | runtime SA | Lets the deployer run the Cloud Run service as the runtime SA. |
| 8 | Runtime SA | `roles/cloudsql.instanceUser` | project | Logs in to the database with an IAM token (`PARTYLINE_DB_AUTH=gcp-iam`). Not used by password login. |

Rows 1–3 let Cloud Build run. Rows 4–5 let the running service reach its database. Rows 6–7 let the deployer
ship the service. Row 8 is for IAM database login, which also needs the instance flag
`cloudsql.iam_authentication=on` and an IAM database user. Neither this runbook nor the script sets those.

## Before you start

1. Confirm the account you're using. It needs owner, or the roles listed under "Who runs this".

   ```bash
   gcloud auth list
   gcloud config set project aura-518012
   ```

2. Confirm the secret exists. It is the one thing the runbook can't create on your behalf.

   ```bash
   gcloud secrets describe partyline-dev-db-password --project=aura-518012 --format="value(name)"
   ```

   It should print `partyline-dev-db-password`. If it doesn't, stop and tell Alan.

## Steps with gcloud

Set these once in your shell:

```bash
PROJECT=aura-518012
REGION=us-east4
COMPUTE_SA="serviceAccount:1055364593305-compute@developer.gserviceaccount.com"
RUN_SA_NAME=partyline-dev-run
RUN_SA_EMAIL="$RUN_SA_NAME@$PROJECT.iam.gserviceaccount.com"
RUN_SA="serviceAccount:$RUN_SA_EMAIL"
DEPLOYER="user:alan.dennis@covasant.com"
```

### Step 1. Create the runtime service account

If it already exists, the create command fails and you can skip it. Check first:

```bash
gcloud iam service-accounts describe "$RUN_SA_EMAIL" --project=$PROJECT --format="value(email)" 2>/dev/null \
  && echo "already exists" || \
  gcloud iam service-accounts create "$RUN_SA_NAME" --project=$PROJECT \
    --display-name="Partyline dev (Cloud Run runtime)"
```

### Step 2. Let Cloud Build read its source bucket (binding 1)

```bash
gcloud storage buckets add-iam-policy-binding gs://aura-518012_cloudbuild \
  --member="$COMPUTE_SA" --role=roles/storage.objectViewer
```

### Step 3. Let Cloud Build push images (binding 2)

```bash
gcloud artifacts repositories add-iam-policy-binding partyline \
  --project=$PROJECT --location=$REGION \
  --member="$COMPUTE_SA" --role=roles/artifactregistry.writer
```

### Step 4. Let Cloud Build write logs (binding 3)

```bash
gcloud projects add-iam-policy-binding $PROJECT \
  --member="$COMPUTE_SA" --role=roles/logging.logWriter
```

### Step 5. Let the runtime connect to Cloud SQL (binding 4)

```bash
gcloud projects add-iam-policy-binding $PROJECT \
  --member="$RUN_SA" --role=roles/cloudsql.client
```

### Step 6. Let the runtime read its one secret (binding 5)

```bash
gcloud secrets add-iam-policy-binding partyline-dev-db-password --project=$PROJECT \
  --member="$RUN_SA" --role=roles/secretmanager.secretAccessor
```

### Step 7. Give the deployer run.admin (binding 6)

```bash
gcloud projects add-iam-policy-binding $PROJECT \
  --member="$DEPLOYER" --role=roles/run.admin
```

### Step 8. Let the deployer act as the runtime SA (binding 7)

```bash
gcloud iam service-accounts add-iam-policy-binding "$RUN_SA_EMAIL" --project=$PROJECT \
  --member="$DEPLOYER" --role=roles/iam.serviceAccountUser
```

### Step 9. Let the runtime log in to the database with IAM (binding 8)

```bash
gcloud projects add-iam-policy-binding $PROJECT \
  --member="$RUN_SA" --role=roles/cloudsql.instanceUser
```

## Check each binding by hand

`scripts/bootstrap_iam_dev.sh --verify` checks all eight and changes nothing. Without the script, run these
after the steps. Each should print the member you expect. An empty result means the binding is missing.

```bash
# 1. Cloud Build source bucket
gcloud storage buckets get-iam-policy gs://aura-518012_cloudbuild --format=json | grep -A2 objectViewer

# 2. Artifact Registry repo
gcloud artifacts repositories get-iam-policy partyline --project=$PROJECT --location=$REGION --format=json | grep -A2 artifactregistry.writer

# 3. Build logs
gcloud projects get-iam-policy $PROJECT --flatten="bindings[]" --filter="bindings.role=roles/logging.logWriter" --format="value(bindings.members)"

# 4. Cloud SQL client
gcloud projects get-iam-policy $PROJECT --flatten="bindings[]" --filter="bindings.role=roles/cloudsql.client" --format="value(bindings.members)"

# 5. Secret accessor
gcloud secrets get-iam-policy partyline-dev-db-password --project=$PROJECT --format=json | grep -A2 secretAccessor

# 6. Deployer run.admin
gcloud projects get-iam-policy $PROJECT --flatten="bindings[]" --filter="bindings.role=roles/run.admin" --format="value(bindings.members)"

# 7. Deployer actAs on the runtime SA
gcloud iam service-accounts get-iam-policy "$RUN_SA_EMAIL" --project=$PROJECT --format=json | grep -A2 serviceAccountUser

# 8. IAM database login
gcloud projects get-iam-policy $PROJECT --flatten="bindings[]" --filter="bindings.role=roles/cloudsql.instanceUser" --format="value(bindings.members)"
```

Pass means all eight show the member listed in the table above.

## The same steps in the Cloud Console

Use this if you can't run gcloud. The labels may shift slightly between console versions.

1. **Runtime service account (step 1).** IAM & Admin → Service Accounts → **Create service account**. Name it
   `partyline-dev-run`. Skip the optional grant screens. You will add the roles below instead.
2. **Binding 1, build source bucket.** Cloud Storage → Buckets → `aura-518012_cloudbuild` → **Permissions** tab
   → **Grant access**. Principal: `1055364593305-compute@developer.gserviceaccount.com`. Role: **Storage Object Viewer**.
3. **Binding 2, Artifact Registry.** Artifact Registry → Repositories → `partyline` (us-east4) → **Permissions**
   tab → **Grant access**. Principal: the compute SA. Role: **Artifact Registry Writer**.
4. **Bindings 3, 4 and 8, project roles.** IAM & Admin → IAM → **Grant access**.
   - Principal `1055364593305-compute@developer.gserviceaccount.com`, role **Logs Writer**.
   - Principal `partyline-dev-run@aura-518012.iam.gserviceaccount.com`, roles **Cloud SQL Client** and
     **Cloud SQL Instance User**.
5. **Binding 5, secret.** Secret Manager → `partyline-dev-db-password` → **Permissions** tab → **Grant access**.
   Principal: the runtime SA. Role: **Secret Manager Secret Accessor**.
6. **Binding 6, deployer run.admin.** IAM & Admin → IAM → **Grant access**. Principal
   `alan.dennis@covasant.com`. Role **Cloud Run Admin**.
7. **Binding 7, act as the runtime SA.** IAM & Admin → Service Accounts → `partyline-dev-run` → **Permissions**
   tab → **Grant access**. Principal `alan.dennis@covasant.com`. Role **Service Account User**.

Use the **Service Account User** role, not **Service Account Token Creator**. The Token Creator role is broader
and is not needed here.

## Undo, by hand

Removing a binding takes away access. Each line below undoes one step. Run only the lines for steps you
actually made.

```bash
gcloud projects remove-iam-policy-binding $PROJECT --member="$COMPUTE_SA" --role=roles/logging.logWriter
gcloud projects remove-iam-policy-binding $PROJECT --member="$RUN_SA" --role=roles/cloudsql.client
gcloud projects remove-iam-policy-binding $PROJECT --member="$RUN_SA" --role=roles/cloudsql.instanceUser
gcloud projects remove-iam-policy-binding $PROJECT --member="$DEPLOYER" --role=roles/run.admin
gcloud storage buckets remove-iam-policy-binding gs://aura-518012_cloudbuild --member="$COMPUTE_SA" --role=roles/storage.objectViewer
gcloud artifacts repositories remove-iam-policy-binding partyline --project=$PROJECT --location=$REGION --member="$COMPUTE_SA" --role=roles/artifactregistry.writer
gcloud secrets remove-iam-policy-binding partyline-dev-db-password --project=$PROJECT --member="$RUN_SA" --role=roles/secretmanager.secretAccessor
gcloud iam service-accounts remove-iam-policy-binding "$RUN_SA_EMAIL" --project=$PROJECT --member="$DEPLOYER" --role=roles/iam.serviceAccountUser
```

Deleting the service account, the secret, or the Cloud SQL instance is a separate decision. This runbook does
not cover it.

## Troubleshooting

- **`PERMISSION_DENIED` on `setIamPolicy`.** The error names the resource. See "Who runs this" for the role
  that resource needs, or ask an owner to make that one binding.
- **`Secret ... not found`.** Stop. Ask Alan. The secret is created before this runbook.
- **Build still fails with 403 after bindings 1–3.** Wait a minute, since IAM changes can take a little time to
  propagate, then retry. If it still fails, send Alan the exact error text. The build's service account may be
  different from the compute SA, and that would change bindings 1–3.
- **`service account does not exist`.** Step 1 was skipped or failed. Check the email spelling:
  `partyline-dev-run@aura-518012.iam.gserviceaccount.com`.
- **Verification lines print nothing.** The binding is missing. Re-run its step. The steps are idempotent, so
  running them twice is safe.

## Script, for comparison

`scripts/bootstrap_iam_dev.sh` runs steps 1–9 and the checks in one command. It carries on past a refused
binding and exits non-zero if any is missing at the end. `--dry-run` prints the commands without running them.
`--verify` only checks. `--undo` removes the bindings. The commands in this runbook and the script are the same.
