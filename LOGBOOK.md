# LOGBOOK — OTel collector in front of MLflow (POC)

All times 2026-12-05 (UTC).

| # | Time | Action | Result / Decision |
|---|------|--------|-------------------|
| 1 | 17:49 | Read `INIT.md`, checked tooling | docker 29.2 + compose v5.8, uv, python 3.14 available. No `jq`. |
| 2 | 17:50 | Installed `mlflow` locally (scratch venv) to read the source | Latest = **MLflow 3.18.0**. `mlflow server --enable-workspaces` exists. |
| 3 | 17:51 | Read `mlflow/server/otel_api.py` + `utils/workspace_utils.py` | OTLP endpoint = `POST /v1/traces` (OTLP/HTTP, protobuf or JSON). Required header `x-mlflow-experiment-id`; workspace selected by header `X-MLFLOW-WORKSPACE` (falls back to `default`). MLflow has **no gRPC** OTLP receiver → collector must export with `otlphttp`. |
| 4 | 17:52 | Pulled images | `ghcr.io/mlflow/mlflow:v3.18.0`, `otel/opentelemetry-collector-contrib:0.166.0`, `envoyproxy/envoy:v1.36-latest`, `postgres:17` OK. **`minio/minio` & `quay.io/minio/minio` not pullable anymore** → switched S3 to **SeaweedFS** (`chrislusf/seaweedfs`), bucket created by an `amazon/aws-cli` init container. |
| 5 | 17:53 | MLflow image lacks DB/S3 deps | Custom `mlflow/Dockerfile` adds deps. |
| 6 | 17:53 | Chose the auth proxy | **Envoy `jwt_authn`** with a local JWKS (RS256). `forward: true` so the `Authorization` header reaches MLflow; `sub` claim copied to `x-auth-user`. `/health` is unauthenticated. Keys + tokens minted by `scripts/gen_keys.py` / `scripts/gen_jwt.py`. |
| 7 | 17:54 | Collector design | `otlp` receiver (gRPC 4317 + HTTP 4318) with `include_metadata: true`; `batch` processor with `metadata_keys: [authorization, x-mlflow-workspace, x-mlflow-experiment-id]` (otherwise metadata is lost **and** batches from different callers could be merged); `headers_setter` extension (`from_context`) as the `auth` of the `otlphttp` exporter → re-emits the 3 headers to `http://auth-proxy:8080/v1/traces`. |
| 8 | 17:55 | First `validate` of configs failed: mounted files appeared as directories | The docker daemon is on another host and can't see `/workspace` → **bind mounts don't work here**. Switched to baking configs into tiny images (`envoy/`, `otel/`, `s3/` Dockerfiles, build context = project root). Collector + Envoy configs then validated OK. |
| 9 | 17:56 | `docker compose up` → mlflow crashed: `No module named 'psycopg'` | SQLAlchemy 2.1 defaults the `postgresql://` dialect to psycopg **v3**. Replaced `psycopg2-binary` with `psycopg[binary]`. Stack healthy. |
| 10 | 17:57 | Host can't reach published ports (remote daemon) | Wrote `scripts/e2e_test.py` + `tester` service (compose profile `test`) running inside the compose network. |
| 11 | 18:00 | First e2e run: 11/12 | Only failure: "expired token" test minted `exp = now-60s`, which falls inside Envoy's default 60 s `clock_skew_seconds`. Test bug, not a stack bug → use `now-600s`. |
| 12 | 18:00 | Checked proxy + collector logs | Rejections came from the right layer: bad token → Envoy 401 `Jwt_is_not_in_the_form...`; no token → Envoy 401 `Jwt_is_missing`; header `ws=default` + experiment from another workspace → **MLflow 404** (workspace isolation). Collector logs `Permanent error ... Dropping data.` HTTP and gRPC exports with identical headers were merged into one batch (expected). |
| 13 | 18:00 | Added an artifact round-trip (`log_text` → `download_artifacts`) | Passes. Object visible in SeaweedFS at `s3://mlflow/artifacts/workspaces/<ws>/<exp>/<run>/artifacts/poc/hello.txt`. |
| 14 | 18:01 | Second e2e run | **13/13 checks passed.** |
| 15 | 18:01 | Checked Postgres `spans` table | 4 spans per workspace experiment (2 traces × 2 spans), 2 in each default experiment, none from the rejected exports. Traces live in Postgres; only artifacts go to S3. |
| 16 | 18:02 | Wrote `SUMMARY.md` | — |

### 2026-12-07 — realistic producer using the MLflow SDK

| # | Time | Action | Result / Decision |
|---|------|--------|-------------------|
| 17 | 16:30 | Read MLflow 3.18 `tracing/utils/otlp.py` + `provider.py` | With `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` set, MLflow replaces its tracking-server exporter with an OTLP `BatchSpanProcessor`. Protocol from `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL`, headers from `OTEL_EXPORTER_OTLP_TRACES_HEADERS` (read by the OTel SDK). |
| 18 | 16:31 | Wrote `scripts/demo_app.py` (fake RAG + tool + LLM support assistant, `@mlflow.trace`) and the `demo` compose service (profile `demo`, reuses the tester image) | — |
| 19 | 16:33 | First run: `TypeError: Cannot mutate immutable BoundedAttributes` in `OtelSpanProcessor.on_end`, 0 traces found | **MLflow bug.** Trace tags from `update_current_trace` are written into the ended root span. The exception skips `super().on_end`, so the root span is dropped. Workaround: set `mlflow.traceTag.<k>` attributes on the open root span. The server restores them as tags. |
| 20 | 16:35 | Second run: traces + tags in Postgres, but verification found 0 | `get_last_active_trace_id()` is `None` in OTLP-only mode. Now capturing `span.trace_id` inside the root span. |
| 21 | 16:37 | Runs over HTTP and gRPC | **5/5 and 8/8 traces found**, 5–6 spans each, span types and tags intact. e2e suite still 13/13. |

### 2026-12-10 — cookie-based auth (`Cookie: machin-auth=<jwt>`)

| # | Time | Action | Result / Decision |
|---|------|--------|-------------------|
| 22 | — | Need: the auth token travels as a cookie, not `Authorization` | Collector: `cookie` added to `batch.metadata_keys`, `headers_setter` upserts `Cookie` from context. Envoy: `from_cookies: [machin-auth]` + explicit `from_headers` (Authorization/Bearer), since `from_cookies` alone disables the default header lookup. |
| 23 | — | MLflow REST client and cookies | `MLFLOW_TRACKING_TOKEN` → `Authorization: Bearer` only, no cookie setting. `demo_app.py --auth cookie` registers a `RequestHeaderProvider` adding `Cookie`. For OTLP, `OTEL_EXPORTER_OTLP_TRACES_HEADERS=cookie=machin-auth%3D<jwt>`. |
| 24 | — | e2e + demo | **18/18** (new: cookie accepted/rejected at proxy; cookie-only traces over HTTP and gRPC land; bad cookie rejected). `demo --auth cookie`: 4/4 over HTTP and 4/4 over gRPC. |

