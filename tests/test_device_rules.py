# -*- coding: utf-8 -*-
"""مين يبصم فين — وتصحيح وقت بصمات جهازٍ ساعتُه كانت غلط.

الحالة عند العميل: موظفين في الإدارة وفي السوق وفي الفروع. كلّهم بيتنزّلوا على كل
الأجهزة ببصماتهم، والموظف يبقى متوقف على أجهزة غير مكانه — الجهاز يرفض بصمته.
"""
import importlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'tests'))

from test_device_access import FakeK40, _user  # noqa: E402


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv('HR_DATA_DIR', str(tmp_path))
    import utils.db as db
    importlib.reload(db)
    db.init_db()
    import utils.device_access as da
    importlib.reload(da)
    con = sqlite3.connect(db.DB_PATH)
    con.row_factory = sqlite3.Row
    for i, (num, branch) in enumerate((('201', 'الإدارة'), ('202', 'السوق'), ('203', '')), start=1):
        con.execute("INSERT INTO employees (id, name, employee_number, department, position, hire_date, salary,"
                    " is_active, card_number, branch_location) VALUES (?, ?, ?, 'D', 'P', '2025-01-01', 500, 1, '0', ?)",
                    (i, 'موظف ' + num, num, branch))
    con.execute("INSERT INTO fingerprint_devices (id, device_name, device_ip, device_port, is_active, is_adms, branch_name)"
                " VALUES (1, 'K40', '192.168.1.201', 4370, 1, 0, 'الإدارة')")
    con.execute("INSERT INTO fingerprint_devices (id, device_name, device_ip, is_active, is_adms, branch_name)"
                " VALUES (2, 'SNADMS1', '10.0.0.5', 1, 1, 'السوق')")
    con.commit()
    yield db, da, con


def test_no_rule_means_every_device_as_before(env):
    db, da, con = env
    r = da.restriction_map(con)
    assert r == {} and not da.denied_on(r, '201', 1) and not da.denied_on(r, '201', 2)


def test_limit_to_one_device_and_back(env):
    db, da, con = env
    assert da.set_allowed_devices(con, ['201'], [1]) == ['201']
    r = da.restriction_map(con)
    assert not da.denied_on(r, '201', 1) and da.denied_on(r, '201', 2)
    assert not da.denied_on(r, '202', 2), 'الباقيين زي ما هم'
    assert da.set_allowed_devices(con, ['201'], [1]) == [], 'نفس الأجهزة: مفيش تغيير'
    assert da.set_allowed_devices(con, ['201'], None) == ['201']
    assert da.restriction_map(con) == {}


def test_adms_denied_device_backs_up_then_deletes_and_restores(env):
    """SpeedFace بيتجاهل Enabled=0 — فالممنوع بيتمسح من جهاز ADMS، وبصماته محفوظة عندنا الأول."""
    db, da, con = env
    da.set_allowed_devices(con, ['201'], [1])
    assert da.apply_rules_adms(con, ['201']) == 1
    cmds = [r[0] for r in con.execute("SELECT command_type FROM adms_commands WHERE device_id = 2")]
    assert 'DATA DELETE BIODATA' not in cmds and 'DATA QUERY BIODATA' in cmds, 'بصماته مش عندنا: نطلبها الأول'
    # البصمات وصلت من الجهاز (BIODATA بالـSN بتاعه)
    con.execute("UPDATE fingerprint_devices SET serial_number = 'SNADMS1' WHERE id = 2")
    con.execute("INSERT INTO fingerprint_templates (pin, finger_id, template_type, major_ver, template_data, device_sn)"
                " VALUES ('201', 0, 1, '12', 'TPL', 'SNADMS1')")
    assert da.adms_restrict_pending(con, 2) == 1
    p = json.loads(con.execute("SELECT payload FROM adms_commands WHERE command_type = 'DATA DELETE BIODATA'").fetchone()[0])
    assert p == {'Pin': '201'}, 'بصماته بس'
    assert not con.execute("SELECT 1 FROM adms_commands WHERE command_type = 'DATA DELETE USERINFO'").fetchone()
    lock = json.loads(con.execute("SELECT payload FROM adms_commands WHERE command_type = 'DATA UPDATE USERINFO' "
                                  "AND payload LIKE '%_lock%'").fetchone()[0])
    assert lock['PIN'] == '201' and lock['Card'] == '0' and lock['Passwd'] == '', 'الكارت والباسورد بيتشالوا'
    # اتسمح له تاني: يترفع ببياناته وبصماته
    da.set_allowed_devices(con, ['201'], None)
    assert da.apply_rules_adms(con, ['201']) == 1
    rows = con.execute("SELECT command_type, payload FROM adms_commands WHERE device_id = 2 ORDER BY id").fetchall()
    up = [json.loads(r[1]) for r in rows if r[0] == 'DATA UPDATE USERINFO']
    assert up and up[-1]['Enabled'] == 1 and not up[-1]['Pri'] & 1
    assert any(r[0] in ('DATA UPDATE BIODATA', 'DATA UPDATE FINGERTMP') and 'TPL' in r[1] for r in rows), 'ببصماته'
    assert da.apply_rules_adms(con, ['202']) == 0, 'موظف ماكانش ممنوع: مفيش أوامر'


def test_adms_delete_after_waiting_if_device_sends_nothing(env):
    db, da, con = env
    da.set_allowed_devices(con, ['202'], [1])
    da.apply_rules_adms(con, ['202'])
    later = datetime.now() + timedelta(hours=da.RESTRICT_WAIT_HOURS, minutes=1)
    assert da.adms_restrict(con, 2, '202', now=later) == 'deleted'


def test_direct_device_disables_restricted_and_restores(env, monkeypatch):
    db, da, con = env
    k40 = FakeK40(users=[(1, '201', 'a'), (2, '202', 'b')], templates=[(2, 0, b'\x02' * 40)])
    monkeypatch.setattr(da, '_connect', lambda device: k40)
    da.set_allowed_devices(con, ['202'], [2])            # 202 في السوق بس
    con.commit()
    res = da.enforce_all(con)
    assert res['removed'] == 1, res
    assert _user(k40, '202').privilege & da.DISABLED_BIT, 'متوقف على جهاز الإدارة'
    assert not (_user(k40, '201').privilege & da.DISABLED_BIT)
    assert [t.uid for t in k40.templates] == [2], 'ببصماته'
    assert da.enforce_all(con)['restored'] == 0, 'لسه ممنوع: مايرجعش'
    da.set_allowed_devices(con, ['202'], [1, 2])
    con.commit()
    assert da.enforce_all(con)['restored'] == 1
    assert not (_user(k40, '202').privilege & da.DISABLED_BIT)


@pytest.fixture
def adms(env):
    db, da, con = env
    import routes.adms_routes as R
    importlib.reload(R)
    import adms_server
    importlib.reload(adms_server)
    return adms_server.app.test_client(), con, da


def test_adms_punch_on_a_wrong_device_is_not_counted(adms):
    c, con, da = adms
    c.get('/iclock/cdata?SN=SNADMS1&options=all')
    con.execute("UPDATE fingerprint_devices SET serial_number = 'SNADMS1' WHERE id = 2")
    con.execute("INSERT INTO fingerprint_templates (pin, finger_id, template_type, template_data, device_sn)"
                " VALUES ('201', 0, 1, 'T', 'SNADMS1')")
    before = (datetime.now() - timedelta(days=1)).strftime('%Y-%m-%d %H:%M:%S')
    da.set_allowed_devices(con, ['201'], [1])
    con.commit()
    now = (datetime.now() + timedelta(seconds=5)).strftime('%Y-%m-%d %H:%M:%S')
    c.post('/iclock/cdata?SN=SNADMS1&table=ATTLOG&Stamp=1',
           data=f'201\t{before}\t0\t1\t0\t0\n201\t{now}\t0\t1\t0\t0\n202\t{now}\t0\t1\t0\t0\n',
           content_type='text/plain')
    rows = sorted((r[0], r[1]) for r in con.execute(
        'SELECT e.employee_number, a.check_time FROM attendance_records a JOIN employees e ON e.id = a.employee_id'))
    assert rows == sorted([('201', before), ('202', now)]), 'قبل التحديد بتتحسب، وبعده لأ'
    ign = con.execute('SELECT reason FROM ignored_punches').fetchall()
    assert [r[0] for r in ign] == [da.WRONG_DEVICE_REASON]
    r = c.get('/iclock/getrequest?SN=SNADMS1').get_data(as_text=True)
    assert 'DATA DELETE BIODATA Pin=201' in r and 'DATA DELETE USERINFO' not in r, r


def test_any_upload_to_a_denied_adms_device_is_skipped(adms):
    """حفظ الموظف بيبعته لكل الأجهزة — على الجهاز الممنوع مايترفعش."""
    c, con, da = adms
    c.get('/iclock/cdata?SN=SNADMS1&options=all')
    da.set_allowed_devices(con, ['201'], [1])
    con.execute("INSERT INTO adms_commands (device_id, command_type, payload, status) VALUES "
                "(2, 'DATA UPDATE USERINFO', ?, 'PENDING')",
                (json.dumps({'PIN': '201', 'Name': 'x', 'Pri': 0, 'Enabled': 1}),))
    con.execute("INSERT INTO adms_commands (device_id, command_type, payload, status) VALUES "
                "(2, 'DATA UPDATE BIODATA', ?, 'PENDING')", (json.dumps({'PIN': '201', 'TMP': 'x'}),))
    con.execute("INSERT INTO adms_commands (device_id, command_type, payload, status) VALUES "
                "(2, 'DATA UPDATE USERINFO', ?, 'PENDING')", (json.dumps({'PIN': '202', 'Name': 'y'}),))
    con.commit()
    r = c.get('/iclock/getrequest?SN=SNADMS1').get_data(as_text=True)
    assert 'UPDATE USERINFO\tPIN=201' not in r and 'BIODATA\tPin=201' not in r, r
    assert 'PIN=202' in r
    st = [x[0] for x in con.execute("SELECT status FROM adms_commands WHERE payload LIKE '%\"201\"%' "
                                     "AND command_type LIKE 'DATA UPDATE%'")]
    assert st == ['SKIPPED', 'SKIPPED']


def test_auto_branch_and_page(env, monkeypatch):
    db, _da, con = env
    import utils.auth as auth
    importlib.reload(auth)
    auth.get_current_license_info = lambda: {'ok': True}
    import app as A
    importlib.reload(A)
    A.app.before_request_funcs[None] = [f for f in A.app.before_request_funcs.get(None, [])
                                        if f.__name__ not in ('check_license_globally', 'enforce_plan_features')]
    import utils.device_access as da2
    monkeypatch.setattr(da2, 'apply_now', lambda: None)
    client = A.app.test_client()
    uid = con.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()[0]
    with client.session_transaction() as s:
        s.update({'user_id': uid, 'role': 'admin', 'username': 'admin'})
    r = client.post('/fingerprint/device-access/save', json={'auto_branch': ['201', '202', '203']})
    j = r.get_json()
    assert j['changed'] == 2 and len(j['skipped']) == 1, j
    m = da2.restriction_map(con)
    assert m['201'][1] == {1} and m['202'][1] == {2} and '203' not in m
    page = client.get('/fingerprint/device-access').get_data(as_text=True)
    assert 'من يبصم وأين' in page and 'موظف 201' in page
    page = client.get('/fingerprint/punch-shift').get_data(as_text=True)
    assert 'تصحيح وقت البصمات' in page and 'SNADMS1' in page
    j = client.post('/fingerprint/punch-shift', json={'action': 'preview', 'devices': [2], 'minutes': -60,
                                                      'date_from': '2026-10-01 00:00', 'date_to': '2026-10-11 23:59'}).get_json()
    assert j['success'] and j['count'] == 0
    assert 'من يبصم وأين' in client.get('/fingerprint/devices').get_data(as_text=True)


# ------------------------------------------------------------ تصحيح وقت البصمات

def test_punch_shift_preview_apply_undo(env):
    db, da, con = env
    from utils import punch_shift as ps
    rows = [(1, 2, '2026-10-05 09:00:00'), (1, 2, '2026-10-05 10:00:00'), (2, 2, '2026-10-05 18:00:00'),
            (2, 1, '2026-10-05 09:00:00'), (3, 2, '2026-10-12 09:00:00')]
    for emp, dev, t in rows:
        con.execute("INSERT INTO attendance_records (employee_id, device_id, check_time, check_type) VALUES (?, ?, ?, 0)",
                    (emp, dev, t))
    con.execute("INSERT INTO attendance_records (employee_id, device_id, check_time, check_type, source) "
                "VALUES (1, 2, '2026-10-06 09:00:00', 0, 'manual')")
    con.execute("INSERT INTO attendance_records (employee_id, device_id, check_time, check_type) "
                "VALUES (2, 1, '2026-10-05 17:00:00', 0)")   # موجودة أصلًا على جهاز تاني
    con.commit()
    pv = ps.preview(con, [2], '2026-10-01', '2026-10-11', -60)
    assert pv['count'] == 2 and pv['duplicates'] == 1, pv
    res = ps.apply(con, [2], '2026-10-01', '2026-10-11', -60)
    assert res['moved'] == 2
    times = sorted(r[0] for r in con.execute('SELECT check_time FROM attendance_records WHERE employee_id = 1'))
    assert times == ['2026-10-05 08:00:00', '2026-10-05 09:00:00', '2026-10-06 09:00:00'], 'الباليد ماتلمستش'
    assert con.execute("SELECT 1 FROM attendance_records WHERE employee_id = 3 AND check_time = '2026-10-12 09:00:00'").fetchone()
    assert ps.undo(con, res['batch']) == 2
    times = sorted(r[0] for r in con.execute('SELECT check_time FROM attendance_records WHERE employee_id = 1'))
    assert times == ['2026-10-05 09:00:00', '2026-10-05 10:00:00', '2026-10-06 09:00:00']
    assert ps.undo(con, res['batch']) == 0, 'مرة واحدة'


# ------------------------------------------------------------ بصمته تنفع على الجهاز؟

def test_readiness_by_version_and_origin(env):
    db, da, con = env
    con.execute("UPDATE fingerprint_devices SET bio_versions = '{\"1\": \"10\"}' WHERE id = 1")
    con.execute("UPDATE fingerprint_devices SET bio_versions = '{\"1\": \"12\", \"9\": \"7\"}', "
                "serial_number = 'AJE1' WHERE id = 2")
    con.execute("INSERT INTO fingerprint_templates (pin, finger_id, template_type, major_ver, template_data, device_sn)"
                " VALUES ('201', 0, 1, '10', 'x', '192.168.1.201')")
    con.execute("INSERT INTO fingerprint_templates (pin, finger_id, template_type, major_ver, template_data, device_sn)"
                " VALUES ('202', 0, 9, '7', 'y', 'OTHER')")
    con.commit()
    devs = con.execute('SELECT * FROM fingerprint_devices').fetchall()
    cells, labels = da.bio_readiness(con, devs)
    assert cells[('201', 1)] == 'ok' and cells[('201', 2)] == 'none', 'بصمة K40 (10) ماتنفعش على SpeedFace (12)'
    assert cells[('202', 2)] == 'ok' and cells[('202', 1)] == 'none', 'وشّه بإصدار SpeedFace'
    assert cells[('203', 1)] == 'empty'
    assert 'بصمة 12' in labels[2]
    con.execute("UPDATE fingerprint_devices SET bio_versions = NULL WHERE id = 2")
    cells, _ = da.bio_readiness(con, con.execute('SELECT * FROM fingerprint_devices').fetchall())
    assert cells[('201', 2)] == 'unknown'


def test_save_warns_when_he_cannot_punch_anywhere_allowed(env, monkeypatch):
    db, _da, con = env
    import utils.auth as auth
    importlib.reload(auth)
    auth.get_current_license_info = lambda: {'ok': True}
    import app as A
    importlib.reload(A)
    A.app.before_request_funcs[None] = [f for f in A.app.before_request_funcs.get(None, [])
                                        if f.__name__ not in ('check_license_globally', 'enforce_plan_features')]
    import utils.device_access as da2
    monkeypatch.setattr(da2, 'apply_now', lambda: None)
    con.execute("UPDATE fingerprint_devices SET bio_versions = '{\"1\": \"12\"}' WHERE id = 2")
    con.execute("INSERT INTO fingerprint_templates (pin, finger_id, template_type, major_ver, template_data)"
                " VALUES ('201', 0, 1, '10', 'x')")
    con.commit()
    client = A.app.test_client()
    uid = con.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()[0]
    with client.session_transaction() as s:
        s.update({'user_id': uid, 'role': 'admin', 'username': 'admin'})
    j = client.post('/fingerprint/device-access/save', json={'rows': [{'num': '201', 'devices': [2]}]}).get_json()
    assert j['changed'] == 1 and j['warnings'] == ['موظف 201'], j
    page = client.get('/fingerprint/device-access').get_data(as_text=True)
    assert 'fa-exclamation-triangle text-warning small' in page and 'data-ready="none"' in page


def test_pushing_to_a_denied_direct_device_lands_disabled(env, monkeypatch):
    db, da, con = env
    k40 = FakeK40(users=[], templates=[])
    monkeypatch.setattr(da, '_connect', lambda device: k40)
    da.set_allowed_devices(con, ['201'], [2])
    con.commit()
    dev = con.execute('SELECT * FROM fingerprint_devices WHERE id = 1').fetchone()
    emp = con.execute("SELECT * FROM employees WHERE employee_number = '201'").fetchone()
    da.push_direct(con, dev, [emp])
    assert _user(k40, '201').privilege & da.DISABLED_BIT, 'اترفع ببياناته بس متوقف'
    assert '"1": "10"' in con.execute('SELECT bio_versions FROM fingerprint_devices WHERE id = 1').fetchone()[0], \
        'إصدار الجهاز المباشر اتحفظ'


def test_branches_come_from_the_branches_page_and_can_be_assigned(env, monkeypatch):
    db, _da, con = env
    import utils.auth as auth
    importlib.reload(auth)
    auth.get_current_license_info = lambda: {'ok': True}
    import app as A
    importlib.reload(A)
    A.app.before_request_funcs[None] = [f for f in A.app.before_request_funcs.get(None, [])
                                        if f.__name__ not in ('check_license_globally', 'enforce_plan_features')]
    import utils.device_access as da2
    monkeypatch.setattr(da2, 'apply_now', lambda: None)
    con.execute("INSERT OR IGNORE INTO branches (name, is_active) VALUES ('فرع حولي', 1)")
    con.commit()
    client = A.app.test_client()
    uid = con.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()[0]
    with client.session_transaction() as s:
        s.update({'user_id': uid, 'role': 'admin', 'username': 'admin'})
    page = client.get('/fingerprint/device-access').get_data(as_text=True)
    assert 'value="فرع حولي"' in page, 'فرع من صفحة الفروع، حتى لو مفيش موظف فيه لسه'
    assert 'موظف ليس لهم فرع' in page
    j = client.post('/fingerprint/device-access/save', json={'set_branch': 'فرع حولي', 'nums': ['203']}).get_json()
    assert j['moved'] == 1
    assert con.execute("SELECT branch_location FROM employees WHERE employee_number = '203'").fetchone()[0] == 'فرع حولي'
    page = client.get('/employees/edit/3').get_data(as_text=True)
    assert 'بصمة الكف' in page
    assert 'list="branchNames"' in page and '<option value="فرع حولي">' in page, 'خانة الفرع بتقترح الفروع'


def test_editing_an_employee_reaches_direct_devices_now(env, monkeypatch):
    """تعديل الموظف كان بيتبعت لأجهزة ADMS بس — الأجهزة المباشرة كانت مستنية رفع يدوي."""
    db, da, con = env
    k40 = FakeK40(users=[(5, '201', 'old name')], templates=[])
    monkeypatch.setattr(da, '_connect', lambda device: k40)
    con.execute("UPDATE employees SET name = 'الاسم الجديد', card_number = '777' WHERE employee_number = '201'")
    con.commit()
    res = da.push_employee('201', con)
    assert res['pushed'] == 1 and not res['errors'], res
    u = [x for x in k40.users if x.user_id == '201']
    assert u[-1].name == 'الاسم الجديد' and u[-1].uid == 5, 'نفس مكانه على الجهاز'
    # ممنوع على الجهاز ده: بيوصل متوقف
    da.set_allowed_devices(con, ['202'], [2])
    da.push_employee('202', con)
    assert _user(k40, '202').privilege & da.DISABLED_BIT
    # موقوف: مايترفعش
    con.execute("UPDATE employees SET is_active = 0 WHERE employee_number = '203'")
    con.commit()
    assert da.push_employee('203', con)['pushed'] == 0


def test_employee_edit_route_pushes_to_direct_devices():
    src = open(os.path.join(ROOT, 'routes', 'employee_routes.py'), encoding='utf-8').read()
    assert src.count('device_access.push_employee_now(') == 2, 'الإضافة والتعديل'


def test_print_report_groups_by_branch_and_filters(env, monkeypatch):
    db, _da, con = env
    import utils.auth as auth
    importlib.reload(auth)
    auth.get_current_license_info = lambda: {'ok': True}
    import app as A
    importlib.reload(A)
    A.app.before_request_funcs[None] = [f for f in A.app.before_request_funcs.get(None, [])
                                        if f.__name__ not in ('check_license_globally', 'enforce_plan_features')]
    import utils.device_access as da2
    da2.set_allowed_devices(con, ['202'], [2])
    con.commit()
    client = A.app.test_client()
    uid = con.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()[0]
    with client.session_transaction() as s:
        s.update({'user_id': uid, 'role': 'admin', 'username': 'admin'})
    page = client.get('/fingerprint/device-access/print').get_data(as_text=True)
    assert 'تقرير من يبصم وأين' in page and 'الفرع: الإدارة' in page and 'الفرع: السوق' in page
    assert 'كل الأجهزة' in page and 'موظف 202' in page
    row = page[page.index('موظف 202'):page.index('موظف 202') + 600]
    assert 'السوق' in row and 'الإدارة' in row and 'SNADMS1' not in row, 'بأسماء الفروع مش الأجهزة'
    page = client.get('/fingerprint/device-access/print?state=limited').get_data(as_text=True)
    assert 'موظف 202' in page and 'موظف 201' not in page
    page = client.get('/fingerprint/device-access/print?branch=__none__').get_data(as_text=True)
    assert 'موظف 203' in page and 'موظف 201' not in page
    assert 'printReport()' in client.get('/fingerprint/device-access').get_data(as_text=True)


def test_place_labels_use_branch_names(env):
    db, da, con = env
    con.execute("INSERT INTO fingerprint_devices (id, device_name, device_ip, is_active, is_adms, branch_name)"
                " VALUES (3, 'K40-2', '192.168.1.202', 1, 0, 'الإدارة')")
    con.execute("INSERT INTO fingerprint_devices (id, device_name, device_ip, is_active, is_adms)"
                " VALUES (4, 'NOBR', '192.168.1.203', 1, 0)")
    con.commit()
    assert da.place_labels(con, [1, 3]) == ['الإدارة']
    assert da.place_labels(con, [1]) == ['الإدارة (K40)']
    assert da.place_labels(con, [2, 4]) == ['السوق', 'NOBR']


def test_move_to_branch_and_restrict_in_one_step(env, monkeypatch):
    db, _da, con = env
    import utils.auth as auth
    importlib.reload(auth)
    auth.get_current_license_info = lambda: {'ok': True}
    import app as A
    importlib.reload(A)
    A.app.before_request_funcs[None] = [f for f in A.app.before_request_funcs.get(None, [])
                                        if f.__name__ not in ('check_license_globally', 'enforce_plan_features')]
    import utils.device_access as da2
    monkeypatch.setattr(da2, 'apply_now', lambda: None)
    client = A.app.test_client()
    uid = con.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()[0]
    with client.session_transaction() as s:
        s.update({'user_id': uid, 'role': 'admin', 'username': 'admin'})
    j = client.post('/fingerprint/device-access/save',
                    json={'set_branch': 'السوق', 'nums': ['201', '203'], 'restrict': True}).get_json()
    assert j['moved'] == 2 and j['changed'] == 2, j
    m = da2.restriction_map(con)
    assert m['201'][1] == {2} and m['203'][1] == {2}
    assert con.execute("SELECT branch_location FROM employees WHERE employee_number = '203'").fetchone()[0] == 'السوق'
    j = client.post('/fingerprint/device-access/save',
                    json={'set_branch': 'فرع مفيهوش أجهزة', 'nums': ['202'], 'restrict': True}).get_json()
    assert j['no_devices'] and j['changed'] == 0
    page = client.get('/fingerprint/device-access').get_data(as_text=True)
    assert 'id="move-restrict"' in page and 'value="1"' in page or 'value="1' in page


# ------------------------------------------------------------ صفحة الموظف: صوابع ووجه وكف كلٌّ لوحده

def test_breakdown_counts_fingers_face_and_palm_separately(env):
    db, da, con = env
    from utils import biometric_templates as bio
    for fid, t, v in ((0, 1, '10'), (0, 1, '12'), (5, 1, '12'), (0, 9, '7'), (0, 8, '1')):
        con.execute("INSERT INTO fingerprint_templates (pin, finger_id, template_type, major_ver, template_data)"
                    " VALUES ('201', ?, ?, ?, 'x')", (fid, t, v))
    con.commit()
    b = bio.employee_breakdown(con, '201')
    assert b['fingers'] == 2, 'إصبعين — مش 5 صفوف'
    assert b['face'] and b['palm'] == 1
    assert b['finger_versions'] == ['10', '12'] and b['face_versions'] == ['7']
    assert bio.employee_breakdown(con, '202') == {'fingers': 0, 'finger_versions': [], 'face': False,
                                                  'face_versions': [], 'palm': 0, 'palm_versions': []}


def test_speedface_photo_inside_operlog_is_saved(adms):
    c, con, da = adms
    c.get('/iclock/cdata?SN=SNADMS1&options=all')
    c.post('/iclock/cdata?SN=SNADMS1&table=OPERLOG&Stamp=1',
           data='BIOPHOTO PIN=201\tFileName=201.jpg\tType=9\tSize=8\tContent=QUJDREVGR0g=\n',
           content_type='text/plain')
    row = con.execute("SELECT photo_data FROM user_photos WHERE pin = '201'").fetchone()
    assert row and row[0] == 'QUJDREVGR0g='


def test_remove_stopped_button(env, monkeypatch):
    db, _da, con = env
    import utils.auth as auth
    importlib.reload(auth)
    auth.get_current_license_info = lambda: {'ok': True}
    import app as A
    importlib.reload(A)
    A.app.before_request_funcs[None] = [f for f in A.app.before_request_funcs.get(None, [])
                                        if f.__name__ not in ('check_license_globally', 'enforce_plan_features')]
    import utils.device_access as da2
    monkeypatch.setattr(da2, 'apply_now', lambda: None)
    con.execute("UPDATE employees SET is_active = 0, end_of_service_date = '2026-01-01' WHERE employee_number IN ('202', '203')")
    con.execute("UPDATE fingerprint_devices SET serial_number = 'SNADMS1' WHERE id = 2")
    con.execute("INSERT INTO fingerprint_templates (pin, finger_id, template_type, template_data, device_sn)"
                " VALUES ('202', 0, 1, 'T', 'SNADMS1')")
    con.commit()
    client = A.app.test_client()
    uid = con.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()[0]
    with client.session_transaction() as s:
        s.update({'user_id': uid, 'role': 'admin', 'username': 'admin'})
    page = client.get('/fingerprint/device-access').get_data(as_text=True)
    assert 'إزالة الموقوفين من أجهزة ADMS' in page
    j = client.post('/fingerprint/device-access/remove-stopped').get_json()
    assert j['employees'] == 2 and j['deleted'] == 1 and j['backup'] == 1, j
    cmds = {(r[0], r[1]) for r in con.execute("SELECT command_type, payload FROM adms_commands WHERE device_id = 2")}
    assert ('DATA DELETE BIODATA', '{"Pin": "202"}') in cmds, 'بصماته عندنا: بتتمسح من الجهاز'
    assert not any(t == 'DATA DELETE USERINFO' for t, _p in cmds), 'وهو بيفضل متسجّل'
    assert any(t == 'DATA QUERY BIODATA' and '203' in p for t, p in cmds), 'مش عندنا: نطلبها الأول'
    assert not any('201' in p for _t, p in cmds), 'النشط مايتلمسش'


def test_adms_device_known_by_its_name_counts_as_backed_up(env):
    """أجهزة ADMS بتتعرف بالاسم (= الرقم التسلسلي) وعمود serial_number فاضي — البصمة اللي جت منها
    محفوظة فعلًا، فيتمسح على طول مش بعد ٦ ساعات انتظار."""
    db, da, con = env
    con.execute("UPDATE fingerprint_devices SET serial_number = NULL WHERE id = 2")
    con.execute("INSERT INTO fingerprint_templates (pin, finger_id, template_type, template_data, device_sn)"
                " VALUES ('201', 0, 9, 'F', 'SNADMS1')")
    con.commit()
    assert da.adms_restrict(con, 2, '201') == 'deleted'
    cells, _ = da.bio_readiness(con, con.execute('SELECT * FROM fingerprint_devices').fetchall())
    assert cells[('201', 2)] == 'ok'


def test_accept_rejected_punches_and_optionally_allow_the_device(env, monkeypatch):
    db, _da, con = env
    import utils.auth as auth
    importlib.reload(auth)
    auth.get_current_license_info = lambda: {'ok': True}
    import app as A
    importlib.reload(A)
    A.app.before_request_funcs[None] = [f for f in A.app.before_request_funcs.get(None, [])
                                        if f.__name__ not in ('check_license_globally', 'enforce_plan_features')]
    import utils.device_access as da2
    monkeypatch.setattr(da2, 'apply_now', lambda: None)
    da2.set_allowed_devices(con, ['201'], [1])
    for t in ('2026-10-12 08:00:00', '2026-10-12 17:00:00'):
        da2.record_ignored(con, 1, 2, t, da2.WRONG_DEVICE_REASON)
    con.commit()
    client = A.app.test_client()
    uid = con.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()[0]
    with client.session_transaction() as s:
        s.update({'user_id': uid, 'role': 'admin', 'username': 'admin'})
    page = client.get('/fingerprint/device-access').get_data(as_text=True)
    assert 'احسب المحدّدة (سماح)' in page
    ids = [r[0] for r in con.execute('SELECT id FROM ignored_punches ORDER BY id')]
    j = client.post('/fingerprint/device-access/accept-punches', json={'ids': ids[:1]}).get_json()
    assert j['accepted'] == 1 and j['allowed'] == 0
    assert [r[0] for r in con.execute('SELECT check_time FROM attendance_records WHERE employee_id = 1')] == \
        ['2026-10-12 08:00:00'], 'دخلت الحضور'
    assert da2.restriction_map(con)['201'][1] == {1}, 'من غير السماح بالجهاز: لسه ممنوع'
    j = client.post('/fingerprint/device-access/accept-punches', json={'ids': ids[1:], 'allow_device': True}).get_json()
    assert j['accepted'] == 1 and j['allowed'] == 1
    assert da2.restriction_map(con)['201'][1] == {1, 2}, 'اتسمح له بالجهاز'
    assert con.execute('SELECT COUNT(*) FROM ignored_punches').fetchone()[0] == 0


def test_device_new_employees_page_and_missing_fields(env):
    db, _da, con = env
    from utils import device_new_employees as dne
    con.execute("UPDATE employees SET department = 'General', position = 'Employee', salary = 0, name = '201' "
                "WHERE employee_number = '201'")
    dne.record(con, 1, 2)
    con.commit()
    items = dne.page_items(con, 'new')
    assert len(items) == 1 and items[0]['device'] == 'SNADMS1' and items[0]['location'] == 'السوق'
    assert {'الاسم', 'القسم', 'الوظيفة', 'الراتب', 'الرقم المدني'} <= set(items[0]['must'])
    assert 'الفرع' not in items[0]['must'], 'فرعه مكتوب'
    assert any(i['number'] == '203' and 'الفرع' in i['must'] for i in dne.page_items(con, 'all'))


def test_lookup_on_an_ip_device_separates_user_and_fingers(env, monkeypatch):
    db, da, con = env
    k40 = FakeK40(users=[(7, '201', 'أحمد')], templates=[(7, 0, b'\x01' * 40), (7, 6, b'\x02' * 50)])
    monkeypatch.setattr(da, '_connect', lambda device: k40)
    dev = con.execute('SELECT * FROM fingerprint_devices WHERE id = 1').fetchone()
    r = da.lookup_direct(dev, '201')
    assert r['found'] and r['user']['uid'] == 7 and r['user']['name'] == 'أحمد' and not r['user']['disabled']
    assert [(f['fid'], f['size']) for f in r['fingers']] == [(0, 40), (6, 50)]
    assert da.lookup_direct(dev, '999') == {'found': False, 'device_users': 1, 'fp_version': '10', 'serial': 'K40SN001'}


def test_lookup_pages_render(env, monkeypatch):
    db, _da, con = env
    import utils.auth as auth
    importlib.reload(auth)
    auth.get_current_license_info = lambda: {'ok': True}
    import app as A
    importlib.reload(A)
    A.app.before_request_funcs[None] = [f for f in A.app.before_request_funcs.get(None, [])
                                        if f.__name__ not in ('check_license_globally', 'enforce_plan_features')]
    client = A.app.test_client()
    uid = con.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()[0]
    with client.session_transaction() as s:
        s.update({'user_id': uid, 'role': 'admin', 'username': 'admin'})
    assert 'موظفين جداد من أجهزة البصمة' in client.get('/employees/device-new?scope=all').get_data(as_text=True)
    assert 'استعلام عن موظف من الجهاز' in client.get('/fingerprint/device-lookup').get_data(as_text=True)
    j = client.post('/fingerprint/device-lookup', json={'device_id': 2, 'pin': '201', 'refresh': True}).get_json()
    assert j['success'] and j['adms'] and j['queued'] and j['ours']['employee']['name'] == 'موظف 201'
    assert con.execute("SELECT COUNT(*) FROM adms_commands WHERE device_id = 2 AND payload LIKE '%201%'").fetchone()[0] == 3


def test_fingerprint_settings_page_changes_mode_and_reapplies(env, monkeypatch):
    db, _da, con = env
    import utils.auth as auth
    importlib.reload(auth)
    auth.get_current_license_info = lambda: {'ok': True}
    import app as A
    importlib.reload(A)
    A.app.before_request_funcs[None] = [f for f in A.app.before_request_funcs.get(None, [])
                                        if f.__name__ not in ('check_license_globally', 'enforce_plan_features')]
    import utils.device_access as da2
    monkeypatch.setattr(da2, 'apply_now', lambda: None)
    da2.set_allowed_devices(con, ['201'], [1])
    con.commit()
    client = A.app.test_client()
    uid = con.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()[0]
    with client.session_transaction() as s:
        s.update({'user_id': uid, 'role': 'admin', 'username': 'admin'})
    page = client.get('/fingerprint/settings').get_data(as_text=True)
    assert 'إعدادات البصمة' in page and 'حذف بصماته فقط' in page and 'تعطيل الموظف' in page
    j = client.post('/fingerprint/settings', json={'devices': [{'id': 2, 'mode': 'disable'}]}).get_json()
    assert j['changed'] == 1 and j['commands'] >= 1, j
    assert con.execute('SELECT lock_mode FROM fingerprint_devices WHERE id = 2').fetchone()[0] == 'disable'
    assert con.execute("SELECT 1 FROM adms_commands WHERE device_id = 2 AND payload LIKE '%\"Enabled\": 0%'").fetchone()
    assert da2.lock_mode(con.execute('SELECT * FROM fingerprint_devices WHERE id = 1').fetchone()) == 'disable', 'IP افتراضي: تعطيل'


def test_punch_shift_whole_day_after_power_cut(env):
    """الكهربا فصلت والجهاز بقى سابق بيوم: بصمات الخميس 1/10 اتسجّلت الجمعة 2/10 (إجازة) — «رجّع» يوم كامل."""
    db, da, con = env
    from utils import punch_shift as ps
    for emp, t in ((1, '2026-10-02 07:58:00'), (1, '2026-10-02 16:03:00'), (2, '2026-10-02 08:10:00'),
                   (1, '2026-10-03 08:00:00')):            # السبت 3/10 = الجمعة… لحد ما الساعة اتظبطت
        con.execute("INSERT INTO attendance_records (employee_id, device_id, check_time, check_type) VALUES (?, 2, ?, 0)",
                    (emp, t))
    con.execute("INSERT INTO attendance_records (employee_id, device_id, check_time, check_type) "
                "VALUES (2, 1, '2026-10-01 12:00:00', 0)")   # جهاز تاني ساعته سليمة: مايتلمسش
    con.commit()
    res = ps.apply(con, [2], '2026-10-02 00:00', '2026-10-02 23:59:59', -1440)
    assert res['moved'] == 3, res
    days = sorted(r[0] for r in con.execute("SELECT check_time FROM attendance_records WHERE device_id = 2"))
    assert days == ['2026-10-01 07:58:00', '2026-10-01 08:10:00', '2026-10-01 16:03:00', '2026-10-03 08:00:00'], days
    assert con.execute("SELECT COUNT(*) FROM attendance_records WHERE check_time LIKE '2026-10-02%'").fetchone()[0] == 0, \
        'الجمعة (الإجازة) بقت فاضية'
    assert con.execute("SELECT 1 FROM attendance_records WHERE device_id = 1 AND check_time = '2026-10-01 12:00:00'").fetchone()
    assert ps.undo(con, res['batch']) == 3


def test_punch_shift_page_takes_days(env):
    db, da, con = env
    import importlib
    import utils.auth as auth
    importlib.reload(auth)
    auth.get_current_license_info = lambda: {'ok': True}
    import app as A
    importlib.reload(A)
    A.app.before_request_funcs[None] = [f for f in A.app.before_request_funcs.get(None, [])
                                        if f.__name__ not in ('check_license_globally', 'enforce_plan_features')]
    c = A.app.test_client()
    uid = con.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()[0]
    with c.session_transaction() as s:
        s.update({'user_id': uid, 'role': 'admin', 'username': 'admin'})
    page = c.get('/fingerprint/punch-shift').get_data(as_text=True)
    assert 'id="days"' in page and 'التراجع' in page
    body = {'action': 'preview', 'devices': [2], 'date_from': '2026-10-02 00:00', 'date_to': '2026-10-09 23:59'}
    assert c.post('/fingerprint/punch-shift', json=dict(body, minutes=-3 * 1440 - 90)).get_json()['success'], 'أيام وساعات'
    j = c.post('/fingerprint/punch-shift', json=dict(body, minutes=-400 * 1440)).get_json()
    assert not j['success'] and 'سنة' in j['message']
