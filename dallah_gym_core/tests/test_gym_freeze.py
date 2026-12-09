from datetime import timedelta

from odoo import fields
from odoo.exceptions import UserError, ValidationError
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestGymFreezeRules(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.branch = cls.env['res.branch'].create({
            'name': 'Test Men Branch',
            'code': 'TST',
        })
        cls.member = cls.env['res.partner'].create({
            'name': 'Test Member',
            'is_gym_member': True,
            'gender': 'male',
        })
        Tmpl = cls.env['product.template']
        cls.plan_1w = Tmpl.create({
            'name': 'Test Gym 1 Week',
            'type': 'service',
            'list_price': 150,
            'is_gym_membership': True,
            'membership_type': 'gym',
            'membership_duration_val': 1,
            'membership_duration_unit': 'weeks',
        })
        cls.plan_1m = Tmpl.create({
            'name': 'Test Gym 1 Month',
            'type': 'service',
            'list_price': 350,
            'is_gym_membership': True,
            'membership_type': 'gym',
            'membership_duration_val': 1,
            'membership_duration_unit': 'months',
        })
        cls.plan_2m = Tmpl.create({
            'name': 'Test Gym 2 Months',
            'type': 'service',
            'list_price': 650,
            'is_gym_membership': True,
            'membership_type': 'gym',
            'membership_duration_val': 2,
            'membership_duration_unit': 'months',
        })
        cls.plan_3m = Tmpl.create({
            'name': 'Test Gym 3 Months',
            'type': 'service',
            'list_price': 900,
            'is_gym_membership': True,
            'membership_type': 'gym',
            'membership_duration_val': 3,
            'membership_duration_unit': 'months',
        })
        cls.plan_6m = Tmpl.create({
            'name': 'Test Gym 6 Months',
            'type': 'service',
            'list_price': 1600,
            'is_gym_membership': True,
            'membership_type': 'gym',
            'membership_duration_val': 6,
            'membership_duration_unit': 'months',
        })
        cls.plan_1y = Tmpl.create({
            'name': 'Test Gym 1 Year',
            'type': 'service',
            'list_price': 2800,
            'is_gym_membership': True,
            'membership_type': 'gym',
            'membership_duration_val': 1,
            'membership_duration_unit': 'years',
        })
        cls.plan_pt = Tmpl.create({
            'name': 'Test PT 1 Month',
            'type': 'service',
            'list_price': 1500,
            'is_gym_membership': True,
            'membership_type': 'pt',
            'membership_duration_val': 1,
            'membership_duration_unit': 'months',
            'pt_total_sessions': 12,
        })

    def _sell(self, plan_tmpl, start_offset_days=0):
        start = fields.Date.context_today(self.member) + timedelta(days=start_offset_days)
        return self.env['gym.membership.service'].finalize_membership_sale(
            self.member, plan_tmpl.product_variant_id, start,
            allowed_branches=self.branch, branch=self.branch, amount_paid=plan_tmpl.list_price,
        )

    def test_01_product_freeze_defaults_and_constraints(self):
        # Verify create() auto-applied defaults per plan duration
        self.assertFalse(self.plan_1w.allow_freeze)
        self.assertEqual(self.plan_1w.max_freeze_days, 0)
        self.assertFalse(self.plan_1m.allow_freeze)
        self.assertEqual(self.plan_1m.max_freeze_days, 0)
        self.assertFalse(self.plan_pt.allow_freeze)
        self.assertEqual(self.plan_pt.max_freeze_days, 0)

        self.assertTrue(self.plan_2m.allow_freeze)
        self.assertEqual(self.plan_2m.max_freeze_days, 10)
        self.assertTrue(self.plan_3m.allow_freeze)
        self.assertEqual(self.plan_3m.max_freeze_days, 15)
        self.assertTrue(self.plan_6m.allow_freeze)
        self.assertEqual(self.plan_6m.max_freeze_days, 20)
        self.assertTrue(self.plan_1y.allow_freeze)
        self.assertEqual(self.plan_1y.max_freeze_days, 30)

        # Validation: allow_freeze=True with max_freeze_days <= 0 must fail
        Tmpl = self.env['product.template']
        with self.assertRaises(ValidationError):
            Tmpl.create({
                'name': 'Invalid Freeze Zero Days',
                'type': 'service',
                'is_gym_membership': True,
                'membership_type': 'gym',
                'membership_duration_val': 3,
                'membership_duration_unit': 'months',
                'allow_freeze': True,
                'max_freeze_days': 0,
            })
        with self.assertRaises(ValidationError):
            Tmpl.create({
                'name': 'Invalid Freeze Negative Days',
                'type': 'service',
                'is_gym_membership': True,
                'membership_type': 'gym',
                'membership_duration_val': 3,
                'membership_duration_unit': 'months',
                'allow_freeze': True,
                'max_freeze_days': -5,
            })

    def test_02_non_freezable_plans_locked(self):
        for plan in (self.plan_1w, self.plan_1m, self.plan_pt):
            membership = self._sell(plan)
            self.assertFalse(membership.allow_freeze)
            self.assertFalse(membership.can_freeze)
            self.assertEqual(membership.remaining_freeze_days, 0)
            self.assertFalse(self.member.can_freeze_membership)
            with self.assertRaises(UserError):
                membership.action_open_freeze_wizard()
            with self.assertRaises(UserError):
                self.member.action_open_freeze_wizard()

            wiz = self.env['gym.membership.freeze.wizard'].create({
                'membership_id': membership.id,
                'freeze_start_date': membership.start_date,
                'freeze_end_date': membership.start_date + timedelta(days=1),
            })
            self.assertTrue(wiz.is_freeze_locked)
            self.assertIn('not allowed', wiz.lock_message)
            with self.assertRaises(UserError):
                wiz.action_confirm_freeze()

    def test_03_exact_limit_vs_extra_day_lock_all_plans(self):
        for plan, limit in ((self.plan_2m, 10), (self.plan_3m, 15), (self.plan_6m, 20), (self.plan_1y, 30)):
            membership = self._sell(plan)
            self.assertTrue(membership.can_freeze)
            self.assertEqual(membership.remaining_freeze_days, limit)

            # Limit + 1 day -> automatically locked
            wiz_over = self.env['gym.membership.freeze.wizard'].create({
                'membership_id': membership.id,
                'freeze_start_date': membership.start_date,
                'freeze_end_date': membership.start_date + timedelta(days=limit),  # limit+1 inclusive
            })
            self.assertEqual(wiz_over.freeze_days, limit + 1)
            self.assertEqual(wiz_over.max_allowed_end_date, membership.start_date + timedelta(days=limit - 1))
            self.assertTrue(wiz_over.is_freeze_locked)
            self.assertFalse(wiz_over.new_end_date)
            self.assertIn('exceeds', wiz_over.lock_message)
            with self.assertRaises(UserError):
                wiz_over.action_confirm_freeze()

            # Exact limit -> allowed
            orig_end = membership.end_date
            wiz_exact = self.env['gym.membership.freeze.wizard'].create({
                'membership_id': membership.id,
                'freeze_start_date': membership.start_date,
                'freeze_end_date': membership.start_date + timedelta(days=limit - 1),
            })
            self.assertEqual(wiz_exact.freeze_days, limit)
            self.assertFalse(wiz_exact.is_freeze_locked)
            self.assertFalse(wiz_exact.lock_message)
            self.assertEqual(wiz_exact.new_end_date, orig_end + timedelta(days=limit))
            wiz_exact.action_confirm_freeze()
            self.assertEqual(membership.state, 'frozen')
            self.assertEqual(membership.used_freeze_days, limit)
            self.assertEqual(membership.remaining_freeze_days, 0)
            self.assertFalse(membership.can_freeze)

    def test_04_date_boundary_and_state_locks(self):
        membership = self._sell(self.plan_3m)  # 15 days max

        # End date < Start date -> locked
        wiz_rev = self.env['gym.membership.freeze.wizard'].create({
            'membership_id': membership.id,
            'freeze_start_date': membership.start_date + timedelta(days=5),
            'freeze_end_date': membership.start_date + timedelta(days=2),
        })
        self.assertEqual(wiz_rev.freeze_days, 0)
        self.assertTrue(wiz_rev.is_freeze_locked)
        with self.assertRaises(UserError):
            wiz_rev.action_confirm_freeze()

        # Freeze start before membership start_date -> locked
        wiz_before = self.env['gym.membership.freeze.wizard'].create({
            'membership_id': membership.id,
            'freeze_start_date': membership.start_date - timedelta(days=1),
            'freeze_end_date': membership.start_date + timedelta(days=2),
        })
        self.assertTrue(wiz_before.is_freeze_locked)
        self.assertIn('before the membership start date', wiz_before.lock_message)
        with self.assertRaises(UserError):
            wiz_before.action_confirm_freeze()

        # Freeze start after membership end_date -> locked
        wiz_after = self.env['gym.membership.freeze.wizard'].create({
            'membership_id': membership.id,
            'freeze_start_date': membership.end_date + timedelta(days=1),
            'freeze_end_date': membership.end_date + timedelta(days=3),
        })
        self.assertTrue(wiz_after.is_freeze_locked)
        self.assertIn('after the membership expiry date', wiz_after.lock_message)
        with self.assertRaises(UserError):
            wiz_after.action_confirm_freeze()

        # Valid freeze of 5 days -> state='frozen' -> second attempt locked while frozen
        wiz_ok = self.env['gym.membership.freeze.wizard'].create({
            'membership_id': membership.id,
            'freeze_start_date': membership.start_date,
            'freeze_end_date': membership.start_date + timedelta(days=4),
        })
        wiz_ok.action_confirm_freeze()
        self.assertFalse(membership.can_freeze)
        with self.assertRaises(UserError):
            membership.action_open_freeze_wizard()
        with self.assertRaises(UserError):
            wiz_ok.action_confirm_freeze()

        # Expired membership -> locked
        expired_ms = self._sell(self.plan_3m, start_offset_days=-120)
        wiz_exp = self.env['gym.membership.freeze.wizard'].create({
            'membership_id': expired_ms.id,
            'freeze_start_date': expired_ms.start_date,
            'freeze_end_date': expired_ms.start_date + timedelta(days=2),
        })
        self.assertTrue(wiz_exp.is_freeze_locked)
        self.assertIn('expired', wiz_exp.lock_message)
        with self.assertRaises(UserError):
            wiz_exp.action_confirm_freeze()

    def test_05_multi_freeze_overlap_cron_restore_and_refund(self):
        membership = self._sell(self.plan_2m, start_offset_days=-10)
        today = fields.Date.context_today(self.member)
        # First freeze: 6 days ending yesterday -> cron restores to active with 4 remaining days
        past_start = today - timedelta(days=6)
        past_end = today - timedelta(days=1)
        wiz1 = self.env['gym.membership.freeze.wizard'].create({
            'membership_id': membership.id,
            'freeze_start_date': past_start,
            'freeze_end_date': past_end,
        })
        wiz1.action_confirm_freeze()
        self.env['gym.membership']._cron_restore_frozen_memberships()
        self.assertEqual(membership.state, 'active')
        self.assertEqual(membership.used_freeze_days, 6)
        self.assertEqual(membership.remaining_freeze_days, 4)
        self.assertTrue(membership.can_freeze)

        # Overlapping freeze dates -> locked
        wiz_overlap = self.env['gym.membership.freeze.wizard'].create({
            'membership_id': membership.id,
            'freeze_start_date': past_end,
            'freeze_end_date': today + timedelta(days=1),
        })
        self.assertTrue(wiz_overlap.is_freeze_locked)
        self.assertIn('overlap', wiz_overlap.lock_message)
        with self.assertRaises(UserError):
            wiz_overlap.action_confirm_freeze()

        # Requesting 5 days when only 4 remain -> locked
        wiz_extra = self.env['gym.membership.freeze.wizard'].create({
            'membership_id': membership.id,
            'freeze_start_date': today,
            'freeze_end_date': today + timedelta(days=4),
        })
        self.assertTrue(wiz_extra.is_freeze_locked)
        self.assertEqual(wiz_extra.max_allowed_end_date, today + timedelta(days=3))
        with self.assertRaises(UserError):
            wiz_extra.action_confirm_freeze()

        # Requesting 4 days -> succeeds, quota exhausted (0 remaining, can_freeze=False)
        wiz2 = self.env['gym.membership.freeze.wizard'].create({
            'membership_id': membership.id,
            'freeze_start_date': today,
            'freeze_end_date': today + timedelta(days=3),
        })
        self.assertFalse(wiz2.is_freeze_locked)
        wiz2.action_confirm_freeze()
        self.assertEqual(membership.used_freeze_days, 10)
        self.assertEqual(membership.remaining_freeze_days, 0)
        self.assertFalse(membership.can_freeze)

        # Unfreeze on same day returns 4 days -> 4 remaining again
        membership.action_unfreeze()
        self.assertEqual(membership.state, 'active')
        self.assertEqual(membership.used_freeze_days, 6)
        self.assertEqual(membership.remaining_freeze_days, 4)
        self.assertTrue(membership.can_freeze)

        # Direct log constraint checks: negative days / reversed dates / quota overflow
        with self.assertRaises(ValidationError):
            self.env['gym.membership.freeze.log'].create({
                'partner_id': self.member.id,
                'membership_id': membership.id,
                'freeze_start_date': today,
                'freeze_end_date': today,
                'freeze_days': -1,
            })
        with self.assertRaises(ValidationError):
            self.env['gym.membership.freeze.log'].create({
                'partner_id': self.member.id,
                'membership_id': membership.id,
                'freeze_start_date': today + timedelta(days=2),
                'freeze_end_date': today,
                'freeze_days': 1,
            })
        with self.assertRaises(ValidationError):
            self.env['gym.membership.freeze.log'].create({
                'partner_id': self.member.id,
                'membership_id': membership.id,
                'freeze_start_date': today,
                'freeze_end_date': today + timedelta(days=4),
                'freeze_days': 5,
            })

        # Pro-rata refund still computes properly after freezes (both new/onchange preview & stored)
        wiz_model = self.env['gym.membership.refund.wizard'].with_context(
            default_membership_id=membership.id, default_amount_paid=membership.amount_paid)
        preview = wiz_model.onchange({}, [], {
            'membership_id': {}, 'cancellation_date': {}, 'amount_paid': {},
            'total_plan_days': {}, 'days_consumed': {}, 'days_unused': {},
            'daily_rate': {}, 'used_amount': {}, 'calculated_refund_amount': {},
        })
        self.assertGreater(preview['value']['total_plan_days'], 0)
        self.assertGreater(preview['value']['calculated_refund_amount'], 0.0)

        refund_wiz = self.env['gym.membership.refund.wizard'].create({
            'membership_id': membership.id,
            'cancellation_date': today,
        })
        self.assertGreater(refund_wiz.total_plan_days, 0)
        self.assertGreater(refund_wiz.calculated_refund_amount, 0.0)

    def test_06_pro_rata_refund_credit_note_analytic_distribution(self):
        plan = self.env['account.analytic.plan'].create({'name': 'Test Branches Plan'})
        branch_analytic = self.env['account.analytic.account'].create({
            'name': 'Test Branch Analytic',
            'plan_id': plan.id,
        })
        custom_analytic = self.env['account.analytic.account'].create({
            'name': 'Custom Override Analytic',
            'plan_id': plan.id,
        })
        self.branch.analytic_account_id = branch_analytic
        today = fields.Date.context_today(self.member)

        # Case 1: Original invoice exists -> credit note inherits exact src_line.analytic_distribution
        orig_inv = self.env['account.move'].create({
            'move_type': 'out_invoice',
            'partner_id': self.member.id,
            'invoice_date': today,
            'invoice_line_ids': [(0, 0, {
                'product_id': self.plan_1m.product_variant_id.id,
                'quantity': 1,
                'price_unit': 350.0,
                'analytic_distribution': {str(branch_analytic.id): 70.0, str(custom_analytic.id): 30.0},
                'deferred_start_date': today,
                'deferred_end_date': today + timedelta(days=29),
            })],
        })
        orig_inv.action_post()
        ms_with_inv = self.env['gym.membership.service'].finalize_membership_sale(
            self.member, self.plan_1m.product_variant_id, today,
            allowed_branches=self.branch, branch=self.branch,
            amount_paid=350.0, invoice=orig_inv,
        )
        wiz1 = self.env['gym.membership.refund.wizard'].create({
            'membership_id': ms_with_inv.id,
            'cancellation_date': today,
        })
        wiz1.action_execute_refund()
        cn1 = ms_with_inv.refund_move_id
        self.assertTrue(cn1)
        cn1_line = cn1.invoice_line_ids.filtered(lambda l: l.display_type == 'product')[:1]
        self.assertEqual(
            cn1_line.analytic_distribution,
            {str(branch_analytic.id): 70.0, str(custom_analytic.id): 30.0},
            'Credit note must inherit analytic_distribution from original invoice line',
        )

        # Case 2: No source invoice -> credit note falls back to membership branch analytic account
        ms_no_inv = self._sell(self.plan_1w)
        wiz2 = self.env['gym.membership.refund.wizard'].create({
            'membership_id': ms_no_inv.id,
            'cancellation_date': today,
        })
        wiz2.action_execute_refund()
        cn2 = ms_no_inv.refund_move_id
        self.assertTrue(cn2)
        cn2_line = cn2.invoice_line_ids.filtered(lambda l: l.display_type == 'product')[:1]
        self.assertEqual(
            cn2_line.analytic_distribution,
            {str(branch_analytic.id): 100},
            'Credit note must fall back to branch analytic account when no source invoice exists',
        )

        # Case 3: Sales Order invoice line also inherits branch analytic account
        so = self.env['sale.order'].create({
            'partner_id': self.member.id,
            'branch_id': self.branch.id,
            'order_line': [(0, 0, {
                'product_id': self.plan_1w.product_variant_id.id,
                'product_uom_qty': 1,
                'membership_start_date': today,
            })],
        })
        inv_line_vals = so.order_line[0]._prepare_invoice_line()
        self.assertEqual(
            inv_line_vals.get('analytic_distribution'),
            {str(branch_analytic.id): 100},
            'Sales order invoice line must inherit branch analytic account',
        )

    def test_07_member_and_membership_sequences_skip_collisions(self):
        # Create a seeded member, then rewind the 2026 date range to its number to simulate an out-of-sync DB
        seed = self.env['res.partner'].create({
            'name': 'Seed Existing Member',
            'is_gym_member': True,
            'gender': 'male',
        })
        seq = self.env['ir.sequence'].search([('code', '=', 'gym.member.code')], limit=1)
        seed_num = int(seed.member_id_code.rsplit('-', 1)[-1])
        today = fields.Date.context_today(seed)
        dr = seq.date_range_ids.filtered(lambda r: r.date_from <= today <= r.date_to)[:1]
        if dr:
            dr.number_next = seed_num
        else:
            seq.number_next = seed_num
        new_member = self.env['res.partner'].create({
            'name': 'Auto Advanced Member',
            'is_gym_member': True,
            'gender': 'male',
        })
        self.assertTrue(new_member.member_id_code)
        self.assertNotEqual(new_member.member_id_code, seed.member_id_code)
