# V1.1 payment review and rollback

This branch is for manual review. The SQL creates an inactive singleton, a private
event ledger, and a purchase statement trigger. Applying it leaves the opening
balance unset. Activation is an owner-controlled cutover step that requires
separate authorization.

## Database and API boundary

- The public RPCs are invoker wrappers with explicit EXECUTE grants to
  authenticated. Their privileged implementations live in v11_payments. Keep
  that schema out of the Data API's exposed schemas. Functions pin an empty
  search path. The ledger and state have RLS enabled and client roles have no
  direct table or sequence privileges.
- Every privileged client entry uses auth.uid() and a protected V1 profile.
  Once activated, calls also require membership in the fixed participant pair.
  Corrections use the original creator, or the administrator role from the
  caller's V1 profile. Requests cannot supply an actor or administrator role.
- Original events, replacements, and reversals are append-only through the API.
  The latest event determines the current effect. Either V1 participant can
  expand the payment card to review every event, including its actor, time,
  amount and reason. The original payment date is in UTC. Corrections keep
  the original payment's direction. Reversing an older transfer may reopen a
  settled balance or change who owes whom. Avoid personal details in reasons.
- Purchase statements take the singleton row lock before touching purchase
  rows. Activation first drains purchase DML with a conflicting table lock,
  then acquires the singleton and captures the baseline before allowing
  purchase writes to resume. Payment writes take the singleton before
  evaluating revision, amount and direction. Stable read-only balance RPCs
  use one statement snapshot for state and purchase totals. History uses a
  newest-first keyset cursor pinned to a committed event watermark across
  pages. A correction also checks the event version so an older History
  card cannot silently replace newer work. Stale application quotes return
  PostgREST HTTP 409. Transactions using stronger isolation can receive native
  PostgreSQL serialization errors and must be retried as complete transactions.
- Request IDs are scoped to the authenticated actor. An exact replay
  returns the original payment ID even when recording is paused. A recovery
  lookup reports committed, fenced or unresolved. An unresolved result can
  mean a request is in flight. If a member explicitly stops the request,
  the resolver takes the same lock as the writer and returns its committed
  outcome or records a fence that rejects all later use of that actor's ID.
  Lookup responses never include amounts or private payload fields.
- Shared browser storage keeps opaque recovery IDs only. A matching payload
  can be retried from its original tab. A lost tab can recover with the
  retained or copied ID. Storage-disabled browsers require the user to keep
  the code outside the tab. Without the original ID, History alone cannot
  prove that a request did not commit. A new ID is a different operation.
- Purchase inserts and updates must keep `split_percentage = 50`, including
  writes from an administrator or a cached V1 client. The migration validates
  historical rows in its transaction and aborts on a NULL or unequal value.
  The migration does not repair or rewrite financial data.
- The purchase revision advances on every purchase statement, including
  date-only changes, zero-row updates, and receipt edits. This conservative
  behavior can trigger a harmless stale quote. Those edits do not change the
  calculated balance. Benchmark balance and History queries on expected
  volumes before release.

## Cutover and rollback

1. **Before scheduling.** Confirm independent review of the exact release
   commit and reconcile hosted roles, grants, policies, event triggers and
   exposed REST/GraphQL schemas. Check GitHub Pages source, workflow and
   deployment integrations. The webhook listing has returned HTTP 403 to
   the available integration. An owner with visibility must finish that
   check before approving release. The runner stays held.
2. **Before migration.** Obtain separate owner approval and a fresh
   database backup within the agreed recovery window. The owner accepted
   prior database restore and purchase reconciliation evidence and waived
   a receipt-byte backup for this release. The waiver leaves receipt object
   disaster recovery outside the verified recovery scope. Privately confirm
   opening-balance evidence and that all existing purchase splits are
   exactly 50, including a check for NULLs. Treat inconsistent rows as a
   stop condition for owner reconciliation.
3. **Database stage.** Apply the reviewed migration transaction only after
   approval. It validates the split constraint, installs the shared purchase
   lock, private ledger, request fences and authorized API wrappers, and
   leaves the balance inactive. Verify inactive state, API grants and
   legacy purchase and receipt smoke checks at the authorized stage before
   deploying the frontend. Validating the constraint takes a purchase-table
   lock, so use the approved cutover window. An invalid historical split
   aborts the transaction.
4. **Frontend stage.** Release the compatible frontend separately. Before
   activation it must preserve purchase and receipt flows, show the continuous
   outstanding balance as unavailable, and disable new payments. History
   remains useful with no payment entries. Clear or refresh cached V1 tabs
   before activation. Legacy clients can continue purchase writes but their
   purchase-only Summary cannot display the payment-adjusted balance.
5. **Activation stage.** With a separate owner sign-off, verify the two
   participant identities, prior settlements and signed whole-cent opening
   balance privately. The operator-only activation takes the purchase lock
   before the singleton lock, snapshots the exact purchase difference and
   refuses a second activation. In one READ COMMITTED transaction, call
   activation, set `writes_enabled` to false and advance the revision before
   committing. Both locks remain held, so clients cannot see an enabled
   intermediate state. Reconcile the displayed result while paused. Open
   entry under the singleton lock in a separately approved transaction that
   sets `writes_enabled` to true and advances the revision. Keep the approved
   amount and participant details out of source control.
6. **Pause rollback.** Under the singleton lock, set `writes_enabled` to
   false and advance the revision in the same transaction. Verify new writes
   fail while committed request replay, explicit fencing, purchase writes,
   balances, History and the complete audit remain available. Retain the
   payment-aware frontend, ledger, fence table and trigger. A cached V1
   frontend can still edit purchases but its balance omits payments.
7. **Disaster recovery.** If a separate recovery approval is granted, reconcile
   purchases and all payment events and fences created after the backup
   point before reopening payments. Clients retaining an ID from after the
   recovered backup need private reconciliation. Receipt-byte availability is
   subject to the owner waiver above.

## Reproduce local checks

- Run `python tests/payments.py` with a local Docker engine and
  `postgres:17-alpine`. The test creates and removes an isolated container
  without published ports and uses simulated JWT subjects.
- Run `python tests/auth_api.py` on a local Docker engine to exercise real
  GoTrue password sign-in, PostgREST role and RLS enforcement, private schema
  denial, and concurrent payment RPCs. It uses an internal Docker network,
  ephemeral synthetic users and no published ports. The default ACL and V2
  SQL files model the known metadata. Use `--v2-fixture` only with a locally
  reviewed copy of the verified V2 candidate. Keep private source out of
  this repository.
- Run `python tests/storage_api.py` to exercise the real V1 purchase form,
  private signed receipt reads, and synthetic database and object restoration.
  The logical restore uses a separate database and Storage object directory
  in the same disposable PostgreSQL cluster. For the pinned file backend,
  preserve extended file attributes along with object bytes. The rehearsal
  compares the signed restored response with the source SHA-256.
- On low-disk Docker VFS, set `V11_STORAGE_VFS=1` for either service suite.
  The opt-in fallback mounts only the pinned image roots read-only and runs
  the services on loopback in one internal-network container, with temporary
  writable paths. It does not publish ports.
- Run `python tests/graphql_api.py` on compatible Debian amd64 tooling
  with `dpkg-deb`. It verifies official package hashes, extracts PostgreSQL
  17.12 and pg_graphql 1.6.3 in a temporary directory, and uses a Unix socket
  with synthetic roles and data. Use `--package-dir` for a verified local
  cache of the packages. It exercises the extension directly rather than
  the hosted GraphQL gateway.
- Run `python tests/ui.py` with Python Playwright and Chromium. Set
  `CHROMIUM` if the executable is elsewhere. The browser intercepts every
  request and loads the real frontend with synthetic Auth, data and Storage
  responses. It uses two actual tabs to exercise the shared recovery marker,
  simulates a backend commit becoming visible after the sender tab closes,
  and verifies same-tab retry with browser storage blocked.
- Run `node --check app.js` and `git diff --check` for syntax and patch checks.

Reference documentation reviewed before development includes Supabase's
[Data API grant change](https://supabase.com/changelog/45329-breaking-change-tables-not-exposed-to-data-and-graphql-api-automatically),
[Data API security](https://supabase.com/docs/guides/api/securing-your-api),
[database functions](https://supabase.com/docs/guides/database/functions),
and [row-level security](https://supabase.com/docs/guides/database/postgres/row-level-security).

## V1.1 purchase write correction

The December 7 payment migration added a purchase statement trigger. The
Supabase API session loads `safeupdate`, which rejects the trigger's
unqualified update of the singleton state row. The same unqualified update
also affects new payment recording and recovery fencing.

For an existing V1.1 database, the draft correction is
[`20261211133725_v11_scope_state_updates.sql`](../supabase/migrations/20261211133725_v11_scope_state_updates.sql).
It replaces three function definitions in a transaction and qualifies each
revision update with the state table's singleton primary key. The original
migration remains the baseline. The correction contains no top-level data
writes, activation, policy changes or changes to the safety guard.

Run `python3 tests/safeupdate.py /absolute/path/to/safeupdate.so` with a
PostgreSQL-compatible build of pg-safeupdate. The test starts a new temporary
cluster with TCP disabled, proves failure and rollback before the correction,
and verifies purchase, payment, receipt-reference and access behavior after
it. It uses synthetic database rows and never connects to Supabase.
