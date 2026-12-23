import logging
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, ROUND_HALF_UP
from datetime import timedelta

from psycopg2.errors import DeadlockDetected, SerializationFailure

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from .financial_snapshot import normalize_snapshot
from .return_allocation import ReturnAllocation


_logger = logging.getLogger(__name__)
_TIP_EVIDENCE_CURSOR = ContextVar("revolut_tip_evidence_cursor", default=None)
ACTIVE_INTENT_STATES = ("pending", "processing")
FINAL_INTENT_STATES = ("completed", "cancelled", "failed")
NEGATIVE_PAYMENT_STATES = ("declined", "failed", "cancelled")
_PAYMENT_PENDING_STATES = (
    "pending", "authentication_challenge", "authentication_verified",
    "authorisation_started", "authorisation_passed", "authorised", "capture_started",
    "declining", "cancelling", "failing",
)


def _payment_record_defaults(model, field_names):
    # Financial records use their declared defaults, including when a cashier
    # starts the operation. Neither request nor saved user defaults apply.
    defaults = {}
    for name in field_names:
        field = model._fields.get(name)
        if field and field.default:
            value = field.convert_to_cache(field.default(model), model, validate=False)
            defaults[name] = field.convert_to_write(value, model)
    return defaults


def matches_payment_intent(intent, intent_id, order_id):
    """Check before order discovery and again against the locked attempt."""
    return (intent.get("id") == intent_id and intent.get("order_id") == order_id
            and intent.get("state") in ACTIVE_INTENT_STATES + FINAL_INTENT_STATES)


@contextmanager
def _tip_evidence_write(env):
    token = _TIP_EVIDENCE_CURSOR.set(env.cr)
    try:
        yield
    finally:
        _TIP_EVIDENCE_CURSOR.reset(token)


class PosRevolutPaymentOperation(models.Model):
    _name = "pos.revolut.payment.operation"
    _inherit = ["pos.revolut.financial.operation.mixin"]
    _description = "Revolut POS Payment Operation"
    _order = "id desc"

    @api.model
    def default_get(self, fields_list):
        return _payment_record_defaults(self, fields_list)

    payment_method_id = fields.Many2one(
        "pos.payment.method", required=True, ondelete="restrict", index=True
    )
    company_id = fields.Many2one(
        "res.company", required=True, ondelete="restrict", index=True
    )
    pos_config_id = fields.Many2one(
        "pos.config", required=True, ondelete="restrict", index=True
    )
    pos_session_id = fields.Many2one(
        "pos.session", required=True, ondelete="restrict", index=True
    )
    pos_order_id = fields.Many2one(
        "pos.order", readonly=True, ondelete="restrict", index=True
    )
    pos_payment_id = fields.Many2one(
        "pos.payment", readonly=True, ondelete="restrict", index=True
    )
    order_uuid = fields.Char(required=True, readonly=True, index=True)
    payment_line_uuid = fields.Char(required=True, readonly=True, index=True)
    attempt_number = fields.Integer(required=True, default=1, readonly=True)
    previous_operation_id = fields.Many2one(
        "pos.revolut.payment.operation", readonly=True, ondelete="restrict"
    )
    amount = fields.Monetary(
        required=True, readonly=True, currency_field="currency_id"
    )
    amount_minor = fields.Integer(required=True, readonly=True)
    # An order-only payment may still capture. Keep it across failed reads,
    # without assigning a declined sibling permanently to the terminal intent.
    provisional_payment_id = fields.Char(readonly=True, copy=False)
    # A Merchant order can show a charge before its payment detail agrees.
    # This blocks release only. It never credits a tender or proves a tip.
    capture_observed = fields.Boolean(readonly=True, copy=False)
    captured_amount_minor = fields.Integer(readonly=True, copy=False)
    captured_payment_created_at = fields.Datetime(readonly=True, copy=False)
    gross_amount_minor = fields.Integer(readonly=True, copy=False)
    terminal_tip_minor = fields.Integer(readonly=True, copy=False)
    terminal_tip_evidence = fields.Json(readonly=True, copy=False)
    report_run_id = fields.Char(readonly=True, copy=False)
    report_run_history = fields.Json(readonly=True, copy=False)
    report_claim = fields.Char(readonly=True, copy=False)
    report_claimed_at = fields.Datetime(readonly=True, copy=False)
    currency_id = fields.Many2one(
        "res.currency", required=True, readonly=True, ondelete="restrict"
    )
    currency_code = fields.Char(required=True, readonly=True)
    environment = fields.Selection(
        [("sandbox", "Sandbox"), ("production", "Production")],
        required=True,
        readonly=True,
    )
    location_id = fields.Char(required=True, readonly=True)
    terminal_id = fields.Char(required=True, readonly=True)
    fulfilment_type = fields.Selection(
        [("eat_in", "Eat In"), ("take_away", "Take Away")],
        required=True,
        readonly=True,
    )
    secret_reference = fields.Char(required=True, readonly=True)
    credential_id = fields.Many2one(
        "pos.revolut.merchant.credential", readonly=True, copy=False,
        ondelete="restrict",
    )
    state = fields.Selection(
        [
            ("created", "Created"),
            ("dispatching_order", "Creating Revolut Order"),
            ("order_created", "Revolut Order Created"),
            ("dispatching_intent", "Pushing to Terminal"),
            ("pending", "Waiting for Terminal"),
            ("verified", "Verified"),
            ("declined", "Declined"),
            ("failed", "Failed"),
            ("cancelled", "Cancelled"),
            ("unresolved", "Unresolved"),
        ],
        required=True,
        default="created",
        readonly=True,
        index=True,
    )
    revolut_order_id = fields.Char(readonly=True, index=True)
    revolut_payment_intent_id = fields.Char(readonly=True, index=True)
    revolut_payment_id = fields.Char(readonly=True, index=True)
    provider_state = fields.Char(readonly=True)
    retry_safe = fields.Boolean(readonly=True)
    local_outcome = fields.Selection(
        [("interrupted", "Interrupted"), ("timed_out", "Timed Out")], readonly=True
    )
    verified_at = fields.Datetime(readonly=True)
    financial_snapshot = fields.Json(readonly=True)
    next_reconcile_at = fields.Datetime(
        readonly=True, index=True, default=fields.Datetime.now
    )
    reconcile_failures = fields.Integer(readonly=True, default=0)
    blocking_order_key = fields.Char(readonly=True)
    blocking_terminal_key = fields.Char(readonly=True)

    _sql_constraints = [
        ("unique_logical_start",
            "UNIQUE(company_id, order_uuid, payment_line_uuid, attempt_number)",
            "A Revolut payment attempt can only be created once.",
        ),
        ("unique_replacement",
            "UNIQUE(previous_operation_id)", "A Revolut attempt can only be replaced once."
        ),
        ("unique_blocking_order",
            "UNIQUE(blocking_order_key)",
            "Another Revolut operation already blocks this order.",
        ),
        ("unique_blocking_terminal",
            "UNIQUE(blocking_terminal_key)",
            "Another unresolved payment is using this Revolut terminal.",
        ),
        ("unique_revolut_order",
            "UNIQUE(revolut_order_id)", "A Revolut order can only be linked once."
        ),
        ("unique_revolut_intent",
            "UNIQUE(revolut_payment_intent_id)",
            "A Revolut payment intent can only be linked once.",
        ),
        ("unique_revolut_payment",
            "UNIQUE(revolut_payment_id)",
            "A verified Revolut payment can only be linked once.",
        ),
        ("unique_pos_payment",
            "UNIQUE(pos_payment_id)",
            "A verified Revolut operation can only settle one POS payment.",
        ),
        ("terminal_tip_amounts",
            "CHECK(COALESCE(terminal_tip_minor, 0) >= 0 "
            "AND (COALESCE(captured_amount_minor, 0) = 0 OR captured_amount_minor >= amount_minor) "
            "AND (COALESCE(gross_amount_minor, 0) = 0 OR "
            "(captured_amount_minor IS NOT NULL AND terminal_tip_minor IS NOT NULL "
            "AND gross_amount_minor = captured_amount_minor "
            "AND gross_amount_minor = amount_minor + terminal_tip_minor)))",
            "Verified terminal tips must explain the captured gross above the requested base.",
        ),
    ]

    _IMMUTABLE_FIELDS = {
        "attempt_number",
        "previous_operation_id",
        "payment_method_id",
        "company_id",
        "pos_config_id",
        "pos_session_id",
        "order_uuid",
        "payment_line_uuid",
        "amount",
        "amount_minor",
        "currency_id",
        "currency_code",
        "environment",
        "location_id",
        "terminal_id",
        "fulfilment_type",
        "secret_reference",
        "credential_id",
        "financial_snapshot",
    }

    def _check_revolut_register_access(self):
        self.ensure_one()
        # Internal records have no cashier ACL. Use sudo only to resolve frozen
        # identity, then enforce native rules and entitlement as the RPC caller.
        identity = self.sudo()
        config = self.env["pos.config"].browse(identity.pos_config_id.id)
        session = self.env["pos.session"].browse(identity.pos_session_id.id)
        orders = identity.pos_order_id | self.env["pos.order"].sudo().search([
            ("company_id", "=", identity.company_id.id), ("uuid", "=", identity.order_uuid),
        ])
        config._check_revolut_register_access(session=session)
        for order in orders:
            config._check_revolut_register_access(order=order)

    @api.model
    def _lock_order(self, company_id, order_uuid):
        # The row is updated by both payment start and POS checkout. Under
        # Odoo's repeatable-read isolation, a competing stale transaction gets
        # a serialization failure and must retry with a fresh snapshot.
        self.env.cr.execute(
            "INSERT INTO pos_revolut_order_lock "
            "(company_id, order_uuid, create_uid, write_uid, create_date, write_date) "
            "VALUES (%s, %s, %s, %s, NOW() AT TIME ZONE 'UTC', NOW() AT TIME ZONE 'UTC') "
            "ON CONFLICT (company_id, order_uuid) DO UPDATE "
            "SET write_date = NOW() AT TIME ZONE 'UTC'",
            [company_id, order_uuid, self.env.uid, self.env.uid],
        )

    @api.model
    def _cron_reconcile_payments(self, batch_size=50):
        # Missing provider IDs require authoritative manual association. They
        # must never cause a replacement order or intent dispatch.
        domain = [
            ("state", "in", ["pending", "unresolved", "dispatching_intent"]),
            ("revolut_order_id", "!=", False),
            ("revolut_payment_intent_id", "!=", False),
            ("next_reconcile_at", "<=", fields.Datetime.now()),
        ]
        if self.env["pos.payment.method"]._revolut_environment_blocked("production"):
            # Apply before the batch limit so copied live attempts cannot
            # indefinitely occupy every slot ahead of sandbox observations.
            domain.append(("environment", "=", "sandbox"))
        operations = self.sudo().search(
            domain,
            order="next_reconcile_at, id",
            limit=max(1, min(int(batch_size), 50)),
        )
        for operation in operations:
            payment_method = operation.payment_method_id.sudo().with_company(
                operation.company_id
            )
            if payment_method._revolut_environment_blocked(operation.environment):
                continue
            try:
                payment_method.revolut_poll_payment(
                    operation.id, operation.order_uuid, operation.payment_line_uuid
                )
            except (SerializationFailure, DeadlockDetected):
                # The observer already attempted recovery under its original
                # token. Never apply an unfenced fallback after that scope
                # closes, or change the schedule when no claim was acquired.
                _logger.warning("Revolut payment operation %s could not be rescheduled after a transaction conflict; retains its previous schedule", operation.id)

    def _revolut_deployment_terminal_states(self):
        return {"verified", "declined", "failed", "cancelled"}

    def write(self, values):
        legacy_binding = (
            "credential_id" in values
            and self.env.context.get("_revolut_authorize_legacy_credential")
            and self.env.user.has_group("base.group_system")
        )
        if legacy_binding:
            for operation in self:
                if operation.credential_id:
                    raise ValidationError(_("The Revolut attempt already has credential authority."))
                credential = self.env["pos.revolut.merchant.credential"]._for_snapshot(
                    operation.company_id.id, operation.environment, operation.secret_reference
                )
                if (credential.id != values["credential_id"]
                        or operation.payment_method_id.company_id != operation.company_id):
                    raise ValidationError(_("The Revolut attempt does not match this credential authority."))
        evidence_fields = {
            "provisional_payment_id", "capture_observed", "captured_amount_minor", "captured_payment_created_at",
            "gross_amount_minor", "terminal_tip_minor", "terminal_tip_evidence",
            "report_run_id", "report_run_history", "report_claim", "report_claimed_at",
        }
        if evidence_fields.intersection(values) and _TIP_EVIDENCE_CURSOR.get() is not self.env.cr:
            raise ValidationError(_("Terminal tip evidence is recorded only by server reconciliation."))
        for operation in self:
            for name in {"capture_observed", "captured_amount_minor", "captured_payment_created_at",
                         "gross_amount_minor", "terminal_tip_evidence"}.intersection(values):
                if operation[name] and values[name] != operation[name]:
                    raise ValidationError(_("Captured payment and tip evidence are immutable."))
            if operation.gross_amount_minor and "terminal_tip_minor" in values and values["terminal_tip_minor"] != operation.terminal_tip_minor:
                raise ValidationError(_("Verified terminal tip evidence is immutable."))
        if (self._IMMUTABLE_FIELDS - ({"credential_id"} if legacy_binding else set())).intersection(values):
            raise ValidationError(_("Revolut payment operation details are immutable."))
        reference_fields = {
            "revolut_order_id",
            "revolut_payment_intent_id",
            "revolut_payment_id",
            "pos_order_id",
            "pos_payment_id",
        }
        for operation in self:
            for field_name in reference_fields.intersection(values):
                old_value = operation[field_name]
                if operation._fields[field_name].type == "many2one":
                    old_value = old_value.id
                if old_value and values[field_name] != old_value:
                    raise ValidationError(
                        _("Persisted Revolut transaction references are immutable.")
                    )
        return super().write(values)

    def unlink(self):
        self.check_access("unlink")
        raise UserError(_("Retain Revolut payment history for reconciliation and safe tender recovery."))

    @api.model_create_multi
    def create(self, vals_list):
        if any({"provisional_payment_id", "capture_observed", "captured_amount_minor", "captured_payment_created_at", "gross_amount_minor",
                "terminal_tip_minor", "terminal_tip_evidence", "report_run_id",
                "report_run_history", "report_claim", "report_claimed_at"}.intersection(values)
               for values in vals_list):
            raise ValidationError(_("Terminal tip evidence cannot be supplied when creating an operation."))
        credentials = self.env["pos.revolut.merchant.credential"]
        for values in vals_list:
            method = self.env["pos.payment.method"].sudo().browse(values["payment_method_id"])
            if method.company_id.id != values["company_id"]:
                raise ValidationError(_("The payment method company does not match the Revolut attempt."))
            credential = credentials._for_snapshot(
                values["company_id"], values["environment"], values["secret_reference"]
            )
            if values.get("credential_id") and values["credential_id"] != credential.id:
                raise ValidationError(_("The Revolut attempt does not match its credential authority."))
            values["credential_id"] = credential.id
        return super().create(vals_list)

    def action_revolut_authorize_legacy_credential(self):
        """Administrator attestation after independently reviewing old evidence."""
        if not self.env.user.has_group("base.group_system"):
            raise ValidationError(_("Only a system administrator can authorize historical Revolut attempts."))
        for operation in self.sudo():
            credential = self.env["pos.revolut.merchant.credential"]._for_snapshot(
                operation.company_id.id, operation.environment, operation.secret_reference
            )
            # Historical operations have no direct write ACL. Apply the
            # administrator-approved binding with server authority only after
            # the group and exact frozen-credential checks above.
            operation.with_context(_revolut_authorize_legacy_credential=True).write({
                "credential_id": credential.id
            })

    def _revolut_paid_minor(self):
        self.ensure_one()
        return self.gross_amount_minor if self.authorization_id else self.amount_minor

    def _apply_payment_observation(self, kind, evidence=None):
        """Apply provider or local evidence to the current locked attempt.

        The caller owns the transaction. In particular, manager association and
        its audit share a transaction, while cashier observations are committed
        by their separate transaction adapter.
        """
        self.ensure_one()
        evidence = evidence or {}
        if kind in {"intent", "payment"} and not isinstance(evidence, dict):
            kind, evidence = "unknown", {}
        ReturnAllocation(self.env).acquire_payment_observation(self)

        if kind.startswith("tip_report_"):
            return self._apply_terminal_tip_observation(kind, evidence)

        if kind.startswith("dispatch_"):
            return self._apply_dispatch_observation(kind, evidence)
        if kind == "association":
            return self._apply_association_observation(evidence)
        if kind == "legacy_final":
            self._recover_legacy_final()
            return self.operation_snapshot(self)
        if kind == "cancel_unclaimed":
            # Explicit cashier cancellation competes with the first dispatch
            # under the same financial locks. Timeouts and missing provider
            # references alone never release a reservation.
            dispatches = self.env["pos.revolut.payment.dispatch"].sudo().search([
                ("operation_id", "=", self.id),
            ])
            before_order = (self.state == "created" and not dispatches
                            and not self.revolut_order_id)
            before_intent = (
                self.state == "order_created" and len(dispatches) == 1
                and dispatches.action == "create_order"
                and dispatches.completed_at and dispatches.outcome == "succeeded"
                and dispatches.provider_reference == self.revolut_order_id
                and self.revolut_order_id
            )
            if ((before_order or before_intent)
                    and not self.revolut_payment_intent_id
                    and not self.revolut_payment_id):
                self.sudo().write({
                    "state": "cancelled", "provider_state": "not_dispatched",
                    "retry_safe": True, "local_outcome": False,
                    "blocking_order_key": False, "blocking_terminal_key": False,
                    "next_reconcile_at": False, "reconcile_failures": 0,
                })
            return self.operation_snapshot(self)
        if kind == "order_capture":
            if not self.capture_observed and not self.retry_safe and self.state != "verified":
                with _tip_evidence_write(self.env):
                    self.sudo().write({"capture_observed": True})
            return self.operation_snapshot(self)
        if kind == "references_unavailable":
            # Missing references were seen before this lock. A dispatch may
            # still be in flight, or a manager may have just linked them and
            # scheduled reconciliation. That earlier read proves no outcome.
            return self.operation_snapshot(self)
        if (self.state == "verified" or self.retry_safe
                or (kind == "timed_out"
                    and self.state in {"declined", "failed", "cancelled"})):
            return self.operation_snapshot(self)
        if kind == "timed_out" and self.state in {
            "created", "dispatching_order", "order_created", "dispatching_intent"
        }:
            # A local wait limit cannot cancel a server request between its
            # committed steps. Preserve the claimable state; the public
            # snapshot still reports unresolved with a timed-out outcome.
            self.sudo().write({
                "local_outcome": "timed_out", "next_reconcile_at": False,
            })
            return self.operation_snapshot(self)

        values = {}
        capture_seen = False
        if kind == "terminal_check_failed":
            # This check precedes every financial dispatch. An older attempt
            # can have a final failure without retry_safe after an upgrade.
            if self.env["pos.revolut.payment.dispatch"].sudo().search_count(
                [("operation_id", "=", self.id)], limit=1
            ) or self.revolut_order_id or self.revolut_payment_intent_id:
                kind = "unknown"
            else:
                values = {"state": "failed", "provider_state": evidence["reason"]}
        elif kind == "intent":
            intent = evidence["intent"]
            if (not matches_payment_intent(intent, self.revolut_payment_intent_id, self.revolut_order_id)
                    or (self.authorization_id and (
                        type(intent.get("amount")) is not int
                        or intent.get("amount") != self.amount_minor
                        or intent.get("currency") != self.currency_code
                        or intent.get("terminal_id") != self.terminal_id
                    ))
                    or (intent.get("payment_id") is not None and (
                        not isinstance(intent["payment_id"], str) or not intent["payment_id"]
                    ))):
                kind = "unknown"
            else:
                state = intent.get("state")
                # Keep the intent's own reference immutable. An order-only
                # candidate remains under observation until its detail resolves.
                payment_id = intent.get("payment_id") or self.revolut_payment_id
                candidate = evidence["order_payment_id"] or self.provisional_payment_id
                if ((self.revolut_payment_id and payment_id != self.revolut_payment_id)
                        or (self.provisional_payment_id and
                            (payment_id or candidate) != self.provisional_payment_id)):
                    kind = "unknown"
                elif payment_id or candidate:
                    values = {"state": "pending", "provider_state": state,
                              "provisional_payment_id": False if payment_id else candidate}
                    if payment_id:
                        values["revolut_payment_id"] = payment_id
                elif state in ACTIVE_INTENT_STATES and evidence["order_state"] == "pending":
                    values = {"state": "pending", "provider_state": state}
                elif state in {"cancelled", "failed"} and evidence["order_state"] == "cancelled":
                    values = {"state": state, "provider_state": state}
                else:
                    # An open order can acquire a late payment. Keep both
                    # reservations until reconciliation has final evidence.
                    kind = "interrupted"
        elif kind == "payment":
            payment = evidence["payment"]
            terminal_capture = bool(self.authorization_id and payment.get("state") in {"captured", "completed"})
            # A terminal-selected tip can already be in the authorised gross
            # before capture. Keep observing it without projecting the excess
            # as a tip or accepting it as payment of the base balance.
            # A declined authorisation can include the same tip. The order
            # and detail already agreed on the exact gross for negatives.
            terminal_amount = terminal_capture or bool(
                self.authorization_id and payment.get("state") in _PAYMENT_PENDING_STATES + NEGATIVE_PAYMENT_STATES
            )
            payment_id = self.revolut_payment_id or self.provisional_payment_id
            matches = (payment_id and payment.get("id") == payment_id
                       and payment.get("order_id") == self.revolut_order_id
                       and payment.get("currency") == self.currency_code)
            capture_seen = matches and payment.get("state") in ("captured", "completed")
            if (not matches
                    or type(payment.get("amount")) is not int
                    or (payment.get("amount") < self.amount_minor if terminal_amount else payment.get("amount") != self.amount_minor)
                    or payment.get("amount") > 2147483647
                    or (self.captured_amount_minor and payment.get("amount") != self.captured_amount_minor)
                    or (self.captured_amount_minor and not terminal_capture)
                    or not isinstance(payment.get("state"), str)):
                kind = "unknown"
            else:
                state = payment.get("state")
                if state in {"captured", "completed"}:
                    if terminal_capture:
                        try:
                            created_at = self._terminal_payment_created_at(payment.get("created_at"))
                        except (ValueError, TypeError):
                            values = {"state": "unresolved", "provider_state": state,
                                      "captured_amount_minor": payment["amount"]}
                        else:
                            values = {"state": "pending", "provider_state": state,
                                      "captured_amount_minor": payment["amount"],
                                      "captured_payment_created_at": created_at}
                    else:
                        values = {"state": "verified", "provider_state": state,
                                  "verified_at": fields.Datetime.now()}
                elif state in NEGATIVE_PAYMENT_STATES:
                    # Report the card outcome immediately. An active terminal
                    # request can still collect money, so keep both reservations.
                    final = evidence["intent_state"] in FINAL_INTENT_STATES
                    values = {"state": state if final else "pending", "provider_state": state}
                elif state in _PAYMENT_PENDING_STATES:
                    # Documented non-final payment states only extend observation;
                    # matching identity, integer amount and currency above remain required.
                    values = {"state": "pending", "provider_state": state}
                else:
                    kind = "unknown"
                if self.provisional_payment_id and (capture_seen or state in NEGATIVE_PAYMENT_STATES):
                    values["provisional_payment_id"] = False
                    if capture_seen or evidence["intent_state"] in FINAL_INTENT_STATES:
                        values["revolut_payment_id"] = payment_id
        if self.capture_observed and values.get("state") in NEGATIVE_PAYMENT_STATES:
            # Even a later, internally consistent decline cannot undo earlier
            # capture evidence. Keep both reservations and the recovery job.
            kind = "interrupted"
        if kind in {"unknown", "interrupted", "timed_out"}:
            failures = self.reconcile_failures + (kind == "interrupted")
            delay = (300 if kind == "unknown" else 30 if kind == "timed_out" else
                     min(60 * 2 ** min(failures - 1, 5), 1800))
            values = {
                "state": "unresolved",
                "local_outcome": kind if kind != "unknown" else False,
                "reconcile_failures": failures,
                "next_reconcile_at": (
                    fields.Datetime.now() + timedelta(seconds=delay)
                    if self.revolut_order_id and self.revolut_payment_intent_id else False
                ),
            }
            _logger.warning("Revolut payment operation %s remains unresolved (%s)", self.id, kind)
        else:
            state = values["state"]
            values["local_outcome"] = False
            if state in {"verified", "declined", "failed", "cancelled"}:
                values.update({"next_reconcile_at": False, "reconcile_failures": 0,
                               "blocking_terminal_key": False,
                               "blocking_order_key": False})
                if state != "verified":
                    values["retry_safe"] = True
            else:
                values.update({
                    "next_reconcile_at": fields.Datetime.now() + timedelta(seconds=30),
                    # A payment found on the order also needs a detail read.
                    # Preserve backoff until that read succeeds.
                    "reconcile_failures": (
                        self.reconcile_failures if kind == "intent" and (
                            values.get("revolut_payment_id") or values.get("provisional_payment_id")
                        ) else 0
                    ),
                })
        if capture_seen:
            # Even a mismatched gross cannot justify taking another payment.
            values["capture_observed"] = True
        with _tip_evidence_write(self.env):
            self.sudo().write(values)
        return self.operation_snapshot(self)

    def _recover_legacy_final(self):
        if self.state not in {"declined", "failed", "cancelled"} or self.retry_safe:
            return
        # Legacy failure labels do not establish that the intent closed
        # and the order agreed. Dispatched attempts need a fresh read.
        pre_dispatch = (
            self.state == "failed"
            and self.provider_state in {"terminal_unavailable", "terminal_check_failed"}
            and not self.revolut_order_id and not self.revolut_payment_intent_id
            and not self.revolut_payment_id
            and not self.env["pos.revolut.payment.dispatch"].sudo().search_count(
                [("operation_id", "=", self.id)], limit=1
            )
        )
        if pre_dispatch:
            self.sudo().write({"retry_safe": True, "blocking_order_key": False,
                               "blocking_terminal_key": False,
                               "next_reconcile_at": False, "reconcile_failures": 0})

    def _apply_dispatch_observation(self, kind, evidence):
        action = kind.removeprefix("dispatch_")
        dispatch = self.env["pos.revolut.payment.dispatch"].sudo().search([
            ("operation_id", "=", self.id), ("action", "=", action)
        ], limit=1)
        if not dispatch:
            raise UserError(_("The Revolut dispatch was not claimed."))
        if evidence.get("uncertain"):
            if not dispatch.completed_at:
                dispatch.write({"completed_at": fields.Datetime.now(),
                                "outcome": "unresolved"})
            if self.state != "verified" and not self.retry_safe:
                return self._apply_payment_observation(
                    evidence.get("cause", "unknown")
                )
            return self.operation_snapshot(self)

        reference = evidence.get("reference")
        if action in {"create_order", "create_intent"}:
            if not isinstance(reference, str) or not reference:
                raise UserError(_("Revolut returned no transaction reference."))
            field_name = ("revolut_order_id" if action == "create_order"
                          else "revolut_payment_intent_id")
            if self[field_name] and self[field_name] != reference:
                raise UserError(_("A different Revolut reference is already linked."))
            if action == "create_intent" and not self.revolut_order_id:
                raise UserError(_("The Revolut order reference is missing."))
            already_linked = bool(self[field_name])
            if not already_linked:
                self.sudo().write({field_name: reference})
            claimed_state = ("dispatching_order" if action == "create_order"
                             else "dispatching_intent")
            if (self.state == claimed_state
                    or (self.state == "unresolved" and not already_linked
                        and self.local_outcome == "timed_out")
                    or (action == "create_order" and self.state == "unresolved"
                        and already_linked and not self.revolut_payment_intent_id)):
                # A local timeout does not refute this claimed request. Its
                # valid acknowledgement may continue the original sequence.
                # A manager's matching order-only association is likewise
                # incomplete evidence and cannot stop the first intent.
                values = {
                    "state": "order_created" if action == "create_order" else "pending",
                    **({"provider_state": evidence.get("state") or "pending"}
                       if action == "create_intent" else {}),
                }
                if action == "create_intent" and not self.next_reconcile_at:
                    values["next_reconcile_at"] = (
                        fields.Datetime.now() + timedelta(seconds=30)
                    )
                self.sudo().write(values)
        dispatch.write({"completed_at": fields.Datetime.now(),
                        "outcome": "succeeded", "provider_reference": reference})
        return self.operation_snapshot(self)

    def _apply_association_observation(self, evidence):
        order_reference = evidence["order_reference"]
        intent_reference = evidence.get("intent_reference")
        if self.state == "verified" or self.retry_safe:
            raise UserError(_("This Revolut attempt already has a final outcome."))
        if self.revolut_order_id and self.revolut_order_id != order_reference:
            raise UserError(_("A different Revolut order is already linked."))
        if (intent_reference and self.revolut_payment_intent_id
                and self.revolut_payment_intent_id != intent_reference):
            raise UserError(_("A different Revolut payment intent is already linked."))
        order = evidence["order"]
        metadata = order.get("metadata")
        if (order.get("id") != order_reference
                or order.get("amount") != self.amount_minor
                or order.get("currency") != self.currency_code
                or order.get("location_id") != self.location_id
                or not isinstance(metadata, dict)
                or metadata.get("pos_order_uuid") != self.order_uuid
                or metadata.get("pos_payment_line_uuid") != self.payment_line_uuid):
            raise UserError(_("The Revolut order does not match the original POS payment."))
        intent = evidence.get("intent")
        if intent_reference and (
            not isinstance(intent, dict)
            or intent.get("id") != intent_reference
            or intent.get("order_id") != order_reference
            or intent.get("amount") != self.amount_minor
            or intent.get("currency") != self.currency_code
            or intent.get("terminal_id") != self.terminal_id
        ):
            raise UserError(_("The Revolut intent does not match the original POS payment."))
        ownership_domain = [("id", "!=", self.id)]
        if intent_reference:
            ownership_domain.append("|")
        ownership_domain.append(("revolut_order_id", "=", order_reference))
        if intent_reference:
            ownership_domain.append(
                ("revolut_payment_intent_id", "=", intent_reference)
            )
        owned = self.sudo().search(ownership_domain, limit=1)
        if owned:
            raise UserError(_("A Revolut reference is already owned by another attempt."))
        # An order-only association confirms the order reference but does not
        # invalidate this request's already claimed creation sequence.
        state = self.state if (
            not intent_reference
            and self.state in {"dispatching_order", "order_created",
                               "dispatching_intent"}
        ) else "unresolved"
        values = {"revolut_order_id": order_reference, "state": state}
        if intent_reference:
            values.update({"revolut_payment_intent_id": intent_reference,
                           "next_reconcile_at": fields.Datetime.now()})
        self.sudo().write(values)
        return self.operation_snapshot(self)

    @api.model
    def _normalize_financial_snapshot(self, data, *, native_order=False):
        """Bound and compare the cart before dispatch and at final settlement."""
        return normalize_snapshot(data, native_order=native_order)

    @api.model
    def normalize_amount(self, currency, amount):
        amount_decimal = Decimal(str(amount))
        exponent = Decimal(1).scaleb(-currency.decimal_places)
        normalized = amount_decimal.quantize(exponent, rounding=ROUND_HALF_UP)
        return normalized, int(normalized.scaleb(currency.decimal_places))

    @api.model
    def operation_snapshot(self, operation):
        public_state = operation.state
        if public_state in {
            "created",
            "dispatching_order",
            "order_created",
            "dispatching_intent",
        }:
            public_state = "unresolved"
        return {
            "operation_id": operation.id,
            "state": public_state,
            "order_id": operation.revolut_order_id or False,
            "payment_intent_id": operation.revolut_payment_intent_id or False,
            "payment_id": operation.revolut_payment_id or False,
            "provider_state": operation.provider_state or False,
            "retry_safe": operation.retry_safe,
            "local_outcome": operation.local_outcome or False,
            "captured_amount_minor": operation.captured_amount_minor,
            "gross_amount_minor": operation.gross_amount_minor,
            "terminal_tip_minor": operation.terminal_tip_minor,
            "awaiting_tip_details": bool(operation.authorization_id and operation.captured_amount_minor and operation.state != "verified"),
        }

class PosRevolutPaymentDispatch(models.Model):
    _name = "pos.revolut.payment.dispatch"
    _description = "Revolut POS Mutating Dispatch Claim"
    _order = "id desc"

    @api.model
    def default_get(self, fields_list):
        return _payment_record_defaults(self, fields_list)

    operation_id = fields.Many2one(
        "pos.revolut.payment.operation",
        required=True,
        readonly=True,
        ondelete="restrict",
        index=True,
    )
    action = fields.Selection(
        [("create_order", "Create Order"), ("create_intent", "Create Intent"),
         ("cancel_intent", "Cancel Intent")],
        required=True,
        readonly=True,
    )
    claimed_at = fields.Datetime(
        required=True, readonly=True, default=fields.Datetime.now
    )
    completed_at = fields.Datetime(readonly=True)
    outcome = fields.Selection(
        [("succeeded", "Succeeded"), ("unresolved", "Unresolved")],
        readonly=True,
    )
    provider_reference = fields.Char(readonly=True)

    _sql_constraints = [
        ("unique_operation_action",
            "UNIQUE(operation_id, action)",
            "A Revolut mutating action can only be claimed once.",
        ),
    ]

    def write(self, values):
        if {"operation_id", "action", "claimed_at"}.intersection(values):
            raise UserError(_("Revolut dispatch claims are immutable."))
        return super().write(values)

    def unlink(self):
        self.check_access("unlink")
        raise UserError(_("Retain Revolut dispatch evidence for reconciliation and safe tender recovery."))


class PosRevolutOrderLock(models.Model):
    _name = "pos.revolut.order.lock"
    _description = "Revolut POS Order Transaction Lock"

    company_id = fields.Many2one("res.company", required=True, ondelete="cascade")
    order_uuid = fields.Char(required=True)

    _sql_constraints = [
        ("unique_order",
            "UNIQUE(company_id, order_uuid)",
            "A POS order can only have one Revolut transaction lock.",
        ),
    ]
