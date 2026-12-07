from odoo import api, fields, models
from odoo.exceptions import ValidationError


class PosConfig(models.Model):
    _inherit = 'pos.config'

    gym_branch_id = fields.Many2one('res.branch', string='Counter Gym Branch')
    default_allowed_branch_ids = fields.Many2many(
        'res.branch', 'pos_config_gym_branch_rel', 'config_id', 'branch_id',
        string='Default Allowed Turnstiles')
    gym_refund_cancel_membership = fields.Boolean(
        string='Cancel Membership & Release Slots on POS Refund', default=False,
        help='Only applies to gym membership, PT, and class products (non-membership items are '
             'unaffected). When enabled, validating a POS refund automatically cancels the '
             'membership, releases future coach PT/class slots, and revokes turnstile access '
             'while keeping the normal refund amount.')
    gym_pro_rata_refund = fields.Boolean(
        string='Pro-Rata Membership Refund in POS', default=False,
        help='Only applies to gym membership, PT, and class products. When enabled, refunding a '
             'membership in POS automatically calculates the pro-rata unused amount (same formula '
             'as back-office Pro-Rata Refund), blocks refunding fully consumed plans, cancels the '
             'membership, releases future coach slots, and revokes turnstile access.')

    @api.onchange('gym_pro_rata_refund')
    def _onchange_gym_pro_rata_refund(self):
        for config in self:
            if config.gym_pro_rata_refund:
                config.gym_refund_cancel_membership = True

    @api.onchange('gym_refund_cancel_membership')
    def _onchange_gym_refund_cancel_membership(self):
        for config in self:
            if not config.gym_refund_cancel_membership:
                config.gym_pro_rata_refund = False

    @api.onchange('gym_branch_id')
    def _onchange_gym_branch_id(self):
        for config in self:
            if config.gym_branch_id:
                config.default_allowed_branch_ids = (
                    config.gym_branch_id.default_allowed_branch_ids or config.gym_branch_id)
                if config.gym_branch_id.warehouse_id.pos_type_id:
                    config.picking_type_id = config.gym_branch_id.warehouse_id.pos_type_id

    @api.model_create_multi
    def create(self, vals_list):
        Branch = self.env['res.branch']
        for vals in vals_list:
            if vals.get('gym_pro_rata_refund'):
                vals['gym_refund_cancel_membership'] = True
            if vals.get('gym_branch_id'):
                branch = Branch.browse(vals['gym_branch_id'])
                if 'default_allowed_branch_ids' not in vals:
                    allowed = branch.default_allowed_branch_ids or branch
                    vals['default_allowed_branch_ids'] = [(6, 0, allowed.ids)]
                if 'picking_type_id' not in vals and branch.warehouse_id.pos_type_id:
                    vals['picking_type_id'] = branch.warehouse_id.pos_type_id.id
                vals.setdefault('module_pos_hr', True)
                vals.setdefault('restrict_price_control', True)
                vals.setdefault('manual_discount', True)
                vals.setdefault('limit_categories', True)
        return super().create(vals_list)

    def write(self, vals):
        if vals.get('gym_pro_rata_refund') and not vals.get('gym_refund_cancel_membership'):
            vals = dict(vals, gym_refund_cancel_membership=True)
        elif 'gym_refund_cancel_membership' in vals and not vals['gym_refund_cancel_membership']:
            vals = dict(vals, gym_pro_rata_refund=False)
        if vals.get('gym_branch_id') and 'picking_type_id' not in vals:
            branch = self.env['res.branch'].browse(vals['gym_branch_id'])
            if branch.warehouse_id.pos_type_id:
                vals = dict(vals, picking_type_id=branch.warehouse_id.pos_type_id.id)
        return super().write(vals)

    @api.constrains('gym_branch_id', 'picking_type_id')
    def _check_gym_branch_warehouse(self):
        for config in self:
            warehouse = config.gym_branch_id.warehouse_id
            if warehouse and config.picking_type_id.warehouse_id != warehouse:
                raise ValidationError(self.env._(
                    "POS '%(pos)s' belongs to branch %(branch)s, whose warehouse is %(wh)s, but its "
                    "operation type uses warehouse %(other)s. Stock would leave the wrong branch.",
                    pos=config.name, branch=config.gym_branch_id.name, wh=warehouse.name,
                    other=config.picking_type_id.warehouse_id.name or '-'))


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    pos_gym_branch_id = fields.Many2one(related='pos_config_id.gym_branch_id', readonly=False)
    pos_default_allowed_branch_ids = fields.Many2many(
        related='pos_config_id.default_allowed_branch_ids', readonly=False)
    pos_gym_refund_cancel_membership = fields.Boolean(
        related='pos_config_id.gym_refund_cancel_membership', readonly=False)
    pos_gym_pro_rata_refund = fields.Boolean(
        related='pos_config_id.gym_pro_rata_refund', readonly=False)

    @api.onchange('pos_gym_pro_rata_refund')
    def _onchange_pos_gym_pro_rata_refund(self):
        for rec in self:
            if rec.pos_gym_pro_rata_refund:
                rec.pos_gym_refund_cancel_membership = True

    @api.onchange('pos_gym_refund_cancel_membership')
    def _onchange_pos_gym_refund_cancel_membership(self):
        for rec in self:
            if not rec.pos_gym_refund_cancel_membership:
                rec.pos_gym_pro_rata_refund = False
