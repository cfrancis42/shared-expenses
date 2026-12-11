BEGIN;

-- safeupdate is preloaded for the API role. Target the state table's
-- sole permitted primary key without changing its revision/locking behavior.
-- CREATE OR REPLACE preserves the existing owners, grants and trigger binding.

CREATE OR REPLACE FUNCTION v11_payments.purchase_write()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    UPDATE v11_payments.state SET revision = revision + 1
    WHERE singleton;
    RETURN NULL;
END
$$;

CREATE OR REPLACE FUNCTION v11_payments.resolve_request(request_id uuid, fence boolean)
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
    UPDATE v11_payments.state SET revision = revision + 1
    WHERE singleton;
    RETURN jsonb_build_object('status', 'fenced');
END
$$;

CREATE OR REPLACE FUNCTION v11_payments.write_payment(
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
    UPDATE v11_payments.state SET revision = revision + 1
    WHERE singleton RETURNING * INTO s;
    RETURN v11_payments.snapshot(s) || jsonb_build_object('payment_id', target_id);
END
$$;

COMMIT;
