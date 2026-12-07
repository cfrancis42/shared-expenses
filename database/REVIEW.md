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
  The latest event determines the current effect. History shows the original
  payment date in UTC and summarizes its latest correction. Corrections keep
  the original direction. Readers can still see the original and every audit
  event through a separately authorized database review.
- Purchase statements take the singleton row lock before touching purchase
  rows. Payment writes take the same lock before evaluating the revision,
  amount and direction. Read-only balance and History queries see a committed
  snapshot. A correction also checks the event version so an older History
  card cannot silently replace newer work. Transactions using stronger
  isolation can receive PostgreSQL serialization errors and must be retried
  as complete transactions.
- Request IDs are bound to actor and complete request values. Matching retries
  return the original payment ID and current balance, even while writes are
  paused. The browser retains an uncertain request in the current tab session.
  If the tab session is lost, check History before recreating an uncertain
  payment.
- The purchase revision advances on every purchase statement, including
  date-only changes, zero-row updates, and receipt edits. This conservative
  behavior can trigger a harmless stale quote. Those edits do not change the
  calculated balance. Benchmark balance and History queries on expected
  volumes before release.

## Cutover and rollback

1. Independently review the branch. Reconcile the exact hosted roles and
   routine grants, V2 isolation, source totals, and receipt object coverage.
   Verify that the Data API exposes only the invoker wrappers and exercise
   the RPCs and receipt flows in an isolated Supabase stack using real local
   Auth sessions. The checked-in tests use synthetic Postgres roles and a
   Chromium API fixture.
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
- Run `python tests/ui.py` with Python Playwright and Chromium. Set
  `CHROMIUM` if the executable is elsewhere. The browser intercepts every
  request and loads the real frontend with synthetic Auth, data and Storage
  responses.
- Run `node --check app.js` and `git diff --check` for syntax and patch checks.

Reference documentation reviewed before development includes Supabase's
[Data API grant change](https://supabase.com/changelog/45329-breaking-change-tables-not-exposed-to-data-and-graphql-api-automatically),
[Data API security](https://supabase.com/docs/guides/api/securing-your-api),
[database functions](https://supabase.com/docs/guides/database/functions),
and [row-level security](https://supabase.com/docs/guides/database/postgres/row-level-security).
