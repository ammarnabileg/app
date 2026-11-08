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
