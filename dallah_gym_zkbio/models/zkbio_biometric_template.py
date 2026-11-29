from odoo import fields, models

# OPERLOG line prefix uploaded by the terminal -> table name of the matching download command.
UPLOAD_TABLES = {
    'FP': 'FINGERTMP',
    'FINGERTMP': 'FINGERTMP',
    'FACE': 'FACE',
    'BIODATA': 'BIODATA',
    'BIOPHOTO': 'BIOPHOTO',
    'USERPIC': 'USERPIC',
}
# Keys that identify one template of a user, per table (a newer upload with the same keys replaces it).
TEMPLATE_KEYS = {
    'FINGERTMP': ('fid',),
    'FACE': ('fid',),
    'BIODATA': ('no', 'index', 'type'),
    'BIOPHOTO': ('type',),
    'USERPIC': (),
}


class ZkbioBiometricTemplate(models.Model):
    """Face / palm / fingerprint template enrolled on a direct terminal.

    Kept so that a member enrolled once is copied to every terminal of the branches they may enter,
    and restored after a freeze (a frozen member is deleted from the terminals).
    """
    _name = 'zkbio.biometric.template'
    _description = 'Biometric Template (Direct Terminals)'
    _order = 'pin, table_name, template_key'

    pin = fields.Char(string='Device User ID', required=True, index=True)
    partner_id = fields.Many2one('res.partner', string='Member', index='btree_not_null', ondelete='cascade')
    employee_id = fields.Many2one('hr.employee', string='Staff', index='btree_not_null', ondelete='cascade')
    table_name = fields.Char(string='Type', required=True)
    template_key = fields.Char(string='Template Key', required=True)
    body = fields.Text(string='Template Data', required=True)
    source_device_id = fields.Many2one('zkbio.device', string='Enrolled On', ondelete='set null')

    _template_uniq = models.Constraint(
        'unique(pin, table_name, template_key)', 'This biometric template is already stored.')

    def _command_text(self):
        self.ensure_one()
        return f"DATA UPDATE {self.table_name} {self.body}"
