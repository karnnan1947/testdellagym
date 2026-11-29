from odoo import api, fields, models


class GymMemberCheckin(models.Model):
    _inherit = 'gym.member.checkin'

    employee_id = fields.Many2one('hr.employee', string='Staff', index='btree_not_null', ondelete='set null')
    device_pin = fields.Char(string='Terminal User ID', index=True,
                             help='User ID reported by the turnstile (kept when no member / staff matches).')
    zkbio_device_id = fields.Many2one('zkbio.device', string='Terminal', index='btree_not_null', ondelete='set null')
    person_type = fields.Selection(
        [('member', 'Member'), ('staff', 'Staff'), ('unknown', 'Unknown')],
        string='Person', compute='_compute_person_type', store=True)

    @api.depends('partner_id', 'employee_id')
    def _compute_person_type(self):
        for checkin in self:
            checkin.person_type = 'member' if checkin.partner_id else 'staff' if checkin.employee_id else 'unknown'
