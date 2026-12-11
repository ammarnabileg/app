
from functools import wraps
from flask import session, flash, redirect, url_for, request, abort
from utils.db import get_db_connection
from flask_babel import gettext

class RBACService:
    @staticmethod
    def get_user_permissions(user_id):
        """
        Fetch all permission codes for a given user based on their assigned roles.
        """
        conn = get_db_connection()
        try:
            query = '''
                SELECT DISTINCT p.code 
                FROM permissions p
                JOIN role_permissions rp ON p.id = rp.permission_id
                JOIN user_roles ur ON rp.role_id = ur.role_id
                WHERE ur.user_id = ?
            '''
            rows = conn.execute(query, (user_id,)).fetchall()
            return {row['code'] for row in rows}
        finally:
            pass # conn.close() removed to prevent leak in Flask g

    @staticmethod
    def has_permission(user_id, permission_code):
        """هل للمستخدم هذه الصلاحية؟

        تُقرأ صلاحياته مرّة واحدة في الطلب (g)، لا من القاعدة في كل فحص:
        الصفحة الواحدة تفحص عشرات الأزرار، وتغيير الأدوار يظهر من الطلب التالي.
        """
        return permission_code in RBACService.user_permissions_cached(user_id)

    @staticmethod
    def user_permissions_cached(user_id):
        try:
            from flask import g, has_request_context
            if has_request_context():
                cache = g.setdefault('_rbac_perms', {})
                if user_id not in cache:
                    cache[user_id] = RBACService.get_user_permissions(user_id)
                return cache[user_id]
        except Exception:
            pass
        return RBACService.get_user_permissions(user_id)

def _refuse():
    """ردّ الرفض نفسه في require_permission وrequire_any_permission."""
    if request.is_json or request.path.startswith('/api/') or '/api/' in request.path \
            or (request.headers.get('X-Requested-With') == 'XMLHttpRequest'):
        return {"success": False, "message": "Unauthorized access"}, 403
    flash(gettext('x.f_no_permission'), 'error')
    if session.get('role') in ('employee', 'user') or (session.get('role') != 'admin' and session.get('employee_id') and session.get('role') != 'department_manager'):
        return redirect(url_for('portal.dashboard'))
    return redirect(request.referrer or url_for('main.index'))


def require_any_permission(*permission_codes):
    """تكفي واحدة من الصلاحيات.

    لبيانات الصفحة: من يفتح الصفحة (صلاحية «عرض» الصفحة) يرى بياناتها، ومن
    كانت عنده الصلاحية الوظيفية القديمة يبقى يراها كما كان.
    """
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if 'user_id' not in session:
                flash(gettext('x.f_login_first'), 'error')
                return redirect(url_for('auth.login'))
            perms = RBACService.user_permissions_cached(session['user_id'])
            if not any(c in perms for c in permission_codes):
                return _refuse()
            return f(*args, **kwargs)
        return decorated_function
    return decorator


def require_permission(permission_code):
    """
    Decorator to check for a specific permission.
    """
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if 'user_id' not in session:
                flash(gettext('x.f_login_first'), 'error')
                return redirect(url_for('auth.login'))
            
            user_id = session['user_id']
            
            # Validates permission
            if not RBACService.has_permission(user_id, permission_code):
                # If it's an API request, return 403 JSON without flashing
                if request.is_json or request.path.startswith('/api/') or (request.headers.get('X-Requested-With') == 'XMLHttpRequest'):
                    return {"success": False, "message": "Unauthorized access"}, 403
                
                flash(gettext('x.f_no_permission'), 'error')
                if session.get('role') in ('employee', 'user') or (session.get('role') != 'admin' and session.get('employee_id') and session.get('role') != 'department_manager'):
                    return redirect(url_for('portal.dashboard'))
                return redirect(request.referrer or url_for('main.index'))
            
            return f(*args, **kwargs)
        return decorated_function
    return decorator
