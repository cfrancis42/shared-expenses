"""Exercise V1.1 writes with pg-safeupdate in a fresh local PostgreSQL cluster.

Run with a PG17-compatible safeupdate library, for example:
    python3 tests/safeupdate.py /absolute/path/to/safeupdate.so
"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
FIRST = "00000000-0000-0000-0000-000000000001"
SECOND = "00000000-0000-0000-0000-000000000002"
EXISTING = "10000000-0000-0000-0000-000000000001"
SALE = "10000000-0000-0000-0000-000000000002"
PAYMENT_REQUEST = "20000000-0000-0000-0000-000000000001"
FENCE = "20000000-0000-0000-0000-000000000002"
MIGRATION, = (ROOT / "supabase/migrations").glob("*_v11_scope_state_updates.sql")


def run(*args, source=None):
    result = subprocess.run(args, input=source, text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise RuntimeError(result.stderr.strip())
    return result.stdout.strip()


def check(socket, library):
    load = "LOAD '" + str(library).replace("'", "''") + "';\n"

    def sql(statement, *, guarded=True):
        return run("psql", "-XqAt", "-h", str(socket), "-p", "55447", "-U", "postgres",
                   "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose",
                   source=(load if guarded else "") + statement)

    def member(statement, actor=SECOND):
        return f"SET ROLE authenticated; SET request.jwt.claim.sub='{actor}'; {statement}"

    def rejects(statement, expected):
        try:
            sql(statement)
        except RuntimeError as error:
            assert expected in str(error), str(error)
        else:
            raise AssertionError(f"Expected SQL error {expected}")

    def snapshot():
        return json.loads(sql(member("SELECT public.v11_balance();")))

    sql((ROOT / "tests/synthetic-baseline.sql").read_text())
    sql((ROOT / "database/payments.sql").read_text())
    insert = (
        "INSERT INTO public.purchases(id,purchase_date,amount,paid_by,entered_by,receipt_path) "
        f"VALUES ('{SALE}','2026-12-11',10,'{FIRST}','{SECOND}','synthetic/new-receipt.png') RETURNING id;"
    )
    before = snapshot()
    rejects(member(insert), "21000: UPDATE requires a WHERE clause")
    assert sql(f"SELECT count(*) FROM public.purchases WHERE id='{SALE}'") == "0"
    assert snapshot() == before
    print("Reproduced the guarded purchase failure and verified transaction rollback.", flush=True)

    sql(f"SELECT v11_payments.activate('{FIRST}','{SECOND}',1200)")
    quote = snapshot()
    def record_payment(request_id, revision):
        return member(
            f"SELECT public.v11_write_payment('{request_id}',{revision},"
            f"'record',NULL,'{SECOND}',100,NULL,NULL)"
        )

    record = record_payment(PAYMENT_REQUEST, quote["revision"])
    fence = member(f"SELECT public.v11_resolve_request('{FENCE}',true)")
    rejects(record, "21000: UPDATE requires a WHERE clause")
    rejects(fence, "21000: UPDATE requires a WHERE clause")
    assert sql("SELECT (SELECT count(*) FROM v11_payments.events) + "
               "(SELECT count(*) FROM v11_payments.request_fences)") == "0"
    assert snapshot() == quote

    # Model a pre-existing settled payment, using a setup session without the API guard.
    existing_payment = record_payment("20000000-0000-0000-0000-000000000003", quote["revision"])
    sql(existing_payment, guarded=False)
    preserved_quote = snapshot()
    record = record_payment(PAYMENT_REQUEST, preserved_quote["revision"])
    event_json = "SELECT jsonb_agg(to_jsonb(e) ORDER BY e.sequence) FROM v11_payments.events e"
    state_json = "SELECT to_jsonb(s) FROM v11_payments.state s"
    purchase_json = f"SELECT to_jsonb(p) FROM public.purchases p WHERE id='{EXISTING}'"
    access = (
        "SELECT jsonb_agg(jsonb_build_array(p.oid, p.proowner, p.proacl, p.proconfig, p.prosecdef)"
        " ORDER BY p.oid) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
        "WHERE n.nspname='v11_payments'"
    )
    trigger = "SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE tgname='v11_purchase_write'"
    protected_reads = (state_json, purchase_json, access, trigger, event_json)
    protected_before = [sql(query) for query in protected_reads]
    sql(MIGRATION.read_text())
    assert [sql(query) for query in protected_reads] == protected_before
    assert snapshot() == preserved_quote

    payment = json.loads(sql(record))
    assert payment["balance"] == "1000"
    assert int(payment["revision"]) == int(preserved_quote["revision"]) + 1
    assert sql(member(insert)) == SALE
    assert sql(f"SELECT receipt_path FROM public.purchases WHERE id='{SALE}'") == "synthetic/new-receipt.png"
    assert snapshot()["balance"] == "1500"
    assert int(snapshot()["revision"]) == int(payment["revision"]) + 1
    assert sql(member(f"UPDATE public.purchases SET amount=12 WHERE id='{SALE}' RETURNING id")) == SALE
    assert snapshot()["balance"] == "1600"
    assert sql(member(f"DELETE FROM public.purchases WHERE id='{SALE}' RETURNING id", FIRST)) == SALE
    assert snapshot()["balance"] == "1000"
    assert sql(purchase_json) == protected_before[1]
    assert json.loads(sql(fence)) == {"status": "fenced"}
    rejects(record_payment(FENCE, snapshot()["revision"]), "PT410:")
    assert json.loads(sql(record))["payment_id"] == payment["payment_id"]
    assert sql("SELECT count(*) FROM v11_payments.events") == "2"
    assert snapshot()["balance"] == "1000"
    rejects(member("UPDATE public.purchases SET amount=999"), "21000: UPDATE requires a WHERE clause")
    rejects(member("SELECT * FROM v11_payments.events"), "42501:")
    rejects("SET ROLE anon; SELECT public.v11_balance()", "42501:")
    print("Guarded purchase CRUD, receipt references, payment recording/retry, fencing, balances and access checks passed.")


if __name__ == "__main__":
    library = Path(sys.argv[1]).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="sbc047-") as directory:
        temp = Path(directory)
        data = temp / "pg"
        run("initdb", "-D", str(data), "-U", "postgres", "-A", "trust", "--no-locale")
        run("pg_ctl", "-D", str(data), "-l", str(temp / "postgres.log"),
            "-o", f"-c listen_addresses='' -k '{temp}' -p 55447", "-w", "start")
        try:
            check(temp, library)
        finally:
            run("pg_ctl", "-D", str(data), "-m", "fast", "-w", "stop")
