from odoo import api, fields, models


class ResBranch(models.Model):
    """Physical gym branch / location (e.g. Izghawa Men's Gym (BBM)).

    Not a res.company: branches share one company and are used for turnstile
    access, coach assignment, POS counters and invoice analytics.
    """
    _name = 'res.branch'
    _description = 'Gym Branch'
    _order = 'sequence, name'

    name = fields.Char(string='Branch Name', required=True, translate=True)
    code = fields.Char(string='Code', help='Short branch code, e.g. BBM, BBU, UHD.')
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    company_id = fields.Many2one(
        'res.company', string='Company', required=True,
        default=lambda self: self.env.company)
    analytic_account_id = fields.Many2one(
        'account.analytic.account', string='Analytic Account',
        help='Analytic account set on invoice lines of sales made at this branch.')
    warehouse_id = fields.Many2one(
        'stock.warehouse', string='Warehouse', check_company=True,
        help='Stock of this branch. POS shops of the branch must use an operation type of this warehouse.')
    phone = fields.Char(
        string='Branch Phone', help='Printed in the footer of the customer receipt.')
    allowed_gender = fields.Selection(
        [('all', 'All Genders'), ('male', 'Men Only'), ('female', 'Ladies Only')],
        string='Allowed Gender', default='all', required=True,
        help="Restricts which member gender can enroll at this branch and enter its turnstiles.")
    is_ladies_branch = fields.Boolean(
        string="Ladies' Branch",
        help="Receipts of this branch use the Ladies design: Ladies logo, Ladies terms and the Ladies branch "
             "phone numbers in the footer.")
    default_allowed_branch_ids = fields.Many2many(
        'res.branch', 'res_branch_default_access_rel', 'branch_id', 'allowed_branch_id',
        string='Default Turnstile Access Policy',
        help='Branches auto-filled as permitted turnstile branches on sales made from this branch.')

    _code_company_uniq = models.Constraint(
        'unique(code, company_id)', 'The branch code must be unique per company.')

    def _effective_allowed_gender(self):
        self.ensure_one()
        if self.allowed_gender and self.allowed_gender != 'all':
            return self.allowed_gender
        return 'female' if self.is_ladies_branch else 'all'

    @api.onchange('allowed_gender')
    def _onchange_allowed_gender(self):
        for branch in self:
            branch.is_ladies_branch = branch.allowed_gender == 'female'

    @api.onchange('is_ladies_branch')
    def _onchange_is_ladies_branch(self):
        for branch in self:
            if branch.is_ladies_branch:
                branch.allowed_gender = 'female'
            elif branch.allowed_gender == 'female':
                branch.allowed_gender = 'all'

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if 'allowed_gender' in vals:
                vals['is_ladies_branch'] = vals['allowed_gender'] == 'female'
            elif vals.get('is_ladies_branch'):
                vals['allowed_gender'] = 'female'
        return super().create(vals_list)

    def write(self, vals):
        if 'allowed_gender' in vals:
            vals = dict(vals, is_ladies_branch=(vals['allowed_gender'] == 'female'))
        elif 'is_ladies_branch' in vals:
            vals = dict(vals)
            if vals['is_ladies_branch']:
                vals['allowed_gender'] = 'female'
            else:
                female_branches = self.filtered(lambda b: b.allowed_gender == 'female')
                if female_branches and len(female_branches) == len(self):
                    vals['allowed_gender'] = 'all'
        return super().write(vals)

    def _compute_display_name(self):
        for branch in self:
            branch.display_name = f"{branch.name} ({branch.code})" if branch.code else branch.name
