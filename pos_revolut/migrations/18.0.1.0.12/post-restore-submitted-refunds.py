def migrate(cr, version):
    # Older pollers kept the validated provider state and reference when a status
    # read was interrupted. Restore only those accepted Odoo-origin refunds.
    cr.execute("""
        UPDATE pos_revolut_refund_operation
           SET state = 'pending'
         WHERE origin = 'odoo'
           AND state = 'unresolved'
           AND provider_state = 'processing'
           AND COALESCE(revolut_order_id, '') <> ''
           AND local_outcome IN ('interrupted', 'timed_out')
    """)
