import logging
import re
from datetime import datetime

from odoo import api, models

from .zkbio_biometric_template import TEMPLATE_KEYS, UPLOAD_TABLES

_logger = logging.getLogger(__name__)

# ATTLOG verify code -> label (unknown codes are shown as "Code <n>").
VERIFY_MODES = {
    '0': 'Password', '1': 'Fingerprint', '2': 'Card', '3': 'Password', '4': 'Card',
    '9': 'Palm', '11': 'Card', '15': 'Face', '25': 'Palm',
}
# rtlog (access-control firmware) events that opened the door; anything else is a refusal.
GRANTED_EVENTS = {'0', '1', '2', '3', '4', '5', '14', '15', '16', '17', '18', '19'}
KV_RE = re.compile(r'([A-Za-z_~][\w~]*)=([^\t\r\n]*)')


class ZkbioAdmsService(models.AbstractModel):
    """Data uploaded by direct terminals (ADMS / iClock push protocol).

    ATTLOG / rtlog lines become gym.member.checkin rows (members) or staff gate scans; OPERLOG user /
    template enrolments are stored and copied to the person's other terminals.
    """
    _name = 'zkbio.adms.service'
    _description = 'ZKBio Direct Terminal (ADMS) Protocol'

    @api.model
    def _kv(self, text):
        return {key.lstrip('~').lower(): value.strip() for key, value in KV_RE.findall(text or '')}

    @api.model
    def _find_person(self, pin):
        """Member (res.partner) or staff (hr.employee) behind a terminal user ID, or None."""
        if not pin:
            return None
        employee = self.env['hr.employee'].sudo().with_context(active_test=False).search(
            [('zkbio_pin', '=', pin)], limit=1)
        if employee:
            return employee
        partner = self.env['res.partner'].sudo().with_context(active_test=False).search(
            [('zkbio_device_pin', '=', pin)], limit=1)
        return partner or None

    # ------------------------------------------------------------------
    # Gate scans
    # ------------------------------------------------------------------
    @api.model
    def _parse_attlog_line(self, line):
        """'PIN<TAB>YYYY-MM-DD HH:MM:SS<TAB>status<TAB>verify<TAB>...' -> dict, or None if malformed."""
        stripped = (line or '').strip()
        if not stripped:
            return None
        if '\t' in stripped:
            parts = [p.strip() for p in stripped.split('\t')]
        else:
            tokens = stripped.split()
            if len(tokens) < 3:
                return None
            parts = [tokens[0], f"{tokens[1]} {tokens[2]}"] + tokens[3:]
        if len(parts) < 2 or not parts[0]:
            return None
        try:
            datetime.strptime(parts[1], '%Y-%m-%d %H:%M:%S')
        except ValueError:
            return None
        return {
            'pin': parts[0],
            'time': parts[1],
            'status': parts[2] if len(parts) > 2 else '',
            'verify': parts[3] if len(parts) > 3 else '',
            'granted': True,
        }

    @api.model
    def _create_checkins(self, device, events):
        """events: dicts with pin, time (terminal local), verify, granted. Deduplicated per terminal."""
        Checkin = self.env['gym.member.checkin'].sudo()
        by_ext = {}
        for event in events:
            by_ext.setdefault(f"ADMS-{device.serial_number}-{event['pin']}-{event['time']}", event)
        if not by_ext:
            return Checkin
        existing = set(Checkin.search([('external_id', 'in', list(by_ext))]).mapped('external_id'))
        people, vals_list = {}, []
        for ext_id, event in by_ext.items():
            if ext_id in existing:
                continue
            when = device._adms_local_to_utc(event['time'])
            if not when:
                continue
            pin = event['pin']
            if pin not in people:
                people[pin] = self._find_person(pin)
            person = people[pin]
            verify = str(event.get('verify') or '')
            vals_list.append({
                'partner_id': person.id if person and person._name == 'res.partner' else False,
                'employee_id': person.id if person and person._name == 'hr.employee' else False,
                'device_pin': pin,
                'checkin_time': when,
                'branch_id': device.adms_branch_id.id or False,
                'device_identifier': device.name,
                'zkbio_device_id': device.id,
                'verification_mode': VERIFY_MODES.get(verify, f"Code {verify}" if verify else False),
                'access_result': 'granted' if event.get('granted', True) else 'denied',
                'external_id': ext_id,
            })
        return Checkin.create(vals_list)

    @api.model
    def ingest_attlog(self, device, body):
        """POST /iclock/cdata?table=ATTLOG. Returns the number of records received (for 'OK: n')."""
        events = [e for e in (self._parse_attlog_line(line) for line in (body or '').splitlines()) if e]
        self._create_checkins(device, events)
        return len(events)

    @api.model
    def ingest_rtlog(self, device, body):
        """POST /iclock/cdata?table=rtlog (access-control firmware real-time events)."""
        events, count = [], 0
        for line in (body or '').splitlines():
            if not line.strip():
                continue
            count += 1
            kv = self._kv(line)
            pin, when = kv.get('pin'), kv.get('time')
            if not pin or pin == '0' or not when:
                continue  # door / alarm events carry no user
            events.append({'pin': pin, 'time': when, 'verify': kv.get('verifytype', ''),
                           'granted': kv.get('event', '0') in GRANTED_EVENTS})
        self._create_checkins(device, events)
        return count

    # ------------------------------------------------------------------
    # Enrolments (users and biometric templates)
    # ------------------------------------------------------------------
    @api.model
    def _store_template(self, device, table, rest):
        """Store one uploaded template. Returns (pin, template) or (None, None)."""
        kv = self._kv(rest)
        pin = kv.get('pin')
        if not pin:
            return None, None
        key = '|'.join(f"{k}={kv.get(k, '')}" for k in TEMPLATE_KEYS.get(table, ())) or '0'
        person = self._find_person(pin)
        Template = self.env['zkbio.biometric.template'].sudo()
        template = Template.search(
            [('pin', '=', pin), ('table_name', '=', table), ('template_key', '=', key)], limit=1)
        vals = {
            'body': rest.strip(),
            'source_device_id': device.id,
            'partner_id': person.id if person and person._name == 'res.partner' else False,
            'employee_id': person.id if person and person._name == 'hr.employee' else False,
        }
        if template:
            template.write(vals)
        else:
            template = Template.create(dict(vals, pin=pin, table_name=table, template_key=key))
        return pin, template

    @api.model
    def _ingest_enrolment_lines(self, device, lines, default_table=None):
        """USER / FP / FACE / BIODATA / BIOPHOTO / USERPIC lines. Returns the number of lines read."""
        Service = self.env['zkbio.api.service']
        count = 0
        new_templates = {}   # pin -> templates
        enrolled_pins = set()
        for line in lines:
            line = line.strip()
            if not line:
                continue
            count += 1
            head, _sep, rest = line.partition(' ')
            head = head.upper()
            if head == 'USER':
                pin = self._kv(rest).get('pin')
                if pin:
                    enrolled_pins.add(pin)
                continue
            table = UPLOAD_TABLES.get(head)
            if not table and default_table and '=' in head:
                table, rest = default_table, line  # line without table prefix
            if not table:
                continue  # OPLOG and other operation records
            pin, template = self._store_template(device, table, rest)
            if pin:
                new_templates.setdefault(pin, self.env['zkbio.biometric.template'])
                new_templates[pin] |= template
                enrolled_pins.add(pin)
        for pin in enrolled_pins:
            person = self._find_person(pin)
            if not person:
                continue
            templates = new_templates.get(pin, self.env['zkbio.biometric.template'])
            Service._adms_propagate_templates(person, templates, device)
        return count

    @api.model
    def ingest_operlog(self, device, body):
        """POST /iclock/cdata?table=OPERLOG. Returns the number of lines received."""
        return self._ingest_enrolment_lines(device, (body or '').splitlines())

    @api.model
    def ingest_templates(self, device, body, table):
        """POST /iclock/cdata?table=BIODATA|BIOPHOTO|FACE|FINGERTMP|USERPIC (firmware pushing templates)."""
        default_table = UPLOAD_TABLES.get((table or '').upper())
        return self._ingest_enrolment_lines(device, (body or '').splitlines(), default_table=default_table)
