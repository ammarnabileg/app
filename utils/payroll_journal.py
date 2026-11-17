# -*- coding: utf-8 -*-
"""القيد المحاسبي المجمّع لكشف الرواتب — من بنود الكشف نفسها، متوازن مدين = دائن.

    من حـ/ مصروف الرواتب          = الأساسي + الإضافات − خصومات الوقت (غياب/تأخير/بدون راتب/مرضية/أيام خارج الخدمة)
    من حـ/ مصروف التأمينات        = حصة الشركة
    من حـ/ ذمم الموظفين           = حصة موظف في التأمينات ماتخصمتش (الصافي مايكفيش)
        إلى حـ/ التأمينات المستحقة = حصة الموظف (كاملة) + حصة الشركة
        إلى حـ/ سلف الموظفين       = أقساط السلف والسلف على الراتب
        إلى حـ/ صندوق حصيلة الجزاءات = الجزء التأديبي بس (م 40): الجزاء الإداري، والبصمة الناقصة،
                                     والتواجد، والزيادة فوق وقت التأخير/الانصراف الفعلي
        إلى حـ/ ذمم الموظفين        = استرداد الصرف الزائد (بيقفل الذمة)
        إلى حـ/ خصومات أخرى        = الحجز القضائي، والعهدة، وأي بند تاني
        إلى حـ/ الرواتب المستحقة   = الصافي

خصومات الوقت بتقلّل المصروف (ده أجر وقت مااتشتغلش)، مش إيراد. أسماء الحسابات من صفحة السياسات
(قسم «الربط المحاسبي»).
"""
TIME = {'absence_deduction', 'unpaid_leave_deduction', 'lateness_deduction', 'early_leave_deduction',
        'rest_days_unentitled', 'sick_tier_deduction', 'pre_hire_days', 'post_service_days'}
PENALTY = {'admin_penalty', 'missing_punch_penalty', 'presence_penalty'}
LOANS = {'loan_installment', 'advance_installment', 'salary_advance'}
# دين على الموظف (صرف زائد): بيقفل الذمة اللي اتسجلت وقت الصرف — مش «خصومات أخرى».
RECEIVABLE = {'overpayment_installment', 'overpayment_recovery'}
PIFSS = {'social_insurance_emp'}


def build(conn, rows, day=None):
    from utils.policies import load
    P = load(conn)
    acc = lambda k: P.get(k, day=day)
    s = {'expense': 0.0, 'er': 0.0, 'pifss_emp': 0.0, 'pifss_due': 0.0, 'loans': 0.0, 'recv': 0.0, 'pen': 0.0,
         'other': 0.0, 'net': 0.0}
    for r in rows:
        time_d = 0.0
        for d in r['deductions']:
            c, a = d.get('code'), float(d['amount'] or 0)
            pp = d.get('penalty_part')
            if pp is not None and c not in PENALTY:   # تأخير/انصراف: الوقت يقلل المصروف، والزيادة جزاء
                pp = min(a, float(pp or 0))
                s['pen'] += pp
                a -= pp
            if c in TIME:
                time_d += a
            elif c in PIFSS and d.get('source') == 'tx':
                # متأخرات حصة الموظف (رصيد اتجدول): الالتزام للمؤسسة اتسجل وقت الترحيل، فالتحصيل بيقفل
                # الذمة على الموظف — مش التزام تأمينات جديد.
                s['recv'] += a
            elif c in PIFSS:
                s['pifss_emp'] += a
            elif c in LOANS:
                s['loans'] += a
            elif c in RECEIVABLE:
                s['recv'] += a
            elif c in PENALTY:
                s['pen'] += a
            else:
                s['other'] += a
        s['expense'] += float(r['basic']) + float(r['total_allowances']) - time_d
        s['er'] += float(r.get('employer_pifss') or 0)
        # حصة الموظف في التأمينات اللي ماتخصمتش (الصافي مايكفيش): الشركة لسه مدينة بيها للمؤسسة،
        # فبتتسجل ذمة على الموظف (مدين) والتأمينات المستحقة بالكامل (دائن).
        s['pifss_due'] += sum(float(u.get('remaining') or 0) for u in r.get('unexecuted', [])
                              if u.get('code') == 'social_insurance_emp')
        s['net'] += float(r['net'])
    s = {k: round(v, 3) for k, v in s.items()}
    lines = [(acc('gl_salaries_expense'), s['expense'], 0.0), (acc('gl_pifss_expense'), s['er'], 0.0),
             (acc('gl_employee_receivables'), s['pifss_due'], 0.0),
             (acc('gl_pifss_payable'), 0.0, round(s['pifss_emp'] + s['er'] + s['pifss_due'], 3)),
             (acc('gl_employee_loans'), 0.0, s['loans']), (acc('gl_employee_receivables'), 0.0, s['recv']),
             (acc('gl_penalties_income'), 0.0, s['pen']),
             (acc('gl_other_deductions'), 0.0, s['other']), (acc('gl_salaries_payable'), 0.0, s['net'])]
    lines = [{'account': a, 'debit': dr, 'credit': cr} for a, dr, cr in lines if dr > 0.0005 or cr > 0.0005]
    dr = round(sum(x['debit'] for x in lines), 3)
    cr = round(sum(x['credit'] for x in lines), 3)
    return {'lines': lines, 'debit': dr, 'credit': cr, 'balanced': abs(dr - cr) < 0.0015}
