import re

from odoo import api, fields, models

COMMAND_TYPES = [
    ('user_upsert', 'Add / Update User'),
    ('user_delete', 'Delete User'),
    ('template', 'Biometric Template'),
    ('info', 'Query Info'),
    ('unlock', 'Unlock Door'),
    ('reboot', 'Reboot'),
    ('option', 'Set Options'),
    ('custom', 'Custom'),
]


class ZkbioDeviceCommand(models.Model):
    """Command queued for a direct (ADMS) terminal.

    The terminal polls GET /iclock/getrequest, receives 'C:<id>:<command>' and acknowledges each one
    on POST /iclock/devicecmd (ID=<id>&Return=<code>). Odoo never connects to the terminal.
    """
    _name = 'zkbio.device.command'
    _description = 'Direct Terminal Command (ADMS)'
    _order = 'id desc'

    device_id = fields.Many2one('zkbio.device', string='Terminal', required=True, index=True, ondelete='cascade',
                                domain=[('source', '=', 'adms')])
    branch_id = fields.Many2one(related='device_id.adms_branch_id', string='Branch', store=True)
    command_type = fields.Selection(COMMAND_TYPES, string='Type', required=True, default='custom')
    command_text = fields.Text(string='Command', required=True, groups='base.group_system',
                               help="Raw ADMS command, e.g. 'REBOOT' or 'DATA DELETE USERINFO PIN=20260001'.")
    pin = fields.Char(string='Device User ID', index=True)
    partner_id = fields.Many2one('res.partner', string='Member', index='btree_not_null', ondelete='set null')
    employee_id = fields.Many2one('hr.employee', string='Staff', index='btree_not_null', ondelete='set null')
    state = fields.Selection(
        [('pending', 'Pending'), ('sent', 'Sent'), ('done', 'Done'), ('error', 'Error'),
         ('cancelled', 'Cancelled')],
        string='Status', default='pending', required=True, index=True)
    attempts = fields.Integer(string='Attempts', default=0, copy=False)
    return_code = fields.Char(string='Return Code', copy=False)
    response = fields.Char(string='Response', copy=False)
    sent_date = fields.Datetime(string='Sent', copy=False)
    ack_date = fields.Datetime(string='Acknowledged', copy=False)
    summary = fields.Char(string='Summary', compute='_compute_summary')

    @api.depends('command_text')
    def _compute_summary(self):
        """Readable command without the biometric data (long template / photo values are masked)."""
        for command in self:
            text = command.sudo().command_text or ''
            text = re.sub(r'=([^\t]{40,})', lambda m: '=<%d bytes>' % len(m.group(1)), text).replace('\t', '  ')
            command.summary = text if len(text) <= 160 else text[:157] + '...'

    @api.depends('device_id', 'command_type')
    def _compute_display_name(self):
        types = dict(COMMAND_TYPES)
        for command in self:
            command.display_name = f"C:{command.id or '?'} {types.get(command.command_type, '')}"

    def _mark_sent(self):
        now = fields.Datetime.now()
        for command in self:
            command.write({'state': 'sent', 'sent_date': now, 'attempts': command.attempts + 1})
        return True

    def _mark_done(self, return_code=None, response=None):
        """Acknowledgement from the terminal: Return=0 is a success, anything else an error."""
        code = str(return_code).strip() if return_code is not None else ''
        vals = {
            'state': 'done' if code in ('', '0') else 'error',
            'ack_date': fields.Datetime.now(),
            'return_code': code or False,
        }
        if response:
            vals['response'] = response[:250]
        self.write(vals)
        return True

    def action_retry(self):
        self.filtered(lambda c: c.state in ('error', 'cancelled', 'sent')).write(
            {'state': 'pending', 'return_code': False})
        return True

    def action_cancel(self):
        self.filtered(lambda c: c.state in ('pending', 'sent')).write({'state': 'cancelled'})
        return True
