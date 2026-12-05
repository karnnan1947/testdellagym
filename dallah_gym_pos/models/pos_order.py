import base64
import logging

from odoo import api, fields, models
from odoo.tools import file_open

from odoo.addons.dallah_gym_core.models.gym_pt_session import format_hour

_logger = logging.getLogger(__name__)


class PosOrder(models.Model):
    _inherit = 'pos.order'

    gym_branch_id = fields.Many2one('res.branch', string='Counter Gym Branch', index=True)
    allowed_branch_ids = fields.Many2many(
        'res.branch', 'pos_order_gym_branch_rel', 'order_id', 'branch_id',
        string='Permitted Gate Branches')
    gym_membership_finalized = fields.Boolean(copy=False)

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
            except Exception:
                # Never block POS payment / receipt printing because of membership post-processing
                _logger.exception("Gym membership finalization failed for POS order %s", pos_order.name)
        return order_id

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
            if line.product_id.is_gym_membership and line.membership_start_date and line.membership_end_date:
                vals['deferred_start_date'] = line.membership_start_date
                vals['deferred_end_date'] = line.membership_end_date
            if branch.analytic_account_id and not vals.get('analytic_distribution'):
                vals['analytic_distribution'] = {str(branch.analytic_account_id.id): 100}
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
