from odoo import api, fields, models
from odoo.exceptions import UserError

# Where the turnstiles of a branch are driven from.
EFFECTIVE_MODES = [
    ('zkbio_central', 'Central ZKBio CVSecurity Server'),
    ('zkbio_branch_api', 'Dedicated Branch ZKBio Server'),
    ('adms_direct', 'Direct Terminals (ADMS Push to Odoo)'),
]
GLOBAL_MODES = [
    ('zkbio_central', 'Centralized ZKBio CVSecurity Server (Static IP / DDNS / URL)'),
    ('adms_direct', 'Direct Individual Terminals (ADMS Cloud Push to Odoo, HTTPS)'),
]
BRANCH_MODES = [('inherit', 'Follow Global Setting')] + EFFECTIVE_MODES


class ResBranch(models.Model):
    _inherit = 'res.branch'

    zkbio_branch_mode = fields.Selection(
        BRANCH_MODES, string='Turnstile Connection', default='inherit', required=True,
        help='Follow Global Setting: use the connection mode chosen in Settings.\n'
             'Central ZKBio Server: the turnstiles of this branch are managed by the central ZKBio server.\n'
             'Dedicated Branch ZKBio Server: this branch has its own ZKBio PC (own Static IP / DDNS).\n'
             'Direct Terminals: the ProFace X [P] terminals of this branch push straight to Odoo (no PC).')
    zkbio_effective_mode = fields.Selection(
        EFFECTIVE_MODES, string='Effective Connection', compute='_compute_zkbio_effective_mode')
    zkbio_catalog_branch_id = fields.Many2one(
        'res.branch', compute='_compute_zkbio_effective_mode',
        help='Technical: server whose access groups / devices can be picked for this branch.')
    zkbio_server_url = fields.Char(
        string='Branch Server URL',
        help='Address of the ZKBio server of this branch: https://branch.ddns.net or 203.0.113.10:8098.')
    zkbio_api_token = fields.Char(
        string='Branch API Client Secret', groups='base.group_system',
        help='Client Secret of the API client of the branch ZKBio server (System > Authority Management > '
             'API Authorization), sent as ?access_token= on every call.')
    zkbio_skip_ssl_verify = fields.Boolean(
        string='Allow Self-Signed Certificate',
        help='Do not check the HTTPS certificate of the branch server (self-signed certificates).')
    zkbio_webhook_secret = fields.Char(
        string='Branch Webhook Secret', groups='base.group_system',
        help='X-ZKBio-Token sent by this branch server on /zkbio/webhook/event. Scans received with it '
             'default to this branch.')
    zkbio_last_ping = fields.Datetime(string='Last Connection Test', readonly=True, copy=False)
    zkbio_last_ping_ok = fields.Boolean(string='Last Test OK', readonly=True, copy=False)
    zkbio_connection_status = fields.Char(string='Branch Server Status', compute='_compute_zkbio_connection_status')
    zkbio_adms_device_ids = fields.One2many(
        'zkbio.device', 'adms_branch_id', string='Direct Terminals', domain=[('source', '=', 'adms')])

    zkbio_group_id = fields.Many2one(
        'zkbio.access.group', string='ZKBio Access Group',
        domain="[('missing_in_zkbio', '=', False), ('server_branch_id', '=', zkbio_catalog_branch_id)]",
        help='Door access group of this branch, fetched from ZKBio (Settings > Fetch Access Groups & Devices).')
    zkbio_gate_device_ids = fields.Many2many(
        'zkbio.device', 'res_branch_zkbio_device_rel', 'branch_id', 'device_id',
        string='Turnstile Devices',
        domain="[('missing_in_zkbio', '=', False), ('source', '=', 'zkbio'), "
               "('server_branch_id', '=', zkbio_catalog_branch_id)]",
        help='Turnstile devices of this branch, fetched from ZKBio. A branch can have several '
             '(for example an entry and an exit turnstile). Used to map imported gate scans to the branch.')
    zkbio_mapping_warning = fields.Char(string='Gate Mapping Check', compute='_compute_zkbio_mapping_warning')
    zkbio_access_group_id = fields.Char(
        string='ZKBio Access Group ID (manual)',
        help='Manual fallback, used only when no access group is picked above (e.g. GRP_IZGHAWA_MEN).')
    zkbio_dept_code = fields.Char(
        string='ZKBio Department Code',
        help='ZKBio department code (deptCode) for members and staff of this branch '
             '(e.g. 1 for BBU, 3 for BBM, 4 for UHD, 5 for LP). Leave blank to use the global default in Settings.')
    zkbio_device_ids = fields.Char(
        string='Turnstile Devices (manual)',
        help='Manual fallback: comma-separated ZKBio device names / serials (e.g. ProFace-BBM-01, ProFace-BBM-02). '
             'Used together with the devices picked above to map imported gate scans to the branch.')

    @api.model
    def _zkbio_global_mode(self):
        return self.env['ir.config_parameter'].sudo().get_str('dallah_gym_zkbio.connection_mode') or 'zkbio_central'

    @api.depends('zkbio_branch_mode')
    def _compute_zkbio_effective_mode(self):
        global_mode = self._zkbio_global_mode()
        for branch in self:
            mode = branch.zkbio_branch_mode if branch.zkbio_branch_mode not in (False, 'inherit') else global_mode
            branch.zkbio_effective_mode = mode
            branch.zkbio_catalog_branch_id = branch._origin if mode == 'zkbio_branch_api' else False

    def _zkbio_effective(self):
        """Effective connection mode of one branch (not cached, follows the current global setting)."""
        self.ensure_one()
        if self.zkbio_branch_mode and self.zkbio_branch_mode != 'inherit':
            return self.zkbio_branch_mode
        return self._zkbio_global_mode()

    @api.depends('zkbio_last_ping', 'zkbio_last_ping_ok')
    def _compute_zkbio_connection_status(self):
        for branch in self:
            if not branch.zkbio_last_ping:
                branch.zkbio_connection_status = self.env._("⚪ Never tested")
                continue
            when = fields.Datetime.context_timestamp(branch, branch.zkbio_last_ping).strftime('%d-%b-%Y %H:%M')
            branch.zkbio_connection_status = (
                self.env._("🟢 Connected (Last Ping: %s)", when) if branch.zkbio_last_ping_ok
                else self.env._("🔴 Not reachable (Last Ping: %s)", when))

    @api.depends('zkbio_branch_mode', 'zkbio_server_url', 'zkbio_adms_device_ids', 'zkbio_adms_device_ids.state',
                 'zkbio_group_id', 'zkbio_group_id.missing_in_zkbio', 'zkbio_access_group_id',
                 'zkbio_gate_device_ids', 'zkbio_gate_device_ids.missing_in_zkbio', 'zkbio_device_ids')
    def _compute_zkbio_mapping_warning(self):
        for branch in self:
            issues = []
            mode = branch._zkbio_effective()
            if mode == 'adms_direct':
                devices = branch.zkbio_adms_device_ids.filtered('active')
                if not devices:
                    issues.append(self.env._("no direct terminal registered for this branch"))
                elif not devices.filtered(lambda d: d.state != 'draft'):
                    issues.append(self.env._("the direct terminal(s) of this branch are not confirmed yet"))
                branch.zkbio_mapping_warning = "; ".join(issues) if issues else False
                continue
            if mode == 'zkbio_branch_api' and not (branch.zkbio_server_url or '').strip():
                issues.append(self.env._("no branch server URL"))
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

    # ------------------------------------------------------------------
    # Branch server buttons
    # ------------------------------------------------------------------
    def _check_branch_api(self):
        self.ensure_one()
        if self._zkbio_effective() != 'zkbio_branch_api':
            raise UserError(self.env._("%s does not use a dedicated branch ZKBio server.", self.name))
        if not (self.zkbio_server_url or '').strip():
            raise UserError(self.env._("Enter the branch server URL first."))

    def action_test_zkbio_branch_connection(self):
        self._check_branch_api()
        ok, message = self.env['zkbio.api.service'].ping(branch=self)
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {
                'type': 'success' if ok else 'danger', 'sticky': not ok,
                'title': self.env._("ZKBio server of %s", self.name), 'message': message,
                'next': {'type': 'ir.actions.client', 'tag': 'reload'},
            },
        }

    def action_fetch_zkbio_branch_catalog(self):
        self._check_branch_api()
        ok, message = self.env['zkbio.api.service'].sync_access_groups_and_devices(branch=self)
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {
                'type': 'success' if ok else 'danger', 'sticky': not ok,
                'title': self.env._("ZKBio server of %s", self.name), 'message': message,
                'next': {'type': 'ir.actions.client', 'tag': 'reload'},
            },
        }

    def action_zkbio_resync_branch(self):
        """Re-send every member / staff of the branch (after changing its connection)."""
        self.ensure_one()
        count = self.env['zkbio.api.service'].resync_people(branches=self)
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {
                'type': 'success', 'title': self.name,
                'message': self.env._("%s member / staff record(s) re-sent to their turnstiles.", count),
                'next': {'type': 'ir.actions.client', 'tag': 'reload'},
            },
        }

    def action_register_adms_device(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window', 'res_model': 'zkbio.device', 'view_mode': 'form',
            'views': [(self.env.ref('dallah_gym_zkbio.view_zkbio_adms_device_form').id, 'form')],
            'target': 'current', 'name': self.env._("Register Direct Terminal"),
            'context': {'default_source': 'adms', 'default_adms_branch_id': self.id,
                        'default_name': f"ProFace {self.code or self.name}"},
        }
