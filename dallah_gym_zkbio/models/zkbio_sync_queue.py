import json

from odoo import api, fields, models
from odoo.exceptions import ValidationError

MAX_RETRIES = 5


class ZkbioSyncQueue(models.Model):
    """Retry queue for ZKBio server calls (central server or a branch's own server).

    If a ZKBio server is unreachable, the POS / sale never blocks: the call is retried by cron.
    Direct (ADMS) terminals do not use this queue: their commands wait in zkbio.device.command
    until the terminal polls Odoo.
    """
    _name = 'zkbio.sync.queue'
    _description = 'ZKBio Sync Retry Queue'
    _order = 'create_date desc, id desc'

    partner_id = fields.Many2one('res.partner', string='Member', index=True, ondelete='cascade')
    employee_id = fields.Many2one('hr.employee', string='Staff', index='btree_not_null', ondelete='cascade')
    target_key = fields.Char(string='Target Key', default='central', index=True,
                             help="Technical: 'central' or 'branch:<id>' (dedicated branch server).")
    target_label = fields.Char(string='ZKBio Server', compute='_compute_target_label')
    action_type = fields.Selection(
        [('sync', 'Sync Access'), ('suspend', 'Suspend'), ('revoke', 'Revoke')],
        string='Action', required=True, default='sync')
    payload_json = fields.Text(string='Payload')
    state = fields.Selection(
        [('pending', 'Pending'), ('done', 'Done'), ('failed', 'Failed')],
        string='Status', default='pending', required=True, index=True)
    retry_count = fields.Integer(string='Retries', default=0)
    error_message = fields.Text(string='Last Error')
    last_attempt = fields.Datetime(string='Last Attempt')

    @api.constrains('partner_id', 'employee_id')
    def _check_person(self):
        for item in self:
            if not item.partner_id and not item.employee_id:
                raise ValidationError(self.env._("A ZKBio sync item needs a member or a staff member."))

    @api.depends('target_key')
    def _compute_target_label(self):
        for item in self:
            key = item.target_key or 'central'
            if key.startswith('branch:'):
                branch = self.env['res.branch'].sudo().browse(int(key.split(':', 1)[1])).exists()
                item.target_label = self.env._("Branch server: %s", branch.name or key)
            else:
                item.target_label = self.env._("Central server")

    def _person(self):
        self.ensure_one()
        return self.partner_id or self.employee_id

    def _payload(self):
        self.ensure_one()
        try:
            return json.loads(self.payload_json or '{}')
        except ValueError:
            return {}

    def action_retry_now(self):
        """Manual 'Retry Now' (ignores the retry ceiling)."""
        self._process(force=True)
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {
                'type': 'success' if all(q.state == 'done' for q in self) else 'warning',
                'message': self.env._("%(done)s of %(total)s queued sync(s) succeeded.",
                                      done=len(self.filtered(lambda q: q.state == 'done')), total=len(self)),
                'next': {'type': 'ir.actions.act_window_close'},
            },
        }

    def _process(self, force=False):
        Service = self.env['zkbio.api.service']
        for item in self.sorted('id'):
            if item.state == 'done' or (not force and item.retry_count >= MAX_RETRIES):
                continue
            person = item._person()
            if not person:
                item.write({'state': 'done', 'error_message': self.env._("The member / staff no longer exists.")})
                continue
            # Always rebuild payloads from the person's current state (dates may have changed)
            ok, error = Service._call_target(item.action_type, person, item.target_key or 'central', queue_item=item)
            vals = {'last_attempt': fields.Datetime.now(), 'retry_count': item.retry_count + 1}
            if ok:
                vals.update(state='done', error_message=False)
            else:
                vals.update(state='failed', error_message=error)
            item.write(vals)
