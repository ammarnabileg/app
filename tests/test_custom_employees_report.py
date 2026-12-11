# -*- coding: utf-8 -*-
"""التقرير الشامل (/fingerprint/custom_employees_report و monthly_employees_report_new).

كان:
  * يوم الإجازة الأسبوعية بلا بصمة يُحسب **غيابًا ويُخصم** — التقرير الذكي يكتب «إجازة أسبوعية»
    والـ API يبحث عن «عطلة أسبوعية»؛
  * شغلُ يوم الراحة أو العطلة الرسمية يُحسب حضورًا عاديًّا بتأخيرٍ وانصراف مبكر، بلا أوفرتايم؛
  * أعمدة الساعات المطلوبة/الفعلية/الناقصة و«مرضي/طارئ» صفرٌ ثابت؛
  * الساعات تُعرض بكسر (9.82) لا «9:49».
"""
import importlib
import os
import sqlite3

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv('HR_DATA_DIR', str(tmp_path))
    import utils.db as db
    importlib.reload(db)
    db.init_db()
    con = sqlite3.connect(db.DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("INSERT INTO employees (id, name, employee_number, department, position, hire_date, salary, is_active,"
                " weekly_leave_selected_days, default_start_time, default_end_time)"
                " VALUES (1, 'A', '101', 'D', 'P', '2025-01-01', 300, 1, '5,6', '08:00', '16:00')")
    # 2026-09-01 ثلاثاء … 09-07 اثنين. الجمعة 4 والسبت 5 راحة. الاثنين 7 عطلة رسمية.
    for t in ('2026-09-01 08:10:00', '2026-09-01 17:59:00',      # 9:49
              '2026-09-02 08:00:00',                             # بصمة واحدة
              '2026-09-04 09:00:00', '2026-09-04 13:00:00',      # شغل الجمعة 4 ساعات
              '2026-09-06 08:00:00', '2026-09-06 16:00:00',
              '2026-09-07 08:00:00', '2026-09-07 16:00:00'):     # شغل العطلة 8 ساعات
        con.execute("INSERT INTO attendance_records (employee_id, device_id, check_time, check_type) VALUES (1, 1, ?, 0)", (t,))
    con.execute("INSERT INTO official_holidays (date, name, type) VALUES ('2026-09-07', 'X', 'national')")
    con.commit()
    import utils.auth as auth
    importlib.reload(auth)
    auth.get_current_license_info = lambda: {'ok': True}
    # smart_reports يأخذ مسار القاعدة وقت الاستيراد — يُعاد تحميله لكلّ قاعدة اختبار.
    import smart_reports
    importlib.reload(smart_reports)
    import routes.report_routes as RR
    importlib.reload(RR)
    import app as A
    importlib.reload(A)
    A.app.before_request_funcs[None] = [f for f in A.app.before_request_funcs.get(None, [])
                                        if f.__name__ not in ('check_license_globally', 'enforce_plan_features')]
    c = A.app.test_client()
    uid = con.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()[0]
    with c.session_transaction() as s:
        s.update({'user_id': uid, 'role': 'admin', 'username': 'admin'})
    yield c, con
    con.close()


def _row(c):
    r = c.get('/api/fingerprint/custom_employees_report?start_date=2026-09-01&end_date=2026-09-07').get_json()
    assert r['success'], r
    return r['rows'][0]


def test_rest_days_and_holidays_are_not_absence_and_their_work_is_overtime(client):
    c, con = client
    row = _row(c)
    st = {x['date']: x for x in row['daily_cells']}
    assert st['2026-09-05']['status'] == 'weekly_off', 'السبت راحة — لا غياب'
    assert st['2026-09-04']['status'] == 'weekly_off' and st['2026-09-04']['overtime_minutes'] == 240
    assert st['2026-09-04']['late_minutes'] == 0, 'لا تأخير في يوم الراحة'
    assert st['2026-09-07']['status'] == 'holiday' and st['2026-09-07']['overtime_minutes'] == 480
    s, f = row['stats'], row['financials']
    assert (s['present_days'], s['absent_days'], s['weekly_off_days'], s['holiday_days']) == (3, 1, 2, 1)
    assert s['work_days'] == 7
    # الساعات والفلوس من محرك الرواتب (2.45.2): نفس كشف الرواتب، مش حساب تاني في التقرير.
    assert f['source'] == 'payroll_engine'
    assert s['required_hours'] == 32 and abs(s['basic_hours'] + s['missing_hours'] - 32) < 1e-6
    assert s['overtime_hours'] >= 12, 'شغل الراحة والعطلة كله إضافي، وزيادة بعد الشفت في الأيام العادية'
    import utils.payroll_engine as pe
    from datetime import date
    per = (date(2026, 9, 1), date(2026, 9, 7))
    met = pe.compute_month_metrics(con, 9, 2026, pe.fetch_payroll_employees(con, period=per), period=per)[1]
    assert s['total_late_mins'] == met['late_actual_mins'], 'التأخير المحسوب في الكشف (بعد السماح)'
    assert f['overtime_reward'] > 0 and f['total_deduction'] > 0


def test_sick_leave_column(client):
    c, con = client
    lt = con.execute("INSERT INTO leave_types (name, days_per_year) VALUES ('إجازة مرضية تجربة', 15)").lastrowid
    con.execute("INSERT INTO leave_requests (employee_id, leave_type_id, start_date, end_date, status, days_count)"
                " VALUES (1, ?, '2026-09-03', '2026-09-03', 'approved', 1)", (lt,))
    con.commit()
    s = _row(c)['stats']
    assert s['sick_days'] == 1 and s['leave_days'] == 1 and s['absent_days'] == 0
    assert s['work_days'] == 7, 'يوم الإجازة من أيام الفترة'


@pytest.mark.parametrize('tpl', ['custom_employees_report.html'])
def test_templates_show_hours_as_hh_mm(tpl):
    src = open(os.path.join(ROOT, 'templates', tpl), encoding='utf-8').read()
    assert '? c.work_hours :' not in src, 'خلية اليوم بكسر (9.82)'
    assert 'total_overtime_mins / 60}' not in src and 'total_late_mins / 60}' not in src
    assert 'fmtHM(c.work_hours)' in src and 'fmtHM(r.stats.required_hours)' in src
    assert '>0</td>' not in src, 'مفيش أعمدة صفر ثابت'


def test_broken_symbols_are_gone():
    for tpl in ('custom_attendance_summary.html', 'attendance_summary.html'):
        src = open(os.path.join(ROOT, 'templates', tpl), encoding='utf-8').read()
        assert '&#1F5C4A;' not in src and '&#163F32;' not in src


def test_attendance_summary_shows_rest_days_and_leaves(client):
    c, con = client
    lt = con.execute("INSERT INTO leave_types (name, days_per_year) VALUES ('سنوية تجربة', 30)").lastrowid
    con.execute("INSERT INTO leave_requests (employee_id, leave_type_id, start_date, end_date, status, days_count)"
                " VALUES (1, ?, '2026-09-03', '2026-09-03', 'approved', 1)", (lt,))
    con.commit()
    r = c.get('/api/fingerprint/custom_attendance_summary?start_date=2026-09-01&end_date=2026-09-07').get_json()
    row = next(x for x in r['rows'] if str(x['employee_number']) == '101')
    st = {x['date']: x['status'] for x in row['cells']}
    assert st['2026-09-05'] == 'weekly_off' and st['2026-09-03'] == 'leave'


# ------------------------------------------------ التقرير الشهري القديم (salary_utils v3) والتقارير الشبيهة

def test_v3_rest_day_work_is_weekend_overtime_without_late(client):
    c, con = client
    from utils.salary_utils import calculate_salary_for_employee_v3
    r = calculate_salary_for_employee_v3(con, 1, 9, 2026)
    d = {x['date']: x for x in r['details']}
    assert d['2026-09-04']['status'] == 'Weekend Work' and d['2026-09-04']['late_mins'] == 0
    assert d['2026-09-04']['early_mins'] == 0 and d['2026-09-04']['ot_mins'] == 240
    assert d['2026-09-07']['status'] == 'Holiday Work' and d['2026-09-07']['ot_mins'] == 480
    s = r['stats']
    assert s['ot_weekend_mins'] == 240 and s['ot_holiday_mins'] == 480
    from utils.labor_law import daily_divisor
    hourly = 300 / daily_divisor(con, 2026, 9) / 8
    want = ((s.get('ot_weekday_mins', 0) * 1.25 + 240 * 1.5 + 480 * 2.0) / 60) * hourly
    assert r['ot_amount'] == pytest.approx(want, abs=0.001), 'كل نوع بمعامله'


def test_v3_weekend_comes_from_selected_days():
    from utils.salary_utils import weekend_days_py
    assert weekend_days_py({'weekly_leave_selected_days': '0,5'}) == {6, 4}, 'الأحد والجمعة — مش الأحد والاثنين'
    assert weekend_days_py({'weekly_leave_selected_days': '', 'weekly_leave_start': 5, 'weekly_leave_days': 2}) == {4, 5}


def test_old_monthly_report_marks_rest_and_holiday_work(client):
    c, con = client
    r = c.get('/api/fingerprint/monthly_employees_report?year=2026&month=9').get_json()['rows'][0]
    assert r['daily_hours'][3] == {'code': 'W', 'ot_hours': 4.0, 'tooltip': 'عمل في يوم راحة — عمل إضافي'}
    assert r['daily_hours'][6]['code'] == 'H' and r['daily_hours'][6]['ot_hours'] == 8.0
    assert r['deduction_details']['late'] == 0 and r['deduction_details']['early'] == 0


def test_presence_report_rest_day_is_w_not_leave(client):
    c, con = client
    r = c.get('/api/fingerprint/monthly_presence_report?year=2026&month=9').get_json()['rows'][0]
    assert r['daily_hours'][4]['code'] == 'W'


def test_old_duplicate_pages_redirect(client):
    c, _ = client
    r = c.get('/fingerprint/attendance_new?start_date=2026-09-01')
    assert r.status_code == 302 and '/fingerprint/custom_attendance_summary' in r.location and 'start_date=2026-09-01' in r.location
    r = c.get('/fingerprint/monthly_employees_report_new')
    assert r.status_code == 302 and '/fingerprint/custom_employees_report' in r.location
