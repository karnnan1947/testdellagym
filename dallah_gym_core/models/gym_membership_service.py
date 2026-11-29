import logging
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import ValidationError

from .gym_pt_session import EVENING_HOURS, MORNING_HOURS, format_hour, format_hour_short

_logger = logging.getLogger(__name__)


class GymMembershipService(models.AbstractModel):
    """Shared engine called identically by Sales Orders and the POS."""
    _name = 'gym.membership.service'
    _description = 'Gym Membership Service'

    # ------------------------------------------------------------------
    # Dates
    # ------------------------------------------------------------------
    @api.model
    def compute_end_date(self, product_id, start_date):
        product = product_id if isinstance(product_id, models.BaseModel) else \
            self.env['product.product'].browse(product_id)
        start = fields.Date.to_date(start_date)
        if not product or not start:
            return False
        return self.env['gym.membership']._end_date_for(product, start)

    @api.model
    def compute_end_dates(self, product_ids, start_date):
        """Batch helper for the POS modal: {product_id: 'YYYY-MM-DD'}."""
        return {
            pid: fields.Date.to_string(self.compute_end_date(pid, start_date))
            for pid in product_ids
        }

    # ------------------------------------------------------------------
    # Coach slots
    # ------------------------------------------------------------------
    @api.model
    def _coach_working_hours(self, coach, branch, weekday):
        shifts = coach.coach_shift_ids.filtered(
            lambda s: s.day_of_week == str(weekday) and (not branch or s.branch_id == branch))
        return shifts

    @api.model
    def _coach_shift_map(self, coach, branch):
        """{weekday: [(start_hour, end_hour), ...]} of the coach shifts at `branch` (any branch if empty)."""
        shift_map = {}
        for shift in coach.coach_shift_ids:
            if branch and shift.branch_id != branch:
                continue
            shift_map.setdefault(int(shift.day_of_week), []).append((shift.start_hour, shift.end_hour))
        return shift_map

    @api.model
    def _plan_session_dates(self, coach, branch, start_date, total_sessions, hour, end_date=False,
                            shift_map=None):
        """Next `total_sessions` coach working days from start_date (skipping off-days)."""
        dates = []
        if not total_sessions:
            return dates
        horizon = max(coach.booking_horizon_days or 30, 1)
        last_day = end_date or (start_date + timedelta(days=horizon - 1))
        has_shifts = bool(coach.coach_shift_ids)
        if has_shifts and shift_map is None:
            shift_map = self._coach_shift_map(coach, branch)
        day = start_date
        while day <= last_day and len(dates) < total_sessions:
            if not has_shifts or any(
                    start <= hour and hour + 1 <= end for start, end in shift_map.get(day.weekday(), ())):
                dates.append(day)
            day += timedelta(days=1)
        return dates

    @api.model
    def _candidate_hours(self, coach, branch):
        if not coach or not coach.coach_shift_ids:
            return {'morning': list(MORNING_HOURS), 'evening': list(EVENING_HOURS)}
        hours = set()
        for shift in coach.coach_shift_ids.filtered(lambda s: not branch or s.branch_id == branch):
            h = shift.start_hour
            while h + 1 <= shift.end_hour:
                hours.add(h)
                h += 1
        return {
            'morning': sorted(h for h in hours if h < 14),
            'evening': sorted(h for h in hours if h >= 14),
        }

    @api.model
    def _branch_coaches(self, branch):
        coach_domain = [('is_coach', '=', True)]
        if branch:
            coach_domain.append(('allowed_branch_ids', 'in', branch.ids))
        # sudo: cashiers (no HR rights, branch-restricted) must see every coach and every booking
        return self.env['hr.employee'].sudo().search(coach_domain, order='name, id')

    @api.model
    def _package_last_day(self, coach, start, end):
        return end or (start + timedelta(days=max(coach.booking_horizon_days or 30, 1) - 1))

    @api.model
    def _coach_bookings(self, coaches, date_from, date_to):
        """{(coach_id, date): sessions} of all the coaches between two dates, read in one query.

        Bookings of every branch count: a coach booked elsewhere is not free.
        """
        bookings = {}
        if not coaches or not date_from or not date_to or date_to < date_from:
            return bookings
        sessions = self.env['gym.pt.session'].sudo().search_fetch([
            ('coach_id', 'in', coaches.ids),
            ('state', '!=', 'cancelled'),
            ('session_date', '>=', date_from),
            ('session_date', '<=', date_to),
        ], ['coach_id', 'partner_id', 'session_date', 'start_hour', 'end_hour', 'state'])
        for session in sessions:
            bookings.setdefault((session.coach_id.id, session.session_date), []).append(session)
        return bookings

    @api.model
    def _slot_conflicts(self, coach, branch, start, total_sessions, end, hour, shift_map, bookings):
        """(planned dates, [(date, session)]) of a package booked at `hour` (one conflict per day)."""
        dates = self._plan_session_dates(coach, branch, start, total_sessions or 1, hour, end,
                                         shift_map=shift_map)
        conflicts = []
        for day in dates:
            session = next((s for s in bookings.get((coach.id, day), ())
                            if s.start_hour < hour + 1 and s.end_hour > hour), None)
            if session:
                conflicts.append((day, session))
        return dates, conflicts

    @api.model
    def get_branch_coach_slots(self, branch_id, coach_id, start_date, total_sessions, end_date=False):
        """Coaches of the branch + morning/evening slots with conflict booleans."""
        branch = self.env['res.branch'].browse(branch_id) if branch_id else self.env['res.branch']
        coaches = self._branch_coaches(branch)
        result = {
            'coaches': [{'id': c.id, 'name': c.name} for c in coaches],
            'morning': [],
            'evening': [],
        }
        coach = self.env['hr.employee'].sudo().browse(coach_id) if coach_id else self.env['hr.employee']
        start = fields.Date.to_date(start_date) if start_date else fields.Date.context_today(self)
        end = fields.Date.to_date(end_date) if end_date else False
        if not coach:
            return result
        shift_map = self._coach_shift_map(coach, branch)
        bookings = self._coach_bookings(coach, start, self._package_last_day(coach, start, end))
        for shift_key, hours in self._candidate_hours(coach, branch).items():
            for hour in hours:
                dates, conflicts = self._slot_conflicts(
                    coach, branch, start, total_sessions, end, hour, shift_map, bookings)
                result[shift_key].append({
                    'hour': hour,
                    'label': f"{format_hour(hour)} - {format_hour(hour + 1)}",
                    'short_label': format_hour_short(hour),
                    'booked': bool(conflicts) or not dates,
                })
        return result

    @api.model
    def get_branch_coaches_schedule(self, branch_id, start_date, total_sessions, end_date=False,
                                    calendar_date=False):
        """Coach x 1-hour slot matrix of every coach of the branch (POS "View" calendar).

        * Package mode (no calendar_date): a cell is free when the coach can take the whole PT
          package at that hour (same rule as get_branch_coach_slots / assert_coach_slot_free).
        * Day mode (calendar_date='YYYY-MM-DD'): who is booked with whom on that day.

        All the bookings are read in one query, whatever the number of coaches.
        """
        Branch = self.env['res.branch']
        branch = Branch.browse(branch_id).exists() if branch_id else Branch
        coaches = self._branch_coaches(branch)
        coaches.coach_shift_ids.mapped('start_hour')  # prefetch every shift in one go
        start = fields.Date.to_date(start_date) if start_date else fields.Date.context_today(self)
        end = fields.Date.to_date(end_date) if end_date else False
        day = fields.Date.to_date(calendar_date) if calendar_date else False
        total = total_sessions or 1

        shift_maps = {c.id: self._coach_shift_map(c, branch) for c in coaches}
        candidates = {}
        hour_set = set(MORNING_HOURS) | set(EVENING_HOURS)
        for coach in coaches:
            cand = self._candidate_hours(coach, branch)
            candidates[coach.id] = set(cand['morning']) | set(cand['evening'])
            hour_set |= candidates[coach.id]
        hours = sorted(hour_set)
        labels = {h: (format_hour_short(h), f"{format_hour(h)} - {format_hour(h + 1)}") for h in hours}

        if day:
            date_from = date_to = day
        else:
            date_from = start
            date_to = max((self._package_last_day(c, start, end) for c in coaches), default=start)
        bookings = self._coach_bookings(coaches, date_from, date_to)
        states = dict(self.env['gym.pt.session']._fields['state']._description_selection(self.env))

        rows = []
        for coach in coaches:
            cells = []
            for hour in hours:
                cell = {
                    'hour': hour,
                    'short_label': labels[hour][0],
                    'label': labels[hour][1],
                    'on_shift': hour in candidates[coach.id],
                    'booked': False,
                    'conflict_count': 0,
                    'conflict_note': '',
                    'member_name': '',
                    'state': '',
                }
                if day:
                    if coach.coach_shift_ids:
                        cell['on_shift'] = cell['on_shift'] and any(
                            s <= hour and hour + 1 <= e for s, e in shift_maps[coach.id].get(day.weekday(), ()))
                    session = next((s for s in bookings.get((coach.id, day), ())
                                    if s.start_hour < hour + 1 and s.end_hour > hour), None)
                    if session:
                        member = session.partner_id.display_name or ''
                        cell.update(
                            booked=True, conflict_count=1, member_name=member, state=session.state,
                            conflict_note=f"{member} ({states.get(session.state, session.state)})")
                elif cell['on_shift']:
                    dates, conflicts = self._slot_conflicts(
                        coach, branch, start, total, end, hour, shift_maps[coach.id], bookings)
                    if not dates:
                        cell.update(booked=True, conflict_note=self.env._(
                            "No working day of the coach at this hour in the package period"))
                    elif conflicts:
                        first_day, first = conflicts[0]
                        member = first.partner_id.display_name or ''
                        cell.update(
                            booked=True, conflict_count=len(conflicts), member_name=member,
                            state=first.state,
                            conflict_note=self.env._(
                                "Booked (%(count)s day(s)): %(member)s (%(date)s)",
                                count=len(conflicts), member=member,
                                date=fields.Date.to_string(first_day)))
                cells.append(cell)
            rows.append({
                'coach_id': coach.id,
                'coach_name': coach.name,
                'free_count': sum(1 for c in cells if c['on_shift'] and not c['booked']),
                'cells': cells,
            })

        def hour_info(hour_list):
            return [{'hour': h, 'short_label': labels[h][0], 'label': labels[h][1]} for h in hour_list]

        return {
            'mode': 'day' if day else 'package',
            'date': fields.Date.to_string(day or start),
            'start_date': fields.Date.to_string(start),
            'end_date': fields.Date.to_string(end) if end else False,
            'total_sessions': total,
            'branch_id': branch.id or False,
            'hours': {
                'morning': hour_info([h for h in hours if h < 14]),
                'evening': hour_info([h for h in hours if h >= 14]),
            },
            'rows': rows,
        }

    @api.model
    def assert_coach_slot_free(self, branch_id, coach, product, start_date, end_date, slot_hour):
        """Raise ValidationError when the PT/class slot cannot be booked (shared by Sales and POS)."""
        tmpl = product.product_tmpl_id
        if tmpl.membership_type not in ('pt', 'class') or not tmpl.pt_total_sessions:
            return
        if not coach:
            raise ValidationError(self.env._("Please select a coach for %s.", product.display_name))
        slots = self.get_branch_coach_slots(
            branch_id, coach.id, start_date, tmpl.pt_total_sessions, end_date)
        slot = next((s for s in slots['morning'] + slots['evening'] if s['hour'] == slot_hour), None)
        if not slot:
            raise ValidationError(self.env._(
                "%(coach)s does not work at the selected slot for %(product)s.",
                coach=coach.name, product=product.display_name))
        if slot['booked']:
            raise ValidationError(self.env._(
                "%(coach)s is already booked at %(slot)s. Please choose another slot.",
                coach=coach.name, slot=slot['label']))
        return True

    @api.model
    def check_slots(self, branch_id, lines):
        """Validate the PT/class slots of POS order lines (dicts with product_id, coach_id,
        pt_slot_hour, membership_start_date, membership_end_date). Raises ValidationError."""
        for vals in lines or []:
            if not vals.get('product_id') or not vals.get('pt_slot_hour'):
                continue
            product = self.env['product.product'].browse(vals['product_id']).exists()
            if not product or not product.is_gym_membership:
                continue
            coach = self.env['hr.employee'].sudo().browse(vals.get('coach_id') or 0).exists()
            self.assert_coach_slot_free(
                branch_id, coach, product, vals.get('membership_start_date'),
                vals.get('membership_end_date'), vals['pt_slot_hour'])
        return True

    @api.model
    def resolve_allowed_branches(self, branch, requested_branches=None):
        """Enforce Ladies single-branch isolation and strip Ladies branches from Men's access."""
        Branch = self.env['res.branch']
        branch = branch or Branch
        requested = requested_branches if requested_branches is not None else Branch
        if branch and branch.is_ladies_branch:
            return branch
        non_ladies = requested.filtered(lambda b: not b.is_ladies_branch)
        if non_ladies:
            return non_ladies
        defaults = branch.default_allowed_branch_ids.filtered(lambda b: not b.is_ladies_branch) if branch else Branch
        return defaults or branch

    # ------------------------------------------------------------------
    # Finalize a sale (Sales Order confirmation or POS payment)
    # ------------------------------------------------------------------
    @api.model
    def finalize_membership_sale(self, partner, product, start_date, allowed_branches=None,
                                 branch=None, coach=None, slot_hour=0.0, amount_paid=0.0,
                                 sale_line=None, pos_line_id=False, invoice=None):
        """Create gym.membership, generate PT sessions, update member, trigger gate sync."""
        # The caller may be a branch cashier without write rights on contacts: a paid sale must
        # always create its membership, so work on sudo copies of the records handed in.
        partner = partner.sudo()
        product = product.sudo()
        Membership = self.env['gym.membership'].sudo()
        branch = branch or self.env['res.branch']
        allowed_branches = self.resolve_allowed_branches(branch, allowed_branches)
        coach = coach or self.env['hr.employee']
        start = fields.Date.to_date(start_date) or fields.Date.context_today(self)

        if not partner.is_gym_member:
            partner.is_gym_member = True

        membership = Membership.create({
            'partner_id': partner.id,
            'product_id': product.id,
            'start_date': start,
            'branch_id': branch.id or False,
            'allowed_branch_ids': [(6, 0, allowed_branches.ids)],
            'coach_id': coach.id or False,
            'pt_slot_hour': slot_hour or 0.0,
            'amount_paid': amount_paid,
            'sale_line_id': sale_line.id if sale_line else False,
            'pos_order_line_id': pos_line_id or False,
            'invoice_id': invoice.id if invoice else False,
        })

        tmpl = product.product_tmpl_id
        if tmpl.membership_type in ('pt', 'class') and coach and tmpl.pt_total_sessions:
            self._generate_pt_sessions(membership, tmpl.pt_total_sessions)

        partner_vals = {}
        current = partner.current_membership_id
        if tmpl.membership_type == 'gym' or not current or current.state not in ('active', 'frozen'):
            partner_vals['current_membership_id'] = membership.id
        if allowed_branches:
            partner_vals['allowed_branch_ids'] = [(6, 0, allowed_branches.ids)]
        if partner_vals:
            partner.write(partner_vals)

        if tmpl.membership_type == 'gym' or partner.current_membership_id == membership:
            membership._gym_gate_push()
        return membership

    @api.model
    def _generate_pt_sessions(self, membership, total_sessions):
        Session = self.env['gym.pt.session']
        coach, branch, hour = membership.coach_id, membership.branch_id, membership.pt_slot_hour
        dates = self._plan_session_dates(coach, branch, membership.start_date, total_sessions, hour,
                                         membership.end_date)
        vals_list = [{
            'partner_id': membership.partner_id.id,
            'coach_id': coach.id,
            'branch_id': branch.id or False,
            'membership_id': membership.id,
            'session_date': day,
            'start_hour': hour,
            'end_hour': hour + 1,
            'session_number': idx,
        } for idx, day in enumerate(dates, start=1)]
        try:
            with self.env.cr.savepoint():
                Session.create(vals_list)
        except ValidationError as err:
            _logger.warning("PT session generation conflict for %s: %s", membership.name, err)
            membership.message_post(body=self.env._(
                "PT sessions could not be generated automatically (slot conflict): %s", err))
            membership.activity_schedule(
                'mail.mail_activity_data_todo',
                summary=self.env._("Reschedule PT sessions (coach slot conflict)"))
        if len(dates) < total_sessions:
            membership.message_post(body=self.env._(
                "Only %(n)s of %(total)s PT sessions fit in the coach schedule before the end date.",
                n=len(dates), total=total_sessions))
