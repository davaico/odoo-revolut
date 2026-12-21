from contextlib import contextmanager
from contextvars import ContextVar

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import float_is_zero

from .return_allocation import ReturnAllocation
from .financial_snapshot import check_line_count_size


# Odoo applies one2many commands in several nested ORM calls. Validate their
# complete result once, inside the outer savepoint. This scope is held only in
# Python and tied to the cursor; RPC context values cannot enable or forge it.
_active_mutation = ContextVar("revolut_order_mutation", default=None)
_PAYMENT_PROOF_FIELDS = {
    "uuid", "pos_order_id", "company_id", "session_id", "amount", "payment_method_id", "payment_status",
    "transaction_id", "payment_ref_no", "revolut_order_id",
    "revolut_payment_intent_id", "revolut_operation_id", "revolut_refund_operation_id",
}
_NATIVE_PAYMENT_REFERENCES = {'transaction_id', 'payment_ref_no', 'revolut_order_id', 'revolut_payment_intent_id'}


def _payment_proof(payment):
    return {
        name: payment[name].id if payment._fields[name].type == "many2one" else payment[name]
        for name in _PAYMENT_PROOF_FIELDS
    }


def _order_ownership(order):
    return (order.uuid, order.session_id.id, order.config_id.id,
            order.company_id.id, order.currency_id.id, order.currency_rate)


def _order_identity(order):
    return (*_order_ownership(order), order.is_refund)


def _line_contents(line):
    values = {}
    for name in line._REVOLUT_MUTATION_FIELDS:
        field = line._fields[name]
        value = line[name]
        values[name] = value.id if field.type == "many2one" else sorted(value.ids) if field.type == "many2many" else value
    return values


class _RevolutMutation:
    def __init__(self, env):
        self.env = env
        self.order_ids = set()
        self.unsettled_order_ids = set()
        self.payment_proofs = {}
        self.raw_reference_proofs = {}
        self.created_payment_ids = set()
        self.identities = {}
        self.recovery_identities = {}
        self.settled_returns = {}
        self.return_sources = set()
        self.line_contents = {}
        self.validating = False

    def watch(self, orders):
        if self.validating:
            return
        orders = orders.filtered(lambda order: order.id not in self.order_ids)
        ReturnAllocation(self.env).acquire_native_mutation(orders)
        for order in orders.sorted(lambda item: (item.company_id.id, item.uuid or '')):
            if order.id in self.order_ids:
                continue
            self.order_ids.add(order.id)
            if order.state not in {"paid", "done", "invoiced"}:
                self.unsettled_order_ids.add(order.id)
            if order._revolut_return_source():
                self.return_sources.add(order.id)
            if order._revolut_has_exposure():
                self.identities[order.id] = _order_identity(order)
            if order.revolut_recovered_tenders or order.payment_ids.filtered(lambda payment: payment._revolut_retains_sale_identity()):
                self.recovery_identities[order.id] = (_order_ownership(order), order.is_refund, order.state)
            if order.state in {"paid", "done", "invoiced"} and order._revolut_return_source():
                self.identities[order.id] = _order_identity(order)
                self.settled_returns[order.id] = order._revolut_order_values()["lines"]
            self.watch_payments(order.payment_ids)

    def validate(self):
        from .cart_authorization import _authority_internal
        if _authority_internal(self.env):
            return
        self.validating = True
        for order in self.env["pos.order"].browse(sorted(self.return_sources)).exists():
            if not order._revolut_return_source():
                raise UserError(_("A Revolut-linked return cannot detach its original sale."))
        for order_id, identity in self.identities.items():
            order = self.env["pos.order"].browse(order_id).exists()
            if not order or _order_identity(order) != identity:
                raise UserError(_("An exposed Revolut order cannot be deleted or reassigned."))
            if order_id in self.settled_returns and (
                order._revolut_order_values()["lines"] != self.settled_returns[order_id]
            ):
                raise UserError(_("Completed Revolut return contents cannot be changed."))
        for order_id, (ownership, was_refund, original_state) in self.recovery_identities.items():
            order = self.env['pos.order'].browse(order_id).exists()
            if not order or _order_ownership(order) != ownership:
                raise UserError(_("Keep the original Revolut checkout ownership and currency."))
            if order.is_refund != was_refund:
                # A draft can switch between sale and return once all unused
                # Revolut tenders are retired. Keep their audit history.
                tenders = order.revolut_recovered_tenders or {}
                if (
                    original_state != "draft"
                    or not tenders
                    or any(tender["state"] != "retired" for tender in tenders.values())
                    or any(payment.payment_method_id.use_payment_terminal == "revolut"
                           for payment in order.payment_ids)
                    or order._revolut_has_exposure()
                ):
                    raise UserError(_("Keep the original Revolut checkout ownership and currency."))
        for payment_id, proof in self.payment_proofs.items():
            payment = self.env["pos.payment"].browse(payment_id).exists()
            if not payment or _payment_proof(payment) != proof:
                raise UserError(_("Verified Revolut payment evidence cannot be changed or detached."))
        for payment_id, references in self.raw_reference_proofs.items():
            payment = self.env['pos.payment'].browse(payment_id).exists()
            if not payment or any(payment[name] != value for name, value in references.items()):
                raise UserError(_("Retained Revolut transaction references cannot be changed or detached."))
        for line_id, contents in self.line_contents.items():
            line = self.env["pos.order.line"].browse(line_id).exists()
            if not line or _line_contents(line) != contents:
                raise UserError(_("Exposed Revolut order contents cannot be changed."))
        orders = self.env["pos.order"].browse(sorted(self.order_ids)).exists()
        orders._check_revolut_authority_mutation()
        # Pickup availability gates admission to settlement. Later accounting
        # updates must not revalidate a sale against changed opening hours.
        for order in orders.filtered(lambda order: order.id in self.unsettled_order_ids
                                     and order.state in {"paid", "done", "invoiced"}
                                     and not order.is_refund):
            order._revolut_check_preset_timing(settling=True)
        orders.filtered(lambda order: order.id in self.unsettled_order_ids
                        and order.state in {"paid", "done", "invoiced"}
                        and not order.is_refund)._revolut_check_gift_redemptions()
        orders._check_revolut_order()

    def watch_payments(self, payments):
        if self.validating:
            return
        for payment in payments:
            if payment.id not in self.payment_proofs and (
                payment.revolut_operation_id or payment.revolut_refund_operation_id
            ):
                self.payment_proofs[payment.id] = _payment_proof(payment)
            if payment.id not in self.created_payment_ids and payment.id not in self.raw_reference_proofs and payment.payment_method_id.use_payment_terminal == 'revolut':
                references = {name: payment[name] for name in _NATIVE_PAYMENT_REFERENCES if payment[name]}
                if references:
                    # A checked association can add a canonical operation link
                    # to existing references. Preserve their actual evidence,
                    # while final validation still checks the resulting link.
                    self.raw_reference_proofs[payment.id] = references

    def watch_lines(self, lines):
        if not self.validating:
            for line in lines:
                if line.order_id.id in self.identities and line.id not in self.line_contents:
                    self.line_contents[line.id] = _line_contents(line)


@contextmanager
def _revolut_mutation(env):
    current = _active_mutation.get()
    if current is not None and current.env.cr is env.cr:
        yield current
        return
    with env.cr.savepoint():
        mutation = _RevolutMutation(env)
        token = _active_mutation.set(mutation)
        try:
            yield mutation
            mutation.validate()
        finally:
            _active_mutation.reset(token)


class PosPayment(models.Model):
    _inherit = "pos.payment"

    revolut_refund_operation_id = fields.Many2one(
        "pos.revolut.refund.operation", readonly=True, ondelete="restrict", index=True
    )
    revolut_order_id = fields.Char(readonly=True, index=True)
    revolut_payment_intent_id = fields.Char(readonly=True, index=True)
    revolut_operation_id = fields.Many2one(
        "pos.revolut.payment.operation", readonly=True, ondelete="restrict", index=True
    )

    @api.model
    def _load_pos_data_fields(self, config_id):
        # Native 18's [] loads every field. Operation models remain server-only;
        # exposing their unloaded relations makes native browser serialization
        # send False and attempt to detach immutable verified evidence.
        names = super()._load_pos_data_fields(config_id) or self.check_field_access_rights("read", None)
        return [name for name in names
                if name not in {"revolut_operation_id", "revolut_refund_operation_id"}]

    def _revolut_retains_sale_identity(self):
        self.ensure_one()
        order = self.pos_order_id
        if self.payment_method_id.use_payment_terminal != 'revolut' or order.is_refund or order._revolut_return_source():
            return False
        authority = order.revolut_authorization_id.sudo()
        return bool(self.payment_status or (order.revolut_recovered_tenders or {}).get(self.uuid)
            or any(self[name] for name in _NATIVE_PAYMENT_REFERENCES)
            or (authority and authority.state not in {'revoked', 'consumed'} and any(
                slot['uuid'] == self.uuid and slot['revolut'] for slot in authority.tenders or [])))

    @api.model_create_multi
    def create(self, vals_list):
        with _revolut_mutation(self.env) as mutation:
            mutation.watch(self.env["pos.order"].browse([
                values["pos_order_id"] for values in vals_list if values.get("pos_order_id")
            ]))
            payments = super().create(vals_list)
            # A checked native projection builds new tenders in several writes
            # before final canonical validation. Raw references on those new
            # rows are not preexisting evidence; operation-linked proofs still
            # retain their existing protection even inside this mutation.
            mutation.created_payment_ids.update(payments.ids)
            mutation.watch(payments.pos_order_id)
            for payment in payments:
                recovery = (payment.pos_order_id.revolut_recovered_tenders or {}).get(payment.uuid)
                if recovery and (recovery['state'] == 'retired' or recovery['payment_id'] != payment.id):
                    raise UserError(_("A recovered or removed Revolut tender cannot be recreated."))
            return payments

    def write(self, values):
        if not _PAYMENT_PROOF_FIELDS.intersection(values):
            return super().write(values)
        self.check_access("write")
        with _revolut_mutation(self.env) as mutation:
            target = self.env["pos.order"].browse(values.get("pos_order_id"))
            mutation.watch(self.pos_order_id | target)
            mutation.watch_payments(self)
            if 'payment_status' in values and not values['payment_status']:
                from .cart_authorization import _authority_internal
                if not _authority_internal(self.env) and self.filtered(lambda payment:
                    payment.payment_status and payment._revolut_retains_sale_identity()
                ):
                    raise UserError(_("Keep the saved Revolut terminal status until its payment is reconciled."))
            if {'uuid', 'pos_order_id', 'payment_method_id'}.intersection(values):
                for payment in self:
                    retained_identity = (payment.pos_order_id.revolut_recovered_tenders or {}).get(payment.uuid) or payment._revolut_retains_sale_identity()
                    if retained_identity and any(
                        values.get(name, payment[name].id if payment._fields[name].type == 'many2one' else payment[name]) !=
                        (payment[name].id if payment._fields[name].type == 'many2one' else payment[name])
                        for name in {'uuid', 'pos_order_id', 'payment_method_id'}.intersection(values)
                    ):
                        raise UserError(_("Keep the original saved Revolut tender identity."))
            result = super().write(values)
            mutation.watch(self.pos_order_id)
            return result

    def unlink(self):
        self.check_access("unlink")
        with _revolut_mutation(self.env) as mutation:
            mutation.watch(self.pos_order_id)
            for payment in self:
                refund = payment.revolut_refund_operation_id.sudo()
                if payment.revolut_operation_id:
                    raise UserError(_("Verified Revolut payment evidence cannot be deleted."))
                if not refund:
                    continue
                if (mutation.payment_proofs.get(payment.id) != _payment_proof(payment)
                        or refund.origin != "odoo" or refund.state != "failed" or refund.posted_while_processing
                        or refund.pos_payment_id or payment.pos_order_id.state != "draft"
                        or refund.order_uuid != payment.pos_order_id.uuid
                        or refund.payment_line_uuid != payment.uuid
                        or refund.revolut_order_id != payment.transaction_id):
                    raise UserError(_("Only a definitively failed Revolut refund can be removed from a draft return."))
                refund.with_env(self.env)._check_revolut_register_access()
                payment.payment_method_id._check_refund_authority()
                # Only this deletion releases native draft evidence. The failed
                # attempt keeps its provider, order and tender identifiers.
                mutation.payment_proofs.pop(payment.id, None)
                mutation.raw_reference_proofs.pop(payment.id, None)
            from .cart_authorization import _authority_mutation, _tender_amount
            for payment in self:
                order = payment.pos_order_id
                authority = order.revolut_authorization_id.sudo()
                tracked = (order.revolut_recovered_tenders or {}).get(payment.uuid) or (
                    authority and any(slot['uuid'] == payment.uuid and slot['revolut'] for slot in authority.tenders or [])) or (
                    payment.payment_method_id.use_payment_terminal == 'revolut' and not order.is_refund and not order._revolut_return_source())
                if not tracked:
                    continue
                order._revolut_check_draft_identity(order.uuid)
                # Proven terminal-safe history keeps the established cashier
                # cancellation/removal flow. It is retained, rather than
                # reclassified as a no-operation preparation failure.
                order._revolut_assert_unstarted_payment(payment, allow_retry_safe_operations=True)
                with _authority_mutation(self.env):
                    order._revolut_fence_tender(payment.uuid, {'payment_id': payment.id,
                        'method_id': payment.payment_method_id.id,
                        'minor': _tender_amount(order.currency_id, payment.amount)[1], 'state': 'retired'})
            return super().unlink()


class PosOrder(models.Model):
    _inherit = "pos.order"

    # Odoo 18 identifies native returns through their original order lines.
    # Keep the integration's explicit identity available, including zero-value
    # linked returns whose amount alone cannot identify them as refunds.
    is_refund = fields.Boolean(compute="_compute_is_refund", store=True)

    @api.depends("amount_total", "lines.qty", "lines.refunded_orderline_id")
    def _compute_is_refund(self):
        for order in self:
            order.is_refund = order.amount_total < 0 or any(
                line.refunded_orderline_id for line in order.lines
            )

    _REVOLUT_MUTATION_FIELDS = {
        "uuid", "session_id", "config_id", "company_id", "currency_id", "currency_rate", "date_order",
        "state", "pricelist_id", "fiscal_position_id", "lines", "payment_ids",
        "amount_total", "amount_tax", "amount_paid", "amount_return", "is_refund",
        "partner_id", "preset_id", "is_tipped", "tip_amount", "table_id",
    }

    def _revolut_return_source(self):
        return self.sudo().lines.refunded_orderline_id.order_id.payment_ids.filtered(
            lambda payment: payment.payment_method_id.use_payment_terminal == "revolut"
            or payment.revolut_operation_id
        )

    def _revolut_has_exposure(self):
        self.ensure_one()
        operations = self._locked_revolut_operations_for_order(self.company_id.id, self.uuid)
        refunds = self.env["pos.revolut.refund.operation"].sudo().search([
            ("company_id", "=", self.company_id.id), ("order_uuid", "=", self.uuid),
            "|", ("state", "!=", "failed"), ("posted_while_processing", "=", True),
        ])
        return bool(operations.filtered(lambda operation: not operation.retry_safe or operation.state == "verified") or refunds)

    def _revolut_order_values(self, bounded=True):
        """Feed the same domain validators from persisted ORM records."""
        self.ensure_one()
        if bounded:
            check_line_count_size(len(self.lines))
        return {
            "uuid": self.uuid, "session_id": self.session_id.id,
            "state": self.state, "amount_total": self.amount_total,
            "is_refund": self.is_refund,
            "pricelist_id": self.pricelist_id.id,
            "fiscal_position_id": self.fiscal_position_id.id,
            "lines": [{
                "uuid": line.uuid, "product_id": line.product_id.id,
                "qty": line.qty, "price_unit": line.price_unit,
                "discount": line.discount, "tax_ids": line.tax_ids.ids,
                "refunded_orderline_id": line.refunded_orderline_id.id,
            } for line in self.lines],
        }

    def _check_revolut_order(self):
        for order in self:
            if order.state in {"paid", "done", "invoiced"} and not order.is_refund:
                order._revolut_check_preset_identification()
            exposed = order._revolut_has_exposure()
            return_source = order._revolut_return_source()
            has_revolut_payment = any(payment.payment_method_id.use_payment_terminal == "revolut"
                                     for payment in order.payment_ids)
            if exposed or has_revolut_payment or return_source:
                order.config_id._check_revolut_register_access(session=order.session_id, order=order)
            if (exposed or has_revolut_payment or return_source) and (
                order.company_id != order.session_id.company_id
                or order.config_id != order.session_id.config_id
                or order.currency_id != order.session_id.currency_id
                or order.company_id not in self.env.companies
                or any(line.company_id != order.company_id for line in order.lines)
                or any(payment.company_id != order.company_id or payment.session_id != order.session_id
                       for payment in order.payment_ids)
            ):
                raise UserError(_("The Revolut order company, currency, or POS ownership is invalid."))
            if exposed and order.state == "cancel":
                raise UserError(_("Reconcile the exposed Revolut operation before cancelling this order."))
            if (exposed or has_revolut_payment or return_source) and 'table_id' in order._fields and order.table_id and order.config_id not in order.table_id.floor_id.pos_config_ids:
                raise UserError(_("The table must belong to the original POS configuration."))
            if exposed or (
                order.state not in {"draft", "cancel"} and return_source
            ):
                order._revolut_check_line_subtotals()
                # Use Odoo's tax engine, including its rounding rules, rather
                # than trusting client totals or duplicating tax arithmetic.
                totals = (order.amount_total, order.amount_tax)
                order._compute_prices()
                if any(order.currency_id.compare_amounts(before, after) for before, after in
                       zip(totals, (order.amount_total, order.amount_tax))):
                    raise UserError(_("The Revolut order totals do not match its financial contents."))
            values = order._revolut_order_values(
                bounded=bool(exposed or has_revolut_payment or return_source)
            )
            refunds = ReturnAllocation(self.env).validate_settlement(
                values, order, self._revolut_payment_values(values, order)
            )
            operations = order._validate_revolut_settlement(values, order) if refunds is None else self.env["pos.revolut.payment.operation"].browse()
            if operations and order.state in {"paid", "done", "invoiced"}:
                # A charge settles this sale's total. Odoo's generic paid
                # helper can replace it with a related refund's amount_paid.
                balance = order._get_rounded_amount(order.amount_total) - order.amount_paid
                if not float_is_zero(balance, precision_rounding=order.currency_id.rounding):
                    raise UserError(_("The Revolut order is not fully paid."))
            order._validate_revolut_payment_references(self._revolut_payment_values(values, order))
            order._link_revolut_settlement(operations, refunds)

    def _validate_revolut_payment_references(self, payments):
        """Client-supplied evidence must agree with server-owned operations."""
        self.ensure_one()
        domain = [("company_id", "=", self.company_id.id), ("order_uuid", "=", self.uuid)]
        charges = self.env["pos.revolut.payment.operation"].sudo().search(domain, order="id")
        refunds = self.env["pos.revolut.refund.operation"].sudo().search(domain, order="id")
        by_line = {operation.payment_line_uuid: operation for operation in charges}
        by_line.update({refund.payment_line_uuid: refund for refund in refunds})
        for payment in payments.values():
            operation = by_line.get(payment["uuid"])
            is_refund = operation and operation._name == "pos.revolut.refund.operation"
            expected = {
                "revolut_operation_id": operation.id if operation and not is_refund and operation.state == "verified" else False,
                "revolut_refund_operation_id": operation.id if is_refund and (operation._can_validate_return() or operation.posted_while_processing) else False,
                "revolut_order_id": operation.revolut_order_id if operation else False,
                "revolut_payment_intent_id": operation.revolut_payment_intent_id if operation and not is_refund else False,
            }
            if operation:
                expected["payment_ref_no"] = operation.revolut_order_id
                expected["transaction_id"] = operation.revolut_order_id if is_refund else operation.revolut_payment_id
                if operation.pos_payment_id and operation.pos_payment_id.id != payment["id"]:
                    raise UserError(_("A Revolut operation already settled another payment record."))
            if any(payment.get(name) and payment[name] != value for name, value in expected.items()):
                raise UserError(_("The POS payment references do not match Revolut verification."))

    @api.model_create_multi
    def create(self, vals_list):
        with _revolut_mutation(self.env) as mutation:
            vals_list = ReturnAllocation(self.env).acquire_native_creation(vals_list)
            orders = super().create(vals_list)
            # Direct creation of a paid native order is also first settlement.
            mutation.unsettled_order_ids.update(orders.ids)
            for values, order in zip(vals_list, orders):
                # Native 18 recomputes the return marker from its lines. Keep
                # an explicit forged refund document from being normalized
                # into a sale before the settlement guard sees the claim.
                if (values.get("is_refund") and not order.is_refund
                        and any(payment.payment_method_id.use_payment_terminal == "revolut"
                                for payment in order.payment_ids)):
                    raise UserError(_("A Revolut charge cannot settle a refund document."))
            mutation.watch(orders)
            return orders

    def _revolut_table_move_orders(self, values):
        # Keep protecting orders exposed before a companion was made available.
        # Retail registries have no table field.
        moving = self.env["pos.order"]
        occupied = self.env["pos.order"]
        if values.get("table_id") and "table_id" in self._fields:
            moving = self.filtered(lambda order: order.table_id.id != values["table_id"])
            if moving:
                occupied = self.sudo().search([
                    ("table_id", "=", values["table_id"]), ("state", "=", "draft"),
                    ("id", "not in", moving.ids),
                ])
        return moving, occupied

    def write(self, values):
        if not self._REVOLUT_MUTATION_FIELDS.intersection(values):
            return super().write(values)
        self.check_access("write")
        with _revolut_mutation(self.env) as mutation:
            moving, occupied = self._revolut_table_move_orders(values)
            if occupied or {"uuid", "session_id", "company_id", "lines", "payment_ids"}.intersection(values):
                ReturnAllocation(self.env).acquire_native_mutation(self, values, related_orders=occupied)
            # A native Restaurant transfer into an occupied table is a merge.
            # Lock all participating orders before checking either exposure;
            # the empty-table move keeps the same authorized financial order.
            mutation.watch(self | occupied)
            if moving and (occupied or len(moving) > 1) and any(
                order._revolut_has_exposure() for order in moving | occupied
            ):
                raise UserError(_("Reconcile the Revolut payment before moving an order into an occupied table."))
            if values.get("state") == "cancel":
                self._revolut_retire_draft_sale_tenders()
            return super().write(values)

    def _revolut_draft_sale_payments(self):
        self.ensure_one()
        if self.state == "draft" and not self.is_refund and not self._revolut_return_source():
            # A revoked grant can hide tenders on the cached payment_ids
            # relation. Query the locked order directly, then restore the caller.
            payments = self.env["pos.payment"].sudo().search([("pos_order_id", "=", self.id)])
            if any(payment.payment_method_id.use_payment_terminal == "revolut" for payment in payments):
                return payments.with_env(self.env)
        return self.env["pos.payment"]

    def _revolut_retire_draft_sale_tenders(self):
        # Both core POS and pos_self_order cancel before native removal. Check
        # and retire the original tender under the draft's mutation locks.
        for order in self:
            payments = order._revolut_draft_sale_payments()
            if not payments:
                continue
            order.config_id._check_revolut_register_access(session=order.session_id, order=order)
            if any(payment.payment_method_id.use_payment_terminal != "revolut" for payment in payments):
                raise UserError(_("Resolve the other payment lines before removing this Revolut order."))
            if order._revolut_has_exposure():
                raise UserError(_("Reconcile the exposed Revolut operation before cancelling this order."))
            payments.unlink()

    @api.model
    def remove_from_ui(self, server_ids):
        drafts = self.search([("id", "in", server_ids), ("state", "=", "draft")], order="id")
        with self.env.cr.savepoint():
            ReturnAllocation(self.env).acquire_native_mutation(drafts)
            # Keep the cancelled sale and its retired tender UUIDs. Native POS
            # removes other drafts and installed addons keep their notifications.
            sales = drafts.filtered(lambda order: order._revolut_draft_sale_payments())
            if sales:
                sales.write({"state": "cancel"})
            removed_ids = super().remove_from_ui(server_ids)
            return list(dict.fromkeys(sales.ids + removed_ids))

    def unlink(self):
        self.check_access("unlink")
        with _revolut_mutation(self.env) as mutation:
            mutation.watch(self)
            if any(order._revolut_has_exposure() for order in self):
                raise UserError(_("An exposed Revolut order cannot be deleted."))
            if any(order.revolut_recovered_tenders for order in self):
                raise UserError(_("Retain the original checkout and its recovered tender history."))
            return super().unlink()

    def _revolut_payment_values(self, order, existing_order):
        payments = {}
        if existing_order:
            for payment in existing_order.payment_ids:
                if payment.uuid in payments:
                    raise UserError(_("POS payment line identifiers must be unique."))
                payments[payment.uuid] = {
                    **_payment_proof(payment), "id": payment.id,
                }
        incoming_uuids = set()
        for command in order.get("payment_ids", []):
            if command[0] == 5:
                payments.clear()
            elif command[0] == 6 and existing_order:
                retained = existing_order.payment_ids.filtered(lambda payment:payment.id in command[2])
                payments = {payment.uuid:{**_payment_proof(payment),'id':payment.id} for payment in retained}
            elif command[0] in (2, 3) and existing_order:
                payment = existing_order.payment_ids.filtered(lambda item: item.id == command[1])
                if payment:
                    payments.pop(payment.uuid, None)
            elif len(command) >= 3 and isinstance(command[2], dict):
                values = command[2]
                payment_uuid = values.get("uuid")
                if not payment_uuid and command[0] == 1 and existing_order:
                    payment = existing_order.payment_ids.filtered(lambda item: item.id == command[1])
                    payment_uuid = payment.uuid if payment else False
                if not payment_uuid or payment_uuid in incoming_uuids:
                    raise UserError(_("POS payment line identifiers must be unique."))
                if payment_uuid in payments and not existing_order:
                    raise UserError(_("POS payment line identifiers must be unique."))
                incoming_uuids.add(payment_uuid)
                payments[payment_uuid] = {
                    **payments.get(payment_uuid, {}), **values, "uuid": payment_uuid,
                }
        return payments

    def _revolut_effective_order_values(self, order, existing_order):
        """Validate complete contents when native synchronization sends deltas.

        Preparation saves the draft before checkout. Native serialization then
        sends only changed one2many commands; an empty command list retains
        its persisted lines. Reconstruct those commands for validation without
        replacing the original payload sent to Odoo.
        """
        if not existing_order:
            return order
        if not (existing_order.revolut_recovered_tenders or existing_order._revolut_has_exposure() or existing_order._revolut_return_source()
                or any(payment.payment_method_id.use_payment_terminal == 'revolut' for payment in existing_order.payment_ids)):
            return order
        commands = order.get('lines', [])
        if not isinstance(commands,list):
            raise UserError(_('The POS line commands are invalid.'))
        check_line_count_size(len(commands))
        original = existing_order._revolut_order_values()
        lines = {line.id:values for line,values in zip(existing_order.lines,original['lines'])}
        by_uuid = {values['uuid']:identifier for identifier,values in lines.items()}
        new_key = -1
        for command in commands:
            # Native POS omits the unused third value in removal commands.
            if isinstance(command, (list, tuple)) and len(command) == 2 and command[0] in (2, 3):
                command = (*command, 0)
            if not isinstance(command,(list,tuple)) or len(command) != 3:
                raise UserError(_('The POS line commands are invalid.'))
            kind,identifier,values = command
            if kind in (0,1):
                if not isinstance(values,dict) or (kind == 1 and identifier not in lines):
                    raise UserError(_('Update only lines belonging to this order.'))
                key = identifier if kind == 1 else by_uuid.get(values.get('uuid'),new_key)
                lines[key] = {**lines.get(key,{}),**values}
                new_key -= 1
            elif kind in (2,3):
                lines.pop(identifier,None)
            elif kind == 5:
                lines.clear()
            elif kind == 6:
                if not isinstance(values,list) or any(type(value) is not int for value in values):
                    raise UserError(_('The POS line identifiers are invalid.'))
                check_line_count_size(len(values))
                if any(identifier not in lines for identifier in values):
                    raise UserError(_('Retain only lines belonging to this order.'))
                lines = {identifier:lines[identifier] for identifier in values}
            elif kind == 4 and identifier in lines:
                continue
            else:
                raise UserError(_('The POS line command is not supported for this persisted cart.'))
            check_line_count_size(len(lines))
        return {**original,**order,'lines':list(lines.values())}

    def _locked_revolut_operations_for_order(self, company_id, order_uuid):
        self.env["pos.revolut.payment.operation"].sudo()._lock_order(
            company_id, order_uuid
        )
        operations = self.env["pos.revolut.payment.operation"].sudo().search(
            [("company_id", "=", company_id), ("order_uuid", "=", order_uuid)],
            order="id",
        )
        if operations:
            self.env.cr.execute(
                "SELECT id FROM pos_revolut_payment_operation WHERE id = ANY(%s) "
                "ORDER BY id FOR UPDATE",
                [operations.ids],
            )
            operations.invalidate_recordset()
        return operations

    def _validate_revolut_settlement(self, order, existing_order):
        if existing_order:
            ReturnAllocation(self.env).acquire_native_mutation(existing_order)
        else:
            ReturnAllocation(self.env).acquire_native_creation([order])
        session = self.env["pos.session"].browse(order["session_id"]).exists()
        if not session:
            raise UserError(_("The Point of Sale session does not exist."))
        order_uuid = order.get("uuid") or (existing_order and existing_order.uuid)
        exposure = self.env["pos.revolut.payment.operation"].sudo().search([
            ("company_id", "=", session.company_id.id), ("order_uuid", "=", order_uuid),
        ])
        for operation in exposure:
            operation.with_env(self.env)._check_revolut_register_access()
        if exposure:
            session.config_id._check_revolut_register_access(session=session, order=existing_order)
        operations = self._locked_revolut_operations_for_order(
            session.company_id.id, order_uuid
        )
        payments = self._revolut_payment_values(order, existing_order)
        payment_methods = self.env["pos.payment.method"].browse([
            value["payment_method_id"]
            for value in payments.values()
            if value.get("payment_method_id")
        ])
        has_revolut_line = any(
            method.use_payment_terminal == "revolut" for method in payment_methods
        )
        operation_model = self.env["pos.revolut.payment.operation"].sudo()
        # A copied payment line or reference must never settle a different order,
        # including when the destination uses a non-Revolut payment method.
        references = [value.get("transaction_id") for value in payments.values()
                      if value.get("transaction_id")]
        matching_operations = operation_model.search([
            "|",
            ("payment_line_uuid", "in", list(payments)),
            ("revolut_payment_id", "in", references),
        ]) if payments else operation_model.browse()
        if any(item.order_uuid != order_uuid or item.company_id != session.company_id
               for item in matching_operations):
            raise UserError(_("A Revolut payment belongs to another POS order."))
        if any(
            value.get("transaction_id") == item.revolut_payment_id
            and value.get("uuid") != item.payment_line_uuid
            for item in matching_operations if item.revolut_payment_id
            for value in payments.values()
        ):
            raise UserError(_("A Revolut payment reference belongs to another payment line."))
        if not operations:
            if has_revolut_line and (
                order.get("state") not in {"draft", "cancel"}
                or any(value.get("payment_status") == "done" for value in payments.values()
                       if self.env["pos.payment.method"].browse(value.get("payment_method_id")).use_payment_terminal == "revolut")
            ):
                raise UserError(_("The Revolut payment has not been verified."))
            return operation_model.browse()

        latest_by_line = {}
        for operation in operations:
            latest_by_line[operation.payment_line_uuid] = operation
        latest = operation_model.browse([item.id for item in latest_by_line.values()])
        exposed = latest.filtered(lambda operation: not operation.retry_safe or operation.state == "verified")
        if order.get("is_refund") and exposed:
            raise UserError(_("A Revolut charge cannot settle a refund document."))
        verified = operation_model.browse()
        # A cancelled attempt leaves history, but no cart to compare.
        if exposed:
            current_snapshot = operation_model._normalize_financial_snapshot(order, native_order=True)
        for operation in exposed:
            if operation.pos_order_id and operation.pos_order_id != existing_order:
                raise UserError(_("This Revolut payment already belongs to another POS order."))
            if not operation.financial_snapshot:
                raise UserError(_(
                    "The original Revolut order contents are unavailable. "
                    "Reconcile this payment before completing the sale."
                ))
            if current_snapshot != operation._revolut_expected_snapshot():
                raise UserError(_(
                    "The order changed while Revolut payment was pending. "
                    "Reconcile it before completing the sale."
                ))
            if operation.state != "verified" and order.get("state") != "draft":
                raise UserError(_(
                    "This order has an unresolved Revolut payment and cannot be completed."
                ))
            payment = payments.get(operation.payment_line_uuid)
            if not payment:
                raise UserError(_("The Revolut payment line is missing."))
            _normalized, payment_minor = operation_model.normalize_amount(
                session.currency_id, payment.get("amount")
            )
            if (
                payment.get("payment_method_id") != operation.payment_method_id.id
                or operation.currency_id != session.currency_id
                or operation.pos_session_id != session
                or operation.pos_config_id != session.config_id
                or operation.payment_method_id.company_id != session.company_id
                or payment_minor != (operation._revolut_paid_minor() if operation.state == "verified" else operation.amount_minor)
            ):
                raise UserError(_("The Revolut amount, currency, or POS ownership is invalid."))
            if operation.state != "verified":
                if payment.get("payment_status") == "done":
                    raise UserError(_("The Revolut payment has not been verified."))
                continue
            if (
                payment.get("payment_status") != "done"
                or payment.get("transaction_id") != operation.revolut_payment_id
            ):
                raise UserError(_("The Revolut payment details do not match verification."))
            verified |= operation

        verified_uuids = set(verified.mapped("payment_line_uuid"))
        for payment in payments.values():
            method = self.env["pos.payment.method"].browse(payment.get("payment_method_id"))
            if method.use_payment_terminal == "revolut" and (
                order.get("state") not in {"draft", "cancel"} or payment.get("payment_status") == "done"
            ) and payment["uuid"] not in verified_uuids:
                raise UserError(_("The Revolut payment has not been verified."))
        return verified

    def _link_revolut_settlement(self, operations, refunds):
        self.ensure_one()
        ReturnAllocation(self.env).link_settled_refunds(
            refunds or self.env["pos.revolut.refund.operation"].browse(), self
        )
        for operation in operations:
            payment = self.payment_ids.filtered(
                lambda item: item.uuid == operation.payment_line_uuid
            )
            if len(payment) != 1:
                raise UserError(_("The verified Revolut payment was not saved on the order."))
            payment.write({
                "transaction_id": operation.revolut_payment_id,
                "payment_ref_no": operation.revolut_order_id,
                "revolut_order_id": operation.revolut_order_id,
                "revolut_payment_intent_id": operation.revolut_payment_intent_id,
                "revolut_operation_id": operation.id,
            })
            operation.write({
                "pos_order_id": self.id,
                "pos_payment_id": payment.id,
                "blocking_order_key": False,
            })

    def _get_refunded_orders(self, order):
        # Pinned Odoo traverses raw lines here before calling _process_order.
        ReturnAllocation(self.env).preflight_order_lines(order)
        return super()._get_refunded_orders(order)

    def _process_order(self, order, existing_order):
        with _revolut_mutation(self.env) as mutation:
            if existing_order:
                _moving, related = existing_order._revolut_table_move_orders(order)
                if order.get("uuid") and order["uuid"] != existing_order.uuid:
                    # Native Restaurant lookup can choose a destination-table
                    # draft instead of the submitted UUID. Include that source
                    # before locking the selected order's session as well.
                    related |= self.sudo().search([("uuid", "=", order["uuid"])])
                ReturnAllocation(self.env).acquire_native_mutation(
                    existing_order, order, related_orders=related,
                )
                mutation.watch(existing_order | related)
                if existing_order._revolut_return_source() and isinstance(order.get("lines", []), list):
                    # A restored native 18 draft can retain local line IDs
                    # after the server has saved the same UUID. Treat that
                    # replay as an update only within its original return.
                    saved_lines = {line.uuid: line.id for line in existing_order.lines}
                    order = dict(order)
                    order["lines"] = [
                        (1, saved_lines[command[2]["uuid"]], command[2])
                        if (isinstance(command, (list, tuple)) and len(command) == 3
                            and command[0] == 0 and isinstance(command[2], dict)
                            and command[2].get("uuid") in saved_lines)
                        else command for command in order.get("lines", [])
                    ]
            else:
                ReturnAllocation(self.env).acquire_native_creation([order])
            effective = self._revolut_effective_order_values(order,existing_order)
            refunds = ReturnAllocation(self.env).validate_settlement(
                effective, existing_order, self._revolut_payment_values(order, existing_order)
            )
            if refunds is None:
                self._validate_revolut_settlement(effective, existing_order)
            if (existing_order and order.get("lines") and existing_order._revolut_has_sale_adjustment()
                    and existing_order._revolut_has_exposure()):
                # Ignore only a replay of the native gross on a line whose
                # reserved gross differs. Other edits keep the normal checks.
                by_id = {line.id: line for line in existing_order.lines}
                commands = []
                for command in order["lines"]:
                    line = by_id.get(command[1]) if command[0] == 1 else None
                    if line and line._revolut_is_native_gross_replay(command[2].get("price_subtotal_incl")):
                        values = dict(command[2])
                        values.pop("price_subtotal_incl")
                        command = [command[0], command[1], values]
                    commands.append(command)
                order = dict(order, lines=commands)
            order_id = super()._process_order(order, existing_order)
            mutation.watch(self.browse(order_id))
            return order_id


class PosOrderLine(models.Model):
    _inherit = "pos.order.line"

    def _revolut_is_native_gross_replay(self, gross):
        if type(gross) not in (int, float) or gross == self.price_subtotal_incl:
            return False
        native = self._compute_amount_line_all()["price_subtotal_incl"]
        return (self.currency_id.compare_amounts(self.price_subtotal_incl, native) != 0
                and self.currency_id.compare_amounts(gross, native) == 0)

    def _get_discount_amount(self):
        amount = super()._get_discount_amount()
        if not self.order_id._revolut_has_sale_adjustment():
            return amount
        # The allocated gross includes a separate sale adjustment. Remove
        # its contribution from Odoo's percentage discount calculation.
        native = self._compute_amount_line_all()["price_subtotal_incl"]
        if not self.currency_id.compare_amounts(self.price_subtotal_incl, native):
            return amount
        return amount + (self.price_subtotal_incl - native)

    # Persist the authorized tax evidence on Odoo 18 as well. Native invoice
    # tax projection is adapted separately at the accounting boundary.
    extra_tax_data = fields.Json()

    @api.model
    def _load_pos_data_fields(self, config_id):
        return list(dict.fromkeys(super()._load_pos_data_fields(config_id) + ["extra_tax_data"]))

    _REVOLUT_MUTATION_FIELDS = {
        "uuid", "order_id", "company_id", "product_id", "qty", "price_unit", "discount",
        "tax_ids", "price_subtotal", "price_subtotal_incl", "refunded_orderline_id",
        "extra_tax_data", "combo_parent_id", "combo_item_id",
        "price_extra", "price_type", "attribute_value_ids", "custom_attribute_value_ids",
    }
    _REVOLUT_REWARD_MUTATION_FIELDS = {
        "reward_id", "is_reward_line", "reward_identifier_code", "points_cost", "coupon_id",
    }

    @api.model_create_multi
    def create(self, vals_list):
        with _revolut_mutation(self.env) as mutation:
            orders = self.env["pos.order"].browse([
                values["order_id"] for values in vals_list if values.get("order_id")
            ])
            ReturnAllocation(self.env).acquire_native_line_mutation(orders, [
                values["refunded_orderline_id"] for values in vals_list if values.get("refunded_orderline_id")
            ], values=vals_list)
            mutation.watch(orders)
            lines = super().create(vals_list)
            mutation.watch(lines.order_id)
            return lines

    def write(self, values):
        if not (self._REVOLUT_MUTATION_FIELDS | self._REVOLUT_REWARD_MUTATION_FIELDS).intersection(values):
            return super().write(values)
        self.check_access("write")
        with _revolut_mutation(self.env) as mutation:
            target = self.env["pos.order"].browse(values.get("order_id"))
            ReturnAllocation(self.env).acquire_native_line_mutation(self.order_id | target, [
                values["refunded_orderline_id"]
            ] if values.get("refunded_orderline_id") else [], values=values)
            mutation.watch(self.order_id | target)
            mutation.watch_lines(self)
            result = super().write(values)
            mutation.watch(self.order_id)
            return result

    def unlink(self):
        self.check_access("unlink")
        with _revolut_mutation(self.env) as mutation:
            mutation.watch(self.order_id)
            if any(order._revolut_has_exposure() for order in self.order_id):
                raise UserError(_("An exposed Revolut order line cannot be deleted."))
            return super().unlink()
