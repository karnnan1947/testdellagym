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

    def test_04_coach_overview_matrix_hour_keys(self):
        from datetime import timedelta
        branch = self.env['res.branch'].create({'name': 'Matrix Branch', 'code': 'MXB', 'allowed_gender': 'male'})
        coach = self.env['hr.employee'].create({
            'name': 'Matrix Coach',
            'is_coach': True,
            'allowed_branch_ids': [(6, 0, [branch.id])],
        })
        for dow in range(7):
            self.env['hr.employee.coach.shift'].create({
                'employee_id': coach.id,
                'branch_id': branch.id,
                'day_of_week': str(dow),
                'shift_type': 'morning',
                'start_hour': 6.0,
                'end_hour': 10.0,
            })
        target_day = fields.Date.context_today(coach) + timedelta(days=1)
        Service = self.env['gym.membership.service']
        overview = Service.get_branch_coaches_overview(branch.id, str(target_day), 1, str(target_day), 1.0)
        row = next((c for c in overview['coaches'] if c['id'] == coach.id), None)
        self.assertTrue(row)
        self.assertEqual(row['slots'].get('6'), 'free')
        self.assertNotIn('6.0', row['slots'])
        self.assertGreater(row['free_count'], 0)

        member = self.env['res.partner'].create({'name': 'Booked Guy', 'gender': 'male'})
        self.env['gym.pt.session'].create({
            'partner_id': member.id,
            'coach_id': coach.id,
            'branch_id': branch.id,
            'session_date': target_day,
            'start_hour': 6.0,
            'end_hour': 7.0,
            'state': 'scheduled',
        })
        overview_after = Service.get_branch_coaches_overview(branch.id, str(target_day), 1, str(target_day), 1.0)
        row_after = next((c for c in overview_after['coaches'] if c['id'] == coach.id), None)
        self.assertEqual(row_after['slots'].get('6'), 'booked')
        self.assertEqual(row_after['slots'].get('7'), 'free')

    def _setup_pos_refund_env(self, gym_refund_cancel=False, gym_pro_rata=False):
        branch = self.env['res.branch'].create({'name': 'Refund Branch', 'code': 'RFB', 'allowed_gender': 'male'})
        cash_journal = self.env['account.journal'].create({
            'name': f'Cash RFB {branch.id}', 'type': 'cash', 'code': f'RF{branch.id % 1000:03d}',
        })
        cash_pm = self.env['pos.payment.method'].create({
            'name': f'Cash RFB {branch.id}', 'journal_id': cash_journal.id, 'type': 'cash',
        })
        config = self.env['pos.config'].create({
            'name': f'Refund Counter {branch.id}',
            'gym_branch_id': branch.id,
            'payment_method_ids': [(6, 0, [cash_pm.id])],
            'gym_refund_cancel_membership': gym_refund_cancel,
            'gym_pro_rata_refund': gym_pro_rata,
        })
        session = self.env['pos.session'].create({'user_id': self.env.uid, 'config_id': config.id})
        coach = self.env['hr.employee'].create({
            'name': f'Refund Coach {branch.id}',
            'is_coach': True,
            'allowed_branch_ids': [(6, 0, [branch.id])],
        })
        for dow in range(7):
            self.env['hr.employee.coach.shift'].create({
                'employee_id': coach.id, 'branch_id': branch.id,
                'day_of_week': str(dow), 'shift_type': 'morning',
                'start_hour': 8.0, 'end_hour': 12.0,
            })
        pt_plan = self.env['product.template'].create({
            'name': 'POS Refund PT 2 Weeks',
            'type': 'service',
            'list_price': 1400.0,
            'available_in_pos': True,
            'is_gym_membership': True,
            'membership_type': 'pt',
            'membership_duration_val': 2,
            'membership_duration_unit': 'weeks',
            'pt_total_sessions': 5,
            'pt_session_duration': 1.0,
            'taxes_id': [(6, 0, [])],
        })
        cafe_item = self.env['product.template'].create({
            'name': 'POS Water Bottle',
            'type': 'consu',
            'list_price': 10.0,
            'available_in_pos': True,
            'is_gym_membership': False,
            'taxes_id': [(6, 0, [])],
        })
        member = self.env['res.partner'].create({'name': f'Refund Member {branch.id}', 'gender': 'male'})
        return branch, config, session, coach, pt_plan, cafe_item, member

    def _create_paid_pos_order(self, session, branch, member, line_specs):
        total = sum(s['price_subtotal_incl'] for s in line_specs)
        order = self.env['pos.order'].create({
            'session_id': session.id,
            'partner_id': member.id,
            'gym_branch_id': branch.id,
            'amount_tax': 0.0,
            'amount_total': total,
            'amount_paid': total,
            'amount_return': 0.0,
            'state': 'paid',
            'lines': [(0, 0, spec) for spec in line_specs],
        })
        order._finalize_gym_memberships()
        order._cancel_gym_memberships_from_refund()
        return order

    def test_05_pos_refund_config_defaults_and_coupling(self):
        branch = self.env['res.branch'].create({'name': 'Cfg Toggle Branch', 'code': 'CTB'})
        cfg = self.env['pos.config'].create({'name': 'Toggle Counter', 'gym_branch_id': branch.id})
        self.assertFalse(cfg.gym_refund_cancel_membership)
        self.assertFalse(cfg.gym_pro_rata_refund)

        cfg.write({'gym_pro_rata_refund': True})
        self.assertTrue(cfg.gym_refund_cancel_membership, 'Enabling pro-rata must also enable cancel/slot release')
        self.assertTrue(cfg.gym_pro_rata_refund)

        cfg.write({'gym_refund_cancel_membership': False})
        self.assertFalse(cfg.gym_refund_cancel_membership)
        self.assertFalse(cfg.gym_pro_rata_refund, 'Disabling cancel/slot release must also disable pro-rata')

    def test_06_pos_refund_disabled_does_not_cancel_membership_or_slots(self):
        from datetime import timedelta
        branch, _cfg, session, coach, pt_plan, _cafe, member = self._setup_pos_refund_env(False, False)
        today = fields.Date.context_today(member)
        start = today + timedelta(days=1)
        end = self.env['gym.membership.service'].compute_end_date(pt_plan.product_variant_id, start)
        sale = self._create_paid_pos_order(session, branch, member, [{
            'product_id': pt_plan.product_variant_id.id,
            'qty': 1, 'price_unit': 1400.0, 'price_subtotal': 1400.0, 'price_subtotal_incl': 1400.0,
            'membership_start_date': start, 'membership_end_date': end,
            'coach_id': coach.id, 'pt_slot_hour': 9.0,
        }])
        orig_line = sale.lines[0]
        ms = self.env['gym.membership'].search([('pos_order_line_id', '=', orig_line.id)], limit=1)
        self.assertEqual(ms.state, 'active')
        self.assertEqual(len(ms.pt_session_ids.filtered(lambda s: s.state == 'scheduled')), 5)

        refund = self._create_paid_pos_order(session, branch, member, [{
            'product_id': pt_plan.product_variant_id.id,
            'qty': -1, 'price_unit': 1400.0, 'price_subtotal': -1400.0, 'price_subtotal_incl': -1400.0,
            'refunded_orderline_id': orig_line.id,
        }])
        self.assertFalse(refund.gym_refund_finalized)
        self.assertEqual(ms.state, 'active', 'Both toggles off: membership stays untouched')
        self.assertEqual(len(ms.pt_session_ids.filtered(lambda s: s.state == 'scheduled')), 5)

    def test_07_pos_normal_refund_cancels_membership_and_releases_slots_only_for_memberships(self):
        from datetime import timedelta
        branch, _cfg, session, coach, pt_plan, cafe_item, member = self._setup_pos_refund_env(True, False)
        today = fields.Date.context_today(member)
        start = today + timedelta(days=1)
        end = self.env['gym.membership.service'].compute_end_date(pt_plan.product_variant_id, start)
        sale = self._create_paid_pos_order(session, branch, member, [
            {
                'product_id': pt_plan.product_variant_id.id,
                'qty': 1, 'price_unit': 1400.0, 'price_subtotal': 1400.0, 'price_subtotal_incl': 1400.0,
                'membership_start_date': start, 'membership_end_date': end,
                'coach_id': coach.id, 'pt_slot_hour': 9.0,
            },
            {
                'product_id': cafe_item.product_variant_id.id,
                'qty': 1, 'price_unit': 10.0, 'price_subtotal': 10.0, 'price_subtotal_incl': 10.0,
            },
        ])
        pt_line = sale.lines.filtered(lambda l: l.product_id.is_gym_membership)
        cafe_line = sale.lines.filtered(lambda l: not l.product_id.is_gym_membership)
        ms = self.env['gym.membership'].search([('pos_order_line_id', '=', pt_line.id)], limit=1)
        Service = self.env['gym.membership.service']

        # Before refund: 9 AM slot is booked
        slots_before = Service.get_branch_coach_slots(branch.id, coach.id, start, 5, end, 1.0)
        slot_9_before = next(s for s in slots_before['morning'] if s['hour'] == 9.0)
        self.assertTrue(slot_9_before['booked'])

        # Refunding ONLY the café product must NOT touch the membership or PT slots
        self._create_paid_pos_order(session, branch, member, [{
            'product_id': cafe_item.product_variant_id.id,
            'qty': -1, 'price_unit': 10.0, 'price_subtotal': -10.0, 'price_subtotal_incl': -10.0,
            'refunded_orderline_id': cafe_line.id,
        }])
        self.assertEqual(ms.state, 'active')
        self.assertEqual(len(ms.pt_session_ids.filtered(lambda s: s.state == 'scheduled')), 5)

        # Refunding the PT membership cancels it and immediately releases all 5 coach slots
        refund = self._create_paid_pos_order(session, branch, member, [{
            'product_id': pt_plan.product_variant_id.id,
            'qty': -1, 'price_unit': 1400.0, 'price_subtotal': -1400.0, 'price_subtotal_incl': -1400.0,
            'refunded_orderline_id': pt_line.id,
        }])
        self.assertTrue(refund.gym_refund_finalized)
        self.assertEqual(ms.state, 'cancelled')
        self.assertEqual(len(ms.pt_session_ids.filtered(lambda s: s.state == 'scheduled')), 0)
        self.assertEqual(len(ms.pt_session_ids.filtered(lambda s: s.state == 'cancelled')), 5)

        slots_after = Service.get_branch_coach_slots(branch.id, coach.id, start, 5, end, 1.0)
        slot_9_after = next(s for s in slots_after['morning'] if s['hour'] == 9.0)
        self.assertFalse(slot_9_after['booked'], 'Coach slot must be free again immediately after POS refund')

    def test_08_pos_pro_rata_preview_blocking_and_cancellation(self):
        from datetime import timedelta
        branch, _cfg, session, coach, pt_plan, cafe_item, member = self._setup_pos_refund_env(True, True)
        today = fields.Date.context_today(member)
        # 14-day plan (100 QAR/day): started 4 days ago -> 5 days consumed, 9 unused -> 900.00 refund
        start = today - timedelta(days=4)
        end = self.env['gym.membership.service'].compute_end_date(pt_plan.product_variant_id, start)
        sale = self._create_paid_pos_order(session, branch, member, [
            {
                'product_id': pt_plan.product_variant_id.id,
                'qty': 1, 'price_unit': 1400.0, 'price_subtotal': 1400.0, 'price_subtotal_incl': 1400.0,
                'membership_start_date': start, 'membership_end_date': end,
                'coach_id': coach.id, 'pt_slot_hour': 10.0,
            },
            {
                'product_id': cafe_item.product_variant_id.id,
                'qty': 1, 'price_unit': 10.0, 'price_subtotal': 10.0, 'price_subtotal_incl': 10.0,
            },
        ])
        pt_line = sale.lines.filtered(lambda l: l.product_id.is_gym_membership)
        cafe_line = sale.lines.filtered(lambda l: not l.product_id.is_gym_membership)
        ms = self.env['gym.membership'].search([('pos_order_line_id', '=', pt_line.id)], limit=1)

        preview = self.env['pos.order'].get_gym_pos_refund_preview([
            {'orig_line_id': pt_line.id, 'qty': 1},
            {'orig_line_id': cafe_line.id, 'qty': 1},
        ], cancellation_date=today)
        self.assertNotIn('error', preview)
        self.assertNotIn(str(cafe_line.id), preview['lines'], 'Non-membership items must not be pro-rated')
        pt_info = preview['lines'][str(pt_line.id)]
        self.assertEqual(pt_info['total_plan_days'], 14)
        self.assertEqual(pt_info['days_consumed'], 5)
        self.assertEqual(pt_info['days_unused'], 9)
        self.assertAlmostEqual(pt_info['price_unit'], 900.0, places=2)

        # 0 unused days left -> must block cleanly
        blocked = self.env['pos.order'].get_gym_pos_refund_preview(
            [{'orig_line_id': pt_line.id, 'qty': 1}],
            cancellation_date=end,
        )
        self.assertIn('error', blocked)
        self.assertIn('0 unused days', blocked['error'])

        # Validate pro-rata POS refund -> cancels membership & future slots (>= today), keeps past slots
        refund = self._create_paid_pos_order(session, branch, member, [{
            'product_id': pt_plan.product_variant_id.id,
            'qty': -1,
            'price_unit': pt_info['price_unit'],
            'price_subtotal': -pt_info['price_unit'],
            'price_subtotal_incl': -pt_info['price_unit'],
            'customer_note': pt_info['note'],
            'refunded_orderline_id': pt_line.id,
        }])
        self.assertEqual(ms.state, 'cancelled')
        self.assertEqual(len(ms.pt_session_ids.filtered(lambda s: s.state == 'scheduled' and s.session_date >= today)), 0)
        # Re-checking preview on already-cancelled membership must block
        again = self.env['pos.order'].get_gym_pos_refund_preview([{'orig_line_id': pt_line.id, 'qty': 1}])
        self.assertIn('error', again)
        self.assertIn('already cancelled', again['error'])
        # Receipt line notes include the pro-rata breakdown note
        receipt_lines = refund._gym_receipt_lines()
        self.assertTrue(any('Pro-rata refund' in n for n in receipt_lines[0]['notes']))

    def test_09_pos_refund_invoice_inherits_branch_analytic_distribution(self):
        from datetime import timedelta
        branch, _cfg, session, coach, pt_plan, _cafe, member = self._setup_pos_refund_env(True, True)
        plan = self.env['account.analytic.plan'].create({'name': 'POS Branch Plan'})
        branch_analytic = self.env['account.analytic.account'].create({
            'name': 'POS Refund Branch Analytic',
            'plan_id': plan.id,
        })
        branch.analytic_account_id = branch_analytic
        today = fields.Date.context_today(member)
        start = today + timedelta(days=1)
        end = self.env['gym.membership.service'].compute_end_date(pt_plan.product_variant_id, start)
        sale = self._create_paid_pos_order(session, branch, member, [{
            'product_id': pt_plan.product_variant_id.id,
            'qty': 1, 'price_unit': 1400.0, 'price_subtotal': 1400.0, 'price_subtotal_incl': 1400.0,
            'membership_start_date': start, 'membership_end_date': end,
            'coach_id': coach.id, 'pt_slot_hour': 11.0,
        }])
        sale.action_pos_order_invoice()
        sale_inv_line = sale.account_move.invoice_line_ids.filtered(lambda l: l.display_type == 'product')[:1]
        self.assertEqual(sale_inv_line.analytic_distribution, {str(branch_analytic.id): 100})

        orig_line = sale.lines[0]
        refund = self._create_paid_pos_order(session, branch, member, [{
            'product_id': pt_plan.product_variant_id.id,
            'qty': -1, 'price_unit': 1400.0, 'price_subtotal': -1400.0, 'price_subtotal_incl': -1400.0,
            'refunded_orderline_id': orig_line.id,
        }])
        refund.action_pos_order_invoice()
        refund_inv_line = refund.account_move.invoice_line_ids.filtered(lambda l: l.display_type == 'product')[:1]
        self.assertEqual(
            refund_inv_line.analytic_distribution,
            {str(branch_analytic.id): 100},
            'POS refund credit note line must carry the branch analytic distribution',
        )
