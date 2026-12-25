# ADR: Multi-host portability — provider-neutral runtime, auth, and database contracts

**Date:** 2026-12-21 · **Status:** Proposed · **Issue:** [#115](https://github.com/alanatcovasant/partyline/issues/115)

## Context

Partyline is a low-QPS coordination bus, but it is not a stateless web application. One
FastAPI process serves the MCP Streamable HTTP endpoint, the REST API, the SSE stream, and
the operations SPA; it also owns background asyncio tasks for claim expiry and a dedicated
Postgres `LISTEN` connection. The current implementation is Databricks-native in a small
number of places rather than throughout the domain logic:

- Databricks Apps terminates workspace OAuth before traffic reaches FastAPI. The app has
  no route-authentication middleware of its own.
- `covasant-partyline/app/db.py`, `covasant-partyline/app/notify.py`, `scripts/migrate_schema.py`, and
  `src/covasant_partyline_jobs/main.py` branch between `PARTYLINE_LOCAL`/password and a
  Lakebase credential minted through `databricks-sdk`.
- `deploy.sh` assembles the SPA, client wheel, installer scripts, hosted skills, and VSIX
  directly for `databricks bundle deploy`; the existing `docker-compose.yml` starts only a
  local Postgres service, not the app.
- The CLI, hooks, MCP bridge, installer scripts, and VS Code extension all know how to mint
  a Databricks token. Non-Databricks deployments have no equivalent identity contract.

The cost investigation in #97 found that app compute, not Lakebase, dominates the current
bill. This is a generic problem shape for small always-on internal services that use
Databricks Apps as conventional web/Postgres hosting rather than for Lakehouse compute.
GCP Cloud Run + Cloud SQL is the first implementation target because it is the concrete
cost-reduction path; Azure and AWS remain constrained future targets whose contracts are
defined here but whose live implementation is not required to prove the GCP cost thesis.
A one-off `BACKEND=databricks|gcp` fork would leave Azure, AWS, and self-hosted containers
as new forks waiting to happen. This ADR therefore defines the narrow provider-neutral
contracts that let one codebase and one container build run on five targets without
changing the messaging, claims, sprint, work-queue, progress, or validation-queue domain
logic.

## Decision 1 — One application artifact, five constrained targets

We will keep one FastAPI application and one multi-stage OCI build definition. Portability
is expressed through configuration and small provider plug-ins, not parallel application
implementations.

The supported targets are:

1. **OCI container / Docker Compose** for local, VM, and Kubernetes-style self-hosting.
2. **GCP Cloud Run + Cloud SQL for PostgreSQL + Cloud Run Jobs** — first cloud target.
3. **Azure Container Apps + Azure Database for PostgreSQL Flexible Server + ACA Jobs**.
4. **AWS ECS Fargate behind an ALB + Amazon RDS for PostgreSQL + EventBridge tasks**.
5. **Databricks Apps + Lakebase + Databricks Asset Bundle jobs** — preserved with no
   regression for existing deployments.

Every production target runs **exactly one application replica receiving traffic and one
uvicorn worker** in steady state. This is not a tuning preference; it is a correctness
invariant while MCP Streamable HTTP session state is process-local. The SSE subscriber
registry is process-local too, but it is not an independent hard scaling blocker: Postgres
`NOTIFY` already reaches every `LISTEN`ing replica. Treating SSE as the blocker would
misdiagnose the future scale-out work; MCP session affinity, singleton background work,
and backpressure semantics are the real constraints. Horizontal scaling is explicitly out
of scope for #116–#120.

### Target capability and constraint matrix

| Contract | Docker Compose / OCI | GCP Cloud Run + Cloud SQL | Azure Container Apps + Flexible Server | AWS ECS Fargate + RDS | Databricks Apps + Lakebase |
|---|---|---|---|---|---|
| Application replicas | one container; no replica scaling | manual scaling `--scaling=1` (fixed service-level instance count); revision-level `--min-instances` forbidden; service-level `--min=1`/`--max=1` autoscaling is not exact enough for production | `minReplicas=1`, `maxReplicas=1`, single-revision mode | `desiredCount=1`; deployment settings must not overlap two tasks | one app instance; no autoscale |
| CPU for background tasks | normal container CPU | instance-based billing / `--no-cpu-throttling` required; manual scaling `--scaling=1` keeps one listener warm | normal container CPU while replica runs | normal Fargate task CPU | normal app process CPU |
| SSE timeout shape | no platform-imposed timeout unless a proxy adds one | hard per-request maximum 3600 s; set `--timeout=3600`, reconnect before/after expiry | default ingress has a 240 s idle timeout; premium ingress idle timeout is configurable 4–30 min. End-to-end bytes reset it, so the 15 s heartbeat is load-bearing | ALB idle timeout configurable 1–4000 s; set 3600 s initially. Heartbeats keep it idle-alive; there is no ALB total request clock | platform proxy behavior is already tolerated; clients reconnect |
| Required database path | direct Postgres, normally port 5432 | direct Cloud SQL or Cloud SQL connector/proxy. The proxy is a secure forwarder, not transaction multiplexing, so session state is preserved | direct port 5432. Do not use the built-in PgBouncer port 6432 in its default transaction mode | direct RDS endpoint. Do not use RDS Proxy for this workload | direct Lakebase endpoint |
| Database auth plug-in | `password` | `gcp-iam` preferred, `password` allowed | `azure-entra` preferred, `password` allowed | `aws-rds-iam` preferred, `password` allowed | `lakebase` |
| Primary route auth | `none` only for loopback/local development; otherwise `oidc` and/or `bearer` behind TLS | `iap` for Google-identity browser/machine ingress, with `oidc,bearer` where split/pass-through ingress is deployed | `azure-easyauth` for browser sign-in plus `oidc,bearer` for machine traffic | `aws-alb` for browser traffic plus `oidc,bearer` for machine traffic on split ALB rules | `databricks-proxy` legacy compatibility mode |
| Scheduled retention | same image as a one-shot container or cron | Cloud Run Job + Cloud Scheduler | ACA scheduled job | EventBridge Scheduler -> one-shot ECS task | existing DAB job |
| Cost attribution | `application_name` in Postgres plus container labels | `application_name` + GCP labels | `application_name` + Azure tags | `application_name` + AWS tags | `application_name` + Databricks billing tags |
| Zero-manual-step entrypoint | `docker compose up -d --build` | `./deploy-gcp.sh <project> <region> [env]` | `./deploy-azure.sh ...` | `./deploy-aws.sh ...` | existing `./deploy.sh <profile> <target>` |

AWS App Runner is **not** a supported target. Its documented hard limit is a total 120
seconds per HTTP request, including response writes; that terminates SSE and long MCP
streams regardless of heartbeat bytes. The service is also no longer open to new AWS
customers. ECS Fargate behind an ALB is the portable AWS shape.

Azure's premium ingress is optional, not part of the cost-minimal target: it requires a
workload-profile environment with at least two ingress nodes merely to raise the idle
window. Because Partyline emits end-to-end heartbeat bytes every 15 seconds, the default
240-second idle window is sufficient provided streaming is not buffered; the live Azure
validator must prove that behavior rather than infer it from a successful final response.

## Decision 2 — Process, SSE, and background-task runtime contract

### Single-replica invariant

The implementation issues must encode the invariant in infrastructure, not merely document
it:

- Cloud Run: use manual scaling `--scaling=1`, a fixed service-level instance count.
  Do not substitute service-level `--min=1`/`--max=1` autoscaling: Cloud Run documents
  that even a maximum can be exceeded briefly during a traffic spike, and revision-level
  limits are per revision. Do not set revision-level `--min-instances`: tagged or
  no-traffic revisions can otherwise stay warm independently. Under manual scaling,
  revision-level minimum/maximum settings are ignored for traffic-serving revisions,
  but traffic-tag-only revisions can still start in response to tag traffic.
- Azure Container Apps: `minReplicas=1`, `maxReplicas=1`, and single-revision mode.
- ECS/Fargate: `desiredCount=1`. Prefer a brief cutover with `maximumPercent=100` and
  `minimumHealthyPercent=0` over overlapping two active generations during deployment.
  Partyline can tolerate seconds of deploy downtime more easily than ambiguous MCP
  session ownership or duplicate background work.
- Docker Compose/Kubernetes-style self-hosting: one pod/container; a Kubernetes manifest
  must use `replicas: 1` and a `Recreate`-style rollout rather than overlapping replicas.

Sticky sessions are not a substitute. An MCP session can span multiple HTTP requests, and
cookies/affinity do not repair process-local session state after a restart or a missed
cookie. The only correct scale-out path is the future work described below.

### Revision rollout, drain, and MCP session replacement

The invariant is about concurrent logical serving, not a claim that a managed platform can
never run two physical processes for a few seconds. Cloud Run starts the new revision
before moving traffic and lets in-flight requests on the old revision finish; revision-level
instance limits are per revision. ACA single-revision mode also has a termination window.
Therefore deployment automation must not use traffic splitting, canaries, or blue/green
MCP traffic. Exactly one revision receives 100% of new traffic in steady state.

A short drain of old SSE streams is not by itself split-brain for durable coordination
state: Postgres rows remain authoritative, `NOTIFY` reaches every listener, and the claim
expiry sweep uses row locking/idempotency. It is still operationally undesirable to let an
old revision drain for up to the SSE maximum because it continues old-code background work
and delays security/fix rollout. The contract is:

1. On `SIGTERM`, the app stops accepting new work, closes SSE/MCP streaming responses
   promptly (target <=5 s), closes LISTEN/pool connections, and exits inside the platform
   grace period (about 10 s on Cloud Run and 30 s by default on ACA). It must not wait for
   the natural `PARTYLINE_SSE_MAX_CONNECTION_SECONDS` lifetime. The shutdown signal must be
   wired directly into stream generation/connection cancellation; relying only on FastAPI
   lifespan cleanup after uvicorn has waited for long-lived responses is too late.
2. MCP sessions are disposable. On transport close, missing/expired session, or a
   session-scoped 4xx, the client bridge reinitializes the MCP session once with a fresh
   credential before surfacing failure. This is separate from `/api/stream` reconnecting.
3. The GCP production deploy path shifts 100% of traffic to a healthy new revision, does
   not leave traffic tags on superseded revisions, waits only a bounded non-stream drain
   window (at most 10 seconds) for ordinary short requests, and then deletes those
   no-traffic revisions (or equivalently terminates their instances) rather than leaving
   long-lived SSE revisions to drain for up to 55 minutes. It deliberately does not wait
   for natural SSE expiry. Because deletion can still drop an in-flight non-stream write
   whose response is lost, implementation must not blind-retry non-idempotent writes;
   retry-safe write operations need idempotency keys or server-side duplicate detection
   before they are retried automatically.
   Rollback redeploys the immutable prior image/config instead of relying on a retained
   live revision. This deliberately trades slower rollback for one unambiguous serving
   generation; clients are already required to reconnect and catch up.
4. Validators must not treat a successful deploy command as proof of this behavior. They
   must check manual scaling mode/count and observe reconnect/catch-up across a test
   revision rollout or a forced stream close.

### CPU and liveness

The app performs work outside individual HTTP requests:

- the async `NotifyHub` holds `LISTEN partyline` and reconnects it;
- `_claim_expiry_loop` sweeps expired claims and emits wake events;
- connection-pool maintenance, telemetry batching, and SSE keep-alives are asynchronous.

Cloud Run's default request-based billing disables or severely throttles CPU outside
requests, so it is invalid for this service even though SSE streams are technically
requests. GCP deployments must use instance-based billing plus manual scaling
`--scaling=1` because that pair preserves one continuously running listener for webhook
handling and claim-expiry behavior. Despite the name, manual scaling is declarative
configuration applied by the deploy script, not a manual operating step. A dev deployment
may use autoscaling/scale-to-zero only as an explicit cost/latency tradeoff.

### SSE is a wake-up, not the durable delivery mechanism

Postgres rows and read cursors are the durable delivery mechanism. SSE is an at-most-once
wake-up optimization. Therefore instance rotation, deploys, proxy timeouts, and network
partitions are normal events, not exceptional failures. At the client processing layer,
wake-up plus catch-up is effectively at-least-once: a reconnect can replay a message the
client saw but had not durably acknowledged/processed. Clients must dedupe by durable
message id and make message handling idempotent before treating the stream as consumed.

The target client behavior is:

1. Re-mint or reload the auth token on every reconnect, never only at process startup.
2. Reconnect with bounded exponential backoff and jitter.
3. After every reconnect, perform one durable catch-up read (`unread` / `get_unread` for
   the configured agent) before relying on newly pushed SSE events.
4. Treat a platform close as expected; do not surface it as a user-visible failure unless
   reconnects repeatedly fail.

The server already emits an SSE comment keep-alive approximately every 15 seconds. That
heartbeat becomes contractual:

- `PARTYLINE_SSE_HEARTBEAT_SECONDS` default **15**, valid integer range **1–30** on
  proxied targets.
- `PARTYLINE_SSE_MAX_CONNECTION_SECONDS` default **3300**, valid integer range **30–3600**,
  and it must be greater than the heartbeat. Production targets with lower hard timeouts
  clamp lower. A server-initiated close before the platform deadline gives clients a
  deterministic reconnect point and avoids a race with the proxy. Invalid integers,
  non-integers, or contradictory values are startup errors.
- SSE responses must not be compressed or buffered by any middleware/ingress. The live
  validators must measure first-byte/frame timing, not only final content.

```mermaid
sequenceDiagram
    autonumber
    participant W as Watcher client
    participant A as Partyline app
    participant D as PostgreSQL
    participant P as Publishing agent

    W->>A: GET /api/stream
    A->>D: LISTEN partyline on dedicated connection
    loop every 15 seconds
        A-->>W: SSE comment keep alive
    end
    P->>A: POST /api/messages
    A->>D: INSERT message plus NOTIFY
    D-->>A: NOTIFY partyline
    A-->>W: SSE data event
    alt platform timeout or deploy rotation
        A--xW: stream closes
        W->>W: backoff and re-mint token
        W->>A: reconnect GET /api/stream
        W->>A: catch-up unread query
        A-->>W: durable unread backlog
    end
```

### Future horizontal-scale boundary

If horizontal scale ever becomes necessary, it is a separate ADR and migration:

1. externalize or make MCP Streamable HTTP sessions stateless/shared;
2. validate the per-replica LISTEN consumer fan-out and slow-consumer/backpressure
   semantics (or replace fan-out with a shared broker);
3. leader-elect singleton background jobs, preferably with a Postgres advisory lock;
4. prove idempotency of claim-expiry and event fan-out under duplicate execution;
5. load-test database connection counts and pool sizing.

Until those exist, infrastructure that permits a second concurrent app replica is a bug.

## Decision 3 — PostgreSQL is the portability boundary; session fidelity is mandatory

The application requires real PostgreSQL session semantics:

- native `LISTEN`/`NOTIFY` on a long-lived dedicated connection;
- session-scoped `SET application_name` / `application_name` connect attributes for cost
  and activity attribution;
- ordinary transactions, constraints, indexes, and DDL migrations;
- no dependence on Databricks-only SQL features.

This rules out transaction-mode connection multiplexers for application connections:

- Azure Flexible Server's built-in PgBouncer listens on port 6432 and defaults to
  transaction pooling. Transaction pooling cannot preserve `LISTEN` or session-scoped
  settings across transaction boundaries. Connect to direct Postgres port 5432.
- RDS Proxy for PostgreSQL has no session-pinning filters. `SET` and `LISTEN` pin client
  sessions to backing connections, destroying the multiplexing benefit and creating
  capacity/availability failure modes. Connect directly to the RDS endpoint.
- Cloud SQL Auth Proxy/connectors are acceptable because they forward secure connections
  rather than transaction-multiplexing them. Cloud SQL Managed Connection Pooling already
  exists for qualifying Enterprise Plus instances and defaults to transaction mode, so it
  must not be enabled for Partyline in the MVP. Session mode would preserve the relevant
  semantics but is unnecessary for this low-connection workload and requires a separate
  validation decision.
- Lakebase exposes `status.hosts.host` as the direct endpoint and may also expose
  `read_write_pooled_host`; the pooled host is transaction-mode PgBouncer and is prohibited
  for application runtime, migration, LISTEN, and job connections. Implementers must copy
  only `status.hosts.host`.
- Azure port 6432 is prohibited as an intentionally conservative guardrail even though
  port numbers are not inherently pooler semantics outside Azure. No supported target needs
  that port for the app; an exotic self-hosted pooler deployment can expose a different
  port after a separate design review.

Managed PostgreSQL must be PostgreSQL 16 or newer; use PostgreSQL 17 where available to
match Lakebase/local development parity. The schema does not require a vendor fork.

### Unified database credential provider

All four database consumers must use the same credential and connection-seam
implementation:

1. the synchronous request pool in `covasant-partyline/app/db.py`;
2. the async `LISTEN` connection in `covasant-partyline/app/notify.py`;
3. schema migration in `scripts/migrate_schema.py`;
4. jobs in `src/covasant_partyline_jobs` (retention today, future jobs later).

Conceptually the provider contract is:

```python
class DBCredentialProvider(Protocol):
    name: str

    def connect_kwargs(self) -> dict:
        """Return fresh psycopg connection keyword arguments for one physical connection."""

    def expiry_epoch_seconds(self) -> float | None:
        """When the currently cached credential stops being valid for new logins, if known."""

    def max_connection_lifetime_seconds(self) -> int:
        """Conservative pool/LISTEN recycling policy for this provider."""
```

Implementations may hide cloud SDKs behind lazy imports. The critical behavioral contract
is stronger than the exact class shape: **no physical connection may be attempted with an
expired cached credential**. Cloud IAM tokens are login credentials; expiry does not
terminate an already-established PostgreSQL session merely because time passes. Shorter
pool/LISTEN lifetimes are a conservative rotation and failure-recovery policy, not a
substitute for fresh-token logic.

`PARTYLINE_DB_AUTH` values:

| Value | Credential behavior | Required configuration | Notes |
|---|---|---|---|
| `password` | static `PGPASSWORD` or password embedded in `DATABASE_URL` | user, host, and database through either `DATABASE_URL` or discrete `PG*` settings | default for Docker/local and supported everywhere as a fallback |
| `lakebase` | `postgres.generate_database_credential` through lazy `databricks-sdk` | `ENDPOINT_NAME` plus Databricks runtime credentials | existing Databricks behavior; SDK not required for other modes |
| `gcp-iam` | Google OAuth2 access token as the DB password, or the Google-maintained Cloud SQL Python connector/Auth Proxy integration that refreshes it automatically | runtime service account, Cloud SQL IAM DB user plus database grants and `roles/cloudsql.instanceUser` (`cloudsql.instances.login`) | automatic IAM through the Python connector/proxy is preferred where its psycopg integration is validated; manual OAuth login tokens use least-privilege scope `https://www.googleapis.com/auth/sqlservice.login` (the scope produced by `gcloud sql generate-login-token`) and are short-lived, normally about one hour. Cloud SQL IAM database authentication requires SSL/TLS; connector/proxy mTLS or direct verified TLS is therefore part of the credential path, not optional hardening |
| `azure-entra` | Entra access token for the PostgreSQL resource as the DB password | managed identity or explicit workload identity, Entra DB user | commercial-cloud scope `https://ossrdbms-aad.database.windows.net/.default`; read expiry from the token response rather than hard-coding one lifetime |
| `aws-rds-iam` | SigV4 RDS authentication token as the DB password | task role with `rds-db:connect`, IAM-enabled DB user | tokens are valid 15 minutes and are generated for the same host, port, and DB user used for the physical connection; recycle policy must be <=600 s even though established sessions are not killed at token expiry |

Provider selection is explicit. Resolution when unset is only for backward compatibility.
A whitespace-only `PARTYLINE_DB_AUTH` is set-but-empty and fails startup rather than
triggering legacy inference:

1. `PARTYLINE_DB_AUTH` set -> use it, fail fast if its required settings are absent;
2. else `ENDPOINT_NAME` present -> `lakebase`;
3. else `PARTYLINE_LOCAL=true` or password material present -> `password`;
4. else startup fails with an actionable error. There is no silent fallback.

An operator- or provisioning-supplied `ENDPOINT_NAME` is explicit input and selects
`lakebase` when `PARTYLINE_DB_AUTH` is unset. The separate legacy compiled-in production
`ENDPOINT_NAME` fallback used when the environment variable is absent is a Databricks
compatibility shim, not part of the portable contract. It may apply only when Databricks
Apps runtime markers are present; outside Databricks it must not make an otherwise
password/IAM deployment resolve to `lakebase`. New target provisioning must supply
`ENDPOINT_NAME` (or omit it outside `lakebase`) explicitly.

### Database URL and `PG*` contract

Canonical server configuration is standard PostgreSQL environment configuration:

| Variable | Contract |
|---|---|
| `DATABASE_URL` | Optional canonical URL form. It must include host, database name, and percent-decodable user. It is mutually exclusive with discrete `PGHOST`, `PGPORT`, `PGDATABASE`, and `PGUSER`; setting both is a startup error rather than an ambiguity. `PGPASSWORD` may supply the password when the URL omits one, and `PGSSLMODE` may supply sslmode when the URL omits it; conflicting duplicate values are startup errors, as are malformed/non-UTF-8 percent-encoding and duplicate `sslmode` query parameters. Treat the URL as a secret when it embeds a password. Cloud IAM modes must not carry a static URL password or `PGPASSWORD`; provider-generated login material is authoritative. |
| `PGHOST` | Required when `DATABASE_URL` is absent. For cloud deployments this is the direct database endpoint or local connector endpoint. |
| `PGPORT` | Default `5432`, integer 1–65535. Port `6432` is prohibited as the intentionally conservative transaction-pooler guardrail described above. |
| `PGDATABASE` | Required outside Lakebase when no URL is present. In `lakebase` mode, the historical default remains `databricks_postgres` for backward compatibility. |
| `PGUSER` | Required when `DATABASE_URL` is absent. Runtime and migration roles may differ; for Cloud SQL IAM service accounts use the Cloud SQL database username form `service-account-name@project-id.iam` (the `.gserviceaccount.com` suffix is omitted), not the raw IAM email. That username must be lowercase and at most 63 characters after suffix omission. Provisioning must add/map the IAM database user and grant `roles/cloudsql.instanceUser` (which includes `cloudsql.instances.login`); a project IAM binding alone does not create database-role grants. |
| `PGPASSWORD` | Required for `PARTYLINE_DB_AUTH=password` unless embedded in `DATABASE_URL`. Invalid for `gcp-iam`, `azure-entra`, and `aws-rds-iam`. Never logged. |
| `PGSSLMODE` | Default `require`, retained as the backward-compatible encryption floor. `disable`, `allow`, and `prefer` off loopback are startup errors unless `PARTYLINE_DB_ALLOW_INSECURE_NONLOOPBACK=true` is explicitly set for controlled private networking. `require` alone is not the approved posture for new direct cloud-database TCP because it does not by itself prove server identity in all configurations: new GCP/Azure/AWS deploy scripts must configure `verify-full` plus the provider/server CA (`PGSSLROOTCERT`) wherever the managed service supports it, and their validators must fail if the effective runtime falls back to `require`. Connector/proxy integrations that perform their own authenticated TLS are the documented exception. |
| `PGSSLROOTCERT` | Optional path to the provider/server CA bundle used by direct `verify-full` connections. It is configuration, not secret material. |
| `PARTYLINE_DB_ALLOW_INSECURE_NONLOOPBACK` | Explicit foot-gun for cleartext/opportunistic PostgreSQL transport off loopback. Never set by cloud production templates. |
| `ENDPOINT_NAME` | Required only for `lakebase`; full Lakebase endpoint resource name. |
| `PARTYLINE_DB_TOKEN_REFRESH_MARGIN_SECONDS` | Default `300`, positive integer. Providers refresh cached login material this far before expiry. When the credential's total validity is shorter than ten minutes, the effective margin is the lesser of this setting and 20% of total validity (minimum 5 seconds); acquisition time is the issuance estimate when the token/provider does not expose `iat`. An expired credential is never used for a new physical connection. |
| `PARTYLINE_AUTO_MIGRATE` | Boolean. Backward-compatible default `true`, but production container targets run explicit owner-role migrations before rollout and set this to `false` in the runtime service. |

### Least-privilege roles

Production target provisioning creates separate roles where the managed service supports
them:

- `partyline_owner`: owns schema objects; used only by migration tasks. It may create,
  alter, and drop objects under the Partyline schema.
- `partyline_runtime`: used by the app. It needs `CONNECT`, schema `USAGE`, table DML, and
  sequence usage. It does not need DDL, `TRUNCATE`, ownership, or broad database
  administration.
- `partyline_job`: used by retention and future batch jobs. Initially it may share runtime
  DML/sequence grants because retention archives and deletes messages; it must not own the
  schema.

The application schema is literally `partyline` (not `public`). Provisioning either
pre-creates that schema owned by `partyline_owner` or grants the owner database `CREATE`
for the initial migration. These role names are permission/group roles; cloud IAM login
identities may have provider-mapped service-account names and inherit these permissions
through role membership where the managed service supports that shape. Table DML alone is
insufficient because the current schema uses many `BIGSERIAL` columns. PostgreSQL sequences
require separate privileges. The reference shape is:

```sql
GRANT CONNECT ON DATABASE partyline TO partyline_runtime;
GRANT USAGE ON SCHEMA partyline TO partyline_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA partyline TO partyline_runtime;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA partyline TO partyline_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE partyline_owner IN SCHEMA partyline
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO partyline_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE partyline_owner IN SCHEMA partyline
  GRANT USAGE, SELECT ON SEQUENCES TO partyline_runtime;
```

Equivalent grants are made for `partyline_job` where its table set initially matches the
runtime role. Default privileges are required because future owner migrations must not
silently create runtime-inaccessible tables/sequences. Managed services that cannot express
exactly these grants must document the closest supported form and the validator must prove
message/event inserts as the runtime role.

Docker Compose may collapse these roles for developer convenience, but cloud deploy scripts
must not. Runtime `PARTYLINE_AUTO_MIGRATE=false` makes the separation enforceable rather
than aspirational.

```mermaid
sequenceDiagram
    autonumber
    participant R as Request pool
    participant N as NotifyHub LISTEN
    participant J as Migration or retention job
    participant P as DBCredentialProvider
    participant I as Cloud identity service
    participant D as PostgreSQL

    R->>P: fresh connection kwargs
    N->>P: fresh connection kwargs
    J->>P: fresh connection kwargs
    alt cached credential near expiry
        P->>I: mint provider credential
        I-->>P: token plus expiry
    end
    P-->>R: unexpired credential
    P-->>N: unexpired credential
    P-->>J: unexpired credential
    R->>D: pooled SQL session with application_name
    N->>D: dedicated LISTEN session
    J->>D: migration or retention transaction
```

## Decision 4 — Authentication, authorization, and agent trust are fail-closed

### Current risk

Today the app is safe on Databricks because the platform proxy blocks unauthenticated
requests before they reach it. The FastAPI process itself does not enforce that boundary.
Moving the same process to a public container endpoint without adding authentication would
expose messaging, claims, work-queue operations, MCP tools, hosted installers, and the SPA.

### Server credential verifiers

`PARTYLINE_AUTH_MODE` is a comma-separated list of credential verifiers with no empty entries. A request succeeds
if any enabled verifier accepts it. Ordering does not weaken verification: every verifier is
fail-closed on its own input, the list must not contain duplicates, and `none` must not be
combined with any authenticated mode because that would make authentication tautological.
Values are:

| Mode | Meaning | Required settings |
|---|---|---|
| `databricks-proxy` | Legacy Databricks Apps edge mode. The platform has already authenticated the request. | valid only when strong Databricks Apps runtime markers are present; retained for backward compatibility |
| `oidc` | Validate `Authorization: Bearer <jwt>` using issuer discovery or explicit JWKS, `iss`, `aud`, `exp`, `nbf`, and signature | `PARTYLINE_OIDC_ISSUER` and `PARTYLINE_OIDC_AUDIENCE`; optional `PARTYLINE_OIDC_JWKS_URL` |
| `bearer` | Constant-time match against one or more configured shared bearer tokens, optionally labeled for audit | `PARTYLINE_BEARER_TOKENS` or preferably `PARTYLINE_BEARER_TOKENS_FILE` |
| `iap` | Validate GCP IAP's signed `x-goog-iap-jwt-assertion` JWT, including signature, issuer, audience, and expiry | `PARTYLINE_IAP_AUDIENCE` |
| `azure-easyauth` | Validate the EasyAuth-forwarded Microsoft Entra ID token in `X-MS-TOKEN-AAD-ID-TOKEN` as a normal OIDC JWT | `PARTYLINE_AZURE_EASYAUTH_ISSUER` and `PARTYLINE_AZURE_EASYAUTH_AUDIENCE`; optional `PARTYLINE_AZURE_EASYAUTH_JWKS_URL` |
| `aws-alb` | Validate the ALB-signed `x-amzn-oidc-data` JWT and its ALB signer identity | `PARTYLINE_ALB_SIGNER_ARN`, `PARTYLINE_ALB_ISSUER`, and `PARTYLINE_ALB_CLIENT_ID` |
| `none` | No application authentication | local development only; guarded as described below |

All HTTPS issuer/JWKS endpoint settings in these modes reject userinfo, query, and
fragment components; path components are valid because several issuers are tenant/path
scoped. JWT validation uses a maintained JWT/JWKS library such as PyJWT's `PyJWKClient`
with its crypto extra. The implementation must not hand-roll signature validation and
#117 must declare that dependency directly rather than relying on transitive packages.
Unless a platform-specific verifier in this decision documents a tighter value, clock skew tolerance
is at most 60 seconds and is passed explicitly to the JWT library, not left as an
unbounded library default.

#### Generic OIDC details

`PARTYLINE_OIDC_ISSUER` is an exact HTTPS issuer URL without userinfo, query, or fragment.
For configuration convenience one trailing slash is stripped; that canonical issuer is the
value tokens must carry in `iss`. Discovery uses
`<canonical-issuer>/.well-known/openid-configuration`, requires the discovered metadata's
`issuer` to equal the canonical issuer exactly, and requires the discovered `jwks_uri` to
be HTTPS. `PARTYLINE_OIDC_JWKS_URL` may override discovery and must also be HTTPS.
`PARTYLINE_OIDC_AUDIENCE` is a comma-separated list of accepted audience values with no
empty entries. A token is accepted only when its `aud` intersects that configured set. Signature verification passes an explicit asymmetric
algorithm allowlist to the JWT library (`alg=none` and shared-secret HMAC acceptance are
prohibited) and honors JWKS key rotation/cache expiry rather than pinning the first fetched
key forever. Cognito machine tokens that carry only `client_id` are not audience-proof for
this API. Client-credentials/custom-scope tokens do not automatically acquire an `aud`
merely because a resource server exists; RFC 8707 resource binding is a managed-login/user
flow feature, not a generic machine-token fix. Cognito machine deployments therefore use
server-side `bearer` auth in the MVP (the client may resolve that shared token through
`exec` or `tokenFile`) unless #120 explicitly adds a Cognito-specific
issuer+client-id+required-scope verifier.

#### GCP IAP details

The IAP verifier is not generic OIDC discovery. It validates `alg=ES256`, uses the token
`kid` against Google's IAP public keys (`https://www.gstatic.com/iap/verify/public_key-jwk`
or the equivalent key dictionary), requires issuer `https://cloud.google.com/iap`, validates
`exp`/`iat` with documented skew, and requires `aud` to equal `PARTYLINE_IAP_AUDIENCE`
exactly. For direct Cloud Run IAP the audience form is
`/projects/<PROJECT_NUMBER>/locations/<REGION>/services/<SERVICE_NAME>`; load-balancer
backend-service audiences use their numeric backend-service-id form. The deployment must
print/persist the exact audience it configures rather than deriving it ambiguously.

Machine callers behind direct IAP must use an authentication shape IAP accepts. Service-to
service OIDC tokens whose `aud` is the Cloud Run service URL fail IAP audience validation;
#119 must configure a custom OAuth client/`programmatic_clients` entry and set the client
provider audience to that OAuth client ID, or use one of the documented default-client
service-account shapes: a signed service-account JWT, or a service-account OAuth access
token requested with `openid` plus `https://www.googleapis.com/auth/userinfo.email`. IAP
invokes Cloud Run using `X-Serverless-Authorization`, and Cloud Run strips that signature
before the user container. The application must therefore treat
the signed IAP assertion as the browser/machine identity proof; it must not try to validate
`X-Serverless-Authorization` as an end-user credential or assume the original bearer
`Authorization` header is preserved behind IAP.

#### Azure EasyAuth details

Azure Container Apps EasyAuth is a browser convenience and edge defense layer, not proof by
virtue of unsigned principal headers. The supported application verifier uses the token
store's `X-MS-TOKEN-AAD-ID-TOKEN` header and validates it as an OIDC JWT against
`PARTYLINE_AZURE_EASYAUTH_ISSUER` and `PARTYLINE_AZURE_EASYAUTH_AUDIENCE` (normally the
Entra app registration client ID). `X-MS-CLIENT-PRINCIPAL-NAME` and
`X-MS-CLIENT-PRINCIPAL-ID` may decorate audit output only after that signed token validates;
they are never independent proof. EasyAuth token store must be enabled for this mode. A
browser request that has only principal headers and no verifiable ID-token header is rejected.

For a combined browser + machine deployment, configure EasyAuth to **allow unauthenticated
requests** rather than require authentication at the edge. The unauthenticated SPA shell may
load without data and redirect the human operator through `/.auth/login/aad`; API/MCP calls
still fail closed until EasyAuth forwards verifiable identity material. Machine bearer/OIDC
callers and HMAC webhooks likewise reach the application's fail-closed verifier. The Azure
live validator must prove that the chosen EasyAuth configuration forwards the original
machine `Authorization` header. If it does not, machine/webhook traffic must use a
deliberate split host/path that bypasses EasyAuth but not application authentication.

#### AWS ALB details

The ALB verifier trusts only `x-amzn-oidc-data`; the unsigned `x-amzn-oidc-accesstoken` and
`x-amzn-oidc-identity` legacy headers are ignored. Validation is exact:

1. decode the JWT header without trusting it;
2. require `alg=ES256` and a `kid` matching `^[A-Za-z0-9_-]{1,128}$` so it is one
   literal key-endpoint path segment and cannot alter that path through slash, dot,
   percent-encoding, or query/fragment characters;
3. require header `signer` to exactly equal `PARTYLINE_ALB_SIGNER_ARN` before using `kid`;
4. derive the commercial AWS region from that signer ARN and fetch/cache the public key from
   the literal `kid` path segment of
   `https://public-keys.auth.elb.<region>.amazonaws.com/<kid>`;
5. verify the JWT signature and validate header `exp` explicitly with clock skew (ALB puts
   `iss`, `client`, and `exp` in the JWT header rather than as ordinary payload claims, so
   a generic JWT library's registered-claim validation is not sufficient by itself);
6. require header `iss` to equal `PARTYLINE_ALB_ISSUER` and header `client` to equal
   `PARTYLINE_ALB_CLIENT_ID`;
7. if payload `iss` or `exp` is present, require it to agree with the validated header value;
   a conflict is rejection rather than an implementation-defined precedence choice;
8. require a non-empty payload `sub` and normalize the principal from verified payload claims.

GovCloud/custom key endpoints are out of MVP scope. AWS browser and machine traffic should
normally use split ALB host rules: the browser host performs `authenticate-oidc` then
forwards; the machine/webhook host forwards without ALB authentication so application
`oidc`, `bearer`, and HMAC verification can operate. Both rules may target the same single
ECS service. The target security group must accept traffic only from the ALB security group.

#### Bearer-token syntax and rotation

`PARTYLINE_BEARER_TOKENS` is a comma-separated list of entries with no empty entries;
each entry is either a raw token or `label:token`. Labels match `^[a-z][a-z0-9-]{0,63}$`
and are audit labels only.
Tokens use the RFC 6750 bearer b64token alphabet, are unique, and must not be empty;
deployment templates generate at least 32 random bytes per token.
`PARTYLINE_BEARER_TOKENS_FILE` is a UTF-8 file with the same entry syntax, one entry per
line, ignoring blank lines and `#` comment lines. Duplicate labels or tokens are startup
errors. The two source settings are alternatives; setting both is a startup error.

The server re-reads and reparses the bearer file for bearer authentication rather than only
loading it once at process start, so a mounted-secret rotation does not require a restart.
If the file becomes unreadable or malformed, bearer verification fails closed for subsequent
bearer attempts; other enabled verifiers are unaffected. Env-var secret material is supported
for platform compatibility, but a mounted file is preferred because it can be rotated without
rebuilding the image.

### Authorization after authentication

Authentication proves that a credential is genuine; it does not by itself prove membership
in this Partyline fleet. Federated modes (`oidc`, `iap`, `azure-easyauth`, and `aws-alb`)
therefore require an explicit authorization decision at startup. The allowlist shape may
use principals, domains, or both (a principal passing either list is authorized); the
allow-any shape is mutually exclusive with allowlists:

| Variable | Exact contract |
|---|---|
| `PARTYLINE_AUTHZ_ALLOWED_PRINCIPALS` | comma-separated typed principals with no empty entries. `sub:<subject>` is exact and case-sensitive, but because `sub` is issuer-scoped this unqualified form is valid only when one federated verifier is enabled. With multiple federated verifiers use issuer-qualified `sub:<issuer>#<subject>` (`#` is the reserved delimiter; issuer URLs themselves must not contain fragments). `email:<email>` matches verifier-classified controlled/verified email-style identity case-insensitively. The portable claim mapping is exact: generic `oidc` uses `email` only when `email_verified` is boolean true; IAP uses its signed `email`; EasyAuth uses `preferred_username` or `upn`; MVP `aws-alb` does not authorize by email unless #120 adds an IdP-specific claim policy. User-controlled unverified email claims are not authorization input. Untyped entries are invalid. |
| `PARTYLINE_AUTHZ_ALLOWED_DOMAINS` | comma-separated exact lowercase DNS domains with no empty entries. A verifier-classified email-style principal (the same mapping as `email:`) must end in `@<domain>` (domain comparison case-insensitive), or an IdP-controlled verified `hd` claim must exactly equal `<domain>`. Wildcards and subdomain implication are not supported. |
| `PARTYLINE_AUTHZ_ALLOW_ANY_VERIFIED=true` | explicit acknowledgement that the enclosing platform tenant/IAP/ALB/app-registration membership is the authorization boundary. It is invalid to combine this with either allowlist because the semantics would be contradictory. |

Bearer tokens and legacy Databricks platform access are already possession/platform
authorization boundaries, so these variables are not required for `bearer`-only or
`databricks-proxy`-only deployments. In combined modes a valid bearer credential is
authorized by possession, while federated principals still pass the configured federated
authorization check. Authentication failure is `401`; an authenticated but unauthorized
federated principal is `403`.

### Agent identity trust model

Partyline is deliberately **fleet-trusted** in the MVP: authorization establishes that a
principal may use the shared coordination bus, but it does not bind that principal to any
self-declared `agent_id`. A verified user or machine credential can write as any fleet agent
id. This matches the existing collaborative operating model and avoids implying a security
boundary that does not exist. Do not expose a Partyline deployment to a principal that
should not be able to act as any fleet agent. Per-agent ownership, delegation, and write
restrictions are future hardening work, not part of #116–#120.

### Startup resolution and fail-closed guard

Strong Databricks runtime detection requires at least two independent app-specific markers
among `DATABRICKS_APP_NAME`, `DATABRICKS_APP_URL`, and `DATABRICKS_APP_PORT`. Generic
workspace variables such as `DATABRICKS_HOST` or `DATABRICKS_WORKSPACE_ID` do not count
because they may be present in an ordinary CLI/development environment. A single lookalike
variable is not enough.

When `PARTYLINE_AUTH_MODE` is unset:

1. if both `PARTYLINE_LOCAL=true` and strong Databricks Apps runtime markers are present,
   refuse startup as contradictory runtime configuration;
2. when `PARTYLINE_LOCAL=true`, resolve to `none` for local development;
3. on a strongly detected Databricks Apps runtime, resolve to `databricks-proxy` for
   backward compatibility;
4. otherwise refuse startup with an error naming the missing setting.

Additional guards:

- `none` on a non-loopback bind is invalid unless `PARTYLINE_LOCAL=true` or the explicit
  foot-gun `PARTYLINE_ALLOW_UNAUTHENTICATED=true` is set. Docker's internal `0.0.0.0` bind
  is acceptable in the local Compose template because that template publishes only to
  loopback (for example `127.0.0.1:8080:8000`) and explicitly sets `PARTYLINE_LOCAL=true`;
  the publisher setting is deployment evidence, not something the container can infer. Real
  auth is the alternative for any non-loopback-reachable deployment.
- `databricks-proxy` outside a strongly detected Databricks Apps runtime fails startup.
- Federated verifiers without their required issuer/audience/signer settings, or without
  the authorization decision above, fail startup.
- `bearer` with no token source, malformed token entries, or a missing/unreadable/malformed
  token file fails startup.
- Unknown mode names and non-boolean values for boolean startup settings fail startup.

### Proxy-header trust boundary

There are two different uses of identity headers:

1. **authentication proof** — accepted only when cryptographically validated or when a
   legacy platform boundary is explicitly configured;
2. **audit/display decoration** — may populate `/api/whoami` or `messages.author` only when
   the header source is trusted.

Unsigned headers are never proof by themselves:

- `X-Forwarded-*` is trivially spoofable on a direct request.
- Azure EasyAuth `X-MS-CLIENT-PRINCIPAL*` is useful after EasyAuth, but it is not a signed
  application-level credential.
- IAP's unsigned `x-goog-authenticated-user-*` headers are not a substitute for validating
  `x-goog-iap-jwt-assertion`.
- AWS ALB `x-amzn-oidc-accesstoken` and `x-amzn-oidc-identity` are unsigned; only
  `x-amzn-oidc-data` is signed and it still requires the verifier above.

`PARTYLINE_TRUST_PROXY_HEADERS=true` only enables parsing of unsigned proxy headers for
audit/display. Outside Databricks it must be accompanied by an explicit network boundary
`PARTYLINE_TRUSTED_PROXY_CIDRS`, a comma-separated list of valid IPv4/IPv6 CIDRs evaluated
against the direct TCP peer address, never against a caller-supplied `X-Forwarded-For`
chain. A zero-length prefix such as `0.0.0.0/0` or `::/0` is invalid because it is no
boundary. If either half is missing or malformed, startup fails. The network boundary is
necessary but not sufficient: the trusted proxy must strip client-supplied
forwarding/identity headers before adding its own; if it merely appends or passes them
through, this setting must stay off. In authenticated modes, unauthenticated direct requests carrying spoofed forwarding
headers must still receive no trusted identity.

### Browser, machine, and webhook ingress shapes

The portable rule is that application authentication is mandatory for every non-loopback
deployment. Platform edge auth may add browser convenience or defense in depth, but it must
not block the machine credential classes the deployment intends to support.

- **GCP first implementation:** direct Cloud Run IAP is acceptable when browser and machine
  callers can both use Google identities accepted by IAP, using the exact programmatic
  audience/client configuration described above. The application validates the signed IAP
  assertion and applies fleet authorization. HMAC-only GitHub webhooks cannot
  satisfy IAP, so this shape must either disable push webhook ingestion and use authenticated
  pull/scheduler-based GitHub synchronization, or use a deliberately split load-balancer
  ingress validated in #119. A shared bearer token is not a browser sign-in model.
- **Azure:** use EasyAuth in allow-unauthenticated mode for browser sign-in convenience,
  while application `azure-easyauth`, `oidc`, `bearer`, and webhook HMAC verifiers enforce
  access. If machine `Authorization` pass-through cannot be proven, split machine/webhook
  ingress from the EasyAuth browser path.
- **AWS:** use host- or path-split ALB rules. Browser traffic uses ALB `authenticate-oidc`
  and application `aws-alb`; machine/webhook traffic forwards without ALB authentication to
  application `oidc`/`bearer`/HMAC verification. Do not rely on unsigned ALB headers.
- **Self-hosted:** a reverse proxy terminates TLS for non-loopback browser/machine access.
  Browser sign-in is supported only when that proxy (for example an OIDC-aware reverse
  proxy) authenticates the browser session and injects the resulting ID token as an upstream
  `Authorization: Bearer` credential after stripping client-supplied auth/forwarding headers;
  otherwise the self-hosted MVP is machine/CLI-only and the browser SPA is unsupported.
  Application auth is still mandatory unless the explicit local foot-gun is set.

### Route policy

The table is the application-level policy. An edge may be stricter, but it may not weaken
these rules.

| Route surface | Policy |
|---|---|
| `/api/health` | unauthenticated minimal liveness/readiness response containing at most `status`, `db_configured`, `version`, `git_commit`, and `build_timestamp`; no env dump, secrets, internal hostnames, dependency errors, or build host |
| `/api/webhooks/github` | disabled when `GITHUB_WEBHOOK_SECRET` is absent: the route returns 404 rather than accepting unverified traffic. When the secret is configured, HMAC `X-Hub-Signature-256` is mandatory: compute hex HMAC-SHA256 over the exact raw request body and compare in constant time; missing/bad HMAC -> 401. An empty configured secret is a startup error. GitHub documents a 25 MB webhook payload cap and does not deliver larger events; the application or its ingress must enforce a bounded body read no larger than 25 MiB and return 413 beyond it rather than buffering unbounded attacker-controlled bodies. Authenticated pull/scheduled synchronization is the repair path for events GitHub never delivers. |
| `/api/*` except health/webhook | authenticated and authorized by active mode |
| `/mcp` | authenticated and authorized by active mode |
| `/skills/*`, client wheel/installers, VSIX | authenticated and authorized by active mode, matching current Databricks behavior |
| `/` and static SPA shell assets | may be unauthenticated only as a login/bootstrap shell when the edge allows unauthenticated browser access; the shell contains no coordination data and every data/API call still requires auth. Platforms that require edge auth (Databricks, direct IAP, ALB browser rules) may continue protecting the shell itself. |

### CSRF defense for ambient browser identity

Edge browser modes (`databricks-proxy`, `iap`, `azure-easyauth`, and `aws-alb`) are ambient
cookie/session authority. Platform cookie `SameSite` behavior is not part of the portable
contract, so #117 must add application-level CSRF defense-in-depth for state-changing
requests authenticated through those modes:

- when `Sec-Fetch-Site` is present, accept only `same-origin` or `none`; reject
  `same-site` and `cross-site`;
- when `Origin` is present on a mutating request, it must exactly match the request's
  external origin rather than a substring or suffix;
- do not emit credentialed wildcard/permissive CORS headers for Partyline API/MCP routes in
  the MVP.

The external origin means the scheme, host, and effective port of the platform URL after
trusted-edge normalization. `Host`/`X-Forwarded-*` may inform that reconstruction only
inside the trusted proxy boundary defined above; if the external origin cannot be determined,
ambient state-changing requests carrying `Origin` fail closed rather than skipping the check.

Direct `Authorization` bearer/OIDC machine calls are not ambient browser authority and are
not required to carry browser metadata. The HMAC webhook route remains exempt because its
signature is the CSRF-resistant credential. Browser same-origin SPA calls continue without
a breaking custom-header migration. Live validation must include a same-origin positive
case and a cross-site negative case once #117 implements the middleware.

Successful verification normalizes identity into a server-side principal object used by
`resolve_author` and `/api/whoami`: verified issuer when present, stable subject, display
email/username when present, auth method, and optional bearer label. `messages.author` must
come from verified claims or a trusted boundary, never directly from caller-supplied
forwarding headers.

```mermaid
sequenceDiagram
    autonumber
    participant C as Client CLI bridge or browser
    participant E as Edge proxy or load balancer
    participant A as Partyline app
    participant V as Credential verifier
    participant D as PostgreSQL

    C->>C: resolve auth from config or environment
    C->>E: HTTPS request with bearer OIDC or edge session
    alt platform edge authentication
        E->>E: authenticate and authorize caller
        E->>A: forward request and signed identity material
    else direct application authentication
        E->>A: forward original Authorization header
    end
    A->>V: validate bearer OIDC IAP EasyAuth ALB or legacy edge mode
    alt credential missing or invalid
        V-->>A: reject
        A-->>C: 401 Unauthorized
    else credential valid but not fleet-authorized
        V-->>A: reject authorization
        A-->>C: 403 Forbidden
    else credential valid and authorized
        V-->>A: normalized principal
        A->>D: application query as fleet-trusted agent
        D-->>A: rows
        A-->>C: application response
    end
```

## Decision 5 — Client auth is provider-pluggable and backward-compatible

### Client configuration contract

`.partyline/config.json` and `~/.partyline/user.json` gain an optional top-level `auth`
object. Existing files remain valid. The canonical object is:

```json
{
  "provider": "gcloud",
  "audience": "123456789012-example.apps.googleusercontent.com",
  "impersonateServiceAccount": "partyline-agent@example-project.iam.gserviceaccount.com"
}
```

Fields:

| Field | Applies to | Contract |
|---|---|---|
| `provider` | all | one of `databricks`, `gcloud`, `azure`, `bearer`, `exec`, `none` |
| `profile` | `databricks` | optional nested Databricks profile; overrides legacy top-level `databricksProfile`/`profile` when present |
| `audience` | `gcloud` | required; for direct Cloud Run IAP this is the configured OAuth client ID/audience, not the Cloud Run service URL; the service-URL form is only for non-IAP OIDC-pass-through deployments |
| `impersonateServiceAccount` | `gcloud` | optional service-account impersonation target |
| `resource` / `scope` | `azure` | exactly one required; they are mutually exclusive so token acquisition is unambiguous |
| `tokenEnv` | `bearer` | environment variable name, default `PARTYLINE_TOKEN` only when neither key is written; stores a variable name, never the token itself |
| `tokenFile` | `bearer` | path to a mounted/local secret; mutually exclusive with an explicitly written `tokenEnv` key |
| `command` | `exec` | required argv array for a credential helper, Kubernetes-exec-plugin style |
| `allowInsecureNonLoopback` | `none` | explicit acknowledgement required when an unauthenticated target is not loopback |
| `allowCleartext` | credentialed providers | explicit acknowledgement required when a credentialed provider targets non-loopback cleartext `http://` |

The built-in `gcloud` provider means Google-signed OIDC identity-token acquisition with
the configured audience (including optional service-account impersonation). The two
default-IAP-client service-account shapes described server-side — signed service-account
JWT and OAuth access token with `openid`+`userinfo.email` scopes — are not separate config
providers in the MVP; use `exec` when a deployment chooses one of those shapes.

Provider-specific fields are scoped: a field meaningful only to another provider is a
configuration error rather than ignored input. There is intentionally no generic client
provider named `oidc` in the MVP. `gcloud` and `azure` are concrete OIDC-token acquisition
providers; other identity providers use `exec` because the correct browser, device-code, or
machine-credential flow is IdP-specific. There is also no generic `aws` bearer type: AWS IAM
credentials are SigV4 request-signing material, not portable bearer tokens.

### Effective merge semantics

The user file supplies machine/person defaults and the clone file supplies seat overrides.
Top-level scalar keys merge independently, with the clone value winning over the user value.
The `auth` object is different: it is merged **wholesale**, not field-by-field. If the clone
file has `auth`, that object is the complete auth configuration; otherwise the user file's
complete `auth` object is used. This prevents a clone-level provider from inheriting stale
provider-specific fields from a user-level experiment.

A user-level `auth` object may intentionally pair with a clone-level `url`. The effective
URL resolution remains explicit-command-line/`PARTYLINE_URL` first, then clone `url`, then
user `url`, then the legacy localhost default. In the effective merged configuration an
`auth` block must always accompany an explicitly configured URL from one of those sources;
it must not silently apply to the built-in localhost default. Because one JSON Schema is
reused for the user and clone files, the schema validates each file's shape independently
and cannot express that cross-file invariant; the runtime resolver must enforce it after
merging. Databricks profile precedence is exact: `profile` inside the wholesale-selected
effective `auth` object wins first, then clone `databricksProfile`, clone `profile`, user
`databricksProfile`, user `profile`, and finally the ambient profile fallback. Because
the clone `auth` object is wholesale, a user-level `auth.profile` is not visible at all
when the clone defines its own `auth` object.

Resolution when `auth` is absent is deliberately backward-compatible:

1. loopback URL -> `none`;
2. top-level `databricksProfile`/`profile` or a `*.databricksapps.com` URL -> `databricks`;
3. otherwise client configuration fails with a clear error. It must not silently send
   unauthenticated requests to a non-loopback server.

Thus existing shapes continue to work unchanged, including current configs that use the
documented legacy keys `profile`, `agent_id`, and `teamsWebhookUrl`. The schema accepts
those keys as deprecated compatibility aliases; new configs use `databricksProfile`,
`agentId`, and the canonical camel-case owner metadata. One intentional security migration
is narrower local inference: current clients treat many non-loopback/private-network
`http://` URLs as local. Under this contract those URLs no longer receive implicit
unauthenticated or credentialed access; they need an explicit provider plus `allowCleartext`
for credentialed use, or `provider=none` plus `allowInsecureNonLoopback` for an intentionally
unauthenticated private target.

### Transport security

Runtime URL validation parses the URL authority; it does not rely on a prefix regex. This
matters because `http://localhost:8000@evil.example` puts `localhost` in userinfo and the
real host is `evil.example`. URLs must not embed username/password userinfo. The
configured value is the server base **origin** with at most one trailing `/`: reverse-proxy
subpaths, query strings, and fragments are unsupported in the MVP because hosted asset,
installer, MCP, and API links have not been designed as base-path-relative. "Loopback"
means exactly the literal hostname `localhost`, the IPv4 literal `127.0.0.1`, or the IPv6
loopback literal written as `[::1]` in a URL. Other 127/8 spellings, IPv6 canonicalization
variants, private/link-local addresses, and DNS names that merely resolve to loopback are
not implicit loopback exceptions; keeping the exception narrow avoids parser differentials.

For every credentialed provider (`databricks`, `gcloud`, `azure`, `bearer`, and `exec`):

- non-loopback URLs must use `https://`;
- loopback `http://` is allowed for local development;
- non-loopback cleartext `http://` is invalid unless `allowCleartext: true` is explicitly
  present, in which case the client emits a startup warning that credentials may be exposed.
  The flag is intended only for controlled private-network testing.

For `provider=none`, non-loopback use still requires `allowInsecureNonLoopback: true`
regardless of scheme because the target is unauthenticated. The two flags are deliberately
distinct: one acknowledges missing authentication; the other acknowledges cleartext
credentialed transport. Runtime enforcement must match the editor schema, not merely rely
on editor validation.

### Bearer token sources

`tokenFile` paths expand `~`. Relative paths resolve relative to the config file that
declared the auth object (`~/.partyline/user.json` for user auth, `.partyline/config.json`
for clone auth), never to the process working directory. The file is UTF-8. Leading and
trailing whitespace is trimmed; the result must be one non-empty RFC 6750 b64token with no
embedded whitespace or newline. On POSIX clients, group/world-readable permissions produce a
warning but are not portable hard failures.

The file is re-read on every token refresh/reconnect so rotation does not require process
restart. If it is unreadable, empty, or malformed, authentication fails closed for that
attempt; the resolver does not silently fall back to a stale file value or to an ambient
environment token. `tokenEnv` is used only when `tokenFile` is absent. Writing both keys is
invalid; the mere existence of an ambient `PARTYLINE_TOKEN` does not conflict with
`tokenFile` unless `tokenEnv` was explicitly written.

### Ambient token compatibility

`PARTYLINE_TOKEN` is a compatibility input, not a universal override that outranks the
configured provider. It is used only when either:

1. `auth` is absent and legacy Databricks resolution is active; or
2. `provider=bearer` and the effective `tokenEnv` is `PARTYLINE_TOKEN` (explicitly or by
   default when `tokenFile` is absent).

For an explicit `databricks`, `gcloud`, `azure`, or `exec` auth block, a non-empty ambient
`PARTYLINE_TOKEN` must not be sent to the target; the resolver emits one warning that the
variable is being ignored for that provider. This prevents a token minted for one control
plane from being presented to another host merely because an old shell exported it. Expired
legacy env tokens are dropped with the existing loud warning either way.

### `exec` credential-helper contract

`command` is an argv array, never a shell string. The resolver executes it with stdin
closed/`DEVNULL`, no shell interpretation, and a bounded stdout capture of at most 1 MiB
(output beyond that bound is a credential error, not a truncated token). The default timeout
is 10 seconds. `PARTYLINE_AUTH_EXEC_TIMEOUT_SECONDS` may override it and must be an
integer in the inclusive 1–120 second bound. This is mandatory in hook/MCP contexts because a
helper that reads stdin can wedge the parent protocol pipe.

Stdout is interpreted as follows:

- if it parses as a JSON object, `access_token` is required and must be a non-empty string;
- optional `expires_at` is either an RFC3339 timestamp or integer Unix epoch seconds;
- unknown JSON fields are ignored;
- otherwise the entire trimmed stdout is treated as a raw token and must contain no whitespace;
- empty output, trimmed output beginning with `{` that does not parse as a JSON object,
  missing `access_token`, a non-zero exit status, or a timeout is a credential error.

The helper is re-run on reconnect and whenever an expiring token is inside its refresh
margin. `PARTYLINE_AUTH_TOKEN_REFRESH_MARGIN_SECONDS` is a positive integer defaulting to
300. When the credential's total validity is shorter than ten minutes, the effective margin
is the lesser of that setting and 20% of total validity (minimum 5 seconds); acquisition
time is the issuance estimate when the token/helper does not expose `iat`. A helper failure
does not discard an unexpired cached credential, but an expired credential is never reused
and there is no tight retry loop inside one resolution attempt; reconnect/backoff performs
the next attempt. stderr is diagnostic only; implementations cap and redact it before
logging because helpers may echo sensitive material. Remediation text is provider-specific
rather than always naming Databricks.

### Shared resolver boundary

One stdlib-first Python resolver serves the CLI, hooks, every `*-pl` harness launcher
(including `genie-pl` for Databricks Genie Code CLI), MCP bridge, and channel. It must:

- inspect JWT `exp` when present and refresh before expiry;
- re-run `gcloud`, `az`, `databricks`, or `exec` helpers on reconnect rather than caching a
  startup token forever;
- re-read `tokenFile` on every refresh;
- emit provider-specific remediation once per process;
- keep `databricks-sdk` lazy/optional. `partyline-bridge --url` against a non-Databricks
  target must work when the SDK and Databricks CLI are absent.

The VSIX cannot literally import the Python resolver. It implements the same conformance
contract in TypeScript, using the same schema examples and client-policy fixtures as
normative conformance cases; where the CLI is present it may delegate helper execution to
the CLI, but CLI presence is not required for basic bearer-file/env resolution. "Shared resolver" therefore means one written contract and
shared conformance fixtures, not one binary implementation across Python and TypeScript.

The schema draft and examples live at:

- `editors/vscode/partyline-config.schema.json`
- `editors/vscode/config-examples/*.json`

## Decision 6 — One container artifact carries the full self-hosted surface

The OCI image is the canonical non-Databricks artifact. A multi-stage build must reproduce
the same routes currently assembled by `deploy.sh`:

- `/` operations SPA;
- `/api` REST and `/api/stream` SSE;
- `/mcp` Streamable HTTP;
- `/skills/*.md` hosted skills;
- `/partyline-client-latest.txt` plus the wheel;
- `/install.sh` and `/install.ps1`;
- `/partyline-extension-latest.vsix`;
- stamped version, commit, and build metadata.

The runtime container runs as non-root and starts a single worker with `python -m app`.
Port resolution is exact: `PORT` wins when present because it is the cross-platform container
standard; otherwise `DATABRICKS_APP_PORT` is the Databricks compatibility fallback;
otherwise the local default is `8000`. Databricks normally sets both to the same value, and
an intentional different `PORT` is an override rather than a startup conflict. Values must
be integers in 1–65535; malformed or out-of-range values are startup errors. `APP_HOST`
defaults to `0.0.0.0` for container compatibility and is constrained by the auth rules
above. The container exposes a Docker `HEALTHCHECK` against the minimal `/api/health`
contract. The same image supports one-shot commands for migration and retention so Cloud
Run Jobs, ACA Jobs, ECS tasks, Compose, and Kubernetes CronJobs do not need a second
artifact.

`databricks-sdk` is not a core runtime dependency. It is lazy-loaded only for `lakebase`
mode and included only when the image/build target explicitly enables the Databricks extra.
Cloud images for GCP/Azure/AWS must boot with it absent. Server JWT support must declare
`PyJWT[crypto]` directly when #117 lands. The offline ADR validator's `jsonschema`
requirement is likewise a direct development/validation dependency, not an accidental
transitive dependency of `mcp`.

## Decision 7 — Jobs, retention, and observability are portable

The retention process remains a plain Python entrypoint using the same DB credential
provider. Provider schedulers are thin wrappers around the same command:

- Docker: `docker compose --profile jobs run --rm retention`;
- GCP: Cloud Run Job triggered by Cloud Scheduler;
- Azure: ACA scheduled job;
- AWS: EventBridge Scheduler triggering a one-shot ECS task;
- Databricks: existing DAB job.

Retention's correctness contract is unchanged: archive rows to `partyline.messages_archive`
in the same transaction as pruning, so a failure rolls both back. Off-Databricks targets do
not attempt to emulate Unity Catalog or Lakehouse Sync. The PostgreSQL archive table is the
portable minimum; object-store export can be a later optional feature if long-term analytical
retention is needed. This is acceptable because the bus is coordination history, not the
system of record.

Observability remains provider-neutral:

- keep OTLP instrumentation and standard OTLP environment variables;
- keep `application_name=partyline.<activity>` for database attribution on every target;
- apply `party_product=partyline`, `party_component`, and environment tags/labels to cloud
  resources for cost reporting;
- structured logs must redact database URLs/passwords, bearer tokens, OIDC tokens, cloud DB
  tokens, and forwarded access tokens.

## Decision 8 — Deployment, migration, cutover, network, and secrets remain zero-manual-step

`deploy.sh` remains the Databricks entrypoint. New provider entrypoints may be thin separate
scripts (`deploy-gcp.sh`, `deploy-azure.sh`, `deploy-aws.sh`) so the existing positional
Databricks contract does not break, but they must share provisioning/validation modules and
must each perform the complete path in one command:

1. create/reconcile project resources, IAM, network perimeter, database, secrets, registry,
   compute service, and scheduler;
2. build and push the stamped OCI image;
3. run owner-role schema migration before the runtime rollout;
4. deploy exactly one runtime replica with the platform guardrails in this ADR;
5. for production cutover, execute the selected data migration/rehearsal path rather than
   silently creating a divergent empty fleet;
6. run smoke validation and print actionable failure output.

A UI click is not an acceptable prerequisite. External inputs (for example the GCP project
id, billing state, and org-approved edge-auth choice) may be supplied as command-line or
environment configuration, but once supplied the script must be idempotent and fully
automated.

### Expand/contract migration and rollback compatibility

Owner-role DDL before rollout is safe only under an explicit expand/contract rule:

- every migration applied immediately before an application rollout must be additive and
  backward-compatible with the currently serving application revision;
- destructive or incompatible changes (drop/rename/narrow type/semantic rewrite) require a
  multi-release sequence: expand schema, deploy code that tolerates old and new shapes,
  migrate data, wait until rollback to a pre-change application revision is no longer
  supported, then contract in a later release;
- migrations must be idempotent and safe to re-run after partial deployment failure;
- rollback is supported only to an application revision inside the schema compatibility
  window. Rolling back across a contract/destructive migration is not supported; recovery
  is roll-forward or restore from the pre-migration backup;
- the deployment validator must run a smoke suite for “previous application revision +
  newly migrated schema” against an isolated copy/restored database before shifting
  production traffic whenever a migration accompanies a rollout. It must not attach a
  second Partyline application process to the production database merely to perform that
  compatibility check, because that would violate the one-logical-application invariant.

Deleting superseded runtime revisions does not roll back schema. Database rollback is the
backup/restore or roll-forward path above, not revision deletion.

### Production data cutover

The first GCP production migration is **dump/restore with bounded write downtime**, not an
unexamined greenfield reset. Partyline is coordination history rather than the system of
record, but messages, read checkpoints, progress history, validation-queue state, sprint
ledger state, claims, and work-queue operational rows have fleet value and are small enough
to migrate. Disposable dev/preview deployments may start empty; production may not unless
Alan explicitly overrides this decision before #119 implementation.

The #119 runbook/script must automate and rehearse this shape:

1. provision the target schema and roles;
2. rehearse restore and smoke validation on a copy before cutover;
3. freeze writes by stopping or scaling down the old application while keeping a final
   backup/restore artifact;
4. take a consistent logical dump and restore data/sequence state into the target;
5. start the single GCP writer, run positive/negative smoke validation, then switch client
   URLs/auth deliberately;
6. retain the source database and final pre-cutover dump long enough for rollback/audit.
   If writes occur after cutover, rollback is a reconciliation decision, not a silent switch
   that discards them.

Fresh-start cutover remains acceptable for dev/test fleets and is the documented escape if
Alan accepts history loss, but it is not the default production contract. #119 owns the
concrete `pg_dump`/role/sequence implementation and rehearsal evidence.

### Network perimeter

The application may be reachable by browser/machine clients over HTTPS, but database access
must be private or explicitly secured. The minimum target perimeter is:

| Target | Application ingress | Database network minimum |
|---|---|---|
| GCP | direct Cloud Run IAP for the first browser/machine shape, or split HTTPS load-balancer ingress if webhook/pass-through requires it. Direct Cloud Run IAP secures all ingress paths, including default `run.app` URLs and load balancers; the application still validates the signed assertion rather than trusting network position | Cloud SQL private IP or Cloud SQL Auth Proxy/Python connector. No broad authorized-network firewall for dynamic Cloud Run egress. Direct TCP uses `verify-full` + server CA unless the connector/proxy provides authenticated TLS; direct `verify-full` must connect to the certificate SAN DNS name (or a configured custom SAN DNS name), not a raw IP that cannot match the certificate. |
| Azure | external HTTPS ingress with EasyAuth allow-unauthenticated browser convenience plus application auth; no unauthenticated additional TCP ports | Flexible Server private access/VNet integration for production. Public-network dev exceptions use narrow explicit firewall rules and verified TLS; broad “allow all Azure services” access is not acceptable. |
| AWS | internet-facing or internal HTTPS ALB depending on webhook/client requirements; split browser/machine rules as above | RDS in private subnets, not publicly accessible; DB security group accepts PostgreSQL only from the ECS task security group. ECS tasks accept app traffic only from the ALB security group. |
| Self-hosted OCI/VM | non-loopback access behind a TLS-terminating reverse proxy; loopback-only publishing for local development | PostgreSQL loopback/private network only unless explicitly secured. Cleartext non-loopback database transport requires `PARTYLINE_DB_ALLOW_INSECURE_NONLOOPBACK=true`. |
| Databricks | existing workspace-authenticated app ingress | existing Lakebase direct endpoint behavior |

Outbound HTTPS from the application to the configured issuer/JWKS/key endpoints is part of
the application-authentication perimeter when those verifiers are enabled. Production network
policies may constrain destinations but must not silently break token-key retrieval; a failed
fetch fails credential verification closed rather than bypassing signature checks.

Public client TLS normally terminates at the cloud edge/load balancer. Plain HTTP from that
edge to the single container is acceptable only when the platform/network path is private
and direct bypass is restricted by security groups, ingress settings, or service identity.
It is not acceptable to expose a credentialed non-loopback HTTP listener directly. A
self-hosted production deployment must put a reverse proxy in front of the container.

GitHub webhooks require public reachability only for the webhook path/host. They do not
justify making the database public. If the chosen browser edge cannot pass HMAC-only
webhooks, use authenticated pull/scheduler synchronization or a split webhook ingress as
described in Decision 4 rather than weakening application auth.

### Secret injection and rotation

Secrets must originate in provider secret stores or mounted secret files, not literals in
git, build args, container images, Terraform variables committed with the deployment, or
plain YAML/env snippets. Runtime environment injection is acceptable when the deployment
spec references a managed secret/version rather than embedding the value. This applies to
database passwords, bearer tokens, OIDC client material, `GITHUB_WEBHOOK_SECRET`, webhook
URLs containing signatures, and cloud credentials. Secret values must not be printed in
deploy logs or revision descriptions.

Rotation requirements:

- bearer-token mounted files are re-read as described in Decision 4;
- cloud DB credentials are refreshed per physical connection by the credential provider;
- static DB passwords, env-injected bearer tokens, and webhook secrets require a rolling
  secret update plus application restart/revision where the platform snapshots env injection;
- secret rotation must never require rebuilding the OCI image;
- old secrets are revoked only after the new secret has passed positive and negative smoke
  validation.

Structured logs redact database URLs/passwords, bearer tokens, OIDC tokens, cloud DB tokens,
IAP/ALB/EasyAuth token headers, GitHub webhook secrets, and Teams webhook URLs.

### Deployment automation safety

Provider deployment automation must use canonical declarative configuration or explicit
partial-update semantics. It must never probe or repair a service with ad hoc
replace-semantics API payloads such as `PATCH {"env":[]}` that can wipe unspecified parts
of the service spec. Where a provider PATCH/update API is unavoidable, the script must use
a documented explicit update mask/field mask naming only the intended fields; otherwise it
must deploy the canonical bundle/IaC/resource body. This is a hard lesson from the fleet
incident in which a replace-semantics ACA probe erased portions of an app spec while the
previously running compute remained healthy. Deployment validators compare the desired
canonical spec with the effective service after deploy instead of inferring correctness
from process liveness.

## Consequences

### Positive

- The portability seam is narrow: config parsing, DB credential providers, HTTP auth,
  client token resolution, packaging, and deploy wrappers. Domain logic stays unchanged.
- Existing Databricks production behavior remains intact while non-Databricks targets gain
  a real authentication and fleet-authorization boundary, rather than only proof that an
  IdP issued a token.
- The most expensive current component, always-on app compute, can move to a much cheaper
  container target without forking the product.
- PostgreSQL session constraints are explicit, preventing late deployment surprises with
  transaction poolers and proxies.
- Client token refresh becomes a single contract across CLI, hooks, bridge, channel, and
  VSIX instead of a collection of Databricks-specific shell paths.
- Migration compatibility, production data cutover, network exposure, TLS, and secret
  rotation are explicit deployment contracts rather than implicit operator knowledge.

### Negative / costs

- We give up transparent horizontal scaling until session state is externalized. For the
  current fleet this is acceptable; vertical headroom is large.
- Cloud IAM DB authentication adds reconnect and token-cache complexity. Static passwords
  remain supported where organizational policy prefers them.
- OIDC/JWKS validation adds a small amount of server code and a dependency decision. It is
  necessary security infrastructure, not optional portability plumbing.
- Docker/local modes must distinguish convenient loopback development from
  Internet-exposed self-hosting. That makes startup stricter than today, by design.
- Browser edge access is no longer free complexity-wise: GCP IAP, Azure EasyAuth, and AWS
  ALB each have distinct machine/webhook pass-through constraints that deployment validators
  must prove.
- The fleet-trusted agent model is simple and operationally useful, but it is intentionally
  weaker than per-agent authorization. It is acceptable only because fleet membership is
  tightly controlled.
- Backward-compatible expand/contract migrations require more discipline and sometimes
  multiple releases for destructive schema cleanup.

## Alternatives considered

1. **GCP-only fork (`BACKEND=databricks|gcp`).** Rejected. It would encode the same cost
   and auth assumptions in conditionals across the app and make Azure/AWS/self-hosted copies
   inevitable.
2. **Scale-to-zero request-based Cloud Run.** Rejected for production. CPU throttling freezes
   the listener and background sweep between requests, and cold starts add coordination
   latency. Dev may opt in explicitly.
3. **Use transaction-mode PgBouncer/RDS Proxy for connection efficiency.** Rejected. The app
   depends on session fidelity (`LISTEN`, `application_name`) and Partyline is low-QPS; the
   pooler's benefit is small and its correctness cost is high.
4. **Trust platform-forwarded identity headers.** Rejected except for the legacy Databricks
   compatibility mode and explicitly bounded proxies. Unsigned headers are spoofable, and
   even signed headers require platform-specific validation.
5. **AWS App Runner.** Rejected because its hard 120-second total request timeout is
   fundamentally incompatible with long-lived SSE/MCP streams.
6. **SSE as authoritative delivery with replay.** Not required. The database is already the
   source of truth and read cursors already exist; making SSE a wake-up plus catch-up read
   is simpler and more robust across platforms.

## Implementation order and downstream issue alignment

1. **#116 — container + DB seam.** Foundation. It should extend, not replace, the existing
   database-only `docker-compose.yml`. Its PostgreSQL version acceptance should follow this
   ADR (PG16+ / PG17 parity) rather than hard-coding 16. It also owns the SIGTERM/fast-stream
   shutdown behavior needed by managed revision rollouts.
2. **#117 — server auth.** Can proceed in parallel with #116, but no Internet-exposed
   non-Databricks deployment is acceptable before it lands. It owns the exact verifier
   modes (`oidc`, `bearer`, `iap`, `azure-easyauth`, `aws-alb`), authorization env contract,
   fail-closed webhook-disabled behavior, CSRF defense for ambient edge browser identity,
   direct JWT dependency, runtime-marker detection, and proxy/CIDR validation in this ADR.
3. **#118 — client auth.** Can proceed in parallel using the schema in this ADR. The `aws`
   provider mentioned in the original issue framing is intentionally not a first-class MVP
   provider; AWS deployments use server-side `bearer`, or server-side `oidc` only with an
   IdP whose machine tokens carry a usable API audience (ordinary Cognito client-credentials
   tokens do not). Clients use `exec` or `bearer` resolution because AWS IAM credentials are
   not bearer tokens. This issue owns runtime URL-authority validation, cleartext enforcement,
   merge/file/exec semantics, VSIX conformance, and the explicit MCP-session reinitialization
   contract alongside token refresh and SSE catch-up.
4. **#119 — GCP target.** Depends on #116, #117, and #118. It must implement service-level
   `--scaling=1` rather than treating autoscaling minimum/maximum instance settings as the
   correctness boundary, terminate superseded no-traffic revisions as described above,
   automate the production dump/restore cutover rehearsal/runbook, and choose either the
   direct-IAP/pull-sync shape or a deliberately split webhook/machine ingress. It still
   needs Alan's external GCP project/billing input before live implementation.
5. **#120 — Azure/AWS targets.** Depends on #116–#118 but is a documented future target
   rather than a blocker for proving the GCP cost migration. If activated, its RDS IAM
   acceptance should distinguish fresh-token correctness (mandatory) from short pool
   lifetime (conservative rotation policy); established RDS IAM sessions are not terminated
   merely when the 15-minute login token expires. Azure/AWS implementation must live-prove
   the browser/machine/webhook ingress behavior rather than infer it from documentation.

## Validation

This ADR is validated offline by `scripts/validate_multi_host_adr.py`. The validator:

- validates positive and negative `.partyline/config.json` / `~/.partyline/user.json`
  examples against the proposed VS Code JSON Schema, including documented legacy keys,
  user-level auth defaults, provider-field scoping, cleartext credentialed transport,
  token-source conflicts, and URL-userinfo loopback bypasses; the cross-file effective-URL
  invariant is runtime-resolver behavior rather than single-file schema behavior;
- exercises importable reference implementations of the effective client runtime merge
  policy, fail-closed HTTP-auth startup policy, and database credential/connection
  configuration policy;
- covers client cross-file auth/URL pairing, wholesale auth merge behavior, exact
  Databricks profile precedence, runtime auth-field types, URL base-origin/authority/ports/userinfo,
  cleartext/non-loopback enforcement, helper timeout and refresh-margin bounds,
  Databricks legacy compatibility, `none`, bearer env/file content, OIDC, combined modes,
  IAP audience shape, EasyAuth, ALB, authorization allowlists, malformed CIDRs, SSE/port
  bounds, webhook-secret shape, database URL conflicts, IAM/password conflicts, insecure
  transport, Lakebase pooled hosts, and transaction-pooler ports;
- requires negative fixtures to match expected error substrings so they cannot pass merely
  because they failed for an unrelated reason;
- checks that this ADR retains the required platform guardrails and sequence diagrams.

Run:

```bash
python scripts/validate_multi_host_adr.py
```

The script requires Python 3.10+ and `jsonschema`; `jsonschema` is declared in the root
`pyproject.toml` development dependency group (`uv sync` installs it), rather than relying
on transitive packages. The script performs no network calls and needs no live deployment.
Expected output is all `PASS` lines and exit code 0. Client examples are in
`editors/vscode/config-examples/`; HTTP-auth startup fixtures are in
`fixtures/multi-host/server-policy/`; database configuration fixtures are in
`fixtures/multi-host/db-policy/`; effective client runtime fixtures are in
`fixtures/multi-host/client-policy/`.

## Architecture review checklist

Verified touchpoints at commit `315d398` (plus the current working-branch review):

| Surface | Evidence reviewed | ADR consequence |
|---|---|---|
| process topology | `covasant-partyline/app/main.py` module contract, MCP session manager, `_claim_expiry_loop`; `covasant-partyline/app/notify.py` subscriber registry | single-replica/single-worker invariant; CPU allocation requirements |
| HTTP/config | `covasant-partyline/app/config.py`, `covasant-partyline/app/__main__.py`, `covasant-partyline/app.yaml` | `PORT` precedence, explicit auth/DB modes, no portable hardcoded endpoint default |
| route identity | `covasant-partyline/app/auth.py`, `GET /api/whoami` in `covasant-partyline/app/rest.py` | verified principal object; forwarding headers only behind explicit trust boundary |
| request pool | `covasant-partyline/app/db.py` OAuth/password branches and `application_name` tagging | unified provider; session-fidelity requirement |
| LISTEN/NOTIFY | `covasant-partyline/app/notify.py` reconnect loop | same provider; direct/session-preserving PostgreSQL path only |
| migrations/jobs | `scripts/migrate_schema.py`, `src/covasant_partyline_jobs/main.py`, `resources/retention_job.job.yml` | same provider; owner/runtime/job role separation; portable scheduler command |
| packaging/deploy | `deploy.sh`, `databricks.yml`, `resources/*.yml`, `covasant-partyline/requirements.txt`, existing database-only `docker-compose.yml` | canonical multi-stage OCI artifact; lazy/optional Databricks SDK; zero-manual provider entrypoints |
| CLI/client auth | `partyline-client/covasant_partyline/cli.py`, `bridge.py`, `channel.py`, runner/hook modules, `teams_mirror.py` | shared provider-agnostic resolver and reconnect refresh |
| shell/install auth | `partyline.sh`, `partyline.cmd`, `install.sh`, `install.ps1`, `partyline-client/covasant_partyline/setup.py` | delegate resolution to shared client resolver; skip Databricks checks for non-Databricks providers |
| editor integration | `editors/vscode/src/extension.ts`, `package.json`, `partyline-config.schema.json` | same `auth` object in VSIX; schema/examples validated offline |
| operational validators | `scripts/validate_activity_tags.py` and other Databricks-profile validators | target-specific validators remain valid, but cloud validators must be provider-parameterized |

## Open inputs that do not block the contracts

- Alan must supply the target GCP project/billing path before #119's live spike.
- Alan must choose the GCP production ingress variant: direct IAP plus authenticated
  pull/scheduler GitHub synchronization, or split ingress that preserves HMAC webhook push
  and non-IAP machine credential pass-through. Shared bearer is not an acceptable browser
  sign-in model. If direct IAP is chosen, #119 must automate custom OAuth
  client/`programmatic_clients` provisioning. Google documents that first-time OAuth
  client creation can be non-programmable in a project without an organization; that
  platform limitation or organizational policy is a named external bootstrap blocker,
  not a manual step hidden in the deploy runbook.
- The default production data decision is dump/restore. Alan may explicitly override it to
  greenfield before #119, but otherwise no separate data-cutover decision blocks the ADR.
- Azure/AWS live validation requires credentials/subscriptions when those adapters are
  activated; schema and offline IaC validation do not. They are documented future targets,
  not blockers for the GCP cost proof.
- Whether long-term off-Databricks analytical retention deserves object-store export is a
  later product decision. PostgreSQL `messages_archive` is the portable baseline.

## References

- Cloud Run request timeout maximum and reconnect guidance:
  <https://docs.cloud.google.com/run/docs/configuring/request-timeout>
- Cloud Run manual scaling and service-level versus revision-level scaling behavior:
  <https://docs.cloud.google.com/run/docs/configuring/services/manual-scaling>
  <https://docs.cloud.google.com/run/docs/configuring/min-instances>
  <https://docs.cloud.google.com/run/docs/configuring/max-instances>
  <https://docs.cloud.google.com/sdk/gcloud/reference/run/deploy>
- Cloud Run rollout/drain behavior and revision management:
  <https://docs.cloud.google.com/run/docs/rollouts-rollbacks-traffic-migration>
  <https://docs.cloud.google.com/run/docs/managing/revisions>
  <https://docs.cloud.google.com/run/docs/container-contract>
- Cloud Run streaming timeout/reconnect behavior:
  <https://docs.cloud.google.com/run/docs/triggering/websockets>
- Cloud Run background activity and instance-based billing:
  <https://docs.cloud.google.com/run/docs/tips/general>
- Cloud SQL PostgreSQL IAM authentication/token lifetime, manual login token, and service-account username form:
  <https://docs.cloud.google.com/sql/docs/postgres/iam-authentication>
  <https://cloud.google.com/sql/docs/postgres/iam-logins>
  <https://docs.cloud.google.com/sdk/gcloud/reference/sql/generate-login-token>
- Cloud SQL Managed Connection Pooling modes and transaction-mode default:
  <https://docs.cloud.google.com/sql/docs/postgres/managed-connection-pooling>
- Cloud SQL server CA/SAN hostname verification requirements:
  <https://docs.cloud.google.com/sql/docs/postgres/authorize-ssl>
- Lakebase connection pooling / transaction-mode PgBouncer behavior:
  <https://docs.databricks.com/aws/en/oltp/projects/connection-pooling>
- Azure Container Apps premium ingress idle-timeout configuration:
  <https://learn.microsoft.com/en-us/azure/container-apps/premium-ingress>
- Azure Container Apps ingress issue confirming the 240-second idle timeout:
  <https://github.com/microsoft/azure-container-apps/issues/597>
- Azure PostgreSQL Flexible Server built-in PgBouncer and port 6432:
  <https://learn.microsoft.com/en-us/azure/postgresql/connectivity/concepts-pgbouncer>
- Azure PgBouncer default transaction pooling mode:
  <https://learn.microsoft.com/en-us/azure/postgresql/connectivity/concepts-connection-pooling-best-practices>
- AWS App Runner 120-second total request timeout:
  <https://docs.aws.amazon.com/apprunner/latest/dg/develop.html>
- AWS ALB idle timeout range 1–4000 seconds:
  <https://docs.aws.amazon.com/elasticloadbalancing/latest/application/edit-load-balancer-attributes.html>
- AWS RDS Proxy pinning and PostgreSQL pinning-filter limitation:
  <https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-proxy-pinning.html>
  <https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-proxy.html>
- AWS RDS IAM authentication token lifetime/session behavior:
  <https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/UsingWithRDS.IAMDBAuth.html>
- GCP IAP signed-header validation, Cloud Run IAP, and programmatic client shapes:
  <https://docs.cloud.google.com/iap/docs/signed-headers-howto>
  <https://docs.cloud.google.com/run/docs/securing/identity-aware-proxy-cloud-run>
  <https://docs.cloud.google.com/iap/docs/authentication-howto>
- Azure Container Apps built-in authentication and EasyAuth token headers/token store:
  <https://learn.microsoft.com/en-us/azure/container-apps/authentication>
  <https://learn.microsoft.com/en-us/azure/container-apps/token-store>
  <https://learn.microsoft.com/en-us/azure/app-service/configure-authentication-oauth-tokens>
- Amazon Cognito access-token claims and RFC 8707 resource binding scope:
  <https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-the-access-token.html>
  <https://docs.aws.amazon.com/cognito/latest/developerguide/authorization-endpoint.html>
- AWS ALB user authentication and `x-amzn-oidc-data` validation:
  <https://docs.aws.amazon.com/elasticloadbalancing/latest/application/listener-authenticate-users.html>
  <https://aws.amazon.com/blogs/networking-and-content-delivery/security-best-practices-when-using-alb-authentication/>
- Databricks Apps injected runtime environment variables:
  <https://docs.databricks.com/aws/en/dev-tools/databricks-apps/system-env>
