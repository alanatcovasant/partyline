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
bill. GCP Cloud Run + Cloud SQL is the first cost-reduction target, but a one-off
`BACKEND=databricks|gcp` fork would leave Azure, AWS, and self-hosted containers as new
forks waiting to happen. This ADR therefore defines the narrow provider-neutral contracts
that let one codebase and one container build run on five targets without changing the
messaging, claims, sprint, work-queue, progress, or validation-queue domain logic.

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
| Primary route auth | `none` only for loopback/local development; otherwise `bearer` or `oidc` | `oidc,bearer` recommended; `iap,bearer` when IAP fronts browser access | `oidc,bearer`; EasyAuth may sit at the edge but unsigned EasyAuth headers are not proof by themselves | `oidc,bearer`; ALB OIDC/JWT validation may sit at the edge but does not remove app verification for M2M traffic | `databricks-proxy` legacy compatibility mode |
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
   the natural `PARTYLINE_SSE_MAX_CONNECTION_SECONDS` lifetime.
2. MCP sessions are disposable. On transport close, missing/expired session, or a
   session-scoped 4xx, the client bridge reinitializes the MCP session once with a fresh
   credential before surfacing failure. This is separate from `/api/stream` reconnecting.
3. The GCP production deploy path shifts 100% of traffic to a healthy new revision, does
   not leave traffic tags on superseded revisions, and then deletes those no-traffic
   revisions (or equivalently terminates their instances) rather than leaving long-lived
   SSE revisions to drain for up to 55 minutes.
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
partitions are normal events, not exceptional failures.

The target client behavior is:

1. Re-mint or reload the auth token on every reconnect, never only at process startup.
2. Reconnect with bounded exponential backoff and jitter.
3. After every reconnect, perform one durable catch-up read (`unread` / `get_unread` for
   the configured agent) before relying on newly pushed SSE events.
4. Treat a platform close as expected; do not surface it as a user-visible failure unless
   reconnects repeatedly fail.

The server already emits an SSE comment keep-alive approximately every 15 seconds. That
heartbeat becomes contractual:

- `PARTYLINE_SSE_HEARTBEAT_SECONDS` default **15**, maximum **30** on proxied targets.
- `PARTYLINE_SSE_MAX_CONNECTION_SECONDS` default **3300**. Production targets with lower
  hard timeouts clamp lower. A server-initiated close before the platform deadline gives
  clients a deterministic reconnect point and avoids a race with the proxy.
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
  rather than transaction-multiplexing them. Managed transaction pooling, if ever added,
  would be subject to the same prohibition.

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
| `password` | static `PGPASSWORD` or password embedded in `DATABASE_URL` | `PGUSER`, database host/db | default for Docker/local and supported everywhere as a fallback |
| `lakebase` | `postgres.generate_database_credential` through lazy `databricks-sdk` | `ENDPOINT_NAME` plus Databricks runtime credentials | existing Databricks behavior; SDK not required for other modes |
| `gcp-iam` | Google OAuth2 access token as the DB password, or an approved Cloud SQL connector/proxy integration that refreshes it automatically | runtime service account, Cloud SQL user/IAM grants | OAuth tokens are short-lived, normally about one hour |
| `azure-entra` | Entra access token for the PostgreSQL resource as the DB password | managed identity or explicit workload identity, Entra DB user | read expiry from the token response rather than hard-coding one lifetime |
| `aws-rds-iam` | SigV4 RDS authentication token as the DB password | task role with `rds-db:connect`, IAM-enabled DB user | tokens are valid 15 minutes; recycle policy should be <=600 s even though established sessions are not killed at token expiry |

Provider selection is explicit. Resolution when unset is only for backward compatibility:

1. `PARTYLINE_DB_AUTH` set -> use it, fail fast if its required settings are absent;
2. else `ENDPOINT_NAME` present -> `lakebase`;
3. else `PARTYLINE_LOCAL=true` or password material present -> `password`;
4. else startup fails with an actionable error. There is no silent fallback.

The legacy hardcoded production `ENDPOINT_NAME` fallback is a Databricks compatibility
shim, not part of the portable contract. It may apply only when Databricks Apps runtime
markers are present; outside Databricks it must not make an otherwise password/IAM deployment
resolve to `lakebase`. New target provisioning must supply `ENDPOINT_NAME` (or omit it
outside `lakebase`) explicitly.

### Database URL and `PG*` contract

Canonical server configuration is standard PostgreSQL environment configuration:

| Variable | Contract |
|---|---|
| `DATABASE_URL` | Optional canonical URL form. Mutually exclusive with discrete `PGHOST`, `PGPORT`, `PGDATABASE`, and `PGUSER`; setting both is a startup error rather than an ambiguity. `PGPASSWORD` may supply the password when the URL omits one, and `PGSSLMODE` may supply sslmode when the URL omits it; conflicting duplicate values are startup errors. Treat the URL as a secret when it embeds a password. |
| `PGHOST` | Required when `DATABASE_URL` is absent. For cloud deployments this is the direct database endpoint or local connector endpoint. |
| `PGPORT` | Default `5432`. Values such as Azure's PgBouncer `6432` are invalid for application runtime. |
| `PGDATABASE` | Required outside Lakebase when no URL is present. In `lakebase` mode, the historical default remains `databricks_postgres` for backward compatibility. |
| `PGUSER` | Required when no URL user is present. Runtime and migration roles may differ. |
| `PGPASSWORD` | Required for `PARTYLINE_DB_AUTH=password` unless embedded in `DATABASE_URL`. Never logged. |
| `PGSSLMODE` | Default `require`. `disable`/`prefer` are allowed only for local/private development networking; cloud deploy scripts must use at least `require`. |
| `ENDPOINT_NAME` | Required only for `lakebase`; full Lakebase endpoint resource name. |
| `PARTYLINE_DB_TOKEN_REFRESH_MARGIN_SECONDS` | Default `300`; providers refresh cached login material this far before expiry, or earlier for short-lived tokens. |
| `PARTYLINE_AUTO_MIGRATE` | Backward-compatible default `true`, but production container targets run explicit owner-role migrations before rollout and set this to `false` in the runtime service. |

### Least-privilege roles

Production target provisioning creates separate roles where the managed service supports
them:

- `partyline_owner`: owns schema objects; used only by migration tasks. It may create,
  alter, and drop objects under the Partyline schema.
- `partyline_runtime`: used by the app. It needs `CONNECT`, schema `USAGE`, and
  `SELECT`/`INSERT`/`UPDATE`/`DELETE` on application tables. It does not need DDL,
  `TRUNCATE`, ownership, or broad database administration.
- `partyline_job`: used by retention and future batch jobs. Initially it may share runtime
  DML grants because retention archives and deletes messages; it must not own the schema.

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

## Decision 4 — Authentication is fail-closed and proxy identity is not implicitly trusted

### Current risk

Today the app is safe on Databricks because the platform proxy blocks unauthenticated
requests before they reach it. The FastAPI process itself does not enforce that boundary.
Moving the same process to a public container endpoint without adding authentication would
expose messaging, claims, work-queue operations, MCP tools, hosted installers, and the SPA.

### Server modes

`PARTYLINE_AUTH_MODE` is a comma-separated, ordered list of credential verifiers. A
request succeeds if any enabled verifier accepts it. The list must not contain duplicates,
and `none` must not be combined with any authenticated mode because that would make the
authentication result tautological. Values are:

| Mode | Meaning | Required settings |
|---|---|---|
| `databricks-proxy` | Legacy Databricks Apps edge mode. The platform has already authenticated the request. | valid only when Databricks Apps runtime markers are present; retained for backward compatibility |
| `oidc` | Validate `Authorization: Bearer <jwt>` using issuer JWKS, `iss`, `aud`, `exp`, optional principal/domain allowlists | `PARTYLINE_OIDC_ISSUER` and `PARTYLINE_OIDC_AUDIENCE`; optional `PARTYLINE_OIDC_JWKS_URL` |
| `bearer` | Constant-time match against one or more configured shared bearer tokens, optionally labeled for audit | `PARTYLINE_BEARER_TOKENS` or preferably `PARTYLINE_BEARER_TOKENS_FILE` |
| `iap` | Validate GCP IAP's signed `x-goog-iap-jwt-assertion` JWT, including signature, issuer, audience, and expiry | `PARTYLINE_IAP_AUDIENCE` |
| `none` | No application authentication | local development only; guarded as described below |

Bearer-token configuration has one portable syntax. `PARTYLINE_BEARER_TOKENS` is a
comma-separated list of entries; each entry is either a raw token or `label:token`. Labels
match `^[a-z][a-z0-9-]{0,63}$` and are audit labels only. Tokens use the RFC 6750 bearer
b64token alphabet, are unique, and must not be empty; deployment templates generate at
least 32 random bytes per token. `PARTYLINE_BEARER_TOKENS_FILE` is a UTF-8 file with the
same entry syntax, one entry per line, ignoring blank lines and `#` comment lines. Duplicate
labels or tokens are startup errors. The two source settings are alternatives; setting both
is a startup error rather than silently choosing one. Env-var secret material is supported
for platform compatibility, but a mounted file is preferred because it can be rotated without
rebuilding the image.

Recommended cloud production mode is `oidc,bearer`: OIDC for user/agent identities and a
small number of labeled bearer tokens for automation that cannot perform OIDC. `iap,bearer`
is acceptable when IAP is the browser edge. Even where EasyAuth or ALB OIDC protects a
browser path, machine callers should use `oidc` or `bearer` rather than relying on unsigned
forwarded identity headers. Server-side JWT/JWKS validation should use a maintained library
such as PyJWT's `PyJWKClient` with its crypto extra; do not hand-roll signature validation.

Platform edge authentication is optional defense-in-depth or browser convenience, not the
portable machine-auth boundary. If Cloud Run IAM, IAP, EasyAuth, or ALB OIDC rejects
machine callers before the app, labeled bearer automation and HMAC-only GitHub webhooks
will never reach the application verifier. A deployment that enables such an edge must
therefore prove one of two shapes: (a) the edge passes the machine/webhook paths through
to the app's fail-closed verifier, or (b) browser ingress and machine/webhook ingress are
split deliberately so the latter reaches application bearer/OIDC/HMAC verification while
no truly unauthenticated application route is exposed. Cloud Run "allow unauthenticated",
ACA external ingress, or an ALB listener merely means the platform edge accepts traffic;
application auth remains mandatory for a non-loopback deployment.

There is deliberately no dedicated `aws` client or server bearer type in the MVP. AWS IAM
credentials are SigV4 request-signing material, not a portable HTTP bearer token. AWS
deployments use standard OIDC (Cognito or a corporate IdP), ALB JWT validation at the edge,
`exec` on the client, or labeled shared bearer tokens. This is simpler and more honest than
inventing a nonstandard `aws` token type.

### Startup resolution and fail-closed guard

When `PARTYLINE_AUTH_MODE` is unset:

1. if both `PARTYLINE_LOCAL=true` and Databricks Apps runtime markers are present, refuse
   startup as contradictory runtime configuration;
2. when `PARTYLINE_LOCAL=true`, resolve to `none` for local development;
3. on Databricks Apps, resolve to `databricks-proxy` for backward compatibility;
4. otherwise refuse startup with an error naming the missing setting.

Additional guards:

- `none` on a non-loopback bind is invalid unless `PARTYLINE_LOCAL=true` or the explicit
  foot-gun `PARTYLINE_ALLOW_UNAUTHENTICATED=true` is set. Docker's internal `0.0.0.0` bind
  is acceptable only when the Compose/local publisher is explicitly loopback-scoped (for
  example `127.0.0.1:8080:8000`) or when real auth is enabled.
- `databricks-proxy` outside detectable Databricks Apps runtime fails startup. It is not a
  generic "trust whatever proxy claims" mode.
- `oidc` without issuer/audience, `iap` without audience, or `bearer` with no token source
  fails startup.
- Unknown mode names fail startup; typos must not silently disable authentication.

### Proxy-header trust boundary

There are two different uses of identity headers:

1. **authentication proof** — may be accepted only when cryptographically validated or when
   a legacy platform boundary is explicitly configured;
2. **audit/display decoration** — may populate `/api/whoami` or `messages.author` only when
   the header source is trusted.

Unsigned headers are never proof by themselves:

- `X-Forwarded-*` is trivially spoofable on a direct request.
- Azure EasyAuth `X-MS-CLIENT-PRINCIPAL*` is useful after EasyAuth, but it is not a signed
  application-level credential.
- IAP's unsigned `x-goog-authenticated-user-*` headers are not a substitute for validating
  `x-goog-iap-jwt-assertion`.
- AWS ALB `x-amzn-oidc-data` is signed; if used for identity, the app must validate the JWT
  signature and confirm the signer matches the expected ALB ARN.

`PARTYLINE_TRUST_PROXY_HEADERS=true` only enables parsing of unsigned proxy headers for
audit/display. Outside Databricks it must be accompanied by an explicit network boundary
such as `PARTYLINE_TRUSTED_PROXY_CIDRS`. If either half is missing, startup fails. In
`oidc`/`bearer` mode, unauthenticated direct requests carrying spoofed forwarding headers
must still receive no trusted identity.

### Route policy

The table is the application-level policy. An edge may be stricter, but it may not weaken
these rules, and the edge/machine-pass-through constraint above applies to every route.

| Route surface | Policy |
|---|---|
| `/api/health` | unauthenticated minimal liveness/readiness response; no secrets or detailed internals |
| `/api/webhooks/github` | exempt from bearer/OIDC only when `GITHUB_WEBHOOK_SECRET` is configured; then HMAC `X-Hub-Signature-256` is mandatory. Missing/bad HMAC -> 401. If no secret is configured on an authenticated server, the webhook fails closed. |
| `/api/*` except health/webhook | authenticated by active mode |
| `/mcp` | authenticated by active mode |
| `/skills/*`, client wheel/installers, VSIX, SPA | authenticated by active mode, matching current Databricks behavior |

Successful verification normalizes identity into a server-side principal object used by
`resolve_author` and `/api/whoami`: stable subject, display email/username when present,
auth method, and optional bearer label. `messages.author` must come from verified claims or
a trusted boundary, never directly from caller-supplied forwarding headers.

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
        E->>A: forward request and identity material
    else direct application authentication
        E->>A: forward original Authorization header
    end
    A->>V: validate bearer OIDC IAP or legacy edge mode
    alt credential missing or invalid
        V-->>A: reject
        A-->>C: 401 Unauthorized
    else credential valid
        V-->>A: normalized principal
        A->>D: authorized application query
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
  "audience": "https://partyline-example-uc.a.run.app",
  "impersonateServiceAccount": "partyline-agent@example-project.iam.gserviceaccount.com"
}
```

Fields:

| Field | Applies to | Contract |
|---|---|---|
| `provider` | all | one of `databricks`, `gcloud`, `azure`, `bearer`, `exec`, `none` |
| `profile` | `databricks` | optional nested Databricks profile; overrides legacy top-level `databricksProfile` when both are intentionally present |
| `audience` | `gcloud` | required; Cloud Run service URL or IAP audience as appropriate |
| `impersonateServiceAccount` | `gcloud` | optional service-account impersonation target |
| `resource` / `scope` | `azure` | at least one required; passed to Azure token acquisition |
| `tokenEnv` | `bearer` | environment variable name, default `PARTYLINE_TOKEN`; stores a variable name, never the token itself |
| `tokenFile` | `bearer` | path to a mounted/local secret; re-read on refresh so rotation does not require process restart |
| `command` | `exec` | required argv array for a credential helper, Kubernetes-exec-plugin style. Output may be a raw token or JSON containing `access_token` and optional expiry |
| `allowInsecureNonLoopback` | `none` | explicit acknowledgement required when the URL is not loopback |

There is intentionally no generic client provider named `oidc` in the MVP. `gcloud` and
`azure` are concrete OIDC-token acquisition providers; other identity providers use `exec`
because the correct browser, device-code, or machine-credential flow is IdP-specific. An
`auth` block must always accompany an explicit `url` in the effective merged client
configuration so a provider cannot silently apply to the legacy default server.

Resolution when `auth` is absent is deliberately backward-compatible:

1. loopback/local URL -> `none`;
2. top-level `databricksProfile` or a `*.databricksapps.com` URL -> `databricks`;
3. otherwise client configuration fails with a clear error. It must not silently send
   unauthenticated requests to a non-loopback server.

Thus this existing shape continues to work unchanged:

```json
{
  "url": "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com",
  "agentId": "alan_partyline_devin_1",
  "databricksProfile": "dev-eastus2"
}
```

### Token refresh semantics

One shared stdlib-first resolver must serve the CLI, hooks, every `*-pl` harness launcher
(including `genie-pl` for Databricks Genie Code CLI), MCP bridge, channel, and VSIX. It must:

- inspect JWT `exp` when present and refresh before expiry;
- re-run `gcloud`, `az`, `databricks`, or `exec` helpers on reconnect rather than caching a
  startup token forever;
- re-read `tokenFile` on every refresh;
- never execute a credential helper with inherited stdin in hook/MCP contexts, because a
  helper that reads stdin can wedge the parent protocol pipe;
- emit provider-specific remediation once per process (for example `gcloud auth login`,
  `az login`, or `databricks auth login`) rather than always naming Databricks;
- keep `databricks-sdk` lazy/optional. `partyline-bridge --url` against a non-Databricks
  target must work when the SDK and Databricks CLI are absent.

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

The runtime container runs as non-root, starts a single worker with `python -m app`, honors
`PORT`, and exposes a Docker `HEALTHCHECK` against `/api/health`. The same image supports
one-shot commands for migration and retention so Cloud Run Jobs, ACA Jobs, ECS tasks,
Compose, and Kubernetes CronJobs do not need a second artifact.

`databricks-sdk` is not a core runtime dependency. It is lazy-loaded only for `lakebase`
mode and included only when the image/build target explicitly enables the Databricks extra.
Cloud images for GCP/Azure/AWS must boot with it absent.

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

## Decision 8 — Deployment remains zero-manual-step

`deploy.sh` remains the Databricks entrypoint. New provider entrypoints may be thin separate
scripts (`deploy-gcp.sh`, `deploy-azure.sh`, `deploy-aws.sh`) so the existing positional
Databricks contract does not break, but they must share provisioning/validation modules and
must each perform the complete path in one command:

1. create/reconcile project resources, IAM, database, secrets, registry, compute service,
   and scheduler;
2. build and push the stamped OCI image;
3. run owner-role schema migration before the runtime rollout;
4. deploy exactly one runtime replica with the platform guardrails in this ADR;
5. run smoke validation and print actionable failure output.

A UI click is not an acceptable prerequisite. External inputs (for example the GCP project
id, billing state, and the org-approved edge-auth choice) may be supplied as command-line or
environment configuration, but once supplied the script must be idempotent and fully
automated.

## Consequences

### Positive

- The portability seam is narrow: config parsing, DB credential providers, HTTP auth,
  client token resolution, packaging, and deploy wrappers. Domain logic stays unchanged.
- Existing Databricks production behavior remains intact while non-Databricks targets gain
  a real authentication boundary.
- The most expensive current component, always-on app compute, can move to a much cheaper
  container target without forking the product.
- PostgreSQL session constraints are explicit, preventing late deployment surprises with
  transaction poolers and proxies.
- Client token refresh becomes a single contract across CLI, hooks, bridge, channel, and
  VSIX instead of a collection of Databricks-specific shell paths.

### Negative / costs

- We give up transparent horizontal scaling until session state is externalized. For the
  current fleet this is acceptable; vertical headroom is large.
- Cloud IAM DB authentication adds reconnect and token-cache complexity. Static passwords
  remain supported where organizational policy prefers them.
- OIDC/JWKS validation adds a small amount of server code and a dependency decision. It is
  necessary security infrastructure, not optional portability plumbing.
- Docker/local modes must distinguish convenient loopback development from
  Internet-exposed self-hosting. That makes startup stricter than today, by design.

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
   non-Databricks deployment is acceptable before it lands.
3. **#118 — client auth.** Can proceed in parallel using the schema in this ADR. The `aws`
   provider mentioned in the original issue framing is intentionally not a first-class MVP
   provider; AWS deployments use server-side `oidc` with client-side `exec` or `bearer`
   because AWS IAM credentials are not bearer tokens. This issue also owns the explicit
   MCP-session reinitialization contract alongside token refresh and SSE catch-up.
4. **#119 — GCP target.** Depends on #116, #117, and #118. It must implement service-level
   `--scaling=1` rather than treating autoscaling minimum/maximum instance settings as the
   correctness boundary, and its rollout path must terminate superseded no-traffic revisions
   as described above. Still needs Alan's external GCP project/billing input and the
   org-approved edge-auth/machine-pass-through choice.
5. **#120 — Azure/AWS targets.** Depends on #116–#118 but can proceed in parallel with
   #119. Its RDS IAM acceptance should distinguish fresh-token correctness (mandatory) from
   short pool lifetime (conservative rotation policy); established RDS IAM sessions are not
   terminated merely when the 15-minute login token expires.

## Validation

This ADR is validated offline by `scripts/validate_multi_host_adr.py`. The validator:

- validates positive and negative `.partyline/config.json` examples against the proposed
  VS Code JSON Schema;
- exercises reference implementations of the fail-closed HTTP-auth startup policy and the
  database credential/connection configuration policy, including non-loopback `none`,
  untrusted proxy-header, mutually exclusive `DATABASE_URL`/`PG*`, and transaction-pooler
  port configurations;
- checks that this ADR retains the required platform guardrails and sequence diagrams.

Run:

```bash
python scripts/validate_multi_host_adr.py
```

The script requires Python 3.10+ and `jsonschema`; it performs no network calls and needs
no live deployment. Expected output is all `PASS` lines and exit code 0. Client examples are
in `editors/vscode/config-examples/`; HTTP-auth startup fixtures are in
`fixtures/multi-host/server-policy/`; database configuration fixtures are in
`fixtures/multi-host/db-policy/`.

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

- Alan must supply the target GCP project/billing path and choose the organization-approved
  browser edge model (Cloud Run IAM/OIDC, IAP, or shared bearer) before #119's live spike.
- Azure/AWS live validation requires credentials/subscriptions when those adapters are
  implemented; schema and offline IaC validation do not.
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
- Cloud SQL PostgreSQL IAM authentication/token lifetime:
  <https://docs.cloud.google.com/sql/docs/postgres/iam-authentication>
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
- GCP IAP signed-header validation:
  <https://docs.cloud.google.com/iap/docs/signed-headers-howto>
- Azure Container Apps built-in authentication:
  <https://learn.microsoft.com/en-us/azure/container-apps/authentication>
- AWS ALB user authentication and `x-amzn-oidc-data` validation:
  <https://docs.aws.amazon.com/elasticloadbalancing/latest/application/listener-authenticate-users.html>
