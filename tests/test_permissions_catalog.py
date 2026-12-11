# -*- coding: utf-8 -*-
"""الصلاحيات والأدوار: جدول الصلاحيات بالعربي مقسوم على أقسام القايمة،
والأدوار الجاهزة، وشيل الصلاحيات اللي ملهاش استخدام مع نقلها لبديلها.

يُشغَّل:  python -m pytest tests/test_permissions_catalog.py -v
"""
import importlib
import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setenv('HR_DATA_DIR', str(tmp_path))
    import utils.db as db
    importlib.reload(db)
    db.init_db()
    con = sqlite3.connect(db.DB_PATH)
    con.row_factory = sqlite3.Row
    import utils.auth as auth
    importlib.reload(auth)
    auth.get_current_license_info = lambda: {'ok': True}
    import app as A
    importlib.reload(A)
    A.app.before_request_funcs[None] = [f for f in A.app.before_request_funcs.get(None, [])
                                        if f.__name__ not in ('check_license_globally', 'enforce_plan_features')]
    A.app.config['TESTING'] = True
    admin = con.execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]
    c = A.app.test_client()
    with c.session_transaction() as s:
        s.update({'user_id': admin, 'role': 'admin', 'username': 'admin', 'full_name': 'المدير'})
    yield c, con, db, A
    con.close()


def _codes(con):
    return {r[0] for r in con.execute('SELECT code FROM permissions')}


def _role_codes(con, name):
    return {r[0] for r in con.execute(
        '''SELECT p.code FROM permissions p JOIN role_permissions rp ON rp.permission_id = p.id
           JOIN roles r ON r.id = rp.role_id WHERE r.name = ?''', (name,))}


def _user_with(con, username, *codes, role_name=None):
    con.execute("INSERT INTO users (username, password, role, full_name) VALUES (?, 'x', 'hr', ?)",
                (username, username))
    uid = con.execute('SELECT id FROM users WHERE username = ?', (username,)).fetchone()[0]
    rid = con.execute('INSERT INTO roles (name) VALUES (?)', (role_name or ('دور ' + username),)).lastrowid
    marks = ','.join('?' * len(codes))
    con.execute(f'INSERT INTO role_permissions (role_id, permission_id) SELECT ?, id FROM permissions'
                f' WHERE code IN ({marks})', (rid, *codes))
    con.execute('INSERT INTO user_roles (user_id, role_id) VALUES (?, ?)', (uid, rid))
    con.commit()
    return uid, rid


def _login(c, uid, username):
    with c.session_transaction() as s:
        s.clear()
        s.update({'user_id': uid, 'role': 'hr', 'username': username})


# ------------------------------------------------------------ الدليل نفسه

def test_every_permission_has_a_place_in_the_menu_sections(web):
    c, con, db, A = web
    from utils import permissions_catalog as pc
    perms = con.execute('SELECT id, code, name, description FROM permissions').fetchall()
    with A.app.test_request_context('/'):
        secs = pc.build(perms)
    assert [s['key'] for s in secs] == ['menuHr', 'menuAtt', 'menuLeave', 'menuPay', 'menuRep', 'menuSys'], \
        'كل صلاحية ليها صفحة في قسم من أقسام القايمة، ومفيش «صلاحيات تانية»'
    shown = {cell['code'] for s in secs for r in s['rows'] for v in r['cols'].values() for cell in v}
    assert shown == _codes(con)


def test_the_view_column_is_the_route_own_permission(web):
    c, con, db, A = web
    from utils import permissions_catalog as pc, menu
    perms = con.execute('SELECT id, code, name, description FROM permissions').fetchall()
    with A.app.test_request_context('/'):
        secs = pc.build(perms)
        for s in secs:
            for r in s['rows']:
                own = {c for p in menu.route_perms(r['endpoint']) for c in ((p,) if isinstance(p, str) else p)}
                view = [x['code'] for x in r['cols']['view']]
                assert own <= set(view), r['endpoint']
                for key in ('edit', 'delete', 'approve', 'export'):
                    assert not own & {x['code'] for x in r['cols'][key]}, 'صلاحية الصفحة ما تتكرّرش في الأزرار'


def test_catalog_names_only_real_permissions_and_menu_pages(web):
    c, con, db, A = web
    from utils import permissions_catalog as pc, menu
    codes = _codes(con)
    assert set(pc.CODE_INFO) <= codes
    menu_eps = {it[0] for g in menu.GROUPS for it in g[3]}
    assert set(pc.PAGE_ACTIONS) <= menu_eps
    for acts in pc.PAGE_ACTIONS.values():
        assert set(acts) <= {k for k, _ in pc.COLUMNS}
        for lst in acts.values():
            assert set(lst) <= codes
    for name, desc, role_codes in pc.PRESET_ROLES:
        assert set(role_codes) <= codes, name


# ------------------------------------------------------------ الأدوار الجاهزة والصلاحيات القديمة

def test_preset_roles_are_seeded_once(web):
    c, con, db, A = web
    from utils import permissions_catalog as pc
    names = {r[0] for r in con.execute('SELECT name FROM roles')}
    for name, desc, codes in pc.PRESET_ROLES:
        assert name in names
        assert _role_codes(con, name) == set(codes)
    assert 'salary.calculate' not in _role_codes(con, 'مشاهد تقارير')
    assert 'report.export' not in _role_codes(con, 'مشاهد تقارير')
    # المستخدم مسح دور وعدّل دور: التشغيل اللي بعده ما يرجّعش ولا يغيّر حاجة.
    con.execute("DELETE FROM roles WHERE name = 'مدير قسم'")
    con.execute("DELETE FROM role_permissions WHERE role_id = (SELECT id FROM roles WHERE name = 'الرواتب')")
    con.commit()
    db.init_db()
    assert not con.execute("SELECT 1 FROM roles WHERE name = 'مدير قسم'").fetchone()
    assert _role_codes(con, 'الرواتب') == set()


def test_an_existing_role_with_a_preset_name_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setenv('HR_DATA_DIR', str(tmp_path))
    import utils.db as db
    importlib.reload(db)
    db.init_db()
    con = sqlite3.connect(db.DB_PATH)
    con.execute("DELETE FROM app_settings WHERE setting_key = 'rbac_preset_roles_v1'")
    con.execute("DELETE FROM roles WHERE name = 'الرواتب'")
    rid = con.execute("INSERT INTO roles (name, description) VALUES ('الرواتب', 'بتاعي')").lastrowid
    con.commit()
    db.init_db()
    assert con.execute('SELECT description FROM roles WHERE id = ?', (rid,)).fetchone()[0] == 'بتاعي'
    assert con.execute('SELECT COUNT(*) FROM role_permissions WHERE role_id = ?', (rid,)).fetchone()[0] == 0
    con.close()


def test_retired_permissions_move_to_their_replacement(web):
    c, con, db, A = web
    from utils import permissions_catalog as pc
    for code in pc.RETIRED_CODES:
        assert code not in _codes(con), code
    # عميل عنده الصلاحيات القديمة: ترجع زي ما كانت عنده ونشغّل التحديث.
    rid = con.execute("INSERT INTO roles (name) VALUES ('قديم')").lastrowid
    for code in ('page.custom_reports', 'page.leave_settings', 'page.dashboard'):
        pid = con.execute("INSERT INTO permissions (code, name, group_name) VALUES (?, ?, 'Pages')",
                          (code, code)).lastrowid
        con.execute('INSERT INTO role_permissions (role_id, permission_id) VALUES (?, ?)', (rid, pid))
    con.commit()
    db.init_db()
    assert _role_codes(con, 'قديم') == {'report.view', 'leave.settings'}
    for code in pc.RETIRED_CODES:
        assert code not in _codes(con), code
    assert _role_codes(con, 'Super Admin') == _codes(con)


def test_the_old_salaries_link_still_redirects_without_its_retired_permission(web):
    c, con, db, A = web
    r = c.get('/salaries')
    assert r.status_code == 302 and '/payroll' in r.headers['Location']


# ------------------------------------------------------------ صفحة صلاحيات الدور

def test_the_role_page_is_an_arabic_matrix_by_menu_section(web):
    c, con, db, A = web
    rid = con.execute("SELECT id FROM roles WHERE name = 'الرواتب'").fetchone()[0]
    html = c.get(f'/admin/roles/{rid}/permissions').get_data(as_text=True)
    for word in ('تحديد القسم كله', 'إضافة وتعديل', 'اعتماد', 'تصدير وطباعة', 'الرواتب الشهرية',
                 'اعتماد وقفل المسير', 'id="savePermsBtn"'):
        assert word in html, word
    pid = con.execute("SELECT id FROM permissions WHERE code = 'salary.calculate'").fetchone()[0]
    assert html.count(f'value="{pid}"') > 1, 'الصلاحية المشتركة تظهر في كل صفحة بتخصّها'


def test_saving_a_role_dedupes_and_ignores_unknown_ids(web):
    c, con, db, A = web
    rid = con.execute("INSERT INTO roles (name) VALUES ('تجربة')").lastrowid
    con.commit()
    pid = con.execute("SELECT id FROM permissions WHERE code = 'report.view'").fetchone()[0]
    r = c.post(f'/admin/roles/{rid}/permissions', json={'permissions': [str(pid), str(pid), '999999', 'x']})
    assert r.get_json()['success'] and r.get_json()['count'] == 1
    assert _role_codes(con, 'تجربة') == {'report.view'}


def test_super_admin_role_is_locked(web):
    c, con, db, A = web
    rid = con.execute("SELECT id FROM roles WHERE name = 'Super Admin'").fetchone()[0]
    r = c.post(f'/admin/roles/{rid}/permissions', json={'permissions': []})
    assert r.status_code == 400
    assert _role_codes(con, 'Super Admin') == _codes(con)
    html = c.get(f'/admin/roles/{rid}/permissions').get_data(as_text=True)
    assert 'id="savePermsBtn"' not in html and 'مدير النظام' in html and 'disabled' in html
    assert c.post(f'/admin/roles/delete/{rid}').status_code == 400
    assert con.execute("SELECT 1 FROM roles WHERE name = 'Super Admin'").fetchone()


def test_you_cannot_lock_yourself_out_of_roles(web):
    c, con, db, A = web
    uid, rid = _user_with(con, 'roles_admin', 'page.roles', 'admin.roles', 'report.view')
    _login(c, uid, 'roles_admin')
    keep = con.execute("SELECT id FROM permissions WHERE code = 'report.view'").fetchone()[0]
    r = c.post(f'/admin/roles/{rid}/permissions', json={'permissions': [keep]})
    assert r.status_code == 400 and 'إدارة الأدوار' in r.get_json()['message']
    assert 'admin.roles' in _role_codes(con, 'دور roles_admin')


def test_role_list_buttons_follow_permissions(web):
    c, con, db, A = web
    uid, rid = _user_with(con, 'viewer', 'page.roles')
    _login(c, uid, 'viewer')
    html = c.get('/admin/roles').get_data(as_text=True)
    assert 'addRoleModal"' in html  # المودال نفسه موجود
    assert 'data-bs-target="#addRoleModal"' not in html, 'زرار «دور جديد» مخفي من غير صلاحية'
    assert 'delete-role' not in html.split('</table>')[0]
    assert 'مدير النظام' in html
    assert c.post('/admin/roles/create', data={'name': 'x'}).status_code in (302, 403)


def test_creating_a_role_needs_a_unique_name(web):
    c, con, db, A = web
    assert c.post('/admin/roles/create', data={'name': '  '}).status_code == 400
    assert c.post('/admin/roles/create', data={'name': 'الرواتب'}).status_code == 400
    assert c.post('/admin/roles/create', data={'name': 'دور جديد'}).get_json()['success']


def test_home_salaries_shortcut_goes_straight_to_the_payroll_sheet(web):
    c, con, db, A = web
    uid, rid = _user_with(con, 'plain', 'page.employees')
    _login(c, uid, 'plain')
    html = c.get('/').get_data(as_text=True)
    assert '/salaries"' not in html and '/payroll/monthly' not in html


def test_employee_report_without_salary_permission_has_no_money(web):
    c, con, db, A = web
    con.execute("INSERT INTO employees (id, name, employee_number, department, position, hire_date, salary, is_active)"
                " VALUES (7, 'موظف', '700', 'D', 'P', '2025-01-01', 900, 1)")
    con.commit()
    uid, rid = _user_with(con, 'rep', 'report.view', 'page.reports')
    _login(c, uid, 'rep')
    r = c.get('/fingerprint/employee_report/api?employee_id=7&month=10&year=2026').get_json()
    assert r['success'], r
    assert 'salary' not in r['employee'] and r['employee']['name'] == 'موظف'
    assert set(r['salary_calculations']) == {'details'}
    for d in r['salary_calculations']['details']:
        assert set(d) <= {'date', 'status', 'leave_type', 'check_in', 'check_out', 'work_hours',
                          'late_minutes', 'early_minutes'}
    # بصلاحية الرواتب: البيانات كاملة زي الأول.
    con.execute("INSERT INTO role_permissions (role_id, permission_id) SELECT ?, id FROM permissions"
                " WHERE code = 'salary.view'", (rid,))
    con.commit()
    r = c.get('/fingerprint/employee_report/api?employee_id=7&month=10&year=2026').get_json()
    assert r['employee']['salary'] == 900 and 'stats' in r['salary_calculations']


def test_structure_page_and_edit_employee_load_their_own_data(web):
    c, con, db, A = web
    uid, rid = _user_with(con, 'struct', 'page.manage_structure')
    _login(c, uid, 'struct')
    assert c.get('/api/departments').status_code == 200
    assert c.get('/api/positions').status_code == 200
    uid2, rid2 = _user_with(con, 'editor', 'employee.edit')
    _login(c, uid2, 'editor')
    for name in ('employee.get_dependents', 'employee.get_assets', 'payroll.get_salary_items'):
        from utils import menu
        with A.app.app_context():
            assert menu.allowed(name, lambda code: code == 'employee.edit'), name


def test_a_user_without_settings_is_not_sent_to_the_setup_wizard(web):
    c, con, db, A = web
    from werkzeug.security import generate_password_hash
    con.execute("UPDATE app_settings SET setting_value = '0' WHERE setting_key = 'setup_wizard_completed'")
    uid, rid = _user_with(con, 'viewer2', 'page.reports', 'report.view')
    con.execute('UPDATE users SET password = ? WHERE id = ?', (generate_password_hash('pw123456'), uid))
    con.commit()
    with c.session_transaction() as s:
        s.clear()
    r = c.post('/login', data={'username': 'viewer2', 'password': 'pw123456'})
    assert r.status_code == 302 and r.headers['Location'].rstrip('/').endswith(('', '/')) \
        and 'setup-wizard' not in r.headers['Location']


def test_the_old_salary_reports_page_is_gone(web):
    c, con, db, A = web
    r = c.get('/fingerprint/salary_reports')
    assert r.status_code == 302 and r.headers['Location'].endswith('/reports/detailed_salary')
    assert c.get('/fingerprint/salary_reports/api?employee_id=1&month=1&year=2026').status_code == 404
    assert not os.path.exists(os.path.join(ROOT, 'templates', 'salary_reports.html'))
    html = c.get('/reports').get_data(as_text=True)
    assert '/fingerprint/salary_reports' not in html
