# SUMMARY — OTel collector in front of MLflow

## TL;DR
**It works.** An OpenTelemetry Collector (contrib 0.166.0) receives OTLP traces (gRPC or HTTP) with the
caller's `Authorization: Bearer <JWT>` header, keeps that header as request metadata and re-sends it,
plus the MLflow routing headers, to MLflow 3.18.0 **through the JWT auth proxy**. MLflow runs with
workspaces enabled, Postgres as backend store and S3 (SeaweedFS) for artifacts. End-to-end test: **18/18 passed**.

```
app ──OTLP gRPC/HTTP──▶ otel-collector ──OTLP/HTTP proto──▶ auth-proxy (Envoy, JWT) ──▶ mlflow ──▶ postgres (runs, traces/spans)
  headers:                 include_metadata                  validates RS256 JWT           │
  Authorization            batch(metadata_keys)              forwards Authorization        └────▶ s3 / SeaweedFS (artifacts)
  X-MLFLOW-WORKSPACE       headers_setter(from_context)
  x-mlflow-experiment-id
```

## Headers a client must send to the collector
| Header | Purpose | If missing |
|---|---|---|
| `Authorization: Bearer <jwt>` **or** `Cookie: machin-auth=<jwt>` | checked by the auth proxy | 401 at proxy, trace dropped |
| `x-mlflow-experiment-id` | target experiment (required by MLflow `/v1/traces`) | rejected by MLflow (required header; not tested), trace dropped |
| `X-MLFLOW-WORKSPACE` | target workspace | collector sets `default` |

## The key collector settings (`otel/collector.yaml`)
1. `receivers.otlp.protocols.*.include_metadata: true`: keeps incoming headers as metadata.
2. `processors.batch.metadata_keys: [authorization, cookie, x-mlflow-workspace, x-mlflow-experiment-id]`: **mandatory**.
   Without it the batch processor drops the metadata. It also partitions batches per token, workspace and
   experiment, so one caller's token is never used for another caller's spans.
3. `extensions.headers_setter` with `from_context`, used as `exporters.otlphttp.auth.authenticator`.
4. Exporter = `otlphttp` (`encoding: proto`) to `http://auth-proxy:8080/v1/traces`. MLflow only speaks OTLP/HTTP.

## Cookie auth (`Cookie: machin-auth=<jwt>`)
- **Collector:** `cookie` in `batch.metadata_keys` plus a `headers_setter` entry `Cookie ← from_context: cookie`. It forwards
  the caller's whole `Cookie` header. If the caller sent none, no `Cookie` header is added.
- **Proxy (Envoy):** `from_cookies: [machin-auth]` plus an explicit `from_headers: Authorization/Bearer` (setting
  `from_cookies` disables Envoy's default header lookup). The same JWT checks apply, and the browser UI works by setting the cookie.
- **OTLP clients:** `OTEL_EXPORTER_OTLP_TRACES_HEADERS=cookie=machin-auth%3D<jwt>,...` (the `=` inside the value
  must be URL-encoded; several cookies: `a%3D1%3B%20b%3D2`).
- **MLflow REST client:** `MLFLOW_TRACKING_TOKEN` only produces `Authorization: Bearer`. MLflow has no cookie setting,
  so a `RequestHeaderProvider` adds the `Cookie` header (`demo_app.py --auth cookie`). For real use, ship it as a
  package with an `mlflow.request_header_provider` entry point.

## Verified (scripts/e2e_test.py)
- Proxy: missing, garbage or expired JWT → 401; valid → 200; valid / garbage `machin-auth` cookie → 200 / 401.
- Traces sent with only the `machin-auth` cookie (HTTP and gRPC) land; a bad cookie is rejected.
- Workspace created and experiments created through the proxy with the MLflow client (`MLFLOW_TRACKING_TOKEN`).
- Trace via **OTLP/HTTP** and via **OTLP/gRPC** lands in the right workspace and experiment; child spans are kept.
- Trace to the `default` workspace lands in the default experiment.
- Bad or missing token on the collector side → rejected by the proxy, not stored.
- Workspace isolation: header `ws=default` with an experiment of another workspace → MLflow 404, not stored.
- Artifacts: `log_text` → stored in S3 under `artifacts/workspaces/<ws>/…` → downloaded back.
- Postgres `spans` table holds exactly the expected span counts.

## Realistic producer: `scripts/demo_app.py` (MLflow tracing SDK → collector)
A fake "support assistant" (RAG + tool call + chat model; no API key) instrumented the way an app team would
do it: `@mlflow.trace(span_type=...)`, `mlflow.start_span`, `Document` outputs, token usage, trace tags.
MLflow's **own** OTLP exporter sends the traces to the collector. It needs only the standard OTel env vars, no extra code:
```bash
OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://otel-collector:4318/v1/traces   # or http://otel-collector:4317
OTEL_EXPORTER_OTLP_TRACES_PROTOCOL=http/protobuf                         # or grpc
OTEL_EXPORTER_OTLP_TRACES_HEADERS=authorization=Bearer%20<jwt>,x-mlflow-workspace=<ws>,x-mlflow-experiment-id=<id>
```
With an OTLP endpoint set, MLflow exports there **instead of** the tracking server
(`MLFLOW_TRACE_ENABLE_OTLP_DUAL_EXPORT=true` sends to both). The script creates or reuses the workspace and experiment through
the proxy, sends N requests, then reads the traces back. Verified over HTTP (5/5) and gRPC (8/8): 5–6 spans
per trace with MLflow span types (AGENT, RETRIEVER, EMBEDDING, TOOL, PARSER, CHAT_MODEL) and tags
`user_id` / `session_id` / `app.version`.

**MLflow 3.18 bug (worked around in the script):** `mlflow.update_current_trace(tags=...)` + OTLP export →
`OtelSpanProcessor.on_end` writes the tags into the already-ended root span, raises
`Cannot mutate immutable BoundedAttributes` (opentelemetry-sdk 1.46) and **the root span is never exported**.
Workaround: set the tags as `mlflow.traceTag.<key>` attributes on the root span while it is still open.
MLflow's `/v1/traces` turns them back into trace tags. Also `mlflow.get_last_active_trace_id()` returns `None` in
OTLP mode. Read `span.trace_id` instead.

## Caveats / things to know before going further
- **The client does not see auth failures.** The collector answers 200 to the client and the 401 happens
  later, on export (collector logs `Permanent error … Dropping data`). If that matters, also validate the JWT
  at the collector, e.g. the `oidc` auth extension on the receiver (needs a real issuer with discovery).
- **Token expiry and retries/queues:** the token is the caller's. If export is retried or queued beyond the JWT's
  `exp`, it fails with 401. Keep retry windows short (`max_elapsed_time: 30s` here). Avoid persistent queues.
- `metadata_cardinality_limit` (1000) caps distinct token, workspace and experiment combinations held in the
  batcher at once. Raise it with many users or short-lived tokens.
- MLflow trusts the proxy. MLflow is not published on the host and only the proxy reaches it. In real
  deployments, keep MLflow on a private network.
- MinIO images are no longer publicly pullable, so SeaweedFS is used. Any S3 store works (`MLFLOW_S3_ENDPOINT_URL`).
- The Postgres URL `postgresql://` needs **psycopg v3** (`psycopg[binary]`) with MLflow 3.18 / SQLAlchemy 2.1.
- Here the docker daemon is remote, so configs are baked into images instead of bind-mounted, and the
  test runs as a compose service. The POC private key is copied into the `tester` image (test only).

## How to run
```bash
uv sync && uv run python scripts/gen_keys.py      # RSA key + JWKS (keys/)
docker compose up -d --build                       # postgres, s3, s3-init, mlflow, auth-proxy, otel-collector
docker compose run --rm --build tester             # e2e test (18 checks)
docker compose run --rm --build demo               # realistic MLflow-SDK app → collector (OTLP/HTTP)
docker compose run --rm --build demo --protocol grpc -n 20 --workspace default --experiment my-app
docker compose run --rm --build demo --auth cookie  # JWT sent as Cookie: machin-auth=<jwt> (SDK + OTLP)
uv run python scripts/gen_jwt.py alice             # mint a token for manual use
docker compose down -v                             # tear down
```
Endpoints (on the docker host): collector `4317` (gRPC) / `4318` (HTTP), auth proxy / MLflow UI `8080`,
S3 `8333`. MLflow itself is not exposed.

## Files
`docker-compose.yml` · `mlflow/Dockerfile` · `envoy/{Dockerfile,envoy.yaml}` · `otel/{Dockerfile,collector.yaml}` ·
`s3/{Dockerfile,s3.json}` · `scripts/{gen_keys.py,gen_jwt.py,e2e_test.py,demo_app.py,Dockerfile.tester}` · `keys/` · `LOGBOOK.md`
