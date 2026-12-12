"""إنهاء الخدمة: منع التكرار، والإلغاء، وتسجيل الإيقاف في سجل الموظف.

كان ممكن يتسجّل لنفس الموظف إنهاء خدمة مرتين (بسببين وصافيين مختلفين)، وكان
الإنهاء يقفل الموظف من غير ما يسجّل ده في سجل تعديلاته.
"""
from tests.test_eos_kuwait_reasons import env, web, _post, _records  # noqa: F401


def _log(conn, emp):
    return [(r['field'], r['old_value'], r['new_value']) for r in conn.execute(
        "SELECT * FROM employee_audit_log WHERE employee_id=? ORDER BY id", (emp,))]


def test_second_eos_for_same_employee_is_refused(web):
    c, conn = web
    _post(c)
    assert len(_records(conn)) == 1
    r = _post(c, reason='termination')
    assert r.status_code == 302
    assert len(_records(conn)) == 1, 'إنهاء خدمة تاني لنفس الموظف اتسجّل'


def test_eos_logs_the_deactivation(web):
    c, conn = web
    _post(c)
    assert conn.execute("SELECT is_active FROM employees WHERE id=1").fetchone()[0] == 0
    assert ('is_active', '1', '0') in _log(conn, 1)


def test_cancel_last_record_reactivates_and_logs(web):
    c, conn = web
    _post(c)
    rid = _records(conn)[0]['id']
    c.post(f'/eos/cancel/{rid}')
    assert _records(conn) == []
    e = conn.execute("SELECT is_active, end_of_service_date FROM employees WHERE id=1").fetchone()
    assert e['is_active'] == 1 and e['end_of_service_date'] is None
    log = _log(conn, 1)
    assert ('is_active', '0', '1') in log
    assert any(f == 'end_of_service_record' and n == 'ملغي' for f, _, n in log)
    _post(c, reason='termination')     # بعد الإلغاء ينفع يتعمل من جديد
    assert len(_records(conn)) == 1 and _records(conn)[0]['reason'] == 'termination'


def test_cancel_one_of_two_legacy_duplicates_keeps_employee_ended(web):
    c, conn = web
    _post(c)
    conn.execute("INSERT INTO end_of_service_records (employee_id, termination_date, reason,"
                 " years_of_service, reward_amount, net_payout) VALUES (1,'2026-01-01','termination',5,0,0)")
    conn.commit()
    first = _records(conn)[0]['id']
    c.post(f'/eos/cancel/{first}')
    assert len(_records(conn)) == 1
    assert conn.execute("SELECT is_active FROM employees WHERE id=1").fetchone()[0] == 0


def test_list_shows_cancel_and_edit_form_warns(web):
    c, conn = web
    _post(c)
    assert '/eos/cancel/' in c.get('/eos/list').get_data(as_text=True)
    html = c.get('/employees/edit/2').get_data(as_text=True)
    assert 'name="is_active"' in html
    assert 'لا يسجّل إنهاء خدمة' in html
