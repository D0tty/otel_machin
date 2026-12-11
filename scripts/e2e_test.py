"""End-to-end POC test. Runs inside the compose network (see `tester` service).

client --OTLP(+Authorization, X-MLFLOW-WORKSPACE, x-mlflow-experiment-id)--> otel-collector
       --OTLP/HTTP(same headers)--> auth-proxy (JWT check) --> mlflow (workspaces, postgres, s3)
"""
import os, subprocess, sys, time, uuid
import requests

PROXY = os.environ.get("PROXY_URL", "http://auth-proxy:8080")
OTEL_HTTP = os.environ.get("OTEL_HTTP", "http://otel-collector:4318/v1/traces")
OTEL_GRPC = os.environ.get("OTEL_GRPC", "otel-collector:4317")
HERE = os.path.dirname(__file__)
results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}", flush=True)


def jwt(sub="poc-user", ttl=3600):
    return subprocess.check_output([sys.executable, f"{HERE}/gen_jwt.py", sub, str(ttl)], text=True).strip()


TOKEN = jwt()
AUTH = {"Authorization": f"Bearer {TOKEN}"}

# 1. auth proxy behaviour --------------------------------------------------------------
url = f"{PROXY}/api/2.0/mlflow/experiments/search?max_results=1"
check("proxy rejects missing token", requests.get(url).status_code == 401)
check("proxy rejects garbage token", requests.get(url, headers={"Authorization": "Bearer nope"}).status_code == 401)
check("proxy rejects expired token (>60s clock skew)", requests.get(url, headers={"Authorization": f"Bearer {jwt(ttl=-600)}"}).status_code == 401)
check("proxy accepts valid token", requests.get(url, headers=AUTH).status_code == 200)
COOKIE = {"Cookie": f"machin-auth={TOKEN}"}
check("proxy accepts valid token in machin-auth cookie", requests.get(url, headers=COOKIE).status_code == 200)
check("proxy rejects garbage machin-auth cookie", requests.get(url, headers={"Cookie": "machin-auth=nope"}).status_code == 401)

# 2. workspace + experiments through the proxy (MLflow client sends Bearer token) -------
os.environ["MLFLOW_TRACKING_URI"] = PROXY
os.environ["MLFLOW_TRACKING_TOKEN"] = TOKEN
import mlflow
from mlflow import MlflowClient

ws = f"team-{uuid.uuid4().hex[:6]}"
mlflow.create_workspace(ws, description="POC workspace")
check("workspace created", ws in [w.name for w in mlflow.list_workspaces()], ws)

mlflow.set_workspace(ws)
exp_ws = MlflowClient().create_experiment(f"otel-poc-{uuid.uuid4().hex[:6]}")
mlflow.set_workspace("default")
exp_default = MlflowClient().create_experiment(f"otel-poc-default-{uuid.uuid4().hex[:6]}")
print(f"workspace={ws} exp_ws={exp_ws} exp_default={exp_default}")

# 3. send traces to the collector -----------------------------------------------------
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter as HttpExp
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter as GrpcExp


def send(exporter, root_name):
    tp = TracerProvider(resource=Resource.create({"service.name": "otel-poc-client"}))
    tp.add_span_processor(SimpleSpanProcessor(exporter))
    tr = tp.get_tracer("poc")
    with tr.start_as_current_span(root_name) as root:
        root.set_attribute("poc.kind", "root")
        with tr.start_as_current_span("child-llm-call") as c:
            c.set_attribute("poc.kind", "child")
    tp.shutdown()
    return format(root.get_span_context().trace_id, "032x")


def hdrs(token, workspace, exp):
    return {"authorization": f"Bearer {token}", "x-mlflow-workspace": workspace, "x-mlflow-experiment-id": exp}


def hdrs_cookie(token, workspace, exp):
    return {"cookie": f"machin-auth={token}", "x-mlflow-workspace": workspace, "x-mlflow-experiment-id": exp}


sent = {
    "http": send(HttpExp(endpoint=OTEL_HTTP, headers=hdrs(TOKEN, ws, exp_ws)), "root-via-http"),
    "grpc": send(GrpcExp(endpoint=OTEL_GRPC, insecure=True, headers=hdrs(TOKEN, ws, exp_ws)), "root-via-grpc"),
    "default_ws": send(HttpExp(endpoint=OTEL_HTTP, headers=hdrs(TOKEN, "default", exp_default)), "root-default-ws"),
    "bad_token": send(HttpExp(endpoint=OTEL_HTTP, headers=hdrs("not-a-jwt", ws, exp_ws)), "root-bad-token"),
    "no_token": send(HttpExp(endpoint=OTEL_HTTP, headers={"x-mlflow-workspace": ws, "x-mlflow-experiment-id": exp_ws}), "root-no-token"),
    "cookie_http": send(HttpExp(endpoint=OTEL_HTTP, headers=hdrs_cookie(TOKEN, ws, exp_ws)), "root-cookie-http"),
    "cookie_grpc": send(GrpcExp(endpoint=OTEL_GRPC, insecure=True, headers=hdrs_cookie(TOKEN, ws, exp_ws)), "root-cookie-grpc"),
    "bad_cookie": send(HttpExp(endpoint=OTEL_HTTP, headers=hdrs_cookie("not-a-jwt", ws, exp_ws)), "root-bad-cookie"),
    "cross_ws": send(HttpExp(endpoint=OTEL_HTTP, headers=hdrs(TOKEN, "default", exp_ws)), "root-cross-ws"),
}
print("sent trace ids:", sent)


# 4. verify in MLflow ----------------------------------------------------------------
def names_in(workspace, exp):
    mlflow.set_workspace(workspace)
    traces = mlflow.search_traces(locations=[exp], return_type="list")
    return {t.data.spans[0].name if t.data.spans else None for t in traces} | {
        s.name for t in traces for s in t.data.spans}


deadline = time.time() + 30
while time.time() < deadline:
    got_ws = names_in(ws, exp_ws)
    if {"root-via-http", "root-via-grpc", "root-cookie-http", "root-cookie-grpc"} <= got_ws:
        break
    time.sleep(2)
time.sleep(5)  # give rejected exports time to (not) land
got_ws = names_in(ws, exp_ws)
got_default = names_in("default", exp_default)
print("spans in workspace exp:", sorted(n for n in got_ws if n))
print("spans in default exp:  ", sorted(n for n in got_default if n))

check("OTLP/HTTP trace landed in workspace experiment", "root-via-http" in got_ws)
check("OTLP/gRPC trace landed in workspace experiment", "root-via-grpc" in got_ws)
check("OTLP/HTTP trace with machin-auth cookie landed", "root-cookie-http" in got_ws)
check("OTLP/gRPC trace with machin-auth cookie landed", "root-cookie-grpc" in got_ws)
check("bad cookie trace was rejected (not stored)", "root-bad-cookie" not in got_ws)
check("child spans preserved", "child-llm-call" in got_ws)
check("default-workspace trace landed in default experiment", "root-default-ws" in got_default)
check("bad token trace was rejected (not stored)", "root-bad-token" not in got_ws)
check("missing token trace was rejected (not stored)", "root-no-token" not in got_ws)
check("cross-workspace write rejected (exp of ws A via header ws=default)", "root-cross-ws" not in got_ws)

# 5. artifacts go to S3 (proxied by MLflow --serve-artifacts) ---------------------------
mlflow.set_workspace(ws)
with mlflow.start_run(experiment_id=exp_ws) as run:
    mlflow.log_text("hello from the otel poc", "poc/hello.txt")
art_uri = run.info.artifact_uri
local = mlflow.artifacts.download_artifacts(f"{art_uri}/poc/hello.txt")
check("artifact round-trip via proxy -> mlflow -> s3", open(local).read() == "hello from the otel poc", art_uri)

failed = [r for r in results if not r[1]]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
