"""Run payment checks against disposable PostgreSQL on a local Docker engine."""
import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import time
import uuid

from combined_support import CONTAINER_LIBRARY, SCOPE_MIGRATION, enable_container_safeupdate

root = Path(__file__).resolve().parents[1]
container = f"v11-payments-{uuid.uuid4().hex[:12]}"
first = "00000000-0000-0000-0000-000000000001"
second = "00000000-0000-0000-0000-000000000002"
v2_only = "00000000-0000-0000-0000-000000000003"
purchase = "10000000-0000-0000-0000-000000000001"
checks = 0
POSTGRES_IMAGE = (
    "postgres:17-alpine@sha256:f9cf3e1f0066f0eb0c48707d864f0ac5941e9ff454a072077d97a4d278d07d73"
)


def run(command, source=None):
    return subprocess.run(command, input=source, capture_output=True, text=True,
                          check=True, timeout=90).stdout.strip()


endpoint = os.environ.get("DOCKER_HOST") or run([
    "docker", "context", "inspect", "--format", '{{(index .Endpoints "docker").Host}}'
])
if not endpoint.startswith("unix://"):
    raise SystemExit("A local Docker socket is required.")
docker = ["docker", "--host", endpoint]


def psql_command():
    return docker + [
        "exec", "-i", container, "psql", "-XqAt", "-U", "postgres",
        "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose"
    ]


def sql(statement):
    return run(psql_command(), statement)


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


def barrier(held, waiting, release="COMMIT;"):
    """Release the first transaction only after observing the second wait."""
    with subprocess.Popen(psql_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as session:
        try:
            session.stdin.write(held + "\nSELECT 'ready';\n")
            session.stdin.flush()
            for line in session.stdout:
                if line.strip() == "ready":
                    break
            else:
                raise AssertionError(session.stderr.read())

            with concurrent.futures.ThreadPoolExecutor() as workers:
                result = workers.submit(sql, "SET application_name='v11_barrier'; " + waiting)
                try:
                    for _ in range(100):
                        if sql("SELECT EXISTS (SELECT FROM pg_stat_activity "
                               "WHERE application_name='v11_barrier' AND wait_event_type='Lock')") == "t":
                            break
                        if result.done():
                            raise AssertionError("Expected the second session to wait for the lock")
                        time.sleep(0.025)
                    else:
                        raise AssertionError("Second session did not reach the lock")
                    session.stdin.write(release + "\n")
                    session.stdin.flush()
                    session.stdin.close()
                    if session.wait(timeout=15):
                        raise AssertionError(session.stderr.read())
                finally:
                    if session.poll() is None:
                        session.kill()
                        session.wait(timeout=15)
                return result.result()
        finally:
            if session.poll() is None:
                session.kill()


def history_page(snapshot=None, cursor=None, size=100, actor=second, date="NULL"):
    return json.loads(sql(as_user(actor, f"SELECT public.v11_payment_history("
                                          f"{date},{date},{snapshot or 'NULL'},{cursor or 'NULL'},{size})")))


def write(actor, payer, cents, **options):
    return json.loads(sql(as_user(actor, request(state(actor)["revision"], payer, cents, **options))))


try:
    run(docker + [
        "run", "-d", "--name", container, "--network", "none",
        "--tmpfs", "/var/lib/postgresql/data",
        "-e", "POSTGRES_HOST_AUTH_METHOD=trust", POSTGRES_IMAGE,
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

    def write_library(data):
        subprocess.run(docker + ["exec", "-i", container, "sh", "-ec",
                       f"cat > {CONTAINER_LIBRARY}; chmod 755 {CONTAINER_LIBRARY}"],
                       input=data, check=True, capture_output=True, timeout=30)

    guarded = enable_container_safeupdate(write_library, sql, "postgres")
    sql((root / "tests/synthetic-baseline.sql").read_text())
    migration = (root / "database/payments.sql").read_text()
    sql("UPDATE public.purchases SET split_percentage=60 WHERE split_percentage=50")
    denied("migration aborts on an unexpected historical split", migration, "23514")
    check("migration failure leaves purchase data and migration state untouched",
          sql("SELECT split_percentage::text FROM public.purchases") == "60" and
          sql("SELECT to_regnamespace('v11_payments') IS NULL") == "t")
    sql("UPDATE public.purchases SET split_percentage=50 WHERE split_percentage=60")
    sql(migration)
    sql(SCOPE_MIGRATION.read_text())
    if guarded:
        denied("upstream safeupdate is active for the PostgreSQL payment regression",
               as_user(first, "UPDATE public.purchases SET amount=1"), "21000")
    denied("admin cannot update a purchase to an unequal split", as_user(first,
           f"UPDATE public.purchases SET split_percentage=75 WHERE id='{purchase}'"), "23514")
    denied("authenticated legacy insert cannot specify an unequal split", as_user(second,
           f"INSERT INTO public.purchases(purchase_date,amount,paid_by,entered_by,split_percentage) "
           f"VALUES ('2025-01-01',1,'{second}','{second}',40)"), "23514")
    check("legacy edit retaining a 50/50 split remains writable", sql(as_user(first,
          f"UPDATE public.purchases SET split_percentage=50 WHERE id='{purchase}' RETURNING split_percentage")) == "50")
    check("inactive migration preserves purchase and receipt reference",
          not state()["active"] and sql("SELECT receipt_path FROM public.purchases") == "synthetic/receipt.png")
    denied("inactive write", as_user(first, request(state()["revision"], second, 1)), "55000")
    denied("anon RPC", "SET ROLE anon; SELECT public.v11_balance();", "42501")
    denied("V2-only balance", as_user(v2_only, "SELECT public.v11_balance()"), "42501")
    denied("V2-only History", as_user(v2_only, "SELECT public.v11_payment_history(NULL,NULL,NULL,NULL,100)"), "42501")
    denied("V2-only mutation", as_user(v2_only, request(state()["revision"], second, 1)), "42501")
    denied("private table mutation", as_user(first, "DELETE FROM v11_payments.events WHERE sequence > 0"), "42501")
    denied("private activation", as_user(first, f"SELECT v11_payments.activate('{first}','{second}',0)"), "42501")

    activate = f"SELECT v11_payments.activate('{first}','{second}',1200);"
    edit_purchase = lambda amount: f"UPDATE public.purchases SET amount={amount} WHERE id='{purchase}';"
    sql(edit_purchase("99.00"))
    staged_activation = ("BEGIN;" + activate + "UPDATE v11_payments.state "
                         "SET writes_enabled=false,revision=revision+1 WHERE singleton; COMMIT;")
    barrier("BEGIN;" + as_user(first, edit_purchase("100.00")), staged_activation)
    check("staged activation publishes a reconciled balance while recording stays paused",
          state()["active"] and not state()["enabled"] and state()["balance"] == "1200")
    check("activation drains earlier purchase DML and captures its committed amount",
          sql("SELECT purchase_baseline FROM v11_payments.state") == "10000.00")
    # Fresh fixture state is restored solely to exercise the opposite cutover order.
    sql("UPDATE v11_payments.state SET activated_at=NULL,writes_enabled=false WHERE singleton")
    sql("""
        CREATE FUNCTION public.synthetic_snapshot_pair() RETURNS jsonb
        LANGUAGE plpgsql STABLE AS $$
        DECLARE before jsonb := public.v11_balance();
        BEGIN
            PERFORM pg_advisory_xact_lock(72349);
            RETURN jsonb_build_array(before, public.v11_balance());
        END
        $$;
    """)
    inactive_pair = json.loads(barrier("BEGIN; SELECT pg_advisory_xact_lock(72349);",
        as_user(first, "SELECT public.synthetic_snapshot_pair()"), activate + "COMMIT;"))
    check("one READ COMMITTED statement sees inactive state on both sides of activation",
          inactive_pair[0] == inactive_pair[1] and not inactive_pair[0]["active"])
    sql("UPDATE v11_payments.state SET activated_at=NULL,writes_enabled=false WHERE singleton")
    balance_after_wait = barrier("BEGIN;" + activate, as_user(first,
        edit_purchase("100.02") + "SELECT public.v11_balance()->>'balance'"))
    check("purchase DML waiting on activation contributes exactly once after cutover",
          balance_after_wait == "1201")
    active_pair = json.loads(barrier("BEGIN; SELECT pg_advisory_xact_lock(72349);",
        as_user(first, "SELECT public.synthetic_snapshot_pair()"), edit_purchase("100.00") + "COMMIT;"))
    check("one READ COMMITTED statement keeps its balance and revision through a concurrent edit",
          active_pair[0] == active_pair[1] and active_pair[0]["balance"] == "1201"
          and state()["revision"] != active_pair[1]["revision"])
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
                           as_user(second, request(current, second, 800)), "PT409"))
    check("full payment clears balance", state()["balance"] == "0")
    denied("zero balance rejects new payment", as_user(second, request(state()["revision"], second, 1)), "22023")

    current = state()["revision"]
    overlap("BEGIN;" + as_user(first, f"UPDATE public.purchases SET amount=100.01 WHERE id='{purchase}'")
            + "SELECT pg_sleep(2); COMMIT;",
            lambda: denied("concurrent legacy edit invalidates payment quote",
                           as_user(second, request(current, second, 1)), "PT409"))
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
                                   payment=payment, reason="Stale", version=original_version)), "PT409")
    reversed_payment = write(first, second, 0, action="reverse", payment=payment,
                             reason="Admin reversal", version=event_version(payment))
    check("admin reversal preserves original, correction and reversal",
          reversed_payment["balance"] == "400" and
          sql(f"SELECT string_agg(action, ',' ORDER BY sequence) FROM v11_payments.events WHERE payment_id='{payment}'")
          == "record,replace,reverse")

    history = history_page()["items"]
    check("History preserves reversed payment details", any(
        item["payment_id"] == payment and item["action"] == "reverse" and item["original_cents"] == "400"
        and [event["action"] for event in item["events"]] == ["record", "replace", "reverse"]
        and item["events"][1]["reason"] == "Own correction"
        for item in history))
    check("History date filtering", history_page(date="'1900-01-01'")["items"] == [])
    sql("UPDATE v11_payments.state SET writes_enabled=false, revision=revision+1 WHERE singleton")
    denied("rollback pauses new writes", as_user(first, request(state()["revision"], second, 1)), "55000")
    check("rollback retains balance and History", state()["balance"] == "400" and
          history_page()["items"] == history)
    check("rollback preserves legacy purchase writes",
          sql(as_user(first, f"UPDATE public.purchases SET description='Synthetic edited' WHERE id='{purchase}' RETURNING id")) == purchase)

    sql(as_user(first, f"INSERT INTO public.purchases(purchase_date,amount,paid_by,entered_by) "
                       f"VALUES ('2024-01-01',0.02,'{first}','{first}')"))
    check("backdated purchase is counted after activation even during a payment pause",
          state()["balance"] == "402")
    check("rollback retains all append-only events",
          sql("SELECT count(*) FROM v11_payments.events") == "5")

    sql("UPDATE v11_payments.state SET writes_enabled=true, revision=revision+1 WHERE singleton")
    sql(as_user(second, f"INSERT INTO public.purchases(purchase_date,amount,paid_by,entered_by) "
                        f"VALUES ('2024-01-02',10.02,'{second}','{second}')"))
    check("later purchase changes the debt direction", state()["balance"] == "-100")
    page = history_page(size=1)
    newest = write(second, first, 1)["payment_id"]
    flipped = write(first, second, 0, action="reverse", payment=other,
                    reason="Reverse historical payment", version=event_version(other))
    check("reversal can legitimately reverse the direction of debt", flipped["balance"] == "701")
    pinned = page["items"]
    while page["next_event"]:
        page = history_page(page["snapshot_event"], page["next_event"], size=1)
        pinned += page["items"]
    fresh = history_page()["items"]
    check("History pages hold membership, audit versions and order during inserts and corrections",
          pinned == history and fresh[0]["payment_id"] == newest
          and any(item["payment_id"] == other and item["action"] == "reverse" for item in fresh))

    sql(f"""INSERT INTO v11_payments.events
            (payment_id, actor, request_id, action, payer, cents, request, recorded_at)
            SELECT gen_random_uuid(), '{first}', gen_random_uuid(), 'record', '{second}', 1,
                   '[]', '2026-01-01 00:00:00+00'
            FROM generate_series(1, 1000)""")
    started = time.monotonic()
    page = history_page()
    ids = []
    while True:
        ids.extend(item["payment_id"] for item in page["items"])
        if not page["next_event"]:
            break
        page = history_page(page["snapshot_event"], page["next_event"])
    check("1,000 timestamp-tied fixtures paginate without gaps or repeats",
          len(ids) == len(set(ids)) == 1004)
    print(f"History benchmark: {len(ids)} payments in {time.monotonic() - started:.2f}s via local psql")

    def resolution_sql(code, fence=False):
        return f"SELECT public.v11_resolve_request('{code}',{str(fence).lower()})"

    def resolve(actor, code, fence=False):
        return json.loads(sql(as_user(actor, resolution_sql(code, fence))))

    unknown = uuid.uuid4()
    denied("anonymous recovery lookup denied", "SET ROLE anon;" + resolution_sql(unknown), "42501")
    denied("V2-only recovery fencing denied", as_user(v2_only, resolution_sql(unknown, True)), "42501")
    denied("private fence table cannot be queried directly",
           as_user(first, "SELECT * FROM v11_payments.request_fences"), "42501")
    check("absent lookup remains unresolved and does not reserve the request",
          resolve(first, unknown) == {"status": "unresolved"})
    waiting_request = as_user(first, request(state()["revision"], first, 2, request_id=unknown))
    original_balance = state()["balance"]
    try:
        barrier("BEGIN;" + as_user(first, resolution_sql(unknown, True)), waiting_request)
    except subprocess.CalledProcessError as error:
        check("concurrent fence wins against delayed write", " PT410:" in error.stderr)
    else:
        raise AssertionError("Fenced request committed")
    check("fence is durable, idempotent and has no payment effect", state()["balance"] == original_balance
          and resolve(first, unknown) == resolve(first, unknown, True) == {"status": "fenced"})

    committed = uuid.uuid4()
    pending = as_user(first, request(state()["revision"], first, 2, request_id=committed))
    response = json.loads(barrier("BEGIN;" + pending, as_user(first, resolution_sql(committed, True))))
    check("write wins before concurrent fence and retains its original outcome",
          response["status"] == "committed" and response["action"] == "record"
          and resolve(first, committed) == response)
    check("another member cannot recover or stop the original actor's request",
          resolve(second, committed) == {"status": "unresolved"}
          and resolve(second, committed, True) == {"status": "fenced"}
          and resolve(first, committed) == response)

    target = response["payment_id"]
    correction = uuid.uuid4()
    write(first, first, 1, action="replace", payment=target,
          reason="Synthetic corrected recovery", version=event_version(target), request_id=correction)
    reversal = uuid.uuid4()
    write(first, first, 0, action="reverse", payment=target,
          reason="Synthetic reversed recovery", version=event_version(target), request_id=reversal)
    check("recovery identifies original correction and reversal independently",
          resolve(first, correction) == {"status": "committed", "payment_id": target, "action": "replace"}
          and resolve(first, reversal) == {"status": "committed", "payment_id": target, "action": "reverse"})
    sql("UPDATE v11_payments.state SET writes_enabled=false, revision=revision+1 WHERE singleton")
    check("paused matching replay and lookup preserve outcome without changing ledger",
          json.loads(sql(pending))["payment_id"] == target and resolve(first, committed) == response
          and state()["balance"] == original_balance)
    check("explicit recovery fence still works when writes are paused",
          resolve(first, uuid.uuid4(), True) == {"status": "fenced"})
    denied("fenced request stays rejected while paused", waiting_request, "PT410")

    # Reset only disposable fixtures to rehearse installing V1.2 over an
    # active V1.1 with an existing full payment and mutable purchases.
    sql(f"""
        TRUNCATE public.purchases;
        TRUNCATE v11_payments.events, v11_payments.request_fences RESTART IDENTITY;
        UPDATE v11_payments.state SET activated_at=NULL,writes_enabled=false WHERE singleton;
        INSERT INTO public.purchases(id,purchase_date,amount,paid_by,entered_by)
            VALUES ('{purchase}','2026-01-08',10,'{first}','{first}');
        SELECT v11_payments.activate('{first}','{second}',300);
    """)
    legacy = write(first, second, 300)["payment_id"]
    legacy_sequence = event_version(legacy)
    before_migration = state()
    sql((root / "database/v12_settlements.sql").read_text())

    def summary():
        return json.loads(sql(as_user(first, "SELECT public.v12_summary()")))

    def insert_entry(key, amount, payer=first, date="2026-01-08"):
        return (f"INSERT INTO public.purchases(id,purchase_date,amount,paid_by,entered_by) "
                f"VALUES ('{key}','{date}',{amount},'{payer}','{payer}')")

    def stamped_rows():
        return sql("SELECT count(*) FROM v11_payments.v12_settlements")

    ids = [str(uuid.uuid4()) for _ in range(8)]
    check("V1.2 migration preserves V1.1 RPC and leaves unverified history unknown",
          summary() == {"balance": before_migration, "last_settled_at": None, "period_spending": None}
          and state() == before_migration)
    denied("anonymous cannot read V1.2 Summary", "SET ROLE anon; SELECT public.v12_summary()", "42501")
    denied("V2-only account cannot read V1.2 Summary", as_user(v2_only, "SELECT public.v12_summary()"), "42501")
    denied("client cannot write purchase entry metadata", as_user(first,
           "DELETE FROM v11_payments.v12_purchase_entries WHERE purchase_id IS NOT NULL"), "42501")
    denied("bootstrap is operator-only", as_user(first,
           f"SELECT v11_payments.v12_confirm_historical_settlement({legacy_sequence},true)"), "42501")

    opposite = [(ids[0], first), (ids[1], second)]
    for key, payer in opposite:
        sql(as_user(payer, insert_entry(key, "2.00", payer)))
    check("a zero caused by purchases leaves settlement and spending unknown",
          state()["balance"] == "0" and stamped_rows() == "0")
    for key, _ in opposite:
        sql(as_user(first, f"DELETE FROM public.purchases WHERE id='{key}'"))

    boot = "SELECT v11_payments.v12_confirm_historical_settlement"
    unknown = json.loads(sql(f"BEGIN; {boot}({legacy_sequence},false);" +
                  as_user(first, "SELECT public.v12_summary()") + "ROLLBACK;"))
    check("a verified legacy settlement can show a date without spending coverage",
          unknown["last_settled_at"] is not None and unknown["period_spending"] is None)
    sql(f"{boot}({legacy_sequence},true)")
    check("certified legacy bootstrap spans tracked entries with no opening-balance rewrite",
          summary()["period_spending"]["total_cents"] == "0" and state()["balance"] == "0")

    sql(as_user(first, insert_entry(ids[2], "3.01")))
    partial = write(second, second, 50)
    check("odd-cent partial payment does not reset the active period",
          partial["balance"] == "101" and stamped_rows() == "1"
          and summary()["period_spending"]["total_cents"] == "301")

    stale_full = as_user(second, request(state()["revision"], second, 101))
    try:
        barrier("BEGIN;" + as_user(first, insert_entry(ids[3], "2.00")), stale_full)
    except subprocess.CalledProcessError as error:
        check("purchase first invalidates a concurrent settlement quote",
              " PT409:" in error.stderr and stamped_rows() == "1")
    else:
        raise AssertionError("Stale quote unexpectedly committed")

    # Refuse the marker to prove payment and tracking commit atomically.
    sql("ALTER TABLE v11_payments.v12_settlements ADD CHECK (event_sequence < 0) NOT VALID")
    denied("marker failure aborts the full payment",
           as_user(second, request(state()["revision"], second, 201)), "23514")
    check("failed marker leaves debt and marker count intact",
          state()["balance"] == "201" and stamped_rows() == "1")
    constraint = sql("SELECT conname FROM pg_constraint "
                     "WHERE conrelid='v11_payments.v12_settlements'::regclass AND NOT convalidated")
    sql(f"ALTER TABLE v11_payments.v12_settlements DROP CONSTRAINT {constraint}")

    full_request = request(state()["revision"], second, 201)
    barrier("BEGIN;" + as_user(second, full_request),
            as_user(first, insert_entry(ids[4], "5.00", date="2025-01-01")))
    current = summary()
    check("payment first captures zero atomically then includes a backdated purchase entered later",
          current["balance"]["balance"] == "250" and stamped_rows() == "2"
          and current["period_spending"] == {"total_cents": "500", "first_cents": "500", "second_cents": "0"})
    committed = json.loads(sql(as_user(second, full_request)))["payment_id"]
    check("full settlement retry does not create a marker or move the boundary", summary() == current)

    sql(f"""UPDATE v11_payments.v12_purchase_entries SET entered_at='{current["last_settled_at"]}'
          WHERE purchase_id IN ('{ids[2]}','{ids[4]}')""")
    check("equal wall-clock timestamps on either side do not change period membership",
          summary()["period_spending"]["total_cents"] == "500")
    sql(as_user(first, f"UPDATE public.purchases SET amount=5.01 WHERE id='{ids[2]}'"))
    check("an older edit changes debt but not current spending",
          state()["balance"] == "350" and summary()["period_spending"]["total_cents"] == "500")
    sql(as_user(first, f"UPDATE public.purchases SET id='{ids[5]}',amount=7.00,paid_by='{second}' WHERE id='{ids[4]}'"))
    result = json.loads(sql(as_user(first,
        f"SELECT jsonb_agg(t) FROM public.v12_purchase_entry_times(ARRAY['{purchase}','{ids[5]}']::uuid[]) t")))
    check("payer edit and UUID change preserve entry and correct current spending",
          len(result) == 1 and result[0]["purchase_id"] == ids[5]
          and result[0]["entered_at"] == current["last_settled_at"]
          and summary()["period_spending"]["second_cents"] == "700")
    check("the entry RPC respects purchase visibility",
          sql(as_user(v2_only, f"SELECT count(*) FROM public.v12_purchase_entry_times(ARRAY['{ids[5]}']::uuid[])")) == "0")
    sql(as_user(first, f"DELETE FROM public.purchases WHERE id='{ids[5]}'"))
    check("legacy delete removes the current-period entry", summary()["period_spending"]["total_cents"] == "0")
    sql(as_user(first, f"INSERT INTO public.purchases(id,purchase_date,amount,paid_by,entered_by) VALUES "
              f"('{ids[5]}','2026-01-08',1,'{first}','{first}'),"
              f"('{ids[6]}','2026-01-08',2,'{first}','{first}')"))
    check("reinsert and multi-row inserts receive ordered entry metadata",
          summary()["period_spending"]["total_cents"] == "300" and
          sql(f"SELECT count(DISTINCT entry_revision) FROM v11_payments.v12_purchase_entries "
              f"WHERE purchase_id IN ('{ids[5]}','{ids[6]}')") == "1")

    write(first, second, 200, action="replace", payment=committed,
          reason="Synthetic correction", version=event_version(committed))
    check("correction invalidates the newer settlement with fallback to the certified marker",
          summary()["period_spending"]["total_cents"] == "1001"
          and summary()["last_settled_at"] != current["last_settled_at"])
    successor = write(first, second, abs(int(state()["balance"])))["payment_id"]
    successor_time = summary()["last_settled_at"]
    write(first, second, 0, action="reverse", payment=committed,
          reason="Synthetic old reversal", version=event_version(committed))
    check("reversing an older invalidated settlement does not replace a valid newer marker",
          summary()["last_settled_at"] == successor_time)
    write(first, second, 0, action="reverse", payment=successor,
          reason="Synthetic latest reversal", version=event_version(successor))
    check("reversing the latest marker falls back and preserves all recorded marker evidence",
          summary()["period_spending"]["total_cents"] == "1001" and stamped_rows() == "3")

    print(f"{checks} PostgreSQL assertions passed")
finally:
    run(docker + ["rm", "-f", "-v", container])
