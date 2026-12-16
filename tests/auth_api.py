"""Run GoTrue and PostgREST with synthetic users on a disposable internal network."""
from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import secrets
import subprocess
import time
import uuid

from combined_support import CONTAINER_LIBRARY, SCOPE_MIGRATION, enable_container_safeupdate

ROOT = Path(__file__).resolve().parents[1]
parser = ArgumentParser(description=__doc__)
parser.add_argument("--v2-fixture", type=Path, default=ROOT / "tests/v2_boundary_fixture.sql",
                    help="Optional locally reviewed V2 baseline; defaults to the synthetic fixture.")
args = parser.parse_args()
images = {
    "postgres": "postgres:17-alpine@sha256:f9cf3e1f0066f0eb0c48707d864f0ac5941e9ff454a072077d97a4d278d07d73",
    "python": "python:3.12-alpine@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89",
    "auth": "supabase/gotrue:v2.187.0@sha256:8b0b3f68d9a8667e183b481ff74f5d72eedc1e8b70f6bde2aab1e5d79d16df62",
    "api": "postgrest/postgrest:v14.5@sha256:b574528fe109c8343c1247155734d03df8c34b462f342dca0ccc20244fc36ef9",
}
suffix = uuid.uuid4().hex[:12]
network = f"v11-api-{suffix}"
database = f"{network}-db"
auth = f"{network}-auth"
api = f"{network}-rest"
client = f"{network}-client"


def run(command, source=None, environment=None):
    result = subprocess.run(command, input=source, env=environment, capture_output=True,
                            text=True, timeout=90)
    if result.returncode:
        if "run" in command:
            raise RuntimeError(f"Docker service launch failed: {result.stderr.strip()}")
        raise subprocess.CalledProcessError(result.returncode, command, result.stdout, result.stderr)
    return result.stdout.strip()


endpoint = os.environ.get("DOCKER_HOST") or run([
    "docker", "context", "inspect", "--format", '{{(index .Endpoints "docker").Host}}'
])
if not endpoint.startswith("unix://"):
    raise SystemExit("A local Docker socket is required.")
docker = ["docker", "--host", endpoint]
db_url = "postgresql://postgres@db:5432/postgres"
jwt_secret = secrets.token_hex(32)
password = secrets.token_urlsafe(24)
compact = None
if os.environ.get("V11_STORAGE_VFS") == "1":
    import storage_api as compact
    compact.network = network
    db_url = "postgresql://postgres@127.0.0.1:5432/postgres"


def launch(name, alias, image, variables, *arguments):
    if compact:
        if alias == "db":
            compact.launch_db(("db", "auth", "rest"))
        elif alias == "auth":
            compact.compact_service("auth", {**variables, "GOTRUE_API_HOST": "127.0.0.1",
                                    "GOTRUE_DB_MIGRATIONS_PATH": "/usr/local/etc/auth/migrations"},
                                    ("/usr/local/bin/auth",))
        elif alias == "api":
            compact.compact_service("rest", {**variables, "PGRST_SERVER_HOST": "127.0.0.1",
                                    "PGRST_DB_URI": "postgresql://authenticator@127.0.0.1:5432/postgres"},
                                    ("/bin/postgrest",))
        return
    command = docker + ["run", "-d", "--name", name, "--network", network,
                        "--network-alias", alias]
    for key in variables:
        command += ["-e", key]
    if name == database:
        command += ["--tmpfs", "/var/lib/postgresql/data"]
    run(command + [image, *arguments], environment={**os.environ, **variables})
    launched.append(name)


def sql(statement):
    if compact:
        return compact.sql(statement)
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
    if compact:
        url = url.replace("http://auth:", "http://127.0.0.1:").replace("http://api:", "http://127.0.0.1:")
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
    launch(database, "db", images["postgres"], {"POSTGRES_HOST_AUTH_METHOD": "trust"})
    def database_ready():
        try:
            return sql("SELECT 1") == "1"
        except subprocess.CalledProcessError:
            return False
    eventually(database_ready)
    sql((ROOT / "tests/synthetic-baseline.sql").read_text())
    sql((ROOT / "tests/acl_fixture.sql").read_text())
    launch(client, "client", images["python"], {}, "sleep", "3600")
    launch(auth, "auth", images["auth"], {
        "GOTRUE_DB_DRIVER": "postgres", "GOTRUE_DB_DATABASE_URL": db_url + "?sslmode=disable&search_path=auth",
        "DB_NAMESPACE": "auth", "GOTRUE_API_HOST": "0.0.0.0", "GOTRUE_API_PORT": "9999",
        "API_EXTERNAL_URL": "http://auth:9999", "GOTRUE_SITE_URL": "http://auth:9999",
        "GOTRUE_JWT_SECRET": jwt_secret, "GOTRUE_JWT_DEFAULT_GROUP_NAME": "authenticated",
        "GOTRUE_EXTERNAL_EMAIL_ENABLED": "true", "GOTRUE_MAILER_AUTOCONFIRM": "true"
    })
    eventually(lambda: http("auth", "/health")[0] == 200)
    sql(args.v2_fixture.read_text())
    sql((ROOT / "database/payments.sql").read_text())
    sql(SCOPE_MIGRATION.read_text())
    if compact:
        guarded = compact.enable_authenticator_safeupdate()
    else:
        def write_library(data):
            subprocess.run(docker + ["exec", "-i", database, "sh", "-ec",
                           f"cat > {CONTAINER_LIBRARY}; chmod 755 {CONTAINER_LIBRARY}"],
                           input=data, check=True, capture_output=True, timeout=30)

        guarded = enable_container_safeupdate(write_library, sql, "authenticator")
    sql((ROOT / "database/v12_settlements.sql").read_text())
    probes = json.loads(sql((ROOT / "tests/acl_probes.sql").read_text()))
    for probe, passed in probes.items():
        check(probe.replace("_", " "), passed is True)
    launch(api, "api", images["api"], {
        "PGRST_DB_URI": "postgresql://authenticator@db:5432/postgres",
        "GHCRTS": "-N2", "PGRST_DB_SCHEMAS": "public", "PGRST_DB_ANON_ROLE": "anon", "PGRST_JWT_SECRET": jwt_secret
    })
    eventually(lambda: http("api", "/rpc/v11_balance")[0] in (401, 403))
    first, first_token = sign_in("member-a")
    second, second_token = sign_in("member-b")
    v2_only, v2_token = sign_in("v2-only")
    check("GoTrue issued live tokens for three distinct synthetic users", len({first, second, v2_only}) == 3)
    sql(f"""DELETE FROM public.purchases;
            DELETE FROM public.profiles;
            INSERT INTO public.profiles VALUES ('{first}','Synthetic A','admin'), ('{second}','Synthetic B','member');
            INSERT INTO public.v2_profiles(id,display_name) VALUES ('{v2_only}','Synthetic V2');
            INSERT INTO public.categories VALUES (1, 'Synthetic category');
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
    check("V2-only user cannot read V1 profiles or categories", all(
        http("api", route, v2_token) == [200, []] for route in ("/profiles", "/categories")
    ))
    check("V1 member can read V1 category and profile rows", all(
        status == 200 and bool(rows)
        for status, rows in (http("api", route, first_token) for route in ("/profiles", "/categories"))
    ))
    created_status, group = http("api", "/rpc/v2_create_group", v2_token, {"p_name": "Synthetic V2 Group"})
    check("V2-only user can create a group with membership through the V2 RPC",
          created_status == 200 and bool(uuid.UUID(group)) and
          http("api", "/rpc/v2_is_group_member", v2_token, {"p_group_id": group}) == [200, True] and
          http("api", "/rpc/v2_is_group_admin", v2_token, {"p_group_id": group}) == [200, True])
    check("V1-only token sees no V2 private profiles, groups, or memberships", all(
        http("api", route, first_token) == [200, []]
        for route in ("/v2_profiles", "/v2_groups", "/v2_group_members")
    ))
    check("V1-only token cannot query a positive shared-group or administrator result",
          http("api", "/rpc/v2_shares_group", first_token, {"p_user_id": v2_only}) == [200, False] and
          http("api", "/rpc/v2_is_group_admin", first_token, {"p_group_id": group}) == [200, False] and
          http("api", "/rpc/v2_create_group", first_token, {"p_name": "Denied synthetic group"})[0] >= 400)
    winner_index = next(index for index, (status, _) in enumerate(results) if status == 200)
    winner_request, winner_token = [(request, first_token), (competing, second_token)][winner_index]
    replay_status, replay_body = http("api", "/rpc/v11_write_payment", winner_token, winner_request)
    check("matching request replay through authenticated REST returns the same payment",
          replay_status == 200 and replay_body["payment_id"] == history["items"][0]["payment_id"] and
          sql("SELECT count(*) FROM v11_payments.events") == "1")
    _, settled = http("api", "/rpc/v11_balance", first_token)
    purchase_status, _ = http("api", "/purchases", first_token, {
        "purchase_date": "2025-01-01", "amount": 2, "paid_by": first, "entered_by": first
    })
    stale = {**request, "request_id": str(uuid.uuid4()), "expected_revision": settled["revision"], "cents": "100"}
    stale_status, stale_body = http("api", "/rpc/v11_write_payment", second_token, stale)
    check("real authenticated purchase write fences a previously issued payment quote",
          purchase_status == 201 and stale_status == 409 and stale_body["code"] == "PT409")
    purchase_read_status, purchase_rows = http("api", "/purchases", first_token)
    check("V2-only token cannot read a purchase visible to a V1 member",
          purchase_read_status == 200 and len(purchase_rows) == 1 and
          http("api", "/purchases", v2_token) == [200, []])
    check("V2-only token is denied on V1 settlement History and mutation RPCs",
          http("api", "/rpc/v11_payment_history", v2_token, {
              "date_start": None, "date_end": None, "snapshot_event": None,
              "before_event": None, "page_size": 100
          })[0] == 403 and http("api", "/rpc/v11_write_payment", v2_token, stale)[0] == 403)
    check("anonymous tokens cannot read application tables through REST", all(
        http("api", route)[0] in (401, 403) for route in (
            "/profiles", "/categories", "/purchases", "/v2_profiles", "/v2_groups", "/v2_group_members"
        )
    ))
    sql("UPDATE v11_payments.state SET writes_enabled = false, revision = revision + 1")
    _, paused = http("api", "/rpc/v11_balance", first_token)
    blocked_status, blocked_body = http("api", "/rpc/v11_write_payment", second_token, {
        **stale, "request_id": str(uuid.uuid4()), "expected_revision": paused["revision"]
    })
    edit_status, _ = http(
        "api", f"/purchases?id=eq.{purchase_rows[0]['id']}", first_token, {"amount": 4}, "PATCH"
    )
    new_status, updated = http("api", "/rpc/v11_balance", first_token)
    audit_status, audit = http("api", "/rpc/v11_payment_history", second_token, {
        "date_start": None, "date_end": None, "snapshot_event": None,
        "before_event": None, "page_size": 100
    })
    check("pause blocks a valid payment and keeps legacy purchase edits and audit available",
          not paused["enabled"] and blocked_status >= 400 and blocked_body["code"] == "55000" and
          edit_status == 204 and new_status == 200 and updated["balance"] == "200" and
          audit_status == 200 and audit["items"] == history["items"])
    invalid_split, split_error = http(
        "api", f"/purchases?id=eq.{purchase_rows[0]['id']}",
        first_token, {"split_percentage": 60}, "PATCH"
    )
    check("even a real authenticated admin cannot set an unequal split",
          invalid_split >= 400 and split_error["code"] == "23514")
    check("legacy authenticated insert cannot choose an unequal split",
          http("api", "/purchases", first_token, {
              "purchase_date": "2025-01-01", "amount": 2, "paid_by": first,
              "entered_by": first, "split_percentage": 25
          })[1]["code"] == "23514")
    resolver = "/rpc/v11_resolve_request"
    winner, peer, winner_request = (first_token, second_token, request) if results[0][0] == 200 else (
        second_token, first_token, competing
    )
    lookup = {"request_id": winner_request["request_id"], "fence": False}
    check("actor recovers the committed result through REST even while paused",
          http("api", resolver, winner, lookup) == [200, {
              "status": "committed", "payment_id": history["items"][0]["payment_id"], "action": "record"
          }])
    check("peer cannot discover another actor's request outcome",
          http("api", resolver, peer, lookup) == [200, {"status": "unresolved"}])
    check("anonymous and V2-only identities cannot resolve V1 requests",
          http("api", resolver, payload=lookup)[0] == 401 and
          http("api", resolver, v2_token, lookup)[0] == 403)
    fresh = {**lookup, "request_id": str(uuid.uuid4())}
    check("REST explicitly fences an uncommitted request while paused",
          http("api", resolver, winner, fresh) == [200, {"status": "unresolved"}] and
          http("api", resolver, winner, {**fresh, "fence": True}) == [200, {"status": "fenced"}])
    check("late REST submission of fenced request is rejected",
          http("api", "/rpc/v11_write_payment", winner,
               {**winner_request, "request_id": fresh["request_id"]})[0] == 410)
    check("direct request fence access is excluded from the REST schema",
          http("api", "/request_fences", winner, profile="v11_payments")[0] == 406)
    status, summary = http("api", "/rpc/v12_summary", first_token)
    check("V1.2 Summary returns the same balance and a tracked settlement",
          status == 200 and summary["balance"]["balance"] == updated["balance"]
          and summary["last_settled_at"] and summary["period_spending"]["total_cents"] == "400")
    check("V1.2 Summary access denies anonymous and V2-only callers",
          http("api", "/rpc/v12_summary")[0] == 401 and
          http("api", "/rpc/v12_summary", v2_token)[0] == 403)
    entry_args = {"purchase_ids": [purchase_rows[0]["id"]]}
    status, entries = http("api", "/rpc/v12_purchase_entry_times", first_token, entry_args)
    check("entry timestamp RPC follows legacy purchase RLS",
          status == 200 and len(entries) == 1 and entries[0]["entered_at"]
          and http("api", "/rpc/v12_purchase_entry_times", v2_token, entry_args) == [200, []])
    check("entry and settlement tracking remain outside REST schema exposure",
          http("api", "/v12_purchase_entries", first_token, profile="v11_payments")[0] == 406)
    if guarded:
        status, failure = http("api", "/purchases", first_token, {"amount": 999}, "PATCH")
        check("real PostgREST session rejects an unsafe update with upstream safeupdate",
              status >= 400 and failure["code"] == "21000" and
              "requires a WHERE clause" in failure["message"])
    print(f"{checks} GoTrue/PostgREST and ACL assertions passed")
finally:
    for name in reversed(compact.containers if compact else launched):
        run(docker + ["rm", "-fv", name])
    run(docker + ["network", "rm", network])
