"""Run payment checks against disposable PostgreSQL on a local Docker engine."""
import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import time
import uuid

root = Path(__file__).resolve().parents[1]
container = f"v11-payments-{uuid.uuid4().hex[:12]}"
first = "00000000-0000-0000-0000-000000000001"
second = "00000000-0000-0000-0000-000000000002"
v2_only = "00000000-0000-0000-0000-000000000003"
purchase = "10000000-0000-0000-0000-000000000001"
checks = 0


def run(command, source=None):
    return subprocess.run(command, input=source, capture_output=True, text=True,
                          check=True, timeout=90).stdout.strip()


endpoint = os.environ.get("DOCKER_HOST") or run([
    "docker", "context", "inspect", "--format", '{{(index .Endpoints "docker").Host}}'
])
if not endpoint.startswith("unix://"):
    raise SystemExit("A local Docker socket is required.")
docker = ["docker", "--host", endpoint]


def sql(statement):
    return run(docker + [
        "exec", "-i", container, "psql", "-XqAt", "-U", "postgres",
        "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose"
    ], statement)


def as_user(actor, query):
    return f"SET ROLE authenticated; SET request.jwt.claim.sub = '{actor}'; {query};"


def state(actor=first):
    return json.loads(sql(as_user(actor, "SELECT public.v11_balance()")))


def request(revision, payer, cents, action="record", payment=None, reason=None,
            request_id=None, version=None):
    value = lambda text: "NULL" if text is None else f"'{text}'"
    event = str(version) if version else "NULL"
    return ("SELECT public.v11_write_payment("
            f"'{request_id or uuid.uuid4()}', '{revision}', '{action}', {value(payment)},"
            f"'{payer}', {cents}, {value(reason)}, {event})")


def check(label, predicate):
    global checks
    if not predicate:
        raise AssertionError(label)
    checks += 1
    print(f"PASS {label}", flush=True)


def denied(label, statement, code):
    try:
        sql(statement)
    except subprocess.CalledProcessError as error:
        if f" {code}:" not in error.stderr:
            raise AssertionError(error.stderr) from error
        check(label, f" {code}:" in error.stderr)
    else:
        raise AssertionError(label)


def overlap(first_statement, check_while_locked):
    with concurrent.futures.ThreadPoolExecutor() as workers:
        writer = workers.submit(sql, first_statement)
        for _ in range(100):
            if sql("SELECT EXISTS (SELECT FROM pg_stat_activity WHERE wait_event = 'PgSleep')") == "t":
                break
            time.sleep(0.025)
        else:
            raise AssertionError("Writer failed to acquire lock")
        check_while_locked()
        writer.result()


def write(actor, payer, cents, **options):
    return json.loads(sql(as_user(actor, request(state(actor)["revision"], payer, cents, **options))))


try:
    run(docker + [
        "run", "-d", "--name", container, "--network", "none",
        "--tmpfs", "/var/lib/postgresql/data",
        "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "postgres:17-alpine",
        "postgres", "-c", "listen_addresses="
    ])
    for _ in range(100):
        try:
            run(docker + ["exec", container, "sh", "-ec",
                          'test "$(cat /proc/1/comm)" = postgres && pg_isready -q -U postgres'])
            break
        except subprocess.CalledProcessError:
            time.sleep(0.1)
    else:
        raise AssertionError("PostgreSQL startup timed out")

    sql((root / "tests/synthetic-baseline.sql").read_text())
    sql((root / "database/payments.sql").read_text())
    check("inactive migration preserves purchase and receipt reference",
          not state()["active"] and sql("SELECT receipt_path FROM public.purchases") == "synthetic/receipt.png")
    denied("inactive write", as_user(first, request(state()["revision"], second, 1)), "55000")
    denied("anon RPC", "SET ROLE anon; SELECT public.v11_balance();", "42501")
    denied("V2-only balance", as_user(v2_only, "SELECT public.v11_balance()"), "42501")
    denied("V2-only History", as_user(v2_only, "SELECT public.v11_payment_history(NULL,NULL,0)"), "42501")
    denied("V2-only mutation", as_user(v2_only, request(state()["revision"], second, 1)), "42501")
    denied("private table mutation", as_user(first, "DELETE FROM v11_payments.events"), "42501")
    denied("private activation", as_user(first, f"SELECT v11_payments.activate('{first}','{second}',0)"), "42501")

    sql(f"SELECT v11_payments.activate('{first}','{second}',1200)")
    check("opening snapshot avoids historical double counting", state()["balance"] == "1200")
    denied("overpayment", as_user(first, request(state()["revision"], second, 1201)), "22023")
    denied("wrong direction", as_user(first, request(state()["revision"], first, 1)), "22023")
    denied("fractional cents", as_user(first, request(state()["revision"], second, 1.5)), "22023")

    revision = state()["revision"]
    request_id = uuid.uuid4()
    partial = request(revision, second, 400, request_id=request_id)
    recorded = json.loads(sql(as_user(second, partial)))
    payment = recorded["payment_id"]
    check("partial payment", recorded["balance"] == "800")
    check("matching retry returns same payment",
          json.loads(sql(as_user(second, partial)))["payment_id"] == payment
          and sql("SELECT count(*) FROM v11_payments.events") == "1")
    denied("mismatched retry", as_user(second, request(revision, second, 401,
                                                     request_id=request_id)), "22023")

    current = state()["revision"]
    overlap("BEGIN;" + as_user(first, request(current, second, 800)) + "SELECT pg_sleep(2); COMMIT;",
            lambda: denied("concurrent competing payment rejected",
                           as_user(second, request(current, second, 800)), "40001"))
    check("full payment clears balance", state()["balance"] == "0")
    denied("zero balance rejects new payment", as_user(second, request(state()["revision"], second, 1)), "22023")

    current = state()["revision"]
    overlap("BEGIN;" + as_user(first, f"UPDATE public.purchases SET amount=100.01 WHERE id='{purchase}'")
            + "SELECT pg_sleep(2); COMMIT;",
            lambda: denied("concurrent legacy edit invalidates payment quote",
                           as_user(second, request(current, second, 1)), "40001"))
    check("positive half-cent rounds away from zero", state()["balance"] == "1")
    sql(as_user(first, f"UPDATE public.purchases SET amount=99.99 WHERE id='{purchase}'"))
    check("negative half-cent rounds away from zero", state()["balance"] == "-1")
    check("settlement in opposite direction", write(second, first, 1)["balance"] == "0")
    sql(as_user(first, f"UPDATE public.purchases SET purchase_date='2024-01-01' WHERE id='{purchase}'"))
    check("date-only edit leaves balance unchanged", state()["balance"] == "0")

    def event_version(target):
        return sql(f"SELECT max(sequence) FROM v11_payments.events WHERE payment_id='{target}'")

    original_version = event_version(payment)
    own = write(second, second, 300, action="replace", payment=payment,
                reason="Own correction", version=original_version)
    check("own correction appends replacement", own["balance"] == "100")
    other = sql("SELECT payment_id FROM v11_payments.events WHERE action='record' AND cents=800")
    denied("nonadmin cannot correct another creator's payment",
           as_user(second, request(state()["revision"], second, 799, action="replace",
                                   payment=other, reason="Denied")), "42501")
    denied("stale History cannot overwrite a correction",
           as_user(first, request(state()["revision"], second, 299, action="replace",
                                   payment=payment, reason="Stale", version=original_version)), "40001")
    reversed_payment = write(first, second, 0, action="reverse", payment=payment,
                             reason="Admin reversal", version=event_version(payment))
    check("admin reversal preserves original, correction and reversal",
          reversed_payment["balance"] == "400" and
          sql(f"SELECT string_agg(action, ',' ORDER BY sequence) FROM v11_payments.events WHERE payment_id='{payment}'")
          == "record,replace,reverse")

    history = json.loads(sql(as_user(second, "SELECT public.v11_payment_history(NULL,NULL,0)")))
    check("History preserves reversed payment details", any(
        item["payment_id"] == payment and item["action"] == "reverse" and item["original_cents"] == "400"
        for item in history))
    check("History date filtering", sql(as_user(first,
          "SELECT public.v11_payment_history('1900-01-01','1900-01-01',0)")) == "[]")
    sql("UPDATE v11_payments.state SET writes_enabled=false, revision=revision+1")
    denied("rollback pauses new writes", as_user(first, request(state()["revision"], second, 1)), "55000")
    check("rollback retains balance and History", state()["balance"] == "400" and
          json.loads(sql(as_user(second, "SELECT public.v11_payment_history(NULL,NULL,0)"))) == history)
    check("rollback preserves legacy purchase writes",
          sql(as_user(first, f"UPDATE public.purchases SET description='Synthetic edited' WHERE id='{purchase}' RETURNING id")) == purchase)

    sql(as_user(first, f"INSERT INTO public.purchases(purchase_date,amount,paid_by,entered_by) "
                       f"VALUES ('2024-01-01',0.02,'{first}','{first}')"))
    check("backdated purchase is counted after activation even during a payment pause",
          state()["balance"] == "402")
    check("rollback retains all append-only events",
          sql("SELECT count(*) FROM v11_payments.events") == "5")

    print(f"{checks} PostgreSQL assertions passed")
finally:
    run(docker + ["rm", "-f", "-v", container])
