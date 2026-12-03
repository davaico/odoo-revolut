"""Session closure must preserve outstanding native refund settlement."""

from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import requests

from odoo import Command, fields
from odoo.addons.point_of_sale.tests.common import TestPointOfSaleCommon
from odoo.exceptions import AccessError, UserError
from odoo.modules.migration import MigrationManager
from odoo.tests.common import tagged

from .authorization_fixtures import create_legacy_pos_order
from .test_revolut_refund import TestRevolutRefund


@tagged("post_install", "-at_install")
class TestRefundSessionClose(TestPointOfSaleCommon):
    LOCATION_ID = TestRevolutRefund.LOCATION_ID
    TERMINAL_ID = TestRevolutRefund.TERMINAL_ID
    PAYMENT_ID = TestRevolutRefund.PAYMENT_ID
    _operation = TestRevolutRefund._operation
    _order_payload = TestRevolutRefund._order_payload
    _mutation_actor = TestRevolutRefund._mutation_actor
    _rpc_refund = TestRevolutRefund._rpc_refund

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.revolut_method = cls.bank_payment_method.copy({
            "name": "Session close refund test", "payment_method_type": "terminal",
            "use_payment_terminal": "revolut", "revolut_environment": "sandbox",
            "revolut_location_id": cls.LOCATION_ID, "revolut_terminal_id": cls.TERMINAL_ID,
            "revolut_fulfilment_type": "eat_in",
            "revolut_secret_reference": "ODOO_REVOLUT_SECRET_SETTLEMENT_TEST",
        })
        cls.pos_config.write({
            "payment_method_ids": [Command.link(cls.revolut_method.id)],
            "auto_validate_terminal_payment": True,
        })
        cls.pos_config.sudo().write({"revolut_user_ids": [Command.link(cls.env.uid)]})
        cls.product = cls.env["product.product"].create({
            "name": "Session close refund product", "available_in_pos": True,
            "list_price": 12.34, "taxes_id": [Command.clear()],
        })

    def setUp(self):
        super().setUp()
        self.pos_config.open_ui()
        self.session = self.pos_config.current_session_id
        self.session.write({"state": "opened"})
        self.request = self.enterContext(patch(
            "odoo.addons.pos_revolut.models.pos_payment_method.requests.request"
        ))
        original = self._order_payload(str(uuid4()), str(uuid4()))
        self.source = self._operation(
            original["uuid"], original["payment_ids"][0][2]["uuid"],
            financial_snapshot=self.env["pos.revolut.payment.operation"]._normalize_financial_snapshot(original),
        )
        original["payment_ids"][0][2]["transaction_id"] = self.source.revolut_payment_id
        self.env["pos.order"].sync_from_ui([original])
        self.source.invalidate_recordset()
        self.original = self.source.pos_order_id
        self.manager = self._mutation_actor()
        self.payload = self._order_payload(str(uuid4()), str(uuid4()))
        self.payload.update(amount_paid=-12.34, amount_total=-12.34, user_id=self.manager.id)
        self.payload["lines"][0][2].update(
            qty=-1, price_subtotal=-12.34, price_subtotal_incl=-12.34,
            refunded_orderline_id=self.original.lines.id,
        )
        self.payload["payment_ids"][0][2].update(
            amount=-12.34, transaction_id=False, payment_status="waiting",
        )

    def _refund(self, state="pending", *, external=False, amount_minor=1234):
        values = {
            "original_operation_id": self.source.id, "pos_session_id": self.session.id,
            "amount": amount_minor / 100, "amount_minor": amount_minor,
            "currency_id": self.session.currency_id.id, "state": state,
        }
        if external:
            values.update(origin="external", revolut_order_id=str(uuid4()))
        else:
            values.update(
                order_uuid=self.payload["uuid"],
                payment_line_uuid=self.payload["payment_ids"][0][2]["uuid"],
                return_total_minor=1234,
                financial_snapshot=self.env["pos.revolut.payment.operation"]._normalize_financial_snapshot(self.payload),
            )
            if state == "verified":
                values["revolut_order_id"] = str(uuid4())
        return self.env["pos.revolut.refund.operation"].sudo().create(values)

    def _close(self, state="closing_control"):
        return self._rpc_refund(self.manager, "pos.session", "write", [[self.session.id], {"state": state}])

    def _upgrade_refund_ledger(self, installed_version):
        # Let Odoo discover every post-migration between the two releases.
        package = SimpleNamespace(
            name="pos_revolut", state="to upgrade", installed_version=installed_version,
            data={"version": "18.0.1.0.13"},
        )
        self.env.flush_all()
        MigrationManager(self.env.cr, [package]).migrate_module(package, "post")
        self.env.invalidate_all()

    def test_upgrade_waits_for_fresh_evidence_after_malformed_response_and_timeout(self):
        self.registry.enter_test_mode(self.cr)
        self.addCleanup(self.registry.leave_test_mode)
        draft = deepcopy(self.payload)
        draft.update(state="draft", amount_paid=0)
        self._rpc_refund(self.manager, "pos.order", "sync_from_ui", [[draft]])
        refund = self._refund()
        reference = str(uuid4())
        refund.write({"revolut_order_id": reference, "provider_state": "processing"})
        args = [[self.revolut_method.id], refund.id, refund.order_uuid, refund.payment_line_uuid]
        detail = {
            "id": reference, "type": "refund", "related_order_id": self.source.revolut_order_id,
            "amount": refund.amount_minor, "currency": refund.currency_id.name, "state": "processing",
        }
        observe = self.enterContext(patch.object(
            type(self.revolut_method), "_revolut_api_request",
            side_effect=[{**detail, "amount": refund.amount_minor + 1}, requests.Timeout(), detail],
        ))
        cashier = self._mutation_actor(manager=False)
        self.env.flush_all()

        def poll():
            return self._rpc_refund(self.manager, "pos.payment.method", "revolut_poll_refund", args)

        self.assertEqual(poll()["local_outcome"], "unknown")
        interrupted = poll()
        self.assertEqual((interrupted["state"], interrupted["local_outcome"]), ("unresolved", "interrupted"))
        self.env.invalidate_all()
        self.assertEqual(refund.provider_state, "processing")

        self._upgrade_refund_ledger("18.0.1.0.11")
        self.assertFalse(refund._snapshot()["submitted"])
        self.assertTrue(refund.next_reconcile_at)
        self.assertLessEqual(refund.next_reconcile_at, fields.Datetime.now())
        denied = self._rpc_refund(cashier, "pos.session", "close_session_from_ui", [[self.session.id]])
        self.assertFalse(denied["successful"])
        self.assertEqual(self.session.state, "opened")

        self.assertTrue(poll()["submitted"])
        self.env.invalidate_all()
        closed = self._rpc_refund(cashier, "pos.session", "close_session_from_ui", [[self.session.id]])
        self.assertTrue(closed["successful"], closed)
        self.assertTrue(refund.posted_while_processing)
        self.assertEqual(refund.pos_payment_id.transaction_id, reference)
        self.assertEqual([call.args[1:] for call in observe.call_args_list],
                         [("GET", f"/api/orders/{reference}")] * 3)
        self.request.assert_not_called()

    def test_upgrade_rechecks_only_ambiguous_unposted_candidate_refunds(self):
        refund = self._refund()
        reference = str(uuid4())
        later = fields.Datetime.now() + timedelta(days=1)
        refund.write({"provider_state": "processing", "revolut_order_id": reference,
                      "local_outcome": "timed_out", "next_reconcile_at": later})
        # The earlier release never promoted unresolved refunds. Its pending
        # records therefore retain their original authoritative status.
        self._upgrade_refund_ledger("18.0.1.0.11")
        self.assertTrue(refund._snapshot()["submitted"])
        self.assertEqual(refund.next_reconcile_at, later)

        self._upgrade_refund_ledger("18.0.1.0.12")
        self.assertEqual(refund.state, "unresolved")
        self.assertFalse(refund._snapshot()["submitted"])
        self.assertTrue(refund.next_reconcile_at)
        self.assertLessEqual(refund.next_reconcile_at, fields.Datetime.now())
        self.assertEqual(refund.revolut_order_id, reference)

        # A fresh processing response is safe, as is a posted return awaiting settlement.
        refund.write({"state": "pending", "local_outcome": False, "next_reconcile_at": later})
        self._upgrade_refund_ledger("18.0.1.0.12")
        self.assertTrue(refund._snapshot()["submitted"])
        self.assertEqual(refund.next_reconcile_at, later)
        order = self._save_return(refund)
        refund.write({"local_outcome": "interrupted"})
        self._upgrade_refund_ledger("18.0.1.0.12")
        self.assertEqual(refund.state, "pending")
        self.assertTrue(refund.posted_while_processing)
        self.assertEqual(refund.pos_order_id, order)
        self.assertEqual(refund.next_reconcile_at, later)
        self.request.assert_not_called()

    def test_upgrade_preserves_final_and_external_refunds(self):
        external = self._refund(external=True)
        later = fields.Datetime.now() + timedelta(days=1)
        external.write({"provider_state": "processing", "local_outcome": "timed_out",
                        "next_reconcile_at": later})
        refund = self._refund("verified")
        reference = refund.revolut_order_id
        for state, provider_state in (("verified", "completed"), ("failed", "cancelled")):
            with self.subTest(state=state):
                refund.write({"state": state, "provider_state": provider_state, "next_reconcile_at": False})
                self._upgrade_refund_ledger("18.0.1.0.12")
                self.assertEqual(refund.state, state)
                self.assertEqual(refund.revolut_order_id, reference)
                self.assertFalse(refund.next_reconcile_at)
                self.assertEqual(external.state, "pending")
                self.assertEqual(external.next_reconcile_at, later)
        self.request.assert_not_called()

    def test_pending_refund_blocks_public_session_closing(self):
        self._refund()
        with self.assertRaisesRegex(UserError, "refund"):
            self._close()
        self.assertEqual(self.session.state, "opened")
        self.request.assert_not_called()

    def test_uncertain_refund_blocks_both_closing_states(self):
        refund = self._refund()
        for state in ("dispatching", "unresolved"):
            refund.write({"state": state})
            for closing_state in ("closing_control", "closed"):
                with self.subTest(state=state, closing_state=closing_state):
                    with self.assertRaisesRegex(UserError, "refund"):
                        self._close(closing_state)
                    self.assertEqual(self.session.state, "opened")
        self.request.assert_not_called()

    def test_completed_orphan_refund_blocks_session_closing(self):
        self._refund("verified")
        with self.assertRaisesRegex(UserError, "refund"):
            self._close()
        self.assertEqual(self.session.state, "opened")
        self.request.assert_not_called()

    def _save_return(self, refund, *, draft=False):
        payload = deepcopy(self.payload)
        payload["state"] = "draft" if draft else "paid"
        payload["payment_ids"][0][2].update(
            payment_status="done", transaction_id=refund.revolut_order_id,
        )
        saved = self._rpc_refund(self.manager, "pos.order", "sync_from_ui", [[payload]])
        return self.env["pos.order"].browse(next(
            item["id"] for item in saved["pos.order"] if item["uuid"] == payload["uuid"]
        ))

    def test_completed_refund_on_unfinalized_return_blocks_session_closing(self):
        refund = self._refund("verified")
        order = self._save_return(refund, draft=True)
        self.assertEqual(order.state, "draft")
        self.assertEqual(refund.pos_payment_id, order.payment_ids)
        with self.assertRaisesRegex(UserError, "refund"):
            self._close()
        self.assertEqual(self.session.state, "opened")
        self.request.assert_not_called()

    def test_processing_refund_allows_closing_only_after_native_validation(self):
        # A processing response retained by an older installation has no
        # posting marker. Recover it using the same payment and provider ID.
        refund = self._refund()
        refund.write({"provider_state": "processing", "revolut_order_id": str(uuid4())})
        self.assertTrue(refund._snapshot()["submitted"])
        with self.assertRaisesRegex(UserError, "refund"):
            self._close()
        order = self._save_return(refund, draft=True)
        self.assertEqual(order.state, "draft")
        self.assertFalse(refund.posted_while_processing)
        with self.assertRaisesRegex(UserError, "refund"):
            self._close()

        # POS sends deltas for the previously saved return and tender.
        self.payload.update(id=order.id, lines=[], payment_ids=[
            Command.update(order.payment_ids.id, {"uuid": refund.payment_line_uuid}),
        ])
        self.assertEqual(self._save_return(refund), order)
        self.assertTrue(refund.posted_while_processing)
        self.assertEqual(refund.pos_payment_id, order.payment_ids)
        self.assertEqual(refund.state, "pending")
        self.assertFalse(refund.verified_at)
        # Background checks may lose connectivity after native validation.
        refund.write({"state": "unresolved", "local_outcome": "interrupted"})
        closed = self._rpc_refund(self.manager, "pos.session", "close_session_from_ui", [[self.session.id]])
        self.assertTrue(closed["successful"], closed)
        self.assertEqual(self.session.state, "closed")
        self.request.assert_not_called()

    def test_unmatched_processing_evidence_cannot_validate_return(self):
        refund = self._refund()
        provider_id = str(uuid4())
        for state, provider_state, reference in [
            ("pending", "processing", False),
            ("pending", "pending", provider_id),
            ("unresolved", "processing", provider_id),
            ("pending", "cancelled", provider_id),
        ]:
            with self.subTest(state=state, provider_state=provider_state, reference=reference):
                refund.write({"state": state, "provider_state": provider_state, "revolut_order_id": reference})
                self.assertFalse(refund._snapshot()["submitted"])
                with self.assertRaises(UserError):
                    self._save_return(refund)
                with self.assertRaises(UserError):
                    self._close()
        self.request.assert_not_called()

    def test_employee_closes_saved_accepted_return_from_another_user(self):
        draft = deepcopy(self.payload)
        draft.update(state="draft", amount_paid=0)
        self._rpc_refund(self.manager, "pos.order", "sync_from_ui", [[draft]])
        refund = self._refund()
        refund.write({"provider_state": "processing", "revolut_order_id": str(uuid4())})
        employee = self._mutation_actor(manager=False)
        self.assertFalse(employee.has_group("point_of_sale.group_pos_manager"))
        self.pos_config.write({"revolut_user_ids": [Command.unlink(employee.id)]})
        with self.assertRaises(AccessError):
            self._rpc_refund(employee, "pos.session", "get_closing_control_data", [[self.session.id]])
        self.assertFalse(refund.posted_while_processing)
        self.pos_config.write({"revolut_user_ids": [Command.link(employee.id)]})
        self._rpc_refund(employee, "pos.session", "get_closing_control_data", [[self.session.id]])
        self.assertTrue(refund.posted_while_processing)
        self.assertEqual(refund.pos_order_id.state, "paid")
        self.assertEqual(refund.pos_payment_id.transaction_id, refund.revolut_order_id)
        closed = self._rpc_refund(employee, "pos.session", "close_session_from_ui", [[self.session.id]])
        self.assertTrue(closed["successful"], closed)
        self.assertEqual(self.session.state, "closed")
        self.assertEqual(refund.state, "pending")
        self.request.assert_not_called()

    def test_cashier_closes_after_processing_refund_status_times_out(self):
        self.registry.enter_test_mode(self.cr)
        self.addCleanup(self.registry.leave_test_mode)
        draft = deepcopy(self.payload)
        draft.update(state="draft", amount_paid=0)
        self._rpc_refund(self.manager, "pos.order", "sync_from_ui", [[draft]])
        refund = self._refund()
        reference = str(uuid4())
        refund.write({"revolut_order_id": reference, "provider_state": "pending"})
        cashier = self._mutation_actor(manager=False)
        self.assertFalse(cashier.has_group("point_of_sale.group_pos_manager"))
        detail = {
            "id": reference, "type": "refund", "related_order_id": self.source.revolut_order_id,
            "amount": refund.amount_minor, "currency": refund.currency_id.name,
        }
        observe = self.enterContext(patch.object(
            type(self.revolut_method), "_revolut_api_request",
            side_effect=[requests.Timeout(), {**detail, "state": "processing"},
                         requests.Timeout(), {**detail, "state": "cancelled"}],
        ))
        args = [[self.revolut_method.id], refund.id, refund.order_uuid, refund.payment_line_uuid]
        self.env.flush_all()

        def poll():
            snapshot = self._rpc_refund(self.manager, "pos.payment.method", "revolut_poll_refund", args)
            self.env.invalidate_all()
            return snapshot

        # A reference without a confirmed processing response cannot authorize closing.
        self.assertFalse(poll()["submitted"])
        blocked = self._rpc_refund(cashier, "pos.session", "close_session_from_ui", [[self.session.id]])
        self.assertFalse(blocked["successful"])
        self.assertTrue(poll()["submitted"])
        snapshot = poll()
        self.assertTrue(snapshot["submitted"])
        self.assertEqual(snapshot["state"], "pending")
        self.assertEqual(snapshot["local_outcome"], "interrupted")
        self.assertEqual(refund.reconcile_failures, 1)
        self.assertTrue(refund.next_reconcile_at)
        self.assertFalse(refund.verified_at)
        closed = self._rpc_refund(cashier, "pos.session", "close_session_from_ui", [[self.session.id]])
        self.assertTrue(closed["successful"], closed)
        self.assertTrue(refund.posted_while_processing)
        payment = refund.pos_payment_id
        self.assertEqual(payment.transaction_id, reference)

        self.assertEqual(poll()["state"], "failed")
        self.assertEqual(refund.native_completion_label, "Refund settlement failed — manager review required")
        self.assertEqual(refund.pos_payment_id, payment)
        self.assertEqual(self.session.state, "closed")
        self.assertEqual([call.args[1:] for call in observe.call_args_list],
                         [("GET", f"/api/orders/{reference}")] * 4)
        self.request.assert_not_called()

    def test_foreground_timeout_preserves_acceptance_but_cannot_revive_invalid_evidence(self):
        self.registry.enter_test_mode(self.cr)
        self.addCleanup(self.registry.leave_test_mode)
        refund = self._refund()
        refund.write({"provider_state": "processing", "revolut_order_id": str(uuid4())})
        self.env.flush_all()
        args = [[self.revolut_method.id], refund.id, refund.order_uuid, refund.payment_line_uuid]
        marked = self._rpc_refund(self.manager, "pos.payment.method", "revolut_mark_refund_timeout", args)
        self.assertTrue(marked["submitted"])
        with patch.object(type(self.revolut_method), "_revolut_api_request",
                          side_effect=requests.exceptions.JSONDecodeError("Invalid JSON", "", 0)):
            invalid = self._rpc_refund(self.manager, "pos.payment.method", "revolut_poll_refund", args)
        self.assertFalse(invalid["submitted"])
        self.assertEqual(invalid["local_outcome"], "unknown")
        stale = self._rpc_refund(self.manager, "pos.payment.method", "revolut_mark_refund_timeout", args)
        self.assertFalse(stale["submitted"])
        self.assertEqual(stale["state"], "unresolved")
        self.request.assert_not_called()

    def test_employee_closing_leaves_an_unfinished_split_return_in_draft(self):
        draft = deepcopy(self.payload)
        draft.update(state="draft", amount_paid=0)
        draft["payment_ids"][0][2]["amount"] = -6.17
        self._rpc_refund(self.manager, "pos.order", "sync_from_ui", [[draft]])
        refund = self._refund(amount_minor=617)
        refund.write({"provider_state": "processing", "revolut_order_id": str(uuid4())})
        employee = self._mutation_actor(manager=False)
        closed = self._rpc_refund(employee, "pos.session", "close_session_from_ui", [[self.session.id]])
        self.assertFalse(closed["successful"])
        self.assertFalse(refund.posted_while_processing)
        self.assertEqual(self.session.state, "opened")
        self.request.assert_not_called()

    def test_employee_closing_leaves_invoice_without_customer_in_draft(self):
        draft = deepcopy(self.payload)
        draft.update(state="draft", amount_paid=0, to_invoice=True, partner_id=False)
        self._rpc_refund(self.manager, "pos.order", "sync_from_ui", [[draft]])
        refund = self._refund()
        refund.write({"provider_state": "processing", "revolut_order_id": str(uuid4())})
        employee = self._mutation_actor(manager=False)
        closed = self._rpc_refund(employee, "pos.session", "close_session_from_ui", [[self.session.id]])
        self.assertFalse(closed["successful"])
        self.assertFalse(refund.posted_while_processing)
        self.assertEqual(self.session.state, "opened")
        self.request.assert_not_called()

    def test_completed_finalized_refund_allows_session_closing(self):
        refund = self._refund("verified")
        legacy_order = create_legacy_pos_order(self.session)
        self.assertFalse(legacy_order.uuid)
        with self.assertRaisesRegex(UserError, "refund"):
            self._close()
        self.assertEqual(self.session.state, "opened")

        order = self._save_return(refund)
        self.assertEqual(order.state, "paid")
        self.assertEqual(refund.pos_order_id, order)
        self.assertEqual(refund.pos_payment_id, order.payment_ids)
        self._close()
        self.assertEqual(self.session.state, "closing_control")
        self.request.assert_not_called()

    def test_failed_refund_allows_session_closing(self):
        self._refund("failed")
        self._close()
        self.assertEqual(self.session.state, "closing_control")
        self.request.assert_not_called()

    def test_external_refund_requires_no_native_return_for_session_closing(self):
        refund = self._refund(external=True)
        for state in ("pending", "unresolved", "verified"):
            refund.write({"state": state})
            self._close()
            self.assertEqual(self.session.state, "closing_control")
            self.session.write({"state": "opened"})
        self.request.assert_not_called()

    def _rollover_historical_refund(self, amount_minor=1234):
        refund = self._refund("verified", amount_minor=amount_minor)
        historical_session = self.session
        # Emulate an old deployed version that permitted closing an orphan
        # verified refund. The current public close action must reject it.
        self.env.flush_all()
        self.env.cr.execute("UPDATE pos_session SET state = 'closed' WHERE id = %s", [historical_session.id])
        historical_session.invalidate_recordset()
        self.pos_config.open_ui()
        self.session = self.pos_config.current_session_id
        self.session.write({"state": "opened"})
        self.payload["session_id"] = self.session.id
        return refund, historical_session

    def test_historical_refund_on_recovered_draft_blocks_current_session_closing(self):
        refund, historical_session = self._rollover_historical_refund()
        order = self._save_return(refund, draft=True)
        self.assertEqual(order.session_id, self.session)
        self.assertEqual(refund.pos_session_id, historical_session)
        with self.assertRaisesRegex(UserError, "refund"):
            self._close()
        self.assertEqual(self.session.state, "opened")
        self.assertEqual(refund.pos_session_id, historical_session)
        self.request.assert_not_called()

    def test_cashier_can_read_and_close_recovered_card_return_after_rollover(self):
        refund, historical_session = self._rollover_historical_refund()
        self._rpc_refund(self.manager, "pos.revolut.refund.operation", "action_recover_return", [[refund.id]])
        order = refund.pos_order_id
        self.assertEqual(order.session_id, self.session)
        self.assertEqual(order.state, "draft")
        cashier = self._mutation_actor(manager=False)
        lookup = [[refund.payment_method_id.id], order.uuid, refund.payment_line_uuid]
        observed = self._rpc_refund(cashier, "pos.payment.method", "revolut_find_refund", lookup)
        self.assertEqual(observed["order_id"], refund.revolut_order_id)
        self._rpc_refund(cashier, "pos.session", "get_closing_control_data", [[self.session.id]])
        self.assertEqual(order.state, "paid")
        self.assertEqual(refund.pos_payment_id, order.payment_ids)
        self.assertEqual(refund.pos_session_id, historical_session)
        closed = self._rpc_refund(cashier, "pos.session", "close_session_from_ui", [[self.session.id]])
        self.assertTrue(closed["successful"], closed)
        self.assertEqual(self.session.state, "closed")
        self.request.assert_not_called()

    def test_cashier_reads_recovered_split_after_rollover_without_confirming_cash(self):
        TestRevolutRefund._split_original(self)
        self.payload["payment_ids"][0][2]["amount"] = -6.17
        refund, historical_session = self._rollover_historical_refund(amount_minor=617)
        self._rpc_refund(self.manager, "pos.revolut.refund.operation", "action_recover_return", [[refund.id]])
        order = refund.pos_order_id
        self.assertEqual(order.session_id, self.session)
        cashier = self._mutation_actor(manager=False)
        lookup = [[refund.payment_method_id.id], order.uuid, refund.payment_line_uuid]
        observed = self._rpc_refund(cashier, "pos.payment.method", "revolut_find_refund", lookup)
        self.assertEqual(observed["amount_minor"], 617)
        self._rpc_refund(cashier, "pos.session", "get_closing_control_data", [[self.session.id]])
        self.assertEqual(order.state, "draft")
        self.assertEqual(order.payment_ids, refund.pos_payment_id)
        self.assertEqual(refund.pos_session_id, historical_session)
        self.request.assert_not_called()

    def test_historical_refund_on_finalized_return_allows_current_session_closing(self):
        refund, historical_session = self._rollover_historical_refund()
        order = self._save_return(refund)
        self.assertEqual(order.session_id, self.session)
        self.assertEqual(refund.pos_session_id, historical_session)
        self._close()
        self.assertEqual(self.session.state, "closing_control")
        self.assertEqual(refund.pos_session_id, historical_session)
        self.request.assert_not_called()

    def _check_post_close_settlement(self, final_state):
        self.registry.enter_test_mode(self.cr)
        self.addCleanup(self.registry.leave_test_mode)
        now = datetime(1990, 1, 1, 12)
        clock = self.enterContext(patch.object(fields.Datetime, "now", return_value=now))
        refund = self._refund()
        reference = str(uuid4())
        refund.write({"provider_state": "processing", "revolut_order_id": reference,
                      "next_reconcile_at": now})
        order = self._save_return(refund)
        self.assertTrue(refund.posted_while_processing)
        payment = refund.pos_payment_id
        self._close("closed")
        # Isolate the existing-refund job from the separate external discovery job.
        self.enterContext(patch.object(type(refund), "_cron_discover_external_refunds"))
        detail = {
            "id": reference, "type": "refund", "related_order_id": self.source.revolut_order_id,
            "amount": refund.amount_minor, "currency": refund.currency_id.name, "state": "processing",
        }
        observe = self.enterContext(patch.object(
            type(self.revolut_method), "_revolut_api_request", return_value=detail,
        ))
        self.env.flush_all()
        refund._cron_reconcile_refunds(batch_size=1)
        self.env.invalidate_all()
        self.assertEqual(refund.state, "pending")
        self.assertFalse(refund.verified_at)
        self.assertGreater(refund.next_reconcile_at, now)
        self.assertEqual(refund.native_completion_label, "Native return completed — awaiting refund settlement")
        clock.return_value = now + timedelta(days=5)
        detail["state"] = final_state
        refund._cron_reconcile_refunds(batch_size=1)
        self.env.invalidate_all()
        refund._cron_reconcile_refunds(batch_size=1)
        self.assertEqual([call.args[1:] for call in observe.call_args_list],
                         [("GET", f"/api/orders/{reference}")] * 2)
        self.assertEqual(refund.state, "verified" if final_state == "completed" else "failed")
        self.assertEqual(bool(refund.verified_at), final_state == "completed")
        self.assertEqual(refund.provider_state, final_state)
        self.assertFalse(refund.next_reconcile_at)
        self.assertEqual(refund.pos_order_id, order)
        self.assertEqual(refund.pos_payment_id, payment)
        self.assertEqual(refund.revolut_order_id, reference)
        self.assertEqual(order.state, "paid")
        self.assertEqual(self.session.state, "closed")
        order.with_user(self.manager)._check_revolut_order()
        manager_refund = refund.with_user(self.manager)
        self.assertEqual(manager_refund.native_completion_label, "Native return completed"
                         if final_state == "completed" else "Refund settlement failed — manager review required")
        self.request.assert_not_called()

    def test_cron_confirms_posted_return_after_session_close(self):
        self._check_post_close_settlement("completed")

    def test_cron_flags_failed_posted_return_after_session_close(self):
        self._check_post_close_settlement("failed")

    def test_cron_flags_cancelled_posted_return_after_session_close(self):
        self._check_post_close_settlement("cancelled")
