# -*- coding: utf-8 -*-
"""المنطق المحاسبي لكشف الرواتب الشهري: الأساسي المستحق، وتكلفة الشركة، والمرحّل، والقيد المتوازن،
وموظف مداومش ولا يوم."""
from datetime import timedelta

import pytest

from tests.test_hours_export import MONTH, YEAR, _punch, web  # noqa: F401
from tests.test_policies_wage import _pol, _sun  # noqa: F401


def _tx(conn, eid, code, amt):
    it = conn.execute('SELECT id FROM payroll_item_types WHERE code = ?', (code,)).fetchone()[0]
    conn.execute('INSERT INTO payroll_transactions (employee_id, item_type_id, month, year, amount) VALUES (?, ?, ?, ?, ?)',
                 (eid, it, MONTH, YEAR, amt))


def _fixed(conn, eid, code, amt):
    it = conn.execute('SELECT id FROM payroll_item_types WHERE code = ?', (code,)).fetchone()[0]
    conn.execute("INSERT INTO employee_salary_items (employee_id, item_type_id, calc_method, amount, start_date) "
                 "VALUES (?, ?, 'fixed', ?, '2000-01-01')", (eid, it, amt))


def _setup(conn, pe):
    _fixed(conn, 1, 'housing', 100)
    conn.execute("UPDATE employees SET nationality = 'كويتي' WHERE id = 1")
    conn.execute("INSERT INTO employee_loans (employee_id, principal, monthly_installment, start_month, start_year, status) "
                 "VALUES (1, 300, 25, ?, ?, 'active')", (MONTH, YEAR))
    _tx(conn, 1, 'commission', 15)
    _tx(conn, 1, 'admin_penalty', 5)
    _tx(conn, 1, 'court_garnishment', 12)
    conn.commit()
    _pol(conn, 'pifss_enabled', '1')
    s = _sun(conn, pe)
    for i in range(20):
        _punch(conn, 1, (s + timedelta(days=i)).isoformat(), '08:10', '17:00')
    return pe.compute_monthly_payroll(conn, MONTH, YEAR)


def test_company_cost_and_balanced_journal(web):
    c, conn, A, pe = web
    data = _setup(conn, pe)
    r = next(x for x in data['rows'] if x['employee_id'] == 1)
    assert r['employer_pifss'] > 0
    assert r['company_cost'] == pytest.approx(r['basic_earned'] + r['total_allowances'] + r['employer_pifss'], abs=0.002)
    assert r['net'] == pytest.approx(r['basic_earned'] + r['total_allowances'] - r['deductions_ex_proration'], abs=0.002)
    from utils.payroll_journal import build
    j = build(conn, data['rows'])
    assert j['balanced'] and j['debit'] == pytest.approx(j['credit'], abs=0.002)
    acc = {l['account']: l for l in j['lines']}
    assert acc['رواتب مستحقة الدفع']['credit'] == pytest.approx(data['totals']['net'], abs=0.002)
    assert acc['سلف الموظفين']['credit'] == pytest.approx(25)
    assert acc['إيرادات جزاءات الموظفين']['credit'] >= 5
    assert acc['خصومات موظفين أخرى']['credit'] == pytest.approx(12)
    resp = c.get(f'/api/payroll/monthly?month={MONTH}&year={YEAR}').get_json()
    assert resp['data']['journal']['balanced'] and resp['data']['totals']['company_cost'] > 0
    page = c.get('/payroll/monthly').get_data(as_text=True)
    assert 'تكلفة الشركة' in page and 'القيد المحاسبي' in page and 'الأساسي المستحق' in page


def test_earned_basic_for_mid_month_hire(web):
    c, conn, A, pe = web
    ps, _ = pe.resolve_period(conn, MONTH, YEAR)
    conn.execute('UPDATE employees SET hire_date = ? WHERE id = 2', ((ps + timedelta(days=10)).isoformat(),))
    conn.commit()
    r = next(x for x in pe.compute_monthly_payroll(conn, MONTH, YEAR)['rows'] if x['employee_id'] == 2)
    assert r['proration'] > 0 and r['basic_earned'] == pytest.approx(r['basic'] - r['proration'])
    assert r['net'] == pytest.approx(r['basic_earned'] + r['total_allowances'] - r['deductions_ex_proration'], abs=0.002)


def test_employee_with_zero_attendance(web):
    """مداومش ولا يوم ومالوش إجازة: الأساسي والبدلات الثابتة صفر، والعمولة (بند متسجل) بتتصرف، والسلفة
    والتأمينات بتتأجل/تتخصم في حدود اللي ليه، والصافي عمره ما بيبقى سالب."""
    c, conn, A, pe = web
    _fixed(conn, 2, 'housing', 100)
    conn.execute("UPDATE employees SET nationality = 'كويتي' WHERE id = 2")
    conn.execute("INSERT INTO employee_loans (employee_id, principal, monthly_installment, start_month, start_year, status) "
                 "VALUES (2, 300, 25, ?, ?, 'active')", (MONTH, YEAR))
    conn.commit()
    _pol(conn, 'pifss_enabled', '1')
    r = next(x for x in pe.compute_monthly_payroll(conn, MONTH, YEAR)['rows'] if x['employee_id'] == 2)
    print('\nZERO', r['net'], [(d['code'], d['amount'], d.get('deferred')) for d in r['deductions']],
          [(a['code'], a['amount']) for a in r['allowances']], r['employer_pifss'], r['law_warnings'])
    assert r['net'] == 0
    absence = next(d for d in r['deductions'] if d['code'] == 'absence_deduction')
    assert absence['amount'] == pytest.approx(260 + 100), 'الأساسي والسكن كلهم'
    assert any(w['code'] == 'nothing_earned' for w in r['law_warnings'])
    assert not any(d['code'] == 'loan_installment' and d['amount'] > 0 for d in r['deductions']), 'السلفة اتأجلت'
    assert not absence.get('deferred'), 'الغياب عمره ما يترحّل'
    ins = next((d for d in r['deductions'] if d['code'] == 'social_insurance_emp'), None)
    assert ins is None or ins['amount'] == 0, 'حصة الموظف في التأمينات اترحّلت كلها (رصيد عليه)'
    assert any(u['code'] == 'social_insurance_emp' and u['reason'] == 'net_floor' for u in r['unexecuted'])
    # مع عمولة متسجلة: بتتصرف لوحدها
    _tx(conn, 2, 'commission', 40)
    conn.commit()
    r = next(x for x in pe.compute_monthly_payroll(conn, MONTH, YEAR)['rows'] if x['employee_id'] == 2)
    print('ZERO+COMM', r['net'], [(d['code'], d['amount'], d.get('deferred')) for d in r['deductions']], r['employer_pifss'])
    assert 0 <= r['net'] <= 40


def test_journal_balanced_when_insurance_share_is_not_covered(web):
    c, conn, A, pe = web
    from utils.payroll_journal import build
    _fixed(conn, 2, 'housing', 100)
    conn.execute("UPDATE employees SET nationality = 'كويتي' WHERE id = 2")
    conn.commit()
    _pol(conn, 'pifss_enabled', '1')
    data = pe.compute_monthly_payroll(conn, MONTH, YEAR)
    j = build(conn, data['rows'])
    acc = {l['account']: l for l in j['lines']}
    assert j['balanced'] and acc['ذمم موظفين']['debit'] == pytest.approx(37.8, abs=0.01)


def test_pifss_zero_month_policy_and_gcc(web):
    c, conn, A, pe = web
    conn.execute("UPDATE employees SET nationality = 'كويتي' WHERE id = 2")
    conn.execute("UPDATE employees SET nationality = 'سعودي' WHERE id = 1")
    conn.commit()
    _pol(conn, 'pifss_enabled', '1')
    s = _sun(conn, pe)
    for i in range(10):
        _punch(conn, 1, (s + timedelta(days=i)).isoformat(), '08:00', '16:00')
    rows = {r['employee_id']: r for r in pe.compute_monthly_payroll(conn, MONTH, YEAR)['rows']}
    assert rows[2]['employer_pifss'] > 0, 'الافتراضي: بتتحسب حتى في شهر من غير أجر'
    assert rows[1]['employer_pifss'] == 0, 'السعودي مش خاضع للنسب الكويتية افتراضيًا'
    _pol(conn, 'pifss_zero_earned', 'skip')
    _pol(conn, 'pifss_subject', 'kuwaiti_gcc')
    rows = {r['employee_id']: r for r in pe.compute_monthly_payroll(conn, MONTH, YEAR)['rows']}
    assert rows[2]['employer_pifss'] == 0 and any(w['code'] == 'pifss_skipped_zero' for w in rows[2]['law_warnings'])
    assert not any(u['code'] == 'social_insurance_emp' for u in rows[2]['unexecuted']), 'مفيش رصيد على الموظف'
    assert rows[1]['employer_pifss'] == 0 and any(w['code'] == 'pifss_no_rates' for w in rows[1]['law_warnings']), \
        'خليجي من غير نسب لدولته: مابيتحسبش بالنسب الكويتية'
    from utils import policies as PO
    PO.add_pifss_fund(conn, 'المؤسسة العامة السعودية', 9, 11, None, '2000-01-01', 1, country='SA')
    PO.add_pifss_fund(conn, 'التأمينات الكويتية', 10.5, 11.5, 2750, '2000-01-01', 1, country='KW')
    conn.commit()
    rows = {r['employee_id']: r for r in pe.compute_monthly_payroll(conn, MONTH, YEAR)['rows']}
    sa = [d for d in rows[1]['deductions'] if d['code'] == 'social_insurance_emp']
    assert len(sa) == 1 and 'السعودية' in sa[0]['name_ar'] and rows[1]['employer_pifss'] > 0, 'بنسب دولته'
    page = c.get('/payroll/policies').get_data(as_text=True)
    assert 'مد الحماية' in page and 'السعودية' in page


def test_split_shift_late_and_missing_period(web):
    """شفت مقسوم 8-12 و 4-8: التأخير في الفترة التانية بيتحسب، والفترة اللي مالهاش بصمات = بصمة ناقصة مش انصراف."""
    c, conn, A, pe = web
    sid = conn.execute("INSERT INTO shift_types (name, start_time, end_time, hours_per_day, flex_mode, is_active, is_split) "
                       "VALUES ('SPL', '08:00', '20:00', 8, 'none', 1, 1)").lastrowid
    conn.execute("INSERT INTO shift_periods (shift_type_id, seq, start_time, end_time) VALUES (?, 1, '08:00', '12:00')", (sid,))
    conn.execute("INSERT INTO shift_periods (shift_type_id, seq, start_time, end_time) VALUES (?, 2, '16:00', '20:00')", (sid,))
    conn.execute("UPDATE employees SET shift_type = 'SPL' WHERE id = 1")
    conn.commit()
    s = _sun(conn, pe)
    _punch(conn, 1, s.isoformat(), '08:00', '12:00', '16:30', '20:00')     # 30 دقيقة تأخير في التانية
    _punch(conn, 1, (s + timedelta(days=1)).isoformat(), '08:00', '12:00')  # ماجاش الفترة التانية
    m = pe.compute_month_metrics(conn, MONTH, YEAR)[1]
    assert m['late_mins'] == 30 and m['early_mins'] == 0 and m['partial_days'] == 1
    days = {d['date']: d for d in pe.compute_employee_days(conn, 1, MONTH, YEAR)['days']}
    assert days[s.isoformat()]['late_mins'] == 30
    assert days[(s + timedelta(days=1)).isoformat()]['early_mins'] == 0
