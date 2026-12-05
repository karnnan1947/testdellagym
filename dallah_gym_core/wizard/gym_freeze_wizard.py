from odoo import api, fields, models
from odoo.exceptions import UserError


class GymMembershipFreezeWizard(models.TransientModel):
    _name = 'gym.membership.freeze.wizard'
    _description = 'Membership Vacation Freeze Wizard'

    membership_id = fields.Many2one('gym.membership', string='Membership', required=True)
    partner_id = fields.Many2one(related='membership_id.partner_id')
    membership_start_date = fields.Date(related='membership_id.start_date', string='Plan Start')
    current_end_date = fields.Date(related='membership_id.end_date', string='Current Expiry')
    allow_freeze = fields.Boolean(related='membership_id.allow_freeze')
    max_freeze_days = fields.Integer(related='membership_id.max_freeze_days')
    used_freeze_days = fields.Integer(related='membership_id.used_freeze_days')
    remaining_freeze_days = fields.Integer(related='membership_id.remaining_freeze_days')
    freeze_start_date = fields.Date(string='Freeze Start', required=True, default=fields.Date.context_today)
    freeze_end_date = fields.Date(string='Freeze End', required=True)
    freeze_days = fields.Integer(string='Frozen Days', compute='_compute_freeze_days')
    max_allowed_end_date = fields.Date(string='Max Allowed Freeze End', compute='_compute_freeze_days')
    new_end_date = fields.Date(string='New Expiry', compute='_compute_freeze_days')
    is_freeze_locked = fields.Boolean(string='Freeze Locked', compute='_compute_freeze_days')
    lock_message = fields.Char(string='Lock Reason', compute='_compute_freeze_days')
    reason = fields.Text(string='Reason')

    def _freeze_lock_reason(self):
        """Return a user-facing error/lock reason when freezing must be blocked, else False."""
        self.ensure_one()
        membership = self.membership_id
        today = fields.Date.context_today(self)
        if not membership:
            return self.env._("Select an active membership to freeze.")
        if membership.state != 'active':
            return self.env._("Only active memberships can be frozen.")
        if membership.end_date and membership.end_date < today:
            return self.env._(
                "This membership already expired on %s and cannot be frozen.", membership.end_date)
        if not membership.allow_freeze:
            return self.env._(
                "Freezing is not allowed for plan '%s'.", membership.product_id.display_name)
        if membership.remaining_freeze_days <= 0:
            return self.env._(
                "Freeze locked: all %(max)s allowed freeze day(s) have already been used.",
                max=membership.max_freeze_days)
        if not self.freeze_start_date or not self.freeze_end_date:
            return False
        if self.freeze_end_date < self.freeze_start_date:
            return self.env._("Freeze end date must be on or after the start date.")
        if membership.start_date and self.freeze_start_date < membership.start_date:
            return self.env._(
                "Freeze start date (%(freeze_start)s) cannot be before the membership start date (%(plan_start)s).",
                freeze_start=self.freeze_start_date, plan_start=membership.start_date)
        if membership.end_date and self.freeze_start_date > membership.end_date:
            return self.env._(
                "Freeze start date (%(freeze_start)s) cannot be after the membership expiry date (%(plan_end)s).",
                freeze_start=self.freeze_start_date, plan_end=membership.end_date)
        requested = (self.freeze_end_date - self.freeze_start_date).days + 1
        if requested > membership.remaining_freeze_days:
            max_end = fields.Date.add(self.freeze_start_date, days=membership.remaining_freeze_days - 1)
            return self.env._(
                "Freeze locked: %(req)s day(s) requested exceeds the remaining %(rem)s day(s) allowance "
                "(Plan max: %(max)s day(s)). Latest allowed Freeze End Date: %(max_end)s.",
                req=requested, rem=membership.remaining_freeze_days,
                max=membership.max_freeze_days, max_end=max_end)
        overlap = membership.freeze_log_ids.filtered(
            lambda l: l.freeze_days > 0 and l.freeze_start_date <= self.freeze_end_date
            and l.freeze_end_date >= self.freeze_start_date)
        if overlap:
            return self.env._(
                "Freeze dates overlap an existing freeze period (%(s)s to %(e)s).",
                s=overlap[0].freeze_start_date, e=overlap[0].freeze_end_date)
        return False

    @api.depends(
        'freeze_start_date', 'freeze_end_date', 'membership_id',
        'membership_id.end_date', 'membership_id.start_date', 'membership_id.state',
        'membership_id.allow_freeze', 'membership_id.max_freeze_days',
        'membership_id.remaining_freeze_days', 'membership_id.freeze_log_ids.freeze_days',
    )
    def _compute_freeze_days(self):
        for wiz in self:
            if wiz.freeze_start_date and wiz.freeze_end_date and wiz.freeze_end_date >= wiz.freeze_start_date:
                wiz.freeze_days = (wiz.freeze_end_date - wiz.freeze_start_date).days + 1
            else:
                wiz.freeze_days = 0
            if wiz.freeze_start_date and wiz.allow_freeze and wiz.remaining_freeze_days > 0:
                wiz.max_allowed_end_date = fields.Date.add(
                    wiz.freeze_start_date, days=wiz.remaining_freeze_days - 1)
            else:
                wiz.max_allowed_end_date = False
            reason = wiz._freeze_lock_reason()
            wiz.lock_message = reason
            wiz.is_freeze_locked = bool(reason) or wiz.freeze_days <= 0
            wiz.new_end_date = (
                wiz.membership_id.end_date and not wiz.is_freeze_locked
                and fields.Date.add(wiz.membership_id.end_date, days=wiz.freeze_days)
            )

    def action_confirm_freeze(self):
        self.ensure_one()
        reason = self._freeze_lock_reason()
        if reason:
            raise UserError(reason)
        if self.freeze_days <= 0:
            raise UserError(self.env._("Freeze end date must be on or after the start date."))
        membership = self.membership_id
        self.env['gym.membership.freeze.log'].create({
            'partner_id': membership.partner_id.id,
            'membership_id': membership.id,
            'freeze_start_date': self.freeze_start_date,
            'freeze_end_date': self.freeze_end_date,
            'freeze_days': self.freeze_days,
            'reason': self.reason,
        })
        membership.write({
            'end_date': fields.Date.add(membership.end_date, days=self.freeze_days),
            'is_frozen': True,
            'state': 'frozen',
        })
        membership.message_post(body=self.env._(
            "Membership frozen from %(start)s to %(end)s (%(days)s days). New expiry: %(expiry)s.",
            start=self.freeze_start_date, end=self.freeze_end_date, days=self.freeze_days,
            expiry=membership.end_date))
        membership._gym_gate_suspend()
        return {'type': 'ir.actions.act_window_close'}
