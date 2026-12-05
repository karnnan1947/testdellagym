from odoo import api, fields, models
from odoo.exceptions import ValidationError


class GymMembershipFreezeLog(models.Model):
    _name = 'gym.membership.freeze.log'
    _description = 'Membership Vacation Freeze Log'
    _order = 'freeze_start_date desc, id desc'

    partner_id = fields.Many2one('res.partner', string='Member', required=True, index=True)
    membership_id = fields.Many2one('gym.membership', string='Membership', required=True, ondelete='cascade', index=True)
    freeze_start_date = fields.Date(string='Freeze Start', required=True)
    freeze_end_date = fields.Date(string='Freeze End', required=True)
    freeze_days = fields.Integer(string='Frozen Days')
    reason = fields.Text(string='Reason')
    state = fields.Selection([('running', 'Running'), ('done', 'Done')], string='Status', default='running')
    processed_by = fields.Many2one('res.users', string='Processed By', default=lambda self: self.env.user)

    @api.constrains('membership_id', 'freeze_days', 'freeze_start_date', 'freeze_end_date')
    def _check_freeze_allowance(self):
        for log in self:
            if log.freeze_days < 0:
                raise ValidationError(self.env._("Frozen Days cannot be negative."))
            if log.freeze_start_date and log.freeze_end_date and log.freeze_end_date < log.freeze_start_date:
                raise ValidationError(self.env._("Freeze End Date must be on or after Freeze Start Date."))
        for membership in self.mapped('membership_id'):
            if not membership.allow_freeze:
                raise ValidationError(self.env._(
                    "Freezing is not allowed for plan '%s'.", membership.product_id.display_name))
            total_days = sum(membership.freeze_log_ids.mapped('freeze_days'))
            if total_days > membership.max_freeze_days:
                raise ValidationError(self.env._(
                    "Total freeze days (%(total)s) exceed the maximum allowed (%(max)s) for plan '%(plan)s'.",
                    total=total_days, max=membership.max_freeze_days, plan=membership.product_id.display_name))
