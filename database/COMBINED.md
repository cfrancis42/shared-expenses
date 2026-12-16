# V1.1 safeupdate and V1.2 integration

The candidate composes PR #2 and PR #4 from the shared
`4b094344d10637a4e5696fbc8de229b8e0eb66fb` baseline. The production
artifacts remain separate migrations. The test harness composes them in
the order below.

1. Reproduce the existing V1.1 database with `database/payments.sql` only
   in a fresh synthetic fixture. A live V1.1 database already has this
   migration.
2. Apply `supabase/migrations/20261211133725_v11_scope_state_updates.sql`.
   Check that purchase revision updates, payment recording, and request
   fencing scope state writes with `WHERE singleton`. Existing function
   grants, trigger bindings, payments, and recovery fences are preserved.
3. Apply `database/v12_settlements.sql`. The migration takes the purchases
   lock before the singleton lock. New tracking writes use inserts bound
   to the purchase or ledger event and preserve the existing scoped
   revision updates. Ordinary purchase deletes and ID edits continue
   through the purchase-entry foreign key.
4. Verify cached V1.1 purchase, payment, recovery and receipt operations
   with safeupdate before releasing the V1.2 frontend. Follow the
   historical bootstrap and coverage rules in [V1.2.md](V1.2.md).
5. If the frontend is rolled back, retain the scoped V1.1 functions,
   capture triggers, and ledger. A pause rollback updates the singleton
   with its predicate and preserves purchases, balances and recovery.
   Use a separately approved restore plan for any database recovery.

## Local verification

The guarded run used upstream pg-safeupdate revision
`37dbc9c4acf5e2504adf2b218e9c6b41751022f3`. Its `safeupdate.c` SHA-256
was `1351fc18b9a1e2dcc72185d349c178244458b5d9eb30007609c3d599b38aeb38`.
Compile against PostgreSQL 17 server headers. A shared build linked with
`-nostdlib` avoids a dependency on the host C library and lets the same
binary load in the isolated Debian and Alpine PostgreSQL runtimes.

Pass the absolute path to that library as `V11_SAFEUPDATE_LIBRARY` for
the PostgreSQL, GoTrue/PostgREST, GraphQL, and Storage suites. The SQL and
GraphQL harnesses enable it for client sessions in their disposable
clusters. The GoTrue/PostgREST and Storage harnesses preload it on the
PostgREST login role, matching the API boundary while leaving service
setup roles usable. Chromium's fixture tests complement the live API and
Storage assertions.

- `python tests/safeupdate.py /absolute/path/to/safeupdate.so` needs locally
  available PostgreSQL 17 binaries. It reproduces the original V1.1
  failures before applying the scoped migration.
- `python tests/payments.py` tests the upgrade, cached RPCs, concurrent
  writes and period capture, rollback, and negative guard control.
- `V11_STORAGE_VFS=1 python tests/auth_api.py` tests live local API role
  behavior. The same digest-pinned setup supports an optional privately
  reviewed V2 fixture via `--v2-fixture`.
- `python tests/graphql_api.py` runs the native extension in an isolated
  Unix-socket cluster. Hosted GraphQL settings remain a release check.
- `python tests/ui.py` exercises Chromium recovery and presentation.
- `V11_STORAGE_VFS=1 python tests/storage_api.py` runs actual receipt
  interactions and a synthetic restore. A low-disk runner can mount the
  verified Storage root filesystem read-only, as described in the PR.

A production release still requires the separately approved fresh backup,
hosted checks, private opening reconciliation, bootstrap and release
decisions. Keep the automated runner held.
