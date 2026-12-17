BEGIN;

-- Match V1.1 activation and purchase lock order. No purchase or payment can
-- cross the capture cutover before both triggers become visible.
LOCK TABLE public.purchases IN SHARE ROW EXCLUSIVE MODE;
SELECT singleton FROM v11_payments.state WHERE singleton FOR UPDATE;

CREATE TABLE v11_payments.v12_tracking (
    singleton boolean PRIMARY KEY CHECK (singleton),
    start_revision bigint NOT NULL,
    last_legacy_event bigint NOT NULL
);
INSERT INTO v11_payments.v12_tracking
SELECT true, revision, (SELECT coalesce(max(sequence), 0) FROM v11_payments.events)
FROM v11_payments.state WHERE singleton;

CREATE TABLE v11_payments.v12_purchase_entries (
    purchase_id uuid PRIMARY KEY REFERENCES public.purchases(id) ON UPDATE CASCADE ON DELETE CASCADE,
    entry_revision bigint NOT NULL,
    entered_at timestamptz NOT NULL
);
CREATE INDEX v12_purchase_entries_revision ON v11_payments.v12_purchase_entries(entry_revision);

CREATE TABLE v11_payments.v12_settlements (
    event_sequence bigint PRIMARY KEY REFERENCES v11_payments.events(sequence),
    boundary_revision bigint,
    preexisting_entries_certified boolean NOT NULL DEFAULT false,
    CHECK (boundary_revision IS NULL OR NOT preexisting_entries_certified)
);
CREATE UNIQUE INDEX v12_single_bootstrap ON v11_payments.v12_settlements ((true))
    WHERE boundary_revision IS NULL;

ALTER TABLE v11_payments.v12_tracking ENABLE ROW LEVEL SECURITY;
ALTER TABLE v11_payments.v12_purchase_entries ENABLE ROW LEVEL SECURITY;
ALTER TABLE v11_payments.v12_settlements ENABLE ROW LEVEL SECURITY;

CREATE POLICY v12_visible_purchase_entry ON v11_payments.v12_purchase_entries
FOR SELECT TO authenticated USING (
    EXISTS (SELECT 1 FROM public.profiles WHERE id = (SELECT auth.uid()))
    AND EXISTS (SELECT 1 FROM public.purchases WHERE id = purchase_id)
);

CREATE FUNCTION v11_payments.v12_capture_purchase()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    -- The V1.1 BEFORE STATEMENT trigger has already advanced and locked state.
    INSERT INTO v11_payments.v12_purchase_entries (purchase_id, entry_revision, entered_at)
    SELECT NEW.id, revision, clock_timestamp()
    FROM v11_payments.state WHERE singleton;
    IF NOT FOUND THEN RAISE EXCEPTION 'Missing purchase order state'; END IF;
    RETURN NULL;
END
$$;
CREATE TRIGGER v12_capture_purchase
AFTER INSERT ON public.purchases FOR EACH ROW EXECUTE FUNCTION v11_payments.v12_capture_purchase();

CREATE FUNCTION v11_payments.v12_capture_settlement()
RETURNS trigger LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE s v11_payments.state;
BEGIN
    -- The V1.1 writer holds this lock, and advances revision after inserting
    -- the event. The AFTER trigger sees the resulting balance and shares
    -- the transaction with the ledger write.
    SELECT * INTO STRICT s FROM v11_payments.state WHERE singleton FOR UPDATE;
    IF s.activated_at IS NOT NULL AND v11_payments.balance(s) = 0 THEN
        INSERT INTO v11_payments.v12_settlements (event_sequence, boundary_revision)
        VALUES (NEW.sequence, s.revision + 1);
    END IF;
    RETURN NULL;
END
$$;
CREATE TRIGGER v12_capture_settlement
AFTER INSERT ON v11_payments.events FOR EACH ROW
WHEN (NEW.action = 'record' AND NEW.cents > 0)
EXECUTE FUNCTION v11_payments.v12_capture_settlement();

-- Operator only. The event proves identity and timestamp. The explicit
-- boolean certifies independently reconciled preexisting purchase coverage.
-- A later correction to the event can still invalidate the boundary.
CREATE FUNCTION v11_payments.v12_confirm_historical_settlement(
    original_sequence bigint, all_untracked_entries_precede boolean
) RETURNS void LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    IF $1 IS NULL OR $2 IS NULL THEN
        RAISE EXCEPTION 'An event and an explicit coverage decision are required.';
    END IF;
    LOCK TABLE public.purchases IN SHARE ROW EXCLUSIVE MODE;
    PERFORM 1 FROM v11_payments.state WHERE singleton AND activated_at IS NOT NULL FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'V1.1 must be active.'; END IF;

    INSERT INTO v11_payments.v12_settlements (event_sequence, preexisting_entries_certified)
    SELECT e.sequence, $2
    FROM v11_payments.events e CROSS JOIN v11_payments.v12_tracking t
    WHERE e.sequence = $1 AND e.sequence <= t.last_legacy_event
      AND e.action = 'record' AND e.cents > 0
      AND NOT EXISTS (
          SELECT 1 FROM v11_payments.events later
          WHERE later.payment_id = e.payment_id AND later.sequence > e.sequence
      );
    IF NOT FOUND THEN RAISE EXCEPTION 'An uncorrected pre-tracking payment event is required.'; END IF;
END
$$;

CREATE FUNCTION v11_payments.v12_read_summary()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = '' AS $$
DECLARE s v11_payments.state;
DECLARE settlement record;
DECLARE boundary bigint;
DECLARE totals jsonb;
BEGIN
    SELECT * INTO STRICT s FROM v11_payments.state WHERE singleton;
    PERFORM v11_payments.member(s);

    SELECT e.recorded_at, m.boundary_revision, m.preexisting_entries_certified
    INTO settlement
    FROM v11_payments.v12_settlements m
    JOIN v11_payments.events e ON e.sequence = m.event_sequence
    WHERE NOT EXISTS (
        SELECT 1 FROM v11_payments.events later
        WHERE later.payment_id = e.payment_id AND later.sequence > e.sequence
    )
    ORDER BY m.event_sequence DESC LIMIT 1;

    IF FOUND AND s.activated_at IS NOT NULL THEN
        boundary := settlement.boundary_revision;
        IF boundary IS NULL AND settlement.preexisting_entries_certified THEN
            SELECT start_revision INTO STRICT boundary FROM v11_payments.v12_tracking;
        END IF;
        IF boundary IS NOT NULL THEN
            SELECT jsonb_build_object(
                'total_cents', trunc(coalesce(sum(p.amount * 100), 0))::text,
                'first_cents', trunc(coalesce(sum(p.amount * 100) FILTER (WHERE p.paid_by = s.first_id), 0))::text,
                'second_cents', trunc(coalesce(sum(p.amount * 100) FILTER (WHERE p.paid_by = s.second_id), 0))::text
            ) INTO totals
            FROM public.purchases p
            JOIN v11_payments.v12_purchase_entries pe ON pe.purchase_id = p.id
            WHERE pe.entry_revision > boundary;
        END IF;
    END IF;

    RETURN jsonb_build_object('balance', v11_payments.snapshot(s),
        'last_settled_at', settlement.recorded_at, 'period_spending', totals);
END
$$;

CREATE FUNCTION public.v12_summary() RETURNS jsonb
LANGUAGE sql STABLE SET search_path = '' AS $$ SELECT v11_payments.v12_read_summary() $$;

CREATE FUNCTION public.v12_purchase_entry_times(purchase_ids uuid[])
RETURNS TABLE (purchase_id uuid, entered_at timestamptz)
LANGUAGE sql STABLE SET search_path = '' AS $$
    SELECT entry.purchase_id, entry.entered_at
    FROM v11_payments.v12_purchase_entries entry
    WHERE cardinality($1) BETWEEN 1 AND 500 AND entry.purchase_id = ANY($1)
$$;

REVOKE ALL ON v11_payments.v12_tracking, v11_payments.v12_purchase_entries, v11_payments.v12_settlements
    FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT (purchase_id, entered_at) ON v11_payments.v12_purchase_entries TO authenticated;

REVOKE ALL ON FUNCTION v11_payments.v12_capture_purchase(), v11_payments.v12_capture_settlement(),
    v11_payments.v12_confirm_historical_settlement(bigint,boolean), v11_payments.v12_read_summary(),
    public.v12_summary(), public.v12_purchase_entry_times(uuid[]) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION v11_payments.v12_read_summary(), public.v12_summary(),
    public.v12_purchase_entry_times(uuid[]) TO authenticated;

COMMIT;
