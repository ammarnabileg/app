from flask import Blueprint, render_template, request, jsonify, session
from flask_babel import _
from werkzeug.security import generate_password_hash
from utils.db import get_db_connection
from utils.auth import login_required
from utils.rbac import require_permission

admin_bp = Blueprint('admin', __name__)

@admin_bp.route('/system/restart', methods=['POST'])
@login_required
@require_permission('admin.settings')
def system_restart():
    """إعادة تشغيل التطبيق: يطلق نسخة جديدة ثم ينهي الحالية"""
    from utils.app_control import restart_application
    restart_application(delay=1.2)
    return jsonify({'success': True})

@admin_bp.route('/admin/cleanup', methods=['GET', 'POST'])
@login_required
@require_permission('admin.danger')
def admin_cleanup():
    # مسحٌ نهائي لبيانات كاملة: للسوبر أدمن بس، وبكلمة سرّ حسابه هو (كانت كلمة
    # سرّ ثابتة في الكود، واحدة عند كل العملاء)، ويتسجّل في سجلّ العمليات الحساسة.
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        password = data.get('password') or ''
        actions = [a for a in (data.get('actions') or []) if a in CLEANUP_ACTIONS]

        conn = get_db_connection()
        from utils.passwords import verify_password
        me = conn.execute('SELECT password FROM users WHERE id = ?', (session.get('user_id'),)).fetchone()
        try:
            ok = bool(me and me['password'] and verify_password(me['password'], password))
        except Exception:
            ok = False
        if not ok:
            return jsonify({'success': False, 'message': _('error.incorrect_password')}), 403
        if not actions:
            return jsonify({'success': False, 'message': 'اختار حاجة تتمسح'}), 400

        try:
            msgs = []
            if 'clear_attendance' in actions:
                conn.execute('DELETE FROM attendance_records')
                # Reset last_sync_time so sync fetches all logs again
                conn.execute('UPDATE fingerprint_devices SET last_sync_time = NULL')
                msgs.append(_('msg.attendance_cleared'))
                
            if 'clear_logs' in actions:
                conn.execute('DELETE FROM sync_logs')
                msgs.append(_('msg.logs_cleared'))

            if 'clear_fingerprint_users' in actions:
                conn.execute('DELETE FROM fingerprint_users')
                msgs.append(_('msg.fingerprint_users_cleared'))

            if 'clear_employees' in actions:
                conn.execute('DELETE FROM employees')
                msgs.append(_('msg.employees_cleared'))
                
            try:
                from utils import sensitive_ops
                sensitive_ops.ensure_schema(conn)
                sensitive_ops.log(conn, 'admin.cleanup', 'cleanup', None, 'تنظيف السجلات',
                                  details=', '.join(actions))
            except Exception:
                pass
            conn.commit()
            return jsonify({'success': True, 'message': ' '.join(msgs)})
            
        except Exception as e:
            return jsonify({'success': False, 'message': str(e)}), 500
        finally:
            pass # conn.close() removed to prevent leak in Flask g
            
    return render_template('admin_cleanup.html')

CLEANUP_ACTIONS = ('clear_attendance', 'clear_logs', 'clear_fingerprint_users', 'clear_employees')

# --- Role Management Routes ---

@admin_bp.route('/admin/roles')
@login_required
@require_permission('page.roles')
def roles_list():
    conn = get_db_connection()
    roles = conn.execute('SELECT * FROM roles ORDER BY id').fetchall()
    
    # Get counts
    roles_data = []
    for role in roles:
        user_count = conn.execute('SELECT COUNT(*) FROM user_roles WHERE role_id = ?', (role['id'],)).fetchone()[0]
        perm_count = conn.execute('SELECT COUNT(*) FROM role_permissions WHERE role_id = ?', (role['id'],)).fetchone()[0]
        roles_data.append({
            'id': role['id'],
            'name': role['name'],
            'description': role['description'],
            'user_count': user_count,
            'perm_count': perm_count
        })
        
    pass # conn.close() removed to prevent leak in Flask g
    return render_template('admin_roles.html', roles=roles_data)

@admin_bp.route('/admin/roles/create', methods=['POST'])
@login_required
@require_permission('admin.roles')
def create_role():
    try:
        name = (request.form.get('name') or '').strip()
        description = (request.form.get('description') or '').strip()
        if not name:
            return jsonify({'success': False, 'message': 'اكتب اسم الدور'}), 400

        conn = get_db_connection()
        if conn.execute('SELECT 1 FROM roles WHERE name = ?', (name,)).fetchone():
            return jsonify({'success': False, 'message': 'فيه دور بنفس الاسم'}), 400
        conn.execute('INSERT INTO roles (name, description) VALUES (?, ?)', (name, description))
        conn.commit()
        pass # conn.close() removed to prevent leak in Flask g
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@admin_bp.route('/admin/roles/delete/<int:role_id>', methods=['POST'])
@login_required
@require_permission('admin.roles')
def delete_role(role_id):
    try:
        conn = get_db_connection()
        role = conn.execute('SELECT name FROM roles WHERE id = ?', (role_id,)).fetchone()
        if role and role['name'] == SUPER_ADMIN:
            return jsonify({'success': False, 'message': 'دور مدير النظام الأساسي ما ينفعش يتمسح'}), 400
        conn.execute('DELETE FROM user_roles WHERE role_id = ?', (role_id,))
        conn.execute('DELETE FROM role_permissions WHERE role_id = ?', (role_id,))
        conn.execute('DELETE FROM roles WHERE id = ?', (role_id,))
        conn.commit()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


SUPER_ADMIN = 'Super Admin'


def _role_codes_after(conn, user_id, role_id, new_ids):
    """صلاحيات المستخدم الحالي لو اتحفظ الدور ده بالصلاحيات الجديدة."""
    codes = {r[0] for r in conn.execute(
        """SELECT DISTINCT p.code FROM permissions p
           JOIN role_permissions rp ON rp.permission_id = p.id
           JOIN user_roles ur ON ur.role_id = rp.role_id
           WHERE ur.user_id = ? AND ur.role_id != ?""", (user_id, role_id))}
    has_role = conn.execute('SELECT 1 FROM user_roles WHERE user_id = ? AND role_id = ?',
                            (user_id, role_id)).fetchone()
    if has_role and new_ids:
        marks = ','.join('?' * len(new_ids))
        codes |= {r[0] for r in conn.execute(
            f'SELECT code FROM permissions WHERE id IN ({marks})', list(new_ids))}
    return codes


@admin_bp.route('/admin/roles/<int:role_id>/permissions', methods=['GET', 'POST'])
@login_required
@require_permission('admin.roles')
def role_permissions(role_id):
    from utils import permissions_catalog
    conn = get_db_connection()
    role = conn.execute('SELECT * FROM roles WHERE id = ?', (role_id,)).fetchone()
    if not role:
        if request.method == 'POST':
            return jsonify({'success': False, 'message': 'الدور مش موجود'}), 404
        from flask import redirect, url_for
        return redirect(url_for('admin.roles_list'))
    locked = role['name'] == SUPER_ADMIN

    if request.method == 'POST':
        if locked:
            return jsonify({'success': False,
                            'message': 'دور مدير النظام الأساسي بياخد كل الصلاحيات دايمًا'}), 400
        try:
            raw = (request.get_json(silent=True) or {}).get('permissions', [])
            wanted = {int(x) for x in raw if str(x).strip().isdigit()}
            valid = {r[0] for r in conn.execute('SELECT id FROM permissions')}
            ids = sorted(wanted & valid)
            # ما يقفلش على نفسه: لو الدور ده بتاعه وهيشيل منه «إدارة الأدوار»
            if 'admin.roles' not in _role_codes_after(conn, session.get('user_id'), role_id, ids):
                return jsonify({'success': False, 'message':
                                'كده هتقفل على نفسك صفحة الأدوار: سيب «إدارة الأدوار» في الدور ده '
                                'أو في دور تاني عندك'}), 400
            conn.execute('DELETE FROM role_permissions WHERE role_id = ?', (role_id,))
            conn.executemany('INSERT INTO role_permissions (role_id, permission_id) VALUES (?, ?)',
                             [(role_id, i) for i in ids])
            conn.commit()
            return jsonify({'success': True, 'count': len(ids)})
        except Exception as e:
            return jsonify({'success': False, 'message': str(e)}), 500

    permissions = conn.execute('SELECT id, code, name, description FROM permissions ORDER BY code').fetchall()
    current_ids = {row[0] for row in conn.execute(
        'SELECT permission_id FROM role_permissions WHERE role_id = ?', (role_id,))}
    sections = permissions_catalog.build(permissions)
    return render_template('admin_role_permissions.html',
                           role=role, sections=sections, columns=permissions_catalog.COLUMNS,
                           current_ids=current_ids, locked=locked,
                           role_label=('مدير النظام' if locked else role['name']))

# --- User Management Routes ---

@admin_bp.route('/admin/users')
@login_required
@require_permission('page.users')
def users_list():
    conn = get_db_connection()
    fetched_users = conn.execute('''
        SELECT u.*, 
               GROUP_CONCAT(r.name, ', ') as roles_list,
               GROUP_CONCAT(r.id, ',') as role_ids,
               d.name as managed_department_name,
               e.name as employee_name
        FROM users u
        LEFT JOIN user_roles ur ON u.id = ur.user_id
        LEFT JOIN roles r ON ur.role_id = r.id
        LEFT JOIN departments_master d ON u.managed_department_id = d.id
        LEFT JOIN employees e ON u.employee_id = e.id
        GROUP BY u.id
        ORDER BY u.id
    ''').fetchall()
    
    # Convert Rows to Dicts for JSON serialization
    users = [dict(row) for row in fetched_users]
    
    # Get available roles for the modal
    roles = conn.execute('SELECT * FROM roles').fetchall()
    
    # Get available departments for the modal
    departments = conn.execute('SELECT * FROM departments_master ORDER BY name').fetchall()
    
    # Get available employees for the modal
    employees = conn.execute('SELECT id, name FROM employees WHERE is_active=1 ORDER BY name').fetchall()
    
    pass # conn.close() removed to prevent leak in Flask g
    
    return render_template('admin_users.html', users=users, roles=roles, departments=departments, employees=employees)

@admin_bp.route('/admin/users/save', methods=['POST'])
@login_required
@require_permission('admin.users')
def save_user():
    try:
        user_id = request.form.get('user_id')
        current_user_id = session.get('user_id')
        
        # IDOR Protection: Prevent changing another user's profile without admin.users
        from utils.rbac import RBACService
        if str(user_id) != str(current_user_id):
            if not RBACService.has_permission(current_user_id, 'admin.users'):
                return jsonify({'success': False, 'message': 'لا تملك صلاحية تعديل حسابات الآخرين (IDOR Protected)'}), 403
                
        username = request.form['username']
        password = request.form.get('password')
        full_name = request.form['full_name']
        role = request.form.get('role', 'admin')
        managed_department_id = request.form.get('managed_department_id') or None
        employee_id = request.form.get('employee_id') or None
        role_ids = request.form.getlist('roles') # List of role IDs
        
        # Validate department manager
        if role == 'department_manager' and not managed_department_id:
            return jsonify({'success': False, 'message': 'يجب اختيار القسم لمدير القسم'}), 400
            
        if role == 'admin':
            managed_department_id = None
        
        conn = get_db_connection()
        
        if user_id: # Update
            if password: # Only update password if provided
                hashed_pw = generate_password_hash(password)
                conn.execute('UPDATE users SET username=?, password=?, full_name=?, role=?, managed_department_id=?, employee_id=? WHERE id=?', 
                           (username, hashed_pw, full_name, role, managed_department_id, employee_id, user_id))
            else:
                conn.execute('UPDATE users SET username=?, full_name=?, role=?, managed_department_id=?, employee_id=? WHERE id=?', 
                           (username, full_name, role, managed_department_id, employee_id, user_id))
        else: # Create
            if not password:
                return jsonify({'success': False, 'message': _('error.password_required_for_new_user')}), 400
            hashed_pw = generate_password_hash(password)
            cursor = conn.execute('INSERT INTO users (username, password, full_name, role, managed_department_id, employee_id) VALUES (?, ?, ?, ?, ?, ?)', 
                                (username, hashed_pw, full_name, role, managed_department_id, employee_id))
            user_id = cursor.lastrowid
            
        # Update Roles (Wipe and Insert)
        conn.execute('DELETE FROM user_roles WHERE user_id = ?', (user_id,))
        for r_id in role_ids:
            conn.execute('INSERT INTO user_roles (user_id, role_id) VALUES (?, ?)', (user_id, r_id))
            
        conn.commit()
        pass # conn.close() removed to prevent leak in Flask g
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@admin_bp.route('/admin/users/delete/<int:user_id>', methods=['POST'])
@login_required
@require_permission('admin.users')
def delete_user(user_id):
    try:
        conn = get_db_connection()
        # Prevent deleting self?
        if session.get('user_id') == user_id:
             return jsonify({'success': False, 'message': _('error.cannot_delete_self_account')}), 400
             
        conn.execute('DELETE FROM users WHERE id = ?', (user_id,))
        conn.commit()
        pass # conn.close() removed to prevent leak in Flask g
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500
