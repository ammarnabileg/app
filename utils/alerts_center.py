"""مركز الإشعارات: كل اللي محتاج حد ياخد باله منه، في صفحة واحدة.

كل قسم بيتحسب لوحده، ولو وقع ما يوقّعش الصفحة (القسم يتعرض فاضي ومعاه الخطأ).
وكل قسم ليه صلاحية: اللي مالوش الصلاحية مايشوفش القسم.

الأقسام:
- stopped_punches: موظف موقوف/منتهية خدمته لسه بيبصم (utils/stopped_punch_alerts).
- data_issues: أخطاء بيانات زي اللي اتلقت يدويًا: إنهاء خدمة مكرّر، تاريخ نهاية
  قبل التعيين، موظف موقوف من غير إنهاء خدمة.
- device_clock: أجهزة ساعتها مش مضبوطة.
- new_device_employees: موظفين جداد من أجهزة البصمة ناقص بياناتهم.
- documents: وثائق منتهية أو قربت.
- late: متأخرين النهارده.
- mine: إشعاراتي (جدول notifications).
"""
import logging

log = logging.getLogger(__name__)

SEV_ORDER = {'danger': 0, 'warning': 1, 'info': 2}


def _safe(fn, conn):
    try:
        return fn(conn), None
    except Exception as e:  # قسم واقع مايوقّعش الصفحة
        log.exception('alerts section failed')
        return [], str(e)


def _stopped(conn):
    from utils import stopped_punch_alerts as spa
    sev = {'no_eos': 'danger', 'before_eos': 'warning', 'after_eos': 'info'}
    out = []
    for it in spa.pending(conn):
        out.append({'severity': sev[it['kind']],
                    'title': f"{it['name']} ({it['number']})",
                    'text': it['text'],
                    'meta': f"{it['count']} بصمة في {it['days']} يوم · من {it['first']} لحد {it['last']}"
                            + (f" · {'، '.join(it['devices'])}" if it['devices'] else '')
                            + (f" · آخر يوم خدمة {it['end_of_service_date']}" if it['end_of_service_date'] else ''),
                    'link': f"/employees/edit/{it['id']}",
                    'stopped': it})
    return out


def _data_issues(conn):
    out = []
    has_eos = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='end_of_service_records'").fetchone()
    if has_eos:
        for r in conn.execute('''SELECT e.id, e.employee_number, e.name, COUNT(*) n
                                   FROM end_of_service_records r JOIN employees e ON e.id = r.employee_id
                                  GROUP BY r.employee_id HAVING COUNT(*) > 1'''):
            out.append({'severity': 'danger', 'title': f"{r['name']} ({r['employee_number']})",
                        'text': f"له {r['n']} سجلات إنهاء خدمة — واحد بس هو الصح، ألغِ الباقي",
                        'meta': '', 'link': '/eos/list'})
    for r in conn.execute('''SELECT id, employee_number, name, hire_date, end_of_service_date FROM employees
                              WHERE COALESCE(end_of_service_date,'') != '' AND COALESCE(hire_date,'') != ''
                                AND end_of_service_date < hire_date'''):
        out.append({'severity': 'danger', 'title': f"{r['name']} ({r['employee_number']})",
                    'text': 'تاريخ إنهاء الخدمة قبل تاريخ التعيين',
                    'meta': f"تعيين {r['hire_date']} · نهاية خدمة {r['end_of_service_date']}",
                    'link': f"/employees/edit/{r['id']}"})
    q = '''SELECT id, employee_number, name FROM employees
            WHERE COALESCE(is_active,1) = 0 AND COALESCE(end_of_service_date,'') = '' '''
    if has_eos:
        q += ' AND id NOT IN (SELECT employee_id FROM end_of_service_records)'
    for r in conn.execute(q):
        out.append({'severity': 'warning', 'title': f"{r['name']} ({r['employee_number']})",
                    'text': 'موقوف من غير إنهاء خدمة — لو ساب اعمله إنهاء خدمة، ولو لسه شغال فعّله',
                    'meta': '', 'link': f"/employees/edit/{r['id']}"})
    return out


def _clock(conn):
    from utils import device_clock as dc
    dc.ensure_schema(conn)
    out = []
    for r in conn.execute('''SELECT id, device_name, device_ip, clock_skew_seconds, clock_checked_at
                               FROM fingerprint_devices WHERE COALESCE(is_active,1) = 1
                                AND clock_skew_seconds IS NOT NULL'''):
        if abs(r['clock_skew_seconds']) > dc.SKEW_MIN_SECONDS:
            out.append({'severity': 'warning' if abs(r['clock_skew_seconds']) < 3600 else 'danger',
                        'title': f"{r['device_name']} ({r['device_ip'] or ''})",
                        'text': 'ساعة الجهاز ' + dc.skew_label(r['clock_skew_seconds']) + ' — البصمات بتتسجل بوقت غلط',
                        'meta': f"آخر قياس {r['clock_checked_at'] or ''}", 'link': '/settings'})
    return out


def _new_dev(conn):
    from utils import device_new_employees as dne
    return [{'severity': 'info', 'title': f"{it['name']} ({it['number']})",
             'text': 'موظف جديد من جهاز البصمة — أكمل بياناته',
             'meta': ' · '.join(x for x in (it['device'], it['location'], it['created']) if x),
             'link': f"/employees/edit/{it['id']}"} for it in dne.open_items(conn, limit=200)]


def _docs(conn):
    from utils.document_utils import get_document_expiry_alerts
    out = []
    for a in get_document_expiry_alerts():
        out.append({'severity': a.get('severity', 'warning'), 'title': a['message'],
                    'text': '', 'meta': '', 'link': '/documents'})
    return out


def _late(conn):
    from utils.salary_utils import get_late_arrival_alerts
    from utils.auth import get_allowed_department_name
    alerts = get_late_arrival_alerts(conn)
    dept = get_allowed_department_name()
    if dept:
        alerts = [a for a in alerts if a.get('department') == dept]
    return [{'severity': 'info', 'title': f"{a['name']} ({a['employee_number']})",
             'text': f"متأخر {a['late_minutes']} دقيقة النهارده",
             'meta': f"حضر {a['check_in']} · الوردية {a['shift_start']}" + (f" · {a['department']}" if a.get('department') else ''),
             'link': '/fingerprint/late_two_days'} for a in alerts]


def _mine(conn, user_id):
    from utils import notifications as nt
    nt.init_schema(conn)
    rows = conn.execute('SELECT id, title, body, is_read, created_at FROM notifications '
                        'WHERE user_id = ? ORDER BY id DESC LIMIT 100', (user_id,)).fetchall()
    return [{'severity': 'info' if r['is_read'] else 'warning', 'title': r['title'], 'text': r['body'] or '',
             'meta': r['created_at'] + ('' if r['is_read'] else ' · جديد'), 'link': ''} for r in rows]


# (المفتاح، العنوان، الأيقونة، صلاحيات — واحدة تكفي، الدالة)
SECTIONS = [
    ('stopped_punches', 'موظفون موقوفون أو منتهية خدمتهم لسه بيبصموا', 'fa-user-slash',
     ('attendance.devices', 'employee.edit'), _stopped),
    ('data_issues', 'أخطاء في بيانات الموظفين وإنهاء الخدمة', 'fa-triangle-exclamation',
     ('employee.edit', 'page.eos'), _data_issues),
    ('device_clock', 'ساعة أجهزة البصمة', 'fa-clock', ('attendance.devices', 'admin.settings'), _clock),
    ('new_device_employees', 'موظفون جدد من أجهزة البصمة', 'fa-user-plus', ('employee.edit',), _new_dev),
    ('documents', 'الوثائق المنتهية أو القريبة من الانتهاء', 'fa-file-alt', ('employee.view', 'employee.edit'), _docs),
    ('late', 'تأخير اليوم', 'fa-bell', ('attendance.view',), _late),
]


def collect(conn, can, user_id):
    """`can(perm)` ← هل للمستخدم الصلاحية. يُرجع أقسامًا مرتبة: الأخطر الأول."""
    out = []
    for key, title, icon, perms, fn in SECTIONS:
        if not any(can(p) for p in perms):
            continue
        items, err = _safe(fn, conn)
        items.sort(key=lambda i: SEV_ORDER.get(i['severity'], 3))
        out.append({'key': key, 'title': title, 'icon': icon, 'items': items, 'error': err})
    items, err = _safe(lambda c: _mine(c, user_id), conn)
    out.append({'key': 'mine', 'title': 'إشعاراتي', 'icon': 'fa-inbox', 'items': items, 'error': err})
    worst = lambda s: min([SEV_ORDER.get(i['severity'], 3) for i in s['items']] or [9])
    out.sort(key=worst)
    return out
