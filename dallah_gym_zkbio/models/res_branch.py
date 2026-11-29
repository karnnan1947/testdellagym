from odoo import api, fields, models


class ResBranch(models.Model):
    _inherit = 'res.branch'

    zkbio_group_id = fields.Many2one(
        'zkbio.access.group', string='ZKBio Access Group', domain=[('missing_in_zkbio', '=', False)],
        help='Door access group of this branch, fetched from ZKBio (Settings > Fetch Access Groups & Devices).')
    zkbio_gate_device_ids = fields.Many2many(
        'zkbio.device', 'res_branch_zkbio_device_rel', 'branch_id', 'device_id',
        string='Turnstile Devices', domain=[('missing_in_zkbio', '=', False)],
        help='Turnstile devices of this branch, fetched from ZKBio. A branch can have several '
             '(for example an entry and an exit turnstile). Used to map imported gate scans to the branch.')
    zkbio_mapping_warning = fields.Char(string='Gate Mapping Check', compute='_compute_zkbio_mapping_warning')
    zkbio_access_group_id = fields.Char(
        string='ZKBio Access Group ID (manual)',
        help='Manual fallback, used only when no access group is picked above (e.g. GRP_IZGHAWA_MEN).')
    zkbio_device_ids = fields.Char(
        string='Turnstile Devices (manual)',
        help='Manual fallback: comma-separated ZKBio device names / serials (e.g. ProFace-BBM-01, ProFace-BBM-02). '
             'Used together with the devices picked above to map imported gate scans to the branch.')

    @api.depends('zkbio_group_id', 'zkbio_group_id.missing_in_zkbio', 'zkbio_access_group_id',
                 'zkbio_gate_device_ids', 'zkbio_gate_device_ids.missing_in_zkbio', 'zkbio_device_ids')
    def _compute_zkbio_mapping_warning(self):
        for branch in self:
            issues = []
            if not branch._zkbio_group_code():
                issues.append(self.env._("no access group: members get no gate access for this branch"))
            elif branch.zkbio_group_id.missing_in_zkbio:
                issues.append(self.env._("the access group is no longer found in ZKBio"))
            if not branch._zkbio_device_list():
                issues.append(self.env._("no turnstile device: gate scans cannot be matched to this branch"))
            if branch.zkbio_gate_device_ids.filtered('missing_in_zkbio'):
                issues.append(self.env._("a picked device is no longer found in ZKBio"))
            devices = branch.zkbio_gate_device_ids
            if devices:
                others = self.env['res.branch'].sudo().search([
                    ('id', '!=', branch._origin.id), ('zkbio_gate_device_ids', 'in', devices.ids)])
                if others:
                    issues.append(self.env._("a device is also used by %s", ", ".join(others.mapped('name'))))
            branch.zkbio_mapping_warning = "; ".join(issues) if issues else False

    def _zkbio_group_code(self):
        """Access group identifier sent to ZKBio: the picked group, else the manual text."""
        self.ensure_one()
        group = self.sudo().zkbio_group_id
        return group.zkbio_id or (self.zkbio_access_group_id or '').strip()

    def _zkbio_device_list(self):
        """Lower-cased names / serials / ids of the branch devices (picked + manual)."""
        self.ensure_one()
        names = [d.strip().lower() for d in (self.zkbio_device_ids or '').split(',') if d.strip()]
        for device in self.sudo().zkbio_gate_device_ids:
            names += [v.strip().lower() for v in (device.name, device.serial_number, device.zkbio_id) if v]
        return names


class ResPartner(models.Model):
    _inherit = 'res.partner'

    zkbio_card_number = fields.Char(string='Badge / Card Number', copy=False,
                                    help='Physical badge bound in ZKBio. Falls back to the QID when empty.')
    zkbio_queue_ids = fields.One2many('zkbio.sync.queue', 'partner_id', string='ZKBio Sync Queue')
