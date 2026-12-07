BEGIN;

-- Validate existing data while installing the constraint. A violation aborts
-- the entire migration so historical amounts are never rewritten here.
ALTER TABLE public.purchases ADD CONSTRAINT v11_purchases_even_split
    CHECK (split_percentage IS NOT NULL AND split_percentage = 50);

CREATE SCHEMA v11_payments;
REVOKE ALL ON SCHEMA v11_payments FROM PUBLIC, anon, authenticated, service_role;
GRANT USAGE ON SCHEMA v11_payments TO authenticated;

CREATE TABLE v11_payments.state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    first_id uuid,
    second_id uuid,
    opening_cents numeric,
    purchase_baseline numeric,
    activated_at timestamptz,
    writes_enabled boolean NOT NULL DEFAULT false,
    revision bigint NOT NULL DEFAULT 0,
    CHECK (NOT writes_enabled OR activated_at IS NOT NULL)
);
INSERT INTO v11_payments.state DEFAULT VALUES;

CREATE TABLE v11_payments.events (
    sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    payment_id uuid NOT NULL,
    actor uuid NOT NULL,
    request_id uuid NOT NULL,
    action text NOT NULL CHECK (action IN ('record', 'replace', 'reverse')),
    payer uuid NOT NULL,
    cents numeric NOT NULL CHECK (cents >= 0 AND cents = trunc(cents)),
    reason text,
    request jsonb NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (actor, request_id),
    CHECK (payer IS NOT NULL AND (cents = 0) = (action = 'reverse')),
    CHECK ((reason IS NULL) = (action = 'record'))
);
CREATE UNIQUE INDEX payments_one_original ON v11_payments.events(payment_id)
    WHERE action = 'record';
CREATE INDEX payments_history_order ON v11_payments.events(recorded_at DESC, sequence DESC)
    WHERE action = 'record';
CREATE INDEX payments_event_order ON v11_payments.events(payment_id, sequence DESC);

CREATE TABLE v11_payments.request_fences (
    actor uuid NOT NULL,
    request_id uuid NOT NULL,
    PRIMARY KEY (actor, request_id)
);

ALTER TABLE v11_payments.request_fences ENABLE ROW LEVEL SECURITY;
ALTER TABLE v11_payments.state ENABLE ROW LEVEL SECURITY;
ALTER TABLE v11_payments.events ENABLE ROW LEVEL SECURITY;

CREATE FUNCTION v11_payments.purchase_net(first_id uuid, second_id uuid)
RETURNS numeric LANGUAGE sql STABLE SET search_path = '' AS $$
    SELECT coalesce(sum(CASE paid_by WHEN first_id THEN amount * 100
                                    WHEN second_id THEN -amount * 100 END), 0)
    FROM public.purchases
$$;

-- Positive means the second participant owes the first.
CREATE FUNCTION v11_payments.balance(s v11_payments.state)
RETURNS numeric LANGUAGE sql STABLE SET search_path = '' AS $$
    SELECT s.opening_cents
           + round((v11_payments.purchase_net(s.first_id, s.second_id) - s.purchase_baseline) / 2)
           - coalesce(sum(CASE payer WHEN s.second_id THEN cents ELSE -cents END), 0)
    FROM (
        SELECT DISTINCT ON (payment_id) payer, cents
        FROM v11_payments.events ORDER BY payment_id, sequence DESC
    ) AS active
$$;

-- A row UPDATE, rather than an advisory lock alone, also fences stale
-- REPEATABLE READ/SERIALIZABLE writers with PostgreSQL serialization errors.
CREATE FUNCTION v11_payments.purchase_write()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    UPDATE v11_payments.state SET revision = revision + 1;
    RETURN NULL;
END
$$;
CREATE TRIGGER v11_purchase_write
BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.purchases
FOR EACH STATEMENT EXECUTE FUNCTION v11_payments.purchase_write();

-- Operator only. This migration never calls activation.
CREATE FUNCTION v11_payments.activate(first_id uuid, second_id uuid, opening_cents numeric)
RETURNS void LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'Activation requires READ COMMITTED';
    END IF;
    -- Drain purchase DML before locking the singleton. Subsequent DML
    -- cannot start until the cutover commits. Keep this order for writers.
    LOCK TABLE public.purchases IN SHARE ROW EXCLUSIVE MODE;
    PERFORM 1 FROM v11_payments.state FOR UPDATE;
    IF $1 IS NULL OR $2 IS NULL OR $1 = $2 OR $3 IS NULL
       OR $3::text IN ('NaN', 'Infinity', '-Infinity') OR $3 <> trunc($3)
       OR (SELECT count(*) FROM public.profiles) <> 2
       OR (SELECT count(*) FROM public.profiles WHERE id IN ($1, $2)) <> 2
       OR EXISTS (SELECT 1 FROM public.purchases
                  WHERE paid_by IS NULL OR paid_by NOT IN ($1, $2)) THEN
        RAISE EXCEPTION 'Invalid participants or opening balance';
    END IF;
    UPDATE v11_payments.state
    SET first_id = $1, second_id = $2, opening_cents = $3,
        purchase_baseline = v11_payments.purchase_net($1, $2),
        activated_at = clock_timestamp(), writes_enabled = true, revision = revision + 1
    WHERE activated_at IS NULL;
    IF NOT FOUND THEN RAISE EXCEPTION 'Opening balance already established'; END IF;
END
$$;

CREATE FUNCTION v11_payments.member(s v11_payments.state)
RETURNS text LANGUAGE plpgsql STABLE SET search_path = '' AS $$
DECLARE actor_role text;
BEGIN
    SELECT coalesce(role::text, '') INTO actor_role FROM public.profiles WHERE id = auth.uid();
    IF NOT FOUND OR (s.activated_at IS NOT NULL
                    AND auth.uid() NOT IN (s.first_id, s.second_id)) THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'V1 membership required.';
    END IF;
    IF s.activated_at IS NOT NULL AND EXISTS (
        SELECT 1 FROM public.purchases
        WHERE paid_by IS NULL OR paid_by NOT IN (s.first_id, s.second_id)
    ) THEN
        RAISE EXCEPTION USING ERRCODE = '55000', MESSAGE = 'Purchase participants require reconciliation.';
    END IF;
    RETURN actor_role;
END
$$;

CREATE FUNCTION v11_payments.snapshot(s v11_payments.state)
RETURNS jsonb LANGUAGE sql STABLE SET search_path = '' AS $$
    SELECT jsonb_build_object('active', s.activated_at IS NOT NULL,
        'enabled', s.writes_enabled, 'revision', s.revision::text,
        'balance', trunc(v11_payments.balance(s))::text,
        'first_id', s.first_id, 'second_id', s.second_id)
$$;

CREATE FUNCTION v11_payments.read_balance()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = '' AS $$
DECLARE s v11_payments.state;
BEGIN
    SELECT * INTO STRICT s FROM v11_payments.state;
    PERFORM v11_payments.member(s);
    RETURN v11_payments.snapshot(s);
END
$$;

CREATE FUNCTION v11_payments.history(
    date_start date, date_end date, snapshot_event bigint, before_event bigint, page_size integer
) RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = '' AS $$
DECLARE s v11_payments.state;
DECLARE horizon bigint;
DECLARE before_time timestamptz;
DECLARE result jsonb;
BEGIN
    SELECT * INTO STRICT s FROM v11_payments.state;
    PERFORM v11_payments.member(s);
    IF page_size IS NULL OR page_size NOT BETWEEN 1 AND 100
       OR date_start > date_end OR snapshot_event < 0
       OR (before_event IS NOT NULL AND (snapshot_event IS NULL OR before_event > snapshot_event)) THEN
        RAISE EXCEPTION 'Invalid payment history filter.';
    END IF;
    IF before_event IS NOT NULL THEN
        SELECT recorded_at INTO STRICT before_time FROM v11_payments.events
        WHERE sequence = before_event AND action = 'record';
    END IF;
    -- Event allocation is serialized by the state lock. Pin the committed
    -- high-water mark so later inserts and corrections stay out of all pages.
    SELECT least(snapshot_event, coalesce(max(sequence), 0)) INTO horizon
    FROM v11_payments.events;

    WITH originals AS (
        SELECT payment_id, actor, payer, cents, recorded_at, sequence
        FROM v11_payments.events
        WHERE action = 'record' AND sequence <= horizon
          AND (date_start IS NULL OR recorded_at >= date_start::timestamp AT TIME ZONE 'UTC')
          AND (date_end IS NULL OR recorded_at < (date_end + 1)::timestamp AT TIME ZONE 'UTC')
          AND (before_event IS NULL OR (recorded_at, sequence) < (before_time, before_event))
        ORDER BY recorded_at DESC, sequence DESC LIMIT page_size + 1
    ), page AS (
        SELECT * FROM originals ORDER BY recorded_at DESC, sequence DESC LIMIT page_size
    )
    SELECT jsonb_build_object(
        'snapshot_event', horizon::text,
        'next_event', CASE WHEN (SELECT count(*) FROM originals) > page_size
            THEN (SELECT page.sequence::text FROM page ORDER BY page.recorded_at, page.sequence LIMIT 1) END,
        'items', coalesce(jsonb_agg(jsonb_build_object(
            'payment_id', original.payment_id, 'entered_by', original.actor, 'payer', original.payer,
            'original_cents', trunc(original.cents)::text, 'cents', latest.events->-1->>'cents',
            'payment_date', (original.recorded_at AT TIME ZONE 'UTC')::date,
            'event_version', latest.events->-1->>'version', 'action', latest.events->-1->>'action',
            'recipient', CASE original.payer WHEN s.first_id THEN s.second_id ELSE s.first_id END,
            'events', latest.events
        ) ORDER BY original.recorded_at DESC, original.sequence DESC), '[]'::jsonb)
    ) INTO result
    FROM page original
    CROSS JOIN LATERAL (
        SELECT jsonb_agg(jsonb_build_object(
            'version', e.sequence::text, 'action', e.action, 'actor', e.actor,
            'cents', trunc(e.cents)::text, 'reason', e.reason, 'recorded_at', e.recorded_at
        ) ORDER BY e.sequence) AS events
        FROM v11_payments.events e WHERE e.payment_id = original.payment_id AND e.sequence <= horizon
    ) latest;
    RETURN result;
END
$$;

-- An absent lookup is informational. An explicit fence serializes with the
-- writer and either returns its committed outcome or prevents any future use.
CREATE FUNCTION v11_payments.resolve_request(request_id uuid, fence boolean)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE s v11_payments.state;
DECLARE caller_id uuid := auth.uid();
DECLARE outcome jsonb;
BEGIN
    IF $1 IS NULL OR $2 IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'A recovery code is required.';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.profiles WHERE id = caller_id) THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'V1 membership required.';
    END IF;
    IF $2 THEN
        LOCK TABLE public.purchases IN ACCESS SHARE MODE;
        SELECT * INTO STRICT s FROM v11_payments.state FOR UPDATE;
    ELSE
        SELECT * INTO STRICT s FROM v11_payments.state;
    END IF;
    PERFORM v11_payments.member(s);

    SELECT jsonb_build_object('status', 'committed', 'payment_id', e.payment_id, 'action', e.action)
    INTO outcome FROM v11_payments.events e WHERE e.actor = caller_id AND e.request_id = $1;
    IF FOUND THEN RETURN outcome; END IF;
    IF EXISTS (SELECT 1 FROM v11_payments.request_fences f
               WHERE f.actor = caller_id AND f.request_id = $1) THEN
        RETURN jsonb_build_object('status', 'fenced');
    END IF;
    IF NOT $2 THEN RETURN jsonb_build_object('status', 'unresolved'); END IF;

    INSERT INTO v11_payments.request_fences(actor, request_id) VALUES (caller_id, $1);
    -- Advance the locked row so a writer with an older transaction snapshot
    -- cannot miss the fence, even under REPEATABLE READ or SERIALIZABLE.
    UPDATE v11_payments.state SET revision = revision + 1;
    RETURN jsonb_build_object('status', 'fenced');
END
$$;

CREATE FUNCTION v11_payments.write_payment(
    request_id uuid, expected_revision bigint, action text, payment_id uuid,
    payer uuid, cents numeric, reason text, expected_event bigint
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE s v11_payments.state;
DECLARE prior v11_payments.events;
DECLARE original v11_payments.events;
DECLARE latest v11_payments.events;
DECLARE caller_id uuid := auth.uid();
DECLARE actor_role text;
DECLARE payload jsonb := jsonb_build_array($2, $3, $4, $5, $6, $7, $8);
DECLARE available numeric;
DECLARE direction integer;
DECLARE target_id uuid := $4;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM public.profiles WHERE id = caller_id) THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'V1 membership required.';
    END IF;
    LOCK TABLE public.purchases IN ACCESS SHARE MODE;
    SELECT * INTO STRICT s FROM v11_payments.state FOR UPDATE;
    actor_role := v11_payments.member(s);
    IF $1 IS NULL OR $2 IS NULL OR $3 IS NULL OR $3 NOT IN ('record','replace','reverse')
       OR $5 IS NULL OR $6 IS NULL OR $6::text IN ('NaN','Infinity','-Infinity')
       OR $6 <> trunc($6) OR $6 < 0 OR ($6 = 0) <> ($3 = 'reverse') THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Invalid payment request.';
    END IF;
    SELECT * INTO prior FROM v11_payments.events e WHERE e.actor = caller_id AND e.request_id = $1;
    IF FOUND THEN
        IF prior.request IS DISTINCT FROM payload THEN
            RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Request ID already used.';
        END IF;
        RETURN v11_payments.snapshot(s) || jsonb_build_object('payment_id', prior.payment_id);
    END IF;
    IF EXISTS (SELECT 1 FROM v11_payments.request_fences f
               WHERE f.actor = caller_id AND f.request_id = $1) THEN
        RAISE EXCEPTION USING ERRCODE = 'PT410', MESSAGE = 'This payment request was stopped.';
    END IF;
    IF NOT s.writes_enabled THEN
        RAISE EXCEPTION USING ERRCODE = '55000', MESSAGE = 'Payment recording is paused.';
    END IF;
    IF s.revision <> $2 THEN
        RAISE EXCEPTION USING ERRCODE = 'PT409', MESSAGE = 'Balance changed. Review it and try again.';
    END IF;
    IF $5 NOT IN (s.first_id, s.second_id) THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Invalid payer.';
    END IF;
    direction := CASE $5 WHEN s.second_id THEN 1 ELSE -1 END;
    available := v11_payments.balance(s) * direction;
    IF $3 = 'record' THEN
        IF $4 IS NOT NULL OR $7 IS NOT NULL OR $8 IS NOT NULL THEN
            RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Invalid new payment.';
        END IF;
        target_id := gen_random_uuid();
    ELSE
        SELECT * INTO original FROM v11_payments.events e WHERE e.payment_id = $4 AND e.action = 'record';
        IF NOT FOUND OR (original.actor <> caller_id AND actor_role <> 'admin') THEN
            RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Payment correction is not authorized.';
        END IF;
        SELECT * INTO latest FROM v11_payments.events e WHERE e.payment_id = $4
        ORDER BY e.sequence DESC LIMIT 1;
        IF latest.sequence IS DISTINCT FROM $8 THEN
            RAISE EXCEPTION USING ERRCODE = 'PT409', MESSAGE = 'Payment changed. Review it and try again.';
        END IF;
        IF latest.action = 'reverse' OR $5 <> original.payer OR $7 IS NULL
           OR char_length(btrim($7)) NOT BETWEEN 1 AND 500 THEN
            RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'An active payment and correction reason are required.';
        END IF;
        available := available + latest.cents;
    END IF;
    IF $3 <> 'reverse' AND $6 > available THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Amount exceeds the payable balance.';
    END IF;
    INSERT INTO v11_payments.events(payment_id, actor, request_id, action, payer, cents, reason, request)
    VALUES (target_id, caller_id, $1, $3, $5, $6, btrim($7), payload);
    UPDATE v11_payments.state SET revision = revision + 1 RETURNING * INTO s;
    RETURN v11_payments.snapshot(s) || jsonb_build_object('payment_id', target_id);
END
$$;

REVOKE ALL ON ALL TABLES IN SCHEMA v11_payments FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA v11_payments FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA v11_payments FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION v11_payments.read_balance(), v11_payments.history(date,date,bigint,bigint,integer),
    v11_payments.resolve_request(uuid,boolean),
    v11_payments.write_payment(uuid,bigint,text,uuid,uuid,numeric,text,bigint) TO authenticated;

CREATE FUNCTION public.v11_balance() RETURNS jsonb
LANGUAGE sql STABLE SET search_path = '' AS $$ SELECT v11_payments.read_balance() $$;
CREATE FUNCTION public.v11_payment_history(
    date_start date, date_end date, snapshot_event bigint, before_event bigint, page_size integer
)
RETURNS jsonb LANGUAGE sql STABLE SET search_path = '' AS $$
    SELECT v11_payments.history($1,$2,$3,$4,$5)
$$;
CREATE FUNCTION public.v11_write_payment(
    request_id uuid, expected_revision bigint, action text, payment_id uuid,
    payer uuid, cents numeric, reason text, expected_event bigint
) RETURNS jsonb LANGUAGE sql SET search_path = '' AS $$
    SELECT v11_payments.write_payment($1,$2,$3,$4,$5,$6,$7,$8)
$$;

CREATE FUNCTION public.v11_resolve_request(request_id uuid, fence boolean)
RETURNS jsonb LANGUAGE sql SET search_path = '' AS $$
    SELECT v11_payments.resolve_request($1,$2)
$$;

REVOKE ALL ON FUNCTION public.v11_resolve_request(uuid,boolean), public.v11_balance(), public.v11_payment_history(date,date,bigint,bigint,integer),
    public.v11_write_payment(uuid,bigint,text,uuid,uuid,numeric,text,bigint)
    FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.v11_resolve_request(uuid,boolean), public.v11_balance(), public.v11_payment_history(date,date,bigint,bigint,integer),
    public.v11_write_payment(uuid,bigint,text,uuid,uuid,numeric,text,bigint) TO authenticated;

COMMIT;
