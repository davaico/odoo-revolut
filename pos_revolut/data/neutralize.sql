-- A copied database may still be on the previous addon version. Scrub or
-- revoke live authorities when the corresponding column is already present.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_attribute
         WHERE attrelid = to_regclass('pos_revolut_merchant_credential')
           AND attname = 'secret_key' AND NOT attisdropped
    ) THEN
        UPDATE pos_revolut_merchant_credential
           SET secret_key = NULL
         WHERE environment = 'production';
    END IF;

    IF EXISTS (
        SELECT 1 FROM pg_attribute
         WHERE attrelid = to_regclass('pos_revolut_merchant_credential')
           AND attname = 'revoked' AND NOT attisdropped
    ) THEN
        UPDATE pos_revolut_merchant_credential
           SET revoked = true
         WHERE environment = 'production';
    END IF;
END;
$$;

-- Archive live methods while retaining their terminal and history bindings.
UPDATE pos_payment_method
   SET active = false
 WHERE use_payment_terminal = 'revolut'
   AND revolut_environment = 'production';
