import base64
import hashlib
import json
import logging
import re
import warnings
from datetime import datetime, time, timedelta
from urllib.parse import quote

import pytz
import requests
import urllib3

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import email_normalize
from odoo.tools.image import image_process

from .zkbio_sync_queue import MAX_RETRIES

_logger = logging.getLogger(__name__)

# ZKBio CVSecurity 6.0.0_R REST API, as published by the live server (/api/api-docs). Every call
# carries the API Client Secret as ?access_token=<secret>; {pin} is filled from path_args.
ENDPOINTS = {
    'ping': ('GET', '/api/v2/accLevel/list'),
    'access_levels': ('GET', '/api/v2/accLevel/list'),
    'devices': ('GET', '/api/v2/device/list'),
    'person_add': ('POST', '/api/person/add'),
    'person_get': ('GET', '/api/person/get/{pin}'),
    'person_photo': ('POST', '/api/person/updatePersonnelPhoto'),
    'level_sync': ('POST', '/api/accLevel/syncPerson'),
    'level_delete': ('POST', '/api/accLevel/deleteLevel'),
    'transactions': ('GET', '/api/v2/transaction/list'),
}
PAGE_SIZE = 100
PHOTO_MAX_HEIGHT = 500                      # acc.personPhotoMaxHeight of the ZKBio server
TX_WATERMARK = 'dallah_gym_zkbio.last_tx_sync_time'
TX_OVERLAP = timedelta(minutes=2)           # re-read the end of the previous window (late scans)
TX_FIRST_WINDOW = timedelta(days=1)         # first poll, when no watermark exists yet
GENDER_CODES = {'male': 'M', 'female': 'F'}

# Field names of the ZKBio list responses, tried in order. If the real server names them differently,
# only these tuples need to change.
LEVEL_KEYS = {'id': ('id', 'level_id', 'levelId', 'code'), 'name': ('name', 'level_name', 'levelName')}
DEVICE_KEYS = {'id': ('id', 'device_id', 'deviceId', 'sn', 'device_sn'),
               'name': ('devAlias', 'alias', 'dev_alias', 'deviceName', 'device_name', 'name'),
               'sn': ('sn', 'devSn', 'device_sn', 'serial_number', 'serialNumber')}
# Gate scans: native ZKBio camelCase names first, then the snake_case names of the webhook format.
SCAN_KEYS = {
    'id': ('id', 'logId', 'transaction_id'),
    'time': ('eventTime', 'event_time', 'time'),
    'device': ('devSn', 'device_sn', 'devAlias', 'device_name', 'dev_alias', 'doorName', 'door_name'),
    'label': ('doorName', 'door_name', 'devAlias', 'device_name', 'devSn', 'device_sn'),
    'verify': ('verifyModeName', 'verify_mode', 'verification_mode'),
    'group': ('access_group', 'acc_group_id'),
}
GRANTED_RESULTS = ('granted', 'success', '0', 'normal', 'true', '1', 'access granted')
DENIED_EVENT_WORDS = ('denied', 'illegal', 'unregistered', 'expired', 'invalid', 'disabled', 'fail',
                      'anti-passback', 'interval', 'not ')

# Target keys: where a person (member or staff) is pushed.
CENTRAL = 'central'           # the central ZKBio CVSecurity server
BRANCH_PREFIX = 'branch:'     # branch:<res.branch id>  -> that branch's own ZKBio server
DEVICE_PREFIX = 'device:'     # device:<zkbio.device id> -> a direct (ADMS) terminal


def _key_id(key):
    return int(key.split(':', 1)[1])


# Per-server values (synced access levels, photo hash) are kept in one comma-separated field: values of
# the central server as they are ("L1,L2"), values of a branch server prefixed ("branch:3/L5").
def _entry_target(entry):
    return entry.partition('/')[0] if entry.startswith(BRANCH_PREFIX) else CENTRAL


def _target_values(raw, target_key):
    values = set()
    for entry in (raw or '').split(','):
        entry = entry.strip()
        if entry and _entry_target(entry) == target_key:
            values.add(entry.partition('/')[2] if entry.startswith(BRANCH_PREFIX) else entry)
    return values


def _replace_target_values(raw, target_key, values):
    kept = [e.strip() for e in (raw or '').split(',') if e.strip() and _entry_target(e.strip()) != target_key]
    prefix = '' if target_key == CENTRAL else f"{target_key}/"
    return ','.join(kept + [prefix + value for value in sorted(values)]) or False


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
    def _redact(self, text, token):
        """Never store / log the API Client Secret (it travels in the URL of every call)."""
        text = str(text or '')
        if token:
            text = text.replace(quote(token, safe=''), '***').replace(token, '***')
        return text

    @api.model
    def _request(self, endpoint_key, payload=None, params=None, branch=None, path_args=None):
        """Call one ZKBio CVSecurity endpoint. Return (ok, json_body_or_error_message). Never raises.

        The API Client Secret is sent as ?access_token=. ZKBio answers a missing token with a 302 to its
        login page (an HTML 200 once followed) and a wrong one with an HTML 500 page, so redirects are never
        followed and only a JSON reply whose "code" is 0 counts as success.
        """
        cfg = self._server_config(branch)
        if not cfg['base_url']:
            if branch:
                return False, self.env._("The ZKBio server of %s is not configured.", branch.name)
            return False, self.env._("ZKBio server is not configured.")
        if not cfg['token']:
            return False, self.env._("The ZKBio API Client Secret (access token) is not configured.")
        method, path = ENDPOINTS[endpoint_key]
        if path_args:
            path = path.format(**{key: quote(str(value), safe='') for key, value in path_args.items()})
        params = dict(params or {}, access_token=cfg['token'])
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
        try:
            with warnings.catch_warnings():
                if not cfg['verify']:
                    warnings.simplefilter('ignore', urllib3.exceptions.InsecureRequestWarning)
                response = requests.request(
                    method, cfg['base_url'] + path, json=payload, params=params, headers=headers,
                    timeout=cfg['timeout'], verify=cfg['verify'], allow_redirects=False)
        except requests.exceptions.RequestException as err:
            error = self._redact(err, cfg['token'])
            _logger.warning("ZKBio %s call failed (%s): %s", endpoint_key, branch.name if branch else 'central', error)
            return False, error
        if 300 <= response.status_code < 400:
            return False, self.env._(
                "HTTP %s: redirected to the ZKBio login page - the API Client Secret (access token) is "
                "missing or not valid.", response.status_code)
        body = None
        if 'json' in (response.headers.get('Content-Type') or '').lower():
            try:
                body = response.json()
            except ValueError:
                body = None
        if response.status_code != 200:
            detail = body.get('message') if isinstance(body, dict) and body.get('message') else self.env._(
                "non-JSON reply - check the API Client Secret (access token)")
            return False, f"HTTP {response.status_code}: {self._redact(detail, cfg['token'])[:500]}"
        if not isinstance(body, dict):
            return False, self.env._(
                "ZKBio did not answer with JSON (login page?): check the server URL and the API Client Secret.")
        if body.get('code') != 0:
            return False, self._redact(body.get('message') or json.dumps(body, default=str), cfg['token'])[:500]
        return True, body

    @api.model
    def _request_all_pages(self, endpoint_key, params=None, branch=None, page_size=PAGE_SIZE, max_pages=1000):
        """GET every page (pageNo / pageSize) of a ZKBio list endpoint. Return (ok, items or error)."""
        items = []
        for page in range(1, max_pages + 1):
            ok, body = self._request(endpoint_key, params=dict(params or {}, pageNo=page, pageSize=page_size),
                                     branch=branch)
            if not ok:
                return False, body
            batch = self._list_items(body)
            items += batch
            if len(batch) < page_size:
                break
        return True, items

    @api.model
    def ping(self, branch=None):
        ok, result = self._request('ping', params={'pageNo': 1, 'pageSize': 1}, branch=branch)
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
    def _icp(self):
        return self.env['ir.config_parameter'].sudo()

    @api.model
    def _api_pin(self, person):
        """Person PIN on a ZKBio server (Settings > ZKBio PIN Format; staff: their turnstile user ID).

        numeric (default): GYM-2026-0001 -> 20260001, the same ID as on direct terminals.
        alphanumeric: GYM20260001. member_code: GYM-2026-0001 as is.
        """
        if self._is_staff(person):
            return person._zkbio_device_pin()
        code = person.member_id_code or ''
        pin_format = self._icp().get_str('dallah_gym_zkbio.pin_format') or 'numeric'
        if code and pin_format == 'member_code':
            return code
        if code and pin_format == 'alphanumeric':
            return re.sub(r'[^0-9A-Za-z]', '', code)
        return person._zkbio_device_pin()

    @api.model
    def _device_pin(self, person):
        """Numeric user ID on a direct terminal."""
        return person._zkbio_device_pin()

    @api.model
    def _dept_code(self, person, branch=None):
        """ZKBio department code for `person`: home/permitted branch's code, else the global default."""
        person = person.sudo()
        if branch and (branch.sudo().zkbio_dept_code or '').strip():
            return branch.sudo().zkbio_dept_code.strip()
        if self._is_staff(person):
            candidates = person.allowed_branch_ids
        else:
            candidates = (
                person.current_membership_id.branch_id
                | person.allowed_branch_ids
                | person.current_membership_id.allowed_branch_ids
            )
        for cand in candidates:
            code = (cand.sudo().zkbio_dept_code or '').strip()
            if code:
                return code
        key = 'staff_dept_code' if self._is_staff(person) else 'member_dept_code'
        return (self._icp().get_str(f'dallah_gym_zkbio.{key}') or '1').strip() or '1'

    @api.model
    def _gate_memberships(self, person):
        """Active plans of a member: each of them opens the gate."""
        return person.sudo().gym_membership_ids.filtered(lambda m: m.state == 'active')

    @api.model
    def _person_branches(self, person):
        person = person.sudo()
        if self._is_staff(person):
            return person.allowed_branch_ids if (person.zkbio_gate_access and person.active) \
                else self.env['res.branch']
        branches = person.allowed_branch_ids or person.current_membership_id.allowed_branch_ids
        # Multi-plan safety: a PT / class sale or an early renewal sets the member's branches to the
        # new plan's; the other active plans keep their branches open. Ladies isolation: a branch coming
        # from another plan is kept only when its gender policy admits the member.
        others = self._gate_memberships(person).allowed_branch_ids.filtered(
            lambda b: b._effective_allowed_gender() in ('all', person.gender))
        return branches | others

    @api.model
    def _validity_window(self, person):
        """(start, end) dates of the gate for a member, across their active plans.

        The window starts with the earliest active plan not ended yet and runs through every plan that
        follows it without a gap, so an early (future-dated) renewal never locks the member out before
        the running plan ends. Without an active plan: the dates of the current plan (e.g. frozen).
        """
        person = person.sudo()
        current = person.current_membership_id
        today = fields.Date.context_today(self)
        plans = self._gate_memberships(person).filtered(
            lambda m: m.start_date and (not m.end_date or m.end_date >= today)).sorted('start_date')
        if not plans:
            return current.start_date, current.end_date
        start, end = plans[0].start_date, plans[0].end_date
        for plan in plans[1:]:
            if not end or plan.start_date > end + timedelta(days=1):
                break
            end = max(end, plan.end_date) if plan.end_date else False
        return start, end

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
        start, end = self._validity_window(person)
        today = fields.Date.context_today(self)
        if start and start > today:
            return False
        if end and end < today:
            return False
        return True

    # ------------------------------------------------------------------
    # Member photo -> ZKBio face (optional shortcut)
    # ------------------------------------------------------------------
    @api.model
    def _photo_sync_enabled(self):
        return self._icp().get_bool('dallah_gym_zkbio.sync_member_photo')

    @api.model
    def _photo_bytes(self, person):
        """Raw image bytes of the contact / employee photo (image fields hold a BinaryValue in Odoo 20)."""
        image = person.sudo().image_1920
        return bytes(image) if image else b''

    @api.model
    def _photo_hash(self, person):
        """SHA-256 of the contact / employee photo (False without photo)."""
        data = self._photo_bytes(person)
        return hashlib.sha256(data).hexdigest() if data else False

    @api.model
    def _photo_jpeg(self, person):
        """The photo as base64 JPEG, at most PHOTO_MAX_HEIGHT px high (ZKBio acc.personPhotoMaxHeight)."""
        jpeg = image_process(self._photo_bytes(person), size=(0, PHOTO_MAX_HEIGHT), output_format='JPEG', quality=90)
        return base64.b64encode(jpeg).decode()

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
    def _update_targets(self, person, add=(), discard=()):
        self._set_targets(person, (self._current_targets(person) | set(add)) - set(discard))

    @api.model
    def _mark_unsynced(self, person):
        if not self._is_staff(person) and person.zkbio_synced:
            person.sudo().write({'zkbio_synced': False})

    @api.model
    def _target_levels(self, person, target_key):
        """ZKBio access level IDs the person must hold on one server (from their permitted branches)."""
        branches = self._desired_targets(person).get(target_key, self.env['res.branch'])
        return {code for code in (b._zkbio_group_code() for b in branches) if code}

    @api.model
    def _synced_levels(self, person, target_key):
        """ZKBio access level IDs that server confirmed for the person (last successful call)."""
        return _target_values(person.sudo().zkbio_synced_level_ids, target_key)

    # ------------------------------------------------------------------
    # Payloads (ZKBio servers)
    # ------------------------------------------------------------------
    @api.model
    def _tz(self):
        return pytz.timezone(self.env.user.tz or 'Asia/Qatar')

    @api.model
    def _person_payload(self, person, levels=(), disabled=False, branch=None):
        """Body of POST /api/person/add (PersApiPersonItem).

        person/add creates the person or updates it in place (same pin), so the face / palm templates
        enrolled on the terminals are kept. isDisabled blocks the gate without deleting anything.
        """
        person = person.sudo()
        pin = self._api_pin(person)
        first, _sep, last = (person.name or '').strip().partition(' ')
        payload = {
            'pin': pin,
            'name': first or pin,
            'lastName': last.strip(),
            'deptCode': self._dept_code(person, branch=branch),
            'accLevelIds': ','.join(sorted(levels)),
            'isDisabled': bool(disabled),
        }
        if self._is_staff(person):
            gender, phone, email = person.sex, person.mobile_phone, person.work_email  # staff: no expiry
            card = re.sub(r'\D', '', person.barcode or '')  # digits only (pers.cardSupportLetter=false)
            if card:
                payload['cardNo'] = card
        else:
            gender, phone, email = person.gender, person.phone, person.email
            card = re.sub(r'\D', '', person.zkbio_card_number or person.qid_number or '')  # digits only
            qid = (person.qid_number or '').strip()
            start, end = self._validity_window(person)
            tz = self._tz()

            def fmt(day, t):
                return tz.localize(datetime.combine(day, t)).strftime('%Y-%m-%d %H:%M:%S') if day else ''

            payload.update({
                'cardNo': card,
                'certType': '2' if qid else '',
                'certNumber': qid,
                'accStartTime': fmt(start, time.min),
                'accEndTime': fmt(end, time(23, 59, 59)),
            })
        payload.update({
            'gender': GENDER_CODES.get(gender, ''),
            'mobilePhone': (phone or '').strip(),
            'email': email_normalize(email or '') or '',
        })
        return {key: value for key, value in payload.items() if value != '' or key == 'isDisabled'}

    @api.model
    def _person_inactive_revoked(self, person):
        """True when the person must hold no door any more: a cancelled / expired member or one without a
        plan, a staff member without gate access. A frozen member keeps their levels (instant unfreeze)."""
        return not self._person_enabled(person) and (self._is_staff(person) or person.membership_state != 'frozen')

    @api.model
    def _build_payload(self, action_type, person, target_key=CENTRAL):
        """person/add body of a sync / suspend / revoke (also stored on the retry queue item)."""
        branch = None
        if target_key and target_key.startswith(BRANCH_PREFIX):
            branch = self.env['res.branch'].sudo().browse(_key_id(target_key)).exists()
        if action_type == 'sync' and not self._person_inactive_revoked(person):
            return self._person_payload(person, self._target_levels(person, target_key),
                                        disabled=not self._person_enabled(person), branch=branch)
        if action_type == 'suspend':
            return self._person_payload(person, self._synced_levels(person, target_key), disabled=True, branch=branch)
        return self._person_payload(person, disabled=True, branch=branch)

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
        adms_added, adms_removed = set(), set()
        ok_all, error, queued, api_calls = True, False, False, 0
        for key, act in plan:
            if key.startswith(DEVICE_PREFIX):
                device = Device.browse(_key_id(key)).exists()
                keep = act == 'sync' and adms_enabled
                if not device or device.source != 'adms' or not device.active or device.state == 'draft':
                    adms_removed.add(key)
                elif keep:
                    self._adms_push(device, person, upsert=True, with_templates=key not in current)
                    adms_added.add(key)
                else:
                    if key in current:  # nothing to delete on a terminal that never got the person
                        self._adms_push(device, person, upsert=False)
                    adms_removed.add(key)
                continue
            api_calls += 1
            # ZKBio servers: _call_target records the person's targets / levels / photo only once the
            # server confirmed the call, never when the call is merely queued.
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
        if adms_added or adms_removed:
            self._update_targets(person, add=adms_added, discard=adms_removed)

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
        """Apply a sync / suspend / revoke of one person on one ZKBio server (central or a branch server).

        sync:    person/add (details, validity dates, isDisabled) -> accLevel/syncPerson (permitted
                 levels) -> accLevel/deleteLevel (levels no longer permitted) -> person/updatePersonnelPhoto
                 (photo shortcut on, photo changed).
        suspend: person/add with isDisabled (freeze).
        revoke:  accLevel/deleteLevel (every synced level) -> person/add with isDisabled (refund / cancel).
                 A sync still queued when the member was cancelled / expired (or the employee lost gate
                 access) is applied as a revoke.
        The person is never deleted from ZKBio, so their face / palm templates survive a freeze, an
        expiry or a refund. Targets, levels, photo hash and sync flags are written only after ZKBio
        confirmed the calls. Returns (ok, error).
        """
        person = person.sudo()
        target_key = target_key or CENTRAL
        branch = None
        if target_key.startswith(BRANCH_PREFIX):
            branch = self.env['res.branch'].sudo().browse(_key_id(target_key)).exists()
            if not branch:
                return True, False  # the branch was deleted: nothing left to update
        current = self._current_targets(person)
        if action_type != 'sync' and target_key not in current:
            return True, False  # the person was never sent to this server: nothing to disable there
        pin = self._api_pin(person)
        synced = self._synced_levels(person, target_key)
        person_body = self._build_payload(action_type, person, target_key)
        revoked = action_type == 'sync' and self._person_inactive_revoked(person)
        if action_type == 'sync' and not revoked:
            levels = self._target_levels(person, target_key)
            steps = [('person_add', person_body, None)]
            if levels:
                steps.append(('level_sync', None, {'pin': pin, 'levelIds': ','.join(sorted(levels))}))
            if synced - levels:
                steps.append(('level_delete', None, {'pin': pin, 'levelIds': ','.join(sorted(synced - levels))}))
        elif action_type == 'suspend':
            levels = synced
            steps = [('person_add', person_body, None)]
        else:  # revoke, or a stale sync of a person who lost every door
            levels = set()
            steps = [('level_delete', None, {'pin': pin, 'levelIds': ','.join(sorted(synced))})] if synced else []
            steps.append(('person_add', person_body, None))
        synced_ok = action_type == 'sync' and not revoked
        added = None
        for endpoint, payload, params in steps:
            ok, result = self._request(endpoint, payload=payload, params=params, branch=branch)
            if not ok:
                self._mark_unsynced(person)
                return False, result
            if endpoint == 'person_add':
                added = result

        targets = current - {target_key} if (action_type == 'revoke' or revoked) else current | {target_key}
        vals = {
            'zkbio_last_sync': fields.Datetime.now(),
            'zkbio_targets': ','.join(sorted(targets)) or 'none',
            'zkbio_synced_level_ids': _replace_target_values(person.zkbio_synced_level_ids, target_key, levels),
        }
        if not self._is_staff(person):
            vals['zkbio_synced'] = synced_ok
            if target_key == CENTRAL and synced_ok:
                vals['zkbio_person_id'] = self._zkbio_person_ref(person, pin, added)
        person.with_context(zkbio_skip_sync=True).write(vals)

        if synced_ok and self._photo_sync_enabled():
            ok, error = self._push_photo(person, target_key, pin, branch)
            if not ok:
                return False, error  # gate access is synced; the photo is retried from the queue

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
    def _zkbio_person_ref(self, person, pin, added_body):
        """ZKBio identifier of a member: the id returned by person/add, else the one read back once with
        person/get/{pin}, else the PIN (every ZKBio API call addresses the person by PIN)."""
        def data_id(body):
            data = body.get('data') if isinstance(body, dict) else None
            return str(data.get('id') or data.get('personId') or '') if isinstance(data, dict) else ''

        ref = data_id(added_body)
        if not ref and not person.zkbio_person_id:
            ok, body = self._request('person_get', path_args={'pin': pin})
            ref = data_id(body) if ok else ''
        return ref or person.zkbio_person_id or pin

    @api.model
    def _push_photo(self, person, target_key, pin, branch=None):
        """Face shortcut: send the photo with person/updatePersonnelPhoto when it changed since the last
        upload accepted by this server. The SHA-256 kept in zkbio_photo_hash avoids re-sending it on
        every branch / freeze change (and overwriting a face enrolled on the terminal)."""
        photo_hash = self._photo_hash(person)
        if not photo_hash or photo_hash in _target_values(person.zkbio_photo_hash, target_key):
            return True, False
        try:
            photo = self._photo_jpeg(person)
        except (UserError, ValueError, OSError) as err:
            return False, self.env._("The photo of %(name)s could not be converted to JPEG: %(error)s",
                                     name=person.name, error=err)
        ok, result = self._request('person_photo', payload={'pin': pin, 'personPhoto': photo}, branch=branch)
        if not ok:
            return False, self.env._("Photo not accepted by ZKBio: %s", result)
        person.with_context(zkbio_skip_sync=True).write({
            'zkbio_photo_hash': _replace_target_values(person.zkbio_photo_hash, target_key, {photo_hash})})
        return True, False

    @api.model
    def _queue_call(self, action_type, person, target_key=CENTRAL, message=False, payload=None):
        if payload is None:
            payload = self._build_payload(action_type, person, target_key)
        Queue = self.env['zkbio.sync.queue'].sudo()
        person_field = 'employee_id' if self._is_staff(person) else 'partner_id'
        # Auto-sync on save can fire several times in one transaction: when the latest open item of the
        # person on this server is the same action still waiting, refresh it instead of adding another.
        last = Queue.search([(person_field, '=', person.id), ('target_key', '=', target_key),
                             ('state', '!=', 'done')], order='id desc', limit=1)
        if last and last.state == 'pending' and last.action_type == action_type:
            last.write({'payload_json': json.dumps(payload, default=str), 'error_message': message,
                        'last_attempt': fields.Datetime.now()})
            return last
        return Queue.create({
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
    def _scan_value(self, scan, keys):
        """First non-empty value of a scan among `keys` (camelCase ZKBio names or snake_case names)."""
        for key in keys:
            if scan.get(key) not in (None, ''):
                return scan[key]
        return None

    @api.model
    def _match_branch(self, scan, branches):
        devices = {str(scan[key]).strip().lower() for key in SCAN_KEYS['device'] if scan.get(key) not in (None, '')}
        group = self._scan_value(scan, SCAN_KEYS['group'])
        for branch in branches:
            if devices & set(branch._zkbio_device_list()):
                return branch
            if group and branch._zkbio_group_code() == str(group):
                return branch
        return self.env['res.branch']

    @api.model
    def _scan_granted(self, scan):
        """eventNo (ZKBio: 0-19 are the normal 'door opened' events, 20+ exceptions and alarms), else
        eventName, else the result / event_type of the webhook format."""
        event_no = self._scan_value(scan, ('eventNo', 'event_no'))
        if event_no is not None and str(event_no).strip().isdigit():
            return int(event_no) < 20
        event_name = self._scan_value(scan, ('eventName', 'event_name'))
        if event_name is not None:
            text = str(event_name).lower()
            return not any(word in text for word in DENIED_EVENT_WORDS)
        result = str(self._scan_value(scan, ('result', 'event_type')) or 'granted').lower()
        return result in GRANTED_RESULTS

    @api.model
    def _scan_person(self, pin):
        """(member, staff) of a turnstile PIN: member code, terminal user ID, ZKBio person ID, staff PIN."""
        Partner = self.env['res.partner'].sudo()
        Employee = self.env['hr.employee'].sudo()
        domain = ['|', '|', ('member_id_code', '=', pin), ('zkbio_device_pin', '=', pin), ('zkbio_person_id', '=', pin)]
        digits = re.sub(r'\D', '', pin)
        if digits and digits != pin:  # alphanumeric PIN format (GYM20260001)
            domain = ['|'] + domain + [('zkbio_device_pin', '=', digits)]
        partner = Partner.search(domain, limit=1)
        employee = Employee.browse() if partner else Employee.search([('zkbio_pin', '=', pin)], limit=1)
        return partner, employee

    @api.model
    def import_scans(self, scans, branch=None):
        """Insert scan dicts into gym.member.checkin (dedup on transaction id and pin+timestamp).

        branch: the branch whose own ZKBio server sent the scans (their transaction ids are prefixed so
        they never collide with the central server's ids, and unmatched scans default to that branch).
        """
        Checkin = self.env['gym.member.checkin'].sudo()
        branches = branch.sudo() if branch else self.env['res.branch'].sudo().search([])
        created = Checkin.browse()
        seen = set()
        for scan in scans or []:
            if not isinstance(scan, dict):
                continue
            ext_id = str(self._scan_value(scan, SCAN_KEYS['id']) or '')
            if ext_id and branch:
                ext_id = f"B{branch.id}-{ext_id}"
            pin = scan.get('pin')
            when = self._parse_scan_time(self._scan_value(scan, SCAN_KEYS['time']))
            if pin in (None, '') or not when:
                continue
            pin = str(pin).strip()
            key = ext_id or f"{pin}|{when}"
            if key in seen:
                continue
            seen.add(key)
            partner, employee = self._scan_person(pin)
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
            label = self._scan_value(scan, SCAN_KEYS['label'])
            verify = self._scan_value(scan, SCAN_KEYS['verify'])
            created |= Checkin.create({
                'partner_id': partner.id or False,
                'employee_id': employee.id or False,
                'device_pin': pin,
                'checkin_time': when,
                'branch_id': (self._match_branch(scan, branches) or branch or self.env['res.branch']).id or False,
                'device_identifier': str(label) if label is not None else False,
                'verification_mode': str(verify) if verify is not None else False,
                'access_result': 'granted' if self._scan_granted(scan) else 'denied',
                'external_id': ext_id or False,
            })
        return created

    @api.model
    def _fetch_transactions(self, branch=None):
        """GET /api/v2/transaction/list (all pages) since the last poll of this server.

        Backup of the real-time webhook: the window starts at the watermark of the previous successful
        poll minus a 2-minute overlap (scans already imported are skipped on their transaction id), and the
        watermark only moves once every page was read.
        """
        icp = self._icp()
        key = TX_WATERMARK + (f'.branch_{branch.id}' if branch else '')
        now = fields.Datetime.now().replace(microsecond=0)
        last = fields.Datetime.to_datetime(icp.get_str(key) or False)
        start = last - TX_OVERLAP if last else now - TX_FIRST_WINDOW
        tz = self._tz()

        def local(value):
            return pytz.utc.localize(value).astimezone(tz).strftime('%Y-%m-%d %H:%M:%S')

        ok, items = self._request_all_pages(
            'transactions', params={'startDate': local(start), 'endDate': local(now)}, branch=branch)
        if not ok:
            _logger.info("ZKBio transactions not fetched (%s): %s", branch.name if branch else 'central', items)
            return self.env['gym.member.checkin']
        created = self.import_scans(items, branch=branch)
        icp.set_str(key, fields.Datetime.to_string(now))
        return created

    @api.model
    def fetch_realtime_gate_transactions(self):
        """Poll the gate scans of the central server and of every branch server."""
        created = self.env['gym.member.checkin']
        if self._central_in_use():
            created |= self._fetch_transactions()
        for branch in self._branches_by_mode('zkbio_branch_api').filtered('zkbio_server_url'):
            created |= self._fetch_transactions(branch=branch)
        return created

    # ------------------------------------------------------------------
    # Access groups and devices (catalogue copied from a ZKBio server)
    # ------------------------------------------------------------------
    @api.model
    def _list_items(self, body):
        """Rows of a ZKBio list reply: {"data": [...]} or {"data": {"rows" / "items" / ...: [...]}}."""
        data = body.get('data', body) if isinstance(body, dict) else body
        if isinstance(data, dict):
            data = next((data[key] for key in ('items', 'records', 'list', 'rows', 'data')
                         if isinstance(data.get(key), list)), [])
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
        """Fetch access levels and devices (every page) from ZKBio. Returns (ok, message). Never raises."""
        ok_l, levels = self._request_all_pages('access_levels', branch=branch)
        if not ok_l:
            return False, self.env._("Could not fetch from ZKBio: %s", levels)
        ok_d, device_items = self._request_all_pages('devices', branch=branch)
        if not ok_d:
            return False, self.env._("Could not fetch from ZKBio: %s", device_items)
        groups, devices = {}, {}
        for item in levels:
            zid = self._pick(item, LEVEL_KEYS['id'])
            if zid:
                groups[zid] = {'name': self._pick(item, LEVEL_KEYS['name']) or zid}
        for item in device_items:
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
