from datetime import datetime, time, timedelta

import pytz

from odoo import api, fields, models
from odoo.exceptions import ValidationError

MORNING_HOURS = [9.0, 10.0, 11.0, 12.0]
EVENING_HOURS = [16.0, 17.0, 18.0, 19.0]


def format_hour(hour):
    h = int(hour)
    m = int(round((hour - h) * 60))
    suffix = 'AM' if h < 12 else 'PM'
    h12 = h % 12 or 12
    return f"{h12}:{m:02d} {suffix}"


def format_hour_short(hour):
    """9 AM / 4:30 PM: the compact customer-friendly form used on slot buttons."""
    h = int(hour)
    m = int(round((hour - h) * 60))
    h12 = h % 12 or 12
    return f"{h12}{':%02d' % m if m else ''} {'AM' if h % 24 < 12 else 'PM'}"


class GymPtSession(models.Model):
    _name = 'gym.pt.session'
    _description = 'Personal Training Session'
    _inherit = ['mail.thread']
    _order = 'session_date, start_hour, coach_id'

    name = fields.Char(compute='_compute_name', store=True)
    partner_id = fields.Many2one('res.partner', string='Member', required=True, index=True, tracking=True)
    coach_id = fields.Many2one(
        'hr.employee', string='Coach', required=True, index=True, tracking=True,
        domain=[('is_coach', '=', True)])
    branch_id = fields.Many2one('res.branch', string='Branch', index=True, tracking=True)
    membership_id = fields.Many2one('gym.membership', string='Membership', ondelete='cascade', index=True)
    session_date = fields.Date(string='Date', required=True, index=True, tracking=True)
    start_hour = fields.Float(string='Start Hour', required=True, tracking=True)
    end_hour = fields.Float(string='End Hour', required=True)
    session_number = fields.Integer(string='Session #')
    state = fields.Selection(
        [('scheduled', 'Scheduled'), ('ongoing', 'Ongoing'), ('done', 'Done'),
         ('no_show', 'No Show'), ('cancelled', 'Cancelled')],
        string='Status', default='scheduled', required=True, tracking=True, index=True)
    # Datetime pair used by the native calendar view (drag & drop rescheduling)
    start_datetime = fields.Datetime(
        string='Start', compute='_compute_datetimes', inverse='_inverse_datetimes', store=True)
    stop_datetime = fields.Datetime(
        string='End', compute='_compute_datetimes', inverse='_inverse_datetimes', store=True)

    @api.depends('partner_id', 'coach_id', 'session_number')
    def _compute_name(self):
        for rec in self:
            rec.name = f"{rec.partner_id.name or ''} / {rec.coach_id.name or ''}" + (
                f" #{rec.session_number}" if rec.session_number else '')

    def _tz(self):
        """Timezone of the gym, not of the user: session_date + start_hour are local gym times, so the
        calendar datetimes must not depend on who created the session (a cashier whose browser or
        preferences use another timezone would shift every session)."""
        tz_name = self.env.company.partner_id.tz or 'Asia/Qatar'
        try:
            return pytz.timezone(tz_name)
        except pytz.UnknownTimeZoneError:
            return pytz.timezone('Asia/Qatar')

    @api.depends('session_date', 'start_hour', 'end_hour')
    def _compute_datetimes(self):
        tz = self._tz()
        for rec in self:
            if not rec.session_date:
                rec.start_datetime = rec.stop_datetime = False
                continue
            rec.start_datetime = self._to_utc(tz, rec.session_date, rec.start_hour)
            rec.stop_datetime = self._to_utc(tz, rec.session_date, rec.end_hour or rec.start_hour + 1)

    @staticmethod
    def _to_utc(tz, day, hour):
        h = int(hour)
        m = int(round((hour - h) * 60))
        local = tz.localize(datetime.combine(day, time(min(h, 23), m)))
        return local.astimezone(pytz.utc).replace(tzinfo=None)

    def _inverse_datetimes(self):
        tz = self._tz()
        for rec in self:
            if not rec.start_datetime:
                continue
            start = pytz.utc.localize(rec.start_datetime).astimezone(tz)
            duration = 1.0
            if rec.stop_datetime:
                duration = max((rec.stop_datetime - rec.start_datetime).total_seconds() / 3600.0, 0.5)
            rec.session_date = start.date()
            rec.start_hour = start.hour + start.minute / 60.0
            rec.end_hour = rec.start_hour + duration

    @api.onchange('start_hour')
    def _onchange_start_hour(self):
        if self.start_hour and (not self.end_hour or self.end_hour <= self.start_hour):
            self.end_hour = self.start_hour + 1

    @api.constrains('coach_id', 'partner_id', 'session_date', 'start_hour', 'end_hour', 'state')
    def _check_coach_double_booking(self):
        for rec in self:
            if rec.state == 'cancelled':
                continue
            # sudo: a coach's bookings in other branches must count even if hidden by branch rules
            conflict = self.sudo().search_count([
                ('id', '!=', rec.id),
                ('coach_id', '=', rec.coach_id.id),
                ('session_date', '=', rec.session_date),
                ('state', '!=', 'cancelled'),
                ('start_hour', '<', rec.end_hour),
                ('end_hour', '>', rec.start_hour),
            ], limit=1)
            if conflict:
                raise ValidationError(self.env._(
                    "Coach %(coach)s is already booked on %(date)s at %(hour)s.",
                    coach=rec.coach_id.name, date=rec.session_date, hour=format_hour(rec.start_hour)))

            member_conflict = self.sudo().search_count([
                ('id', '!=', rec.id),
                ('partner_id', '=', rec.partner_id.id),
                ('session_date', '=', rec.session_date),
                ('state', '!=', 'cancelled'),
                ('start_hour', '<', rec.end_hour),
                ('end_hour', '>', rec.start_hour),
            ], limit=1)
            if member_conflict:
                raise ValidationError(self.env._(
                    "Member %(partner)s is already booked with another coach on %(date)s at %(hour)s.",
                    partner=rec.partner_id.name, date=rec.session_date, hour=format_hour(rec.start_hour)))

    # ------------------------------------------------------------------
    # PT Reception Floor Board (OWL client action)
    # ------------------------------------------------------------------
    @api.model
    def get_reception_board_data(self, branch_id=False, date_str=False, search_query=False):
        day = fields.Date.to_date(date_str) if date_str else fields.Date.context_today(self)
        user_branches = self.env.user.gym_access_branch_ids.filtered('active')
        branches = self.env['res.branch'].search(
            [('id', 'in', user_branches.ids)]) if user_branches else self.env['res.branch'].search([])
        Employee = self.env['hr.employee'].sudo()
        is_manager = self.env.user.has_group('dallah_gym_core.group_gym_manager')

        is_all = False
        if branch_id == 'all':
            if len(branches) > 1:
                is_all = True
                target_branches = branches
            else:
                target_branches = branches[:1]
        elif branch_id:
            bid = int(branch_id)
            target_branches = branches.filtered(lambda b: b.id == bid) or self.env['res.branch'].browse(bid).exists()
        else:
            own = branches & self.env.user.gym_branch_ids
            if not is_manager and len(own) == 1:
                target_branches = own
            elif len(branches) > 1:
                is_all = True
                target_branches = branches
            else:
                target_branches = branches[:1]

        session_domain = [('session_date', '=', day), ('state', '!=', 'cancelled')]
        if target_branches:
            session_domain.append(('branch_id', 'in', target_branches.ids))
        sessions = self.search(session_domain)
        all_day_sessions = self.sudo().search([
            ('session_date', '=', day), ('state', '!=', 'cancelled')])

        branch_coaches = []
        for b in target_branches:
            b_coaches = Employee.search(
                [('is_coach', '=', True), ('allowed_branch_ids', 'in', b.ids)], order='name, id')
            b_session_coaches = sessions.filtered(lambda s: s.branch_id == b).mapped('coach_id').sudo()
            b_coaches = (b_coaches | b_session_coaches).sorted(key=lambda c: (c.name or '', c.id))
            if b_coaches:
                branch_coaches.append((b, b_coaches))

        query = (search_query or '').strip().lower()
        # Default hours plus every hour of the coaches' shifts (e.g. 6 AM or 8 PM sessions)
        Service = self.env['gym.membership.service']
        hour_set = set(MORNING_HOURS) | set(EVENING_HOURS)
        for b, b_coaches in branch_coaches:
            for coach in b_coaches:
                candidate = Service._candidate_hours(coach, b)
                hour_set |= set(candidate['morning']) | set(candidate['evening'])
        for s in sessions:
            h = s.start_hour
            while h < s.end_hour:
                hour_set.add(h)
                h += 1
        hours = {
            'morning': sorted(h for h in hour_set if h < 14),
            'evening': sorted(h for h in hour_set if h >= 14),
        }
        grid = {'morning': [], 'evening': []}
        weekday = str(day.weekday())
        for b, b_coaches in branch_coaches:
            for coach in b_coaches:
                shifts = coach.coach_shift_ids.filtered(
                    lambda s: s.day_of_week == weekday and s.branch_id == b)
                for shift_key, shift_hours in hours.items():
                    cells = []
                    for hour in shift_hours:
                        session = sessions.filtered(
                            lambda s: s.branch_id == b and s.coach_id == coach
                            and s.start_hour <= hour < s.end_hour)[:1]
                        other_branch_busy = False
                        if not session:
                            other_branch_busy = bool(all_day_sessions.filtered(
                                lambda s: s.coach_id == coach and s.branch_id != b
                                and s.start_hour <= hour < s.end_hour))
                        on_shift = not coach.coach_shift_ids or any(
                            s.start_hour <= hour < s.end_hour for s in shifts)
                        match = bool(query and session and (
                            query in (session.partner_id.name or '').lower()
                            or query in (session.partner_id.member_id_code or '').lower()))
                        cells.append({
                            'hour': hour,
                            'label': format_hour(hour),
                            'session_id': session.id or False,
                            'member': session.partner_id.name or '',
                            'member_code': session.partner_id.member_id_code or '',
                            'state': session.state or '',
                            'available': on_shift and not session and not other_branch_busy,
                            'off_shift': not on_shift or other_branch_busy,
                            'highlight': match,
                        })
                    grid[shift_key].append({
                        'row_key': f"{b.id}-{coach.id}",
                        'branch_id': b.id,
                        'branch_name': b.display_name,
                        'coach_id': coach.id,
                        'coach_name': coach.name,
                        'cells': cells,
                    })

        return {
            'date': fields.Date.to_string(day),
            'branch_id': 'all' if is_all else (target_branches[:1].id or False),
            'is_all_branches': is_all,
            'allow_all_branches': len(branches) > 1,
            'branches': [{'id': b.id, 'name': b.display_name} for b in branches],
            'hours': {k: [{'hour': h, 'label': format_hour(h)} for h in v] for k, v in hours.items()},
            'grid': grid,
            'kpi': {
                'total_today': len(sessions),
                'free_slots': sum(1 for rows in grid.values() for r in rows for c in r['cells'] if c['available']),
                'ongoing': len(sessions.filtered(lambda s: s.state == 'ongoing')),
            },
        }

    @api.model
    def quick_book(self, partner_id, coach_id, branch_id, date_str, hour):
        session = self.create({
            'partner_id': partner_id,
            'coach_id': coach_id,
            'branch_id': branch_id or False,
            'session_date': date_str,
            'start_hour': hour,
            'end_hour': hour + 1,
        })
        return session.id

    def action_start(self):
        self.write({'state': 'ongoing'})

    def action_done(self):
        self.write({'state': 'done'})

    def action_no_show(self):
        self.write({'state': 'no_show'})

    def action_cancel(self):
        self.write({'state': 'cancelled'})

    def action_reset(self):
        self.write({'state': 'scheduled'})
