"""القائمة الجانبية ومسار الصفحة (breadcrumb) من مصدرٍ واحد.

GROUPS: العناوين الرئيسية وتحت كل عنوان صفحاته، بشرط ظهور كل بند.
PARENTS: الصفحات التي ليست في القائمة (تُفتح من زرٍّ داخل صفحة أخرى)
وأبوها، حتى يعرف المستخدم أين هو: يظهر المسار أعلى الصفحة، ويبقى
العنوان والبند الأب مفتوحين ومعلَّمين في القائمة.
"""
from flask import g, request, session, url_for
from flask_babel import gettext


def _t(label):
    """نص البند: مفتاح ترجمة، أو (مفتاح، نصٌّ بديل)، أو نصٌّ عربي مباشر."""
    if isinstance(label, tuple):
        key, fallback = label
        v = gettext(key)
        return fallback if v == key else v
    return gettext(label)


class _Ctx:
    def __init__(self, can, admin, field_on):
        self.can, self.admin, self.field = can, admin, field_on


def route_perms(endpoint):
    """صلاحيات الصفحة نفسها كما في مسارها (require_permission)، لا كما يُخمَّن.

    القائمة والتبويبات تقرأ من هنا، فلا يظهر رابطٌ يرفضه مساره، ولا يُخفى
    رابطٌ يفتحه. (كانت شروط القائمة مكتوبة يدويًا فاختلفت عن المسارات:
    «إعدادات الإجازات» تظهر بصلاحية الإجازات وتُفتح بصلاحية «العقود».)
    """
    from flask import current_app
    cache = current_app.extensions.setdefault('menu_route_perms', {})
    if endpoint in cache:
        return cache[endpoint]
    fn, perms, n = current_app.view_functions.get(endpoint), [], 0
    while fn is not None and n < 15:
        n += 1
        code = getattr(fn, '__code__', None)
        if code is not None and fn.__closure__:
            cells = dict(zip(code.co_freevars, fn.__closure__))
            try:
                if 'permission_code' in cells:
                    perms.append(cells['permission_code'].cell_contents)
                elif 'permission_codes' in cells:
                    perms.append(tuple(cells['permission_codes'].cell_contents))
            except ValueError:
                pass
        fn = getattr(fn, '__wrapped__', None)
    cache[endpoint] = perms
    return perms


def allowed(endpoint, can):
    """هل يفتح المستخدم هذا المسار؟ (كل شرط؛ والشرط المركّب: واحدة منه تكفي)."""
    return all(any(can(x) for x in p) if isinstance(p, tuple) else can(p)
               for p in route_perms(endpoint))


def _page(endpoint):
    return lambda c: allowed(endpoint, c.can)


def _any(*perms):
    return lambda c: any(c.can(p) for p in perms)


def _p(perm):
    return lambda c: c.can(perm)


# (المسار، الأيقونة، النص، شرط الظهور، صنف إضافي)
GROUPS = [
    ('menuHr', 'fa-users', 'sec.hr', [
        ('employee.employees', 'fa-users', 'nav.employees', _page('employee.employees'), ''),
        ('employee.employee_profile', 'fa-id-card', 'nav.employee_profile', _page('employee.employee_profile'), ''),
        ('contract.index', 'fa-file-signature', 'نظام العقود', _page('contract.index'), ''),
        ('employee.manage_structure', 'fa-sitemap', 'x.manage_departments_positions', _page('employee.manage_structure'), ''),
        ('employee.org_chart', 'fa-project-diagram', 'x.org_chart', _page('employee.org_chart'), ''),
        ('shift.index', 'fa-business-time', 'nav.shift_types', _page('shift.index'), ''),
        ('manpower.index', 'fa-file-invoice-dollar', 'x.mp_title', _page('manpower.index'), ''),
        ('eos.terminate_employee', 'fa-sign-out-alt', 'x.terminate_employee_service', _page('eos.terminate_employee'), ''),
        ('eos.list_eos', 'fa-history', 'x.terminated_employees_log', _page('eos.list_eos'), ''),
    ]),
    # المناديب: وحدة اختيارية وتختفي بإطفائها. مكانها مع شاشات الحضور
    # اليومية، لا مع الأدوار والنسخ الاحتياطي في «النظام»، لأن «متابعة
    # المناديب» تُفتح كل صباح. و«المحطات وخطة المناديب» تكتب الخطة، فهي
    # للمسؤول وحده.
    ('menuAtt', 'fa-fingerprint', 'menu.attendance', [
        ('attendance.fingerprint', 'fa-fingerprint', 'nav.fingerprint', _page('attendance.fingerprint'), ''),
        ('attendance.punches_log', 'fa-stream', 'سجل الحركات', _page('attendance.punches_log'), ''),
        ('attendance.devices', 'fa-hdd', 'أجهزة البصمة', _page('attendance.devices'), ''),
        ('first_last.index', 'fa-clock', 'x.fl_title', _page('first_last.index'), ''),
        ('attendance_excuses.index', 'fa-clipboard-check', 'nav.attendance_excuses', _page('attendance_excuses.index'), ''),
        ('payroll.hourly_perms_page', 'fa-stopwatch', 'x.hourly_perms_menu', _page('payroll.hourly_perms_page'), ''),
        ('attendance.oracle_control', 'fa-database', 'nav.oracle', _page('attendance.oracle_control'), ''),
        ('field.monitor', 'fa-route', 'متابعة المناديب', lambda c: c.field, ''),
        ('field.setup', 'fa-map-pin', 'المحطات وخطة المناديب', lambda c: c.field and c.can('admin.settings'), ''),
    ]),
    ('menuLeave', 'fa-calendar-alt', 'x.leave_management', [
        ('leave.leaves', 'fa-calendar-alt', 'nav.leaves', _page('leave.leaves'), ''),
        ('leave.my_approvals', 'fa-check-double', ('nav.my_approvals', 'موافقاتي'),
         _any('leave.view', 'leave.manage', 'leave.settings', 'attendance.view'), ''),
        ('leave.leave_cancellations', 'fa-cut', 'nav.leave_cancellations', _page('leave.leave_cancellations'), ''),
        ('leave.leave_balance_page', 'fa-wallet', 'x.leave_balance_menu', _page('leave.leave_balance_page'), ''),
        ('leave.official_holidays', 'fa-calendar-check', 'nav.official_holidays', _page('leave.official_holidays'), ''),
        ('leave_settings.index', 'fa-sliders-h', 'nav.leave_settings', _page('leave_settings.index'), ''),
    ]),
    ('menuPay', 'fa-money-bill-wave', 'sec.pay', [
        ('payroll.hours_approval', 'fa-user-clock', 'x.hours_approval', _page('payroll.hours_approval'), ''),
        ('payroll.overtime_approvals', 'fa-user-clock', 'موافقات الإضافي', _page('payroll.overtime_approvals'), ''),
        ('payroll.comp_rest', 'fa-bed', 'الراحة البديلة', _page('payroll.comp_rest'), ''),
        ('payroll.monthly_sheet', 'fa-file-invoice-dollar', 'x.payroll_monthly', _page('payroll.monthly_sheet'), ''),
        ('payroll.transactions', 'fa-exchange-alt', 'x.payroll_tx', _page('payroll.transactions'), ''),
        ('payroll.loans', 'fa-hand-holding-usd', 'x.payroll_loans', _page('payroll.loans'), ''),
        ('payroll.deduction_balances', 'fa-balance-scale', 'خصومات لم تُنفَّذ', _page('payroll.deduction_balances'), ''),
        ('payroll.penalty_fund_register', 'fa-piggy-bank', 'صندوق حصيلة الجزاءات', _page('payroll.penalty_fund_register'), ''),
        ('payroll.ledger_page', 'fa-book', 'x.ledger_menu', _page('payroll.ledger_page'), ''),
        ('payroll.employee_history_page', 'fa-user-clock', 'x.emp_history_menu', _page('payroll.employee_history_page'), ''),
        ('payroll.policies_page', 'fa-sliders-h', 'سياسات الحضور والرواتب', _page('payroll.policies_page'), ''),
    ]),
    ('menuRep', 'fa-chart-pie', 'sec.rep', [
        ('report.reports', 'fa-chart-bar', ('nav.reports_general', 'التقارير العامة'), _page('report.reports'), ''),
        ('payroll.payroll_reports', 'fa-file-invoice-dollar', 'تقارير الرواتب', _page('payroll.payroll_reports'), ''),
        ('report.presence_daily_report', 'fa-user-clock', 'x.presence_report', _page('report.presence_daily_report'), ''),
        ('report.monthly_presence_report_page', 'fa-calendar-check', 'x.monthly_presence_report', _page('report.monthly_presence_report_page'), ''),
        ('report.fingerprint_attendance', 'fa-clock', 'x.monthly_attendance_summary', _page('report.fingerprint_attendance'), ''),
        ('report.custom_fingerprint_attendance', 'fa-calendar-alt', 'x.attendance_report_custom', _page('report.custom_fingerprint_attendance'), ''),
        ('report.custom_employees_report_page', 'fa-file-invoice-dollar', 'x.comprehensive_report_custom', _page('report.custom_employees_report_page'), ''),
        ('document.documents', 'fa-file-alt', 'nav.documents', _page('document.documents'), ''),
    ]),
    # النسخ الاحتياطي والعمليات الحساسة: للمسؤول وحده، والمسار نفسه
    # يتحقّق من ذلك ولا يكتفي بإخفاء الرابط.
    ('menuSys', 'fa-cog', 'sec.sys', [
        ('main.alerts_center', 'fa-bell', 'مركز الإشعارات', _page('main.alerts_center'), ''),
        ('main.settings', 'fa-cog', 'nav.settings', _page('main.settings'), ''),
        ('branch.branches_list', 'fa-code-branch', 'إدارة الفروع', _page('branch.branches_list'), ''),
        ('admin.users_list', 'fa-users-cog', 'nav.users', _page('admin.users_list'), ''),
        ('admin.roles_list', 'fa-id-card', 'nav.roles', _page('admin.roles_list'), ''),
        ('translation.index', 'fa-language', 'nav.translations', _page('translation.index'), ''),
        ('admin.admin_cleanup', 'fa-broom', 'تنظيف السجلات', _page('admin.admin_cleanup'), ''),
        ('backup.index', 'fa-database', 'النسخ الاحتياطي', _p('admin.danger'), ''),
        ('sensitive.index', 'fa-shield-halved', 'العمليات الحساسة', _page('sensitive.index'), 'text-danger'),
    ]),
]

# صفحة فرعية ← الصفحة التي تُفتح منها
PARENTS = {
    # الموظفون
    'employee.add_employee': 'employee.employees',
    'employee.edit_employee': 'employee.employees',
    'employee.import_employees': 'employee.employees',
    'employee.data_gaps': 'employee.employees',
    'employee.device_new_employees_page': 'employee.employees',
    'eos.print_eos': 'eos.list_eos',
    'eos.cancel_eos': 'eos.list_eos',
    'manpower.print_view': 'manpower.index',
    # الحضور والأجهزة
    'report.fingerprint_sync_logs': 'attendance.fingerprint',
    'attendance.upload_users_page': 'attendance.devices',
    'attendance.sync_from_device': 'attendance.devices',
    'attendance.device_access_page': 'attendance.devices',
    'attendance.device_access_print': 'attendance.device_access_page',
    'attendance.device_lookup_page': 'attendance.devices',
    'attendance.punch_shift_page': 'attendance.devices',
    'attendance.fingerprint_settings_page': 'attendance.devices',
    'adms_mgr.adms_commands_view': 'attendance.devices',
    'first_last.print_view': 'first_last.index',
    'attendance.oracle_check': 'attendance.oracle_control',
    'attendance.oracle_history': 'attendance.oracle_control',
    'attendance.sync_queue': 'attendance.oracle_control',
    'attendance.punch_reconcile_page': 'attendance.oracle_control',
    # الرواتب
    'payroll.hours_approval_print': 'payroll.hours_approval',
    'payroll.monthly_print': 'payroll.monthly_sheet',
    'payroll.monthly_sheet_print': 'payroll.monthly_sheet',
    'payroll.payslips': 'payroll.monthly_sheet',
    'payroll.employee_history_print': 'payroll.employee_history_page',
    # التقارير
    'report.smart_reports_page': 'report.reports',
    'report.smart_reports_daily': 'report.smart_reports_page',
    'report.smart_reports_monthly': 'report.smart_reports_page',
    'report.smart_reports_range': 'report.smart_reports_page',
    'report.late_two_days': 'report.reports',
    'report.employee_report_page': 'report.reports',
    'report.monthly_employees_report_page': 'report.reports',
    'report.detailed_salary_report': 'report.reports',
    'document.edit_document': 'document.documents',
    # النظام
    'admin.role_permissions': 'admin.roles_list',
    'labor_law.check': 'main.settings',
    'main.setup_wizard': 'main.settings',
}

# تبويبات العائلات: صفحاتٌ متقاربة تُعرض كتبويبات أعلى كلٍّ منها، بدل أزرار
# «العودة» والروابط المتفرقة في رأس كل صفحة.
# (المسار، الأيقونة، النص، الصلاحية، مساراتٌ أخرى تُعلِّم هذا التبويب)
TABS = {
    'devices': [
        ('attendance.devices', 'fa-hdd', 'الأجهزة', 'attendance.devices', ()),
        ('attendance.device_access_page', 'fa-user-lock', 'من يبصم وأين', 'attendance.devices',
         ('attendance.device_access_print',)),
        ('attendance.fingerprint_settings_page', 'fa-sliders-h', 'إعدادات البصمة', 'attendance.devices', ()),
        ('attendance.upload_users_page', 'fa-users-cog', 'مستخدمو الأجهزة', 'attendance.devices',
         ('attendance.sync_from_device',)),
        ('attendance.device_lookup_page', 'fa-search', 'استعلام من الجهاز', 'attendance.devices', ()),
        ('attendance.punch_shift_page', 'fa-history', 'تصحيح وقت البصمات', 'attendance.devices', ()),
        ('adms_mgr.adms_commands_view', 'fa-terminal', 'أوامر ADMS', 'attendance.devices', ()),
    ],
    'oracle': [
        ('attendance.oracle_control', 'fa-database', 'مركز أوراكل', 'page.oracle_control', ()),
        ('attendance.punch_reconcile_page', 'fa-user-check', 'تسوية البصمة', 'page.oracle_control', ()),
        ('attendance.oracle_check', 'fa-clipboard-check', 'فحص أوراكل', 'page.oracle_control', ()),
        ('attendance.oracle_history', 'fa-history', 'سجل المزامنة', 'attendance.view', ()),
        ('attendance.sync_queue', 'fa-list-ol', 'طابور المزامنة', 'attendance.view', ()),
    ],
}


def tabs_for(endpoint, can):
    """تبويبات العائلة التي فيها الصفحة الحالية (تظهر إن كان المسموح منها اثنين فأكثر)."""
    for family in TABS.values():
        if any(endpoint == e or endpoint in also for e, _i, _l, _p, also in family):
            out = []
            for e, icon, label, perm, also in family:
                try:
                    ok = allowed(e, can)
                except Exception:
                    ok = False
                if ok:
                    out.append(dict(endpoint=e, icon=icon, label=gettext(label), url=url_for(e),
                                    active=(endpoint == e or endpoint in also)))
            return out if len(out) > 1 else []
    return []


# أسماء الصفحات الوسيطة التي ليست في القائمة لكنها تظهر في مسار غيرها
LABELS = {
    'attendance.device_access_page': 'من يبصم وأين',
    'report.smart_reports_page': 'مركز تقارير البصمة',
}

_ITEMS = {it[0]: (gid, it) for gid, _i, _l, items in GROUPS for it in items}
_GROUP_LABEL = {gid: label for gid, _i, label, _items in GROUPS}


def chain(endpoint):
    """الآباء من الأعلى إلى الصفحة نفسها، مثل [devices, device_access_page, print]."""
    out, seen = [endpoint], {endpoint}
    while out[0] in PARENTS:
        p = PARENTS[out[0]]
        if p in seen:
            break
        out.insert(0, p)
        seen.add(p)
    return out


def _label(ep):
    if ep in _ITEMS:
        return _t(_ITEMS[ep][1][2])
    return LABELS.get(ep)


def build(can, admin=False, field_on=False, badges=None):
    """القائمة المرئية لهذا المستخدم + مسار الصفحة الحالية."""
    c = _Ctx(can, admin, field_on)
    badges = badges or {}
    ep = request.endpoint or ''
    path = chain(ep)
    anchor = next((e for e in path if e in _ITEMS), None)
    if ep and 'branch' in ep and anchor is None:
        anchor = 'branch.branches_list'

    groups = []
    for gid, icon, label, items in GROUPS:
        vis = []
        for e, ic, lb, cond, cls in items:
            try:
                ok = bool(cond(c))
            except Exception:
                ok = False
            if ok:
                vis.append(dict(endpoint=e, icon=ic, label=_t(lb), cls=cls,
                                url=url_for(e), active=(e == anchor), badge=badges.get(e)))
        if vis:
            groups.append(dict(id=gid, icon=icon, label=_t(label), items=vis,
                               open=any(i['active'] for i in vis)))

    crumbs = []
    if anchor and ep != 'main.index':
        gid = _ITEMS[anchor][0]
        crumbs.append(dict(label=_t(_GROUP_LABEL[gid]), url=None))
        for e in path[path.index(anchor) if anchor in path else 0:]:
            last = e == ep
            try:
                u = None if last else url_for(e)
            except Exception:
                u = None
            crumbs.append(dict(label=_label(e) if (e in _ITEMS or e in LABELS) else None,
                               url=u, current=last))
    return dict(groups=groups, crumbs=crumbs, tabs=tabs_for(ep, can))


def for_request(has_permission, field_on, expiry_count=0):
    """مرّةً واحدة في الطلب (قد يُعرض أكثر من قالب)."""
    if 'side_menu' not in g:
        g.side_menu = build(has_permission, admin=session.get('role') == 'admin',
                            field_on=field_on,
                            badges={'document.documents': expiry_count or None})
    return g.side_menu
