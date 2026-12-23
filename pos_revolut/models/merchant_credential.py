"""Administrator-owned company authority for server-side Merchant credentials."""

import logging
import os
import re

from psycopg2 import Error as DatabaseError

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


REFERENCE_PATTERN = re.compile(r"ODOO_REVOLUT_SECRET_[A-Z0-9_]+\Z")


class _CredentialRpcLogFilter(logging.Filter):
    def filter(self, record):
        # Odoo logs RPC arguments before authorization or field validation.
        if (record.msg == "call %s.%s(%s)" and isinstance(record.args, tuple)
                and len(record.args) == 3
                and getattr(record.args[0], "_name", None) == "pos.revolut.merchant.credential"):
            record.args = (*record.args[:2], "[credential arguments redacted]")
        return True


logging.getLogger("odoo.service.model").addFilter(_CredentialRpcLogFilter())


class PosRevolutMerchantCredential(models.Model):
    _name = "pos.revolut.merchant.credential"
    _description = "Revolut Merchant Credential Authority"

    company_id = fields.Many2one("res.company", required=True, ondelete="restrict", index=True)
    environment = fields.Selection(
        [("sandbox", "Sandbox"), ("production", "Production")], required=True
    )
    secret_reference = fields.Char(
        required=True, copy=False,
        help="Use a unique reference beginning with ODOO_REVOLUT_SECRET_. For an environment "
             "variable authority, use the exact server variable name.",
    )
    source = fields.Selection(
        [("environment", "Environment variable"), ("database", "Database")],
        required=True, default="environment", copy=False, string="Credential Source",
        help="Choose Database on Odoo.sh. Database credentials are included in backups.",
    )
    secret_key = fields.Char(copy=False, groups=".", exportable=False, prefetch=False)
    secret_key_input = fields.Char(
        string="Merchant API Key", compute="_compute_secret_key_input", readonly=False,
        groups="base.group_system", exportable=False,
    )
    revoked = fields.Boolean(default=False, copy=False)

    _unique_reference = models.Constraint(
        "UNIQUE(secret_reference)",
        "A Revolut Merchant credential can be assigned to only one company.",
    )

    @api.constrains("secret_reference")
    def _check_reference(self):
        for credential in self:
            if not REFERENCE_PATTERN.fullmatch(credential.secret_reference or ""):
                raise ValidationError(_("The Revolut credential reference is invalid."))

    def _compute_secret_key_input(self):
        # The form accepts a key on creation. Reads, including web_save, never return it.
        for credential in self:
            credential.secret_key_input = False

    @api.model
    def default_get(self, fields_list):
        return super().default_get([
            name for name in fields_list if name not in ("secret_key", "secret_key_input")
        ])

    def _resolve_secret(self):
        self.ensure_one()
        credential = self.sudo()
        if credential.revoked:
            raise UserError(_("The original Revolut credential has been revoked."))
        secret = (credential.secret_key if credential.source == "database"
                  else os.environ.get(credential.secret_reference))
        if not secret:
            raise UserError(_("The Revolut credential is not available on the Odoo server."))
        return secret

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Only a system administrator can authorize Revolut credentials."))
        default_source = self.default_get(["source"]).get("source")
        metadata, keys = [], []
        for values in vals_list:
            values = dict(values)
            if "secret_key" in values:
                raise AccessError(_("Use the Merchant API Key field to enter a Revolut key."))
            source = values.setdefault("source", default_source)
            key = values.pop("secret_key_input", False)
            if source == "database":
                if not isinstance(key, str) or not key.strip() or "\r" in key or "\n" in key:
                    raise ValidationError(_("Enter a valid Revolut Merchant API key."))
            elif key:
                raise ValidationError(_("An environment variable authority cannot store an API key."))
            metadata.append(values)
            keys.append(key)

        context = dict(self.env.context)
        context.pop("default_secret_key", None)
        context.pop("default_secret_key_input", None)
        with self.env.cr.savepoint():
            credentials = super(PosRevolutMerchantCredential, self.with_context(context)).create(metadata)
            if any(keys):
                # Share the ORM transaction while keeping the key out of Odoo's
                # SQL debug and failed-query logs.
                try:
                    with self.env.cr.connection.cursor() as secret_cursor:
                        for credential, key in zip(credentials, keys):
                            if key:
                                secret_cursor.execute(
                                    "UPDATE pos_revolut_merchant_credential SET secret_key = %s WHERE id = %s",
                                    [key, credential.id],
                                )
                except DatabaseError:
                    raise ValidationError(_("The Revolut Merchant API key could not be stored.")) from None
                credentials.invalidate_recordset(["secret_key"], flush=False)
        return credentials

    def write(self, values):
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Only a system administrator can authorize Revolut credentials."))
        if {"company_id", "environment", "secret_reference", "source",
            "secret_key", "secret_key_input"}.intersection(values):
            raise ValidationError(_("Revolut credential authority is immutable. Create a new authority for rotation."))
        return super().write(values)

    def unlink(self):
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Only a system administrator can authorize Revolut credentials."))
        return super().unlink()

    @api.model
    def _for_snapshot(self, company_id, environment, secret_reference):
        """Resolve only the exact administrator-owned authority, never context."""
        credential = self.sudo().search([
            ("company_id", "=", company_id),
            ("environment", "=", environment),
            ("secret_reference", "=", secret_reference),
        ], limit=1)
        if not credential:
            raise UserError(_(
                "Revolut credential authority is not configured for this company. "
                "Ask a system administrator to verify and authorize the Merchant account."
            ))
        return credential
