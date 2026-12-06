import hmac
import json
import logging

from odoo import SUPERUSER_ID, http
from odoo.http import request

_logger = logging.getLogger(__name__)


class ZkbioWebhook(http.Controller):
    """Optional real-time listener: a ZKBio server pushes gate scans as plain JSON.

    Header ``X-ZKBio-Token`` must match the Webhook Secret Token set in Settings (central server), or
    the Branch Webhook Secret of a branch that has its own ZKBio server (its scans then default to
    that branch). Body: a scan object, a list of scans, {"data": [...]} or {"data": {"rows": [...]}}.
    Scan fields may use the native ZKBio camelCase names (pin, eventTime, devSn, devAlias, doorName,
    verifyModeName, eventName / eventNo, id / logId) or the snake_case names (event_time, device_sn, ...).
    """

    def _token_branch(self, token):
        """(True, branch or None) when the token is valid, else (False, None)."""
        if not token:
            return False, None
        secret = request.env['ir.config_parameter'].sudo().get_str('dallah_gym_zkbio.webhook_secret')
        if secret and hmac.compare_digest(secret, token):
            return True, None
        for branch in request.env['res.branch'].sudo().search([('zkbio_webhook_secret', '!=', False)]):
            if hmac.compare_digest(branch.zkbio_webhook_secret, token):
                return True, branch
        return False, None

    @http.route('/zkbio/webhook/event', type='http', auth='none', methods=['POST'], csrf=False,
                save_session=False, readonly=False)
    def zkbio_event(self, **kwargs):
        request.update_env(user=SUPERUSER_ID)
        valid, branch = self._token_branch(request.httprequest.headers.get('X-ZKBio-Token', ''))
        if not valid:
            return request.make_json_response({'status': 'error', 'message': 'unauthorized'}, status=401)
        try:
            body = json.loads(request.httprequest.get_data(as_text=True) or '{}')
        except ValueError:
            return request.make_json_response({'status': 'error', 'message': 'invalid json'}, status=400)
        service = request.env['zkbio.api.service'].sudo()
        scans = service._list_items(body)
        if not scans and isinstance(body, dict):
            scans = [body['data'] if isinstance(body.get('data'), dict) else body]  # one scan object
        created = service.import_scans(scans, branch=branch)
        return request.make_json_response({'status': 'ok', 'imported': len(created)})
