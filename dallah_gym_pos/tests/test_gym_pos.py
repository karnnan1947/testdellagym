from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestGymPosRules(TransactionCase):

    def test_01_no_dot_matrix_fields_and_a4_receipt_intact(self):
        self.assertNotIn('use_dot_matrix_receipt', self.env['pos.config']._fields)
        self.assertNotIn('pos_use_dot_matrix_receipt', self.env['res.config.settings']._fields)
        report = self.env.ref('dallah_gym_pos.action_report_gym_receipt', raise_if_not_found=False)
        self.assertTrue(report)
        self.assertEqual(report.report_name, 'dallah_gym_pos.report_gym_receipt')

    def test_02_pos_order_creates_membership_with_freeze_quota_and_deferred_dates(self):
        branch = self.env['res.branch'].create({'name': 'POS Test Branch', 'code': 'PTB'})
        cash_journal = self.env['account.journal'].create({'name': 'Cash PTB', 'type': 'cash', 'code': 'CPTB'})
        cash_pm = self.env['pos.payment.method'].create({'name': 'Cash PTB', 'journal_id': cash_journal.id, 'type': 'cash'})
        config = self.env['pos.config'].create({
            'name': 'POS Test Counter',
            'gym_branch_id': branch.id,
            'payment_method_ids': [(6, 0, [cash_pm.id])],
        })
        session = self.env['pos.session'].create({'user_id': self.env.uid, 'config_id': config.id})
        partner = self.env['res.partner'].create({'name': 'POS Buyer', 'gender': 'male'})
        plan = self.env['product.template'].create({
            'name': 'POS Gym 3 Months',
            'type': 'service',
            'list_price': 900,
            'available_in_pos': True,
            'is_gym_membership': True,
            'membership_type': 'gym',
            'membership_duration_val': 3,
            'membership_duration_unit': 'months',
            'taxes_id': [(6, 0, [])],
        })
        today = fields.Date.context_today(partner)
        end = self.env['gym.membership.service'].compute_end_date(plan.product_variant_id, today)
        order = self.env['pos.order'].create({
            'session_id': session.id,
            'partner_id': partner.id,
            'gym_branch_id': branch.id,
            'amount_tax': 0.0,
            'amount_total': 900.0,
            'amount_paid': 900.0,
            'amount_return': 0.0,
            'state': 'paid',
            'lines': [(0, 0, {
                'product_id': plan.product_variant_id.id,
                'qty': 1,
                'price_unit': 900.0,
                'price_subtotal': 900.0,
                'price_subtotal_incl': 900.0,
                'membership_start_date': today,
                'membership_end_date': end,
            })],
        })
        order._finalize_gym_memberships()
        self.assertTrue(order.gym_membership_finalized)
        ms = self.env['gym.membership'].search([('partner_id', '=', partner.id)], limit=1)
        self.assertTrue(ms)
        self.assertTrue(ms.allow_freeze)
        self.assertEqual(ms.max_freeze_days, 15)
        self.assertEqual(ms.remaining_freeze_days, 15)
        self.assertTrue(ms.can_freeze)

    def test_03_branch_allowed_gender_and_pos_counter_defaults_and_isolation(self):
        men_b = self.env['res.branch'].create({'name': 'Men Branch Test', 'code': 'MBT', 'allowed_gender': 'male'})
        ladies_b = self.env['res.branch'].create({'name': 'Ladies Branch Test', 'code': 'LBT', 'allowed_gender': 'female'})
        tkw_b = self.env['res.branch'].create({'name': 'Taekwondo Test', 'code': 'TKT', 'allowed_gender': 'all'})
        self.assertTrue(ladies_b.is_ladies_branch)
        self.assertFalse(men_b.is_ladies_branch)

        cat = self.env['pos.category'].create({'name': 'Branch Specific Plans'})
        cfg_men = self.env['pos.config'].create({
            'name': 'Men Desk',
            'gym_branch_id': men_b.id,
            'iface_available_categ_ids': [(6, 0, [cat.id])],
        })
        cfg_ladies = self.env['pos.config'].create({
            'name': 'Ladies Desk',
            'gym_branch_id': ladies_b.id,
        })
        self.assertTrue(cfg_men.module_pos_hr)
        self.assertTrue(cfg_men.restrict_price_control)
        self.assertTrue(cfg_men.manual_discount)
        self.assertTrue(cfg_men.limit_categories)

        man = self.env['res.partner'].create({'name': 'Male Member', 'gender': 'male'})
        lady = self.env['res.partner'].create({'name': 'Female Member', 'gender': 'female'})

        with self.assertRaises(ValidationError):
            man.write({'allowed_branch_ids': [(6, 0, [ladies_b.id])]})
        with self.assertRaises(ValidationError):
            lady.write({'allowed_branch_ids': [(6, 0, [men_b.id])]})
        man.write({'allowed_branch_ids': [(6, 0, [men_b.id, tkw_b.id])]})
        lady.write({'allowed_branch_ids': [(6, 0, [ladies_b.id, tkw_b.id])]})

        Service = self.env['gym.membership.service']
        with self.assertRaises(ValidationError):
            Service.assert_member_gender_allowed(lady, men_b)
        with self.assertRaises(ValidationError):
            Service.assert_member_gender_allowed(man, ladies_b)
        self.assertTrue(Service.assert_member_gender_allowed(man, men_b))
        self.assertTrue(Service.assert_member_gender_allowed(lady, ladies_b))
        self.assertTrue(Service.assert_member_gender_allowed(lady, tkw_b))

        g_cashier = self.env.ref('dallah_gym_core.group_gym_cashier')
        g_pos_user = self.env.ref('point_of_sale.group_pos_user')
        cashier_user = self.env['res.users'].create({
            'name': 'Men Branch User',
            'login': 'men_branch_user_test',
            'group_ids': [(6, 0, [g_pos_user.id, g_cashier.id])],
            'gym_branch_ids': [(6, 0, [men_b.id])],
        })
        visible_cfgs = self.env['pos.config'].with_user(cashier_user).search([('id', 'in', [cfg_men.id, cfg_ladies.id])])
        self.assertEqual(visible_cfgs, cfg_men)
