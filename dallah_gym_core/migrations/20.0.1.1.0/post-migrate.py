from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """PT session calendar datetimes are now computed in the gym timezone (not the creating
    user's): recompute the stored start / stop datetimes of every existing session."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    Session = env['gym.pt.session'].with_context(active_test=False)
    sessions = Session.search([])
    for field_name in ('start_datetime', 'stop_datetime'):
        env.add_to_compute(Session._fields[field_name], sessions)
    env.flush_all()
