# -*- coding: utf-8 -*-
"""شاشات كانت متكررة واتجمعت:

- الورديات: شاشة واحدة (/shifts). «إدارة الشفتات» القديمة (/shift_types) بتحوّل لها.
- لوحة البصمة: «مزامنة الآن» واحد، وقائمة الأجهزة للمتابعة بس (الإدارة في صفحة الأجهزة).

يُشغَّل:  python -m pytest tests/test_merged_screens.py -v
"""
import os

from tests.test_permissions_catalog import ROOT, web, _user_with, _login  # noqa: F401


def _tpl(name):
    return open(os.path.join(ROOT, 'templates', name), encoding='utf-8').read()


# ------------------------------------------------------------ الورديات

def test_the_old_shift_types_screen_goes_to_the_shifts_page(web):
    c, con, db, A = web
    r = c.get('/shift_types')
    assert r.status_code == 302 and r.headers['Location'].endswith('/shifts')
    assert not os.path.exists(os.path.join(ROOT, 'templates', 'shift_types.html'))
    assert c.post('/shift_types/add', data={'name': 'x'}).status_code in (404, 405)
    assert c.post('/shift_types/edit', data={'shift_id': '1'}).status_code in (404, 405)


def test_links_point_to_the_one_shifts_page():
    for name in ('index.html', 'fingerprint_smart_reports.html'):
        html = _tpl(name)
        assert "salary.shift_types" not in html and "url_for('shift.index')" in html, name


def test_shifts_page_has_the_description_field():
    html = _tpl('manage_shifts.html')
    assert 'id="shiftDescription"' in html and 'description: document.getElementById' in html
    assert 'JSON.stringify(shift)' not in html, 'زرار التعديل ما يتكسرش لو الوصف فيه علامة تنصيص'


def test_who_managed_shift_types_before_still_can(web):
    c, con, db, A = web
    uid, rid = _user_with(con, 'payroll_shifts', 'page.shift', 'salary.settings')
    _login(c, uid, 'payroll_shifts')
    r = c.post('/api/shifts/add', json={'name': 'وردية تجربة', 'start_time': '08:00', 'end_time': '16:00',
                                         'hours_per_day': 8, 'description': "الدوام الإداري 'الأساسي'"})
    assert r.get_json()['success'], r.get_json()
    row = con.execute("SELECT * FROM shift_types WHERE name = 'وردية تجربة'").fetchone()
    assert row['description'] == "الدوام الإداري 'الأساسي'"
    assert c.post('/api/shifts/add', json={'name': 'وردية تجربة'}).get_json()['success'] is False
    html = c.get('/shifts').get_data(as_text=True)
    assert 'onclick="openAddModal()"' in html


def test_renaming_a_shift_keeps_its_employees(web):
    c, con, db, A = web
    sid = con.execute("INSERT INTO shift_types (name, start_time, end_time, hours_per_day) "
                      "VALUES ('قديم', '08:00', '16:00', 8)").lastrowid
    con.execute("INSERT INTO employees (id, name, employee_number, department, position, hire_date, salary,"
                " is_active, shift_type) VALUES (9, 'موظف', '900', 'D', 'P', '2025-01-01', 500, 1, 'قديم')")
    con.execute("INSERT INTO employee_shift_history (employee_id, shift_type, effective_from) VALUES (9, 'قديم', '2025-01-01')")
    con.commit()
    r = c.post('/api/shifts/update', json={'id': sid, 'name': 'جديد', 'start_time': '08:00', 'end_time': '16:00',
                                            'hours_per_day': 8, 'description': 'وصف'})
    assert r.get_json()['success'], r.get_json()
    assert con.execute('SELECT shift_type FROM employees WHERE id = 9').fetchone()[0] == 'جديد'
    assert con.execute('SELECT shift_type FROM employee_shift_history WHERE employee_id = 9').fetchone()[0] == 'جديد'
    con.execute("INSERT INTO shift_types (name, start_time, end_time, hours_per_day) VALUES ('تاني', '08:00', '16:00', 8)")
    con.commit()
    r = c.post('/api/shifts/update', json={'id': sid, 'name': 'تاني', 'start_time': '08:00', 'end_time': '16:00'})
    assert r.get_json()['success'] is False
    assert con.execute('SELECT name FROM shift_types WHERE id = ?', (sid,)).fetchone()[0] == 'جديد'


# ------------------------------------------------------------ لوحة البصمة

def test_the_dashboard_has_one_sync_now_and_a_read_only_device_list():
    html = _tpl('fingerprint_dashboard.html')
    assert html.count("url_for('attendance.run_device_autosync_now')") == 1
    assert 'syncDevices' not in html and 'testDevice' not in html, '«مزامنة الآن» التانية وزرار الفحص اتشالوا'
    assert "attendance.upload_users_page" not in html, '«مستخدمو الأجهزة» تبويب في صفحة الأجهزة'
    assert "attendance.delete_device" not in html, 'المسح من صفحة الأجهزة بس'
    assert 'syncUsers()' in html and 'id="deviceSyncHistory"' in html
