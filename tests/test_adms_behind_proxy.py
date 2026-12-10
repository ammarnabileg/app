"""جهازُ البصمة خلف وسيط Coolify.

## ما وقع

في Apache يُكتب بيدٍ: `/iclock` بلا إجبار HTTPS ويذهب إلى خادم البصمة.
وفي Coolify يُعلن `hr_adms` بدومين `http://<الدومين>/iclock`، فوقع عطلان
صامتان — الجهازُ يسكت، ولا يصل النظامَ طلبٌ ليُسجِّل شيئًا:

1. **المنفذ:** الصورةُ كانت تعلن `EXPOSE 5000 8081` للخدمتين، وTraefik حين لا
   يُعطى منفذًا يختار **الأصغر** — فيُرسل البصمة إلى 5000 في حاوية لا يسمع
   فيها أحدٌ على 5000.
2. **البادئة:** Coolify يقصّ `/iclock` من الطلب قبل تمريره، والخادمُ لا
   يجيب إلا تحت `/iclock`.

يُشغَّل:  python -m pytest tests/test_adms_behind_proxy.py -v
"""
import os
import re
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


@pytest.fixture
def adms(tmp_path, monkeypatch):
    import importlib
    monkeypatch.setenv('HR_DATA_DIR', str(tmp_path))
    import utils.db as db
    importlib.reload(db)
    db.init_db()
    con = sqlite3.connect(os.path.join(str(tmp_path), 'hr_system.db'))
    con.execute("INSERT INTO fingerprint_devices (device_name, device_ip, is_active, is_adms) "
                "VALUES ('SNPROXY1', '10.0.0.5', 1, 1)")
    req = [r for r in con.execute('PRAGMA table_info(employees)') if r[3] == 1 and r[4] is None and r[1] != 'id']
    v = {r[1]: (1 if r[2].upper() in ('INTEGER', 'REAL', 'NUMERIC') else 'x') for r in req}
    v.update({'employee_number': '101', 'name': 'emp', 'is_active': 1})
    con.execute(f"INSERT INTO employees ({', '.join(v)}) VALUES ({', '.join('?' * len(v))})", list(v.values()))
    con.commit()
    con.close()
    import routes.adms_routes as R
    importlib.reload(R)
    import adms_server
    importlib.reload(adms_server)
    return adms_server.app.test_client(), os.path.join(str(tmp_path), 'hr_system.db')


@pytest.mark.parametrize('prefix', ['/iclock', ''])
def test_the_device_session_works_with_and_without_the_prefix(adms, prefix):
    """`/iclock/cdata` (Apache، أو Coolify بلا قصّ) و`/cdata` (Coolify يقصّ)."""
    c, path = adms
    assert c.get(f'{prefix}/cdata?SN=SNPROXY1&options=all').status_code == 200
    r = c.post(f'{prefix}/cdata?SN=SNPROXY1&table=ATTLOG&Stamp=1',
               data='101\t2026-09-25 08:01:00\t0\t1\t0\t0\n', content_type='text/plain')
    assert r.status_code == 200 and r.get_data(as_text=True).startswith('OK')
    assert c.get(f'{prefix}/getrequest?SN=SNPROXY1').status_code == 200
    assert c.get(f'{prefix}/cdata?SN=healthcheck').status_code == 200
    con = sqlite3.connect(path)
    try:
        n = con.execute('SELECT COUNT(*) FROM attendance_records').fetchone()[0]
    finally:
        con.close()
    assert n == 1, 'البصمةُ سُجِّلت'


def test_the_image_does_not_expose_both_ports():
    """Traefik يختار أصغرَ منفذٍ معلَن: صورةٌ تعلن 5000 و8081 تُرسل البصمةَ إلى 5000."""
    text = open(os.path.join(ROOT, 'Dockerfile'), encoding='utf-8').read()
    exposed = re.findall(r'^\s*EXPOSE\s+(.+)$', text, re.M)
    ports = {p for line in exposed for p in line.split()}
    assert not ({'5000', '8081'} <= ports), exposed


def test_each_coolify_service_exposes_its_own_port():
    text = open(os.path.join(ROOT, 'docker-compose.coolify.yml'), encoding='utf-8').read()

    def block(name):
        m = re.search(rf'^  {name}:\n(.*?)(?=^  \S|\Z)', text, re.M | re.S)
        return m.group(1) if m else ''
    assert re.search(r'expose:\s*\n\s*-\s*"5000"', block('hr_web'))
    assert re.search(r'expose:\s*\n\s*-\s*"8081"', block('hr_adms'))
    assert '"5000"' not in block('hr_adms')


# ------------------------------------------------ HTTPS: الجهازُ يصل hr_web

@pytest.fixture
def web(adms, monkeypatch):
    """التطبيقُ الكامل بحارس الترخيص — والرخصةُ **غيرُ صالحة** عمدًا."""
    import importlib
    import app as A
    importlib.reload(A)
    monkeypatch.setattr(A, 'get_current_license_info', lambda: {'ok': False})
    A.app.config['TESTING'] = True
    return A.app.test_client(), adms[1]


@pytest.mark.parametrize('prefix', ['/iclock', ''])
def test_a_device_on_https_reaches_the_web_service_too(web, prefix):
    """موجِّهُ /iclock في Coolify على HTTP وحده؛ الجهازُ على HTTPS يصل hr_web —
    فيُسجَّل هنا في القاعدة نفسِها، ولو تعثّرت الرخصة: الجهازُ لا يتبع تحويلة."""
    c, path = web
    r = c.post(f'{prefix}/cdata?SN=SNPROXY1&table=ATTLOG&Stamp=1',
               data='101\t2026-09-25 09:15:00\t0\t1\t0\t0\n', content_type='text/plain')
    assert r.status_code == 200 and r.get_data(as_text=True).startswith('OK'), (r.status_code, r.headers.get('Location'))
    assert c.get(f'{prefix}/getrequest?SN=SNPROXY1').status_code == 200
    assert c.get(f'{prefix}/cdata?SN=healthcheck').status_code == 200
    con = sqlite3.connect(path)
    try:
        assert con.execute('SELECT COUNT(*) FROM attendance_records').fetchone()[0] == 1
    finally:
        con.close()


def test_adms_admin_screens_stay_behind_the_license(web):
    c, _ = web
    for u in ('/iclock/adms/commands', '/adms/commands', '/iclock/api/adms/commands'):
        r = c.get(u)
        assert r.status_code == 302 and '/license' in r.headers.get('Location', ''), (u, r.status_code)


def test_two_devices_behind_the_same_proxy_address_stay_separate(tmp_path, monkeypatch):
    """EDC: كل الأجهزة بتوصل من 172.25.0.1 (Apache ← Docker). جهاز جديد لسه مااتعتمدش مايتطابقش على
    الجهاز القديم بالعنوان ولا يغيّر اسمه؛ وإضافته بنفس العنوان ماتقعش بـ UNIQUE؛ و«آخر نشاط» للجهاز
    اللي اتصل بس."""
    import importlib
    monkeypatch.setenv('HR_DATA_DIR', str(tmp_path))
    import utils.db as db
    importlib.reload(db)
    db.init_db()
    path = os.path.join(str(tmp_path), 'hr_system.db')
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("INSERT INTO fingerprint_devices (device_name, device_ip, is_active, is_adms) "
                "VALUES ('BZD5254400350', '127.0.0.1', 1, 1)")
    con.commit()
    import routes.adms_routes as R
    importlib.reload(R)
    import adms_server
    importlib.reload(adms_server)
    c = adms_server.app.test_client()          # remote_addr = 127.0.0.1 للجهازين — زي الوسيط
    c.get('/iclock/cdata?SN=NEWDEV000123&options=all')
    rows = {r['device_name']: r for r in con.execute('SELECT * FROM fingerprint_devices')}
    assert set(rows) == {'BZD5254400350'}, 'الجهاز القديم ما اتغيّرش اسمه للرقم الجديد'
    assert con.execute("SELECT 1 FROM pending_adms_devices WHERE device_sn = 'NEWDEV000123'").fetchone()
    # إضافة الجهاز الجديد بنفس العنوان (اللي كان بيطلع UNIQUE constraint failed)
    con.execute("INSERT INTO fingerprint_devices (device_name, device_ip, is_active, is_adms, serial_number) "
                "VALUES ('NEWDEV000123', '127.0.0.1', 1, 1, 'NEWDEV000123')")
    con.execute("UPDATE fingerprint_devices SET last_activity = '2000-01-01 00:00:00'")
    con.commit()
    c.get('/iclock/cdata?SN=NEWDEV000123&options=all')
    act = {r['device_name']: r['last_activity'] for r in con.execute('SELECT device_name, last_activity FROM fingerprint_devices')}
    assert act['BZD5254400350'] == '2000-01-01 00:00:00', 'الجهاز اللي مااتصلش ماتحدّثش'
    assert act['NEWDEV000123'] != '2000-01-01 00:00:00'


def test_the_add_form_accepts_a_second_adms_device_on_the_same_address(tmp_path, monkeypatch):
    import importlib
    monkeypatch.setenv('HR_DATA_DIR', str(tmp_path))
    import utils.db as db
    importlib.reload(db)
    db.init_db()
    path = os.path.join(str(tmp_path), 'hr_system.db')
    con = sqlite3.connect(path)
    con.execute("INSERT INTO fingerprint_devices (device_name, device_ip, is_active, is_adms) VALUES ('AAA11111111', '172.25.0.1', 1, 1)")
    con.commit()
    import utils.auth as auth
    importlib.reload(auth)
    auth.get_current_license_info = lambda: {'ok': True}
    import app as A
    importlib.reload(A)
    A.app.before_request_funcs[None] = [f for f in A.app.before_request_funcs.get(None, [])
                                        if f.__name__ not in ('check_license_globally', 'enforce_plan_features')]
    import routes.attendance_routes as AR
    monkeypatch.setattr(AR, 'get_effective_max_devices', lambda: 10)
    cl = A.app.test_client()
    uid = con.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()[0]
    with cl.session_transaction() as s:
        s.update({'user_id': uid, 'role': 'admin', 'username': 'admin'})
    cl.post('/fingerprint/devices/add', data={'device_name': 'BBB22222222', 'device_ip': '172.25.0.1',
                                              'device_port': '4370', 'is_adms': '1'})
    assert con.execute("SELECT COUNT(*) FROM fingerprint_devices WHERE device_ip = '172.25.0.1'").fetchone()[0] == 2
    # نفس الرقم التسلسلي مرتين: مرفوض برسالة واضحة
    r = cl.post('/fingerprint/devices/add', data={'device_name': 'BBB22222222', 'device_ip': '172.25.0.1',
                                                  'device_port': '4370', 'is_adms': '1'}, follow_redirects=True)
    import json as _j
    assert _j.dumps('يوجد جهاز مسجّل بالرقم التسلسلي BBB22222222 بالفعل')[1:-1] in r.get_data(as_text=True)
    # جهاز عادي (سحب بالـ IP) بنفس العنوان والمنفذ: مرفوض
    cl.post('/fingerprint/devices/add', data={'device_name': 'P1', 'device_ip': '10.0.0.9', 'device_port': '4370'})
    r = cl.post('/fingerprint/devices/add', data={'device_name': 'P2', 'device_ip': '10.0.0.9', 'device_port': '4370'},
                follow_redirects=True)
    assert _j.dumps('يوجد جهاز مسجّل بالعنوان 10.0.0.9:4370 بالفعل')[1:-1] in r.get_data(as_text=True)
