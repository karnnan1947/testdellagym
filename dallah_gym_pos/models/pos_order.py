import base64
import logging

from odoo import api, fields, models
from odoo.tools import file_open, float_round

from odoo.addons.dallah_gym_core.models.gym_pt_session import format_hour

_logger = logging.getLogger(__name__)


class PosOrder(models.Model):
    _inherit = 'pos.order'

    gym_branch_id = fields.Many2one('res.branch', string='Counter Gym Branch', index=True)
    allowed_branch_ids = fields.Many2many(
        'res.branch', 'pos_order_gym_branch_rel', 'order_id', 'branch_id',
        string='Permitted Gate Branches')
    gym_membership_finalized = fields.Boolean(copy=False)
    gym_refund_finalized = fields.Boolean(copy=False)

    # ------------------------------------------------------------------
    # A4 customer receipt (Men's / Ladies design), see report/gym_receipt_templates.xml
    # ------------------------------------------------------------------
    def _gym_receipt_is_ladies(self):
        self.ensure_one()
        return bool((self.gym_branch_id or self.config_id.gym_branch_id).is_ladies_branch)

    def _gym_receipt_logo_uri(self):
        """Logo as a data URI: the PDF engine never has to fetch it over the network."""
        self.ensure_one()
        name = 'logo_ladies' if self._gym_receipt_is_ladies() else 'logo_mens'
        with file_open(f'dallah_gym_pos/static/img/{name}.png', 'rb') as handle:
            return 'data:image/png;base64,' + base64.b64encode(handle.read()).decode()

    def _gym_receipt_branch(self):
        self.ensure_one()
        return self.gym_branch_id or self.config_id.gym_branch_id

    def _gym_receipt_footer_branches(self):
        """Branches whose phone is printed in the footer: the same side (Ladies / Men's) as this receipt."""
        self.ensure_one()
        ladies = self._gym_receipt_is_ladies()
        return self.env['res.branch'].sudo().search([
            ('is_ladies_branch', '=', ladies), ('phone', '!=', False), ('company_id', '=', self.company_id.id)])

    def _gym_receipt_arabic_name(self, product):
        """Arabic product name when the product is translated, else empty."""
        ar_lang = next((c for c in ('ar_001', 'ar_SA', 'ar') if self.env['res.lang']._lang_get(c)), False)
        if not ar_lang:
            return ''
        arabic = product.with_context(lang=ar_lang).name
        return arabic if arabic and arabic != product.with_context(lang='en_US').name else ''

    def _resolve_allowed_branches(self, branch):
        self.ensure_one()
        return self.env['gym.membership.service'].resolve_allowed_branches(
            branch, self.allowed_branch_ids)

    def _gym_receipt_lines(self):
        """One dict per order line, ready for the receipt table."""
        self.ensure_one()
        rows = []
        branches = self._resolve_allowed_branches(self._gym_receipt_branch())
        for line in self.lines.filtered(lambda l: l.qty):
            product = line.product_id
            is_plan = product.is_gym_membership
            notes = []
            if is_plan and branches:
                label = self.env._("Allowed branch") if len(branches) == 1 else self.env._("Allowed branches")
                notes.append(f"{label}: {', '.join(branches.mapped('name'))}")
            if is_plan and line.coach_id:
                note = f"{self.env._('Coach')}: {line.coach_id.name}"
                if line.pt_slot_hour:
                    duration = product.product_tmpl_id.pt_session_duration or 1.0
                    note += (f"  |  {self.env._('Time')}: {format_hour(line.pt_slot_hour)}"
                             f" - {format_hour(line.pt_slot_hour + duration)}")
                notes.append(note)
            if line.qty < 0 and line.customer_note:
                notes.append(line.customer_note)
            rows.append({
                'name': f"[{product.default_code}] {product.name}" if product.default_code else product.name,
                'arabic': self._gym_receipt_arabic_name(product),
                'notes': notes,
                'start': line.membership_start_date.strftime('%d/%m/%Y') if is_plan and line.membership_start_date else '',
                'end': line.membership_end_date.strftime('%d/%m/%Y') if is_plan and line.membership_end_date else '',
                'qty': line.qty,
                'amount': line.price_subtotal_incl,
            })
        return rows

    def _gym_receipt_datetime(self):
        self.ensure_one()
        return fields.Datetime.context_timestamp(self, self.date_order).strftime('%d/%m/%Y  %H:%M:%S')

    def _gym_receipt_payment_label(self):
        self.ensure_one()
        methods = self.payment_ids.mapped('payment_method_id.name')
        return self.env._("Paid (%s)", ", ".join(methods)) if methods else self.env._("Paid")

    def _gym_receipt_words(self):
        """(english, arabic) amount in words; arabic is empty when the Arabic language is not installed."""
        self.ensure_one()
        currency = self.currency_id
        english = currency.with_context(lang='en_US').amount_to_text(self.amount_total)
        arabic = ''
        ar_lang = next((c for c in ('ar_001', 'ar_SA', 'ar') if self.env['res.lang']._lang_get(c)), False)
        if ar_lang:
            try:
                arabic = "فقط %s لا غير" % currency.with_context(lang=ar_lang).amount_to_text(self.amount_total)
            except Exception:
                arabic = ''
        return english, arabic

    def _gym_receipt_url(self):
        self.ensure_one()
        return '/report/pdf/dallah_gym_pos.report_gym_receipt/%d' % self.id

    def action_invoice_download_pdf(self):
        """The POS 'Invoice' download hands out the A4 gym receipt (which carries the invoice
        number) instead of the standard invoice PDF. super() still runs so a deferred invoice
        PDF gets generated and attached to the invoice for accounting."""
        super().action_invoice_download_pdf()
        return {'type': 'ir.actions.act_url', 'url': self._gym_receipt_url(), 'target': 'download'}

    @api.model_create_multi
    def create(self, vals_list):
        # Every order (cafe included) carries its counter's branch: branch rules and branch P&L rely on it
        for vals in vals_list:
            if not vals.get('gym_branch_id'):
                session = self.env['pos.session'].browse(vals.get('session_id'))
                config = session.config_id if session else self.env['pos.config']
                vals['gym_branch_id'] = config.gym_branch_id.id or False
        orders = super().create(vals_list)
        for order in orders:
            if order.allowed_branch_ids or order.lines.filtered(lambda l: l.product_id.is_gym_membership):
                branch = order.gym_branch_id or order.config_id.gym_branch_id
                allowed = order._resolve_allowed_branches(branch)
                if allowed and set(order.allowed_branch_ids.ids) != set(allowed.ids):
                    order.allowed_branch_ids = [(6, 0, allowed.ids)]
        return orders

    @api.model
    def _check_gym_slots_from_ui(self, order):
        """Last-resort guard: reject the order when another terminal took the coach slot.

        The POS already re-checks the slots when the cashier clicks Validate (see
        PaymentValidationHook.js); this only covers the tiny window between that check and the sync.
        """
        data = order.get('lines') or []
        Service = self.env['gym.membership.service']
        branch_id = order.get('gym_branch_id')
        if isinstance(branch_id, (list, tuple)):
            branch_id = branch_id[0] if branch_id else False
        if not branch_id and order.get('session_id'):
            branch_id = self.env['pos.session'].browse(order['session_id']).config_id.gym_branch_id.id
        lines = []
        has_membership = False
        Product = self.env['product.product']
        for command in data:
            vals = command[2] if isinstance(command, (list, tuple)) and len(command) > 2 else {}
            if (vals.get('qty') or 0) > 0:
                lines.append(vals)
                if not has_membership and vals.get('product_id'):
                    has_membership = bool(Product.browse(vals['product_id']).is_gym_membership)
        if has_membership:
            allowed_ids = []
            for item in (order.get('allowed_branch_ids') or []):
                if isinstance(item, int):
                    allowed_ids.append(item)
                elif isinstance(item, (list, tuple)) and len(item) >= 3 and item[0] == 6:
                    allowed_ids.extend(item[2] or [])
                elif isinstance(item, (list, tuple)) and len(item) >= 2 and item[0] == 4:
                    allowed_ids.append(item[1])
            Service.assert_member_gender_allowed(order.get('partner_id'), branch_id, allowed_ids)
        Service.check_slots(branch_id, lines)

    @api.model
    def _process_order(self, order, existing_order):
        if not existing_order:
            self._check_gym_slots_from_ui(order)
        order_id = super()._process_order(order, existing_order)
        pos_order = self.browse(order_id) if isinstance(order_id, int) else order_id
        if pos_order and pos_order.state in ('paid', 'done', 'invoiced'):
            try:
                with self.env.cr.savepoint():
                    pos_order._finalize_gym_memberships()
                    pos_order._cancel_gym_memberships_from_refund()
            except Exception:
                # Never block POS payment / receipt printing because of membership post-processing
                _logger.exception("Gym membership post-processing failed for POS order %s", pos_order.name)
        return order_id

    def action_pos_order_paid(self):
        res = super().action_pos_order_paid()
        try:
            with self.env.cr.savepoint():
                self._cancel_gym_memberships_from_refund()
        except Exception:
            _logger.exception("Gym membership refund cancellation failed for POS order(s) %s", self.mapped('name'))
        return res

    @api.model
    def get_gym_pos_refund_preview(self, line_items, cancellation_date=False):
        """Compute pro-rata POS refund prices for gym membership lines (non-membership lines untouched).

        Called from POS TicketScreen when `pos.config.gym_pro_rata_refund` is enabled.
        Returns {'error': str} when a selected membership is already cancelled/expired or has 0
        unused days remaining; otherwise {'lines': {str(orig_line_id): {...}}}.
        """
        PosLine = self.env['pos.order.line'].sudo()
        Membership = self.env['gym.membership'].sudo()
        cancel_date = fields.Date.to_date(cancellation_date) if cancellation_date else fields.Date.context_today(self)
        lines_out = {}
        for item in (line_items or []):
            orig_line_id = item.get('orig_line_id')
            if not orig_line_id:
                continue
            orig_line = PosLine.browse(int(orig_line_id)).exists()
            if not orig_line or not orig_line.product_id.is_gym_membership:
                continue
            qty = max(int(round(abs(float(item.get('qty') or 1)))), 1)
            plans = Membership.search([
                ('pos_order_line_id', '=', orig_line.id),
                ('state', 'in', ('active', 'frozen')),
            ], order='id desc', limit=qty)
            if not plans:
                prev = Membership.search([('pos_order_line_id', '=', orig_line.id)], order='id desc', limit=1)
                if prev and prev.state == 'cancelled':
                    return {'error': self.env._(
                        "Membership %(ref)s is already cancelled and cannot be refunded again.",
                        ref=prev.name)}
                if prev and prev.state == 'expired':
                    return {'error': self.env._(
                        "Membership %(ref)s has already expired; there are 0 unused days left to refund.",
                        ref=prev.name)}
                continue
            breakdowns = []
            for ms in plans:
                bd = ms._compute_pro_rata_breakdown(cancellation_date=cancel_date)
                if bd['total_plan_days'] > 0 and bd['days_unused'] <= 0:
                    return {'error': self.env._(
                        "All %(total)s plan days of %(ref)s have been consumed; there are 0 unused days left to refund.",
                        total=bd['total_plan_days'], ref=ms.name)}
                breakdowns.append((ms, bd))
            sum_refund = sum(bd['calculated_refund_amount'] for _ms, bd in breakdowns)
            sum_paid = sum(ms.amount_paid for ms, _bd in breakdowns)
            net_unit = orig_line.price_unit * (1.0 - (orig_line.discount or 0.0) / 100.0)
            ratio = min(max((sum_refund / sum_paid) if sum_paid else 1.0, 0.0), 1.0)
            prec = orig_line.currency_id.decimal_places or 2
            price_unit = float_round(net_unit * ratio, precision_digits=prec)
            if len(breakdowns) == 1:
                ms, bd = breakdowns[0]
                note = self.env._(
                    "Pro-rata refund %(ref)s (%(consumed)s / %(total)s days used)",
                    ref=ms.name, consumed=bd['days_consumed'], total=bd['total_plan_days'])
            else:
                note = self.env._("Pro-rata refund (%s plans)", len(breakdowns))
            lines_out[str(orig_line.id)] = {
                'price_unit': price_unit,
                'refund_amount': float_round(sum_refund, precision_digits=prec),
                'days_consumed': sum(bd['days_consumed'] for _ms, bd in breakdowns),
                'total_plan_days': sum(bd['total_plan_days'] for _ms, bd in breakdowns),
                'days_unused': sum(bd['days_unused'] for _ms, bd in breakdowns),
                'note': note,
            }
        return {'lines': lines_out}

    def _cancel_gym_memberships_from_refund(self):
        """Cancel linked gym memberships, release future PT slots, and revoke gate access on POS refund.

        Only applies to gym membership / PT / class lines (`is_gym_membership=True`) when the counter
        has `gym_refund_cancel_membership` or `gym_pro_rata_refund` enabled. Café / retail lines are
        never affected.
        """
        Membership = self.env['gym.membership'].sudo()
        today = fields.Date.context_today(self)
        for order in self.filtered(lambda o: not o.gym_refund_finalized):
            config = order.config_id.sudo()
            if not (config.gym_refund_cancel_membership or config.gym_pro_rata_refund):
                continue
            refund_lines = order.lines.filtered(
                lambda l: l.product_id.is_gym_membership and l.qty < 0 and l.refunded_orderline_id)
            if not refund_lines:
                continue
            mode_label = "POS Pro-Rata Refund" if config.gym_pro_rata_refund else "POS Refund"
            for line in refund_lines:
                qty_to_cancel = max(int(round(abs(line.qty))), 1)
                plans = Membership.search([
                    ('pos_order_line_id', '=', line.refunded_orderline_id.id),
                    ('state', 'in', ('active', 'frozen')),
                ], order='id desc', limit=qty_to_cancel)
                if not plans:
                    continue
                per_plan_refund = float_round(
                    abs(line.price_subtotal_incl) / qty_to_cancel,
                    precision_digits=order.currency_id.decimal_places or 2)
                plans._cancel_membership_and_release(
                    cancellation_date=today,
                    refund_amount=per_plan_refund,
                    refund_move=order.account_move if order.account_move else None,
                    reason=line.customer_note or mode_label,
                    source_label=f"{mode_label} {order.name}",
                )
            order.gym_refund_finalized = True

    def _finalize_gym_memberships(self):
        """Create memberships / PT sessions / gate sync once the order is paid."""
        # sudo: POS cashiers are branch-restricted; the paid sale must always produce its membership
        Service = self.env['gym.membership.service'].sudo()
        for order in self.filtered(lambda o: not o.gym_membership_finalized and o.partner_id):
            lines = order.lines.filtered(lambda l: l.product_id.is_gym_membership and l.qty > 0)
            if not lines:
                continue
            branch = order.gym_branch_id or order.config_id.gym_branch_id
            allowed = order._resolve_allowed_branches(branch)
            if allowed and set(order.allowed_branch_ids.ids) != set(allowed.ids):
                order.allowed_branch_ids = [(6, 0, allowed.ids)]
            for line in lines:
                for _qty in range(max(int(line.qty), 1)):
                    Service.finalize_membership_sale(
                        order.partner_id, line.product_id,
                        line.membership_start_date or fields.Date.context_today(self),
                        allowed_branches=allowed,
                        branch=branch,
                        coach=line.coach_id, slot_hour=line.pt_slot_hour,
                        amount_paid=line.price_subtotal_incl / max(line.qty, 1),
                        pos_line_id=line.id,
                        invoice=order.account_move if order.account_move else None)
            order.gym_membership_finalized = True

    def _prepare_account_move_line_data_from_base_line(self, base_lines):
        to_create = super()._prepare_account_move_line_data_from_base_line(base_lines)
        branch = self.gym_branch_id or self.config_id.gym_branch_id
        for item in to_create:
            line = item.get('metadata', {}).get('line')
            vals = item.get('account.move.line', {})
            if not line or vals.get('display_type') != 'product' or line._name != 'pos.order.line':
                continue
            if line.product_id.is_gym_membership and line.qty > 0 and line.membership_start_date and line.membership_end_date:
                vals['deferred_start_date'] = line.membership_start_date
                vals['deferred_end_date'] = line.membership_end_date
            elif (line.product_id.is_gym_membership and line.qty < 0 and line.refunded_orderline_id
                  and (self.config_id.gym_refund_cancel_membership or self.config_id.gym_pro_rata_refund)):
                orig = line.refunded_orderline_id
                if orig.membership_start_date and orig.membership_end_date:
                    today = fields.Date.context_today(self)
                    def_start = max(fields.Date.add(today, days=1), orig.membership_start_date)
                    if def_start <= orig.membership_end_date:
                        vals['deferred_start_date'] = def_start
                        vals['deferred_end_date'] = orig.membership_end_date
            line_branch = branch
            if line.qty < 0 and line.refunded_orderline_id:
                orig_order = line.refunded_orderline_id.order_id
                if not vals.get('analytic_distribution') and orig_order.account_move:
                    orig_inv_line = orig_order.account_move.invoice_line_ids.filtered(
                        lambda l: l.product_id == line.product_id and l.analytic_distribution
                    )[:1]
                    if orig_inv_line:
                        vals['analytic_distribution'] = dict(orig_inv_line.analytic_distribution)
                line_branch = orig_order.gym_branch_id or orig_order.config_id.gym_branch_id or branch
            if line_branch.analytic_account_id and not vals.get('analytic_distribution'):
                vals['analytic_distribution'] = {str(line_branch.analytic_account_id.id): 100}
        return to_create


class PosOrderLine(models.Model):
    _inherit = 'pos.order.line'

    membership_start_date = fields.Date(string='Start Date')
    membership_end_date = fields.Date(string='End Date')
    coach_id = fields.Many2one('hr.employee', string='Assigned Coach')
    pt_slot_hour = fields.Float(string='Selected Slot Hour')

    @api.model
    def _load_pos_data_fields(self, config):
        fields_list = super()._load_pos_data_fields(config)
        return fields_list + ['membership_start_date', 'membership_end_date', 'coach_id', 'pt_slot_hour']
