from urllib.parse import urlparse

from odoo import api, fields, models

from .res_branch import GLOBAL_MODES


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    zkbio_connection_mode = fields.Selection(
        GLOBAL_MODES, string='Turnstile Connection Mode', config_parameter='dallah_gym_zkbio.connection_mode',
        default='zkbio_central',
        help='Default for every branch; a branch can override it on its form (Turnstile Connection).')
    zkbio_server_ip = fields.Char(
        string='Server Host / IP / URL', config_parameter='dallah_gym_zkbio.server_ip', default='192.168.1.100',
        help='Static IP, DDNS name or full URL of the central ZKBio CVSecurity server '
             '(e.g. 203.0.113.10, dallahgym.ddns.net or https://zkbio.dallahgym.qa). A full URL is used as '
             'typed: the Port field is then ignored.')
    zkbio_server_port = fields.Char(
        string='Port', config_parameter='dallah_gym_zkbio.server_port', default='8098')
    zkbio_skip_ssl_verify = fields.Boolean(
        string='Allow Self-Signed Certificate', config_parameter='dallah_gym_zkbio.skip_ssl_verify',
        help='Do not check the HTTPS certificate of the central server (self-signed certificates).')
    zkbio_api_token = fields.Char(
        string='API Client Secret', config_parameter='dallah_gym_zkbio.api_token',
        help='Client Secret of the API client created in ZKBio (System > Authority Management > API '
             'Authorization). It is sent as ?access_token= on every ZKBio API call.')
    zkbio_timeout = fields.Integer(string='Timeout (s)', config_parameter='dallah_gym_zkbio.timeout', default=5)
    zkbio_member_dept_code = fields.Char(
        string='Member Department Code', config_parameter='dallah_gym_zkbio.member_dept_code', default='1',
        help='ZKBio department (deptCode) of the gym members created by Odoo.')
    zkbio_staff_dept_code = fields.Char(
        string='Staff Department Code', config_parameter='dallah_gym_zkbio.staff_dept_code', default='1',
        help='ZKBio department (deptCode) of the gate staff created by Odoo.')
    zkbio_pin_format = fields.Selection(
        [('numeric', 'Numeric (20260001) - recommended'),
         ('alphanumeric', 'Alphanumeric (GYM20260001)'),
         ('member_code', 'Member Code (GYM-2026-0001)')],
        string='ZKBio PIN Format', config_parameter='dallah_gym_zkbio.pin_format', default='numeric',
        help='Personnel ID (pin) of a member on ZKBio, built from the member code. Numeric works on every '
             'ProFace X [P] terminal and never collides with staff IDs (9xxxxx). Changing it after members '
             'were synchronised creates them again on ZKBio under the new ID.')
    zkbio_sync_member_photo = fields.Boolean(
        string='Sync Contact Photo to ZKBio (Face Shortcut)', config_parameter='dallah_gym_zkbio.sync_member_photo',
        help="When enabled, uploading or updating a clear front-facing photo on a member's Contact card "
             "automatically resizes it (max 500px height JPEG) and pushes it to ZKBio CVSecurity "
             "(/api/person/updatePersonnelPhoto) as a face-recognition shortcut. Palm and fingerprint still "
             "require one-time enrollment on the ProFace X [P] terminal.")
    zkbio_webhook_secret = fields.Char(
        string='Webhook Secret Token', config_parameter='dallah_gym_zkbio.webhook_secret',
        help='Value expected in the X-ZKBio-Token header of /zkbio/webhook/event calls.')
    zkbio_push_mode = fields.Selection(
        [('queue', 'Queue first - never wait for the turnstile server (recommended)'),
         ('immediate', 'Call the turnstile server during the sale')],
        string='Turnstile Update Mode', config_parameter='dallah_gym_zkbio.push_mode', default='queue',
        help="Queue first: the sale only writes a queue item; a background job sends it within seconds, "
             "so a slow or offline turnstile server never delays the cashier. "
             "Immediate: the sale waits for the call (up to the timeout) and queues it only if it fails.")
    zkbio_connection_status = fields.Char(string='Connection Status', compute='_compute_zkbio_connection_status')
    zkbio_branch_ids = fields.Many2many('res.branch', string='Branch Gate Door Mapping',
                                        compute='_compute_zkbio_branch_ids')
    zkbio_central_needed = fields.Boolean(compute='_compute_zkbio_mode_flags')
    zkbio_api_needed = fields.Boolean(compute='_compute_zkbio_mode_flags')
    zkbio_adms_needed = fields.Boolean(compute='_compute_zkbio_mode_flags')
    zkbio_adms_server_address = fields.Char(string='Server Address', compute='_compute_zkbio_adms_endpoint')
    zkbio_adms_endpoint_url = fields.Char(string='Terminal Endpoint', compute='_compute_zkbio_adms_endpoint')
    zkbio_adms_device_count = fields.Integer(compute='_compute_zkbio_adms_endpoint')
    zkbio_adms_pending_count = fields.Integer(compute='_compute_zkbio_adms_endpoint')

    def _compute_zkbio_connection_status(self):
        icp = self.env['ir.config_parameter'].sudo()
        ok = icp.get_bool('dallah_gym_zkbio.last_ping_ok')
        last = icp.get_str('dallah_gym_zkbio.last_ping')
        if not last:
            status = self.env._("⚪ Never tested")
        elif ok:
            status = self.env._("🟢 Connected (Last Ping: %s)", last)
        else:
            status = self.env._("🔴 Not reachable (Last Ping: %s)", last)
        for rec in self:
            rec.zkbio_connection_status = status

    def _compute_zkbio_branch_ids(self):
        branches = self.env['res.branch'].search([])
        for rec in self:
            rec.zkbio_branch_ids = branches

    @api.depends('zkbio_connection_mode')
    def _compute_zkbio_mode_flags(self):
        overrides = set(self.env['res.branch'].sudo().search([]).mapped('zkbio_branch_mode'))
        for rec in self:
            rec.zkbio_central_needed = rec.zkbio_connection_mode == 'zkbio_central' or 'zkbio_central' in overrides
            rec.zkbio_api_needed = rec.zkbio_central_needed or 'zkbio_branch_api' in overrides
            rec.zkbio_adms_needed = rec.zkbio_connection_mode == 'adms_direct' or 'adms_direct' in overrides

    def _compute_zkbio_adms_endpoint(self):
        base = self.env['ir.config_parameter'].sudo().get_str('web.base.url')
        host = urlparse(base).hostname or base
        Device = self.env['zkbio.device'].sudo()
        devices = Device.search_count([('source', '=', 'adms'), ('state', '!=', 'draft')])
        pending = Device.search_count([('source', '=', 'adms'), ('state', '=', 'draft')])
        for rec in self:
            rec.zkbio_adms_server_address = host
            rec.zkbio_adms_endpoint_url = f"{base.rstrip('/')}/iclock/cdata" if base else False
            rec.zkbio_adms_device_count = devices
            rec.zkbio_adms_pending_count = pending

    def action_test_zkbio_connection(self):
        self.ensure_one()
        self.execute()  # persist the values typed before testing
        ok, message = self.env['zkbio.api.service'].ping()
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {
                'type': 'success' if ok else 'danger',
                'sticky': True,
                'title': self.env._("ZKBio CVSecurity"),
                'message': message,
                'next': {'type': 'ir.actions.client', 'tag': 'reload'},
            },
        }

    def action_fetch_zkbio_catalog(self):
        self.ensure_one()
        self.execute()  # persist the connection values typed before fetching
        ok, message = self.env['zkbio.api.service'].sync_access_groups_and_devices()
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {
                'type': 'success' if ok else 'danger', 'sticky': not ok,
                'title': self.env._("ZKBio CVSecurity"), 'message': message,
                'next': {'type': 'ir.actions.client', 'tag': 'reload'},
            },
        }

    def action_open_zkbio_branch_mapping(self):
        return {
            'type': 'ir.actions.act_window', 'res_model': 'res.branch', 'name': self.env._("Branch Gate Door Mapping"),
            'view_mode': 'list,form',
            'views': [(self.env.ref('dallah_gym_zkbio.view_res_branch_zkbio_mapping_list').id, 'list'), (False, 'form')],
        }

    def action_open_adms_devices(self):
        action = self.env['ir.actions.act_window']._for_xml_id('dallah_gym_zkbio.action_zkbio_adms_device')
        return action

    def action_zkbio_resync_all(self):
        self.ensure_one()
        self.execute()  # the connection mode just chosen must apply
        count = self.env['zkbio.api.service'].resync_people()
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {
                'type': 'success', 'sticky': False, 'title': self.env._("Turnstiles"),
                'message': self.env._("%s member / staff record(s) re-sent to their turnstiles.", count),
                'next': {'type': 'ir.actions.client', 'tag': 'reload'},
            },
        }
