from datetime import date

from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPtReceptionBoard(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Branch = cls.env['res.branch']
        cls.branch_a = Branch.create({'name': 'Board Branch A', 'code': 'BBA'})
        cls.branch_b = Branch.create({'name': 'Board Branch B', 'code': 'BBB'})
        cls.branch_c = Branch.create({
            'name': 'Board Ladies C', 'code': 'BLC', 'allowed_gender': 'female',
        })
        cls.member = cls.env['res.partner'].create({
            'name': 'Board Member', 'is_gym_member': True, 'gender': 'male',
        })
        # 2026-12-07 is a Monday (weekday = 0)
        cls.monday = date(2026, 12, 7)
        cls.coach_split = cls.env['hr.employee'].create({
            'name': 'Coach Split',
            'is_coach': True,
            'allowed_branch_ids': [(6, 0, [cls.branch_a.id, cls.branch_b.id])],
            'coach_shift_ids': [
                (0, 0, {
                    'day_of_week': '0', 'shift_type': 'morning',
                    'branch_id': cls.branch_a.id, 'start_hour': 8.0, 'end_hour': 11.0,
                }),
                (0, 0, {
                    'day_of_week': '0', 'shift_type': 'evening',
                    'branch_id': cls.branch_b.id, 'start_hour': 16.0, 'end_hour': 19.0,
                }),
            ],
        })
        cls.coach_ladies = cls.env['hr.employee'].create({
            'name': 'Coach Ladies',
            'is_coach': True,
            'allowed_branch_ids': [(6, 0, [cls.branch_c.id])],
            'coach_shift_ids': [
                (0, 0, {
                    'day_of_week': '0', 'shift_type': 'morning',
                    'branch_id': cls.branch_c.id, 'start_hour': 9.0, 'end_hour': 11.0,
                }),
            ],
        })
        cls.session_a = cls.env['gym.pt.session'].create({
            'partner_id': cls.member.id,
            'coach_id': cls.coach_split.id,
            'branch_id': cls.branch_a.id,
            'session_date': cls.monday,
            'start_hour': 9.0,
            'end_hour': 10.0,
        })

    def test_01_all_branches_default_and_explicit(self):
        Session = self.env['gym.pt.session']
        data = Session.get_reception_board_data(False, str(self.monday))
        self.assertTrue(data['is_all_branches'])
        self.assertTrue(data['allow_all_branches'])
        self.assertEqual(data['branch_id'], 'all')

        morning_rows = data['grid']['morning']
        keys = [r['row_key'] for r in morning_rows]
        self.assertEqual(len(keys), len(set(keys)), 'Split-branch coach rows must have unique row_key')
        self.assertIn(f'{self.branch_a.id}-{self.coach_split.id}', keys)
        self.assertIn(f'{self.branch_b.id}-{self.coach_split.id}', keys)
        self.assertIn(f'{self.branch_c.id}-{self.coach_ladies.id}', keys)

        row_a = next(r for r in morning_rows if r['row_key'] == f'{self.branch_a.id}-{self.coach_split.id}')
        cell_9 = next(c for c in row_a['cells'] if c['hour'] == 9.0)
        self.assertEqual(cell_9['session_id'], self.session_a.id)
        self.assertEqual(cell_9['member'], 'Board Member')
        cell_8 = next(c for c in row_a['cells'] if c['hour'] == 8.0)
        self.assertTrue(cell_8['available'])

        # Explicit 'all' matches default for Manager
        explicit = Session.get_reception_board_data('all', str(self.monday))
        self.assertTrue(explicit['is_all_branches'])
        self.assertEqual(explicit['branch_id'], 'all')
        self.assertEqual(explicit['kpi']['total_today'], data['kpi']['total_today'])

    def test_02_single_branch_filter_and_quick_book(self):
        Session = self.env['gym.pt.session']
        data = Session.get_reception_board_data(self.branch_b.id, str(self.monday))
        self.assertFalse(data['is_all_branches'])
        self.assertEqual(data['branch_id'], self.branch_b.id)
        self.assertEqual([r['coach_id'] for r in data['grid']['evening']], [self.coach_split.id])
        self.assertEqual(data['kpi']['total_today'], 0)

        row_b = data['grid']['evening'][0]
        new_id = Session.quick_book(self.member.id, row_b['coach_id'], row_b['branch_id'], str(self.monday), 16.0)
        created = Session.browse(new_id)
        self.assertEqual(created.branch_id, self.branch_b)
        self.assertEqual(created.start_hour, 16.0)

    def test_03_single_branch_cashier_scoped(self):
        cashier = self.env['res.users'].create({
            'name': 'Board Cashier A',
            'login': 'board_cashier_a@example.com',
            'group_ids': [(6, 0, [self.env.ref('dallah_gym_core.group_gym_cashier').id])],
            'gym_branch_ids': [(6, 0, [self.branch_a.id])],
        })
        data = self.env['gym.pt.session'].with_user(cashier).get_reception_board_data(False, str(self.monday))
        self.assertFalse(data['is_all_branches'])
        self.assertFalse(data['allow_all_branches'])
        self.assertEqual(data['branch_id'], self.branch_a.id)
        self.assertEqual([b['id'] for b in data['branches']], [self.branch_a.id])
        self.assertEqual([r['branch_id'] for r in data['grid']['morning']], [self.branch_a.id])
