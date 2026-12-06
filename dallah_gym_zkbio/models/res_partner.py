import re

from odoo import api, fields, models

# Member fields sent to ZKBio: saving one of them re-sends the member automatically.
MEMBER_GATE_FIELDS = {'allowed_branch_ids', 'zkbio_card_number', 'qid_number', 'name', 'gender'}


class ResPartner(models.Model):
    _inherit = 'res.partner'

    zkbio_card_number = fields.Char(string='Badge / Card Number', copy=False,
                                    help='Physical badge bound in ZKBio. Falls back to the QID when empty.')
    zkbio_queue_ids = fields.One2many('zkbio.sync.queue', 'partner_id', string='ZKBio Sync Queue')
    zkbio_device_pin = fields.Char(
        string='Terminal User ID', compute='_compute_zkbio_device_pin', store=True, index=True,
        help='Numeric user ID of the member on direct (ADMS) terminals: the digits of the member code '
             '(GYM-2026-0001 -> 20260001).')
    zkbio_targets = fields.Char(
        string='Gate Targets', copy=False, readonly=True,
        help='Technical: turnstile servers / terminals that currently hold this member '
             '(central, branch:<id>, device:<id>).')
    zkbio_synced_level_ids = fields.Char(
        string='Synced ZKBio Access Levels', copy=False, readonly=True,
        help='Technical: ZKBio access level IDs confirmed by ZKBio for this member, comma-separated '
             '(levels of a branch server are prefixed with branch:<id>/).')
    zkbio_photo_hash = fields.Char(
        string='Synced Photo Hash', copy=False, readonly=True,
        help='Technical: SHA-256 of the contact photo last accepted by ZKBio (face shortcut). The photo is '
             'sent again only when it changes.')

    @api.depends('member_id_code')
    def _compute_zkbio_device_pin(self):
        for partner in self:
            partner.zkbio_device_pin = re.sub(r'\D', '', partner.member_id_code or '') or False

    def _zkbio_device_pin(self):
        self.ensure_one()
        return self.zkbio_device_pin or str(self.id)

    def _zkbio_gate_snapshot(self, with_photo=False):
        """Values of the member that ZKBio holds (to detect a real change on save)."""
        self.ensure_one()
        partner = self.sudo()
        photo = self.env['zkbio.api.service']._photo_hash(partner) if with_photo else None
        return (partner.name, partner.gender, partner.qid_number, partner.zkbio_card_number,
                frozenset(partner.allowed_branch_ids.ids), photo)

    def write(self, vals):
        """Auto-sync on save: a change of the member's branches, badge, QID, name, gender (or photo, when
        the ZKBio photo shortcut is on) is queued to ZKBio without pressing "Push Updates to ZKBio"."""
        if self.env.context.get('zkbio_skip_sync'):
            return super().write(vals)
        Service = self.env['zkbio.api.service']
        with_photo = 'image_1920' in vals and Service._photo_sync_enabled()
        if not (MEMBER_GATE_FIELDS & set(vals) or with_photo):
            return super().write(vals)
        members = self.sudo().filtered('is_gym_member')
        if not members:
            return super().write(vals)
        before = {partner.id: partner._zkbio_gate_snapshot(with_photo) for partner in members}
        res = super().write(vals)
        for partner in members:
            if partner.membership_state not in ('active', 'frozen'):
                continue
            if partner._zkbio_gate_snapshot(with_photo) == before[partner.id]:
                continue
            if 'allowed_branch_ids' in vals:
                partner._zkbio_apply_branch_delta(before[partner.id][4])
            Service.push_member_access(partner)
        return res

    def _zkbio_apply_branch_delta(self, before_ids):
        """Pass only the branches ticked / unticked on the Contact to the member's plans.

        The Contact shows the branches of all the member's active plans: overwriting the current plan
        with them would merge a PT plan's branch into the gym plan, or keep a branch unticked here open
        through an early renewal. Ticked: added to the current plan. Unticked: removed from every active
        or frozen plan, so ZKBio drops it (deleteLevel).
        """
        self.ensure_one()
        partner = self.sudo()
        after_ids = frozenset(partner.allowed_branch_ids.ids)
        added_ids, removed_ids = after_ids - before_ids, before_ids - after_ids
        if added_ids and partner.current_membership_id:
            partner.current_membership_id.with_context(zkbio_skip_sync=True).write(
                {'allowed_branch_ids': [(4, branch_id) for branch_id in added_ids]})
        if removed_ids:
            partner.gym_membership_ids.filtered(lambda m: m.state in ('active', 'frozen')).with_context(
                zkbio_skip_sync=True).write({'allowed_branch_ids': [(3, branch_id) for branch_id in removed_ids]})

    def action_push_to_zkbio(self):
        """Manual "Push Updates to ZKBio": one sync, without copying the member's branches (which span
        all their active plans) onto the current plan. A branch of the Contact found on none of the
        member's plans is added to the current plan."""
        self.ensure_one()
        membership = self.current_membership_id
        if not membership:
            return super().action_push_to_zkbio()  # "This member has no membership to push."
        plans = self.gym_membership_ids.filtered(lambda m: m.state in ('active', 'frozen'))
        missing = self.allowed_branch_ids - plans.allowed_branch_ids
        if missing:
            membership.with_context(zkbio_skip_sync=True).write(
                {'allowed_branch_ids': [(4, branch.id) for branch in missing]})
        membership._gym_gate_push()
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {'type': 'info', 'message': self.env._("Turnstile access update sent to ZKBio.")},
        }
