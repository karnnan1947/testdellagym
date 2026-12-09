import logging
from datetime import timedelta

from dateutil.relativedelta import relativedelta

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import float_round

_logger = logging.getLogger(__name__)


class GymMembership(models.Model):
    _name = 'gym.membership'
    _description = 'Gym Membership Contract'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'start_date desc, id desc'

    name = fields.Char(string='Reference', required=True, copy=False, readonly=True, default='/')
    partner_id = fields.Many2one('res.partner', string='Member', required=True, index=True, tracking=True)
    product_id = fields.Many2one(
        'product.product', string='Plan', required=True, tracking=True,
        domain=[('is_gym_membership', '=', True)])
    membership_type = fields.Selection(related='product_id.membership_type', store=True)
    branch_id = fields.Many2one('res.branch', string='Sales Branch', index=True)
    allowed_branch_ids = fields.Many2many(
        'res.branch', 'gym_membership_branch_rel', 'membership_id', 'branch_id',
        string='Allowed Gate Branches')
    start_date = fields.Date(string='Start Date', required=True, default=fields.Date.context_today, tracking=True)
    end_date = fields.Date(
        string='End Date', compute='_compute_end_date', store=True, readonly=False, tracking=True)
    state = fields.Selection(
        [('active', 'Active'), ('frozen', 'Frozen'), ('expired', 'Expired'), ('cancelled', 'Cancelled')],
        string='Status', default='active', required=True, tracking=True, index=True)
    is_frozen = fields.Boolean(string='Frozen', copy=False)
    amount_paid = fields.Monetary(string='Amount Paid', currency_field='currency_id')
    currency_id = fields.Many2one('res.currency', default=lambda self: self.env.company.currency_id)
    company_id = fields.Many2one('res.company', default=lambda self: self.env.company, required=True)
    coach_id = fields.Many2one('hr.employee', string='Assigned Coach', domain=[('is_coach', '=', True)])
    pt_slot_hour = fields.Float(string='Time Slot')
    sale_line_id = fields.Many2one('sale.order.line', string='Sales Order Line', copy=False, index='btree_not_null')
    pos_order_line_id = fields.Integer(string='POS Order Line ID', copy=False, index='btree_not_null')
    invoice_id = fields.Many2one('account.move', string='Invoice', copy=False)
    refund_move_id = fields.Many2one('account.move', string='Credit Note', copy=False)
    freeze_log_ids = fields.One2many('gym.membership.freeze.log', 'membership_id', string='Freeze History')
    pt_session_ids = fields.One2many('gym.pt.session', 'membership_id', string='PT Sessions')
    days_remaining = fields.Integer(string='Days Left', compute='_compute_days_remaining')
    allow_freeze = fields.Boolean(related='product_id.allow_freeze', readonly=True)
    max_freeze_days = fields.Integer(related='product_id.max_freeze_days', readonly=True)
    used_freeze_days = fields.Integer(
        string='Used Freeze Days', compute='_compute_freeze_quota', store=True)
    remaining_freeze_days = fields.Integer(
        string='Remaining Freeze Days', compute='_compute_freeze_quota', store=True)
    can_freeze = fields.Boolean(string='Can Freeze', compute='_compute_can_freeze')

    @api.model_create_multi
    def create(self, vals_list):
        Seq = self.env['ir.sequence'].sudo()
        for vals in vals_list:
            if vals.get('name', '/') == '/':
                ref = Seq.next_by_code('gym.membership') or '/'
                while ref != '/' and self.sudo().search_count([('name', '=', ref)]):
                    ref = Seq.next_by_code('gym.membership') or '/'
                vals['name'] = ref
        return super().create(vals_list)

    @api.depends('start_date', 'product_id')
    def _compute_end_date(self):
        for rec in self:
            if rec.start_date and rec.product_id:
                rec.end_date = rec._end_date_for(rec.product_id, rec.start_date)
            elif not rec.end_date:
                rec.end_date = False

    @api.model
    def _end_date_for(self, product, start_date):
        """start + duration - 1 day (e.g. 2026-10-22 + 1 month -> 2026-11-21)."""
        tmpl = product.product_tmpl_id if product._name == 'product.product' else product
        value = tmpl.membership_duration_val or 0
        unit = tmpl.membership_duration_unit or 'months'
        if not value:
            return start_date
        delta = relativedelta(**{unit: value})
        return start_date + delta - timedelta(days=1)

    def _compute_days_remaining(self):
        today = fields.Date.context_today(self)
        for rec in self:
            rec.days_remaining = max((rec.end_date - today).days, 0) if rec.end_date else 0

    @api.depends('product_id.allow_freeze', 'product_id.max_freeze_days', 'freeze_log_ids.freeze_days')
    def _compute_freeze_quota(self):
        for rec in self:
            used = sum(rec.freeze_log_ids.mapped('freeze_days'))
            rec.used_freeze_days = used
            rec.remaining_freeze_days = max(rec.max_freeze_days - used, 0) if rec.allow_freeze else 0

    @api.depends('state', 'allow_freeze', 'remaining_freeze_days')
    def _compute_can_freeze(self):
        for rec in self:
            rec.can_freeze = (rec.state == 'active') and rec.allow_freeze and (rec.remaining_freeze_days > 0)

    # ------------------------------------------------------------------
    # Biometric hooks (implemented by dallah_gym_zkbio)
    # ------------------------------------------------------------------
    def _gym_gate_push(self):
        """Grant / update turnstile access. Overridden by dallah_gym_zkbio."""
        return True

    def _gym_gate_suspend(self):
        """Suspend turnstile access (freeze). Overridden by dallah_gym_zkbio."""
        return True

    def _gym_gate_revoke(self):
        """Revoke turnstile access (refund / cancellation). Overridden by dallah_gym_zkbio."""
        return True

    # ------------------------------------------------------------------
    # Wizards (Freeze & Refund)
    # ------------------------------------------------------------------
    def action_open_freeze_wizard(self):
        self.ensure_one()
        if self.state != 'active':
            raise UserError(self.env._("Only active memberships can be frozen."))
        if not self.allow_freeze:
            raise UserError(self.env._(
                "Freezing is not allowed for plan '%s'.", self.product_id.display_name))
        if self.remaining_freeze_days <= 0:
            raise UserError(self.env._(
                "Freeze is locked: all %(max)s allowed freeze day(s) have already been used.",
                max=self.max_freeze_days))
        return {
            'name': self.env._("Freeze Membership"),
            'type': 'ir.actions.act_window',
            'res_model': 'gym.membership.freeze.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_membership_id': self.id},
        }

    def action_open_refund_wizard(self):
        self.ensure_one()
        return {
            'name': self.env._("Pro-Rata Cancellation & Refund"),
            'type': 'ir.actions.act_window',
            'res_model': 'gym.membership.refund.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_membership_id': self.id,
                'default_amount_paid': self.amount_paid,
            },
        }

    # ------------------------------------------------------------------
    # Shared Pro-Rata Calculation & Cancellation (Back-Office & POS)
    # ------------------------------------------------------------------
    def _compute_pro_rata_breakdown(self, cancellation_date=None, amount_paid=None):
        """Return pro-rata day counts and unused refund amount as of `cancellation_date`."""
        self.ensure_one()
        cancel_date = fields.Date.to_date(cancellation_date) if cancellation_date else fields.Date.context_today(self)
        amount = amount_paid if (amount_paid is not None and amount_paid) else (self.amount_paid or 0.0)
        frozen_days = sum(self.freeze_log_ids.mapped('freeze_days'))
        if self.start_date and self.end_date:
            total = (self.end_date - self.start_date).days + 1 - frozen_days
        else:
            total = 0
        consumed = 0
        if self.start_date and cancel_date:
            consumed = (cancel_date - self.start_date).days + 1
            consumed -= sum(
                (min(log.freeze_end_date, cancel_date) - log.freeze_start_date).days + 1
                for log in self.freeze_log_ids
                if log.freeze_days > 0 and log.freeze_start_date <= cancel_date)
        total = max(total, 0)
        consumed = min(max(consumed, 0), total)
        unused = max(total - consumed, 0)
        rate = (amount / total) if total else 0.0
        refund = max(float_round(amount - rate * consumed, precision_digits=2), 0.0)
        used_amount = max(float_round(amount - refund, precision_digits=2), 0.0)
        return {
            'total_plan_days': total,
            'days_consumed': consumed,
            'days_unused': unused,
            'daily_rate': rate,
            'used_amount': used_amount,
            'calculated_refund_amount': refund,
        }

    def _cancel_membership_and_release(self, cancellation_date=None, refund_amount=0.0,
                                       refund_move=None, reason=None, source_label=None):
        """Cancel active/frozen membership, release future PT/class slots, and revoke gate access."""
        cancel_date = fields.Date.to_date(cancellation_date) if cancellation_date else fields.Date.context_today(self)
        for membership in self:
            membership.freeze_log_ids.filtered(lambda l: l.state == 'running').write({'state': 'done'})
            vals = {'state': 'cancelled', 'is_frozen': False}
            if refund_move:
                vals['refund_move_id'] = refund_move.id
            membership.write(vals)
            membership.pt_session_ids.filtered(
                lambda s: s.state == 'scheduled' and s.session_date >= cancel_date
            ).write({'state': 'cancelled'})
            prefix = f" ({source_label})" if source_label else ''
            membership.message_post(body=self.env._(
                "Membership cancelled%(prefix)s on %(date)s. Refund %(amount)s %(cur)s. Reason: %(reason)s",
                prefix=prefix, date=cancel_date, amount=refund_amount,
                cur=membership.currency_id.name, reason=reason or '-'))
            membership._gym_gate_revoke()
        return True

    # ------------------------------------------------------------------
    # Unfreeze
    # ------------------------------------------------------------------
    def action_unfreeze(self):
        """End the vacation freeze today: give the unused frozen days back, reactivate, re-open the gate."""
        if not self.env.user.has_group('dallah_gym_core.group_gym_receptionist'):
            raise AccessError(self.env._("Only branch receptionists and managers can unfreeze a membership."))
        today = fields.Date.context_today(self)
        for membership in self:
            if membership.state != 'frozen':
                raise UserError(self.env._(
                    "%s is not frozen.", membership.display_name))
        for membership in self.sudo():
            returned = 0
            for log in membership.freeze_log_ids.filtered(lambda l: l.state == 'running'):
                used = min(max((today - log.freeze_start_date).days, 0), log.freeze_days)
                returned += log.freeze_days - used
                log.write({
                    'state': 'done',
                    'freeze_days': used,
                    'freeze_end_date': log.freeze_start_date + timedelta(days=max(used - 1, 0)),
                })
            vals = {'state': 'active', 'is_frozen': False}
            if returned and membership.end_date:
                vals['end_date'] = membership.end_date - timedelta(days=returned)
            membership.write(vals)
            partner = membership.partner_id
            if partner.current_membership_id.state != 'active':
                partner.current_membership_id = membership
            membership.message_post(body=self.env._(
                "Membership unfrozen on %(today)s by %(user)s. %(days)s unused frozen day(s) returned. "
                "New expiry: %(expiry)s.",
                today=today, user=self.env.user.name, days=returned, expiry=membership.end_date))
        self._gym_gate_push()
        return True

    # ------------------------------------------------------------------
    # Crons
    # ------------------------------------------------------------------
    @api.model
    def _cron_restore_frozen_memberships(self):
        """Daily 00:05: restore memberships whose freeze period ended, re-enable turnstiles.

        Also moves memberships past their end date to 'expired'.
        """
        today = fields.Date.context_today(self)
        frozen = self.search([('state', '=', 'frozen')])
        to_restore = self.browse()
        for membership in frozen:
            running = membership.freeze_log_ids.filtered(lambda l: l.state == 'running')
            if running and all(log.freeze_end_date < today for log in running):
                running.write({'state': 'done'})
                to_restore |= membership
        if to_restore:
            to_restore.write({'state': 'active', 'is_frozen': False})
            for membership in to_restore:
                membership.message_post(body=self.env._("Freeze ended, membership restored."))
                membership._gym_gate_push()
        # Expired contracts: turnstile end_time already stops access, no revoke call needed
        expired = self.search([('state', '=', 'active'), ('end_date', '<', today)])
        if expired:
            expired.write({'state': 'expired'})
            # the gate end_time follows the member's current plan: switch to a plan that is still active
            for partner in expired.partner_id.filtered(lambda p: p.current_membership_id in expired):
                best = partner._gym_repoint_current_membership(exclude=expired)
                if best:
                    best._gym_gate_push()
        return True

    @api.model
    def _cron_send_expiry_reminders(self):
        """Daily 08:00: e-mail members whose days left == plan reminder lead."""
        template = self.env.ref('dallah_gym_core.mail_template_gym_renewal_reminder', raise_if_not_found=False)
        if not template:
            return False
        today = fields.Date.context_today(self)
        for membership in self.search([('state', '=', 'active'), ('end_date', '>=', today)]):
            lead = membership.product_id.reminder_days_before
            if lead and (membership.end_date - today).days == lead and membership.partner_id.email:
                template.send_mail(membership.id, force_send=False)
        return True
