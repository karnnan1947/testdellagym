from odoo import fields, models


class ResCompany(models.Model):
    _inherit = 'res.company'

    gym_cr_number = fields.Char(
        string='CR Number', help='Commercial Registration number, printed in the header of the customer receipt.')
