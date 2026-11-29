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
    reminder_days_before = fields.Integer(
        string='Reminder Lead (Days)', default=10,
        help='Days before expiry to trigger automated email notice.')

    @api.constrains('is_gym_membership', 'membership_type', 'membership_duration_val', 'pt_total_sessions')
    def _check_gym_membership_fields(self):
        for tmpl in self:
            if not tmpl.is_gym_membership:
                continue
            if tmpl.membership_duration_val <= 0:
                raise ValidationError(self.env._("Duration Value must be greater than 0 for gym memberships."))
            if tmpl.membership_type in ('pt', 'class') and tmpl.pt_total_sessions <= 0:
                raise ValidationError(self.env._(
                    "Total Sessions must be greater than 0 for Personal Training or Class packages."))
