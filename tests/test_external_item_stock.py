# -*- coding: utf-8 -*-
"""外部按库位库存接口（GET /api/external/item-stock/<part>）测试

覆盖点：
  1. CSIClient.get_item_locations：按库位聚合、同 (loc, lot) 多行合并累加、
     库位按 qty 倒序、floor* 保留、MrbFlag=1 进 excluded
  2. exclude_non_netable=False：non-netable 并入 locations、excluded 为空、total 变大
  3. 查询异常向上抛（不静默返回空结构）
  4. 路由：401（无 key）/ 400（站点非法）/ 200（结构）/ 502（CSI 异常）
  5. 只读：不写任何表
全程 mock，不触达真实 CSI / 数据库。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from app.routes import external as ext  # noqa: E402
from app.services.csi_service import CSIClient  # noqa: E402

API_KEY = ext.EXTERNAL_KEY
URL = '/api/external/item-stock'

ROWS = [
    # 同一库位同批次两行 → 必须合并累加
    {'Item': 'A1', 'Lot': 'L1', 'Loc': 'RM-P040-1', 'QtyOnHand': 500.0, 'ItemUM': 'FT', 'Whse': 'RM', 'MrbFlag': 0},
    {'Item': 'A1', 'Lot': 'L1', 'Loc': 'RM-P040-1', 'QtyOnHand': 21.0, 'ItemUM': 'FT', 'Whse': 'RM', 'MrbFlag': '0'},
    {'Item': 'A1', 'Lot': 'L2', 'Loc': 'RM-P040-1', 'QtyOnHand': 100.0, 'ItemUM': 'FT', 'Whse': 'RM', 'MrbFlag': None},
    {'Item': 'A1', 'Lot': 'L3', 'Loc': 'FLOOR-Core', 'QtyOnHand': 43.0, 'ItemUM': 'FT', 'Whse': 'RM', 'MrbFlag': 0},
    {'Item': 'A1', 'Lot': 'L9', 'Loc': 'FLOOR-X000', 'QtyOnHand': 10.0, 'ItemUM': 'FT', 'Whse': 'RM', 'MrbFlag': 1},
]


@pytest.fixture
def fake_ido(monkeypatch):
    """替换 _get_ido，返回固定行；记录调用参数"""
    calls = []

    def _fake(self, ido_name, properties=None, filter_str=None, retry_on_timeout=True):
        calls.append({'ido': ido_name, 'properties': properties, 'filter': filter_str})
        if ido_name == 'ue_NAI_SLLotLocs':
            return [dict(r) for r in ROWS]
        return []

    monkeypatch.setattr(CSIClient, '_get_ido', _fake)
    return calls


# ------------------------------------------------------------------ #
#  CSIClient.get_item_locations
# ------------------------------------------------------------------ #
def test_get_item_locations_groups_and_excludes(fake_ido):
    data = CSIClient(siteref='310').get_item_locations('A1')

    assert data['item'] == 'A1'
    assert data['unit'] == 'FT'
    # 500+21+100+43 = 664（FLOOR-X000 的 10 被排除）
    assert data['total_qty'] == 664.0
    assert [x['loc'] for x in data['locations']] == ['RM-P040-1', 'FLOOR-Core']

    rm = data['locations'][0]
    assert rm['qty'] == 621.0            # 500+21+100 同库位合并
    assert rm['non_netable'] is False
    assert rm['lots'] == [{'lot': 'L1', 'qty': 521.0}, {'lot': 'L2', 'qty': 100.0}]

    # floor 库位保留（与 is_usable_source_loc 不同）
    assert data['locations'][1]['loc'] == 'FLOOR-Core'
    assert data['excluded'] == [{'loc': 'FLOOR-X000', 'qty': 10.0, 'lots': [{'lot': 'L9', 'qty': 10.0}]}]

    # total_qty 必须等于各库位之和
    assert data['total_qty'] == round(sum(x['qty'] for x in data['locations']), 4)

    # filter 不带 MrbFlag 条件（本地过滤，才能统计被排除量）
    # 注：is_lot_tracked 会先查 SLItems（fake_ido[0]），故按 IDO 名定位批次表那次调用
    lot_call = next(c for c in fake_ido if c['ido'] == 'ue_NAI_SLLotLocs')
    flt = lot_call['filter']
    assert 'MrbFlag' not in flt and 'QtyOnHand > 0' in flt
    assert 'MrbFlag' in lot_call['properties']


def test_get_item_locations_include_non_netable(fake_ido):
    data = CSIClient(siteref='310').get_item_locations('A1', exclude_non_netable=False)

    assert data['excluded'] == []
    assert data['total_qty'] == 674.0    # 664 + 10
    locs = {x['loc']: x for x in data['locations']}
    assert locs['FLOOR-X000']['qty'] == 10.0
    assert locs['FLOOR-X000']['non_netable'] is True


def test_get_item_locations_raises_on_error(monkeypatch):
    def _boom(self, *a, **kw):
        raise RuntimeError('CSI down')

    monkeypatch.setattr(CSIClient, '_get_ido', _boom)
    with pytest.raises(RuntimeError):
        CSIClient(siteref='310').get_item_locations('A1')


def test_get_item_locations_empty_item():
    with pytest.raises(ValueError):
        CSIClient(siteref='310').get_item_locations('  ')


# ------------------------------------------------------------------ #
#  路由
# ------------------------------------------------------------------ #
def test_route_requires_api_key(client):
    r = client.get(f'{URL}/A1', headers={'X-Site-Ref': '310'})
    assert r.status_code == 401
    assert r.get_json()['success'] is False


def test_route_requires_site(client):
    r = client.get(f'{URL}/A1', headers={'X-API-Key': API_KEY})
    assert r.status_code == 400


def test_route_ok(client, monkeypatch, fake_ido):
    r = client.get(f'{URL}/A1', headers={'X-API-Key': API_KEY, 'X-Site-Ref': '310'})
    assert r.status_code == 200
    body = r.get_json()
    assert body['success'] is True
    assert body['data']['total_qty'] == 664.0
    assert body['data']['locations'][0]['loc'] == 'RM-P040-1'
    assert body['data']['excluded'][0]['loc'] == 'FLOOR-X000'


def test_route_exclude_zero(client, monkeypatch, fake_ido):
    r = client.get(f'{URL}/A1?exclude_non_netable=0',
                   headers={'X-API-Key': API_KEY, 'X-Site-Ref': '310'})
    assert r.status_code == 200
    data = r.get_json()['data']
    assert data['excluded'] == []
    assert data['total_qty'] == 674.0


def test_route_csi_error_502(client, monkeypatch):
    def _boom(self, item, exclude_non_netable=True):
        raise RuntimeError('timeout')

    monkeypatch.setattr(CSIClient, 'get_item_locations', _boom)
    r = client.get(f'{URL}/A1', headers={'X-API-Key': API_KEY, 'X-Site-Ref': '310'})
    assert r.status_code == 502
    body = r.get_json()
    assert body['success'] is False
    assert 'CSI 实时库存查询失败' in body['error']


def test_route_site_context_passed(client, monkeypatch):
    """X-Site-Ref: 310 必须落到 CSIClient(siteref='310')"""
    seen = {}

    def _fake(self, item, exclude_non_netable=True):
        seen['siteref'] = self._siteref
        seen['item'] = item
        seen['exclude'] = exclude_non_netable
        return {'item': item, 'unit': None, 'total_qty': 0.0, 'locations': [], 'excluded': []}

    monkeypatch.setattr(CSIClient, 'get_item_locations', _fake)
    r = client.get(f'{URL}/ZZ_NOT_EXIST', headers={'X-API-Key': API_KEY, 'X-Site-Ref': '310'})
    assert r.status_code == 200
    assert seen == {'siteref': '310', 'item': 'ZZ_NOT_EXIST', 'exclude': True}
