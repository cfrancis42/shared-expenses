# V1 shared categories — release and verification

## Scope and behavior

This is an additive V1-only release. Both existing V1 members can create,
rename, archive and restore shared categories. Membership is the existing
`public.is_app_member()` predicate, not merely a signed-in Supabase user.
V2-only and unadmitted users have no access and anonymous access stays denied.
This does not implement multiple households or public enrollment.

The ID stays immutable. Renaming updates the displayed label on all associated
historical purchases; archiving hides the category from new purchase choices
while retaining its name, ID and old purchase relationships. No delete action
or privilege is provided. Archived names remain reserved; compare names
case-insensitively, with canonical whitespace and a 1–60 character limit.
Existing invalid/duplicate names cause the migration to abort atomically.

New assignments (including from cached clients) require an active category.
An edit that retains its existing archived category is permitted. The row
lock in the invoker trigger serializes assignment with archive/restore; the
existing purchase/payment statement lock, entry capture, ledger, Auth,
receipt handling, settlement rules and V2 remain unchanged. Category updates
compare the displayed ID/name/archive state to detect a conflicting update.
Each authenticated member can write only the permitted category columns
(INSERT name; UPDATE name and archived), not ID or DELETE/TRUNCATE.

## Independent review (synthetic data only)

1. Run `node tests/categories.js`, `node tests/payment_edit.js`,
   `python tests/cache_versioning.py`, syntax checks, and the complete
   `python tests/ui.py` in real Chromium. At 320px confirm dropdown creation,
   preserving an unfinished purchase, keyboard focus, no horizontal overflow,
   member management, duplicate errors, stale updates, archived-history
   labels, and restore. Check Safari/WebKit if available; do not claim it
   passed if unavailable. No real purchase/payment/receipt writes.
2. In a disposable fresh PostgreSQL cluster, run
   `psql -X -v ON_ERROR_STOP=1 -f tests/categories.sql`. This standalone
   fixture models the hosted identity column, V1 membership and category ACL.
3. Separately apply the release script to a synthetic V1.2 fixture with the
   existing payment/capture migrations and hosted-equivalent category
   identity/ACL/policies; do not apply it to production. Verify both admitted
   roles through actual GoTrue/PostgREST, native GraphQL (if enabled in the
   fixture), and direct SQL with safeupdate enabled. Verify anon, V2-only and
   unknown users cannot read/write categories; forbidden ID changes, delete,
   truncate and explicit archived insert fail. Check conditional stale
   updates, including rename/archive races and failed ambiguous create retry.
4. Rehearse two independent transactions in both orders: purchase assigns a
   valid category before archive (archive waits), and archive commits before
   assignment (purchase rejects without ledger/revision or receipt changes).
   Check retained old archived references, optional null and restoration.
   Rerun existing payment/database/authorization, GraphQL, browser and
   receipt Storage/synthetic restore regression suites on the combined schema.
5. Verify current frontend and cached V1.2 frontend with the new database
   schema, and new frontend against old schema (management is hidden on the
   missing-column fallback). Old clients can display archived categories but
   cannot assign one to a new purchase; refreshing to the new frontend resolves
   this. Report exact commit, commands, results, limitations and screenshots
   made exclusively from synthetic records. No paid services or hosted writes.

## Production release — separate owner approval required

- Verify hosted table/column grants, role memberships, SELECT RLS,
  identity/FK/constraints, trigger inventory and API exposed schemas against
  the reviewed fixture. Confirm names are canonical and case-insensitively
  unique; do not silently fix pre-existing labels. Confirm V1/V2 isolation.
- Fresh encrypted database backup and isolated restoration verification
  covering purchases, existing category rows/IDs, payment ledger and
  settlement tracking. Obtain separate decision for receipt-byte coverage.
  Pause household writes during the cutover; reconcile any later writes.
- Apply only `database/categories.sql` as its own reviewed transaction, then
  verify catalog/effective ACLs, all prior category IDs/labels, purchases,
  ledger/settlement fingerprints and no app errors before any frontend merge.
  Verify approved Data API exposure is unchanged; no new schema is exposed.
- Deploy pinned reviewed frontend only after separate owner authorization.
  Versioned asset URLs must match their blobs. Check existing History, Summary,
  purchase edit/receipt access, new category controls on both phone platforms.
  Use owner's approval for any real category creation/rename/archive in a
  production check; never submit a fake purchase or payment.

## Rollback

The frontend may roll back to V1.2 without deleting the new column, rows or
ledger. Cached V1.2 clients will display archived names until they are updated
but the database prevents new assignments to archived categories. Keep the
additive SQL in place for this UI-only rollback, so old references remain valid.
Do not revoke the column UPDATE privilege alone while the invoker trigger's
`FOR SHARE` lock is active: a row-locking SELECT requires UPDATE privileges.
If category writes must be disabled or the database migration reversed, stop
and design a separately reviewed, transactional pause/rollback which preserves
all category IDs/names, accounts for new rows/archive flags, and preserves
purchase writes. Never drop the column, category data or restore an old dump
over later writes without explicit recovery approval.
