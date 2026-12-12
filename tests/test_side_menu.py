"""القائمة المختصرة ومسار الصفحة (utils/menu.py)."""
import os

import pytest
from flask import Flask, Blueprint

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _app():
    """تطبيق صغير فيه كل المسارات التي تذكرها القائمة، بلا قاعدة بيانات."""
    from flask_babel import Babel
    from utils import menu
    app = Flask(__name__)
    Babel(app)
    eps = {it[0] for _g, _i, _l, items in menu.GROUPS for it in items}
    eps |= set(menu.PARENTS) | set(menu.PARENTS.values()) | {'main.index', 'branch.edit_branch'}
    real = _real_perms(eps)
    from utils.rbac import require_permission
    bps = {}
    for ep in sorted(eps):
        bp, name = ep.split('.')
        bps.setdefault(bp, []).append(name)
    for bp, names in bps.items():
        b = Blueprint(bp, __name__)
        for n in names:
            view = lambda: 'ok'
            for perm in real.get(f'{bp}.{n}', []):
                view = require_permission(perm)(view)
            b.add_url_rule(f'/{bp}/{n}', n, view)
        app.register_blueprint(b)
    return app


_REAL = {}


def _real_perms(eps):
    """صلاحيات المسارات الحقيقية، لتُلبَس على مسارات التطبيق الصغير."""
    if not _REAL:
        from app import app as real_app
        from utils import menu
        with real_app.app_context():
            for ep in eps:
                if ep in real_app.view_functions:
                    _REAL[ep] = menu.route_perms(ep)
    return _REAL


def _build(ep, can=lambda p: True, admin=True, field=False):
    from utils import menu
    app = _app()
    bp, name = ep.split('.')
    with app.test_request_context(f'/{bp}/{name}'):
        return menu.build(can, admin=admin, field_on=field)


def test_every_menu_and_parent_endpoint_exists_in_the_real_app(monkeypatch, tmp_path):
    monkeypatch.setenv('HR_DATA_DIR', str(tmp_path))
    from app import app
    from utils import menu
    real = {r.endpoint: r for r in app.url_map.iter_rules()}
    names = [it[0] for _g, _i, _l, items in menu.GROUPS for it in items]
    names += list(menu.PARENTS) + list(menu.PARENTS.values())
    assert sorted(n for n in names if n not in real) == []
    # الآباء تُفتح من المسار بلا معاملات
    assert [p for p in set(menu.PARENTS.values()) if real[p].arguments] == []


def test_a_menu_page_shows_its_group_then_itself():
    m = _build('payroll.policies_page')
    labels = [c['label'] for c in m['crumbs']]
    assert labels[-1] == 'سياسات الحضور والرواتب' and len(labels) == 2
    pay = next(g for g in m['groups'] if g['id'] == 'menuPay')
    assert pay['open'] and [i for i in pay['items'] if i['active']][0]['endpoint'] == 'payroll.policies_page'
    assert sum(g['open'] for g in m['groups']) == 1


def test_a_sub_page_keeps_its_parent_open_and_links_back():
    m = _build('attendance.device_access_print')
    crumbs = m['crumbs']
    assert crumbs[0]['url'] is None, 'العنوان الرئيسي ليس رابطًا'
    assert [c['label'] for c in crumbs[1:3]] == ['أجهزة البصمة', 'من يبصم وأين']
    assert crumbs[1]['url'] == '/attendance/devices' and crumbs[2]['url'] == '/attendance/device_access_page'
    assert crumbs[-1]['current'] and crumbs[-1]['url'] is None
    att = next(g for g in m['groups'] if g['id'] == 'menuAtt')
    assert att['open'] and any(i['active'] and i['endpoint'] == 'attendance.devices' for i in att['items'])


def test_home_has_no_trail_and_nothing_open():
    m = _build('main.index')
    assert m['crumbs'] == [] and not any(g['open'] for g in m['groups'])


def test_hidden_items_and_empty_groups_do_not_show():
    m = _build('main.index', can=lambda p: p == 'page.employees', admin=False)
    assert [g['id'] for g in m['groups']] == ['menuHr']
    assert [i['endpoint'] for i in m['groups'][0]['items']] == ['employee.employees']


def test_admin_only_items():
    ids = lambda m: {i['endpoint'] for g in m['groups'] for i in g['items']}
    # بصلاحية «العمليات الحساسة» من الأدوار، مش بخانة الدور القديمة.
    assert 'backup.index' not in ids(_build('main.index', can=lambda p: p != 'admin.danger', admin=True))
    assert 'backup.index' in ids(_build('main.index', can=lambda p: p == 'admin.danger', admin=False))


def test_branch_sub_pages_mark_branches():
    m = _build('branch.edit_branch')
    sysg = next(g for g in m['groups'] if g['id'] == 'menuSys')
    assert sysg['open'] and any(i['active'] and i['endpoint'] == 'branch.branches_list' for i in sysg['items'])


def test_no_parent_cycles():
    from utils import menu
    for ep in menu.PARENTS:
        top = menu.chain(ep)[0]
        assert top in {it[0] for _g, _i, _l, items in menu.GROUPS for it in items}, ep


# ------------------------------------------------ تبويبات العائلات

def test_device_pages_share_one_tab_strip():
    m = _build('attendance.punch_shift_page')
    eps = [t['endpoint'] for t in m['tabs']]
    assert eps[0] == 'attendance.devices' and 'adms_mgr.adms_commands_view' in eps
    assert [t['endpoint'] for t in m['tabs'] if t['active']] == ['attendance.punch_shift_page']


def test_alias_pages_mark_their_tab():
    m = _build('attendance.sync_from_device')
    assert [t['endpoint'] for t in m['tabs'] if t['active']] == ['attendance.upload_users_page']


def test_tabs_follow_permissions():
    only_view = _build('attendance.oracle_history', can=lambda p: p == 'attendance.view')
    assert [t['endpoint'] for t in only_view['tabs']] == ['attendance.oracle_history', 'attendance.sync_queue']
    one = _build('attendance.oracle_check', can=lambda p: p == 'page.oracle_control' or p == 'x')
    assert len(one['tabs']) == 3
    lonely = _build('attendance.oracle_history', can=lambda p: False)
    assert lonely['tabs'] == [], 'تبويبٌ واحد لا معنى له'


def test_pages_outside_a_family_have_no_tabs():
    assert _build('payroll.policies_page')['tabs'] == []


def test_device_and_oracle_headers_have_no_back_buttons():
    """التبويبات ومسار الصفحة يغنيان عن أزرار «العودة» والروابط المتفرقة."""
    for t in ('device_access', 'device_lookup', 'punch_shift', 'fingerprint_settings', 'adms_commands',
              'fingerprint_device_users', 'oracle_check', 'punch_reconcile'):
        src = open(os.path.join(ROOT, 'templates', t + '.html'), encoding='utf-8').read()
        head = src[:src.index('</div>\n', src.index('<h1'))+400]
        assert 'العودة إلى الأجهزة' not in head and "x.back_to_devices" not in head, t
        assert "url_for('attendance.oracle_control')" not in head, t


# ------------------------------------------------ القائمة = صلاحية المسار

def test_menu_and_tabs_follow_the_route_permission():
    """لا يظهر رابطٌ يرفضه مساره، ولا يُخفى رابطٌ يفتحه."""
    from app import app as real_app
    from utils import menu
    special = {'leave.my_approvals', 'field.monitor', 'field.setup', 'backup.index'}
    with real_app.test_request_context('/'):
        for gid, _i, _l, items in menu.GROUPS:
            for ep, _ic, _lb, cond, _cls in items:
                if ep in special:
                    continue
                need = set(menu.route_perms(ep))
                assert need, f'{ep} بلا صلاحية في مساره'
                flat = {x for p in need for x in (p if isinstance(p, tuple) else (p,))}
                ctx = menu._Ctx(lambda p: p in flat, False, True)
                assert cond(ctx), f'{ep}: صلاحيته لا تُظهره في القائمة'
                for p in need:
                    ctx = menu._Ctx(lambda q, p=p: q in need - {p}, False, True)
                    assert not cond(ctx), f'{ep} يظهر بدون {p}'


def test_pages_that_were_on_the_contracts_permission():
    """«إعدادات الإجازات» و«الأعذار» كانتا تُفتحان بصلاحية «العقود»."""
    from app import app as real_app
    from utils import menu
    with real_app.app_context():
        assert menu.route_perms('leave_settings.index') == ['leave.settings']
        assert menu.route_perms('attendance_excuses.index') == ['attendance.view']
        assert 'admin.settings' in menu.route_perms('main.unbind_license_hwid')


def test_no_debug_route_and_one_home():
    from app import app as real_app
    eps = {r.rule: r.endpoint for r in real_app.url_map.iter_rules()}
    assert '/test-trans' not in eps
    assert eps['/'] == 'main.index'


def test_the_salaries_redirect_is_not_in_the_menu():
    from utils import menu
    assert 'salary.salaries' not in {it[0] for _g, _i, _l, items in menu.GROUPS for it in items}
