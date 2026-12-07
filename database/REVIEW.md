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
- Request IDs are bound to actor and complete request values. Matching retries
  return the original payment ID and current balance, even while writes are
  paused. The browser retains an uncertain request in the current tab session.
  A separate local marker holds only the opaque request ID. If the tab is
  lost, the app opens unfiltered Payment History before accepting another
  payment. Clear the reminder only after finding the matching payment or
  correction. A missing entry can mean the request is still processing.
  Leave uncertain outcomes unresolved. On a different browser or with storage
  disabled, check History manually before recreating an uncertain request.
  History review is a manual safeguard. The browser cannot correlate a lost
  request with an entry or prove it never committed. If the request never
  committed and there are no payment entries, the reminder stays unresolved
  in that browser. Matching retries that keep the original request ID are the
  database's idempotency guarantee.
- The purchase revision advances on every purchase statement, including
  date-only changes, zero-row updates, and receipt edits. This conservative
  behavior can trigger a harmless stale quote. Those edits do not change the
  calculated balance. Benchmark balance and History queries on expected
  volumes before release.

## Cutover and rollback

1. Independently review the branch. Reconcile the exact hosted roles and
   routine grants, V2 isolation, source totals, and receipt object coverage.
   Verify that the Data API exposes only the invoker wrappers and exercise
   receipt flows in an isolated Supabase stack. The local checks do not
   exercise the hosted configuration. Confirm exact production grants,
   policy and trigger definitions, and REST/GraphQL schema exposure before
   release.
2. In a separately approved cutover, reconcile participant identities,
   signed whole-cent opening amount and prior settlements. The operator-only
   activation function snapshots the signed purchase imbalance under the
   shared lock and refuses a second activation. Record approval and exact
   reconciliation privately. No activation invocation or actual amount is in
   this branch.
3. To roll back payment entry after activation, update the singleton under
   its existing row lock, setting writes_enabled to false and incrementing
   revision in the same transaction. Payment clients receive a pause response,
   while matching retries, balances, and History stay available. Keep the
   compatible frontend, trigger, ledger, and audit events. Verify that legacy
   purchase clients and receipt flows continue to work. An old frontend's
   purchase-only settlement is unsuitable once payments have been recorded.
4. A separately approved recovery can restore from verified backups if
   needed. Reconcile any purchases, receipts and events created after the
   backup point before returning to service.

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
