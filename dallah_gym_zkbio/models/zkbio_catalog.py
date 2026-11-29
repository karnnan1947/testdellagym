from odoo import fields, models


class ZkbioAccessGroup(models.Model):
    """Door access group (ZKBio 'access level') copied from the ZKBio server."""
    _name = 'zkbio.access.group'
    _description = 'ZKBio Access Group'
    _order = 'name, id'

    name = fields.Char(string='Name', required=True)
    zkbio_id = fields.Char(string='ZKBio ID', required=True, index=True,
                           help='Identifier of the access group on the ZKBio server. This is the value sent '
                                'to the turnstile server when a member is synchronised.')
    active = fields.Boolean(default=True)
    missing_in_zkbio = fields.Boolean(
        string='Not Found in ZKBio', readonly=True,
        help='Set when the last fetch from ZKBio did not return this group any more.')
    last_synced = fields.Datetime(string='Last Fetched', readonly=True)
    branch_ids = fields.One2many('res.branch', 'zkbio_group_id', string='Branches')

    _zkbio_id_uniq = models.Constraint('unique(zkbio_id)', 'This ZKBio access group already exists.')


class ZkbioDevice(models.Model):
    """Turnstile / controller device copied from the ZKBio server."""
    _name = 'zkbio.device'
    _description = 'ZKBio Turnstile Device'
    _order = 'name, id'

    name = fields.Char(string='Device Name', required=True)
    zkbio_id = fields.Char(string='ZKBio ID', required=True, index=True,
                           help='Identifier of the device on the ZKBio server.')
    serial_number = fields.Char(string='Serial Number')
    active = fields.Boolean(default=True)
    missing_in_zkbio = fields.Boolean(
        string='Not Found in ZKBio', readonly=True,
        help='Set when the last fetch from ZKBio did not return this device any more.')
    last_synced = fields.Datetime(string='Last Fetched', readonly=True)
    branch_ids = fields.Many2many('res.branch', 'res_branch_zkbio_device_rel', 'device_id', 'branch_id',
                                  string='Branches')

    _zkbio_id_uniq = models.Constraint('unique(zkbio_id)', 'This ZKBio device already exists.')
