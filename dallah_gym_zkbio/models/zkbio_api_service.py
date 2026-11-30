import json
import logging
import re
import warnings
from datetime import datetime, time

import pytz
import requests
import urllib3

from odoo import api, fields, models

from .zkbio_sync_queue import MAX_RETRIES

_logger = logging.getLogger(__name__)

ENDPOINTS = {
    'ping': ('GET', '/api/v1/system/ping'),
    'sync': ('POST', '/api/v1/person/sync'),
    'suspend': ('POST', '/api/v1/person/disable'),
    'revoke': ('POST', '/api/v1/person/delete_access'),
    'transactions': ('GET', '/api/v1/acc/transactions/recent'),
    'access_levels': ('GET', '/api/v1/acc/levels'),
    'devices': ('GET', '/api/v1/acc/devices'),
}

# Field names of the ZKBio list responses, tried in order. If the real server names them differently,
# only these tuples need to change.
LEVEL_KEYS = {'id': ('id', 'level_id', 'levelId', 'code'), 'name': ('name', 'level_name', 'levelName')}
DEVICE_KEYS = {'id': ('id', 'device_id', 'deviceId', 'sn', 'device_sn'),
               'name': ('alias', 'dev_alias', 'device_name', 'name'),
               'sn': ('sn', 'device_sn', 'serial_number', 'serialNumber')}

# Target keys: where a person (member or staff) is pushed.
CENTRAL = 'central'           # the central ZKBio CVSecurity server
BRANCH_PREFIX = 'branch:'     # branch:<res.branch id>  -> that branch's own ZKBio server
DEVICE_PREFIX = 'device:'     # device:<zkbio.device id> -> a direct (ADMS) terminal


def _key_id(key):
    return int(key.split(':', 1)[1])


class ZkbioApiService(models.AbstractModel):
    """Turnstile connector for ZKBio CVSecurity 6.0.0_R (Allied API) and direct ADMS terminals.

    Each branch's turnstiles are reached one of three ways (res.branch.zkbio_branch_mode, else the
    global Settings mode): the central ZKBio server, the branch's own ZKBio server, or direct
    ProFace X [P] terminals pushing to Odoo (ADMS). A member / staff is sent only to the targets of
    the branches they may enter (Ladies: their single enrolled branch).

    Every server call is wrapped in try/except with a short timeout: a slow or offline turnstile
    server must never delay or crash POS payment / receipt printing. Failed calls go to
    zkbio.sync.queue and are retried by cron. Direct terminals never fail at sale time: their
    commands wait in zkbio.device.command until the terminal polls Odoo.
    """
    _name = 'zkbio.api.service'
    _description = 'ZKBio CVSecurity API Service'

    # ------------------------------------------------------------------
    # Connection settings
    # ------------------------------------------------------------------
    @api.model
    def _normalize_base_url(self, host, port=''):
        """Base URL of a ZKBio server.

        A full URL (https://zk.example.com, http://10.0.0.5:8098) is used exactly as typed: no default
        port is appended to it. A bare host / IP gets http:// and the port field (when it has none).
        """
        host = (host or '').strip().rstrip('/')
        if not host:
            return False
        if '://' in host:
            return host
        authority, _sep, path = host.partition('/')
        port = (port or '').strip()
        if port and ':' not in authority:
            authority = f"{authority}:{port}"
        return f"http://{authority}" + (f"/{path}" if path else '')

    @api.model
    def _server_config(self, branch=None):
        """Connection settings of the central server, or of `branch`'s own server."""
        icp = self.env['ir.config_parameter'].sudo()
        timeout = icp.get_int('dallah_gym_zkbio.timeout') or 5
        if branch:
            branch = branch.sudo()
            return {
                'base_url': self._normalize_base_url(branch.zkbio_server_url),
                'token': branch.zkbio_api_token or '',
                'timeout': timeout,
                'verify': not branch.zkbio_skip_ssl_verify,
            }
        return {
            'base_url': self._normalize_base_url(
                icp.get_str('dallah_gym_zkbio.server_ip'), icp.get_str('dallah_gym_zkbio.server_port')),
            'token': icp.get_str('dallah_gym_zkbio.api_token'),
            'timeout': timeout,
            'verify': not icp.get_bool('dallah_gym_zkbio.skip_ssl_verify'),
        }

    @api.model
    def _get_config(self):
        return self._server_config()

    # ------------------------------------------------------------------
    # Low-level HTTP
    # ------------------------------------------------------------------
    @api.model
    def _request(self, endpoint_key, payload=None, params=None, branch=None):
        """Return (ok, json_or_error_message). Never raises."""
        cfg = self._server_config(branch)
        if not cfg['base_url']:
            if branch:
                return False, self.env._("The ZKBio server of %s is not configured.", branch.name)
            return False, self.env._("ZKBio server is not configured.")
        method, path = ENDPOINTS[endpoint_key]
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
        if cfg['token']:
            headers['Authorization'] = f"Bearer {cfg['token']}"
        try:
            with warnings.catch_warnings():
                if not cfg['verify']:
                    warnings.simplefilter('ignore', urllib3.exceptions.InsecureRequestWarning)
                response = requests.request(
                    method, cfg['base_url'] + path, json=payload, params=params,
                    headers=headers, timeout=cfg['timeout'], verify=cfg['verify'])
        except requests.exceptions.RequestException as err:
            _logger.warning("ZKBio %s call failed (%s): %s", endpoint_key, branch.name if branch else 'central', err)
            return False, str(err)
        if response.status_code != 200:
            return False, f"HTTP {response.status_code}: {response.text[:500]}"
        try:
            body = response.json()
        except ValueError:
            body = {}
        if isinstance(body, dict) and body.get('code') not in (None, 0, '0', 200, '200'):
            return False, body.get('message') or json.dumps(body)[:500]
        return True, body

    @api.model
    def ping(self, branch=None):
        ok, result = self._request('ping', branch=branch)
        if branch:
            branch.sudo().write({'zkbio_last_ping': fields.Datetime.now(), 'zkbio_last_ping_ok': ok})
        else:
            icp = self.env['ir.config_parameter'].sudo()
            now_local = fields.Datetime.context_timestamp(self, fields.Datetime.now())
            icp.set_str('dallah_gym_zkbio.last_ping', now_local.strftime('%d-%b-%Y %H:%M'))
            icp.set_bool('dallah_gym_zkbio.last_ping_ok', ok)
        if ok:
            return True, self.env._("🟢 Connected to ZKBio CVSecurity.")
        return False, self.env._("🔴 Connection failed: %s", result)

    # ------------------------------------------------------------------
    # Connection modes
    # ------------------------------------------------------------------
    @api.model
    def _global_mode(self):
        return self.env['res.branch']._zkbio_global_mode()

    @api.model
    def _branches_by_mode(self, mode):
        return self.env['res.branch'].sudo().search([]).filtered(lambda b: b._zkbio_effective() == mode)

    @api.model
    def _central_in_use(self):
        return bool(self._branches_by_mode('zkbio_central'))

    @api.model
    def _push_mode(self):
        return self.env['ir.config_parameter'].sudo().get_str('dallah_gym_zkbio.push_mode') or 'queue'

    # ------------------------------------------------------------------
    # Persons (gym members = res.partner, staff = hr.employee)
    # ------------------------------------------------------------------
    @api.model
    def _is_staff(self, person):
        return person._name == 'hr.employee'

    @api.model
    def _api_pin(self, person):
        """Person ID on a ZKBio server."""
        if self._is_staff(person):
            return person._zkbio_device_pin()
        return person.member_id_code or str(person.id)

    @api.model
    def _device_pin(self, person):
        """Numeric user ID on a direct terminal."""
        return person._zkbio_device_pin()

    @api.model
    def _person_branches(self, person):
        person = person.sudo()
        if self._is_staff(person):
            return person.allowed_branch_ids if (person.zkbio_gate_access and person.active) \
                else self.env['res.branch']
        return person.allowed_branch_ids or person.current_membership_id.allowed_branch_ids

    @api.model
    def _person_enabled(self, person):
        if self._is_staff(person):
            person = person.sudo()  # staff turnstile fields are HR-only
            return bool(person.zkbio_gate_access and person.active)
        return person.membership_state == 'active'

    @api.model
    def _adms_enabled(self, person):
        """Direct terminals have no validity dates: only members inside their plan dates are loaded."""
        if not self._person_enabled(person):
            return False
        if self._is_staff(person):
            return True
        membership = person.sudo().current_membership_id
        today = fields.Date.context_today(self)
        if membership.start_date and membership.start_date > today:
            return False
        if membership.end_date and membership.end_date < today:
            return False
        return True

    @api.model
    def _desired_targets(self, person):
        """{target key: branches} of the servers / terminals that should hold the person."""
        Branch = self.env['res.branch']
        targets = {}
        branches = self._person_branches(person)
        for branch in branches:
            mode = branch._zkbio_effective()
            if mode == 'zkbio_central':
                targets[CENTRAL] = targets.get(CENTRAL, Branch) | branch
            elif mode == 'zkbio_branch_api':
                targets[f"{BRANCH_PREFIX}{branch.id}"] = branch
            elif mode == 'adms_direct':
                for device in branch.sudo().zkbio_adms_device_ids.filtered(lambda d: d.state != 'draft'):
                    targets[f"{DEVICE_PREFIX}{device.id}"] = branch
        if not branches and not self._is_staff(person) and self._global_mode() == 'zkbio_central':
            targets[CENTRAL] = Branch  # legacy behaviour: the member exists centrally, without any door
        return targets

    @api.model
    def _current_targets(self, person):
        raw = person.sudo().zkbio_targets
        if not raw:
            # Members synchronised before target tracking existed live on the central server
            if not self._is_staff(person) and (person.zkbio_last_sync or person.zkbio_person_id):
                return {CENTRAL}
            return set()
        return {key for key in raw.split(',') if key and key != 'none'}

    @api.model
    def _set_targets(self, person, keys):
        value = ','.join(sorted(keys)) or 'none'
        if person.sudo().zkbio_targets != value:
            person.sudo().with_context(zkbio_skip_sync=True).write({'zkbio_targets': value})

    @api.model
    def _mark_unsynced(self, person):
        if not self._is_staff(person) and person.zkbio_synced:
            person.sudo().write({'zkbio_synced': False})

    # ------------------------------------------------------------------
    # Payloads (ZKBio servers)
    # ------------------------------------------------------------------
    @api.model
    def _tz(self):
        return pytz.timezone(self.env.user.tz or 'Asia/Qatar')

    @api.model
    def _person_payload(self, person, enabled=True, branches=None):
        if branches is None:
            branches = self._person_branches(person)
        groups = [c for c in (b._zkbio_group_code() for b in branches) if c]
        if self._is_staff(person):
            return {
                'pin': self._api_pin(person),
                'name': person.name,
                'national_id': '',
                'card_number': '',
                'start_time': False,  # staff: no expiry
                'end_time': False,
                'access_groups': groups,
                'enabled': bool(enabled),
            }
        membership = person.current_membership_id
        tz = self._tz()

        def fmt(day, t):
            return tz.localize(datetime.combine(day, t)).strftime('%Y-%m-%d %H:%M:%S') if day else False

        return {
            'pin': self._api_pin(person),
            'name': person.name,
            'national_id': person.qid_number or '',
            'card_number': person.zkbio_card_number or person.qid_number or '',
            'start_time': fmt(membership.start_date, time.min),
            'end_time': fmt(membership.end_date, time(23, 59, 59)),
            'access_groups': groups,
            'enabled': bool(enabled),
        }

    @api.model
    def _build_payload(self, action_type, person, target_key=CENTRAL):
        if action_type != 'sync':
            return {'pin': self._api_pin(person)}
        branches = self._desired_targets(person).get(target_key, self.env['res.branch'])
        return self._person_payload(person, enabled=self._person_enabled(person), branches=branches)

    # ------------------------------------------------------------------
    # Business calls
    # ------------------------------------------------------------------
    @api.model
    def _execute(self, action_type, person, enqueue=True, queue_item=None, only_adms=False):
        """Send a sync / suspend / revoke of a person to every target of their branches.

        sync: push to the targets of the permitted branches, remove from the targets not permitted
        any more. suspend / revoke: act on every target that holds the person.
        Returns (ok, error); (False, False) when the server calls were queued.
        """
        person = person.sudo()
        if queue_item:  # retry of one queued server call
            return self._call_target(action_type, person, queue_item.target_key or CENTRAL, queue_item=queue_item)
        desired = self._desired_targets(person)
        current = self._current_targets(person)
        if action_type == 'sync':
            plan = [(key, 'sync') for key in sorted(desired)]
            plan += [(key, 'revoke') for key in sorted(current - set(desired))]
        else:
            plan = [(key, action_type) for key in sorted(set(desired) | current)]
        if only_adms:
            plan = [(key, act) for key, act in plan if key.startswith(DEVICE_PREFIX)]

        Device = self.env['zkbio.device'].sudo()
        adms_enabled = self._adms_enabled(person)
        new_targets = set(current)
        ok_all, error, queued, api_calls = True, False, False, 0
        for key, act in plan:
            if key.startswith(DEVICE_PREFIX):
                device = Device.browse(_key_id(key)).exists()
                keep = act == 'sync' and adms_enabled
                if not device or device.source != 'adms' or not device.active or device.state == 'draft':
                    new_targets.discard(key)
                elif keep:
                    self._adms_push(device, person, upsert=True, with_templates=key not in current)
                    new_targets.add(key)
                else:
                    if key in current:  # nothing to delete on a terminal that never got the person
                        self._adms_push(device, person, upsert=False)
                    new_targets.discard(key)
                continue
            api_calls += 1
            if enqueue and self._push_mode() == 'queue':
                # Never make the cashier wait for the turnstile server: write the queue item now and let a
                # background job send it right after this transaction commits.
                self._queue_call(act, person, key, self.env._("Queued, sending in the background."))
                queued = True
            else:
                ok, result = self._call_target(act, person, key)
                if not ok:
                    ok_all, error = False, result
                    if enqueue:
                        self._queue_call(act, person, key, result)
            if act == 'revoke':
                new_targets.discard(key)
            else:
                new_targets.add(key)
        self._set_targets(person, new_targets)

        if queued:
            self._mark_unsynced(person)
            cron = self.env.ref('dallah_gym_zkbio.ir_cron_zkbio_sync', raise_if_not_found=False)
            if cron:
                cron.sudo()._trigger()
            return False, False
        if not api_calls and plan:
            vals = {'zkbio_last_sync': fields.Datetime.now()}
            if not self._is_staff(person):
                vals['zkbio_synced'] = action_type == 'sync'
            person.sudo().with_context(zkbio_skip_sync=True).write(vals)
        return ok_all, error

    @api.model
    def _call_target(self, action_type, person, target_key, queue_item=None):
        """Call one ZKBio server (central or a branch server) for one person. Returns (ok, error)."""
        person = person.sudo()
        target_key = target_key or CENTRAL
        branch = None
        if target_key.startswith(BRANCH_PREFIX):
            branch = self.env['res.branch'].sudo().browse(_key_id(target_key)).exists()
            if not branch:
                return True, False  # the branch was deleted: nothing left to update
        payload = self._build_payload(action_type, person, target_key)
        ok, result = self._request(action_type, payload=payload, branch=branch)
        if not ok:
            self._mark_unsynced(person)
            return False, result
        vals = {'zkbio_last_sync': fields.Datetime.now()}
        if not self._is_staff(person):
            vals['zkbio_synced'] = action_type == 'sync'
            if target_key == CENTRAL and action_type == 'sync' and isinstance(result, dict):
                data = result.get('data')
                person_id = data.get('id') if isinstance(data, dict) else None
                if person_id:
                    vals['zkbio_person_id'] = str(person_id)
        person.with_context(zkbio_skip_sync=True).write(vals)
        # A successful call supersedes the older queued items of the person on the same server
        person_field = 'employee_id' if self._is_staff(person) else 'partner_id'
        keys = [target_key, False] if target_key == CENTRAL else [target_key]
        older = [(person_field, '=', person.id), ('state', '!=', 'done'), ('target_key', 'in', keys)]
        if queue_item:
            older.append(('id', '<', queue_item.id))
        self.env['zkbio.sync.queue'].sudo().search(older).write(
            {'state': 'done', 'error_message': self.env._("Superseded by a later successful call.")})
        return True, False

    @api.model
    def _queue_call(self, action_type, person, target_key=CENTRAL, message=False, payload=None):
        if payload is None:
            payload = self._build_payload(action_type, person, target_key)
        return self.env['zkbio.sync.queue'].sudo().create({
            'partner_id': person.id if not self._is_staff(person) else False,
            'employee_id': person.id if self._is_staff(person) else False,
            'target_key': target_key,
            'action_type': action_type,
            'payload_json': json.dumps(payload, default=str),
            'state': 'pending',
            'error_message': message,
            'last_attempt': fields.Datetime.now(),
        })

    @api.model
    def push_member_access(self, partner):
        """Register the member, bind badge/QID and grant the doors of their permitted branches."""
        return self._execute('sync', partner)[0]

    @api.model
    def suspend_member_gates(self, partner):
        """Vacation freeze: disable on ZKBio servers, remove from direct terminals."""
        return self._execute('suspend', partner)[0]

    @api.model
    def revoke_member_gates(self, partner):
        """Refund / cancellation: remove every door access."""
        return self._execute('revoke', partner)[0]

    @api.model
    def push_person_access(self, person):
        return self._execute('sync', person)[0]

    @api.model
    def revoke_person_access(self, person):
        return self._execute('revoke', person)[0]

    @api.model
    def resync_people(self, branches=None):
        """Re-push every active member and gate staff (e.g. after changing a connection mode).

        Returns the number of persons processed.
        """
        Partner = self.env['res.partner'].sudo()
        Employee = self.env['hr.employee'].sudo()
        partner_domain = ['|', ('membership_state', '=', 'active'), ('zkbio_targets', 'not in', (False, 'none'))]
        employee_domain = ['|', ('zkbio_gate_access', '=', True), ('zkbio_targets', 'not in', (False, 'none'))]
        if branches:
            partner_domain = ['&', ('allowed_branch_ids', 'in', branches.ids)] + partner_domain
            employee_domain = ['&', ('allowed_branch_ids', 'in', branches.ids)] + employee_domain
        people = list(Partner.search(partner_domain)) + list(Employee.search(employee_domain))
        for person in people:
            self._execute('sync', person)
        return len(people)

    # ------------------------------------------------------------------
    # Direct (ADMS) terminals
    # ------------------------------------------------------------------
    @api.model
    def _adms_clean(self, value, limit=None):
        value = re.sub(r'[\t\r\n=]', ' ', value or '').strip()
        return value[:limit] if limit else value

    @api.model
    def _adms_user_command(self, person):
        card = '' if self._is_staff(person) else re.sub(r'\D', '', person.zkbio_card_number or '')
        return (f"DATA UPDATE USERINFO PIN={self._device_pin(person)}\tName={self._adms_clean(person.name, 24)}"
                f"\tPri=0\tPasswd=\tCard={card}\tGrp=1\tTZ=0000000000000000\tVerify=0")

    @api.model
    def _person_templates(self, person):
        return self.env['zkbio.biometric.template'].sudo().search([('pin', '=', self._device_pin(person))])

    @api.model
    def _adms_push(self, device, person, upsert=True, with_templates=True, templates=None):
        """Queue the commands that add / update (or delete) the person on one direct terminal."""
        Command = self.env['zkbio.device.command'].sudo()
        pin = self._device_pin(person)
        base = {
            'device_id': device.id,
            'pin': pin,
            'partner_id': person.id if not self._is_staff(person) else False,
            'employee_id': person.id if self._is_staff(person) else False,
        }
        pending = Command.search([('device_id', '=', device.id), ('pin', '=', pin), ('state', '=', 'pending')])
        if not upsert:
            pending.write({'state': 'cancelled'})  # a delete makes every waiting command pointless
            return Command.create(dict(base, command_type='user_delete',
                                       command_text=f"DATA DELETE USERINFO PIN={pin}"))
        pending.filtered(lambda c: c.command_type in ('user_upsert', 'user_delete')).write({'state': 'cancelled'})
        vals_list = [dict(base, command_type='user_upsert', command_text=self._adms_user_command(person))]
        if with_templates:
            for template in templates if templates is not None else self._person_templates(person):
                vals_list.append(dict(base, command_type='template', command_text=template._command_text()))
        return Command.create(vals_list)

    @api.model
    def _adms_sync_branch_people(self, device, force=False):
        """Load every member / staff allowed at the terminal's branch onto it. Returns the count."""
        branch = device.adms_branch_id
        if not branch or device.source != 'adms' or device.state == 'draft':
            return 0
        key = f"{DEVICE_PREFIX}{device.id}"
        people = list(self.env['res.partner'].sudo().search([
            ('allowed_branch_ids', 'in', branch.ids), ('membership_state', '=', 'active')]))
        people += list(self.env['hr.employee'].sudo().search([
            ('zkbio_gate_access', '=', True), ('allowed_branch_ids', 'in', branch.ids)]))
        count = 0
        for person in people:
            if not self._adms_enabled(person) or key not in self._desired_targets(person):
                continue
            current = self._current_targets(person)
            if key in current and not force:
                continue
            self._adms_push(device, person, upsert=True, with_templates=force or key not in current)
            self._set_targets(person, current | {key})
            count += 1
        return count

    @api.model
    def _adms_propagate_templates(self, person, templates, source_device):
        """A template enrolled on one terminal is copied to the person's other terminals."""
        Device = self.env['zkbio.device'].sudo()
        source_key = f"{DEVICE_PREFIX}{source_device.id}"
        current = self._current_targets(person)
        if self._adms_enabled(person) and source_key in self._desired_targets(person):
            self._set_targets(person, current | {source_key})
        for key in current:
            if not key.startswith(DEVICE_PREFIX) or key == source_key:
                continue
            device = Device.browse(_key_id(key)).exists()
            if device and device.active and device.state != 'draft':
                pin = self._device_pin(person)
                self.env['zkbio.device.command'].sudo().create([{
                    'device_id': device.id,
                    'pin': pin,
                    'partner_id': person.id if not self._is_staff(person) else False,
                    'employee_id': person.id if self._is_staff(person) else False,
                    'command_type': 'template',
                    'command_text': template._command_text(),
                } for template in templates])

    @api.model
    def _cron_adms_reconcile(self):
        """Daily: direct terminals have no validity dates, so load members whose plan started and
        remove members whose plan ended / was frozen. Only differences are sent."""
        adms_branches = self._branches_by_mode('adms_direct')
        Partner = self.env['res.partner'].sudo()
        Employee = self.env['hr.employee'].sudo()
        partner_domain = [('zkbio_targets', 'like', DEVICE_PREFIX)]
        employee_domain = [('zkbio_targets', 'like', DEVICE_PREFIX)]
        if adms_branches:
            partner_domain = ['|', '&', ('membership_state', '=', 'active'),
                              ('allowed_branch_ids', 'in', adms_branches.ids)] + partner_domain
            employee_domain = ['|', '&', ('zkbio_gate_access', '=', True),
                               ('allowed_branch_ids', 'in', adms_branches.ids)] + employee_domain
        people = list(Partner.search(partner_domain)) + list(Employee.search(employee_domain))
        changed = 0
        for person in people:
            desired = set()
            if self._adms_enabled(person):
                desired = {k for k in self._desired_targets(person) if k.startswith(DEVICE_PREFIX)}
            current = {k for k in self._current_targets(person) if k.startswith(DEVICE_PREFIX)}
            if desired != current:
                self._execute('sync', person, only_adms=True)
                changed += 1
        _logger.info("ZKBio direct terminals: %s person(s) re-synchronised by the daily check.", changed)
        return changed

    # ------------------------------------------------------------------
    # Gate scans import (ZKBio servers)
    # ------------------------------------------------------------------
    @api.model
    def _parse_scan_time(self, value):
        if not value:
            return False
        if isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(value / 1000 if value > 1e11 else value, tz=pytz.utc)
            return dt.replace(tzinfo=None)
        for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%dT%H:%M:%S.%f'):
            try:
                local = self._tz().localize(datetime.strptime(str(value)[:26].replace('Z', ''), fmt))
                return local.astimezone(pytz.utc).replace(tzinfo=None)
            except ValueError:
                continue
        return False

    @api.model
    def _match_branch(self, scan, branches):
        device = str(scan.get('device_name') or scan.get('dev_alias') or scan.get('device_sn') or '').lower()
        group = scan.get('access_group') or scan.get('acc_group_id')
        for branch in branches:
            if device and device in branch._zkbio_device_list():
                return branch
            if group and branch._zkbio_group_code() == str(group):
                return branch
        return self.env['res.branch']

    @api.model
    def import_scans(self, scans, branch=None):
        """Insert scan dicts into gym.member.checkin (dedup on transaction id and pin+timestamp).

        branch: the branch whose own ZKBio server sent the scans (their transaction ids are prefixed so
        they never collide with the central server's ids, and unmatched scans default to that branch).
        """
        Checkin = self.env['gym.member.checkin'].sudo()
        Partner = self.env['res.partner'].sudo()
        Employee = self.env['hr.employee'].sudo()
        branches = branch.sudo() if branch else self.env['res.branch'].sudo().search([])
        created = Checkin.browse()
        seen = set()
        for scan in scans or []:
            if not isinstance(scan, dict):
                continue
            ext_id = str(scan.get('id') or scan.get('transaction_id') or '')
            if ext_id and branch:
                ext_id = f"B{branch.id}-{ext_id}"
            pin = scan.get('pin')
            when = self._parse_scan_time(scan.get('event_time') or scan.get('time'))
            if not pin or not when:
                continue
            pin = str(pin)
            key = ext_id or f"{pin}|{when}"
            if key in seen:
                continue
            seen.add(key)
            partner = Partner.search([('member_id_code', '=', pin)], limit=1)
            employee = Employee.browse() if partner else Employee.search([('zkbio_pin', '=', pin)], limit=1)
            if ext_id and Checkin.search_count([('external_id', '=', ext_id)], limit=1):
                continue
            if not ext_id:
                if partner:
                    who = [('partner_id', '=', partner.id)]
                elif employee:
                    who = [('employee_id', '=', employee.id)]
                else:
                    who = [('partner_id', '=', False), ('employee_id', '=', False)]
                if Checkin.search_count(who + [('checkin_time', '=', when)], limit=1):
                    continue
            result = str(scan.get('result') or scan.get('event_type') or 'granted').lower()
            granted = result in ('granted', 'success', '0', 'normal', 'true', '1', 'access granted')
            created |= Checkin.create({
                'partner_id': partner.id or False,
                'employee_id': employee.id or False,
                'device_pin': pin,
                'checkin_time': when,
                'branch_id': (self._match_branch(scan, branches) or branch or self.env['res.branch']).id or False,
                'device_identifier': scan.get('door_name') or scan.get('device_name') or scan.get('device_sn'),
                'verification_mode': scan.get('verify_mode') or scan.get('verification_mode'),
                'access_result': 'granted' if granted else 'denied',
                'external_id': ext_id or False,
            })
        return created

    @api.model
    def _scan_list(self, body):
        scans = body.get('data', body) if isinstance(body, dict) else body
        if isinstance(scans, dict):
            scans = scans.get('items') or scans.get('records') or []
        return scans if isinstance(scans, list) else []

    @api.model
    def fetch_realtime_gate_transactions(self):
        """GET /api/v1/acc/transactions/recent of the central server and of every branch server."""
        created = self.env['gym.member.checkin']
        if self._central_in_use():
            ok, body = self._request('transactions')
            if ok:
                created |= self.import_scans(self._scan_list(body))
            else:
                _logger.info("ZKBio transactions not fetched (central): %s", body)
        for branch in self._branches_by_mode('zkbio_branch_api').filtered('zkbio_server_url'):
            ok, body = self._request('transactions', branch=branch)
            if ok:
                created |= self.import_scans(self._scan_list(body), branch=branch)
            else:
                _logger.info("ZKBio transactions not fetched (%s): %s", branch.name, body)
        return created

    # ------------------------------------------------------------------
    # Access groups and devices (catalogue copied from a ZKBio server)
    # ------------------------------------------------------------------
    @api.model
    def _list_items(self, body):
        data = body.get('data', body) if isinstance(body, dict) else body
        if isinstance(data, dict):
            data = data.get('items') or data.get('records') or data.get('list') or []
        return [i for i in data if isinstance(i, dict)] if isinstance(data, list) else []

    @api.model
    def _pick(self, item, keys):
        for key in keys:
            if item.get(key) not in (None, ''):
                return str(item[key])
        return ''

    @api.model
    def _upsert_catalog(self, model, rows, branch=None):
        """rows: {zkbio_id: vals}. Creates / updates, un-archives, flags the ones no longer returned.

        Only the records of the same server (central, or `branch`'s own server) are compared.
        """
        Model = self.env[model].sudo().with_context(active_test=False)
        domain = [('server_branch_id', '=', branch.id if branch else False)]
        extra = {'server_branch_id': branch.id if branch else False}
        if model == 'zkbio.device':
            domain.append(('source', '=', 'zkbio'))
            extra['source'] = 'zkbio'
        now = fields.Datetime.now()
        existing = {r.zkbio_id: r for r in Model.search(domain)}
        for zid, vals in rows.items():
            vals = dict(vals, missing_in_zkbio=False, last_synced=now)
            if zid in existing:
                existing[zid].write(vals)
            else:
                Model.create(dict(vals, zkbio_id=zid, **extra))
        gone = Model.browse([r.id for zid, r in existing.items() if zid not in rows])
        gone.write({'missing_in_zkbio': True})
        return len(rows), len(gone)

    @api.model
    def sync_access_groups_and_devices(self, branch=None):
        """Fetch access groups and devices from ZKBio. Returns (ok, message). Never raises."""
        ok_l, body_l = self._request('access_levels', branch=branch)
        ok_d, body_d = self._request('devices', branch=branch)
        if not (ok_l and ok_d):
            return False, self.env._("Could not fetch from ZKBio: %s", body_l if not ok_l else body_d)
        groups, devices = {}, {}
        for item in self._list_items(body_l):
            zid = self._pick(item, LEVEL_KEYS['id'])
            if zid:
                groups[zid] = {'name': self._pick(item, LEVEL_KEYS['name']) or zid}
        for item in self._list_items(body_d):
            zid = self._pick(item, DEVICE_KEYS['id'])
            if zid:
                devices[zid] = {'name': self._pick(item, DEVICE_KEYS['name']) or zid,
                                'serial_number': self._pick(item, DEVICE_KEYS['sn'])}
        g_count, g_gone = self._upsert_catalog('zkbio.access.group', groups, branch)
        d_count, d_gone = self._upsert_catalog('zkbio.device', devices, branch)
        return True, self.env._(
            "%(g)s access group(s) and %(d)s device(s) fetched; %(gone)s no longer found in ZKBio.",
            g=g_count, d=d_count, gone=g_gone + d_gone)

    @api.model
    def _cron_sync_catalog(self):
        if self._central_in_use():
            ok, message = self.sync_access_groups_and_devices()
            _logger.info("ZKBio catalogue refresh (central): %s", message)
        for branch in self._branches_by_mode('zkbio_branch_api').filtered('zkbio_server_url'):
            ok, message = self.sync_access_groups_and_devices(branch=branch)
            _logger.info("ZKBio catalogue refresh (%s): %s", branch.name, message)
        return True

    # ------------------------------------------------------------------
    # Cron (every 10 minutes)
    # ------------------------------------------------------------------
    @api.model
    def _cron_process_zkbio_sync(self):
        queue = self.env['zkbio.sync.queue'].search([
            ('state', 'in', ('pending', 'failed')), ('retry_count', '<', MAX_RETRIES),
        ], order='create_date asc, id asc')
        queue._process()
        self.fetch_realtime_gate_transactions()
        return True
