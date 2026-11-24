# -*- coding: utf-8 -*-
"""外部最小包装查询接口（GET /api/external/minpack-request/<id>）测试

覆盖点：
  1. 正常查询：字段映射 / Decimal→float / datetime→str / status_label
  2. 状态变化：status 与 status_label 同步
  3. 跨站点：WHERE siteref=解析站点，查不到 → 404（不泄露存在性）
  4. 非 minpack 单：SQL 限定 request_type='minpack' → 404
  5. 不存在 id → 404 申请单不存在
  6. 鉴权：缺 Key / Key 错 → 401；站点非法 → 400
  7. 明细超 200 行截断 + items_truncated
  8. 只读：成功查询不写 kr_operation_log

全程用假连接，不触达真实库。
"""
import os
import sys
from datetime import datetime
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from app.routes import external as ext  # noqa: E402

API_KEY = ext.EXTERNAL_KEY
URL = '/api/external/minpack-request'


class FakeCursor:
    def __init__(self, main_row=None, item_rows=None):
        self.main_row = main_row
        self.item_rows = item_rows or []
        self.executed = []
        self._result_set = None

    def execute(self, sql, params=None):
        self.executed.append((' '.join(sql.split()), params))
        if 'FROM kr_material_request' in sql:
            self._result_set = 'main'
        elif 'FROM kr_request_item' in sql:
            self._result_set = 'items'
        return 1

    def fetchone(self):
        return self.main_row if self._result_set == 'main' else None

    def fetchall(self):
        return self.item_rows if self._result_set == 'items' else []

    def close(self):
        pass


class FakeConn:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self):
        return self.cur

    def commit(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _main_row(**kw):
    row = {
        'id': 3826, 'siteref': '310', 'request_type': 'minpack',
        'status': 'pending_prep', 'requester': 'mes-agent', 'remark': '',
        'is_urgent': 0, 'created_at': datetime(2026, 11, 24, 13, 40, 12),
        'confirm_time': None,
    }
    row.update(kw)
    return row


def _item_row(**kw):
    row = {
        'part_number': 'A080507', 'quantity': Decimal('5.0000'), 'unit': 'FT',
        'price': Decimal('0.7210'), 'total_amount': Decimal('3.61'),
        'stock_qty': Decimal('10000.0000'), 'stock_loc': 'RM-D060(10000.0)',
    }
    row.update(kw)
    return row


def _headers(site='310', key=API_KEY):
    h = {}
    if key is not None:
        h['X-API-Key'] = key
    if site is not None:
        h['X-Site-Ref'] = site
    return h


@pytest.fixture
def fake_db(monkeypatch):
    def _install(main_row=None, item_rows=None):
        cur = FakeCursor(main_row, item_rows)
        monkeypatch.setattr(ext, 'get_db_connection', lambda: FakeConn(cur))
        return cur
    return _install


# ====================================================================== #
#  1. 正常查询与字段口径
# ====================================================================== #
def test_query_success_fields(client, fake_db):
    cur = fake_db(_main_row(), [_item_row()])

    resp = client.get(f'{URL}/3826', headers=_headers())

    assert resp.status_code == 200
    body = resp.get_json()
    assert body['success'] is True
    data = body['data']
    assert data['id'] == 3826
    assert data['request_type'] == 'minpack'
    assert data['status'] == 'pending_prep'
    assert data['status_label'] == '待备料'
    assert data['siteref'] == '310'
    assert data['requester'] == 'mes-agent'
    assert data['remark'] == ''
    assert data['is_urgent'] == 0
    assert data['created_at'] == '2026-11-24 13:40:12'
    assert data['confirmed_at'] is None
    assert 'items_truncated' not in data

    (item,) = data['items']
    assert item == {
        'part_number': 'A080507', 'quantity': 5.0, 'unit': 'FT', 'price': 0.721,
        'total': 3.61, 'stock_qty': 10000.0, 'stock_loc': 'RM-D060(10000.0)',
    }
    # 数值必须是 JSON number（float），不能是 Decimal 序列化出的字符串
    assert isinstance(item['quantity'], float)

    # 站点与类型必须进 SQL 参数
    sql, params = cur.executed[0]
    assert 'request_type = ' in sql and 'is_deleted = 0' in sql
    assert params == (3826, '310')


def test_query_null_numbers_stay_null(client, fake_db):
    fake_db(_main_row(remark=None, is_urgent=0),
            [_item_row(price=None, total_amount=None, stock_qty=None, stock_loc=None, unit=None)])

    resp = client.get(f'{URL}/3826', headers=_headers())

    item = resp.get_json()['data']['items'][0]
    assert item['price'] is None and item['total'] is None
    assert item['stock_qty'] is None and item['stock_loc'] is None and item['unit'] is None


# ====================================================================== #
#  2. 状态变化可见
# ====================================================================== #
def test_query_reflects_status_change(client, fake_db):
    fake_db(_main_row(status='prepping'), [_item_row()])

    data = client.get(f'{URL}/3826', headers=_headers()).get_json()['data']

    assert data['status'] == 'prepping'
    assert data['status_label'] == '备料中'


def test_unknown_status_falls_back_to_raw(client, fake_db):
    fake_db(_main_row(status='weird_status'), [])

    data = client.get(f'{URL}/3826', headers=_headers()).get_json()['data']

    assert data['status_label'] == 'weird_status'


# ====================================================================== #
#  3-5. 404 场景（站点隔离 / 非 minpack / 不存在）
# ====================================================================== #
def test_cross_site_returns_404(client, fake_db):
    # SQL 已按 siteref 过滤，跨站点查不到 → fetchone None
    cur = fake_db(None, [])

    resp = client.get(f'{URL}/3826', headers=_headers(site='410'))

    assert resp.status_code == 404
    assert resp.get_json() == {'success': False, 'error': '申请单不存在'}
    assert cur.executed[0][1] == (3826, '410')


def test_non_minpack_returns_404(client, fake_db):
    cur = fake_db(None, [])

    resp = client.get(f'{URL}/1', headers=_headers())

    assert resp.status_code == 404
    assert "request_type = 'minpack'" in cur.executed[0][0]


def test_missing_id_returns_404(client, fake_db):
    fake_db(None, [])

    resp = client.get(f'{URL}/99999999', headers=_headers(site='410'))

    assert resp.status_code == 404
    assert resp.get_json()['error'] == '申请单不存在'


# ====================================================================== #
#  6. 鉴权 / 站点
# ====================================================================== #
def test_missing_api_key_401(client, fake_db):
    cur = fake_db(_main_row(), [_item_row()])

    resp = client.get(f'{URL}/3826', headers=_headers(key=None))

    assert resp.status_code == 401
    assert resp.get_json()['error'] == 'API Key 无效'
    assert cur.executed == []           # 未鉴权不查库


def test_wrong_api_key_401(client, fake_db):
    fake_db(_main_row(), [_item_row()])

    resp = client.get(f'{URL}/3826', headers=_headers(key='WRONG'))

    assert resp.status_code == 401
    assert resp.get_json()['error'] == 'API Key 无效'


def test_missing_or_invalid_site_400(client, fake_db):
    cur = fake_db(_main_row(), [_item_row()])

    r1 = client.get(f'{URL}/3826', headers=_headers(site=None))
    r2 = client.get(f'{URL}/3826', headers=_headers(site='999'))

    for r in (r1, r2):
        assert r.status_code == 400
        assert '站点标识' in r.get_json()['error']
    assert cur.executed == []


# ====================================================================== #
#  7. 明细截断
# ====================================================================== #
def test_items_truncated_at_limit(client, fake_db):
    fake_db(_main_row(), [_item_row(part_number=f'P{i}') for i in range(ext.MINPACK_QUERY_MAX_ITEMS + 1)])

    data = client.get(f'{URL}/3826', headers=_headers()).get_json()['data']

    assert len(data['items']) == ext.MINPACK_QUERY_MAX_ITEMS
    assert data['items_truncated'] is True


# ====================================================================== #
#  8. 只读，不写操作日志
# ====================================================================== #
def test_query_writes_no_operation_log(client, fake_db):
    cur = fake_db(_main_row(), [_item_row()])

    client.get(f'{URL}/3826', headers=_headers())

    assert all('kr_operation_log' not in sql for sql, _ in cur.executed)
