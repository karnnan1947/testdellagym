{
    'name': 'Dallah Gym - ZKTeco Turnstiles (ZKBio CVSecurity & Direct ADMS)',
    'version': '20.0.1.2.0',
    'category': 'Technical/Hardware Integration',
    'summary': 'ZKTeco ProFace X [P] turnstiles through a central ZKBio CVSecurity 6.0.0_R server, a '
               'branch ZKBio server or direct ADMS push terminals, with retry queue and check-in sync.',
    'description': """
Non-Blocking Biometric Connector for ZKTeco ProFace X [P] Face & Palm Turnstiles (DES00145).
Per-branch connection: Allied's central ZKBio CVSecurity 6.0.0_R server (Static IP / DDNS / URL),
a dedicated branch ZKBio server, or direct terminals pushing to Odoo over the ADMS iclock protocol,
with Retry Queue Protection and Check-in Log Synchronization.
    """,
    'author': 'AGM Global Services',
    'website': 'https://www.agmglobal.co/',
    'license': 'OPL-1',
    'depends': ['dallah_gym_core', 'hr'],
    'external_dependencies': {'python': ['requests']},
    'data': [
        'security/ir.access.csv',
        'data/ir_cron_zkbio.xml',
        'views/res_config_settings_views.xml',
        'views/res_branch_views.xml',
        'views/zkbio_sync_queue_views.xml',
        'views/zkbio_device_views.xml',
        'views/hr_employee_views.xml',
        'views/gym_member_checkin_views.xml',
    ],
    'installable': True,
    'application': False,
}
