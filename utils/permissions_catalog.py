"""دليل الصلاحيات بالعربي: كل قسم في القائمة، وتحته صفحاته، وقدّام كل صفحة
ما تحتاجه لتُفتح (عرض) وما يُشغَّل من جوّاها (إضافة وتعديل، حذف، اعتماد،
تصدير وطباعة).

صلاحية «عرض» لا تُكتب هنا: تُقرأ من مسار الصفحة نفسه (menu.route_perms)،
فلا تختلف الشاشة عن الحقيقة. أمّا أزرار الصفحة فصلاحياتها هنا، وكثيرٌ منها
مشتركٌ بين أكثر من صفحة (مثل employee.edit)، فتظهر في كل صفحة تخصّها
وتتعلّم فيها كلها مع بعض.

PRESET_ROLES: الأدوار الجاهزة، تُنشأ مرّة واحدة لو مش موجودة، ولا تُلمس بعد
كده (لو عدّلها المستخدم أو مسحها تفضل زي ما سابها).
"""

COLUMNS = [
    ('view', 'عرض'),
    ('edit', 'إضافة وتعديل'),
    ('delete', 'حذف'),
    ('approve', 'اعتماد'),
    ('export', 'تصدير وطباعة'),
]

# الاسم القصير لكل صلاحية والشرح اللي يظهر لما توقف عليها.
CODE_INFO = {
    # الموظفين
    'employee.view': ('قراءة بيانات الموظفين', 'قوائم الموظفين والبحث عنهم داخل الصفحات التانية'),
    'employee.create': ('إضافة موظف', 'إضافة موظف جديد واستيراد الموظفين من إكسل'),
    'employee.edit': ('تعديل الموظفين', 'تعديل بيانات الموظف وتاريخ راتبه وورديته، والأقسام والوظائف'),
    'employee.documents': ('العقود', 'إضافة العقود وتعديلها ومسحها ورفعها من إكسل'),
    'document.manage': ('المستندات', 'رفع المستندات وتعديلها ومسحها'),
    'report.manpower': ('كشف القوى العاملة', 'عرض كشف قوى عاملة المقاولات وتعديله وطباعته'),
    # الحضور
    'attendance.view': ('قراءة الحضور', 'سجل الحركات والأعذار وسجل المزامنة وطباعة أول/آخر حركة'),
    'attendance.edit': ('تعديل الحضور', 'تعديل يدوي، أعذار ومهام، أوامر الأجهزة، والإرسال لأوراكل'),
    'attendance.devices': ('أجهزة البصمة', 'إضافة الأجهزة وإعدادها ومزامنتها ورفع المستخدمين عليها'),
    # الإجازات
    'leave.view': ('قراءة الإجازات', 'عرض طلبات الإجازات والأرصدة'),
    'leave.manage': ('إدارة الإجازات', 'إضافة طلبات الإجازة واعتمادها ورفضها وإلغاؤها وتعديل الأرصدة'),
    'leave.settings': ('إعدادات الإجازات', 'أنواع الإجازات وشرائحها والعطلات الرسمية'),
    # الرواتب
    'salary.view': ('قراءة الرواتب', 'المرتبات في ملف الموظف، ودفتر الأستاذ، وسجل الراتب، وطباعة المخالصة'),
    'salary.calculate': ('احتساب الرواتب', 'احتساب المسير وحفظه، الحركات المالية، السلف، والإضافي'),
    'salary.approve_hours': ('اعتماد الساعات', 'مراجعة ساعات الشهر واعتمادها، والأذونات بالساعة'),
    'salary.approve_run': ('اعتماد وقفل المسير', 'الاعتماد النهائي اللي بيقفل المسير ونشره'),
    'salary.settings': ('أنواع الورديات', 'إضافة الورديات وتعديلها ومسحها من صفحة «الورديات»'),
    'payroll.policies': ('سياسات الحضور والرواتب', 'عرض سياسات الاحتساب وتغييرها'),
    # التقارير
    'report.view': ('قراءة التقارير', 'تقارير الحضور والتقارير المخصّصة والشاملة'),
    'report.export': ('تصدير التقارير', 'أزرار التصدير لإكسل جوّه صفحات التقارير'),
    # النظام
    'admin.settings': ('إعدادات النظام', 'الإعدادات العامة، الفروع، الترجمات، الورديات، وتنظيف السجلات'),
    'admin.users': ('إدارة المستخدمين', 'إضافة المستخدمين وتعديلهم ومسحهم'),
    'admin.roles': ('إدارة الأدوار', 'إنشاء الأدوار وتحديد صلاحياتها'),
    'admin.danger': ('العمليات الحساسة', 'مسح الموظفين والأجهزة، وسلة المحذوفات'),
}

# أزرار كل صفحة: الصفحة ← {العمود: [صلاحيات]}. عمود «عرض» هنا إضافةٌ على
# صلاحية الصفحة نفسها (بيانات تظهر جوّاها بصلاحية تانية).
PAGE_ACTIONS = {
    # الموظفين
    'employee.employees': {'view': ['employee.view'], 'edit': ['employee.create', 'employee.edit'],
                           'delete': ['admin.danger']},
    'employee.employee_profile': {'view': ['salary.view'], 'edit': ['employee.edit']},
    'contract.index': {'edit': ['employee.documents']},
    'employee.manage_structure': {'edit': ['employee.edit']},
    'shift.index': {'edit': ['admin.settings', 'salary.settings']},
    'manpower.index': {'edit': ['report.manpower'], 'export': ['report.manpower']},
    'eos.list_eos': {'export': ['salary.view']},
    # الحضور والأجهزة
    'attendance.fingerprint': {'view': ['attendance.view'], 'edit': ['attendance.devices']},
    'attendance.punches_log': {'edit': ['attendance.edit']},
    'attendance.devices': {'edit': ['attendance.edit'], 'delete': ['admin.danger']},
    'first_last.index': {'export': ['attendance.view']},
    'attendance_excuses.index': {'edit': ['attendance.edit']},
    'payroll.hourly_perms_page': {'approve': ['salary.approve_hours']},
    'attendance.oracle_control': {'view': ['attendance.view'], 'edit': ['attendance.edit', 'admin.settings']},
    # الإجازات
    'leave.leaves': {'view': ['leave.view'], 'edit': ['leave.manage', 'leave.settings'],
                     'approve': ['leave.manage']},
    'leave.my_approvals': {'view': ['leave.view'], 'approve': ['leave.manage']},
    'leave.leave_balance_page': {'view': ['leave.view'], 'edit': ['leave.manage']},
    # الرواتب
    'payroll.hours_approval': {'approve': ['salary.approve_hours'], 'export': ['salary.approve_hours']},
    'payroll.monthly_sheet': {'edit': ['salary.calculate'], 'approve': ['salary.approve_run'],
                              'export': ['salary.calculate']},
    'payroll.transactions': {'edit': ['salary.calculate']},
    'payroll.loans': {'edit': ['salary.calculate']},
    'payroll.ledger_page': {'view': ['salary.view']},
    'payroll.employee_history_page': {'view': ['salary.view'], 'export': ['salary.view']},
    'payroll.policies_page': {'edit': ['payroll.policies']},
    # التقارير
    'report.reports': {'view': ['report.view'], 'export': ['report.export']},
    'report.presence_daily_report': {'export': ['report.export']},
    'report.monthly_presence_report_page': {'export': ['report.export']},
    'report.fingerprint_attendance': {'export': ['report.export']},
    'report.custom_fingerprint_attendance': {'edit': ['attendance.edit'], 'export': ['report.export']},
    'report.custom_employees_report_page': {'edit': ['attendance.edit'], 'export': ['report.export']},
    'document.documents': {'edit': ['document.manage'], 'delete': ['document.manage']},
    # النظام
    'main.settings': {'edit': ['admin.settings']},
    'branch.branches_list': {'edit': ['admin.settings']},
    'admin.users_list': {'edit': ['admin.users'], 'delete': ['admin.users']},
    'admin.roles_list': {'edit': ['admin.roles'], 'delete': ['admin.roles']},
    'translation.index': {'edit': ['admin.settings']},
    'backup.index': {'view': ['admin.danger']},
    'field.setup': {'view': ['admin.settings']},
}

# الأدوار الجاهزة. «مدير النظام» هو دور Super Admin الموجود أصلًا (بياخد كل
# الصلاحيات في كل تشغيل)، فما يتكرّرش هنا.
PRESET_ROLES = [
    ('الموارد البشرية', 'الموظفين والعقود والهيكل والإجازات والمستندات، من غير الرواتب', [
        'page.employees', 'page.employee_profile', 'page.contract', 'page.manage_structure',
        'page.org_chart', 'page.shift', 'page.eos',
        'employee.view', 'employee.create', 'employee.edit', 'employee.documents',
        'page.documents', 'document.manage',
        'page.leaves', 'page.leave_balance', 'leave.view', 'leave.manage', 'leave.settings',
        'page.attendance', 'attendance.view', 'page.reports', 'report.view', 'report.export',
    ]),
    ('الرواتب', 'اعتماد الساعات، المسير الشهري، الحركات والسلف، والسياسات', [
        'page.employees', 'page.employee_profile', 'employee.view', 'page.eos',
        'page.hourly_perms', 'page.hours_approval', 'salary.approve_hours',
        'page.payroll_monthly', 'salary.calculate', 'salary.approve_run', 'salary.view',
        'page.payroll_transactions', 'page.loans', 'page.payroll_ledger', 'page.employee_history',
        'salary.settings', 'payroll.policies',
        'page.reports', 'report.view', 'report.export',
    ]),
    ('الحضور والأجهزة', 'الحضور والانصراف وسجل الحركات والأعذار وأجهزة البصمة وأوراكل', [
        'page.attendance', 'attendance.view', 'attendance.edit', 'attendance.devices',
        'page.first_last', 'page.hourly_perms', 'page.oracle_control',
        'employee.view', 'page.reports', 'report.view', 'report.export',
    ]),
    ('مدير قسم', 'موافقات الإجازات والحضور لقسمه. اربط المستخدم بقسمه من صفحة المستخدمين', [
        'page.leaves', 'leave.view', 'leave.manage', 'attendance.view',
        'page.employee_profile', 'employee.view', 'report.view',
    ]),
    ('مشاهد تقارير', 'يشوف التقارير بس، من غير تعديل ولا تصدير', [
        'page.reports', 'report.view', 'employee.view',
    ]),
]

# صلاحيات اتشالت لأن مفيش حاجة بتستخدمها؛ واللي كان ليها بديل بتتنقل له.
RETIRED_CODES = {
    'employee.delete': None,          # المسح من «العمليات الحساسة» (admin.danger)
    'page.dashboard': None,           # الرئيسية مفتوحة لأي حد داخل
    'page.my_approvals': None,        # موافقاتي بتظهر بصلاحيات الإجازات/الحضور
    'page.salaries': None,            # صفحة الرواتب القديمة بقت تحويلة للمسير
    'page.leave_settings': 'leave.settings',
    'page.custom_reports': 'report.view',
}


def _label(code, perms_by_code):
    if code in CODE_INFO:
        return CODE_INFO[code]
    p = perms_by_code.get(code)
    name = (p['name'] if p else code) or code
    desc = (p['description'] if p else '') or ''
    return name, desc


def build(permissions):
    """الجدول اللي بتعرضه صفحة صلاحيات الدور.

    permissions: صفوف جدول permissions (id, code, name, description).
    يرجّع أقسام، كل قسم فيه صفوف صفحات، وكل صف فيه خانات بالعمود. وأي
    صلاحية مش ظاهرة في أي صفحة بتنزل في قسم «صلاحيات تانية» عشان ما تضيعش.
    """
    from utils import menu
    by_code = {p['code']: p for p in permissions}
    used = set()

    def cell(code, page_code=False):
        p = by_code.get(code)
        if not p:
            return None
        used.add(code)
        name, desc = _label(code, by_code)
        return {'id': p['id'], 'code': code, 'label': 'فتح الصفحة' if page_code else name,
                'title': desc or name}

    sections = []
    for gid, icon, title, items in menu.GROUPS:
        rows = []
        for it in items:
            ep = it[0]
            try:
                own = [c for p in menu.route_perms(ep)
                       for c in ((p,) if isinstance(p, str) else p)]
            except Exception:
                own = []
            acts = PAGE_ACTIONS.get(ep, {})
            cols = {}
            for key, _ in COLUMNS:
                codes = (own if key == 'view' else []) + list(acts.get(key, []))
                seen, cells = set(), []
                for c in codes:
                    if c in seen or (key != 'view' and c in own):
                        continue
                    seen.add(c)
                    x = cell(c, page_code=(key == 'view' and c in own))
                    if x:
                        cells.append(x)
                cols[key] = cells
            if any(cols.values()):
                rows.append({'endpoint': ep, 'icon': it[1], 'label': menu._t(it[2]), 'cols': cols})
        if rows:
            sections.append({'key': gid, 'icon': icon, 'title': menu._t(title), 'rows': rows})

    rest = [p for p in permissions if p['code'] not in used]
    if rest:
        cells = []
        for p in sorted(rest, key=lambda r: r['code']):
            name, desc = _label(p['code'], by_code)
            cells.append({'id': p['id'], 'code': p['code'], 'label': name, 'title': desc or name})
        sections.append({'key': 'other', 'icon': 'fa-ellipsis-h', 'title': 'صلاحيات تانية',
                         'rows': [], 'extra': cells})
    return sections


def seed(cursor):
    """يشيل الصلاحيات اللي ملهاش استخدام (وينقل اللي ليها بديل)، وينشئ
    الأدوار الجاهزة مرّة واحدة بس."""
    def pid(code):
        r = cursor.execute('SELECT id FROM permissions WHERE code = ?', (code,)).fetchone()
        return r[0] if r else None

    for old, new in RETIRED_CODES.items():
        old_id = pid(old)
        if old_id is None:
            continue
        new_id = pid(new) if new else None
        if new_id is not None:
            cursor.execute('''INSERT OR IGNORE INTO role_permissions (role_id, permission_id)
                              SELECT role_id, ? FROM role_permissions WHERE permission_id = ?''',
                           (new_id, old_id))
        cursor.execute('DELETE FROM role_permissions WHERE permission_id = ?', (old_id,))
        cursor.execute('DELETE FROM permissions WHERE id = ?', (old_id,))

    cursor.execute("INSERT OR IGNORE INTO app_settings (setting_key, setting_value) "
                   "VALUES ('rbac_preset_roles_v1', '1')")
    if cursor.rowcount != 1:
        return  # اتعملت قبل كده: ما نرجّعش دور مسحه المستخدم ولا نغيّر صلاحياته
    for name, desc, codes in PRESET_ROLES:
        if cursor.execute('SELECT 1 FROM roles WHERE name = ?', (name,)).fetchone():
            continue
        cursor.execute('INSERT INTO roles (name, description) VALUES (?, ?)', (name, desc))
        rid = cursor.execute('SELECT id FROM roles WHERE name = ?', (name,)).fetchone()[0]
        for c in codes:
            p = pid(c)
            if p is not None:
                cursor.execute('INSERT OR IGNORE INTO role_permissions (role_id, permission_id) '
                               'VALUES (?, ?)', (rid, p))
