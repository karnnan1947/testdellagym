from odoo import api, fields, models

# Plan fields that change what ZKBio holds (doors, validity dates).
MEMBERSHIP_GATE_FIELDS = {'allowed_branch_ids', 'start_date', 'end_date'}


class GymMembership(models.Model):
    _inherit = 'gym.membership'

    def _zkbio_gate_snapshot(self):
        self.ensure_one()
        return self.start_date, self.end_date, frozenset(self.allowed_branch_ids.ids)

    def write(self, vals):
        """Auto-sync on save: new branches or dates of an active plan are queued to ZKBio.

        Lifecycle writes ('state': freeze, unfreeze, refund, expiry) update the gate themselves through
        _gym_gate_push / _gym_gate_suspend / _gym_gate_revoke.
        """
        if self.env.context.get('zkbio_skip_sync') or 'state' in vals or not (MEMBERSHIP_GATE_FIELDS & set(vals)):
            return super().write(vals)
        plans = self.sudo()
        before = {plan.id: plan._zkbio_gate_snapshot() for plan in plans}
        res = super().write(vals)
        partners = self.env['res.partner'].sudo()
        for plan in plans:
            if plan.state != 'active' or plan._zkbio_gate_snapshot() == before[plan.id]:
                continue
            partner = plan.partner_id
            if 'allowed_branch_ids' in vals:
                # Keep the Contact's branches aligned with all active plans (editing one plan directly
                # must neither drop another active plan's branches nor leave a removed branch behind).
                removed_ids = before[plan.id][2] - frozenset(plan.allowed_branch_ids.ids)
                other_active = partner._gym_remaining_access_memberships(exclude=plan)
                lost_ids = removed_ids - set(other_active.allowed_branch_ids.ids)
                desired = (partner.allowed_branch_ids.filtered(lambda b: b.id not in lost_ids)
                           | plan.allowed_branch_ids).filtered(
                    lambda b: b._effective_allowed_gender() in ('all', partner.gender))
                if partner.allowed_branch_ids != desired:
                    partner.with_context(zkbio_skip_sync=True).allowed_branch_ids = desired
            partners |= partner
        Service = self.env['zkbio.api.service']
        for partner in partners:
            Service.push_member_access(partner)
        return res

    def _gym_gate_push(self):
        res = super()._gym_gate_push()
        Service = self.env['zkbio.api.service']
        for partner in self.partner_id:
            Service.push_member_access(partner)
        return res

    @api.model
    def _zkbio_strip_lost_branches(self, partner, ended_plans):
        """Remove from the member's branches the ones that only `ended_plans` gave (frozen, cancelled or
        expired plans), e.g. Gym [A, B] + PT [C]: when the PT ends, C is removed and A, B stay - and so
        does a branch added by hand to the gym plan. Returns True when the ended plans had such branches.
        """
        partner = partner.sudo()
        remaining = partner._gym_remaining_access_memberships(exclude=ended_plans)
        lost = ended_plans.allowed_branch_ids - remaining.allowed_branch_ids
        if lost and partner.allowed_branch_ids & lost:
            partner.with_context(zkbio_skip_sync=True).allowed_branch_ids = partner.allowed_branch_ids - lost
        return bool(lost)

    def _gym_gate_suspend(self):
        res = super()._gym_gate_suspend()
        Service = self.env['zkbio.api.service']
        for partner in self.partner_id:
            ended = self & partner.gym_membership_ids
            # another active plan keeps the member's gate open: only a lone plan suspends access
            if partner._gym_repoint_current_membership(exclude=ended):
                self._zkbio_strip_lost_branches(partner, ended)
                Service.push_member_access(partner)
            else:
                Service.suspend_member_gates(partner)
        return res

    def _gym_gate_revoke(self):
        res = super()._gym_gate_revoke()
        Service = self.env['zkbio.api.service']
        for partner in self.partner_id:
            ended = self & partner.gym_membership_ids
            if partner._gym_repoint_current_membership(exclude=ended):
                self._zkbio_strip_lost_branches(partner, ended)
                Service.push_member_access(partner)
            else:
                Service.revoke_member_gates(partner)
        return res

    def _cron_process_zkbio_sync(self):
        return self.env['zkbio.api.service']._cron_process_zkbio_sync()

    @api.model
    def _cron_restore_frozen_memberships(self):
        today = fields.Date.context_today(self)
        expiring = self.sudo().search([('state', '=', 'active'), ('end_date', '<', today)])
        res = super()._cron_restore_frozen_memberships()
        Service = self.env['zkbio.api.service']
        # A plan that expired beside another active plan (e.g. a 1-month PT at C next to a gym plan at
        # A, B): its exclusive branches are removed from the member and from ZKBio right away.
        for partner in expiring.partner_id:
            ended = expiring.filtered(lambda m: m.partner_id == partner and m.state == 'expired')
            if not ended or not partner._gym_remaining_access_memberships(exclude=ended):
                continue
            if self._zkbio_strip_lost_branches(partner, ended):
                Service.push_member_access(partner)
        # Direct terminals have no validity dates: load plans that start today, remove expired ones
        Service._cron_adms_reconcile()
        return res


class GymMembershipService(models.AbstractModel):
    _inherit = 'gym.membership.service'

    @api.model
    def finalize_membership_sale(self, partner, product, start_date, *args, **kwargs):
        """Multi-plan safety of the auto-sync on save.

        The sale updates the gate once, at its end (_gym_gate_push). The member / plan writes made while
        finalising it must not trigger the auto-sync hooks: they would push the member several times and
        copy a PT / class plan's single branch onto the member's active gym plan.
        """
        quiet = self.with_context(zkbio_skip_sync=True)
        membership = super(GymMembershipService, quiet).finalize_membership_sale(
            partner.with_context(zkbio_skip_sync=True), product, start_date, *args, **kwargs)
        membership = membership.with_env(self.env)
        member = membership.partner_id
        Service = self.env['zkbio.api.service']
        # The sale set the member's branches to the new plan's only: show every branch of the member's
        # active plans again (a PT / class sale or an early renewal never shrinks the Contact's branches).
        effective = Service._person_branches(member)
        if effective != member.sudo().allowed_branch_ids:
            member.sudo().with_context(zkbio_skip_sync=True).allowed_branch_ids = effective
        if membership.membership_type != 'gym' and member.current_membership_id != membership:
            # A PT / class plan beside the active plan: its branch joins the member's gate doors, the
            # branches of the active plan stay open (zkbio.api.service._person_branches).
            Service.push_member_access(member)
        return membership
