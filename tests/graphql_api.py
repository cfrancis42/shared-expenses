"""Run actual pg_graphql against synthetic V1 and V2 roles in offline PostgreSQL."""

from argparse import ArgumentParser
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
from tempfile import TemporaryDirectory
from urllib.request import urlopen

from combined_support import SCOPE_MIGRATION, safeupdate_library

ROOT = Path(__file__).resolve().parents[1]
DEBIAN_POOL = "https://deb.debian.org/debian/pool/main/p/postgresql-17/"
PACKAGES = {
    "postgresql-17_17.12-0+deb13u1_amd64.deb": (
        DEBIAN_POOL, "72443dcedfa0bdfa79dafdf414c18498b89929eeee1555e987c87154f3082fea"
    ),
    "postgresql-client-17_17.12-0+deb13u1_amd64.deb": (
        DEBIAN_POOL, "53466b127f3f6e95c7a30352db7fcdd7b83d2143a03efbdcd005032b5047aa83"
    ),
    "pg_graphql-v1.6.3-pg17-amd64-linux-gnu.deb": (
        "https://github.com/supabase/pg_graphql/releases/download/v1.6.3/",
        "e827939c60bd1e0b861bf30206d04a274e354b1f8942d36fe4b7cd8889f4dc84",
    ),
}
V1_FIRST = "00000000-0000-0000-0000-000000000001"
V1_SECOND = "00000000-0000-0000-0000-000000000002"
V2_ONLY = "00000000-0000-0000-0000-000000000003"
V2_GROUP = "10000000-0000-0000-0000-000000000002"


def run(argv, data=None):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    result = subprocess.run(argv, input=data, env=environment, capture_output=True,
                            check=False, timeout=90)
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace").strip())
    return result.stdout


def extract_packages(directory, package_dir):
    for name, (base, expected) in PACKAGES.items():
        if package_dir:
            content = (package_dir / name).read_bytes()
        else:
            with urlopen(base + name, timeout=30) as response:
                content = response.read(30_000_000)
        if hashlib.sha256(content).hexdigest() != expected:
            raise RuntimeError(f"Checksum mismatch for {name}")
        # No package manager or maintainer scripts run against the host.
        run(["dpkg-deb", "-x", "-", directory], content)

    lib = directory / "usr/lib/postgresql/17/lib/pg_graphql.so"
    share = directory / "usr/share/postgresql/17/extension"
    unpacked = directory / "var/lib/postgresql/extension"
    # The release uses package-install symlinks that point outside an extracted
    # runtime. Replace them only within this test directory.
    lib.unlink()
    lib.write_bytes((directory / "usr/lib/postgresql/lib/pg_graphql.so").read_bytes())
    for name in ("pg_graphql.control", "pg_graphql--1.6.3.sql"):
        destination = share / name
        destination.unlink()
        destination.write_bytes((unpacked / name).read_bytes())


def verify(directory, packages):
    runtime = directory / "runtime"
    runtime.mkdir()
    extract_packages(runtime, packages)
    bin_dir = runtime / "usr/lib/postgresql/17/bin"
    share_dir = runtime / "usr/share/postgresql/17"
    data_dir = directory / "cluster"
    socket_dir = directory / "socket"
    socket_dir.mkdir(mode=0o700)
    run([bin_dir / "initdb", "-U", "postgres", "-A", "trust", "--no-sync",
         "--locale=C.UTF-8", "-D", data_dir, "-L", share_dir])
    ctl = [bin_dir / "pg_ctl", "-D", data_dir]
    server_options = ["-c", "listen_addresses=", "-c", f"unix_socket_directories={socket_dir}",
                          "-c", "unix_socket_permissions=0700"]
    guard = safeupdate_library()
    if guard is not None:
        server_options += ["-c", f"session_preload_libraries={guard}"]
    options = shlex.join(server_options)
    checks = 0

    def sql(statement):
        return run([bin_dir / "psql", "-XqAt", "-h", socket_dir, "-d", "postgres",
                    "-U", "postgres", "-v", "ON_ERROR_STOP=1"],
                   statement.encode()).decode().strip()

    def check(label, predicate):
        nonlocal checks
        if not predicate:
            raise AssertionError(label)
        checks += 1
        print(f"PASS {label}", flush=True)

    def as_actor(statement, actor=None, path="public"):
        role = "authenticated" if actor else "anon"
        claims = json.dumps({"sub": actor, "role": role})
        return sql(f"""SET ROLE {role}; SET search_path TO {path};
                       SET request.jwt.claims = '{claims}';
                       {statement};""")

    def graphql(query, actor=None, path="public"):
        return json.loads(as_actor(f"SELECT graphql.resolve($query${query}$query$)", actor, path))

    def queried_rows(result, collection):
        if result.get("errors"):
            raise AssertionError(f"Unexpected GraphQL query errors: {result['errors']}")
        return [edge["node"] for edge in result["data"][collection]["edges"]]

    try:
        run(ctl + ["-w", "-t", "15", "-l", directory / "postgres.log", "-o", options, "start"])
        sql((ROOT / "tests/synthetic-baseline.sql").read_text())
        sql((ROOT / "tests/acl_fixture.sql").read_text())
        sql(f"""CREATE TABLE auth.users (id uuid PRIMARY KEY);
                INSERT INTO auth.users VALUES ('{V1_FIRST}'), ('{V1_SECOND}'), ('{V2_ONLY}');""")
        sql((ROOT / "tests/v2_boundary_fixture.sql").read_text())
        sql((ROOT / "database/payments.sql").read_text())
        sql(SCOPE_MIGRATION.read_text())
        sql((ROOT / "database/v12_settlements.sql").read_text())
        sql(f"""CREATE SCHEMA graphql;
                CREATE EXTENSION pg_graphql WITH SCHEMA graphql;
                COMMENT ON SCHEMA public IS '@graphql({{"introspection": true}})';
                GRANT USAGE ON SCHEMA graphql TO anon, authenticated;
                GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA graphql TO anon, authenticated;
                INSERT INTO public.v2_profiles(id,display_name) VALUES ('{V2_ONLY}','Synthetic V2');
                INSERT INTO public.v2_groups(id,name,created_by)
                    VALUES ('{V2_GROUP}','Synthetic V2 Group','{V2_ONLY}');
                INSERT INTO public.v2_group_members(group_id,user_id,role)
                    VALUES ('{V2_GROUP}','{V2_ONLY}','admin');
                SELECT v11_payments.activate('{V1_FIRST}','{V1_SECOND}',1200);""")
        recorded = json.loads(as_actor(f"""
            SELECT public.v11_write_payment(gen_random_uuid(),
                (public.v11_balance()->>'revision')::bigint,
                'record', NULL, '{V1_SECOND}', 100, NULL, NULL)
        """, V1_FIRST))
        check("pg_graphql 1.6.3 loaded with both V1 purchase and private payment fixtures",
              sql("SELECT extversion FROM pg_extension WHERE extname='pg_graphql'") == "1.6.3"
              and recorded["balance"] == "1100"
              and sql("SELECT count(*) FROM v11_payments.events") == "1")

        purchases = "{ purchasesCollection { edges { node { id receipt_path } } } }"
        groups = "{ v2_groupsCollection { edges { node { id name } } } }"
        profiles = "{ v2_profilesCollection { edges { node { id } } } }"
        memberships = "{ v2_group_membersCollection { edges { node { group_id user_id } } } }"
        v1_rows = queried_rows(graphql(purchases, V1_FIRST), "purchasesCollection")
        check("V1 actor can read its synthetic legacy purchase and receipt reference",
              len(v1_rows) == 1 and v1_rows[0]["receipt_path"] == "synthetic/receipt.png")
        check("V2-only actor has no V1 purchase rows through GraphQL",
              queried_rows(graphql(purchases, V2_ONLY), "purchasesCollection") == [])
        check("V2-only actor can read its V2 group and V1 actor has no V2 group rows",
              queried_rows(graphql(groups, V2_ONLY), "v2_groupsCollection") ==
              [{"id": V2_GROUP, "name": "Synthetic V2 Group"}] and
              queried_rows(graphql(groups, V1_FIRST), "v2_groupsCollection") == [])
        check("V1 actor cannot see V2 profile or membership rows visible to V2-only actor",
              all(queried_rows(graphql(query, V2_ONLY), collection) and
                  queried_rows(graphql(query, V1_FIRST), collection) == []
                  for query, collection in ((profiles, "v2_profilesCollection"),
                                            (memberships, "v2_group_membersCollection"))))
        check("anonymous actor has no GraphQL fields for V1 purchases or V2 groups",
              all(graphql(query).get("errors") for query in (purchases, groups)))

        introspection = "{ __schema { queryType { fields { name } } mutationType { fields { name } } } }"
        schema = graphql(introspection, V1_FIRST)["data"]["__schema"]
        names = {
            entry["name"].lower().replace("_", "")
            for root in schema.values() if root is not None
            for entry in root["fields"]
        }
        check("public GraphQL surface omits private payment collections and internal routines",
              {"purchasescollection", "v2groupscollection", "insertintopurchasescollection"} <= names
              and not ({"readbalance", "history", "writepayment", "purchasewrite",
                        "resolverequest", "activate"} & names)
              and not any(part in field for field in names for part in (
                  "eventscollection", "statecollection", "requestfencescollection",
                  "v12settlementscollection", "v12purchaseentriescollection", "v12trackingcollection"
              )))
        ledger_read = "{ eventsCollection { edges { node { payment_id } } } }"
        ledger_insert = """
            mutation {
                insertIntoeventsCollection(objects: [{
                    payment_id: "20000000-0000-0000-0000-000000000001",
                    request_id: "20000000-0000-0000-0000-000000000002", action: "record",
                    actor: "00000000-0000-0000-0000-000000000001",
                    payer: "00000000-0000-0000-0000-000000000002", cents: 1, request: "{}"
                }]) { affectedCount }
            }
        """

        def unknown_field(result, field):
            return any(field in error["message"] and "unknown field" in error["message"].lower()
                       for error in result.get("errors", []))

        check("the private ledger is denied for both V1 and V2-only actors even on the search path",
              all(unknown_field(graphql(ledger_read, actor, "public,v11_payments"), "eventsCollection")
                  for actor in (V1_FIRST, V2_ONLY)))
        anonymous_mutation = graphql(ledger_insert, path="public,v11_payments")
        check("no client GraphQL mutation can write a direct ledger event",
              all(unknown_field(graphql(ledger_insert, actor, "public,v11_payments"),
                                "insertIntoeventsCollection") for actor in (V1_FIRST, V2_ONLY)) and
              any(error["message"] == "Unknown type Mutation" for error in anonymous_mutation.get("errors", []))
              and sql("SELECT count(*) FROM v11_payments.events") == "1")
        balance_query = "{ v11_balance }"
        member_balance = graphql(balance_query, V1_FIRST)
        check("public V1 balance query is authorized for V1 and denied for V2-only and anonymous",
              json.loads(member_balance["data"]["v11_balance"])["balance"] == "1100" and
              all(graphql(balance_query, actor).get("errors") for actor in (V2_ONLY, None)))
        summary_query = "{ v12_summary }"
        member_summary = graphql(summary_query, V1_FIRST)
        summary = json.loads(member_summary["data"]["v12_summary"])
        check("V1.2 GraphQL Summary observes the same balance and preserves V1/V2 isolation",
              summary["balance"]["balance"] == "1100"
              and all(graphql(summary_query, actor).get("errors") for actor in (V2_ONLY, None)))
        if guard is not None:
            try:
                as_actor("UPDATE public.purchases SET amount=999", V1_FIRST)
            except RuntimeError as error:
                check("GraphQL cluster sessions enforce actual safeupdate",
                      "UPDATE requires a WHERE clause" in str(error))
            else:
                raise AssertionError("GraphQL cluster accepted an unsafe update")
        print(f"{checks} actual pg_graphql assertions passed")
    finally:
        if (data_dir / "postmaster.pid").exists():
            run(ctl + ["-w", "-t", "15", "-m", "immediate", "stop"])


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--package-dir", type=Path, help="Use local copies of the three pinned packages.")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="v11-graphql-") as temporary:
        verify(Path(temporary), args.package_dir)


if __name__ == "__main__":
    main()
