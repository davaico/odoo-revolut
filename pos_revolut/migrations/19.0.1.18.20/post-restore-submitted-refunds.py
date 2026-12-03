def migrate(cr, version):
    # Older pollers kept the authenticated provider state and reference when a
    # local timeout replaced the financial state. Keep the retry schedule.
    cr.execute("""
        UPDATE pos_revolut_refund_operation
           SET state = 'pending'
         WHERE origin = 'odoo' AND state = 'unresolved'
           AND provider_state = 'processing'
           AND NULLIF(revolut_order_id, '') IS NOT NULL
           AND local_outcome IN ('interrupted', 'timed_out')
    """)
