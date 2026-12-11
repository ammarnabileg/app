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
