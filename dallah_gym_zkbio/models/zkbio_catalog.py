import logging
import re
from datetime import datetime, timedelta

import pytz

from odoo import api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Default ADMS "TransFlag": attendance + operation logs + user / fingerprint / face / photo enrolments,
# so a face enrolled at one terminal is uploaded to Odoo and copied to the member's other terminals.
DEFAULT_TRANS_FLAG = 'TransData AttLog\tOpLog\tEnrollUser\tChgUser\tEnrollFP\tChgFP\tFACE\tUserPic\tBioPhoto'


def _tz_selection(self):
    return [(tz, tz) for tz in sorted(pytz.all_timezones, key=str.lower)]


class ZkbioAccessGroup(models.Model):
    """Door access group (ZKBio 'access level') copied from a ZKBio server."""
    _name = 'zkbio.access.group'
    _description = 'ZKBio Access Group'
    _order = 'name, id'

    name = fields.Char(string='Name', required=True)
    zkbio_id = fields.Char(string='ZKBio ID', required=True, index=True,
                           help='Identifier of the access group on the ZKBio server. This is the value sent '
                                'to the turnstile server when a member is synchronised.')
    server_branch_id = fields.Many2one(
        'res.branch', string='Branch Server', readonly=True, index=True, ondelete='cascade',
        help='Branch whose own ZKBio server returned this group. Empty: the central ZKBio server.')
    active = fields.Boolean(default=True)
    missing_in_zkbio = fields.Boolean(
        string='Not Found in ZKBio', readonly=True,
        help='Set when the last fetch from ZKBio did not return this group any more.')
    last_synced = fields.Datetime(string='Last Fetched', readonly=True)
    branch_ids = fields.One2many('res.branch', 'zkbio_group_id', string='Branches')

    _zkbio_id_uniq = models.Constraint(
        'unique nulls not distinct (zkbio_id, server_branch_id)',
        'This ZKBio access group already exists for this server.')


class ZkbioDevice(models.Model):
    """Turnstile device.

    * source 'zkbio': copied from a ZKBio CVSecurity server (central or branch server).
    * source 'adms': ProFace X [P] terminal talking directly to Odoo over the ADMS / iClock push
      protocol (/iclock/cdata, /iclock/getrequest, /iclock/devicecmd), identified by its serial number.
    """
    _name = 'zkbio.device'
    _description = 'ZKBio / ADMS Turnstile Device'
    _inherit = ['mail.thread']
    _order = 'source, name, id'

    name = fields.Char(string='Device Name', required=True, tracking=True)
    source = fields.Selection(
        [('zkbio', 'ZKBio CVSecurity'), ('adms', 'Direct (ADMS Push)')],
        string='Connection', required=True, default='zkbio', index=True, tracking=True)
    zkbio_id = fields.Char(string='ZKBio ID', index=True,
                           help='Identifier of the device on the ZKBio server.')
    server_branch_id = fields.Many2one(
        'res.branch', string='Branch Server', readonly=True, index=True, ondelete='cascade',
        help='Branch whose own ZKBio server returned this device. Empty: the central ZKBio server.')
    serial_number = fields.Char(string='Serial Number', index=True, copy=False, tracking=True)
    active = fields.Boolean(default=True)
    missing_in_zkbio = fields.Boolean(
        string='Not Found in ZKBio', readonly=True,
        help='Set when the last fetch from ZKBio did not return this device any more.')
    last_synced = fields.Datetime(string='Last Fetched', readonly=True)
    branch_ids = fields.Many2many('res.branch', 'res_branch_zkbio_device_rel', 'device_id', 'branch_id',
                                  string='Branches')

    # --- Direct ADMS terminal -------------------------------------------------------------
    adms_branch_id = fields.Many2one(
        'res.branch', string='Branch', index=True, tracking=True,
        help='Branch of this terminal: it receives only the members and staff allowed at this branch, '
             'and its gate scans are recorded on this branch.')
    state = fields.Selection(
        [('draft', 'Pending Registration'), ('confirmed', 'Confirmed'),
         ('online', 'Online'), ('offline', 'Offline')],
        string='Status', default='draft', required=True, copy=False, tracking=True,
        help='A terminal that contacts Odoo for the first time is created as Pending Registration and '
             'rejected until an administrator confirms it.')
    last_seen = fields.Datetime(string='Last Contact', readonly=True, copy=False)
    ip_address = fields.Char(string='Last IP Address', readonly=True, copy=False)
    firmware_version = fields.Char(string='Firmware', readonly=True, copy=False)
    tz = fields.Selection(_tz_selection, string='Device Timezone',
                          default=lambda self: self.env.user.tz or 'Asia/Qatar',
                          help='Timezone of the clock of the terminal (gate scan times are local).')
    auth_token = fields.Char(
        string='Proxy Auth Token', copy=False, groups='base.group_system',
        help='Leave EMPTY for a normal connection: the terminal is identified by its serial number. '
             'Only set it when a reverse proxy in front of Odoo adds this token (header Authorization / '
             'X-ZKTeco-Token) on the terminal\'s behalf; the terminal itself cannot send one.')
    heartbeat_interval = fields.Integer(string='Heartbeat (sec)', default=30)
    transaction_interval = fields.Integer(string='Upload Interval (min)', default=1)
    trans_flag = fields.Char(
        string='Upload Tables (TransFlag)', default=DEFAULT_TRANS_FLAG,
        help='Data the terminal uploads. The default includes user, fingerprint and face enrolments so that '
             'a face enrolled at one terminal is copied to the member\'s other terminals. Older firmware may '
             'need the legacy value 1111000000 (attendance only).')
    device_user_count = fields.Integer(string='Users on Device', readonly=True, copy=False)
    device_fp_count = fields.Integer(string='Fingerprints', readonly=True, copy=False)
    device_face_count = fields.Integer(string='Faces', readonly=True, copy=False)
    device_transaction_count = fields.Integer(string='Records on Device', readonly=True, copy=False)
    last_info_date = fields.Datetime(string='Info Updated', readonly=True, copy=False)
    last_info_raw = fields.Text(string='Raw Device Info', readonly=True, copy=False)
    command_ids = fields.One2many('zkbio.device.command', 'device_id', string='Commands')
    pending_command_count = fields.Integer(compute='_compute_command_counts', string='Pending Commands')
    error_command_count = fields.Integer(compute='_compute_command_counts', string='Failed Commands')

    _zkbio_source_id_uniq = models.UniqueIndex(
        "(zkbio_id, COALESCE(server_branch_id, 0)) WHERE source = 'zkbio'",
        'This ZKBio device already exists for this server.')
    _adms_serial_uniq = models.UniqueIndex(
        "(serial_number) WHERE source = 'adms'", 'A direct terminal with this serial number already exists.')

    def _compute_command_counts(self):
        pending, failed = {}, {}
        if self.ids:
            groups = self.env['zkbio.device.command'].sudo()._read_group(
                [('device_id', 'in', self.ids), ('state', 'in', ('pending', 'sent', 'error'))],
                ['device_id', 'state'], ['__count'])
            for device, state, count in groups:
                target = failed if state == 'error' else pending
                target[device.id] = target.get(device.id, 0) + count
        for device in self:
            device.pending_command_count = pending.get(device.id, 0)
            device.error_command_count = failed.get(device.id, 0)

    @api.constrains('source', 'zkbio_id', 'serial_number')
    def _check_identifiers(self):
        for device in self:
            if device.source == 'zkbio' and not device.zkbio_id:
                raise UserError(self.env._("A ZKBio device needs its ZKBio ID."))
            if device.source == 'adms' and not (device.serial_number or '').strip():
                raise UserError(self.env._("A direct terminal needs its serial number (SN)."))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('serial_number'):
                vals['serial_number'] = vals['serial_number'].strip()
        return super().create(vals_list)

    def write(self, vals):
        if vals.get('serial_number'):
            vals['serial_number'] = vals['serial_number'].strip()
        return super().write(vals)

    # ------------------------------------------------------------------
    # ADMS lookups / presence
    # ------------------------------------------------------------------
    @api.model
    def _adms_get_device(self, serial_number):
        if not serial_number:
            return self.browse()
        return self.sudo().with_context(active_test=False).search(
            [('source', '=', 'adms'), ('serial_number', '=', serial_number.strip())], limit=1)

    def _adms_mark_online(self, ip_address=None):
        now = fields.Datetime.now()
        for device in self:
            vals = {}
            # Avoid a write (and its row lock) on every heartbeat: refresh at most every 30 seconds
            if not device.last_seen or (now - device.last_seen).total_seconds() > 30:
                vals['last_seen'] = now
            if device.state in ('confirmed', 'offline'):
                vals['state'] = 'online'
            if ip_address and ip_address != device.ip_address:
                vals['ip_address'] = ip_address
            if vals:
                device.write(vals)
        return True

    def _adms_tz(self):
        self.ensure_one()
        try:
            return pytz.timezone(self.tz or 'Asia/Qatar')
        except pytz.UnknownTimeZoneError:
            return pytz.timezone('Asia/Qatar')

    def _adms_local_to_utc(self, value):
        """'YYYY-MM-DD HH:MM:SS' in the terminal timezone -> naive UTC datetime (False if unreadable)."""
        self.ensure_one()
        try:
            local = datetime.strptime((value or '').strip()[:19], '%Y-%m-%d %H:%M:%S')
        except ValueError:
            return False
        return self._adms_tz().localize(local).astimezone(pytz.utc).replace(tzinfo=None)

    def _adms_handshake_options(self):
        """Body answered to GET /iclock/cdata (ADMS option handshake)."""
        self.ensure_one()
        offset = self._adms_tz().utcoffset(datetime.now())
        offset_hours = int(offset.total_seconds() // 3600) if offset else 0
        lines = [
            'GET OPTION FROM: %s' % (self.serial_number or ''),
            'Stamp=9999',
            'OpStamp=9999',
            'ErrorDelay=30',
            'Delay=%d' % (self.heartbeat_interval or 30),
            'TransTimes=00:00;14:05',
            'TransInterval=%d' % (self.transaction_interval or 1),
            'TransFlag=%s' % (self.trans_flag or DEFAULT_TRANS_FLAG),
            'TimeZone=%d' % offset_hours,
            'Realtime=1',
            'Encrypt=0',
        ]
        return '\r\n'.join(lines)

    def _adms_apply_device_info(self, payload):
        """Store firmware / capacity reported by the terminal (answer to a Query Info command)."""
        self.ensure_one()
        if not payload:
            return False
        info = {}
        for key, value in re.findall(r'([~\w.]+)=([^\t\r\n,]*)', payload):
            info[key.lstrip('~').lower()] = value.strip()
        vals = {'last_info_raw': payload[:8000], 'last_info_date': fields.Datetime.now()}
        firmware = info.get('fwversion') or info.get('firmver') or info.get('zkfpversion')
        if firmware:
            vals['firmware_version'] = firmware
        for field_name, keys in {
            'device_user_count': ('usercount',),
            'device_fp_count': ('fpcount', 'fingercount'),
            'device_face_count': ('facecount',),
            'device_transaction_count': ('transactioncount', 'attlogcount'),
        }.items():
            value = next((info[k] for k in keys if (info.get(k) or '').isdigit()), None)
            if value is not None:
                vals[field_name] = int(value)
        self.write(vals)
        return True

    def _adms_pending_payload(self, max_commands=100, max_bytes=262144):
        """Body answered to GET /iclock/getrequest: 'C:<id>:<command>' lines, or 'OK'."""
        self.ensure_one()
        Command = self.env['zkbio.device.command'].sudo()
        commands = Command.search(
            [('device_id', '=', self.id), ('state', '=', 'pending')], order='id asc', limit=max_commands)
        lines, sent, size = [], Command.browse(), 0
        for command in commands:
            line = 'C:%d:%s' % (command.id, command.command_text or '')
            if lines and size + len(line) > max_bytes:
                break
            lines.append(line)
            sent |= command
            size += len(line) + 1
        if not sent:
            return 'OK'
        sent._mark_sent()
        return '\n'.join(lines)

    def _adms_queue(self, command_type, command_text, **extra):
        self.ensure_one()
        return self.env['zkbio.device.command'].sudo().create(dict(
            extra, device_id=self.id, command_type=command_type, command_text=command_text))

    # ------------------------------------------------------------------
    # Buttons
    # ------------------------------------------------------------------
    def _check_adms(self):
        for device in self:
            if device.source != 'adms':
                raise UserError(self.env._("%s is not a direct (ADMS) terminal.", device.name))
            if device.state == 'draft':
                raise UserError(self.env._("Confirm the terminal %s first.", device.name))

    def _notify(self, message, kind='success'):
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {'type': kind, 'message': message, 'next': {'type': 'ir.actions.client', 'tag': 'reload'}},
        }

    def action_confirm(self):
        """Accept the terminal and load the members / staff of its branch onto it."""
        for device in self.filtered(lambda d: d.source == 'adms' and d.state == 'draft'):
            if not device.adms_branch_id:
                raise UserError(self.env._("Set the branch of the terminal %s before confirming it.", device.name))
            device.state = 'confirmed'
            device._adms_queue('option', 'SET OPTION Realtime=1,TransInterval=%d,Delay=%d' % (
                device.transaction_interval or 1, device.heartbeat_interval or 30))
            device._adms_queue('info', 'INFO')
            self.env['zkbio.api.service']._adms_sync_branch_people(device)
        return True

    def action_reset_to_draft(self):
        self.filtered(lambda d: d.source == 'adms').write({'state': 'draft'})
        return True

    def action_query_info(self):
        self._check_adms()
        for device in self:
            device._adms_queue('info', 'INFO')
        return self._notify(self.env._("Query Info queued: the terminal answers on its next poll."))

    def action_unlock(self):
        self._check_adms()
        for device in self:
            device._adms_queue('unlock', 'AC_UNLOCK')
        return self._notify(self.env._("Unlock command queued."))

    def action_reboot(self):
        self._check_adms()
        for device in self:
            device._adms_queue('reboot', 'REBOOT')
        return self._notify(self.env._("Reboot command queued."))

    def action_sync_all_persons(self):
        """(Re)load every member and staff allowed at the terminal's branch."""
        self._check_adms()
        count = 0
        for device in self:
            count += self.env['zkbio.api.service']._adms_sync_branch_people(device, force=True)
        return self._notify(self.env._("%s member / staff record(s) queued to the terminal.", count))

    def action_cancel_pending_commands(self):
        self.env['zkbio.device.command'].sudo().search([
            ('device_id', 'in', self.ids), ('state', 'in', ('pending', 'sent'))]).write({'state': 'cancelled'})
        return True

    def action_view_commands(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('dallah_gym_zkbio.action_zkbio_device_command')
        action['domain'] = [('device_id', '=', self.id)]
        action['context'] = {'default_device_id': self.id, 'search_default_not_done': 1}
        return action

    # ------------------------------------------------------------------
    # Cron
    # ------------------------------------------------------------------
    @api.model
    def _cron_adms_housekeeping(self):
        """Every 5 minutes: flag silent terminals offline and re-send commands never acknowledged."""
        now = fields.Datetime.now()
        for device in self.sudo().search([('source', '=', 'adms'), ('state', '=', 'online')]):
            silence = max(300, (device.heartbeat_interval or 30) * 4)
            if not device.last_seen or (now - device.last_seen).total_seconds() > silence:
                device.state = 'offline'
        Command = self.env['zkbio.device.command'].sudo()
        stale = Command.search([('state', '=', 'sent'), ('sent_date', '<', now - timedelta(minutes=15))])
        stale.filtered(lambda c: c.attempts >= 3).write({
            'state': 'error', 'response': self.env._("No acknowledgement from the terminal after 3 attempts.")})
        stale.filtered(lambda c: c.attempts < 3).write({'state': 'pending'})
        return True
