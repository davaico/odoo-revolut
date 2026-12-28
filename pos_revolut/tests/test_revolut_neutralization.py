"""Verify Revolut cleanup through Odoo's whole-database neutralization."""

from uuid import uuid4

from odoo import Command
from odoo.modules.neutralize import get_installed_modules, neutralize_database
from odoo.tests.common import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestRevolutNeutralization(TransactionCase):
    def _authority_and_method(self, company, environment, source):
        authority = self.env["pos.revolut.merchant.credential"].create({
            "company_id": company.id,
            "environment": environment,
            "secret_reference": f"ODOO_REVOLUT_SECRET_COPY_{uuid4().hex.upper()}",
            "source": source,
            "secret_key_input": "synthetic-copy-fixture-key" if source == "database" else False,
        })
        method = self.env["pos.payment.method"].create({
            "name": "Revolut copy fixture",
            "company_id": company.id,
            "payment_method_type": "terminal",
            "use_payment_terminal": "revolut",
            "revolut_environment": environment,
            "revolut_location_id": str(uuid4()),
            "revolut_terminal_id": str(uuid4()),
            "revolut_secret_reference": authority.secret_reference,
            "revolut_fulfilment_type": "eat_in",
        })
        return authority, method

    def _reconciliation_crons(self):
        return (
            self.env.ref("pos_revolut.ir_cron_reconcile_payments")
            | self.env.ref("pos_revolut.ir_cron_reconcile_refunds")
        )

    def _neutralize(self):
        self.env.flush_all()
        self.assertIn("pos_revolut", get_installed_modules(self.cr))
        neutralize_database(self.cr)
        self.env.invalidate_all(flush=False)
        self.env.registry.clear_cache()
        self.assertTrue(self.env["ir.config_parameter"].sudo().get_param("database.is_neutralized"))

    def test_copy_scrubs_live_credentials_and_preserves_sandbox_and_history(self):
        company = self.env.company
        other = self.env["res.company"].create({"name": "Revolut copy fixture company"})
        authority, method = self._authority_and_method(company, "production", "database")
        other_authority, other_method = self._authority_and_method(other, "production", "database")
        env_authority, env_method = self._authority_and_method(company, "production", "environment")
        sandbox, sandbox_method = self._authority_and_method(company, "sandbox", "database")
        authorities = authority | other_authority | env_authority
        methods = method | other_method | env_method
        crons = self._reconciliation_crons()
        crons.write({"active": True})

        config = self.env["pos.config"].create({
            "name": "Revolut copy fixture register",
            "payment_method_ids": [Command.link(method.id)],
        })
        session = self.env["pos.session"].create({"config_id": config.id, "state": "opened"})
        operation = self.env["pos.revolut.payment.operation"].create({
            "payment_method_id": method.id, "company_id": company.id,
            "pos_config_id": config.id, "pos_session_id": session.id,
            "order_uuid": str(uuid4()), "payment_line_uuid": str(uuid4()),
            "amount": 1.0, "amount_minor": 10 ** session.currency_id.decimal_places,
            "currency_id": session.currency_id.id, "currency_code": session.currency_id.name,
            "environment": "production", "location_id": method.revolut_location_id,
            "terminal_id": method.revolut_terminal_id, "fulfilment_type": "eat_in",
            "secret_reference": authority.secret_reference, "state": "unresolved",
            "revolut_order_id": str(uuid4()), "revolut_payment_intent_id": str(uuid4()),
        })
        self.assertEqual(operation.credential_id, authority)
        history_fields = [
            "credential_id", "secret_reference", "state", "revolut_order_id", "revolut_payment_intent_id",
        ]
        history = operation.read(history_fields, load=None)
        method_fields = ["use_payment_terminal", "revolut_terminal_id", "revolut_secret_reference"]
        method_bindings = methods.read(method_fields, load=None)
        self.assertTrue(all((authority | other_authority).sudo().mapped("secret_key")))
        self.assertTrue(all(methods.mapped("active")))

        for _ in range(2):
            self._neutralize()
            self.assertFalse(any(authorities.sudo().mapped("secret_key")))
            self.assertTrue(all(authorities.mapped("revoked")))
            self.assertFalse(any(methods.mapped("active")))
            self.assertFalse(any(crons.mapped("active")))
            self.assertEqual(methods.read(method_fields, load=None), method_bindings)
            self.assertEqual(operation.read(history_fields, load=None), history)
            self.assertEqual(sandbox._resolve_secret(), "synthetic-copy-fixture-key")
            self.assertTrue(sandbox_method.active)

    def test_copy_before_credential_schema_upgrade(self):
        _, method = self._authority_and_method(self.env.company, "production", "environment")
        crons = self._reconciliation_crons()
        crons.write({"active": True})
        self.env.flush_all()
        # Shadow only the authority table so the framework runs the candidate
        # SQL against the previous authority schema.
        self.cr.execute("""
            CREATE TEMP TABLE pos_revolut_merchant_credential (environment varchar) ON COMMIT DROP
        """)
        self._neutralize()
        self.cr.execute("DROP TABLE pg_temp.pos_revolut_merchant_credential")
        self.assertFalse(method.active)
        self.assertFalse(any(crons.mapped("active")))
