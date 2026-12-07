-- Synthetic reproduction of the known V1 membership and administrator
-- restrictions. This does not assert that hosted policy expressions match.
CREATE POLICY receipt_fixture_read ON storage.objects FOR SELECT TO authenticated
    USING (bucket_id = 'receipts' AND EXISTS (
        SELECT FROM public.profiles WHERE id = auth.uid()
    ));
CREATE POLICY receipt_fixture_insert ON storage.objects FOR INSERT TO authenticated
    WITH CHECK (bucket_id = 'receipts'
        AND split_part(name, '/', 1) = auth.uid()::text
        AND EXISTS (SELECT FROM public.profiles WHERE id = auth.uid()));
CREATE POLICY receipt_fixture_delete ON storage.objects FOR DELETE TO authenticated
    USING (bucket_id = 'receipts' AND EXISTS (
        SELECT FROM public.profiles WHERE id = auth.uid() AND role = 'admin'
    ));

INSERT INTO storage.buckets(id, name, public, file_size_limit)
VALUES ('receipts', 'receipts', false, 10485760);
