import logging
from datetime import datetime, timedelta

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
                            shift_map=None, duration=1.0):
        """Next `total_sessions` coach working days from start_date (skipping off-days)."""
        dates = []
        if not total_sessions:
            return dates
        duration = max(duration or 1.0, 0.5)
        horizon = max(coach.booking_horizon_days or 30, 1)
        last_day = end_date or (start_date + timedelta(days=horizon - 1))
        has_shifts = bool(coach.coach_shift_ids)
        if has_shifts and shift_map is None:
            shift_map = self._coach_shift_map(coach, branch)
        gym_tz = self.env['gym.pt.session']._tz()
        now_local = datetime.now(gym_tz)
        today_local = now_local.date()
        day = start_date
        if day == today_local and (now_local.hour + now_local.minute / 60.0) >= hour:
            day = day + timedelta(days=1)
            if last_day:
                last_day = last_day + timedelta(days=1)
        # Allow extending up to 7 grace days so all contracted sessions fit despite off-days / same-day rollover
        max_limit = (last_day + timedelta(days=7)) if last_day else (start_date + timedelta(days=horizon + 7))
        while day <= max_limit and len(dates) < total_sessions:
            if not has_shifts or any(
                    start <= hour and hour + duration <= end for start, end in shift_map.get(day.weekday(), ())):
                dates.append(day)
            day += timedelta(days=1)
        return dates

    @api.model
    def _candidate_hours(self, coach, branch, duration=1.0):
        duration = max(duration or 1.0, 0.5)
        if not coach or not coach.coach_shift_ids:
            return {'morning': list(MORNING_HOURS), 'evening': list(EVENING_HOURS)}
        hours = set()
        for shift in coach.coach_shift_ids.filtered(lambda s: not branch or s.branch_id == branch):
            h = shift.start_hour
            while h + duration <= shift.end_hour:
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
    def _slot_conflicts(self, coach, branch, start, total_sessions, end, hour, shift_map, bookings, duration=1.0):
        """(planned dates, [(date, session)]) of a package booked at `hour` (one conflict per day)."""
        duration = max(duration or 1.0, 0.5)
        dates = self._plan_session_dates(coach, branch, start, total_sessions or 1, hour, end,
                                         shift_map=shift_map, duration=duration)
        conflicts = []
        for day in dates:
            session = next((s for s in bookings.get((coach.id, day), ())
                            if s.start_hour < hour + duration and s.end_hour > hour), None)
            if session:
                conflicts.append((day, session))
        return dates, conflicts

    @api.model
    def get_branch_coach_slots(self, branch_id, coach_id, start_date, total_sessions, end_date=False,
                               session_duration=1.0):
        """Coaches of the branch + morning/evening slots with conflict booleans."""
        duration = max(session_duration or 1.0, 0.5)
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
        for shift_key, hours in self._candidate_hours(coach, branch, duration=duration).items():
            for hour in hours:
                dates, conflicts = self._slot_conflicts(
                    coach, branch, start, total_sessions, end, hour, shift_map, bookings, duration=duration)
                short = format_hour_short(hour) if duration == 1.0 else \
                    f"{format_hour_short(hour)} - {format_hour_short(hour + duration)}"
                result[shift_key].append({
                    'hour': hour,
                    'label': f"{format_hour(hour)} - {format_hour(hour + duration)}",
                    'short_label': short,
                    'booked': bool(conflicts) or not dates,
                })
        return result

    @api.model
    def get_branch_coaches_overview(self, branch_id, start_date, total_sessions, end_date=False,
                                    session_duration=1.0):
        """Fast single-RPC availability matrix of every coach at a branch for POS quick pick."""
        duration = max(session_duration or 1.0, 0.5)
        branch = self.env['res.branch'].browse(branch_id) if branch_id else self.env['res.branch']
        coaches = self._branch_coaches(branch)
        start = fields.Date.to_date(start_date) if start_date else fields.Date.context_today(self)
        end = fields.Date.to_date(end_date) if end_date else False
        if not coaches:
            return {'hours': [], 'coaches': []}

        max_last = max(self._package_last_day(c, start, end) for c in coaches)
        bookings = self._coach_bookings(coaches, start, max_last)

        coach_hours = {}
        all_hours = set()
        for coach in coaches:
            cand = self._candidate_hours(coach, branch, duration=duration)
            hrs = cand['morning'] + cand['evening']
            coach_hours[coach.id] = hrs
            all_hours.update(hrs)

        sorted_hours = sorted(all_hours)
        hours_meta = [{
            'hour': h,
            'short_label': format_hour_short(h) if duration == 1.0 else
                f"{format_hour_short(h)}-{format_hour_short(h + duration)}",
            'label': f"{format_hour(h)} - {format_hour(h + duration)}",
        } for h in sorted_hours]

        coach_rows = []
        for coach in coaches:
            shift_map = self._coach_shift_map(coach, branch)
            allowed = set(coach_hours.get(coach.id, []))
            slots_by_hour = {}
            free_count = 0
            for h in sorted_hours:
                key = str(int(h)) if float(h).is_integer() else str(h)
                if h not in allowed:
                    slots_by_hour[key] = 'off'
                    continue
                dates, conflicts = self._slot_conflicts(
                    coach, branch, start, total_sessions, end, h, shift_map, bookings, duration=duration)
                if not dates or conflicts:
                    slots_by_hour[key] = 'booked'
                else:
                    slots_by_hour[key] = 'free'
                    free_count += 1
            coach_rows.append({
                'id': coach.id,
                'name': coach.name,
                'free_count': free_count,
                'slots': slots_by_hour,
            })
        return {'hours': hours_meta, 'coaches': coach_rows}

    @api.model
    def assert_coach_slot_free(self, branch_id, coach, product, start_date, end_date, slot_hour):
        """Raise ValidationError when the PT/class slot cannot be booked (shared by Sales and POS)."""
        tmpl = product.product_tmpl_id
        if tmpl.membership_type not in ('pt', 'class') or not tmpl.pt_total_sessions:
            return
        if not coach:
            raise ValidationError(self.env._("Please select a coach for %s.", product.display_name))
        duration = tmpl.pt_session_duration or 1.0
        slots = self.get_branch_coach_slots(
            branch_id, coach.id, start_date, tmpl.pt_total_sessions, end_date, session_duration=duration)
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

    @api.model
    def assert_member_gender_allowed(self, partner, branch=None, allowed_branches=None):
        """Require member gender on membership/PT sales and enforce branch Allowed Gender policies."""
        partner = partner if isinstance(partner, models.BaseModel) else (
            self.env['res.partner'].sudo().browse(partner or 0).exists())
        if not partner:
            raise ValidationError(self.env._("Please select a member (customer)."))
        if not partner.gender:
            raise ValidationError(self.env._(
                "Please set Gender (Male or Female) on %(member)s before selling a membership or PT package.",
                member=partner.display_name))
        branch = branch if isinstance(branch, models.BaseModel) else (
            self.env['res.branch'].browse(branch or 0).exists())
        allowed = allowed_branches if isinstance(allowed_branches, models.BaseModel) else (
            self.env['res.branch'].browse(allowed_branches or []).exists())
        branches_to_check = (branch | allowed) if (branch or allowed) else self.env['res.branch']
        for b in branches_to_check:
            policy = b._effective_allowed_gender()
            if policy == 'female' and partner.gender != 'female':
                raise ValidationError(self.env._(
                    "Only female members can enroll at a Ladies branch."))
            if policy == 'male' and partner.gender != 'male':
                raise ValidationError(self.env._(
                    "Only male members can enroll at a Men's branch."))
        return True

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
        self.assert_member_gender_allowed(partner, branch, allowed_branches)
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
        duration = max(membership.product_id.product_tmpl_id.pt_session_duration or 1.0, 0.5)
        dates = self._plan_session_dates(coach, branch, membership.start_date, total_sessions, hour,
                                         membership.end_date, duration=duration)
        if dates and membership.end_date and dates[-1] > membership.end_date:
            membership.end_date = dates[-1]
        vals_list = [{
            'partner_id': membership.partner_id.id,
            'coach_id': coach.id,
            'branch_id': branch.id or False,
            'membership_id': membership.id,
            'session_date': day,
            'start_hour': hour,
            'end_hour': hour + duration,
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
