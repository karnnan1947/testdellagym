import base64
import hashlib
import io
import json
import re
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlparse

import pytz
import requests
from PIL import Image
from psycopg2 import IntegrityError

from odoo import fields
from odoo.tests.common import HttpCase, TransactionCase, tagged
from odoo.tools import mute_logger
from odoo.tools.binary import BinaryBytes

from odoo.addons.dallah_gym_zkbio.models import zkbio_api_service
from odoo.addons.dallah_gym_zkbio.models.zkbio_api_service import TX_WATERMARK

SECRET = 'S3cr3t-Client-Token'


class FakeResponse:
    def __init__(self, status=200, body=None, content_type='application/json', text=''):
        self.status_code = status
        self._body = body
        self.headers = {'Content-Type': content_type} if content_type else {}
        self.text = json.dumps(body) if body is not None else text

    def json(self):
        if self._body is None:
            raise ValueError("not JSON")
        return self._body


class FakeZkbio:
    """Stands in for requests.request: records every call and answers like ZKBio CVSecurity 6.0.0_R."""

    def __init__(self):
        self.calls = []
        self.routes = {}
        self.offline = False

    def __call__(self, method, url, json=None, params=None, headers=None, timeout=None, verify=None,
                 allow_redirects=True):
        path = urlparse(url).path
        params = dict(params or {})
        self.calls.append({'method': method, 'path': path, 'json': json, 'params': params,
                           'headers': dict(headers or {}), 'allow_redirects': allow_redirects})
        if self.offline:
            raise requests.exceptions.ConnectionError(
                f"HTTPSConnectionPool: Max retries exceeded with url: {path}?access_token={SECRET}")
        route = self.routes.get(path)
        if route:
            return route(method, path, json, params)
        return FakeResponse(body={'code': 0, 'message': 'success', 'data': None})

    def find(self, path):
        return [call for call in self.calls if call['path'] == path]

    def paths(self):
        return [call['path'] for call in self.calls]

    def reset(self):
        self.calls.clear()


def png(width, height, color=(200, 120, 90)):
    buffer = io.BytesIO()
    Image.new('RGB', (width, height), color).save(buffer, 'PNG')
    return BinaryBytes(buffer.getvalue())


class ZkbioCommon(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        icp = cls.env['ir.config_parameter'].sudo()
        icp.set_str('dallah_gym_zkbio.connection_mode', 'zkbio_central')
        icp.set_str('dallah_gym_zkbio.server_ip', 'https://zkbio.test:8098')
        icp.set_str('dallah_gym_zkbio.api_token', SECRET)
        icp.set_str('dallah_gym_zkbio.push_mode', 'immediate')
        icp.set_bool('dallah_gym_zkbio.sync_member_photo', False)
        Group = cls.env['zkbio.access.group']
        Branch = cls.env['res.branch']
        cls.branch_a, cls.branch_b, cls.branch_c, cls.branch_d = [Branch.create({
            'name': f'ZK Test Branch {code}', 'code': f'ZK{code}',
            'zkbio_group_id': Group.create({'name': f'Level {code}', 'zkbio_id': f'LVL_{code}'}).id,
        }) for code in ('A', 'B', 'C', 'D')]
        cls.branch_ladies = Branch.create({
            'name': 'ZK Test Ladies', 'code': 'ZKL', 'allowed_gender': 'female',
            'zkbio_group_id': Group.create({'name': 'Level Ladies', 'zkbio_id': 'LVL_L'}).id,
        })
        Partner = cls.env['res.partner']
        cls.member = Partner.create({
            'name': 'Ali Hassan Test', 'is_gym_member': True, 'gender': 'male', 'qid_number': '285-634-00123',
            'phone': '+974 5555 0101', 'email': 'ali.test@example.com',
        })
        cls.lady = Partner.create({'name': 'Mariam Test', 'is_gym_member': True, 'gender': 'female'})
        Tmpl = cls.env['product.template']

        def plan(name, kind, months):
            return Tmpl.create({
                'name': name, 'type': 'service', 'list_price': 100 * months, 'is_gym_membership': True,
                'membership_type': kind, 'membership_duration_val': months, 'membership_duration_unit': 'months',
                'pt_total_sessions': 12 if kind == 'pt' else 0,
            })
        cls.plan_1m = plan('ZK Gym 1 Month', 'gym', 1)
        cls.plan_3m = plan('ZK Gym 3 Months', 'gym', 3)
        cls.plan_pt = plan('ZK PT 1 Month', 'pt', 1)

    def setUp(self):
        super().setUp()
        self.zk = FakeZkbio()
        patcher = patch.object(zkbio_api_service.requests, 'request', self.zk)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.Service = self.env['zkbio.api.service']
        self.icp = self.env['ir.config_parameter'].sudo()

    def _sell(self, tmpl, branches, start=None, partner=None):
        partner = partner or self.member
        start = start or fields.Date.context_today(partner)
        return self.env['gym.membership.service'].finalize_membership_sale(
            partner, tmpl.product_variant_id, start, allowed_branches=branches, branch=branches[:1],
            amount_paid=tmpl.list_price)

    def _last(self, path, key='json'):
        calls = self.zk.find(path)
        self.assertTrue(calls, f"{path} was not called")
        return calls[-1][key]

    def assertNoPersonDelete(self):
        self.assertFalse([p for p in self.zk.paths() if p.startswith('/api/person/delete')],
                         "a person must never be deleted from ZKBio (biometric templates)")


@tagged('post_install', '-at_install')
class TestZkbioClient(ZkbioCommon):

    def test_01_access_token_query_param_and_no_redirects(self):
        ok, message = self.Service.ping()
        self.assertTrue(ok, message)
        call = self.zk.calls[-1]
        self.assertEqual((call['method'], call['path']), ('GET', '/api/v2/accLevel/list'))
        self.assertEqual(call['params'], {'pageNo': 1, 'pageSize': 1, 'access_token': SECRET})
        self.assertNotIn('Authorization', call['headers'])
        self.assertFalse(call['allow_redirects'])

    def test_02_login_page_and_api_errors_are_failures(self):
        replies = [
            FakeResponse(302, content_type='text/html'),                         # no token -> /bioLogin.do
            FakeResponse(200, content_type='text/html', text='<html>bioLogin</html>'),
            FakeResponse(500, content_type='text/html', text='<html>Error</html>'),  # wrong token
            FakeResponse(200, body={'code': -1, 'message': 'pin is empty'}),
            FakeResponse(200, body={'message': 'no code'}),
        ]
        for reply in replies:
            self.zk.routes['/api/v2/accLevel/list'] = lambda *args, r=reply: r
            ok, message = self.Service.ping()
            self.assertFalse(ok, f"HTTP {reply.status_code} {reply.text} must not count as success")
        self.assertFalse(self.icp.get_bool('dallah_gym_zkbio.last_ping_ok'))

    def test_03_offline_error_never_leaks_the_secret(self):
        self.zk.offline = True
        ok, message = self.Service.ping()
        self.assertFalse(ok)
        self.assertNotIn(SECRET, message)

    def test_04_catalog_is_fetched_page_by_page(self):
        levels = [{'id': f'P{i:03d}', 'name': f'Paged Level {i}'} for i in range(105)]

        def level_page(method, path, body, params):
            start = (params['pageNo'] - 1) * params['pageSize']
            return FakeResponse(body={'code': 0, 'data': levels[start:start + params['pageSize']]})
        self.zk.routes['/api/v2/accLevel/list'] = level_page
        self.zk.routes['/api/v2/device/list'] = lambda *args: FakeResponse(body={'code': 0, 'data': [
            {'id': 'D1', 'devAlias': 'BBM', 'sn': 'CQUG230760472'},
            {'id': 'D2', 'devAlias': 'BBW', 'sn': 'BDY1243900003'},
        ]})
        ok, message = self.Service.sync_access_groups_and_devices()
        self.assertTrue(ok, message)
        self.assertEqual([c['params']['pageNo'] for c in self.zk.find('/api/v2/accLevel/list')], [1, 2])
        self.assertEqual({c['params']['pageSize'] for c in self.zk.calls}, {100})
        groups = self.env['zkbio.access.group'].search([('zkbio_id', 'in', [lv['id'] for lv in levels])])
        self.assertEqual(len(groups), 105)
        device = self.env['zkbio.device'].search([('zkbio_id', '=', 'D1'), ('source', '=', 'zkbio')])
        self.assertEqual((device.name, device.serial_number), ('BBM', 'CQUG230760472'))

    def test_05_central_zkbio_device_unique_index(self):
        Device = self.env['zkbio.device']
        Device.create({'name': 'Central 1', 'source': 'zkbio', 'zkbio_id': 'DEV-UNIQ-1'})
        with self.assertRaises(IntegrityError), mute_logger('odoo.sql_db'):
            with self.cr.savepoint():
                Device.create({'name': 'Central Dup', 'source': 'zkbio', 'zkbio_id': 'DEV-UNIQ-1'})
        # Direct ADMS devices (zkbio_id=False, server_branch_id=False) must still coexist cleanly
        adms_1 = Device.create({'name': 'ADMS 1', 'source': 'adms', 'serial_number': 'SN-ADMS-1'})
        adms_2 = Device.create({'name': 'ADMS 2', 'source': 'adms', 'serial_number': 'SN-ADMS-2'})
        self.assertEqual(len(adms_1 | adms_2), 2)


@tagged('post_install', '-at_install')
class TestZkbioPersonSync(ZkbioCommon):

    def test_10_sale_upserts_person_then_syncs_levels(self):
        membership = self._sell(self.plan_3m, self.branch_a)
        pin = self.member.zkbio_device_pin
        self.assertTrue(pin and pin.isdigit(), "numeric PIN format by default")
        self.assertEqual(self.zk.paths()[:2], ['/api/person/add', '/api/accLevel/syncPerson'])
        self.assertEqual(len(self.zk.find('/api/person/add')), 1, "a sale pushes the member once")
        person = self._last('/api/person/add')
        self.assertEqual(person, {
            'pin': pin, 'name': 'Ali', 'lastName': 'Hassan Test', 'deptCode': '1', 'accLevelIds': 'LVL_A',
            'isDisabled': False, 'cardNo': '28563400123', 'certType': '2', 'certNumber': '285-634-00123',
            'accStartTime': f'{membership.start_date} 00:00:00', 'accEndTime': f'{membership.end_date} 23:59:59',
            'gender': 'M', 'mobilePhone': '+974 5555 0101', 'email': 'ali.test@example.com',
        })
        self.assertEqual(self._last('/api/accLevel/syncPerson', 'params'),
                         {'pin': pin, 'levelIds': 'LVL_A', 'access_token': SECRET})
        self.assertFalse(self.zk.find('/api/accLevel/deleteLevel'))
        self.assertFalse(self.zk.find('/api/person/updatePersonnelPhoto'), "photo shortcut is off")
        self.assertEqual(self.member.zkbio_synced_level_ids, 'LVL_A')
        self.assertEqual(self.member.zkbio_targets, 'central')
        self.assertEqual(self.member.zkbio_person_id, pin)
        self.assertTrue(self.member.zkbio_synced)

    def test_11_pin_formats_and_department(self):
        self.icp.set_str('dallah_gym_zkbio.member_dept_code', 'GYM')
        code = self.member.member_id_code
        self.icp.set_str('dallah_gym_zkbio.pin_format', 'alphanumeric')
        self.assertEqual(self.Service._api_pin(self.member), re.sub(r'[^0-9A-Za-z]', '', code))
        self.icp.set_str('dallah_gym_zkbio.pin_format', 'member_code')
        self.assertEqual(self.Service._api_pin(self.member), code)
        self.assertEqual(self.Service._person_payload(self.member)['deptCode'], 'GYM',
                         "without a branch department code, falls back to global Settings")

        # Per-branch ZKBio Department Code overrides global Settings and follows enrolled home branch
        self.branch_a.zkbio_dept_code = '3'
        self.branch_b.zkbio_dept_code = '5'
        self._sell(self.plan_3m, self.branch_b | self.branch_a)
        self.assertEqual(self.Service._person_payload(self.member)['deptCode'], '5',
                         "enrolled home branch department code takes priority over secondary branches")

        # Staff member also inherits their branch's ZKBio Department Code, else falls back to staff_dept_code
        staff = self.env['hr.employee'].create({
            'name': 'Branch Staff Dept',
            'allowed_branch_ids': [(6, 0, self.branch_a.ids)],
        })
        self.assertEqual(self.Service._person_payload(staff)['deptCode'], '3')
        self.branch_a.zkbio_dept_code = False
        self.icp.set_str('dallah_gym_zkbio.staff_dept_code', 'STAFF')
        self.assertEqual(self.Service._person_payload(staff)['deptCode'], 'STAFF')

    def test_12_branch_added_and_removed_on_save(self):
        membership = self._sell(self.plan_3m, self.branch_a)
        pin = self.member.zkbio_device_pin
        self.zk.reset()
        self.member.write({'allowed_branch_ids': [(4, self.branch_b.id)]})
        self.assertEqual(membership.allowed_branch_ids, self.branch_a | self.branch_b)
        self.assertEqual(self._last('/api/accLevel/syncPerson', 'params')['levelIds'], 'LVL_A,LVL_B')
        self.assertFalse(self.zk.find('/api/accLevel/deleteLevel'))
        self.assertEqual(self.member.zkbio_synced_level_ids, 'LVL_A,LVL_B')

        self.zk.reset()
        self.member.write({'allowed_branch_ids': [(3, self.branch_b.id)]})
        self.assertEqual(self._last('/api/accLevel/deleteLevel', 'params'),
                         {'pin': pin, 'levelIds': 'LVL_B', 'access_token': SECRET})
        self.assertEqual(self._last('/api/accLevel/syncPerson', 'params')['levelIds'], 'LVL_A')
        self.assertEqual(self.member.zkbio_synced_level_ids, 'LVL_A')
        self.assertNoPersonDelete()

        self.zk.reset()
        self.member.write({'allowed_branch_ids': [(6, 0, self.branch_a.ids)]})
        self.assertFalse(self.zk.calls, "saving unchanged branches calls nothing")

    def test_13_plan_dates_edited_on_save(self):
        membership = self._sell(self.plan_3m, self.branch_a)
        self.zk.reset()
        new_end = membership.end_date + timedelta(days=10)
        membership.write({'end_date': new_end})
        self.assertEqual(self._last('/api/person/add')['accEndTime'], f'{new_end} 23:59:59')

    def test_14_freeze_unfreeze_refund_keep_biometrics(self):
        membership = self._sell(self.plan_3m, self.branch_a)
        pin = self.member.zkbio_device_pin

        self.zk.reset()  # freeze
        membership.write({'state': 'frozen', 'is_frozen': True})
        membership._gym_gate_suspend()
        self.assertEqual(self.zk.paths(), ['/api/person/add'])
        person = self._last('/api/person/add')
        self.assertTrue(person['isDisabled'])
        self.assertEqual(person['accLevelIds'], 'LVL_A', "levels are kept while frozen")
        self.assertEqual((self.member.zkbio_targets, self.member.zkbio_synced_level_ids), ('central', 'LVL_A'))
        self.assertFalse(self.member.zkbio_synced)

        self.zk.reset()  # unfreeze
        membership.write({'state': 'active', 'is_frozen': False})
        membership._gym_gate_push()
        self.assertFalse(self._last('/api/person/add')['isDisabled'])
        self.assertEqual(self._last('/api/accLevel/syncPerson', 'params')['levelIds'], 'LVL_A')
        self.assertTrue(self.member.zkbio_synced)

        self.zk.reset()  # refund / cancellation
        membership.write({'state': 'cancelled'})
        membership._gym_gate_revoke()
        self.assertEqual(self.zk.paths(), ['/api/accLevel/deleteLevel', '/api/person/add'])
        self.assertEqual(self._last('/api/accLevel/deleteLevel', 'params')['levelIds'], 'LVL_A')
        person = self._last('/api/person/add')
        self.assertTrue(person['isDisabled'])
        self.assertEqual(person['pin'], pin)
        self.assertNotIn('accLevelIds', person)
        self.assertEqual(self.member.zkbio_targets, 'none')
        self.assertFalse(self.member.zkbio_synced_level_ids)
        self.assertNoPersonDelete()

    def test_15_pt_sale_keeps_the_gym_plan_branches(self):
        gym = self._sell(self.plan_3m, self.branch_a | self.branch_b)
        self.zk.reset()
        self._sell(self.plan_pt, self.branch_c)
        self.assertEqual(self.member.current_membership_id, gym)
        self.assertEqual(gym.allowed_branch_ids, self.branch_a | self.branch_b, "PT branch not copied onto the gym plan")
        self.assertEqual(len(self.zk.find('/api/person/add')), 1)
        self.assertEqual(self._last('/api/accLevel/syncPerson', 'params')['levelIds'], 'LVL_A,LVL_B,LVL_C')
        self.assertFalse(self.zk.find('/api/accLevel/deleteLevel'))
        self.assertEqual(self._last('/api/person/add')['accEndTime'], f'{gym.end_date} 23:59:59')

    def test_15b_pt_sale_keeps_partner_ui_branches_and_handles_later_edit_and_refund(self):
        gym = self._sell(self.plan_3m, self.branch_a | self.branch_b)
        pt = self._sell(self.plan_pt, self.branch_c)
        self.assertEqual(self.member.allowed_branch_ids, self.branch_a | self.branch_b | self.branch_c)

        self.zk.reset()  # tick D on the Contact
        self.member.write({'allowed_branch_ids': [(4, self.branch_d.id)]})
        self.assertEqual(gym.allowed_branch_ids, self.branch_a | self.branch_b | self.branch_d)
        self.assertEqual(pt.allowed_branch_ids, self.branch_c)
        self.assertEqual(self._last('/api/accLevel/syncPerson', 'params')['levelIds'], 'LVL_A,LVL_B,LVL_C,LVL_D')
        self.assertFalse(self.zk.find('/api/accLevel/deleteLevel'))

        self.zk.reset()  # refund the PT
        pt.write({'state': 'cancelled'})
        pt._gym_gate_revoke()
        self.assertEqual(self.member.allowed_branch_ids, self.branch_a | self.branch_b | self.branch_d)
        self.assertEqual(self._last('/api/accLevel/deleteLevel', 'params')['levelIds'], 'LVL_C')
        self.assertEqual(self._last('/api/accLevel/syncPerson', 'params')['levelIds'], 'LVL_A,LVL_B,LVL_D')
        self.assertEqual(self.member.zkbio_synced_level_ids, 'LVL_A,LVL_B,LVL_D')
        self.assertNoPersonDelete()

    def test_15c_secondary_pt_natural_expiry_revokes_its_exclusive_branch(self):
        self._sell(self.plan_3m, self.branch_a | self.branch_b)
        pt = self._sell(self.plan_pt, self.branch_c)
        pt.write({'end_date': fields.Date.context_today(pt) - timedelta(days=1)})
        self.zk.reset()
        self.env['gym.membership']._cron_restore_frozen_memberships()
        self.assertEqual(pt.state, 'expired')
        self.assertEqual(self.member.allowed_branch_ids, self.branch_a | self.branch_b)
        self.assertEqual(self._last('/api/accLevel/deleteLevel', 'params')['levelIds'], 'LVL_C')
        self.assertEqual(self._last('/api/accLevel/syncPerson', 'params')['levelIds'], 'LVL_A,LVL_B')
        self.assertEqual(self.member.zkbio_synced_level_ids, 'LVL_A,LVL_B')

    def test_15d_direct_membership_branch_edit_keeps_other_plan_branches(self):
        gym = self._sell(self.plan_3m, self.branch_a | self.branch_b)
        self._sell(self.plan_pt, self.branch_c)
        self.assertEqual(self.member.allowed_branch_ids, self.branch_a | self.branch_b | self.branch_c)

        self.zk.reset()  # add D directly on the gym membership form -> PT branch C stays on Contact
        gym.write({'allowed_branch_ids': [(4, self.branch_d.id)]})
        self.assertEqual(self.member.allowed_branch_ids,
                         self.branch_a | self.branch_b | self.branch_c | self.branch_d)
        self.assertEqual(self._last('/api/accLevel/syncPerson', 'params')['levelIds'], 'LVL_A,LVL_B,LVL_C,LVL_D')

        self.zk.reset()  # remove B directly on the gym membership form -> B dropped from Contact & ZKBio
        gym.write({'allowed_branch_ids': [(3, self.branch_b.id)]})
        self.assertEqual(self.member.allowed_branch_ids, self.branch_a | self.branch_c | self.branch_d)
        self.assertEqual(self._last('/api/accLevel/deleteLevel', 'params')['levelIds'], 'LVL_B')
        self.assertEqual(self.member.zkbio_synced_level_ids, 'LVL_A,LVL_C,LVL_D')

    def test_16b_branch_removal_with_early_renewal_revokes_from_zkbio(self):
        first = self._sell(self.plan_1m, self.branch_a | self.branch_b)
        renewal = self._sell(self.plan_1m, self.branch_a | self.branch_b, start=first.end_date + timedelta(days=1))
        self.assertEqual(self.member.current_membership_id, renewal)
        self.zk.reset()
        self.member.write({'allowed_branch_ids': [(3, self.branch_b.id)]})
        self.assertEqual(first.allowed_branch_ids, self.branch_a)
        self.assertEqual(renewal.allowed_branch_ids, self.branch_a)
        self.assertEqual(self.member.allowed_branch_ids, self.branch_a)
        self.assertEqual(self._last('/api/accLevel/deleteLevel', 'params')['levelIds'], 'LVL_B')
        self.assertEqual(self.member.zkbio_synced_level_ids, 'LVL_A')

    def test_16_early_renewal_does_not_lock_out(self):
        first = self._sell(self.plan_1m, self.branch_a)
        renewal = self._sell(self.plan_1m, self.branch_a, start=first.end_date + timedelta(days=1))
        self.assertEqual(self.member.current_membership_id, renewal)
        person = self._last('/api/person/add')
        self.assertEqual(person['accStartTime'], f'{first.start_date} 00:00:00')
        self.assertEqual(person['accEndTime'], f'{renewal.end_date} 23:59:59')
        self.assertFalse(person['isDisabled'])

    def test_17_ladies_isolation_of_the_plan_union(self):
        # a lady's Ladies gym plan stays open when she buys PT at a mixed branch
        self._sell(self.plan_3m, self.branch_ladies, partner=self.lady)
        self._sell(self.plan_pt, self.branch_c, partner=self.lady)
        self.assertEqual(self._last('/api/accLevel/syncPerson', 'params')['levelIds'], 'LVL_C,LVL_L')
        # a Ladies branch found on another plan of a man never reaches the gate
        self._sell(self.plan_3m, self.branch_a)
        self.env['gym.membership'].create({
            'partner_id': self.member.id, 'product_id': self.plan_pt.product_variant_id.id,
            'allowed_branch_ids': [(6, 0, self.branch_ladies.ids)],
        })
        self.zk.reset()
        self.Service.push_member_access(self.member)
        self.assertEqual(self._last('/api/accLevel/syncPerson', 'params')['levelIds'], 'LVL_A')

    def test_18_queue_mode_commits_only_after_zkbio_confirms(self):
        self.icp.set_str('dallah_gym_zkbio.push_mode', 'queue')
        Queue = self.env['zkbio.sync.queue']
        self.zk.offline = True
        self._sell(self.plan_3m, self.branch_a)
        item = Queue.search([('partner_id', '=', self.member.id)])
        self.assertEqual((len(item), item.state, item.action_type), (1, 'pending', 'sync'))
        self.assertFalse(self.member.zkbio_targets, "nothing recorded while the call is only queued")
        self.assertFalse(self.member.zkbio_synced_level_ids)

        self.member.write({'allowed_branch_ids': [(4, self.branch_b.id)]})
        self.assertEqual(Queue.search([('partner_id', '=', self.member.id)]), item, "same waiting item refreshed")

        self.Service._cron_process_zkbio_sync()  # server still offline
        self.assertEqual(item.state, 'failed')
        self.assertNotIn(SECRET, item.error_message)
        self.assertFalse(self.member.zkbio_targets)

        self.zk.offline = False
        self.Service._cron_process_zkbio_sync()
        self.assertEqual(item.state, 'done')
        self.assertEqual((self.member.zkbio_targets, self.member.zkbio_synced_level_ids), ('central', 'LVL_A,LVL_B'))
        self.assertTrue(self.member.zkbio_synced)

    def test_18b_stale_queued_sync_after_cancellation_revokes_instead_of_syncing(self):
        self.icp.set_str('dallah_gym_zkbio.push_mode', 'queue')
        self.zk.offline = True
        membership = self._sell(self.plan_3m, self.branch_a)
        self.assertFalse(self.member.zkbio_targets)
        membership.write({'state': 'cancelled'})
        self.zk.offline = False
        self.Service._cron_process_zkbio_sync()
        pin = self.member.zkbio_device_pin
        added = [c for c in self.zk.find('/api/person/add') if c['json'].get('pin') == pin]
        self.assertEqual(len(added), 1)
        self.assertTrue(added[0]['json']['isDisabled'])
        self.assertNotIn('accLevelIds', added[0]['json'])
        self.assertFalse([c for c in self.zk.find('/api/accLevel/syncPerson') if c['params'].get('pin') == pin])
        self.assertFalse(self.member.zkbio_synced)
        self.assertFalse(self.member.zkbio_synced_level_ids)
        self.assertEqual(self.member.zkbio_targets, 'none')

    def test_19_manual_push_button_fires_once_and_preserves_multi_plan(self):
        gym = self._sell(self.plan_3m, self.branch_a | self.branch_b)
        pt = self._sell(self.plan_pt, self.branch_c)
        self.zk.reset()
        self.member.action_push_to_zkbio()
        self.assertEqual(len(self.zk.find('/api/person/add')), 1)
        self.assertEqual(self._last('/api/accLevel/syncPerson', 'params')['levelIds'], 'LVL_A,LVL_B,LVL_C')
        self.assertFalse(self.zk.find('/api/accLevel/deleteLevel'))
        self.assertEqual(gym.allowed_branch_ids, self.branch_a | self.branch_b, "PT branch not merged into the gym plan")
        self.assertEqual(pt.allowed_branch_ids, self.branch_c)


@tagged('post_install', '-at_install')
class TestZkbioPhotoShortcut(ZkbioCommon):

    def test_20_photo_toggle_off_sends_no_photo(self):
        self._sell(self.plan_3m, self.branch_a)
        self.zk.reset()
        self.member.write({'image_1920': png(400, 600)})
        self.assertFalse(self.zk.calls)

    def test_21_photo_toggle_on_resized_and_sent_once(self):
        self.icp.set_bool('dallah_gym_zkbio.sync_member_photo', True)
        self._sell(self.plan_3m, self.branch_a)
        self.assertFalse(self.zk.find('/api/person/updatePersonnelPhoto'), "no photo yet")
        pin = self.member.zkbio_device_pin

        self.zk.reset()
        self.member.write({'image_1920': png(800, 1200)})
        photo = self._last('/api/person/updatePersonnelPhoto')
        self.assertEqual(photo['pin'], pin)
        image = Image.open(io.BytesIO(base64.b64decode(photo['personPhoto'])))
        self.assertEqual(image.format, 'JPEG')
        self.assertLessEqual(image.height, 500)
        self.assertEqual(self.member.zkbio_photo_hash, hashlib.sha256(bytes(self.member.image_1920)).hexdigest())

        self.zk.reset()  # branch change: the photo is not uploaded again
        self.member.write({'allowed_branch_ids': [(4, self.branch_b.id)]})
        self.assertTrue(self.zk.find('/api/accLevel/syncPerson'))
        self.assertFalse(self.zk.find('/api/person/updatePersonnelPhoto'))

        self.zk.reset()  # same photo saved again: nothing to send
        self.member.write({'image_1920': self.member.image_1920})
        self.assertFalse(self.zk.calls)

        self.zk.reset()  # new photo
        self.member.write({'image_1920': png(300, 300, (10, 10, 10))})
        self.assertEqual(len(self.zk.find('/api/person/updatePersonnelPhoto')), 1)

    def test_22_rejected_photo_keeps_gate_access_and_retries(self):
        self.icp.set_bool('dallah_gym_zkbio.sync_member_photo', True)
        self._sell(self.plan_3m, self.branch_a)
        self.zk.routes['/api/person/updatePersonnelPhoto'] = lambda *args: FakeResponse(
            body={'code': -1, 'message': 'no face detected'})
        self.member.write({'image_1920': png(400, 600)})
        self.assertTrue(self.member.zkbio_synced, "gate access itself is synced")
        self.assertFalse(self.member.zkbio_photo_hash)
        item = self.env['zkbio.sync.queue'].search([('partner_id', '=', self.member.id)])
        self.assertIn('no face detected', item.error_message)

    def test_23_staff_photo(self):
        self.icp.set_bool('dallah_gym_zkbio.sync_member_photo', True)
        self.icp.set_str('dallah_gym_zkbio.staff_dept_code', 'STAFF')
        employee = self.env['hr.employee'].create({
            'name': 'Gate Staff Test', 'zkbio_gate_access': True, 'barcode': 'EMP-100045',
            'allowed_branch_ids': [(6, 0, self.branch_a.ids)]})
        person = self._last('/api/person/add')
        self.assertEqual((person['pin'], person['deptCode'], person['cardNo']),
                         (employee.zkbio_pin, 'STAFF', '100045'))
        self.assertNotIn('accEndTime', person, "staff have no expiry")
        self.zk.reset()
        employee.write({'barcode': '200099'})
        self.assertEqual(self._last('/api/person/add')['cardNo'], '200099')
        self.zk.reset()
        employee.write({'image_1920': png(600, 900)})
        self.assertEqual(self._last('/api/person/updatePersonnelPhoto')['pin'], employee.zkbio_pin)


@tagged('post_install', '-at_install')
class TestZkbioScans(ZkbioCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        device = cls.env['zkbio.device'].create({
            'name': 'BBM', 'zkbio_id': 'DEV-BBM', 'serial_number': 'CQUG230760472', 'source': 'zkbio'})
        cls.branch_a.zkbio_gate_device_ids = device

    def test_30_import_camel_and_snake_case_scans(self):
        pin = self.member.zkbio_device_pin
        alnum = re.sub(r'[^0-9A-Za-z]', '', self.member.member_id_code)
        scans = [
            {'id': 'TX-1', 'pin': pin, 'eventTime': '2026-12-06 08:00:00', 'devSn': 'CQUG230760472',
             'devAlias': 'BBM', 'doorName': 'BBM-1', 'verifyModeName': 'Face', 'eventNo': 0,
             'eventName': 'Normal Verify Open'},
            {'logId': 'TX-2', 'pin': pin, 'eventTime': '2026-12-06 09:00:00', 'devAlias': 'BBM',
             'verifyModeName': 'Palm', 'eventNo': 29, 'eventName': 'Personnel Expired'},
            {'transaction_id': 'TX-3', 'pin': self.member.member_id_code, 'event_time': '2026-12-06 10:00:00',
             'device_sn': 'CQUG230760472', 'door_name': 'BBM-1', 'verify_mode': 'Card', 'result': 'granted'},
            {'id': 'TX-4', 'pin': alnum, 'eventTime': '2026-12-06 11:00:00', 'eventName': 'Normal Verify Open'},
            {'id': 'TX-5', 'pin': '424242', 'eventTime': '2026-12-06 12:00:00', 'eventName': 'Unregistered Personnel'},
        ]
        created = self.Service.import_scans(scans)
        self.assertEqual(len(created), 5)
        by_id = {checkin.external_id: checkin for checkin in created}
        first = by_id['TX-1']
        self.assertEqual((first.partner_id, first.branch_id), (self.member, self.branch_a))
        self.assertEqual((first.device_identifier, first.verification_mode, first.access_result),
                         ('BBM-1', 'Face', 'granted'))
        self.assertEqual((by_id['TX-2'].access_result, by_id['TX-2'].branch_id), ('denied', self.branch_a))
        self.assertEqual((by_id['TX-3'].partner_id, by_id['TX-3'].access_result), (self.member, 'granted'))
        self.assertEqual(by_id['TX-4'].partner_id, self.member)
        self.assertFalse(by_id['TX-5'].partner_id)
        self.assertEqual(by_id['TX-5'].access_result, 'denied')
        self.assertFalse(self.Service.import_scans(scans), "already imported")

    def test_31_transaction_polling_with_watermark(self):
        pin = self.member.zkbio_device_pin
        self.zk.routes['/api/v2/transaction/list'] = lambda method, path, body, params: FakeResponse(body={
            'code': 0, 'data': [{'id': 'POLL-1', 'pin': pin, 'eventTime': '2026-12-06 08:00:00', 'eventNo': 0}]
            if params['pageNo'] == 1 else []})
        created = self.Service.fetch_realtime_gate_transactions()
        self.assertEqual(created.external_id, 'POLL-1')
        params = self._last('/api/v2/transaction/list', 'params')
        self.assertEqual((params['pageNo'], params['pageSize'], params['access_token']), (1, 100, SECRET))
        mark = self.icp.get_str(TX_WATERMARK)
        self.assertTrue(mark)

        self.zk.reset()
        self.Service.fetch_realtime_gate_transactions()
        expected = pytz.utc.localize(fields.Datetime.to_datetime(mark) - timedelta(minutes=2)).astimezone(
            self.Service._tz()).strftime('%Y-%m-%d %H:%M:%S')
        self.assertEqual(self._last('/api/v2/transaction/list', 'params')['startDate'], expected)

        self.icp.set_str(TX_WATERMARK, '2026-01-01 00:00:00')
        self.zk.offline = True
        self.Service.fetch_realtime_gate_transactions()
        self.assertEqual(self.icp.get_str(TX_WATERMARK), '2026-01-01 00:00:00', "a failed poll keeps the watermark")


@tagged('post_install', '-at_install')
class TestZkbioWebhook(HttpCase):

    def test_40_webhook_accepts_camel_and_snake_case(self):
        self.env['ir.config_parameter'].sudo().set_str('dallah_gym_zkbio.webhook_secret', 'hook-token')
        member = self.env['res.partner'].create({'name': 'Webhook Member', 'is_gym_member': True})
        headers = {'X-ZKBio-Token': 'hook-token', 'Content-Type': 'application/json'}
        camel = {'data': [{'logId': 'WH-1', 'pin': member.zkbio_device_pin, 'eventTime': '2026-12-06 07:30:00',
                           'devAlias': 'BBM', 'verifyModeName': 'Face', 'eventNo': 0}]}
        response = self.url_open('/zkbio/webhook/event', data=json.dumps(camel), headers=headers)
        self.assertEqual(response.json(), {'status': 'ok', 'imported': 1})
        snake = {'transaction_id': 'WH-2', 'pin': member.member_id_code, 'event_time': '2026-12-06 07:40:00',
                 'device_name': 'BBM', 'verify_mode': 'Palm', 'result': 'granted'}
        response = self.url_open('/zkbio/webhook/event', data=json.dumps(snake), headers=headers)
        self.assertEqual(response.json(), {'status': 'ok', 'imported': 1})
        checkins = self.env['gym.member.checkin'].search([('external_id', 'in', ('WH-1', 'WH-2'))])
        self.assertEqual(checkins.partner_id, member)
        self.assertEqual(set(checkins.mapped('access_result')), {'granted'})
        response = self.url_open('/zkbio/webhook/event', data=json.dumps(snake),
                                 headers=dict(headers, **{'X-ZKBio-Token': 'wrong'}))
        self.assertEqual(response.status_code, 401)
