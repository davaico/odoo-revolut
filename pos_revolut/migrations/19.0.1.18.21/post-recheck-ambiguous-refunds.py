def migrate(cr, version):
    # The previous candidate promoted some unresolved rows without a provider
    # read. Its promoted rows look identical to genuine pending rows after a
    # timeout. Recheck both before allowing an unposted return to close.
    states = ("unresolved", "pending") if version == "19.0.1.18.20" else ("unresolved",)
    cr.execute("""
        UPDATE pos_revolut_refund_operation
           SET state = 'unresolved',
               next_reconcile_at = LEAST(next_reconcile_at, NOW() AT TIME ZONE 'UTC')
         WHERE state IN %s
           AND origin = 'odoo'
           AND posted_while_processing IS NOT TRUE
           AND provider_state = 'processing'
           AND NULLIF(revolut_order_id, '') IS NOT NULL
           AND local_outcome IN ('interrupted', 'timed_out')
    """, [states])
