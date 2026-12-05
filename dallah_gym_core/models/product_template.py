from odoo import api, fields, models
from odoo.exceptions import ValidationError


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    is_gym_membership = fields.Boolean(
        string='Is Gym Membership', default=False, index=True,
        help='Enables membership calculation & POS pre-payment check.')
    membership_type = fields.Selection(
        [('gym', 'Gym Access'), ('pt', 'Personal Training'), ('class', 'Class / Taekwondo')],
        string='Category')
    membership_duration_val = fields.Integer(string='Duration Value', default=1)
    membership_duration_unit = fields.Selection(
        [('days', 'Days'), ('weeks', 'Weeks'), ('months', 'Months'), ('years', 'Years')],
        string='Duration Unit', default='months')
    pt_total_sessions = fields.Integer(string='Total Sessions', default=0)
    pt_session_duration = fields.Float(
        string='Session Duration (Hours)', default=1.0,
        help='Duration of each PT/Class session in hours (e.g. 1.0 = 1 hour, 2.0 = 2 hours).')
    reminder_days_before = fields.Integer(
        string='Reminder Lead (Days)', default=10,
        help='Days before expiry to trigger automated email notice.')
    allow_freeze = fields.Boolean(
        string='Allow Freeze', default=False,
        help='Allows freezing active memberships sold under this plan.')
    max_freeze_days = fields.Integer(
        string='Max Freeze Days', default=0,
        help='Maximum cumulative days a membership on this plan can be frozen.')

    @api.model
    def _default_freeze_policy(self, duration_val, duration_unit):
        """Return (allow_freeze, max_freeze_days) matching Dallah Gym's plan schedule."""
        val = duration_val or 0
        if duration_unit == 'years' and val >= 1:
            return True, 30
        if duration_unit == 'months':
            if val >= 12:
                return True, 30
            if val >= 6:
                return True, 20
            if val >= 3:
                return True, 15
            if val >= 2:
                return True, 10
        return False, 0

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('is_gym_membership') and 'allow_freeze' not in vals:
                allow, days = self._default_freeze_policy(
                    vals.get('membership_duration_val', 1),
                    vals.get('membership_duration_unit', 'months'),
                )
                vals['allow_freeze'] = allow
                if 'max_freeze_days' not in vals:
                    vals['max_freeze_days'] = days
        return super().create(vals_list)

    @api.onchange('is_gym_membership', 'membership_duration_val', 'membership_duration_unit')
    def _onchange_gym_freeze_defaults(self):
        for tmpl in self:
            if not tmpl.is_gym_membership:
                tmpl.allow_freeze = False
                tmpl.max_freeze_days = 0
                continue
            allow, days = self._default_freeze_policy(
                tmpl.membership_duration_val, tmpl.membership_duration_unit)
            tmpl.allow_freeze = allow
            tmpl.max_freeze_days = days

    @api.onchange('allow_freeze')
    def _onchange_allow_freeze(self):
        for tmpl in self:
            if not tmpl.allow_freeze:
                tmpl.max_freeze_days = 0
            elif tmpl.max_freeze_days <= 0:
                _, days = self._default_freeze_policy(
                    tmpl.membership_duration_val, tmpl.membership_duration_unit)
                tmpl.max_freeze_days = days or 10

    @api.constrains('is_gym_membership', 'membership_type', 'membership_duration_val',
                    'pt_total_sessions', 'pt_session_duration', 'allow_freeze', 'max_freeze_days')
    def _check_gym_membership_fields(self):
        for tmpl in self:
            if not tmpl.is_gym_membership:
                continue
            if tmpl.membership_duration_val <= 0:
                raise ValidationError(self.env._("Duration Value must be greater than 0 for gym memberships."))
            if tmpl.membership_type in ('pt', 'class') and tmpl.pt_total_sessions <= 0:
                raise ValidationError(self.env._(
                    "Total Sessions must be greater than 0 for Personal Training or Class packages."))
            if tmpl.membership_type in ('pt', 'class') and tmpl.pt_session_duration <= 0:
                raise ValidationError(self.env._(
                    "Session Duration must be greater than 0 for Personal Training or Class packages."))
            if tmpl.max_freeze_days < 0:
                raise ValidationError(self.env._("Max Freeze Days cannot be negative."))
            if tmpl.allow_freeze and tmpl.max_freeze_days <= 0:
                raise ValidationError(self.env._(
                    "Max Freeze Days must be greater than 0 when Allow Freeze is enabled."))
