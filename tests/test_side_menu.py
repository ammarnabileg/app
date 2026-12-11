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
    bps = {}
    for ep in sorted(eps):
        bp, name = ep.split('.')
        bps.setdefault(bp, []).append(name)
    for bp, names in bps.items():
        b = Blueprint(bp, __name__)
        for n in names:
            b.add_url_rule(f'/{bp}/{n}', n, lambda: 'ok')
        app.register_blueprint(b)
    return app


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
    assert 'backup.index' not in ids(_build('main.index', admin=False))
    assert 'backup.index' in ids(_build('main.index', admin=True))


def test_branch_sub_pages_mark_branches():
    m = _build('branch.edit_branch')
    sysg = next(g for g in m['groups'] if g['id'] == 'menuSys')
    assert sysg['open'] and any(i['active'] and i['endpoint'] == 'branch.branches_list' for i in sysg['items'])


def test_no_parent_cycles():
    from utils import menu
    for ep in menu.PARENTS:
        top = menu.chain(ep)[0]
        assert top in {it[0] for _g, _i, _l, items in menu.GROUPS for it in items}, ep
