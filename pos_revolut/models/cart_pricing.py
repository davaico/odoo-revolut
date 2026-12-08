"""Canonical native POS prices; called only inside cart preparation's lock."""

from collections import defaultdict
from decimal import Decimal
from math import isfinite
from uuid import uuid4

from odoo import _, Command, fields, models
from odoo.exceptions import UserError
from odoo.tools import float_compare, float_round

from .financial_snapshot import check_line_count_size, decimal_text, normalize_snapshot


def _stamp(records):
    return [[record.id, record.write_date.isoformat() if record.write_date else False]
            for record in records.sorted("id")]


def _tip_tax_policy(taxes):
    """Freeze calculation inputs, without treating a label edit as a tax change."""
    records = taxes | taxes.flatten_taxes_hierarchy()
    return [{"id": tax.id, "company_id": tax.company_id.id,
             "amount": tax.amount, "amount_type": tax.amount_type,
             "sequence": tax.sequence, "price_include": tax.price_include,
             "include_base_amount": tax.include_base_amount,
             "is_base_affected": tax.is_base_affected,
             "type_tax_use": tax.type_tax_use, "tax_scope": tax.tax_scope,
             "tax_group_id": tax.tax_group_id.id, "tax_exigibility": tax.tax_exigibility,
             "children": tax.children_tax_ids.ids,
             "repartition": [{"id": line.id, "factor_percent": line.factor_percent,
                 "repartition_type": line.repartition_type, "document_type": line.document_type,
                 "account_id": line.account_id.id, "tag_ids": sorted(line.tag_ids.ids),
                 "sequence": line.sequence}
                for line in tax.repartition_line_ids.sorted("id")]}
            for tax in records.sorted("id")]


def _conserve_terminal_tip_base(base, gross, currency):
    """Keep native taxes while conserving the independently captured gross."""
    details = base["tax_details"]
    base["manual_tax_amounts"] = {
        str(tax["tax"].id): {
            "tax_amount_currency": tax["tax_amount_currency"]
            * (-1 if tax["is_reverse_charge"] else 1),
            "base_amount_currency": tax["base_amount_currency"],
        } for tax in details["taxes_data"]
    }
    tax_amount = sum(tax["tax_amount_currency"] for tax in details["taxes_data"])
    base["manual_total_excluded_currency"] = currency.round(gross - tax_amount)
    return {"price_subtotal": base["manual_total_excluded_currency"], "price_subtotal_incl": gross}


class PosOrderCartPricing(models.Model):
    _inherit = "pos.order"

    def _revolut_pricing_identity(self):
        self.ensure_one()
        self.check_access("write")
        config = self.session_id.config_id
        if (self.state != "draft" or self.is_refund or self.session_id.state != "opened"
                or self.company_id not in self.env.companies
                or self.company_id != self.session_id.company_id
                or self.config_id != config or self.currency_id != self.session_id.currency_id):
            raise UserError(_("Prepare an open draft sale in its original POS session."))
        if self.pricelist_id and self.pricelist_id not in config._get_available_pricelists():
            raise UserError(_("Select a pricelist available in this Point of Sale."))
        if (self.pricelist_id and (self.pricelist_id.company_id and self.pricelist_id.company_id != self.company_id
                or self.pricelist_id.currency_id != self.currency_id)):
            raise UserError(_("The cart pricelist company or currency is invalid."))
        presets = config.available_preset_ids | config.default_preset_id
        if self.preset_id and (not config.use_presets or self.preset_id not in presets or self.preset_id.is_return
                or self.preset_id.company_id and self.preset_id.company_id != self.company_id):
            raise UserError(_("Select an available sale preset before Revolut payment."))
        allowed_fiscal = config.fiscal_position_ids | config.default_fiscal_position_id
        if self.partner_id:
            allowed_fiscal |= self.env["account.fiscal.position"]._get_fiscal_position(self.partner_id)
        if self.preset_id:
            allowed_fiscal |= self.preset_id.fiscal_position_id
        if self.fiscal_position_id and (self.fiscal_position_id not in allowed_fiscal
                or self.fiscal_position_id.company_id != self.company_id):
            raise UserError(_("Select an authorized fiscal position for this cart."))
        # Native non-company currencies derive this rate from the company;
        # readonly on the browser field does not make it authoritative.
        rate = self.env["res.currency"]._get_conversion_rate(
            self.company_id.currency_id, self.currency_id, self.company_id,
            self.date_order.date(),
        )
        if float_compare(self.currency_rate, rate, precision_digits=12):
            raise UserError(_("The cart currency rate changed; reload the order before payment."))
        return config

    def _revolut_line_attributes(self, line):
        product = line.product_id
        template = product.product_tmpl_id
        selected = line.attribute_value_ids
        if len(selected) > 100 or len(line.custom_attribute_value_ids) > 100:
            raise UserError(_("Reduce the selected attributes before preparing payment."))
        if any(value.product_tmpl_id != template or not value.ptav_active for value in selected):
            raise UserError(_("The selected product attributes are invalid."))
        variants = product.product_template_attribute_value_ids
        if any(value.attribute_id.create_variant != "no_variant" and value not in variants for value in selected):
            raise UserError(_("The selected attributes do not belong to the product variant."))
        combination = variants | selected
        variant_values = combination._without_no_variant_attributes()
        if not template._is_combination_possible(variant_values, ignore_no_variant=True):
            raise UserError(_("Select a valid product attribute combination before payment."))
        optional_values = combination - variant_values
        if optional_values:
            # The native variant check omits optional lines. Validate the
            # actual choices without requiring a value for an unused line.
            configured_values = template.valid_product_template_attribute_line_ids.product_template_value_ids
            single_choices = optional_values.filtered(lambda value: value.attribute_id.display_type != "multi")
            exclusions = template._get_own_attribute_exclusions()
            combination_ids = set(combination.ids)
            if (not optional_values <= configured_values._only_active()
                    or len(single_choices) != len(single_choices.attribute_line_id)
                    or any(combination_ids.intersection(exclusions.get(value.id, ())) for value in combination)):
                raise UserError(_("Select a valid product attribute combination before payment."))
        if any(custom.custom_product_template_attribute_value_id not in combination
               or not custom.custom_product_template_attribute_value_id.is_custom
               for custom in line.custom_attribute_value_ids):
            raise UserError(_("The custom product attribute selection is invalid."))
        extra = sum(value.price_extra for value in selected
                    if value.attribute_id.create_variant != "always")
        return combination, extra

    def _revolut_discount_reward_taxes(self, config):
        """Keep the taxes native POS assigns to generated discount products."""
        if "reward_id" not in self.env["pos.order.line"]._fields:
            return {}
        rewards = self.lines.filtered(lambda line: line.is_reward_line and line.reward_id.reward_type == "discount")
        if not rewards:
            return {}
        programs = config._get_program_ids()
        # Native 18 excludes fixed taxes from order-wide discounts, and keeps
        # them for cheapest-item and product-specific discounts.
        merchandise_taxes = [
            line.product_id.taxes_id.filtered(lambda tax: tax.company_id == self.company_id)
            for line in self.lines - rewards
        ]
        discount_tax_sets = {
            frozenset(taxes.filtered(lambda tax: tax.amount_type != "fixed").ids)
            for taxes in merchandise_taxes
        }
        full_tax_sets = {frozenset(taxes.ids) for taxes in merchandise_taxes}
        reward_taxes = {}
        points_spent = defaultdict(float)
        for line in rewards:
            reward = line.reward_id
            program = reward.program_id
            if (not reward.active or program not in programs
                    or program.company_id and program.company_id != self.company_id
                    or program.pricelist_ids and self.pricelist_id not in program.pricelist_ids
                    or reward.discount_line_product_id != line.product_id
                    or line.price_type != "manual" or line.price_unit >= 0 or line.qty != 1 or line.discount
                    or line.combo_parent_id or line.combo_line_ids or line.attribute_value_ids
                    or line.custom_attribute_value_ids):
                raise UserError(_("Reapply the POS loyalty discount before preparing Revolut payment."))
            taxes = line.tax_ids
            if program.program_type in {"gift_card", "ewallet"}:
                product_taxes = line.product_id.taxes_id.filtered(lambda tax: tax.company_id == self.company_id)
                if taxes != product_taxes:
                    raise UserError(_("The POS gift card or wallet taxes changed. Reapply the redemption."))
                coupon = line.coupon_id
                if (not coupon.active or coupon.program_id != program
                        or coupon.partner_id and coupon.partner_id != self.partner_id
                        or coupon.expiration_date and coupon.expiration_date < fields.Date.context_today(self)
                        or not isfinite(line.points_cost) or line.points_cost <= 0):
                    raise UserError(_("Reapply a valid POS gift card or wallet before preparing Revolut payment."))
                points_spent[coupon.id] += line.points_cost
                gross = -line._compute_amount_line_all()["price_subtotal_incl"]
                if (self.currency_id.compare_amounts(points_spent[coupon.id], coupon.points) > 0
                        or self.currency_id.compare_amounts(gross, line.points_cost * reward.discount) > 0):
                    raise UserError(_("The POS gift card or wallet amount exceeds the available redemption."))
            elif frozenset(taxes.ids) not in (
                full_tax_sets if reward.discount_applicability in {"cheapest", "specific"} else discount_tax_sets
            ):
                raise UserError(_("The POS loyalty discount taxes no longer match the cart. Reapply the discount."))
            reward_taxes[line.id] = taxes
        return reward_taxes

    def _revolut_automatic_price(self, line, extra, pricing_time, quantity=None):
        product = line.product_id.with_company(self.company_id).with_context(
            no_variant_attributes_price_extra=extra,
        )
        quantity = line.qty if quantity is None else quantity
        if product.tracking == "lot" and not line.combo_parent_id:
            quantity = sum(self.lines.filtered(lambda sibling: sibling.product_id == line.product_id).mapped("qty"))
        if not self.pricelist_id:
            price = product.lst_price
            # Native 18 converts the loaded base price, then get_price adds
            # the attribute extra as supplied by its separate POS loader.
            if self.company_id.currency_id != self.currency_id:
                price = self.company_id.currency_id._convert(
                    price, self.currency_id, self.company_id, fields.Date.today(),
                )
            return price + extra
        return self.pricelist_id.with_company(self.company_id)._get_product_price(
            product, quantity, uom=product.uom_id, date=pricing_time, currency=self.currency_id,
        )

    def _revolut_combo_prices(self, extras, pricing_time, precision):
        """Apply the pinned native combo allocation to server-owned selections.

        Native 18's ordinary one-item choices use ascending combo IDs
        and decimal precision, with the last choice receiving the remainder.
        Explicit included/additional quantities retain the maintained parity
        allocation and split differing chunks for canonical review.
        """
        prices, splits = {}, []
        for parent in self.lines.filtered(lambda line: line.product_id.type == "combo"):
            if parent.combo_parent_id or not parent.qty or not parent.combo_line_ids:
                raise UserError(_("The combo parent and selected items are incomplete."))
            combos = parent.product_id.combo_ids
            children = parent.combo_line_ids.sorted(lambda line: (
                line.combo_item_id.combo_id.sequence, line.combo_item_id.combo_id.id,
                line.combo_item_id.id, line.id,
            ))
            ordinary = all(combo.qty_free == 1 and combo.qty_max == 1 for combo in combos)
            if ordinary:
                # The native popup enumerates its numeric combo-ID keyed state.
                combos = combos.sorted("id")
            included, additional = [], []
            for combo in combos:
                selections = children.filtered(lambda line: line.combo_item_id.combo_id == combo)
                count = sum(line.qty / parent.qty for line in selections)
                if count < combo.qty_free or count > combo.qty_max:
                    raise UserError(_("The selected combo quantities are outside its allowed range."))
                free = combo.qty_free
                for child in selections:
                    quantity = child.qty / parent.qty
                    if quantity <= 0 or float_compare(quantity, round(quantity), precision_digits=8):
                        raise UserError(_("Combo item quantities must be whole selections per parent."))
                    if (child.combo_item_id.product_id != child.product_id
                            or child.combo_item_id.combo_id not in combos
                            or child.combo_item_id.company_id and child.combo_item_id.company_id != self.company_id):
                        raise UserError(_("The selected combo item does not belong to this product."))
                    free_quantity = min(free, quantity)
                    if free_quantity:
                        included.append((child, free_quantity))
                        free -= free_quantity
                    if quantity > free_quantity:
                        extra_child = child
                        if free_quantity:
                            extra_child = self._revolut_copy_combo_selection(child, (quantity - free_quantity) * parent.qty)
                            child.qty = free_quantity * parent.qty
                            extras[extra_child.id] = extras[child.id]
                            splits.append({"uuid": child.uuid, "qty": child.qty,
                                           "created_uuid": extra_child.uuid, "created_qty": extra_child.qty})
                        additional.append((extra_child, quantity - free_quantity))
            if any(child.combo_item_id.combo_id not in combos for child in children):
                raise UserError(_("The cart contains a foreign combo item."))
            if included and included[-1][1] > 1 and parent.qty == 1:
                child, quantity = included[-1]
                last = self._revolut_copy_combo_selection(child, 1)
                child.qty -= 1
                extras[last.id] = extras[child.id]
                included[-1] = (child, quantity - 1)
                included.append((last, 1))
                splits.append({"uuid": child.uuid, "qty": child.qty,
                               "created_uuid": last.uuid, "created_qty": 1})
            children = parent.combo_line_ids
            parent_price = self._revolut_automatic_price(parent, 0, pricing_time, quantity=1)
            denominator = sum(child.combo_item_id.combo_id.currency_id._convert(
                child.combo_item_id.combo_id.base_price, self.currency_id, self.company_id, pricing_time,
                round=False,
            ) * quantity for child, quantity in included)
            remaining = parent_price
            totals = {child.id: 0 for child in children}
            for index, (child, quantity) in enumerate(included):
                base = child.combo_item_id.combo_id.currency_id._convert(
                    child.combo_item_id.combo_id.base_price, self.currency_id, self.company_id,
                    pricing_time, round=False,
                )
                proportional = base * parent_price / denominator if denominator else 0
                unit = (float_round(proportional, precision_digits=self.currency_id.decimal_places or precision)
                        if ordinary else self.currency_id.round(proportional))
                contribution = unit * quantity
                remaining -= contribution
                if index == len(included) - 1:
                    contribution += remaining
                    remaining = 0
                totals[child.id] += contribution
            extra_denominator = sum(child.combo_item_id.combo_id.base_price * quantity
                                    for child, quantity in additional)
            for index, (child, quantity) in enumerate(additional):
                base = child.combo_item_id.combo_id.currency_id._convert(
                    child.combo_item_id.combo_id.base_price, self.currency_id, self.company_id,
                    pricing_time, round=False,
                )
                unit = self.currency_id.round(base)
                if remaining and extra_denominator:
                    share = self.currency_id.round(base * parent_price / extra_denominator)
                    unit += share
                    remaining -= share * quantity
                    if index == len(additional) - 1:
                        unit += remaining / quantity
                        remaining = 0
                totals[child.id] += unit * quantity
            for child in children:
                quantity = child.qty / parent.qty
                extra = child.combo_item_id.currency_id._convert(
                    child.combo_item_id.extra_price, self.currency_id, self.company_id, pricing_time,
                    round=False,
                )
                prices[child.id] = totals[child.id] / quantity + extras[child.id] + extra
            prices[parent.id] = 0
        if any(line.combo_item_id and not line.combo_parent_id for line in self.lines):
            raise UserError(_("A combo item is missing its parent product."))
        return prices, splits

    def _revolut_copy_combo_selection(self, line, quantity):
        check_line_count_size(len(self.lines) + 1)
        return line.copy({
            "qty": quantity, "uuid": str(uuid4()),
            "custom_attribute_value_ids": [Command.create({
                "custom_product_template_attribute_value_id": value.custom_product_template_attribute_value_id.id,
                "custom_value": value.custom_value,
            }) for value in line.custom_attribute_value_ids],
        })

    def _revolut_terminal_tip_policy(self):
        self.ensure_one()
        product = self.config_id.tip_product_id
        taxes = product.taxes_id.filtered(lambda tax: tax.company_id == self.company_id)
        mapped = self.fiscal_position_id.map_tax(taxes)
        return {"product_id": product.id, "tax_ids": taxes.ids, "mapped_tax_ids": mapped.ids,
                "tax_settings": _tip_tax_policy(taxes | mapped),
                "price_precision": self.env["decimal.precision"].precision_get("Product Price"),
                "company_tax_rounding": self.company_id.tax_calculation_rounding_method,
                "currency_rounding": self.currency_id.rounding,
                "currency_decimal_places": self.currency_id.decimal_places}

    def _revolut_terminal_tip_values(self, tip_minor, *, preparing=False):
        """Return a native tip price whose tax-inclusive amount is exactly paid."""
        self.ensure_one()
        authority = self.revolut_authorization_id.sudo()
        frozen = authority and authority._exposed() and not preparing
        policy = authority.canonical.get("tip_policy") if frozen else None
        if frozen and not policy:
            raise UserError(_("The original terminal tip policy is missing. Keep this captured payment for manager reconciliation."))
        product = authority.tip_product_id if policy else self.config_id.tip_product_id
        if not product or not product.active or product.company_id and product.company_id != self.company_id:
            raise UserError(_("Configure a valid terminal tip product before Revolut payment."))
        taxes = self.env["account.tax"].browse(policy["tax_ids"]).exists() if policy else product.taxes_id.filtered(lambda tax: tax.company_id == self.company_id)
        mapped = self.fiscal_position_id.map_tax(taxes)
        current_precision = self.env["decimal.precision"].precision_get("Product Price")
        if policy and (product.id != policy["product_id"] or taxes.ids != policy["tax_ids"]
                or mapped.ids != policy["mapped_tax_ids"]
                or _tip_tax_policy(taxes | mapped) != policy["tax_settings"]
                or self.company_id.tax_calculation_rounding_method != policy["company_tax_rounding"]
                or self.currency_id.rounding != policy["currency_rounding"]
                or self.currency_id.decimal_places != policy["currency_decimal_places"]
                or current_precision < policy["price_precision"]):
            raise UserError(_("The original terminal tip tax or precision policy changed. Restore it before reconciling this captured payment."))
        flattened = mapped.flatten_taxes_hierarchy()
        if any(tax.amount_type not in {"percent", "division"} or tax.amount < 0
               or tax.amount_type == "division" and tax.amount >= 100 for tax in flattened):
            raise UserError(_("Terminal tips require nonnegative proportional taxes; review the tip product configuration."))
        precision = policy["price_precision"] if policy else current_precision
        slope = mapped._get_tax_details(
            price_unit=1, quantity=1, precision_rounding=self.currency_id.rounding,
            rounding_method="round_globally", product=product,
        )["total_included"]
        quantum = 10 ** -precision
        if slope <= 0 or slope * quantum > self.currency_id.rounding + 1e-12:
            raise UserError(_("Increase Product Price precision so collected terminal tips can be represented exactly."))
        gross = float(Decimal(tip_minor) / (Decimal(10) ** self.currency_id.decimal_places))
        candidate = float_round(gross / slope, precision_digits=precision)
        native_candidate = candidate
        tax_model = self.env["account.tax"]
        goods = self.lines.filtered(lambda line: line.product_id != product)
        conserved_values = {}

        def cart_total(price=None, *, conserve=False):
            base_lines = goods._prepare_tax_base_line_values()
            if price is not None:
                base_lines.append(tax_model._prepare_base_line_for_taxes_computation(
                    {}, currency_id=self.currency_id, rate=self.currency_rate,
                    product_id=product, tax_ids=mapped, price_unit=price, quantity=1, discount=0,
                ))
            tax_model._add_tax_details_in_base_lines(base_lines, self.company_id)
            tax_model._round_base_lines_tax_details(base_lines, self.company_id)
            if conserve:
                tip_base = base_lines[-1]
                conserved_values.update(_conserve_terminal_tip_base(tip_base, gross, self.currency_id))
                # Preserve the native manual-base values for POS receipt tax
                # computation; Odoo 18 needs an explicit client import hook.
                conserved_values["extra_tax_data"] = {
                    "revolut_tip_product_id": product.id,
                    "currency_id": self.currency_id.id, "price_unit": price, "quantity": 1,
                    "discount": 0, "rate": self.currency_rate,
                    "manual_total_excluded_currency": tip_base["manual_total_excluded_currency"],
                    "manual_tax_amounts": tip_base["manual_tax_amounts"],
                }
                tax_model._round_base_lines_tax_details(base_lines, self.company_id)
            return tax_model._get_tax_totals_summary(
                base_lines=base_lines, currency=self.currency_id, company=self.company_id,
                cash_rounding=None,
            )["total_amount_currency"]

        target = cart_total() + gross
        # Global tax rounding can shift the contribution relative to a tip
        # considered alone. Solve the complete cart's incremental total using
        # native base-line calculation, retaining the same frozen goods lines.
        margin = self.currency_id.rounding * (len(flattened) + 2) / slope
        low, high = max(0, candidate - margin), candidate + margin
        for _attempt in range(64):
            price = float_round(candidate, precision_digits=precision)
            comparison = self.currency_id.compare_amounts(cart_total(price), target)
            if comparison == 0 and self.currency_id.compare_amounts(cart_total(price, conserve=True), target) == 0:
                return {"product_id": product.id, "qty": 1, "price_unit": price,
                        "discount": 0, "tax_ids": [Command.set(taxes.ids)],
                        **conserved_values}
            if comparison < 0:
                low = price + quantum
            else:
                high = price - quantum
            if high < low:
                break
            candidate = (low + high) / 2
        # Odoo 18 rounds an excluded base and its tax independently: a 0.025
        # base with 20% tax becomes 0.03 + 0.01. Its native manual-base seam
        # retains that tax and conserves the separately captured 0.03 gross.
        if self.currency_id.compare_amounts(cart_total(native_candidate, conserve=True), target) == 0:
            return {"product_id": product.id, "qty": 1, "price_unit": native_candidate,
                    "discount": 0, "tax_ids": [Command.set(taxes.ids)], **conserved_values}
        raise UserError(_("The configured tip taxes cannot represent the collected amount exactly."))

    def _revolut_price_cart(self):
        self.ensure_one()
        config = self._revolut_pricing_identity()
        check_line_count_size(len(self.lines))
        if not self.lines:
            raise UserError(_("Add sale products before preparing Revolut payment."))
        # Existing domain validation bounds numeric text before native arithmetic.
        normalize_snapshot(self._revolut_order_values(), native_order=True)
        precision = self.env["decimal.precision"].precision_get("Product Price")
        pricing_time = fields.Datetime.now()
        reward_taxes = self._revolut_discount_reward_taxes(config)
        has_loyalty_discount = any(
            line.reward_id.program_id.program_type not in {"gift_card", "ewallet"}
            for line in self.lines if line.id in reward_taxes
        )
        extras, attributes = {}, {}
        for line in self.lines:
            product = line.product_id
            if product == config.tip_product_id:
                raise UserError(_("Remove the Odoo-entered tip before using terminal-selected tips."))
            if (not product.active or (not product.sale_ok or not product.available_in_pos) and line.id not in reward_taxes
                    or product.company_id and product.company_id != self.company_id
                    or line.refunded_orderline_id):
                raise UserError(_("Use eligible sale products; linked returns require refund allocation."))
            if not 0 <= line.discount <= 100 or line.discount and not config.manual_discount:
                raise UserError(_("Use an enabled line discount between zero and 100 percent."))
            if float_compare(line.qty, float_round(line.qty, precision_rounding=product.uom_id.rounding), precision_digits=8):
                raise UserError(_("The product quantity exceeds its unit-of-measure precision."))
            attributes[line.id], extras[line.id] = self._revolut_line_attributes(line)
        combo_prices, corrections = self._revolut_combo_prices(extras, pricing_time, precision)
        reward_basis_changed = bool(corrections)
        for line in self.lines:
            if line.id not in attributes:
                attributes[line.id], extras[line.id] = self._revolut_line_attributes(line)
        contents, approval_required = [], False
        tax_model = self.env["account.tax"]
        for line in self.lines.sorted("id"):
            original = {"price_unit": line.price_unit, "price_extra": line.price_extra,
                        "tax_ids": sorted(line.tax_ids.ids), "price_subtotal": line.price_subtotal,
                        "price_subtotal_incl": line.price_subtotal_incl}
            taxes = line.product_id.taxes_id.filtered(lambda tax: tax.company_id == self.company_id)
            if line.id in reward_taxes:
                # The native reward is a manual adjustment. Restricted registers
                # still need the same approval as any other deviation from zero.
                automatic = 0
                taxes = reward_taxes[line.id]
            else:
                mapped = self.fiscal_position_id.map_tax(taxes)
                automatic = combo_prices.get(line.id)
                if automatic is None:
                    automatic = self._revolut_automatic_price(line, extras[line.id], pricing_time)
                automatic = tax_model._fix_tax_included_price_company(automatic, taxes, mapped, self.company_id)
            automatic = float_round(automatic, precision_digits=precision)
            deviation = bool(float_compare(line.price_unit, automatic, precision_digits=precision))
            manual = deviation and (config.restrict_price_control or line.price_type == "manual")
            approval_required |= bool(config.restrict_price_control and deviation)
            price = float_round(line.price_unit if manual else automatic, precision_digits=precision)
            line.write({"price_unit": price, "price_extra": extras[line.id],
                        "tax_ids": [Command.set(taxes.ids)], "extra_tax_data": False})
            amounts = line._compute_amount_line_all()
            line.write(amounts)
            canonical = {"uuid": line.uuid, "price_unit": price, "price_extra": extras[line.id],
                         "tax_ids": sorted(taxes.ids), **amounts}
            changed = any(original[name] != canonical[name] for name in original)
            if changed:
                corrections.append(canonical)
                if has_loyalty_discount and line.id not in reward_taxes and line.qty:
                    reward_basis_changed |= bool(
                        float_compare(original["price_unit"], price, precision_digits=max(precision, 6))
                        or original["tax_ids"] != canonical["tax_ids"]
                        or any(self.currency_id.compare_amounts(original[name], amounts[name])
                               for name in ("price_subtotal", "price_subtotal_incl"))
                    )
            contents.append({**canonical, "product_id": line.product_id.id, "qty": line.qty,
                             "discount": line.discount, "attribute_value_ids": sorted(attributes[line.id].ids),
                             "custom_attributes": [[value.custom_product_template_attribute_value_id.id, value.custom_value]
                                                   for value in line.custom_attribute_value_ids.sorted("id")],
                             "combo_parent_uuid": line.combo_parent_id.uuid or False,
                             "combo_item_id": line.combo_item_id.id or False,
                             "automatic_price": automatic, "provenance": "manual" if manual else "automatic"})
        if has_loyalty_discount and reward_basis_changed:
            raise UserError(_(
                "Merchandise prices or taxes changed. Reload the Point of Sale, "
                "re-add the affected products, and reapply the loyalty discount before payment."
            ))
        base_lines = self.lines._prepare_tax_base_line_values()
        tax_model._add_tax_details_in_base_lines(base_lines, self.company_id)
        tax_model._round_base_lines_tax_details(base_lines, self.company_id)
        summary = tax_model._get_tax_totals_summary(base_lines=base_lines, currency=self.currency_id,
                                                  company=self.company_id, cash_rounding=None)
        total = summary["total_amount_currency"]
        decimal_text(total, "total", 10 ** 12)
        if total <= 0:
            raise UserError(_("A Revolut sale must have a positive authorized total."))
        if self.currency_id.compare_amounts(self.amount_total, total):
            corrections.append({"amount_total": total, "amount_tax": summary["tax_amount_currency"]})
        self.write({"amount_total": total, "amount_tax": summary["tax_amount_currency"],
                    "amount_paid": sum(self.payment_ids.mapped("amount")),
                    "amount_return": -sum(payment.amount for payment in self.payment_ids if payment.amount < 0),
                    "is_tipped": False, "tip_amount": 0})
        # Test the smallest contribution as well as proving the price quantum
        # is no larger than one currency unit after proportional taxes.
        self._revolut_terminal_tip_values(1, preparing=True)
        tip_policy = self._revolut_terminal_tip_policy()
        pricelists = self.pricelist_id
        seen = set()
        frontier = pricelists
        while frontier:
            seen.update(frontier.ids)
            parents = frontier.item_ids.base_pricelist_id.filtered(lambda item: item.id not in seen)
            pricelists |= parents
            frontier = parents
        categories = self.lines.product_id.categ_id
        frontier = categories
        while frontier:
            parents = frontier.parent_id - categories
            categories |= parents
            frontier = parents
        basis = {"config": _stamp(config), "restrict_price_control": config.restrict_price_control,
                 "manual_discount": config.manual_discount, "product_price_precision": precision,
                 "products": _stamp(self.lines.product_id | config.tip_product_id),
                 "product_templates": _stamp((self.lines.product_id | config.tip_product_id).product_tmpl_id),
                 "product_categories": _stamp(categories),
                 "attributes": _stamp(self.lines.attribute_value_ids),
                 "pricelists": _stamp(pricelists), "pricelist_rules": _stamp(pricelists.item_ids),
                 "preset": _stamp(self.preset_id),
                 "taxes": _stamp(self.lines.tax_ids | config.tip_product_id.taxes_id),
                 "fiscal_position": _stamp(self.fiscal_position_id),
                 "fiscal_tax_mapping": _stamp(self.fiscal_position_id.tax_ids),
                 "combos": _stamp(self.lines.product_id.combo_ids),
                 "combo_items": _stamp(self.lines.combo_item_id),
                 "company_tax_rounding": self.company_id.tax_calculation_rounding_method,
                 "cash_rounding": config.cash_rounding, "only_round_cash_method": config.only_round_cash_method,
                 "rounding_method": _stamp(config.rounding_method), "currency_rate": self.currency_rate}
        if reward_taxes:
            rewards = self.env["pos.order.line"].browse(reward_taxes).reward_id
            basis.update({"loyalty_rewards": _stamp(rewards), "loyalty_programs": _stamp(rewards.program_id)})
        return {"snapshot": normalize_snapshot(self._revolut_order_values(), native_order=True),
                "total_minor": self.env["pos.revolut.payment.operation"].normalize_amount(self.currency_id, total)[1],
                "basis": basis, "approval_required": approval_required, "corrections": corrections,
                "contents": contents, "tip_policy": tip_policy,
                "pricing_time": fields.Datetime.to_string(pricing_time)}
