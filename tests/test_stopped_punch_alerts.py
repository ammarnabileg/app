"""تنبيه «موظف موقوف أو منتهية خدمته لسه بيبصم» (utils/stopped_punch_alerts)."""
from datetime import date, timedelta

from tests.test_eos_kuwait_reasons import env, web  # noqa: F401

D = lambda n: (date.today() - timedelta(days=n)).isoformat()


def _ign(conn, emp, day, t='15:00:00'):
    from utils import device_access as da
    da.record_ignored(conn, emp, 1, f'{day} {t}')
    conn.commit()


def test_classifies_each_case(web):
    c, conn = web
    conn.execute("UPDATE employees SET is_active=0 WHERE id IN (1,2,3)")
    conn.execute("UPDATE employees SET end_of_service_date=? WHERE id=2", (D(10),))
    conn.execute("UPDATE employees SET end_of_service_date=? WHERE id=3", (D(1),))
    conn.commit()
    _ign(conn, 1, D(5))            # موقوف بالغلط
    _ign(conn, 2, D(3))            # بعد إنهاء الخدمة
    _ign(conn, 3, D(4))            # قبل آخر يوم خدمة
    _ign(conn, 4, D(200))          # قديم: برّه النافذة
    items = {i['id']: i for i in c.get('/api/alerts/stopped_punches').get_json()['items']}
    assert items[1]['kind'] == 'no_eos' and items[1]['can_accept']
    assert items[2]['kind'] == 'after_eos' and not items[2]['can_accept']
    assert items[3]['kind'] == 'before_eos'
    assert 4 not in items


def test_dismiss_hides_it(web):
    c, conn = web
    conn.execute("UPDATE employees SET is_active=0 WHERE id=1"); conn.commit()
    _ign(conn, 1, D(2))
    c.post('/api/alerts/stopped_punches/1/dismiss')
    assert c.get('/api/alerts/stopped_punches').get_json()['items'] == []
    assert conn.execute("SELECT COUNT(*) FROM ignored_punches").fetchone()[0] == 1


def test_accept_reactivates_wrongly_stopped_and_restores(web):
    c, conn = web
    conn.execute("UPDATE employees SET is_active=0 WHERE id=1"); conn.commit()
    _ign(conn, 1, D(3)); _ign(conn, 1, D(2))
    d = c.post('/api/alerts/stopped_punches/1/accept').get_json()
    assert d['accepted'] == 2 and d['reactivated']
    assert conn.execute("SELECT is_active FROM employees WHERE id=1").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM attendance_records WHERE employee_id=1").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM employee_audit_log WHERE employee_id=1 AND field='is_active' AND new_value='1'").fetchone()[0] == 1


def test_accept_after_eos_only_takes_days_up_to_last_day(web):
    c, conn = web
    conn.execute("UPDATE employees SET is_active=0, end_of_service_date=? WHERE id=1", (D(3),)); conn.commit()
    _ign(conn, 1, D(4)); _ign(conn, 1, D(1))
    d = c.post('/api/alerts/stopped_punches/1/accept').get_json()
    assert d['accepted'] == 1 and not d['reactivated']
    assert conn.execute("SELECT is_active FROM employees WHERE id=1").fetchone()[0] == 0


def test_bell_is_in_the_layout(web):
    c, conn = web
    assert 'stoppedPunchContainer' in c.get('/eos/list').get_data(as_text=True)
