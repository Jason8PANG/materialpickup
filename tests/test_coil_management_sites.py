# -*- coding: utf-8 -*-
"""站点级卷标管理开关（Config.COIL_MANAGEMENT_SITES）测试。

规则：只有 COIL_MANAGEMENT_SITES（默认 410）里的站点对 A/B 开头物料走卷标管理；
310/330 不在列表内 → A/B 也按普通物料走批次（批次校验 + sl-qty-move）。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app.config import Config  # noqa: E402
from app.routes.warehouse import validate_item_lots  # noqa: E402
from app.services.csi_interface import (  # noqa: E402
    is_coil_managed_site, is_coil_part, _collect_rows,
)


class FakeCursor:
    def __init__(self, items=None, lots=None, siteref=''):
        self.items = [dict(i) for i in (items or [])]
        self.lots = [dict(l) for l in (lots or [])]
        self.siteref = siteref
        self._rows = []

    def execute(self, sql, params=None):
        s = ' '.join(sql.split()).lower()
        if s.startswith('select id, part_number, quantity, short_reason from kr_request_item'):
            self._rows = [dict(i) for i in self.items]
        elif s.startswith('select siteref from kr_material_request'):
            self._rows = [{'siteref': self.siteref}]
        elif s.startswith('select item_id, coalesce(sum(qty)'):
            ids = set(params[1:])
            agg = {}
            for lot in self.lots:
                if lot['item_id'] in ids:
                    total, cnt = agg.get(lot['item_id'], (0.0, 0))
                    total += float(lot['qty'] or 0)
                    cnt += 1 if float(lot['qty'] or 0) > 0 else 0
                    agg[lot['item_id']] = (total, cnt)
            self._rows = [{'item_id': k, 'total_qty': v[0], 'positive_cnt': v[1]}
                          for k, v in agg.items()]
        elif s.startswith('select id, lot_no, qty, loc from kr_request_item_lot'):
            item_id = params[1]
            self._rows = [dict(l) for l in self.lots if l.get('item_id') == item_id]
        elif s.startswith('select id, part_number, unit, job_order from kr_request_item'):
            self._rows = [dict(i) for i in self.items]
        else:
            self._rows = []
        return len(self._rows)

    def fetchall(self):
        return [dict(r) for r in self._rows]


@pytest.fixture(scope='module')
def flask_app():
    return create_app()


def run(flask_app, siteref, items, lots):
    with flask_app.test_request_context():
        return validate_item_lots(FakeCursor(items, lots, siteref), 1)


def item(iid, part, qty, short=None):
    return {'id': iid, 'part_number': part, 'quantity': qty, 'short_reason': short}


def lot(item_id, qty):
    return {'id': 100 + item_id, 'item_id': item_id, 'lot_no': 'LOT-1', 'qty': qty, 'loc': 'RM-A01'}


def test_default_sites_only_410():
    assert Config.COIL_MANAGEMENT_SITES == ('410',)


def test_is_coil_managed_site():
    assert is_coil_managed_site('410') is True
    assert is_coil_managed_site('310') is False
    assert is_coil_managed_site('330') is False
    assert is_coil_managed_site('') is True   # 未传站点 → 兼容旧行为


def test_is_coil_part():
    assert is_coil_part('A12345', '410') is True
    assert is_coil_part('B12345', '410') is True
    assert is_coil_part('A12345', '310') is False
    assert is_coil_part('B12345', '330') is False
    assert is_coil_part('H000052', '410') is False


def test_310_ab_requires_lot(flask_app):
    msg = run(flask_app, '310', [item(1, 'A12345', 5)], [])
    assert msg and '未维护批次' in msg and 'A12345' in msg


def test_330_ab_requires_lot(flask_app):
    msg = run(flask_app, '330', [item(2, 'B12345', 5)], [])
    assert msg and '未维护批次' in msg and 'B12345' in msg


def test_310_ab_with_lot_passes(flask_app):
    assert run(flask_app, '310', [item(1, 'A12345', 5)], [lot(1, 5)]) is None


def test_410_ab_no_lot_required(flask_app):
    assert run(flask_app, '410', [item(1, 'A12345', 5)], []) is None


def test_collect_rows_310_ab_uses_lot(flask_app):
    cur = FakeCursor(items=[{'id': 7, 'part_number': 'A12345', 'unit': 'FT', 'job_order': None}],
                     lots=[lot(7, 12)], siteref='310')
    rows = _collect_rows(cur, 9999, '310')
    assert len(rows) == 1
    assert rows[0]['lot'] == 'LOT-1'
    assert rows[0]['coil_id'] is None
    assert rows[0]['item'] == 'A12345'
