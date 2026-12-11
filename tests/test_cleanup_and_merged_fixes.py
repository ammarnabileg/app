# -*- coding: utf-8 -*-
"""تنظيف السجلات بكلمة سرّ الحساب، وعدم قبول كلمة السرّ القديمة الثابتة."""
import os
import sqlite3
import importlib
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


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
    from werkzeug.security import generate_password_hash
    con.execute("UPDATE users SET password = ? WHERE username = 'admin'", (generate_password_hash('MyPass99'),))
    con.commit()
    admin = con.execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]
    c = A.app.test_client()
    with c.session_transaction() as s:
        s.update({'user_id': admin, 'role': 'admin', 'username': 'admin'})
    yield c, con
    con.close()


def test_cleanup_refuses_the_old_hardcoded_password(web):
    c, con = web
    r = c.post('/admin/cleanup', json={'password': '11225588', 'actions': ['clear_logs']})
    assert r.status_code == 403


def test_cleanup_accepts_the_account_password_and_logs_it(web):
    c, con = web
    r = c.post('/admin/cleanup', json={'password': 'MyPass99', 'actions': ['clear_logs']})
    assert r.get_json()['success']
    assert con.execute("SELECT COUNT(*) FROM sensitive_audit_log WHERE action = 'admin.cleanup'").fetchone()[0] == 1


def test_cleanup_ignores_unknown_actions_and_needs_one(web):
    c, con = web
    assert c.post('/admin/cleanup', json={'password': 'MyPass99', 'actions': ['drop_everything']}).status_code == 400
    from utils import sensitive_ops; sensitive_ops.ensure_schema(con)
    assert con.execute("SELECT COUNT(*) FROM sensitive_audit_log WHERE action = 'admin.cleanup'").fetchone()[0] == 0


def test_no_hardcoded_cleanup_password_left():
    src = open(os.path.join(ROOT, 'routes', 'admin_routes.py'), encoding='utf-8').read()
    assert '11225588' not in src


def test_preset_department_manager_is_scoped_to_their_department(web):
    c, con = web
    con.execute("INSERT INTO departments_master (name) VALUES ('قسم ع')")
    dep = con.execute("SELECT id FROM departments_master WHERE name='قسم ع'").fetchone()[0]
    con.execute("INSERT INTO users (username,password,full_name,role,managed_department_id) "
                "VALUES ('dm','x','dm','viewer',?)", (dep,))
    uid = con.execute("SELECT id FROM users WHERE username='dm'").fetchone()[0]
    rid = con.execute("SELECT id FROM roles WHERE name='مدير قسم'").fetchone()[0]
    con.execute("INSERT INTO user_roles (user_id, role_id) VALUES (?,?)", (uid, rid))
    con.commit()
    import app as A, utils.auth as auth
    with A.app.test_request_context('/'):
        from flask import session
        session['user_id'] = uid
        assert auth.get_allowed_department_name() == 'قسم ع'


def test_dead_legacy_salary_stubs_are_gone(web):
    c, con = web
    assert c.post('/salaries/add').status_code == 404
    assert c.post('/salaries/add_from_report').status_code == 404
    assert c.get('/salary_settings_v2').status_code == 302
    html = open(os.path.join(ROOT, 'templates', 'leaves.html'), encoding='utf-8').read()
    assert 'viewLeaveDetails' not in html
