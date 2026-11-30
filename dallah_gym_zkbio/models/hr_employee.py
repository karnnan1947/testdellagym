from odoo import api, fields, models

GATE_FIELDS = {'zkbio_gate_access', 'allowed_branch_ids', 'zkbio_pin', 'name', 'active'}


class HrEmployee(models.Model):
    _inherit = 'hr.employee'

    # Private employee data (HR officers only), like the other private fields of hr.employee: users
    # without HR rights read employees through hr.employee.public, which does not have these fields,
    # so without `groups` every read of an employee by a cashier (POS loading, coach slots) fails.
    zkbio_gate_access = fields.Boolean(
        string='Turnstile Access (Staff)', groups='hr.group_hr_user',
        help='Push this employee to the turnstiles of the branches ticked in Gym Branches, without expiry.')
    zkbio_pin = fields.Char(
        string='Turnstile User ID', copy=False, groups='hr.group_hr_user',
        help='Numeric user ID of the employee on the turnstiles. Filled automatically (9 + employee number) '
             'when empty; must not be used by another person.')
    zkbio_targets = fields.Char(string='Gate Targets', copy=False, readonly=True, groups='hr.group_hr_user',
                                help='Technical: turnstile servers / terminals that currently hold this employee.')
    zkbio_last_sync = fields.Datetime(string='Turnstile Last Sync', copy=False, readonly=True,
                                      groups='hr.group_hr_user')

    _zkbio_pin_uniq = models.UniqueIndex('(zkbio_pin) WHERE zkbio_pin IS NOT NULL',
                                         'This turnstile user ID is already used by another employee.')

    def _zkbio_device_pin(self):
        self.ensure_one()
        return self.sudo().zkbio_pin or '9%05d' % self.id

    def _zkbio_fill_pin(self):
        for employee in self.filtered(lambda e: e.zkbio_gate_access and not e.zkbio_pin):
            employee.with_context(zkbio_skip_sync=True).zkbio_pin = '9%05d' % employee.id

    @api.model_create_multi
    def create(self, vals_list):
        employees = super().create(vals_list)
        gated = employees.filtered('zkbio_gate_access')
        if gated:
            gated._zkbio_fill_pin()
            Service = self.env['zkbio.api.service']
            for employee in gated:
                Service.push_person_access(employee)
        return employees

    def write(self, vals):
        if self.env.context.get('zkbio_skip_sync') or not (GATE_FIELDS & set(vals)):
            return super().write(vals)
        Service = self.env['zkbio.api.service']
        if 'zkbio_pin' in vals:
            # The turnstiles know the employee by the old ID: remove it before switching
            for employee in self.filtered(lambda e: e.zkbio_targets and e.zkbio_pin != vals['zkbio_pin']):
                Service.revoke_person_access(employee)
        before = {e.id: bool(e.zkbio_gate_access or e.zkbio_targets) for e in self}
        res = super().write(vals)
        self._zkbio_fill_pin()
        for employee in self:
            if employee.zkbio_gate_access or before.get(employee.id) or employee.zkbio_targets:
                Service.push_person_access(employee)
        return res
