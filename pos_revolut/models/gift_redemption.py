from collections import defaultdict

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import float_compare

from .cart_authorization import _authority_internal, _authority_mutation


_GIFT_PROGRAMS = ('gift_card', 'ewallet')
_SETTLED_POS_STATES = ('paid', 'done', 'invoiced')
_TRACKED = 'revolut_gift_redemption_tracked'


class PosOrder(models.Model):
    _inherit = 'pos.order'

    revolut_gift_redemption_tracked = fields.Boolean(readonly=True, copy=False)

    @api.model_create_multi
    def create(self, vals_list):
        if not _authority_internal(self.env) and (
            self.env.context.get(f'default_{_TRACKED}') or any(_TRACKED in values for values in vals_list)
        ):
            raise AccessError(_('Gift redemption tracking is recorded by the server.'))
        return super().create(vals_list)

    def write(self, values):
        if _TRACKED in values and not _authority_internal(self.env):
            raise AccessError(_('Gift redemption tracking is recorded by the server.'))
        return super().write(values)

    def _revolut_check_gift_redemptions(self, *, dispatch=False):
        """Keep the stored value available until native loyalty records its debit."""
        if 'coupon_id' not in self.env['pos.order.line']._fields:
            return
        requested = defaultdict(float)
        for line in self.sudo().lines:
            if (line.is_reward_line and line.coupon_id and line.qty > 0 and line.price_unit < 0
                    and line.points_cost > 0 and line.reward_id.program_id.program_type in _GIFT_PROGRAMS):
                requested[line.coupon_id.id, line.order_id.id] += line.points_cost
        if not requested:
            return

        cards = self.env['loyalty.card'].sudo().browse(sorted({card_id for card_id, _ in requested}))
        cards.flush_recordset(['points'])
        # A write lock makes a stale repeatable-read transaction retry, even
        # though the balance itself is left for native loyalty to update.
        for card in cards:
            self.env.cr.execute('UPDATE loyalty_card SET points = points WHERE id = %s', [card.id])

        exposures = ['|', ('retry_safe', '=', False), ('state', '=', 'verified')]
        claims = self.env['pos.order.line'].sudo()._read_group([
            ('coupon_id', 'in', cards.ids), ('is_reward_line', '=', True),
            ('qty', '>', 0), ('price_unit', '<', 0), ('points_cost', '>', 0),
            ('reward_id.program_id.program_type', 'in', _GIFT_PROGRAMS),
            ('order_id.is_refund', '=', False),
            '|', ('order_id', 'in', self.ids), '|',
            '&', ('order_id.state', 'in', _SETTLED_POS_STATES), (f'order_id.{_TRACKED}', '=', True),
            '&', ('order_id.state', '=', 'draft'),
            ('order_id.revolut_authorization_id.operation_ids', 'any', exposures),
        ], ['coupon_id', 'order_id'], ['points_cost:sum'])
        # Posted native orders are only tracked from the new settlement guard
        # onward. Historical orders may legitimately lack loyalty history.
        # Native loyalty updates card points and its per-order debit history
        # together. A completed debit should never reduce availability twice.
        debits = {
            (card.id, order_id): used
            for card, order_id, used in self.env['loyalty.history'].sudo()._read_group([
                ('card_id', 'in', cards.ids), ('order_model', '=', 'pos.order'),
                ('order_id', 'in', list({order.id for _, order, _ in claims})), ('used', '>', 0),
            ], ['card_id', 'order_id'], ['used:sum'])
        } if claims else {}
        pending = defaultdict(float)
        own = {}
        for card, order, points in claims:
            key = (card.id, order.id)
            own[key] = max(0, points - debits.get(key, 0))
            pending[card.id] += own[key]

        for key, cost in requested.items():
            card_id = key[0]
            held_elsewhere = max(0, pending[card_id] - own.get(key, 0))
            required = max(0, cost - debits.get(key, 0)) + held_elsewhere
            # Leave native non-Revolut balance validation in place when no
            # other checkout holds this card, including same-order top-ups.
            if (dispatch or held_elsewhere) and float_compare(
                required, cards.browse(card_id).points, precision_digits=2,
            ) > 0:
                raise UserError(_('This gift card or wallet balance is reserved by another POS checkout or no longer available.'))

        if not dispatch:
            tracked_orders = self.sudo().browse(list({order_id for _, order_id in requested}))
            with _authority_mutation(self.env):
                tracked_orders.write({_TRACKED: True})
