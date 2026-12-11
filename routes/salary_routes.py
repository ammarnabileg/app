from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from flask_babel import gettext, _
from datetime import datetime
from utils.db import get_db_connection
from utils.db import get_db_connection
from utils.auth import login_required, get_allowed_department_name
from utils.rbac import require_permission
from utils.settings_utils import get_salary_settings_v2
from utils.salary_utils import calculate_salary_for_employee, calculate_leave_deductions_v2, calculate_attendance_allowance_v2
from utils.leave_policy_utils import process_holiday_work
from datetime import date
import calendar

salary_bp = Blueprint('salary', __name__)

@salary_bp.route('/salaries')
@login_required
def salaries():
    # تحويلة بس: صفحة المسير نفسها بتتحقّق من صلاحيتها.
    """Retired. This screen wrote hand-entered salaries into the legacy
    `salaries` table, which the payroll engine and the ledger never read —
    so anything recorded here was invisible to actual disbursement while
    still looking authoritative on screen. Kept as a redirect so old links
    and bookmarks land on the real monthly payroll instead of a dead page."""
    flash(gettext('x.sal_legacy_moved'), 'info')
    return redirect(url_for('payroll.monthly_sheet'))


@salary_bp.route('/salaries/add', methods=['POST'])
@login_required
@require_permission('salary.calculate')
def add_salary():
    # Retired: manual salary entry bypassed the attestation and
    # ledger chain entirely. Use the monthly payroll screen.
    flash(gettext('x.sal_legacy_moved'), 'warning')
    return redirect(url_for('payroll.monthly_sheet'))


@salary_bp.route('/salaries/add_from_report', methods=['POST'])
@login_required
@require_permission('salary.calculate')
def add_salary_from_report():
    # Retired: manual salary entry bypassed the attestation and
    # ledger chain entirely. Use the monthly payroll screen.
    flash(gettext('x.sal_legacy_moved'), 'warning')
    return redirect(url_for('payroll.monthly_sheet'))


@salary_bp.route('/shift_types')
@login_required
def shift_types():
    # شاشة واحدة للورديات: «الورديات» (/shifts). كانت دي نسخة تانية بتعدّل نفس
    # الورديات من غير بصمة التواجد ولا نمط المرونة؛ الرابط القديم بيحوّل لها.
    return redirect(url_for('shift.index'))

@salary_bp.route('/salary_settings_v2', methods=['GET', 'POST'])
@login_required
def salary_settings_v2_route():
    """تم توحيد الإعدادات: تحويل للصفحة الموحدة"""
    return redirect(url_for('main.settings'))

