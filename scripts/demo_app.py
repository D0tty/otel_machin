"""Realistic producer: a small "support assistant" instrumented with the MLflow tracing SDK.

Instead of hand-built OTel spans, this uses what an application team would actually write
(`@mlflow.trace`, `mlflow.start_span`, span types, trace tags). MLflow's own OTLP exporter is
switched on through the standard OTel env vars, so traces go:

    app (mlflow SDK) --OTLP--> otel-collector --> auth-proxy (JWT) --> mlflow

No LLM API key is needed: retrieval, the tool and the "LLM" are deterministic fakes, but the
span tree, span types, inputs/outputs and token usage look like a real RAG + tool-calling agent.

Usage (inside the compose network, see the `demo` service):
    python scripts/demo_app.py                          # OTLP/HTTP, new workspace + experiment
    python scripts/demo_app.py --protocol grpc -n 10
    python scripts/demo_app.py --workspace default --experiment my-app --token "$JWT"
"""
import argparse, os, random, subprocess, sys, time, urllib.parse, uuid

HERE = os.path.dirname(os.path.abspath(__file__))

p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
p.add_argument("--protocol", choices=["http", "grpc"], default="http", help="OTLP protocol to the collector")
p.add_argument("--workspace", default=None, help="MLflow workspace (default: create a new demo-xxxx one)")
p.add_argument("--experiment", default="support-assistant", help="experiment name (created if missing)")
p.add_argument("-n", "--requests", type=int, default=5, help="number of user requests to simulate")
p.add_argument("--token", default=os.environ.get("JWT"), help="Bearer JWT (default: minted with gen_jwt.py)")
p.add_argument("--auth", choices=["header", "cookie"], default="header",
               help="send the JWT as 'Authorization: Bearer' or as 'Cookie: <cookie-name>=<jwt>'")
p.add_argument("--cookie-name", default="machin-auth", help="cookie carrying the JWT when --auth cookie")
p.add_argument("--user", default="alice", help="JWT subject when minting a token")
p.add_argument("--proxy", default=os.environ.get("PROXY_URL", "http://auth-proxy:8080"))
p.add_argument("--otel-http", default=os.environ.get("OTEL_HTTP", "http://otel-collector:4318/v1/traces"))
p.add_argument("--otel-grpc", default=os.environ.get("OTEL_GRPC", "http://otel-collector:4317"))
p.add_argument("--no-verify", action="store_true", help="skip reading the traces back from MLflow")
args = p.parse_args()

token = args.token or subprocess.check_output(
    [sys.executable, f"{HERE}/gen_jwt.py", args.user], text=True).strip()

# --- 1. setup through the auth proxy with the normal MLflow client -------------------------
os.environ["MLFLOW_TRACKING_URI"] = args.proxy
auth_header = ({"authorization": f"Bearer {token}"} if args.auth == "header"
               else {"cookie": f"{args.cookie_name}={token}"})
if args.auth == "header":
    os.environ["MLFLOW_TRACKING_TOKEN"] = token  # MLflow REST client -> "Authorization: Bearer <token>"
import mlflow  # noqa: E402
from mlflow import MlflowClient  # noqa: E402

if args.auth == "cookie":
    # MLflow has no env var for a cookie. A RequestHeaderProvider adds it to every REST call.
    # Real deployments: ship this class in a package with an `mlflow.request_header_provider`
    # entry point instead of registering it through the private registry like here.
    from mlflow.tracking.request_header.abstract_request_header_provider import RequestHeaderProvider
    from mlflow.tracking.request_header.registry import _request_header_provider_registry

    class CookieAuthProvider(RequestHeaderProvider):
        def in_context(self):
            return True

        def request_headers(self):
            return {"Cookie": auth_header["cookie"]}

    _request_header_provider_registry.register(CookieAuthProvider)

workspace = args.workspace or f"demo-{uuid.uuid4().hex[:6]}"
if workspace not in [w.name for w in mlflow.list_workspaces()]:
    mlflow.create_workspace(workspace, description="demo_app.py workspace")
mlflow.set_workspace(workspace)
client = MlflowClient()
exp = client.get_experiment_by_name(args.experiment)
exp_id = exp.experiment_id if exp else client.create_experiment(args.experiment)
print(f"workspace={workspace} experiment={args.experiment} ({exp_id}) protocol={args.protocol} auth={args.auth}")

# --- 2. point MLflow tracing at the collector (standard OTel env vars) ---------------------
# Must be set before the first trace: MLflow builds its tracer provider lazily. With an OTLP
# endpoint set, MLflow exports to it *instead of* the tracking server. The exporter reads
# its headers from OTEL_EXPORTER_OTLP_TRACES_HEADERS (values URL-encoded per the OTel spec).
headers = {**auth_header, "x-mlflow-workspace": workspace, "x-mlflow-experiment-id": exp_id}
os.environ["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = args.otel_http if args.protocol == "http" else args.otel_grpc
os.environ["OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"] = "http/protobuf" if args.protocol == "http" else "grpc"
os.environ["OTEL_EXPORTER_OTLP_TRACES_HEADERS"] = ",".join(f"{k}={urllib.parse.quote(v)}" for k, v in headers.items())
os.environ["OTEL_EXPORTER_OTLP_TRACES_INSECURE"] = "true"
os.environ.setdefault("OTEL_SERVICE_NAME", "support-assistant")
mlflow.tracing.reset()  # make sure the provider picks up the env vars above

from mlflow.entities import Document, SpanType  # noqa: E402
from mlflow.tracing.constant import SpanAttributeKey  # noqa: E402

# --- 3. the "application" ------------------------------------------------------------------
KB = [
    Document(id="kb-1", page_content="Refunds are processed within 5 business days.", metadata={"src": "faq.md"}),
    Document(id="kb-2", page_content="Premium plans include 24/7 phone support.", metadata={"src": "plans.md"}),
    Document(id="kb-3", page_content="Passwords can be reset from Settings > Security.", metadata={"src": "faq.md"}),
    Document(id="kb-4", page_content="Orders ship from Lyon within 48 hours.", metadata={"src": "shipping.md"}),
]
APP_VERSION = "0.3.1"
trace_ids: list[str] = []
ORDERS = {"A-1001": "shipped", "A-1002": "processing", "A-1003": "delivered"}
QUESTIONS = [
    "How long does a refund take?",
    "Where is my order A-1002?",
    "How do I reset my password?",
    "Do premium plans include phone support?",
    "Has order A-1003 arrived?",
    "When will my order ship?",
]


@mlflow.trace(span_type=SpanType.EMBEDDING)
def embed(text: str) -> list[float]:
    time.sleep(0.01)
    rnd = random.Random(text)
    return [round(rnd.random(), 4) for _ in range(8)]


@mlflow.trace(span_type=SpanType.RETRIEVER)
def retrieve(query: str, k: int = 2) -> list[Document]:
    embed(query)
    def words(t):
        return {w.strip("?.,>").removesuffix("s") for w in t.lower().split()} - {"", "a", "the", "my", "do", "i", "is"}
    ranked = sorted(KB, key=lambda d: -len(words(query) & words(d.page_content)))
    return ranked[:k]


@mlflow.trace(span_type=SpanType.TOOL)
def lookup_order(order_id: str) -> dict:
    time.sleep(0.02)
    return {"order_id": order_id, "status": ORDERS.get(order_id, "unknown")}


@mlflow.trace(span_type=SpanType.CHAT_MODEL)
def chat_model(messages: list[dict], model: str = "fake-llm-1") -> dict:
    time.sleep(random.uniform(0.05, 0.15))
    context = messages[-1]["content"]
    span = mlflow.get_current_active_span()
    prompt_tokens = sum(len(m["content"].split()) for m in messages)
    facts = context.splitlines()[1:]
    completion = f"Based on our records: {facts[-1] if 'order' in context.lower() and 'Order' in facts[-1] else facts[0]}"
    usage = {"input_tokens": prompt_tokens, "output_tokens": len(completion.split()),
             "total_tokens": prompt_tokens + len(completion.split())}
    span.set_attributes({"model": model, "temperature": 0.2})
    span.set_attribute("mlflow.chat.tokenUsage", usage)
    return {"role": "assistant", "content": completion, "usage": usage}


@mlflow.trace(span_type=SpanType.AGENT, name="support_assistant")
def answer(question: str, user_id: str, session_id: str) -> str:
    # Trace tags. NOT mlflow.update_current_trace(tags=...): in MLflow 3.18 + opentelemetry-sdk>=1.39 the
    # OTLP span processor then writes those tags into the already-ended root span, hits
    # "Cannot mutate immutable BoundedAttributes" and drops the root span. Setting the
    # attributes that processor would have written, while the span is still open, works:
    # MLflow's /v1/traces turns `mlflow.traceTag.<k>` attributes back into trace tags.
    tags = {"user_id": user_id, "session_id": session_id, "app.version": APP_VERSION}
    mlflow.get_current_active_span().set_attributes(
        {SpanAttributeKey.TRACE_TAG_PREFIX + k: v for k, v in tags.items()})
    docs = retrieve(question)
    facts = [d.page_content for d in docs]
    if "order" in question.lower():
        order_id = next((w.strip("?.,") for w in question.split() if w.startswith("A-")), None)
        if order_id:
            facts.append(f"Order {order_id} is {lookup_order(order_id)['status']}.")
    with mlflow.start_span("build_prompt", span_type=SpanType.PARSER) as s:
        s.set_inputs({"question": question, "facts": facts})
        messages = [{"role": "system", "content": "You are a helpful support assistant."},
                    {"role": "user", "content": question + "\n" + "\n".join(facts)}]
        s.set_outputs(messages)
    trace_ids.append(mlflow.get_current_active_span().trace_id)  # get_last_active_trace_id() is None in OTLP mode
    return chat_model(messages)["content"]


# --- 4. simulate traffic ---------------------------------------------------------------------
for i in range(args.requests):
    q = QUESTIONS[i % len(QUESTIONS)]
    print(f"  [{i + 1}/{args.requests}] {q} -> {answer(q, user_id=f'user-{i % 3}', session_id=f'sess-{i // 2}')}")

from mlflow.tracing.provider import provider  # noqa: E402
provider.get().force_flush()  # drain MLflow's BatchSpanProcessor to the collector
print(f"exported {len(trace_ids)} traces to the collector ({args.protocol})")

if args.no_verify:
    sys.exit(0)

# --- 5. read them back from MLflow through the proxy ---------------------------------------
deadline, found = time.time() + 30, []
while time.time() < deadline:
    found = mlflow.search_traces(locations=[exp_id], filter_string=f"tags.`app.version` = '{APP_VERSION}'",
                                 max_results=1000, return_type="list")
    if len({t.info.trace_id for t in found} & set(trace_ids)) == len(trace_ids):
        break
    time.sleep(2)
got = [t for t in found if t.info.trace_id in set(trace_ids)]
print(f"found {len(got)}/{len(trace_ids)} traces in MLflow workspace={workspace} experiment={exp_id}")
for t in got[:3]:
    print(f"  {t.info.trace_id}  spans={[s.name for s in t.data.spans]}  tags.user_id={t.info.tags.get('user_id')}")
sys.exit(0 if len(got) == len(trace_ids) else 1)
