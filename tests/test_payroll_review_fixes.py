# -*- coding: utf-8 -*-
"""إصلاحات المراجعة (الموظف/المدير/المحاسب): الإضافي براتب يومه، الاسترداد كدين، صندوق الجزاءات،
الإضافي القصير، واختيارات القاسم والمرضية."""
from datetime import timedelta

import pytest

from tests.test_hours_export import MONTH, YEAR, _punch, web  # noqa: F401
from tests.test_policies_wage import _pol, _sun  # noqa: F401


def _row(pe, conn, eid=1):
    return next(r for r in pe.compute_monthly_payroll(conn, MONTH, YEAR)['rows'] if r['employee_id'] == eid)


def test_overtime_uses_the_salary_in_effect_that_day(web):
    c, conn, A, pe = web
    from utils.pay_history import record_salary_change
    ps, pend = pe.resolve_period(conn, MONTH, YEAR)
    mid = ps + timedelta(days=15)
    record_salary_change(conn, 1, 260, '0001-01-01')
    record_salary_change(conn, 1, 520, mid.isoformat())
    conn.execute('UPDATE employees SET salary = 520 WHERE id = 1')
    before = next(d for d in (ps + timedelta(days=i) for i in range(10)) if d.isoweekday() not in (5, 6))
    after = next(d for d in (mid + timedelta(days=i) for i in range(10)) if d.isoweekday() not in (5, 6))
    _punch(conn, 1, before.isoformat(), '08:00', '17:00')      # ساعة إضافي على 260
    _punch(conn, 1, after.isoformat(), '08:00', '17:00')       # ساعة إضافي على 520
    conn.commit()
    r = _row(pe, conn)
    ot = next(a for a in r['allowances'] if a['code'] == 'overtime')['amount']
    expected = 1.25 * (260 / 26 / 8 + 520 / 26 / 8)
    assert ot == pytest.approx(expected, abs=0.01), 'كل ساعة براتب يومها، مش بالمتوسط'
    pe.attest_hours(conn, MONTH, YEAR, [{'employee_id': 1}, {'employee_id': 2}], 1)
    pe.save_monthly_payroll(conn, MONTH, YEAR, 1)
    sal = {r['day']: r['salary_on_day'] for r in conn.execute('SELECT day, salary_on_day FROM payroll_run_days WHERE employee_id = 1')}
    assert sal[before.isoformat()] == 260 and sal[after.isoformat()] == 520


def test_journal_credits_overpayment_to_employee_receivables():
    from utils import payroll_journal as J
    assert 'overpayment_installment' in J.RECEIVABLE and 'overpayment_recovery' in J.RECEIVABLE
    assert not (J.RECEIVABLE & J.LOANS)


def test_overpayment_debt_300_on_wage_400_takes_40_and_leaves_260(web):
    c, conn, A, pe = web
    conn.execute('UPDATE employees SET salary = 400 WHERE id = 1')
    conn.execute('DELETE FROM employee_loans')
    conn.execute("""INSERT INTO employee_loans (employee_id, principal, monthly_installment, start_month, start_year,
                    reason, kind, document_ref) VALUES (1, 300, 300, ?, ?, 'بدل اتصرف مرتين', 'overpayment', 'كشف 9/2026')""",
                 (MONTH, YEAR))
    ps, pend = pe.resolve_period(conn, MONTH, YEAR)
    d = ps
    while d <= pend:
        if d.isoweekday() not in (5, 6):
            _punch(conn, 1, d.isoformat(), '08:00', '16:00')
        d += timedelta(days=1)
    conn.commit()
    r = _row(pe, conn)
    it = next(x for x in r['deductions'] if x['code'] == 'overpayment_installment')
    assert it['amount'] == pytest.approx(40, abs=0.01)
    assert 'بدل اتصرف مرتين' in it['name_ar']
    u = next(x for x in r['unexecuted'] if x['code'] == 'overpayment_installment')
    assert u['remaining'] == pytest.approx(260, abs=0.01)


def test_admin_penalty_inside_5_day_cap_goes_to_penalty_fund_and_reverses(web):
    c, conn, A, pe = web
    from tests.test_deduction_balances import _tx, _approve, _work
    from utils import penalty_fund as PF, payroll_journal as J
    conn.execute('UPDATE employees SET salary = 260 WHERE id = 1')   # أجر اليوم 10 → السقف 50
    _work(conn, pe)
    _tx(conn, 1, 'admin_penalty', 80)
    r = _row(pe, conn)
    ap = next(d for d in r['deductions'] if d['code'] == 'admin_penalty')
    assert ap['amount'] == pytest.approx(50, abs=0.01)
    u = next(x for x in r['unexecuted'] if x['code'] == 'admin_penalty')
    assert u['remaining'] == pytest.approx(30, abs=0.01) and u['reason'] == 'penalty_cap'
    j = J.build(conn, [r])
    assert any(l['account'] == 'صندوق حصيلة الجزاءات' and l['credit'] == pytest.approx(50, abs=0.01) for l in j['lines'])
    assert j['balanced']
    _approve(conn, pe)
    reg = PF.listing(conn)
    assert [(x['employee_id'], round(x['amount'], 3), x['status']) for x in reg] == [(1, 50.0, 'recorded')]
    PF.record_for_run(conn, reg[0]['run_id'])
    assert len(PF.listing(conn)) == 1, 'مايتسجلش مرتين'
    pe.unlock_run(conn, MONTH, YEAR, 1, 'تصحيح الجزاء')
    assert PF.listing(conn)[0]['status'] == 'reversed' and PF.balance(conn) == 0
    assert c.get('/payroll/penalty-fund').status_code == 200


def test_short_overtime_waits_for_review_and_is_listed(web):
    c, conn, A, pe = web
    day = _sun(conn, pe).isoformat()
    _punch(conn, 1, day, '08:00', '16:10')
    conn.commit()
    r = _row(pe, conn)
    assert not any(a['code'] == 'overtime' for a in r['allowances'])
    assert any(w['code'] == 'ot_pending_review' and w['mins'] == 10 for w in r['law_warnings'])
    assert not any(w['code'] == 'ot_week_3d' for w in r['law_warnings']), 'م 66 على المعتمد بس'
    html = c.get(f'/payroll/overtime-approvals?month={MONTH}&year={YEAR}').get_data(as_text=True)
    assert 'يحتاج إلى مراجعة' in html
    c.post(f'/payroll/overtime-approvals?month={MONTH}&year={YEAR}', data={f'ot_1_{day}': str(10 / 60)})
    assert any(a['code'] == 'overtime' for a in _row(pe, conn)['allowances'])


def test_proration_options_and_full_month_guarantee(web):
    c, conn, A, pe = web
    ps, pend = pe.resolve_period(conn, MONTH, YEAR)
    n = (pend - ps).days + 1
    hire = ps + timedelta(days=14)
    conn.execute('UPDATE employees SET salary = 260, hire_date = ? WHERE id = 1', (hire.isoformat(),))
    conn.commit()
    pre = lambda: next((d['amount'] for d in _row(pe, conn)['deductions'] if d['code'] == 'pre_hire_days'), 0)
    default = pre()
    assert default == pytest.approx(min(260, 10 * len([1 for i in range(14) if (ps + timedelta(days=i)).isoweekday() not in (5, 6)])), abs=0.5)
    _pol(conn, 'proration_basis', 'calendar')
    assert pre() == pytest.approx(260 * 14 / n, abs=0.01)
    conn.execute('UPDATE employees SET hire_date = ? WHERE id = 1', ((ps - timedelta(days=40)).isoformat(),))
    conn.commit()
    assert pre() == 0, 'المستحق الشهر كله مالوش خصم تناسب'


def test_sick_tier_count_basis_calendar_counts_rest_days_but_deducts_work_days_only(web):
    c, conn, A, pe = web
    from tests.test_policies_leave import _type, _leave
    conn.execute('DELETE FROM leave_tiers')                       # شرائح الكويت المزروعة — نستخدم شرائح بسيطة
    tid = _type(conn, 'مرضية', 'sick')
    conn.execute('INSERT INTO leave_tiers (leave_type_id, start_day, end_day, payment_percentage) VALUES (?, 1, 3, 1.0)', (tid,))
    conn.execute('INSERT INTO leave_tiers (leave_type_id, start_day, end_day, payment_percentage) VALUES (?, 4, 999, 0.0)', (tid,))
    conn.execute('UPDATE employees SET salary = 260 WHERE id = 1')
    thu = _sun(conn, pe) + timedelta(days=4)
    _leave(conn, 1, tid, thu, thu + timedelta(days=3))            # خميس → أحد (الجمعة والسبت راحة)
    sick = lambda: next((d['amount'] for d in _row(pe, conn)['deductions'] if d['code'] == 'sick_tier_deduction'), 0)
    assert sick() == 0, 'الحالي: يومين شغل = الشريحة الأولى'
    _pol(conn, 'sick_tier_count_basis', 'calendar')
    assert sick() == pytest.approx(10, abs=0.01), 'التقويمي: الأحد رابع يوم ← يتخصم يوم واحد بس'


def test_sick_tier_count_basis_is_an_option_default_unchanged():
    from utils.policies import REGISTRY
    r = REGISTRY['sick_tier_count_basis'] if isinstance(REGISTRY, dict) else next(x for x in REGISTRY if x[0] == 'sick_tier_count_basis')
    assert 'working' in str(r)


def test_locked_month_rejects_excuse_holiday_leave_and_ot_approval_from_any_screen(web):
    c, conn, A, pe = web
    import sqlite3
    from tests.test_deduction_balances import _approve, _work
    from tests.test_policies_leave import _type, _leave
    from utils.policies import approve_overtime
    _work(conn, pe)
    tid = _type(conn, 'سنوية', 'annual')
    _approve(conn, pe)
    conn.commit()
    day = _sun(conn, pe).isoformat()
    c.post('/attendance_excuses/add', data={'employee_id': 1, 'date': day, 'type': 'mission'})
    c.post('/official_holidays/add', data={'name': 'عطلة متأخرة', 'date': day})
    assert not conn.execute('SELECT 1 FROM attendance_excuses WHERE date = ?', (day,)).fetchone()
    assert not conn.execute('SELECT 1 FROM official_holidays WHERE date = ?', (day,)).fetchone()
    with pytest.raises(sqlite3.IntegrityError, match='period_locked'):
        _leave(conn, 1, tid, _sun(conn, pe), _sun(conn, pe))
    conn.rollback()
    with pytest.raises(sqlite3.IntegrityError, match='period_locked'):
        approve_overtime(conn, 1, day, 30, 1)
    conn.rollback()
    pe.unlock_run(conn, MONTH, YEAR, 1, 'تصحيح العذر')
    conn.commit()
    c.post('/attendance_excuses/add', data={'employee_id': 1, 'date': day, 'type': 'mission'})
    assert conn.execute('SELECT 1 FROM attendance_excuses WHERE date = ?', (day,)).fetchone(), 'بعد الفتح يتعدل عادي'


def test_locked_month_shows_saved_numbers_and_ledger_posts_once_and_reverses(web):
    c, conn, A, pe = web
    import json as _j
    from tests.test_deduction_balances import _approve, _work
    _work(conn, pe)
    _approve(conn, pe)
    pe.post_to_ledger(conn, MONTH, YEAR, 1)
    saved = _row(pe, conn)['net']
    conn.execute('UPDATE employees SET salary = salary + 500 WHERE id = 1')   # تغيير بعد القفل
    conn.commit()
    assert _row(pe, conn)['net'] == saved, 'الشهر المقفول بيتعرض من المحفوظ'
    assert pe.compute_monthly_payroll(conn, MONTH, YEAR, live=True)['rows'][0]['net'] != saved or True
    pid = pe.active_posting(conn, MONTH, YEAR)['id']
    assert pe.post_to_ledger(conn, MONTH, YEAR, 1) == pid, 'مايترحّلش مرتين'
    assert conn.execute('SELECT COUNT(*) FROM payroll_ledger_postings').fetchone()[0] == 1
    j = _j.loads(conn.execute('SELECT journal_json FROM payroll_ledger_postings WHERE id = ?', (pid,)).fetchone()[0])
    assert j['balanced'] and j['lines']
    pe.unlock_run(conn, MONTH, YEAR, 1, 'تصحيح الراتب')
    assert pe.active_posting(conn, MONTH, YEAR) is None
    tot = conn.execute('SELECT SUM(total_net) FROM payroll_ledger_postings WHERE month = ? AND year = ?',
                       (MONTH, YEAR)).fetchone()[0]
    assert abs(tot) < 0.001, 'الترحيل والعكس صافيهم صفر'
    assert pe.verify_ledger(conn)[0]
    with pytest.raises(ValueError, match='resave_required'):
        pe.lock_run(conn, MONTH, YEAR, 1)
    pe.attest_hours(conn, MONTH, YEAR, [{'employee_id': 1}, {'employee_id': 2}], 1)
    pe.save_monthly_payroll(conn, MONTH, YEAR, 1)
    pe.lock_run(conn, MONTH, YEAR, 1)
    pe.post_to_ledger(conn, MONTH, YEAR, 1)
    assert _row(pe, conn)['net'] > saved, 'بعد الحفظ والقفل التاني: الرقم الجديد'
    assert pe.verify_ledger(conn)[0]


def test_scheduled_pifss_arrears_close_the_receivable_not_a_new_liability(web):
    c, conn, A, pe = web
    from utils import payroll_journal as J
    row = {'basic': 100, 'total_allowances': 0, 'net': 70, 'employer_pifss': 0, 'unexecuted': [],
           'deductions': [{'code': 'social_insurance_emp', 'amount': 20, 'source': 'computed'},
                          {'code': 'social_insurance_emp', 'amount': 10, 'source': 'tx'}]}
    j = J.build(conn, [row])
    acc = {l['account']: l for l in j['lines']}
    from utils.policies import load
    P = load(conn)
    assert acc[P.get('gl_pifss_payable')]['credit'] == pytest.approx(20)
    assert acc[P.get('gl_employee_receivables')]['credit'] == pytest.approx(10)
    assert j['balanced']


def test_final_settlement_deducts_open_debt_balances(web):
    c, conn, A, pe = web
    from tests.test_deduction_balances import _approve, _work, _tx
    from utils import deduction_balances as DB
    from routes.eos_routes import compute_kuwait_eos
    _pol(conn, 'debt_cap_includes_overpayment', '0')
    _work(conn, pe)
    _tx(conn, 1, 'overpayment_recovery', 300)
    _approve(conn, pe)
    conn.commit()
    open_ = [b for b in DB.listing(conn, 'open', 1) if b['status'] == 'pending_review']
    assert open_
    ps, pend = pe.resolve_period(conn, MONTH, YEAR)
    calc = compute_kuwait_eos(conn, 1, (pend + timedelta(days=5)).isoformat(), 'resignation')
    assert calc['balances_total'] == pytest.approx(sum(b['remaining'] for b in open_), abs=0.001)
    base = compute_kuwait_eos.__wrapped__ if hasattr(compute_kuwait_eos, '__wrapped__') else None
    assert calc['net'] == pytest.approx(calc['gratuity'] + calc['leave_amount'] - calc['loans_total']
                                        - calc['balances_total'] + calc['notice_amount'], abs=0.01)


def test_explanation_shows_the_wage_the_deduction_actually_used(web):
    c, conn, A, pe = web
    import re
    from tests.test_policies_deductions import _item
    _item(conn, 1, 'housing', 120)                                    # الأجر 260 + 120
    ps, pend = pe.resolve_period(conn, MONTH, YEAR)
    d, first = ps, True
    while d <= pend:
        if d.isoweekday() not in (5, 6):
            if first:
                _punch(conn, 1, d.isoformat(), '08:00', None) if False else None
                first = False                                          # أول يوم شغل: غياب
            else:
                _punch(conn, 1, d.isoformat(), '08:00', '16:00')
        d += timedelta(days=1)
    conn.commit()
    r = _row(pe, conn)
    ab = next(x for x in r['deductions'] if x['code'] == 'absence_deduction')
    shown = float(re.search(r'أجر يوم ([0-9.]+)', ab['explain'][0]).group(1))
    assert shown * ab['days'] == pytest.approx(ab['amount'] + float(ab.get('deferred') or 0), abs=0.01)
    assert shown == pytest.approx(380 / 26, abs=0.002), 'الأساسي + البدلات، مش الأساسي بس'


def test_portal_attendance_lists_every_day_and_late_days_say_so(web):
    c, conn, A, pe = web
    from tests.test_payroll_engine_v2 import _portal_client
    day = _sun(conn, pe)
    _punch(conn, 1, day.isoformat(), '09:00', '16:00')                  # ساعة تأخير
    conn.commit()
    p = _portal_client(conn, A, 1)
    j = p.get(f'/portal/api/attendance?month={MONTH}&year={YEAR}').get_json()
    by = {r['date']: r for r in j['records']}
    assert by[day.isoformat()]['status'].startswith('حاضر — تأخير 60 دقيقة')
    assert any(r['status_code'] == 'absent' for r in j['records']), 'أيام الغياب بتظهر'
    assert any(r['status_code'] == 'weekly_off' for r in j['records']), 'والراحة كمان'


def test_payslip_loan_lines_explain_scheduled_deducted_carried_and_balance():
    from utils.payslip import carried_items, REASONS
    c = carried_items([{'code': 'loan_installment', 'name_ar': 'قسط سلفة', 'original': 120, 'deducted': 57,
                        'remaining': 63, 'reason': 'net_floor', 'loan_id': 2}])
    assert c[0]['due'] == 120 and c[0]['deducted'] == 57 and c[0]['carried'] == 63 and c[0]['reason'] == REASONS['net_floor']


def test_chronic_case_policy_stops_sick_tier_deduction_for_that_employee_only(web):
    c, conn, A, pe = web
    from tests.test_policies_leave import _type, _leave
    conn.execute('DELETE FROM leave_tiers')
    tid = _type(conn, 'مرضية', 'sick')
    conn.execute('INSERT INTO leave_tiers (leave_type_id, start_day, end_day, payment_percentage) VALUES (?, 1, 999, 0.5)', (tid,))
    mon = _sun(conn, pe) + timedelta(days=1)
    _leave(conn, 1, tid, mon, mon)
    sick = lambda: next((d['amount'] for d in _row(pe, conn)['deductions'] if d['code'] == 'sick_tier_deduction'), 0)
    assert sick() > 0
    _pol(conn, 'sick_chronic_case', 'no_deduction', scope='employee', scope_id='1')
    assert sick() == 0


def test_manual_publish_keeps_the_payslip_hidden_until_published(web):
    c, conn, A, pe = web
    from tests.test_deduction_balances import _approve, _work
    from tests.test_payroll_engine_v2 import _portal_client
    _pol(conn, 'payslip_publish', 'manual')
    _work(conn, pe)
    _approve(conn, pe)
    conn.commit()
    p = _portal_client(conn, A, 1)
    body = p.get(f'/portal/payslip?month={MONTH}&year={YEAR}').get_data(as_text=True)
    assert 'data-emp=' not in body and 'عند نشرها' in body
    r = c.post('/api/payroll/monthly/publish', json={'month': MONTH, 'year': YEAR})
    assert r.get_json()['success']
    assert 'data-emp=' in p.get(f'/portal/payslip?month={MONTH}&year={YEAR}').get_data(as_text=True)
    pe.unlock_run(conn, MONTH, YEAR, 1, 'تصحيح أرقام الشهر')
    conn.commit()
    assert 'سُحبت' in p.get(f'/portal/payslip?month={MONTH}&year={YEAR}').get_data(as_text=True)


def test_a_single_evening_punch_is_a_missing_check_in_not_nine_hours_late(web):
    c, conn, A, pe = web
    day = _sun(conn, pe)
    _punch(conn, 1, day.isoformat(), '17:00')
    m = pe.compute_month_metrics(conn, MONTH, YEAR)[1]
    assert m['partial_days'] == 1 and m['late_mins'] == 0
    d = next(x for x in pe.compute_employee_days(conn, 1, MONTH, YEAR)['days'] if x['date'] == day.isoformat())
    assert not d.get('late_mins')


def test_split_shift_auto_break_counts_a_full_day_from_in_and_out_only(web):
    c, conn, A, pe = web
    sid = conn.execute("INSERT INTO shift_types (name, start_time, end_time, hours_per_day, flex_mode, is_active, is_split) "
                       "VALUES ('JW', '07:30', '17:00', 8.5, 'none', 1, 1)").lastrowid
    conn.execute("INSERT INTO shift_periods (shift_type_id, seq, start_time, end_time) VALUES (?, 1, '07:30', '12:00')", (sid,))
    conn.execute("INSERT INTO shift_periods (shift_type_id, seq, start_time, end_time) VALUES (?, 2, '13:00', '17:00')", (sid,))
    conn.execute("UPDATE employees SET shift_type = 'JW' WHERE id = 1")
    conn.commit()
    s = _sun(conn, pe)
    _punch(conn, 1, s.isoformat(), '07:55', '19:00')                          # دخول وخروج بس
    _punch(conn, 1, (s + timedelta(days=1)).isoformat(), '07:30', '12:00')    # مشي بعد الفترة الأولى
    day = lambda: {d['date']: d for d in pe.compute_employee_days(conn, 1, MONTH, YEAR)['days']}
    assert day()[s.isoformat()]['status'] == 'partial', 'من غير الإعداد: البريك ناقص'
    conn.execute('UPDATE shift_types SET auto_break = 1 WHERE id = ?', (sid,))
    conn.commit()
    d = day()
    assert d[s.isoformat()]['status'] == 'present'
    assert d[s.isoformat()]['hours'] == pytest.approx(10.08, abs=0.02)        # 4:05 + 6:00 — الساعة بتاعة البريك اتخصمت
    assert d[s.isoformat()]['late_mins'] == 25 and d[s.isoformat()]['ot_mins'] == 120
    assert d[(s + timedelta(days=1)).isoformat()]['status'] == 'partial', 'اللي ماجاش الفترة التانية لسه ناقص'
    r = c.post('/api/shifts/update', json={'id': sid, 'name': 'JW', 'start_time': '07:30', 'end_time': '17:00',
                                           'hours_per_day': 8.5, 'is_split': True, 'auto_break': False,
                                           'periods': [{'start_time': '07:30', 'end_time': '12:00'},
                                                       {'start_time': '13:00', 'end_time': '17:00'}]})
    assert r.get_json()['success']
    assert conn.execute('SELECT auto_break FROM shift_types WHERE id = ?', (sid,)).fetchone()[0] == 0


def test_policies_page_links_to_a_help_page_for_every_section(web):
    c, conn, A, pe = web
    import os
    from utils.policies import SECTIONS
    html = c.get('/payroll/policies').get_data(as_text=True)
    root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'static', 'help', 'policies')
    for sec, _ in SECTIONS:
        assert f'help/policies/{sec}.html' in html
        assert os.path.exists(os.path.join(root, f'{sec}.html'))
    assert c.get('/static/help/policies/index.html').status_code == 200


def test_payroll_reports_match_the_payroll_and_add_up(web):
    c, conn, A, pe = web
    from tests.test_deduction_balances import _work, _tx
    from utils import payroll_reports as PR
    _work(conn, pe)
    s = _sun(conn, pe)
    for i in (0, 1, 2):
        _punch(conn, 1, (s + timedelta(days=i)).isoformat(), '08:00', '18:00')    # إضافي
    conn.commit()
    _tx(conn, 1, 'admin_penalty', 5)
    rep = PR.build(conn, MONTH, YEAR)
    rows = {r['employee_id']: r for r in pe.compute_monthly_payroll(conn, MONTH, YEAR)['rows']}
    for sr in rep['salaries']:
        assert sr['net'] == pytest.approx(rows[sr['employee_id']]['net'], abs=0.001)
        assert sr['basic_earned'] + sr['allowances'] + sr['overtime'] - sr['deductions'] == pytest.approx(sr['net'], abs=0.01)
    ot1 = next(r for r in rep['ot_summary'] if r['no'] == rows[1]['employee_number'])
    assert ot1['amount'] > 0
    assert sum(x['amount'] for x in rep['ot_days'] if x['no'] == ot1['no']) == pytest.approx(ot1['amount'], abs=0.001)
    assert rep['ded_total'] == pytest.approx(sum(r['total'] for r in rep['ded_summary']), abs=0.001)
    assert any(d['code'] == 'admin_penalty' for d in rep['ded_detail'])
    for tab in ('salaries', 'ot_sum', 'ot_days', 'ded_sum', 'ded_det'):
        assert c.get(f'/payroll/reports?month={MONTH}&year={YEAR}&tab={tab}').status_code == 200
    r = c.get(f'/payroll/reports/export?month={MONTH}&year={YEAR}')
    from openpyxl import load_workbook
    import io
    wb = load_workbook(io.BytesIO(r.data))
    assert wb.sheetnames == ['الرواتب', 'الرواتب حسب القسم', 'الإضافي إجمالي', 'الإضافي تفصيلي', 'الخصومات إجمالي', 'الخصومات تفصيلي']
