import re

from odoo import api, fields, models


class ResPartner(models.Model):
    _inherit = 'res.partner'

    zkbio_card_number = fields.Char(string='Badge / Card Number', copy=False,
                                    help='Physical badge bound in ZKBio. Falls back to the QID when empty.')
    zkbio_queue_ids = fields.One2many('zkbio.sync.queue', 'partner_id', string='ZKBio Sync Queue')
    zkbio_device_pin = fields.Char(
        string='Terminal User ID', compute='_compute_zkbio_device_pin', store=True, index=True,
        help='Numeric user ID of the member on direct (ADMS) terminals: the digits of the member code '
             '(GYM-2026-0001 -> 20260001).')
    zkbio_targets = fields.Char(
        string='Gate Targets', copy=False, readonly=True,
        help='Technical: turnstile servers / terminals that currently hold this member '
             '(central, branch:<id>, device:<id>).')

    @api.depends('member_id_code')
    def _compute_zkbio_device_pin(self):
        for partner in self:
            partner.zkbio_device_pin = re.sub(r'\D', '', partner.member_id_code or '') or False

    def _zkbio_device_pin(self):
        self.ensure_one()
        return self.zkbio_device_pin or str(self.id)
