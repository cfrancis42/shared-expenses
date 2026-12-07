"""Run GoTrue and PostgREST with synthetic users on a disposable internal network."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import secrets
import subprocess
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
suffix = uuid.uuid4().hex[:12]
network = f"v11-api-{suffix}"
database = f"{network}-db"
auth = f"{network}-auth"
api = f"{network}-rest"
client = f"{network}-client"


def run(command, source=None, environment=None):
    return subprocess.run(command, input=source, env=environment, capture_output=True,
                          text=True, check=True, timeout=90).stdout.strip()


endpoint = os.environ.get("DOCKER_HOST") or run([
    "docker", "context", "inspect", "--format", '{{(index .Endpoints "docker").Host}}'
])
if not endpoint.startswith("unix://"):
    raise SystemExit("A local Docker socket is required.")
docker = ["docker", "--host", endpoint]
db_url = "postgresql://postgres@db:5432/postgres"
jwt_secret = secrets.token_hex(32)
password = secrets.token_urlsafe(24)


def launch(name, alias, image, variables, *arguments):
    command = docker + ["run", "-d", "--name", name, "--network", network,
                        "--network-alias", alias]
    for key in variables:
        command += ["-e", key]
    if name == database:
        command += ["--tmpfs", "/var/lib/postgresql/data"]
    run(command + [image, *arguments], environment={**os.environ, **variables})
    launched.append(name)


def sql(statement):
    return run(docker + ["exec", "-i", database, "psql", "-XqAt", "-U", "postgres",
                         "-v", "ON_ERROR_STOP=1"], statement)


def eventually(callback):
    for _ in range(120):
        if callback():
            return
        time.sleep(0.25)
    raise AssertionError("Isolated service failed to start")


def http(service, path, token=None, payload=None, method=None, profile=None):
    # The caller is inside the isolated Docker network. It disables proxies
    # and redirects and never prints tokens or API response bodies.
    url = {"auth": "http://auth:9999", "api": "http://api:3000"}[service] + path
    client_script = """
import http.client
import json
import sys
from urllib.parse import urlsplit

url, token, payload, method, profile = json.load(sys.stdin)
target = urlsplit(url)
headers = {'Content-Type': 'application/json'}
if token:
    headers['Authorization'] = 'Bearer ' + token
if profile:
    headers['Accept-Profile'] = profile
path = target.path + ('?' + target.query if target.query else '')
body = None if payload is None else json.dumps(payload).encode()
connection = http.client.HTTPConnection(target.hostname, target.port, timeout=10)
try:
    connection.request(method or ('GET' if body is None else 'POST'), path, body, headers)
    response = connection.getresponse()
    body = response.read()
except OSError:
    print(json.dumps([0, None]))
else:
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    print(json.dumps([response.status, data]))
finally:
    connection.close()

"""
    return json.loads(run(docker + ["exec", "-i", client, "python", "-c", client_script],
                          json.dumps([url, token, payload, method, profile])))


checks = 0


def check(label, result):
    global checks
    if not result:
        raise AssertionError(label)
    checks += 1
    print(f"PASS {label}", flush=True)


def sign_in(label):
    credentials = {"email": f"{label}@synthetic.example", "password": password}
    status, _ = http("auth", "/signup", payload=credentials)
    if status != 200:
        raise AssertionError(f"Synthetic signup failed (HTTP {status})")
    status, response = http("auth", "/token?grant_type=password", payload=credentials)
    if status != 200:
        raise AssertionError(f"Synthetic password grant failed (HTTP {status})")
    return str(uuid.UUID(response["user"]["id"])), response["access_token"]


launched = []
run(docker + ["network", "create", "--internal", network])
try:
    launch(database, "db", "postgres:17-alpine", {"POSTGRES_HOST_AUTH_METHOD": "trust"})
    def database_ready():
        try:
            return sql("SELECT 1") == "1"
        except subprocess.CalledProcessError:
            return False
    eventually(database_ready)
    sql((ROOT / "tests/synthetic-baseline.sql").read_text())
    sql("""CREATE ROLE authenticator NOINHERIT LOGIN;
           GRANT anon, authenticated TO authenticator;""")
    sql((ROOT / "database/payments.sql").read_text())
    launch(client, "client", "python:3.12-alpine", {}, "sleep", "3600")
    launch(auth, "auth", "supabase/gotrue:v2.187.0", {
        "GOTRUE_DB_DRIVER": "postgres", "GOTRUE_DB_DATABASE_URL": db_url + "?sslmode=disable&search_path=auth",
        "DB_NAMESPACE": "auth", "GOTRUE_API_HOST": "0.0.0.0", "GOTRUE_API_PORT": "9999",
        "API_EXTERNAL_URL": "http://auth:9999", "GOTRUE_SITE_URL": "http://auth:9999",
        "GOTRUE_JWT_SECRET": jwt_secret, "GOTRUE_JWT_DEFAULT_GROUP_NAME": "authenticated",
        "GOTRUE_EXTERNAL_EMAIL_ENABLED": "true", "GOTRUE_MAILER_AUTOCONFIRM": "true"
    })
    launch(api, "api", "postgrest/postgrest:v14.5", {
        "PGRST_DB_URI": "postgresql://authenticator@db:5432/postgres",
        "GHCRTS": "-N2", "PGRST_DB_SCHEMAS": "public", "PGRST_DB_ANON_ROLE": "anon", "PGRST_JWT_SECRET": jwt_secret
    })
    eventually(lambda: http("auth", "/health")[0] == 200)
    eventually(lambda: http("api", "/rpc/v11_balance")[0] in (401, 403))
    first, first_token = sign_in("member-a")
    second, second_token = sign_in("member-b")
    v2_only, v2_token = sign_in("v2-only")
    check("GoTrue issued live tokens for three distinct synthetic users", len({first, second, v2_only}) == 3)
    sql(f"""DELETE FROM public.purchases;
            DELETE FROM public.profiles;
            INSERT INTO public.profiles VALUES ('{first}','Synthetic A','admin'), ('{second}','Synthetic B','member');
            INSERT INTO public.v2_profiles VALUES ('{v2_only}');
            SELECT v11_payments.activate('{first}','{second}',1200);""")
    check("anonymous Data API calls are denied", http("api", "/rpc/v11_balance")[0] in (401, 403))
    check("valid V2-only token is denied on the V1 RPC", http("api", "/rpc/v11_balance", v2_token)[0] == 403)
    status, quote = http("api", "/rpc/v11_balance", first_token)
    check("authorized member reads cutover state through PostgREST", status == 200 and quote["balance"] == "1200")
    check("private schema cannot be selected through PostgREST",
          http("api", "/events", first_token, profile="v11_payments")[0] == 406)
    check("authenticated users cannot promote their V1 role", http(
        "api", f"/profiles?id=eq.{second}", second_token, {"role": "admin"}, "PATCH")[0] == 403)
    request = {"request_id": str(uuid.uuid4()), "expected_revision": quote["revision"],
               "action": "record", "payment_id": None, "payer": second, "cents": "1200",
               "reason": None, "expected_event": None}
    competing = {**request, "request_id": str(uuid.uuid4())}
    with ThreadPoolExecutor() as workers:
        first_result = workers.submit(http, "api", "/rpc/v11_write_payment", first_token, request)
        second_result = workers.submit(http, "api", "/rpc/v11_write_payment", second_token, competing)
        results = [first_result.result(), second_result.result()]
    check("concurrent authenticated RPCs commit one payment and fence the stale quote",
          sum(status == 200 for status, _ in results) == 1 and
          any(status == 409 and body and body["code"] == "PT409" for status, body in results))
    history_status, history = http("api", "/rpc/v11_payment_history", second_token, {
        "date_start": None, "date_end": None, "snapshot_event": None,
        "before_event": None, "page_size": 100
    })
    check("member sees one settlement with audit through the Data API",
          history_status == 200 and len(history["items"]) == 1 and
          history["items"][0]["events"][0]["action"] == "record")
    check("a V2-only user reads no V1 purchase rows under RLS",
          http("api", "/purchases", v2_token) == [200, []])
    _, settled = http("api", "/rpc/v11_balance", first_token)
    purchase_status, _ = http("api", "/purchases", first_token, {
        "purchase_date": "2025-01-01", "amount": 2, "paid_by": first, "entered_by": first
    })
    stale = {**request, "request_id": str(uuid.uuid4()), "expected_revision": settled["revision"], "cents": "100"}
    stale_status, stale_body = http("api", "/rpc/v11_write_payment", second_token, stale)
    check("real authenticated purchase write fences a previously issued payment quote",
          purchase_status == 201 and stale_status == 409 and stale_body["code"] == "PT409")
    print(f"{checks} GoTrue/PostgREST assertions passed")
finally:
    for name in reversed(launched):
        run(docker + ["rm", "-fv", name])
    run(docker + ["network", "rm", network])
