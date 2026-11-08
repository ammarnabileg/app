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
    assert 'محتاج مراجعة' in html
    c.post(f'/payroll/overtime-approvals?month={MONTH}&year={YEAR}', data={f'ot_1_{day}': str(10 / 60)})
    assert any(a['code'] == 'overtime' for a in _row(pe, conn)['allowances'])
