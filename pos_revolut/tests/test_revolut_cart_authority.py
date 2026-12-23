import os
from contextlib import contextmanager
from unittest.mock import Mock, patch
from uuid import uuid4

from odoo import Command, fields
from odoo.addons.point_of_sale.tests.common import TestPointOfSaleCommon
from odoo.exceptions import AccessError, UserError
from datetime import timedelta
from psycopg2 import IntegrityError
from odoo.tests.common import new_test_user

from .test_revolut_terminal_tip import TerminalTipFixtures
from odoo.tests.common import tagged


@contextmanager
def rollback_fixture(env):
    """Keep each deliberately inconsistent legacy row in its own savepoint."""
    class FixtureComplete(Exception):
        pass

    try:
        with env.cr.savepoint():
            yield
            raise FixtureComplete()
    except FixtureComplete:
        pass


@tagged('post_install', '-at_install')
class TestRevolutCartAuthority(TerminalTipFixtures, TestPointOfSaleCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.pos_config.sudo().write({"revolut_user_ids": [Command.link(cls.env.uid)]})
        cls.method = cls.bank_payment_method.copy({
            'name': 'Authorized Revolut', 'payment_method_type': 'terminal',
            'use_payment_terminal': 'revolut', 'revolut_environment': 'sandbox',
            'revolut_location_id': str(uuid4()), 'revolut_terminal_id': str(uuid4()),
            'revolut_secret_reference': 'ODOO_REVOLUT_SECRET_AUTHORITY_TEST',
            'revolut_fulfilment_type': 'eat_in',
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Authorized basket', 'available_in_pos': True,
            'list_price': 100, 'taxes_id': [Command.clear()],
        })
        cls.tip = cls.env['product.product'].create({
            'name': 'Terminal tip', 'list_price': 0, 'taxes_id': [Command.clear()],
        })
        cls.pos_config.write({
            'payment_method_ids': [Command.link(cls.method.id)],
            'auto_validate_terminal_payment': True, 'tip_product_id': cls.tip.id,
        })

    def setUp(self):
        super().setUp()
        self.registry.enter_test_mode(self.cr)
        self.addCleanup(self.registry.leave_test_mode)
        self.pos_config.open_ui()
        self.session = self.pos_config.current_session_id
        self.session.write({'state': 'opened'})
        self.order = self.env['pos.order'].create({
            'session_id': self.session.id, 'uuid': str(uuid4()),
            'amount_total': 100, 'amount_tax': 0, 'amount_paid': 0, 'amount_return': 0,
            'pricelist_id': self.pos_config.pricelist_id.id,
            'lines': [Command.create({'uuid': str(uuid4()), 'product_id': self.product.id, 'qty': 1,
                'price_unit': 100, 'price_subtotal': 100, 'price_subtotal_incl': 100,
                'tax_ids': [Command.clear()]})],
        })
        self.line_uuid = str(uuid4())
        self.secret = self.enterContext(patch.dict(os.environ, {
            'ODOO_REVOLUT_SECRET_AUTHORITY_TEST': 'test-only',
        }))
        self.request = self.enterContext(patch(
            'odoo.addons.pos_revolut.models.pos_payment_method.requests.request',
            side_effect=AssertionError('Rejected authority must never call provider'),
        ))

    def prepare(self, amount=100, version=0, uuid=None):
        return self.env['pos.order'].revolut_prepare_payment(
            self.order.id, self.order.uuid, version,
            [{'uuid': uuid or self.line_uuid, 'payment_method_id': self.method.id, 'amount': amount}],
        )

    def _loyalty_percentage_line(self, taxes, applicability='order'):
        if 'reward_id' not in self.env['pos.order.line']._fields:
            self.skipTest('Requires native pos_loyalty')
        programs = self.env['loyalty.program']
        program = programs.browse(programs.create_from_template('loyalty')['res_id'])
        program.write({'pos_ok': True, 'company_id': self.company.id,
                       'pos_config_ids': [Command.set(self.pos_config.ids)]})
        reward = program.reward_ids.ensure_one()
        reward.write({'discount_mode': 'percent', 'discount': 10, 'required_points': 10,
                      'discount_applicability': applicability})
        card = self.env['loyalty.card'].create({'program_id': program.id, 'points': 10})
        line = self.env['pos.order.line'].create({
            'order_id': self.order.id, 'uuid': str(uuid4()), 'product_id': reward.discount_line_product_id.id,
            'qty': 1, 'price_unit': -10, 'price_type': 'manual', 'tax_ids': [Command.set(taxes.ids)],
            'price_subtotal': -10, 'price_subtotal_incl': -10,
            'is_reward_line': True, 'reward_id': reward.id, 'coupon_id': card.id,
            'points_cost': 10, 'reward_identifier_code': str(uuid4()),
        })
        line.write(line._compute_amount_line_all())
        return line

    def test_loyalty_reward_must_be_reapplied_after_merchandise_reprices(self):
        goods = self.order.lines
        reward = self._loyalty_percentage_line(self.env['account.tax'])
        self.order.amount_total = 90
        self.env.flush_all()
        stale = self.prepare(amount=90)
        self.assertEqual(stale['status'], 'prepared')
        self.product.list_price = 120
        self.env.flush_all()

        self.assertFalse(self.start(stale, amount=90)['dispatched'])
        with self.assertRaisesRegex(UserError, 'reapply the loyalty discount'), self.env.cr.savepoint():
            self.prepare(amount=90)
        self.request.assert_not_called()
        self.assertEqual(goods.price_unit, 100)
        self.assertEqual(reward.price_unit, -10)

        # A native POS which has reloaded the catalogue and reapplied the
        # reward saves this new merchandise price and discount.
        goods.write({'price_unit': 120, 'price_subtotal': 120, 'price_subtotal_incl': 120})
        reward.write({'price_unit': -12, 'price_subtotal': -12, 'price_subtotal_incl': -12})
        self.order.amount_total = 108
        self.env.flush_all()
        prepared = self.prepare(amount=108)
        self.assertEqual(prepared['status'], 'prepared')
        self.assertEqual(prepared['canonical']['total_minor'], 10800)
        self.provider(base=10800)
        self.assertEqual(self.poll(self.start(prepared, amount=108))['state'], 'verified')
        self.assertEqual(self.order.amount_paid, 108)

    def test_native_item_discounts_keep_fixed_tax(self):
        tax = self.env['account.tax'].create({'name': 'Fixed packaging levy', 'amount': 5,
                                             'amount_type': 'fixed', 'type_tax_use': 'sale'})
        self.product.taxes_id = tax
        self.order.lines.write({'tax_ids': [Command.set(tax.ids)], 'price_subtotal_incl': 105})
        line = self._loyalty_percentage_line(tax, applicability='cheapest')
        self.order.amount_total = 105 + line.price_subtotal_incl
        self.env.flush_all()
        prepared = self.prepare(amount=self.order.amount_total)
        self.assertEqual(prepared['status'], 'prepared')
        self.assertEqual(prepared['canonical']['total_minor'], 9000)
        self.assertEqual(line.tax_ids, tax)
        line.reward_id.write({'discount_applicability': 'specific',
                              'discount_product_ids': [Command.link(self.product.id)]})
        self.env.flush_all()
        prepared = self.prepare(amount=self.order.amount_total)
        self.assertEqual(prepared['status'], 'prepared')
        self.assertEqual(prepared['canonical']['total_minor'], 9000)

    def test_loyalty_discount_and_gift_card_reduce_revolut_dispatch(self):
        if 'reward_id' not in self.env['pos.order.line']._fields:
            self.skipTest('Requires native pos_loyalty')
        attribute = self.env['product.attribute'].create({'name': 'Website theme', 'create_variant': 'no_variant'})
        value = self.env['product.attribute.value'].create({'name': 'Theme A', 'attribute_id': attribute.id})
        self.product.product_tmpl_id.with_context(create_product_product=True).write({'attribute_line_ids': [Command.create({
            'attribute_id': attribute.id, 'value_ids': [Command.link(value.id)],
        })]})
        tax = self.env['account.tax'].create({'name': 'Merchandise VAT', 'amount': 10, 'type_tax_use': 'sale'})
        self.product.taxes_id = tax
        self.order.lines.write({'tax_ids': [Command.set(tax.ids)], 'price_subtotal_incl': 110})
        # Native POS applies the discount with the merchandise tax and redeems
        # the card at face value using its tax-free reward product.
        for program_type, price, taxes, cost in (
            ('loyalty', -10, tax, 10), ('gift_card', -25, self.env['account.tax'], 25),
        ):
            programs = self.env['loyalty.program']
            program = programs.browse(programs.create_from_template(program_type)['res_id'])
            program.write({'pos_ok': True, 'company_id': self.company.id,
                           'pos_config_ids': [Command.set(self.pos_config.ids)]})
            reward = program.reward_ids.ensure_one()
            if program_type == 'loyalty':
                reward.write({'discount_mode': 'percent', 'discount': 10, 'required_points': 10})
            card = self.env['loyalty.card'].create({'program_id': program.id, 'points': cost})
            self.order.write({'lines': [Command.create({
                'uuid': str(uuid4()), 'product_id': reward.discount_line_product_id.id,
                'qty': 1, 'price_unit': price, 'price_type': 'manual',
                'price_subtotal': price, 'price_subtotal_incl': price - bool(taxes),
                'tax_ids': [Command.set(taxes.ids)], 'is_reward_line': True,
                'reward_id': reward.id, 'coupon_id': card.id, 'points_cost': cost,
                'reward_identifier_code': str(uuid4()),
            })]})
        self.order.amount_total = 74
        card.points = 24
        self.env.flush_all()
        with self.assertRaisesRegex(UserError, 'amount exceeds the available redemption'), self.env.cr.savepoint():
            self.prepare(amount=74)
        self.request.assert_not_called()
        card.points = 25
        self.env.flush_all()
        prepared = self.prepare(amount=74)
        self.assertEqual(prepared['status'], 'prepared')
        self.assertEqual(prepared['canonical']['total_minor'], 7400)
        self.provider(base=7400)
        started = self.start(prepared, amount=74)
        self.assertTrue(started['operation_id'])
        posts = [call for call in self.request.call_args_list if call.args[0] == 'POST']
        self.assertEqual([call.kwargs['json']['amount'] for call in posts], [7400, 7400])
        self.assertEqual(posts[0].kwargs['json']['currency'], self.order.currency_id.name)
        gift_line = self.order.lines.filtered(lambda line: line.coupon_id == card)
        with self.assertRaisesRegex(UserError, 'authorized base cart'), self.env.cr.savepoint():
            gift_line.points_cost = 24
        self.assertEqual(self.poll(started)['state'], 'verified')
        self.assertEqual(self.order.amount_paid, 74)

    def test_saved_preparation_failure_can_recover_original_tender_without_dispatch(self):
        payment = self.env['pos.payment'].create({'pos_order_id': self.order.id,
            'uuid': self.line_uuid, 'payment_method_id': self.method.id,
            'amount': 100, 'payment_status': 'waiting'})
        tip = self.pos_config.tip_product_id
        self.pos_config.tip_product_id = False
        with self.assertRaises(UserError):
            self.prepare()
        self.pos_config.tip_product_id = tip
        self.env.invalidate_all()
        recovered = self.env['pos.order'].revolut_recover_unstarted_payment(
            self.order.id, self.order.uuid, self.line_uuid, self.method.id,
            100, self.order.currency_id.id)
        self.assertEqual(recovered['recovery_status'], 'unstarted')
        self.assertEqual(recovered['payment_id'], payment.id)
        self.assertFalse(recovered['dispatched'])
        self.request.assert_not_called()
        self.assertFalse(self.env['pos.revolut.payment.operation'].sudo().search([
            ('order_uuid', '=', self.order.uuid)]))

    def start(self, authorization=None, amount=100, uuid=None):
        authorization = authorization or {}
        return self.method.revolut_start_payment(
            self.session.id, self.order.uuid, uuid or self.line_uuid, amount,
            self.order.currency_id.id, False, False,
            authorization.get('authorization_id'), authorization.get('cart_version'),
            authorization.get('tender_revision'),
        )

    def saved_tender(self, amount=100, uuid=None):
        return self.env['pos.payment'].create({'pos_order_id': self.order.id,
            'uuid': uuid or self.line_uuid, 'payment_method_id': self.method.id,
            'amount': amount, 'payment_status': 'waiting'})

    def recover(self, amount=100, uuid=None, **overrides):
        values = {'order_id': self.order.id, 'uuid': self.order.uuid,
            'payment_line_uuid': uuid or self.line_uuid, 'payment_method_id': self.method.id,
            'amount': amount, 'currency_id': self.order.currency_id.id, **overrides}
        return self.env['pos.order'].revolut_recover_unstarted_payment(**values)

    def prepare_recovered(self, recovery, amount=100, uuid=None):
        return self.env['pos.order'].revolut_prepare_payment(self.order.id, self.order.uuid, 0,
            [self.slot(uuid or self.line_uuid, amount)], recovery['recovery_revision'])

    def test_recovery_fences_delayed_prepare_and_start_and_resume_uses_same_tender(self):
        payment = self.saved_tender()
        old = self.prepare()
        recovered = self.recover()
        with self.assertRaises(UserError):
            self.prepare()
        self.assertFalse(self.start(old)['dispatched'])
        self.request.assert_not_called()
        fresh = self.prepare_recovered(recovered)
        self.provider()
        started = self.start(fresh)
        duplicate = self.start(fresh)
        self.assertEqual(started['operation_id'], duplicate['operation_id'])
        self.assertEqual(self.order.payment_ids.ids, [payment.id])
        self.assert_no_financial_post(2)
        guarded = self.recover()
        self.assertEqual(guarded['recovery_status'], 'existing_operation')
        self.assertEqual(guarded['operation_id'], started['operation_id'])
        self.assert_no_financial_post(2)

    def test_recovery_retirement_blocks_stale_start_and_tender_recreation(self):
        payment = self.saved_tender()
        old = self.prepare()
        recovered = self.recover()
        fresh = self.prepare_recovered(recovered)
        payment.unlink()
        for authority in (old, fresh):
            self.assertFalse(self.start(authority)['dispatched'])
        with self.assertRaises(UserError), self.env.cr.savepoint():
            self.saved_tender()
        checkout = self.env['pos.order'].revolut_checkout_state(self.order.id, self.order.uuid)
        with self.assertRaises(UserError):
            self.prepare_recovered({'recovery_revision': checkout['recovery_revision']})
        self.request.assert_not_called()

    def test_native_removal_of_pre_fix_tender_fences_delayed_preparation(self):
        payment = self.saved_tender()
        payment.unlink()
        with self.assertRaises(UserError):
            self.prepare()
        state = self.env['pos.order'].revolut_checkout_state(self.order.id, self.order.uuid)
        self.assertEqual(state['recovered_tenders'][self.line_uuid]['state'], 'retired')
        with self.assertRaises(UserError):
            self.prepare_recovered({'recovery_revision': state['recovery_revision']})
        self.request.assert_not_called()

    def test_zero_native_removal_of_pre_fix_tender_retires_delayed_admission(self):
        payment = self.saved_tender()
        payment.amount = 0
        payment.unlink()
        with self.assertRaises(UserError):
            self.prepare()
        state = self.env['pos.order'].revolut_checkout_state(self.order.id, self.order.uuid)
        self.assertEqual(state['recovered_tenders'][self.line_uuid]['state'], 'retired')
        with self.assertRaises(UserError):
            self.prepare_recovered({'recovery_revision': state['recovery_revision']})
        self.request.assert_not_called()

    def test_atomic_recovery_removal_is_durable_and_retry_does_not_dispatch(self):
        payment = self.saved_tender()
        self.prepare()
        args = (self.order.id, self.order.uuid, self.line_uuid, self.method.id, 100, self.order.currency_id.id)
        retired = self.env['pos.order'].revolut_remove_unstarted_payment(*args)
        self.assertEqual(retired['recovery_status'], 'retired')
        self.assertEqual(retired['payment_id'], payment.id)
        self.env.invalidate_all()
        self.assertFalse(payment.exists())
        duplicate = self.env['pos.order'].revolut_remove_unstarted_payment(*args)
        self.assertEqual(duplicate, retired)
        # A lost removal response can be recovered by the ordinary status
        # action without resurrecting either the native tender or admission.
        self.assertEqual(self.env['pos.order'].revolut_recover_unstarted_payment(*args), retired)
        self.request.assert_not_called()

    def test_saved_zero_tender_can_be_retired_without_becoming_resumable(self):
        payment = self.saved_tender()
        payment.amount = 0
        args = (self.order.id, self.order.uuid, self.line_uuid, self.method.id, 0, self.order.currency_id.id)
        retired = self.env['pos.order'].revolut_remove_unstarted_payment(*args)
        self.assertEqual(retired['recovery_status'], 'retired')
        self.assertEqual(self.env['pos.order'].revolut_remove_unstarted_payment(*args), retired)
        self.env.invalidate_all()
        self.assertFalse(payment.exists())
        self.request.assert_not_called()

    def test_retry_safe_removal_is_idempotent_and_retains_original_attempt(self):
        payment = self.saved_tender()
        authority = self.prepare()
        unavailable = Mock(status_code=200)
        unavailable.json.return_value = {'terminals': []}
        self.request.side_effect = None
        self.request.return_value = unavailable
        failed = self.start(authority)
        self.env.invalidate_all()
        operation = self.env['pos.revolut.payment.operation'].browse(failed['operation_id'])
        fields = ['state', 'order_uuid', 'payment_line_uuid', 'amount_minor',
                  'revolut_order_id', 'revolut_payment_intent_id', 'revolut_payment_id']
        original = operation.read(fields)
        calls = len(self.request.call_args_list)
        args = (self.order.id, self.order.uuid, self.line_uuid, self.method.id, 100, self.order.currency_id.id)
        retired = self.env['pos.order'].revolut_remove_unstarted_payment(*args)
        self.assertEqual(retired['recovery_status'], 'retired')
        self.assertEqual(retired['payment_id'], payment.id)
        duplicate = self.env['pos.order'].revolut_remove_unstarted_payment(*args)
        self.assertEqual(duplicate, retired)
        self.env.invalidate_all()
        self.assertFalse(payment.exists())
        self.assertEqual(operation.read(fields), original)
        self.assertEqual(len(self.request.call_args_list), calls)
        self.assert_no_financial_post(0)

    def test_removal_of_pending_attempt_returns_history_without_retiring_tender(self):
        payment = self.saved_tender()
        authority = self.prepare()
        self.provider()
        pending = self.start(authority)
        calls = len(self.request.call_args_list)
        result = self.env['pos.order'].revolut_remove_unstarted_payment(
            self.order.id, self.order.uuid, self.line_uuid, self.method.id, 100, self.order.currency_id.id)
        self.assertEqual(result['recovery_status'], 'existing_operation')
        self.assertEqual(result['operation_id'], pending['operation_id'])
        self.env.invalidate_all()
        self.assertTrue(payment.exists())
        self.assertEqual(len(self.request.call_args_list), calls)
        self.assert_no_financial_post(2)

    def test_recovery_cannot_bypass_restricted_price_manager_approval(self):
        self.pos_config.restrict_price_control = True
        self.order.lines.write({'price_unit': 90, 'price_subtotal': 90, 'price_subtotal_incl': 90})
        self.order.amount_total = 90
        self.saved_tender(90)
        recovered = self.recover(90)
        authority = self.prepare_recovered(recovered, 90)
        self.assertEqual(authority['status'], 'approval_required')
        self.assertFalse(self.start(authority, 90)['dispatched'])
        self.request.assert_not_called()
        approved = self.env['pos.order'].revolut_approve_cart(self.order.id, self.order.uuid, authority['cart_version'])
        self.provider(base=9000)
        started = self.start(approved, 90)
        self.assertTrue(started['operation_id'])
        self.assert_no_financial_post(2)

    def test_recovery_identity_refs_duplicate_and_closed_session_fail_closed(self):
        payment = self.saved_tender()
        for overrides in ({'amount': 99}, {'uuid': str(uuid4())}, {'payment_method_id': self.bank_payment_method.id},
                          {'currency_id': -1}, {'payment_line_uuid': str(uuid4())}, {'order_id': True}):
            with self.subTest(overrides=overrides), self.assertRaises(UserError):
                self.recover(**overrides)
        # Roll back the test reference together with the expected recovery
        # rejection; native financial evidence may not be erased afterwards.
        with self.assertRaises(UserError), self.env.cr.savepoint():
            payment.transaction_id = 'unknown-provider-reference'
            self.recover()
        # The native UUID constraint rejects duplicates before recovery, rather
        # than allowing the browser to manufacture ambiguous saved identities.
        with self.assertRaises(IntegrityError), self.env.cr.savepoint():
            self.saved_tender()
        self.session.state = 'closing_control'
        with self.assertRaises(UserError):
            self.recover()
        self.request.assert_not_called()

    def test_recovery_rejects_ungranted_user_and_foreign_company_context(self):
        self.saved_tender()
        denied = new_test_user(self.env, login='unstarted_recovery_ungranted',
            groups='base.group_user,point_of_sale.group_pos_user',
            company_id=self.order.company_id.id,
            company_ids=[Command.set([self.order.company_id.id])])
        args = (self.order.id, self.order.uuid, self.line_uuid, self.method.id, 100, self.order.currency_id.id)
        with self.assertRaises(AccessError):
            self.env['pos.order'].with_user(denied).revolut_recover_unstarted_payment(*args)
        foreign = self.env['res.company'].create({'name': 'Foreign recovery authority'})
        with self.assertRaises(AccessError):
            self.env['pos.order'].with_context(allowed_company_ids=[foreign.id]).revolut_recover_unstarted_payment(*args)
        self.request.assert_not_called()

    def test_recovery_authority_cannot_be_forged_through_native_writes(self):
        self.saved_tender()
        for values in ({'revolut_recovery_revision': 20}, {'revolut_recovered_tenders': {self.line_uuid: {'state': 'unstarted'}}}):
            with self.subTest(values=values), self.assertRaises(AccessError):
                self.order.with_context(revolut_authority_cursor=True).write(values)
            with self.subTest(create=values), self.assertRaises(AccessError):
                self.env['pos.order'].create({'session_id': self.session.id, 'amount_total': 100,
                    'amount_tax': 0, 'amount_paid': 0, 'amount_return': 0, **values})
        self.request.assert_not_called()

    def test_recovered_native_identity_cannot_be_reassigned_but_unstarted_cart_can_be_edited(self):
        payment = self.saved_tender()
        self.recover()
        with self.assertRaises(UserError), self.env.cr.savepoint():
            self.order.write({'uuid': str(uuid4())})
        with self.assertRaises(UserError), self.env.cr.savepoint():
            payment.write({'uuid': str(uuid4())})
        # No financial exposure has been created; normal cart corrections still
        # remain possible and require current preparation before a charge.
        self.order.lines.write({'qty': 2})
        self.assertEqual(self.order.lines.qty, 2)
        self.request.assert_not_called()

    def test_pre_fix_saved_revolut_tender_identity_cannot_be_reassigned(self):
        payment = self.saved_tender()
        other_order = self.env['pos.order'].create({'session_id': self.session.id, 'uuid': str(uuid4()),
            'amount_total': 100, 'amount_tax': 0, 'amount_paid': 0, 'amount_return': 0})
        for values in ({'uuid': str(uuid4())}, {'pos_order_id': other_order.id},
                       {'payment_method_id': self.bank_payment_method.id}):
            with self.subTest(values=values), self.assertRaises(UserError), self.env.cr.savepoint():
                payment.write(values)
        self.assertEqual(payment.uuid, self.line_uuid)
        self.assertEqual(payment.pos_order_id, self.order)
        self.assertEqual(payment.payment_method_id, self.method)
        payment.amount = 90
        self.assertEqual(payment.amount, 90)
        payment.amount = 0
        for values in ({'uuid': str(uuid4())}, {'pos_order_id': other_order.id},
                       {'payment_method_id': self.bank_payment_method.id}):
            with self.subTest(zero_amount=values), self.assertRaises(UserError), self.env.cr.savepoint():
                payment.write(values)
        with self.assertRaises(UserError), self.env.cr.savepoint():
            self.order.write({'uuid': str(uuid4())})
        payment.amount = 90
        self.assertEqual(payment.amount, 90)
        self.request.assert_not_called()

    def test_pre_fix_saved_revolut_checkout_ownership_cannot_be_reassigned(self):
        self.saved_tender()
        with self.assertRaises(UserError), self.env.cr.savepoint():
            self.order.write({'uuid': str(uuid4())})
        self.order.lines.write({'qty': 2})
        self.assertEqual(self.order.lines.qty, 2)
        self.request.assert_not_called()

    def test_unbound_revolut_financial_references_cannot_be_erased_to_unlock_recovery(self):
        from ..models.cart_authorization import _authority_mutation
        for name in ('transaction_id', 'payment_ref_no', 'revolut_order_id', 'revolut_payment_intent_id'):
            with self.subTest(reference=name), rollback_fixture(self.env):
                uuid = str(uuid4())
                payment = self.saved_tender(uuid=uuid)
                # Trusted fixture setup represents retained legacy rows that
                # native RPC clients cannot newly manufacture.
                with _authority_mutation(self.env):
                    payment.write({name: 'retained-provider-reference'})
                with self.assertRaises(UserError), self.env.cr.savepoint():
                    payment.write({name: False})
                with self.assertRaises(UserError), self.env.cr.savepoint():
                    payment.write({name: 'replaced-provider-reference'})
                with self.assertRaises(UserError), self.env.cr.savepoint():
                    self.order.write({'payment_ids': [Command.update(payment.id, {name: False})]})
                with self.assertRaises(UserError):
                    self.recover(uuid=uuid)
                self.assertEqual(payment[name], 'retained-provider-reference')
        self.request.assert_not_called()

    def test_native_removal_preserves_unknown_revolut_tender_statuses(self):
        from ..models.cart_authorization import _authority_mutation
        for status in ('done', 'waitingCancel'):
            with self.subTest(status=status), rollback_fixture(self.env):
                payment = self.saved_tender(uuid=str(uuid4()))
                with _authority_mutation(self.env):
                    payment.payment_status = status
                with self.assertRaises(UserError), self.env.cr.savepoint():
                    payment.unlink()
                self.assertTrue(payment.exists())
                self.assertEqual(payment.payment_status, status)
        self.request.assert_not_called()

    def test_saved_waiting_revolut_status_cannot_be_cleared_to_reassign_identity(self):
        payment = self.saved_tender()
        with self.assertRaises(UserError), self.env.cr.savepoint():
            payment.write({'payment_status': False})
        self.assertEqual(payment.payment_status, 'waiting')
        with self.assertRaises(UserError), self.env.cr.savepoint():
            payment.write({'uuid': str(uuid4())})
        self.assertEqual(payment.uuid, self.line_uuid)
        self.request.assert_not_called()

    def test_native_removal_preserves_proven_retry_safe_history_without_dispatch(self):
        payment = self.saved_tender()
        authority = self.prepare()
        unavailable = Mock(status_code=200)
        unavailable.json.return_value = {'terminals': []}
        self.request.side_effect = None
        self.request.return_value = unavailable
        failed = self.start(authority)
        self.assertEqual(failed['state'], 'failed')
        self.assertTrue(failed['retry_safe'])
        calls = len(self.request.call_args_list)
        existing = self.recover()
        self.assertEqual(existing['recovery_status'], 'existing_operation')
        self.assertEqual(existing['operation_id'], failed['operation_id'])
        payment.unlink()
        self.assertEqual(len(self.request.call_args_list), calls)
        checkout = self.env['pos.order'].revolut_checkout_state(self.order.id, self.order.uuid)
        self.assertEqual(checkout['recovered_tenders'][self.line_uuid]['state'], 'retired')
        fresh = self.prepare_recovered({'recovery_revision': checkout['recovery_revision']}, uuid=str(uuid4()))
        self.assertGreater(fresh['cart_version'], authority['cart_version'])
        self.assert_no_financial_post(0)

    def test_recovery_unused_split_tender_preserves_verified_other_allocation(self):
        second_uuid = str(uuid4())
        self.saved_tender(40)
        second = self.saved_tender(60, second_uuid)
        authority = self.plan([self.slot(self.line_uuid, 40), self.slot(second_uuid, 60)])
        self.provider(base=4000)
        first = self.start(authority, 40)
        self.assertEqual(self.poll(first)['state'], 'verified')
        count = len(self.request.call_args_list)
        recovery = self.recover(60, second_uuid)
        self.assertEqual(recovery['recovery_status'], 'unstarted')
        self.assertEqual(recovery['payment_id'], second.id)
        self.assertEqual(len(self.request.call_args_list), count)
        fresh = self.env['pos.order'].revolut_prepare_payment(self.order.id, self.order.uuid, 0,
            [self.slot(self.line_uuid, 40), self.slot(second_uuid, 60)], recovery['recovery_revision'])
        self.assertEqual(fresh['remaining_minor'], 6000)
        self.provider(base=6000)
        self.assertTrue(self.start(fresh, 60, second_uuid)['operation_id'])

    def test_rejected_sale_on_return_draft_can_retire_unused_positive_tender(self):
        # A stale POS can still show a sale while the saved cart is a return.
        self.order.write({'amount_total': -100})
        payment = self.saved_tender()
        with self.assertRaisesRegex(UserError, 'exact original draft sale'):
            self.prepare()
        with self.assertRaises(UserError):
            self.recover(uuid=str(uuid4()), remove=True)
        proof = self.recover()
        self.assertTrue(proof['removal_only'])
        self.assertEqual(self.recover(remove=True)['recovery_status'], 'retired')
        self.env.invalidate_all()
        self.assertFalse(payment.exists())
        self.assertTrue(self.order.is_refund)
        self.assertEqual(self.order.revolut_recovered_tenders[self.line_uuid]['state'], 'retired')
        self.request.assert_not_called()

    def test_saved_amount_edit_after_safe_failure_allows_only_exact_removal(self):
        payment = self.saved_tender()
        unavailable = Mock(status_code=200)
        unavailable.json.return_value = {'terminals': []}
        self.request.side_effect = None
        self.request.return_value = unavailable
        failed = self.start(self.prepare())
        self.assertTrue(failed['retry_safe'])
        self.request.reset_mock()
        operation = self.env['pos.revolut.payment.operation'].browse(failed['operation_id'])
        for amount in (40, 0):
            with self.subTest(amount=amount), rollback_fixture(self.env):
                payment.amount = amount
                with self.assertRaises(UserError):
                    self.recover(100, remove=True)
                self.assertEqual(self.recover(amount, remove=True)['recovery_status'], 'retired')
                self.env.invalidate_all()
                self.assertFalse(payment.exists())
                self.assertEqual(operation.amount_minor, 10000)
                self.assertTrue(operation.retry_safe)
        self.request.assert_not_called()

    def test_verified_sale_with_extra_zero_tender_can_be_completed_after_retirement(self):
        from ..models.cart_authorization import _authority_mutation

        self.product.list_price = 2
        self.order.lines.write({'price_unit': 2, 'price_subtotal': 2, 'price_subtotal_incl': 2})
        self.order.amount_total = 2
        original = self.saved_tender(2)
        authority = self.prepare(2)
        self.provider(base=200)
        verified = self.start(authority, 2)
        self.assertEqual(self.poll(verified)['state'], 'verified')
        self.request.reset_mock()
        self.request.side_effect = AssertionError('Recovery must never call the provider')

        # Recreate a legacy draft with a saved extra tender on an already paid sale.
        zero_uuid = str(uuid4())
        with _authority_mutation(self.env):
            zero = self.saved_tender(0, zero_uuid)
        with self.assertRaises(UserError), self.env.cr.savepoint():
            self.session.write({'state': 'closing_control'})

        with self.assertRaises(UserError):
            self.recover(2, zero_uuid)
        with self.assertRaises(UserError):
            self.recover(0, self.line_uuid)
        protected = self.recover(2, self.line_uuid, remove=True)
        self.assertEqual(protected['recovery_status'], 'existing_operation')
        self.assertEqual(protected['operation_id'], verified['operation_id'])

        checked = self.recover(0, zero_uuid)
        self.assertEqual(checked['recovery_status'], 'unstarted')
        self.assertEqual(checked['payment_id'], zero.id)
        self.assertTrue(checked['removal_only'])
        self.assertFalse(checked['dispatched'])
        with self.assertRaises(UserError):
            self.env['pos.order'].revolut_prepare_payment(self.order.id, self.order.uuid, 0,
                [self.slot(self.line_uuid, 2), self.slot(zero_uuid, 0)], checked['recovery_revision'])

        args = (self.order.id, self.order.uuid, zero_uuid, self.method.id, 0, self.order.currency_id.id)
        retired = self.env['pos.order'].revolut_remove_unstarted_payment(*args)
        self.assertEqual(retired['recovery_status'], 'retired')
        self.assertEqual(self.env['pos.order'].revolut_remove_unstarted_payment(*args), retired)
        self.assertEqual(self.recover(0, zero_uuid), retired)
        self.env.invalidate_all()
        checkout = self.env['pos.order'].revolut_checkout_state(self.order.id, self.order.uuid)
        self.assertEqual([payment['id'] for payment in checkout['data']['pos.payment']], [original.id])
        self.assertEqual(checkout['recovered_tenders'][zero_uuid]['state'], 'retired')
        self.assertEqual(self.order.payment_ids, original)
        self.assertEqual(original.amount, 2)
        self.assertEqual(original.revolut_operation_id.id, verified['operation_id'])
        self.order.action_pos_order_paid()
        self.assertEqual(self.order.state, 'paid')
        self.assertTrue(self.session.close_session_from_ui()['successful'])
        self.assertEqual(self.session.state, 'closed')
        self.request.assert_not_called()

    def test_old_amount_snapshot_rpc_cannot_dispatch(self):
        with self.assertRaises(UserError):
            self.method.revolut_start_payment(self.session.id, self.order.uuid,
                self.line_uuid, 150, self.order.currency_id.id, False,
                {'lines': [{'uuid': str(uuid4()), 'product_id': self.product.id,
                    'qty': 1, 'price_unit': 150, 'tax_ids': []}]})
        self.request.assert_not_called()
        self.assertFalse(self.env['pos.revolut.payment.operation'].sudo().search([
            ('order_uuid', '=', self.order.uuid)]))

    def test_oversized_slot_is_rejected_without_operation(self):
        with self.assertRaises(UserError):
            self.prepare(amount=100.01)
        self.request.assert_not_called()
        self.assertFalse(self.env['pos.revolut.payment.operation'].sudo().search([
            ('order_uuid', '=', self.order.uuid)]))

    def test_order_edit_revokes_unexposed_authority(self):
        prepared = self.prepare()
        self.order.lines.write({'qty': 2})
        rejected = self.start(prepared)
        self.assertEqual(rejected['dispatched'], False)
        self.request.assert_not_called()
        self.assertFalse(self.env['pos.revolut.payment.operation'].sudo().search([
            ('order_uuid', '=', self.order.uuid)]))

    def provider(self, base=10000, tip=0):
        self.base_minor, self.tip_minor, self.gross_minor = base, tip, base + tip
        self.provider_order_id, self.provider_intent_id, self.provider_payment_id = (str(uuid4()) for _ in range(3))
        self.report_status, self.report_post_count = 'completed', 0
        self.csv_content, self.order_payments = None, None
        self.request.side_effect = self.provider_response

    def poll(self, operation):
        self.env.invalidate_all()
        uuid = self.env['pos.revolut.payment.operation'].browse(operation['operation_id']).payment_line_uuid
        result = self.method.revolut_poll_payment(operation['operation_id'],self.order.uuid,uuid)
        self.env.invalidate_all()
        return result

    def plan(self, slots, version=0):
        return self.env['pos.order'].revolut_prepare_payment(self.order.id,self.order.uuid,version,slots)

    def slot(self, uuid, amount, method=None):
        return {'uuid':uuid,'amount':amount,'payment_method_id':(method or self.method).id}

    def assert_no_financial_post(self, count):
        self.assertEqual(len([call for call in self.request.call_args_list
            if call.args[0] == 'POST' and '/api/report-runs' not in call.args[1]]), count)

    def test_browser_cannot_create_authority_or_assign_it_using_context(self):
        prepared = self.prepare()
        with self.assertRaises(AccessError):
            self.order.with_context(revolut_authority_cursor=True).write({'revolut_authorization_id':prepared['authorization_id']})
        with self.assertRaises(AccessError):
            self.env['pos.revolut.cart.authorization'].sudo().with_context(revolut_authority_cursor=True).create({})
        self.request.assert_not_called()

    def test_stale_tender_revision_cannot_start_a_changed_allocation(self):
        prepared = self.prepare(amount=40)
        self.plan([self.slot(self.line_uuid,60)],prepared['cart_version'])
        result = self.start(prepared,amount=40)
        self.assertFalse(result['dispatched'])
        self.request.assert_not_called()

    def test_expired_unexposed_authority_requires_preparation(self):
        from ..models.cart_authorization import _authority_mutation
        prepared = self.prepare()
        self.env.invalidate_all()
        with _authority_mutation(self.env):
            self.order.revolut_authorization_id.sudo().write({'expires_at':fields.Datetime.now()-timedelta(seconds=1)})
        self.env.invalidate_all()
        result = self.start(prepared)
        self.assertFalse(result['dispatched'])
        self.request.assert_not_called()
        renewed = self.prepare(version=prepared['cart_version'])
        self.assertGreater(renewed['cart_version'],prepared['cart_version'])

    def test_catalog_change_before_first_reservation_never_dispatches(self):
        prepared = self.prepare()
        self.product.list_price = 101
        self.env.invalidate_all()
        result = self.start(prepared)
        self.assertFalse(result['dispatched'])
        self.request.assert_not_called()

    def test_nonfinite_offscale_and_oversized_tenders_are_bounded(self):
        for amount in [True, 'NaN', 'Infinity', '1e999999999', '0.001', 21474836.48, '1'*65]:
            with self.subTest(amount=amount), self.assertRaises(UserError):
                self.prepare(amount=amount)
        self.request.assert_not_called()

    def test_unresolved_base_remains_reserved_and_cart_is_frozen(self):
        prepared = self.prepare(amount=60)
        self.provider(base=6000)
        started = self.start(prepared,amount=60)
        with self.assertRaises(UserError):
            self.order.lines.write({'price_unit':200})
        with self.assertRaises(UserError):
            self.plan([self.slot(self.line_uuid,60),self.slot(str(uuid4()),41)],prepared['cart_version'])
        self.assert_no_financial_post(2)
        self.assertEqual(started['state'],'pending')
        self.assertEqual(self.order.revolut_authorization_id.sudo()._response()['remaining_minor'],4000)

    def test_checkout_waits_for_confirmed_revolut_payment(self):
        tender = self.saved_tender()
        prepared = self.prepare()
        self.provider()

        operation_model = type(self.env['pos.revolut.payment.operation'])
        create_operation = operation_model.create

        def create_without_form_defaults(operations, values):
            self.assertNotIn('default_checkout_note', operations.env.context)
            return create_operation(operations, values)

        defaults_model = type(self.env['ir.default'])
        get_saved_defaults = defaults_model._get_model_defaults

        def check_default_scope(defaults, model_name, *args, **kwargs):
            self.assertNotIn(model_name, ('pos.revolut.payment.operation', 'pos.revolut.payment.dispatch'))
            return get_saved_defaults(defaults, model_name, *args, **kwargs)

        method = self.method.with_context(default_checkout_note='New checkout')
        with (
            patch.object(operation_model, 'create', create_without_form_defaults),
            patch.object(defaults_model, '_get_model_defaults', check_default_scope),
            patch.object(self, 'method', method),
        ):
            started = self.start(prepared)

        self.assertEqual(started['state'], 'pending')
        self.assertEqual(tender.payment_status, 'waiting')
        checkout = {
            'uuid': self.order.uuid, 'session_id': self.session.id, 'state': 'paid',
            'date_order': fields.Datetime.to_string(fields.Datetime.now()), 'sequence_number': 1,
            'name': f'Order {self.order.uuid}', 'amount_total': 100, 'amount_paid': 100,
            'amount_tax': 0, 'amount_return': 0, 'to_invoice': False,
            'lines': [], 'payment_ids': [],
        }
        orders = self.env['pos.order']
        with self.assertRaisesRegex(UserError, 'unresolved Revolut payment'), self.env.cr.savepoint():
            orders.sync_from_ui([dict(checkout)])
        self.assertEqual(self.order.state, 'draft')
        self.assertEqual(tender.payment_status, 'waiting')

        confirmed = self.poll(started)
        self.assertEqual(confirmed['state'], 'verified')
        self.assertEqual(tender.payment_status, 'done')
        self.assertEqual(tender.transaction_id, self.provider_payment_id)

        orders.sync_from_ui([checkout])
        self.assertEqual(self.order.state, 'paid')
        self.assertEqual(self.order.payment_ids, tender)
        self.assert_no_financial_post(2)

    def test_ordinary_zero_tip_is_proven_and_gross_projection_is_idempotent(self):
        prepared = self.prepare()
        self.provider()
        started = self.start(prepared)
        result = self.poll(started)
        self.assertEqual(result['state'],'verified')
        self.assertEqual(result['terminal_tip_minor'],0)
        self.assertTrue(self.env['pos.revolut.payment.operation'].browse(result['operation_id']).terminal_tip_evidence)
        self.poll(started)
        self.assertEqual(len(self.order.payment_ids),1)
        self.assertEqual(self.order.amount_total,100)
        self.assertFalse(self.order.is_tipped)
        self.assert_no_financial_post(2)
        self.assertEqual(self.report_post_count,1)

    def test_native_invoice_consumes_verified_authority_and_keeps_recovery_identity(self):
        self.order.partner_id = self.partner1
        prepared = self.prepare()
        self.provider()
        verified = self.poll(self.start(prepared))
        self.assertEqual(verified['state'], 'verified')
        self.assertEqual(self.order.state, 'draft')

        action = self.order.with_context(generate_pdf=False).action_pos_order_invoice()

        invoice = self.env['account.move'].browse(action['res_id'])
        self.assertEqual(self.order.state, 'invoiced')
        self.assertEqual(invoice.state, 'posted')
        self.assertEqual(invoice.amount_total, 100)
        authority = self.order.revolut_authorization_id.sudo()
        self.assertEqual(authority.state, 'consumed')
        self.assertEqual(authority.id, prepared['authorization_id'])
        operation = self.env['pos.revolut.payment.operation'].browse(verified['operation_id'])
        self.assertEqual(operation.pos_order_id, self.order)
        self.assertEqual(operation.pos_payment_id, self.order.payment_ids)
        self.assertEqual(operation.revolut_payment_id, self.provider_payment_id)
        checkout = self.env['pos.order'].revolut_checkout_state(self.order.id, self.order.uuid)
        self.assertEqual(checkout['authority']['status'], 'consumed')
        self.assertEqual(checkout['data']['pos.order'][0]['state'], 'invoiced')
        payment = checkout['data']['pos.payment'][0]
        self.assertEqual(payment['uuid'], self.line_uuid)
        self.assertEqual(payment['transaction_id'], self.provider_payment_id)
        with self.assertRaisesRegex(UserError, 'original draft sale'):
            self.start(prepared)
        self.assert_no_financial_post(2)

    def test_native_invoice_cannot_finalize_partially_verified_checkout(self):
        self.order.partner_id = self.partner1
        prepared = self.prepare(amount=40)
        self.provider(base=4000)
        verified = self.poll(self.start(prepared, amount=40))
        self.assertEqual(verified['state'], 'verified')
        self.assertEqual(self.order.amount_paid, 40)

        with self.assertRaisesRegex(UserError, 'not fully paid'), self.env.cr.savepoint():
            self.order.with_context(generate_pdf=False).action_pos_order_invoice()

        self.assertEqual(self.order.state, 'draft')
        self.assertFalse(self.order.account_move)
        self.assertEqual(self.order.amount_total, 100)
        self.assertEqual(self.order.amount_paid, 40)
        operation = self.env['pos.revolut.payment.operation'].browse(verified['operation_id'])
        self.assertEqual(operation.pos_order_id, self.order)
        self.assertEqual(operation.revolut_payment_id, self.provider_payment_id)
        self.assert_no_financial_post(2)

    def test_two_verified_cards_consume_base_independently_of_their_tips(self):
        second_uuid = str(uuid4())
        prepared = self.plan([self.slot(self.line_uuid,40),self.slot(second_uuid,60)])
        self.provider(base=4000,tip=300)
        first = self.poll(self.start(prepared,amount=40))
        self.assertEqual(first['state'],'verified')
        self.assertEqual(self.order.amount_total,103)
        with self.assertRaises(UserError):
            self.plan([self.slot(self.line_uuid,40),self.slot(second_uuid,63)],prepared['cart_version'])
        self.provider(base=6000,tip=200)
        second = self.poll(self.start(prepared,amount=60,uuid=second_uuid))
        self.assertEqual(second['state'],'verified')
        self.assertEqual(self.order.amount_total,105)
        self.assertEqual(self.order.amount_paid,105)
        self.assertEqual(len(self.order.payment_ids),2)
        self.assertEqual(len(self.order.lines.filtered(lambda line:line.product_id==self.tip)),1)
        self.assertEqual(self.order.revolut_authorization_id.sudo()._response()['remaining_minor'],0)
        self.assert_no_financial_post(4)

    def test_cash_correction_and_ledger_revision_are_one_atomic_action(self):
        cash_uuid, second_uuid = str(uuid4()), str(uuid4())
        self.order.write({'payment_ids':[Command.create({'uuid':cash_uuid,'amount':30,'payment_method_id':self.cash_payment_method.id})]})
        prepared = self.plan([self.slot(cash_uuid,30,self.cash_payment_method),self.slot(self.line_uuid,40)])
        self.provider(base=4000)
        self.assertEqual(self.poll(self.start(prepared,amount=40))['state'],'verified')
        with self.assertRaises(UserError):
            self.order.payment_ids.filtered(lambda p:p.uuid==cash_uuid).write({'amount':20})
        changed = self.plan([self.slot(cash_uuid,20,self.cash_payment_method),self.slot(self.line_uuid,40),self.slot(second_uuid,40)],prepared['cart_version'])
        self.assertEqual(changed['tender_revision'],prepared['tender_revision']+1)
        self.assertEqual(self.order.payment_ids.filtered(lambda p:p.uuid==cash_uuid).amount,20)
        with self.assertRaises(UserError):
            self.start(prepared,amount=40,uuid=second_uuid)
        self.assert_no_financial_post(2)
        self.provider(base=4000)
        self.assertEqual(self.poll(self.start(changed,amount=40,uuid=second_uuid))['state'],'verified')
        self.assertEqual(self.order.amount_paid,100)
        self.assert_no_financial_post(4)


    def rounding_cart(self, cash, card, *, cash_only=True):
        rounding = self.env['account.cash.rounding'].create({'name':'Authorized five-cent rounding',
            'rounding':0.05,'rounding_method':'HALF-UP','strategy':'add_invoice_line'})
        self.pos_config.write({'cash_rounding':True,'only_round_cash_method':cash_only,'rounding_method':rounding.id})
        self.product.list_price = 10.02
        self.order.lines.write({'price_unit':10.02,'price_subtotal':10.02,'price_subtotal_incl':10.02})
        self.order.write({'amount_total':10.02})
        slots = []
        if cash:
            cash_uuid = str(uuid4())
            self.order.write({'payment_ids':[Command.create({'uuid':cash_uuid,'amount':cash,'payment_method_id':self.cash_payment_method.id})]})
            slots.append(self.slot(cash_uuid,cash,self.cash_payment_method))
        if card:
            slots.append(self.slot(self.line_uuid,card))
        return self.plan(slots),slots

    def test_cash_rounding_cash_first_keeps_the_exact_card_base(self):
        prepared,slots = self.rounding_cart(6,4.02)
        self.assertEqual(prepared['payable_minor'],1002)
        self.provider(base=402)
        self.assertEqual(self.poll(self.start(prepared,amount=4.02))['state'],'verified')
        self.assertEqual(self.order.amount_paid,10.02)
        self.assertEqual(self.order._get_rounded_amount(self.order.amount_total),10.02)

    def test_cash_rounding_card_first_rounds_only_the_cash_residual(self):
        prepared,slots = self.rounding_cart(4,6)
        self.assertEqual(prepared['payable_minor'],1000)
        self.provider(base=600,tip=3)
        self.assertEqual(self.poll(self.start(prepared,amount=6))['state'],'verified')
        self.assertEqual(self.order.amount_paid,10.03)
        self.assertEqual(self.order.amount_total,10.03)

    def test_cash_rounding_increase_belongs_to_cash_and_not_extra_card_capacity(self):
        prepared,slots = self.rounding_cart(5.05,4.99)
        self.assertEqual(prepared['payable_minor'],1004)
        self.provider(base=499)
        self.assertEqual(self.poll(self.start(prepared,amount=4.99))['state'],'verified')
        self.assertEqual(self.order.amount_paid,10.04)
        with self.assertRaises(UserError):
            self.plan(slots+[self.slot(str(uuid4()),0.02)],prepared['cart_version'])
        self.assert_no_financial_post(2)

    def test_fully_paid_cash_rounding_does_not_reopen_a_card_residual(self):
        prepared,slots = self.rounding_cart(10,0)
        self.assertEqual(prepared['payable_minor'],1000)
        with self.assertRaises(UserError):
            self.plan(slots+[self.slot(self.line_uuid,0.02)],prepared['cart_version'])
        self.request.assert_not_called()

    def test_global_rounding_freezes_base_before_adding_collected_tip(self):
        prepared,slots = self.rounding_cart(0,10,cash_only=False)
        self.assertEqual(prepared['payable_minor'],1000)
        self.provider(base=1000,tip=3)
        self.assertEqual(self.poll(self.start(prepared,amount=10))['state'],'verified')
        self.assertEqual(self.order.amount_total,10.03)
        self.assertEqual(self.order.amount_paid,10.03)

    def _orders_with_shared_gift_card(self):
        if 'reward_id' not in self.env['pos.order.line']._fields:
            self.skipTest('Requires native pos_loyalty')
        programs = self.env['loyalty.program']
        program = programs.browse(programs.create_from_template('gift_card')['res_id'])
        program.write({'pos_ok': True, 'company_id': self.company.id,
                       'pos_config_ids': [Command.set(self.order.config_id.ids)]})
        reward = program.reward_ids.ensure_one()
        card = self.env['loyalty.card'].create({'program_id': program.id, 'points': 25})
        gift_line = self.env['pos.order.line'].create({
            'order_id': self.order.id, 'uuid': str(uuid4()), 'product_id': reward.discount_line_product_id.id,
            'qty': 1, 'price_unit': -25, 'price_type': 'manual', 'discount': 0,
            'price_subtotal': -25, 'price_subtotal_incl': -25, 'tax_ids': [Command.clear()],
            'is_reward_line': True, 'reward_id': reward.id, 'coupon_id': card.id,
            'points_cost': 25, 'reward_identifier_code': str(uuid4()),
        })
        self.order.amount_total = 75
        other_order = self.env['pos.order'].create({
            'session_id': self.session.id, 'uuid': str(uuid4()), 'amount_total': 75,
            'amount_tax': 0, 'amount_paid': 0, 'amount_return': 0,
            'pricelist_id': self.order.pricelist_id.id,
            'lines': [Command.create({'uuid': str(uuid4()), 'product_id': self.product.id, 'qty': 1,
                'price_unit': 100, 'price_subtotal': 100, 'price_subtotal_incl': 100,
                'tax_ids': [Command.clear()]})],
        })
        gift_line.copy({'order_id': other_order.id, 'uuid': str(uuid4()), 'reward_identifier_code': str(uuid4())})
        self.env.flush_all()
        return gift_line, other_order

    def test_verified_gift_redemption_holds_balance_until_native_debit(self):
        gift_line, other_order = self._orders_with_shared_gift_card()
        first_order = self.order
        first_uuid = self.line_uuid
        second_uuid = str(uuid4())
        first = self.prepare(amount=75)
        self.order = other_order
        second = self.prepare(amount=75, uuid=second_uuid)
        self.assertEqual(second['status'], 'prepared')
        self.order = first_order
        self.provider(base=7500)
        started = self.start(first, amount=75, uuid=first_uuid)
        self.assertEqual(self.poll(started)['state'], 'verified')
        self.assertEqual(gift_line.coupon_id.points, 25)
        self.assertEqual(first_order.state, 'draft')

        self.order = other_order
        self.provider(base=7500)
        rejected = self.start(second, amount=75, uuid=second_uuid)
        self.assertFalse(rejected.get('operation_id'))
        self.assertIn('reserved by another POS checkout', rejected['message'])
        self.assert_no_financial_post(2)
        cash = {'uuid': str(uuid4()), 'payment_method_id': self.cash_payment_method.id, 'amount': 75}
        with self.assertRaisesRegex(UserError, 'reserved by another POS checkout'), self.env.cr.savepoint():
            other_order.write({'payment_ids': [Command.create(cash)], 'state': 'paid'})

        # Marking the first order paid consumes its cart authority, but native
        # loyalty posts the debit in a separate request.
        first_order.state = 'paid'
        self.assertEqual(gift_line.coupon_id.points, 25)
        rejected = self.start(second, amount=75, uuid=second_uuid)
        self.assertFalse(rejected.get('operation_id'))
        self.assertIn('reserved by another POS checkout', rejected['message'])
        self.assert_no_financial_post(2)

        card = gift_line.coupon_id
        debit = {card.id: {'program_id': card.program_id.id, 'points': -25,
                           'points_spent': 25, 'points_earned': 0,
                           'line_codes': [gift_line.reward_identifier_code]}}
        first_order.confirm_coupon_programs(debit)
        first_order.confirm_coupon_programs(debit)
        self.assertEqual(card.points, 0)
        card.points = 25
        self.env.flush_all()
        self.provider(base=7500)
        self.assertTrue(self.start(second, amount=75, uuid=second_uuid).get('operation_id'))
        self.assert_no_financial_post(4)

    def test_retry_safe_payment_releases_gift_redemption_hold(self):
        gift_line, other_order = self._orders_with_shared_gift_card()
        prepared = self.prepare(amount=75)
        self.request.side_effect = None
        self.request.return_value = self.response({'terminals': []})
        failed = self.start(prepared, amount=75)
        self.assertTrue(failed['retry_safe'])
        self.assertEqual(gift_line.coupon_id.points, 25)
        self.order = other_order
        self.line_uuid = str(uuid4())
        second = self.prepare(amount=75)
        self.provider(base=7500)
        self.assertTrue(self.start(second, amount=75).get('operation_id'))
        self.assert_no_financial_post(2)

    def test_native_paid_gift_redemption_holds_balance_without_blocking_legacy_orders(self):
        _, other_order = self._orders_with_shared_gift_card()
        first_order = self.order
        with self.assertRaises(AccessError):
            first_order.write({'revolut_gift_redemption_tracked': True})
        with self.assertRaises(AccessError):
            first_order.copy({'revolut_gift_redemption_tracked': True})

        cash = {'uuid': str(uuid4()), 'payment_method_id': self.cash_payment_method.id, 'amount': 75}
        first_order.write({'payment_ids': [Command.create(cash)], 'state': 'paid'})
        self.assertTrue(first_order.revolut_gift_redemption_tracked)
        self.order = other_order
        self.line_uuid = str(uuid4())
        prepared = self.prepare(amount=75)
        rejected = self.start(prepared, amount=75)
        self.assertFalse(rejected.get('operation_id'))
        self.assertIn('reserved by another POS checkout', rejected['message'])
        self.request.assert_not_called()

        # A paid order imported before gift redemption tracking can lack
        # native history, and should not reserve a subsequently loaded card.
        self.env.cr.execute('UPDATE pos_order SET revolut_gift_redemption_tracked = FALSE WHERE id = %s',
                            [first_order.id])
        first_order.invalidate_recordset(['revolut_gift_redemption_tracked'])
        self.provider(base=7500)
        self.assertTrue(self.start(prepared, amount=75).get('operation_id'))
        self.assert_no_financial_post(2)
