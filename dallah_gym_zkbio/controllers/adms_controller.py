import hmac
import logging
import urllib.parse

from odoo import SUPERUSER_ID, http
from odoo.http import request

from odoo.addons.dallah_gym_zkbio.models.zkbio_biometric_template import UPLOAD_TABLES

_logger = logging.getLogger(__name__)

MAX_PENDING_REGISTRATIONS = 50


class ZkbioAdmsController(http.Controller):
    """ADMS / iClock push protocol for ProFace X [P] terminals connected directly to Odoo.

    The terminal is the HTTP client: it fetches its options (GET /iclock/cdata), uploads gate scans
    and enrolments (POST /iclock/cdata?table=...), polls its queued commands (GET /iclock/getrequest)
    and acknowledges them (POST /iclock/devicecmd). It is identified by its serial number (SN):
    unknown serial numbers are registered as "Pending Registration" and refused until an
    administrator confirms them.

    The terminal sends no session cookie and no database name: on a multi-database server the
    reverse proxy must select the database (--db-filter, or the X-Odoo-Database header).
    Responses are text/plain, the only format the firmware understands.
    """

    def _text(self, body, status=200):
        return request.make_response(body or '', headers=[('Content-Type', 'text/plain')], status=status)

    def _denied(self):
        return self._text('ACCESS DENIED', status=401)

    def _check_token(self, device, kw):
        token = device.sudo().auth_token
        if not token:
            return True
        headers = request.httprequest.headers
        provided = (headers.get('Authorization') or headers.get('X-ZKTeco-Token') or kw.get('token') or '').strip()
        if provided.lower().startswith('bearer '):
            provided = provided[7:].strip()
        return bool(provided) and hmac.compare_digest(provided, token)

    def _get_device(self, kw):
        """(device, None) for a confirmed terminal, else (None, denial response)."""
        request.update_env(user=SUPERUSER_ID)
        serial = (kw.get('SN') or kw.get('sn') or '').strip()
        remote = request.httprequest.remote_addr
        if not serial:
            return None, self._denied()
        Device = request.env['zkbio.device'].sudo()
        device = Device._adms_get_device(serial)
        if not device:
            if Device.with_context(active_test=False).search_count(
                    [('source', '=', 'adms'), ('state', '=', 'draft')]) < MAX_PENDING_REGISTRATIONS:
                Device.create({
                    'name': f"ProFace {serial}", 'source': 'adms', 'serial_number': serial,
                    'state': 'draft', 'ip_address': remote,
                })
                _logger.info("ZKTeco ADMS: new terminal SN=%s from %s registered, waiting for confirmation.",
                             serial, remote)
            return None, self._denied()
        if device.state == 'draft' or not device.active:
            _logger.info("ZKTeco ADMS: terminal SN=%s from %s is not confirmed / archived.", serial, remote)
            return None, self._denied()
        if not self._check_token(device, kw):
            _logger.warning("ZKTeco ADMS: wrong token for SN=%s from %s.", serial, remote)
            return None, self._denied()
        device._adms_mark_online(remote)
        return device, None

    def _body(self):
        return request.httprequest.get_data(as_text=True) or ''

    @http.route('/iclock/cdata', type='http', auth='none', methods=['GET', 'POST'], csrf=False,
                save_session=False, readonly=False)
    def adms_cdata(self, **kw):
        device, denied = self._get_device(kw)
        if denied:
            return denied
        if request.httprequest.method == 'GET':
            return self._text(device._adms_handshake_options())
        table = (kw.get('table') or 'ATTLOG').upper()
        body = self._body()
        Adms = request.env['zkbio.adms.service'].sudo()
        if table == 'ATTLOG':
            return self._text('OK: %d' % Adms.ingest_attlog(device, body))
        if table == 'OPERLOG':
            return self._text('OK: %d' % Adms.ingest_operlog(device, body))
        if table == 'RTLOG':
            return self._text('OK: %d' % Adms.ingest_rtlog(device, body))
        if table in UPLOAD_TABLES:
            return self._text('OK: %d' % Adms.ingest_templates(device, body, table))
        if table == 'OPTIONS' or 'FWVersion' in body or '~SerialNumber' in body:
            device._adms_apply_device_info(body)
        return self._text('OK')

    @http.route('/iclock/getrequest', type='http', auth='none', methods=['GET'], csrf=False,
                save_session=False, readonly=False)
    def adms_getrequest(self, **kw):
        device, denied = self._get_device(kw)
        if denied:
            return denied
        info = kw.get('INFO')
        if info and info != device.last_info_raw:
            # INFO=<firmware>,<users>,<fingerprints>,<records>,<ip>,...,<faces>
            parts = [p.strip() for p in info.split(',')]
            vals = {'last_info_raw': info[:8000]}
            if parts and parts[0]:
                vals['firmware_version'] = parts[0]
            for index, field_name in ((1, 'device_user_count'), (2, 'device_fp_count'),
                                      (3, 'device_transaction_count'), (8, 'device_face_count')):
                if len(parts) > index and parts[index].isdigit():
                    vals[field_name] = int(parts[index])
            device.write(vals)
        return self._text(device._adms_pending_payload())

    @http.route('/iclock/devicecmd', type='http', auth='none', methods=['POST'], csrf=False,
                save_session=False, readonly=False)
    def adms_devicecmd(self, **kw):
        device, denied = self._get_device(kw)
        if denied:
            return denied
        body = self._body()
        Command = request.env['zkbio.device.command'].sudo()
        acknowledged = 0
        for line in body.splitlines() or [body]:
            params = urllib.parse.parse_qs(line.strip(), keep_blank_values=True)
            cmd_id = (params.get('ID') or [''])[0].strip()
            if not cmd_id.isdigit():
                continue
            command = Command.search([('id', '=', int(cmd_id)), ('device_id', '=', device.id)], limit=1)
            if command:
                command._mark_done((params.get('Return') or [None])[0], (params.get('CMD') or [None])[0])
                acknowledged += 1
            else:
                _logger.info("ZKTeco ADMS: acknowledgement of unknown command ID=%s on SN=%s.",
                             cmd_id, device.serial_number)
        if 'FWVersion' in body or 'UserCount' in body or '~DeviceName' in body:
            device._adms_apply_device_info(body)
        return self._text('OK')

    @http.route('/iclock/ping', type='http', auth='none', methods=['GET'], csrf=False, save_session=False)
    def adms_ping(self, **kw):
        return self._text('OK')
