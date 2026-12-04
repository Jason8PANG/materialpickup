# -*- coding: utf-8 -*-
"""库存查询按 LotTracked 分流测试（非 lot 物料走 SLItemLocs）

背景（本次修复的根因）：
  CSI 有两套库存 IDO——
    · Lot 跟踪   → `ue_NAI_SLLotLocs`（批次级，有 Lot / ItemUM）
    · 非 Lot 跟踪 → `SLItemLocs`（物料/库位级，**没有 Lot 属性**）
  修复前两边都只查 `ue_NAI_SLLotLocs`，非 lot 物料（如 H030166，EA）恒查得 0，
  导致 job-issue 入队被误拒、item-stock 接口 total_qty 恒 0。

覆盖点：
  1. get_item_locations：非 lot → 查 SLItemLocs，lots 恒 []，同 loc 多行累加，
     MrbFlag=1 进 excluded；属性集不含 Lot / ItemUM（该 IDO 没有这两个属性）
  2. get_item_locations：lot 跟踪 → 只查 SLLotLocs，不碰 SLItemLocs（回归）
  3. get_item_locations：LotTracked 未知 + 批次表无行 → 双探 SLItemLocs
  4. get_floor_core_total_qty：非 lot → 只汇总 floor* 且排除 MrbFlag=1
  5. get_floor_core_total_qty：确认无库存 → 0.0（不是 None）；异常 → None
  6. get_floor_core_total_qty：LotTracked 未知 → 双探兜底
全程 mock，不触达真实 CSI / 数据库。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from app.services import csi_service  # noqa: E402
from app.services.csi_service import CSIClient  # noqa: E402

# conftest 有 autouse fixture 把 get_floor_core_total_qty 整体替换成常数 999999
# （避免单测依赖真实 CSI 库存）。这里在**import 时**（fixture 生效前）留一份真身，
# 供本文件的用例还原，否则测的是那个 lambda。
_REAL_FLOOR_CORE_QTY = CSIClient.get_floor_core_total_qty

# SLItemLocs 返回行（非 lot：无 Lot 字段，单位在 DerUM）
NON_LOT_ROWS = [
    {'Item': 'H030166', 'Loc': 'FLOOR-Core', 'QtyOnHand': '1000.00000000', 'DerUM': 'EA', 'Whse': 'C1M1', 'MrbFlag': '0'},
    {'Item': 'H030166', 'Loc': 'RM-NB002', 'QtyOnHand': '500.00000000', 'DerUM': 'EA', 'Whse': 'C1M1', 'MrbFlag': '0'},
    # 同库位第二行（理论上不会，但要能累加）
    {'Item': 'H030166', 'Loc': 'RM-NB002', 'QtyOnHand': '234.00000000', 'DerUM': 'EA', 'Whse': 'C1M1', 'MrbFlag': '0'},
    # Non-Nettable（MrbFlag=1）→ excluded
    {'Item': 'H030166', 'Loc': 'FLOOR-X000', 'QtyOnHand': '11.00000000', 'DerUM': 'EA', 'Whse': 'C1M1', 'MrbFlag': '1'},
]

LOT_ROWS = [
    {'Item': 'A080507', 'Lot': 'L1', 'Loc': 'FLOOR-Core', 'QtyOnHand': 43.0, 'ItemUM': 'FT', 'Whse': 'RM', 'MrbFlag': 0},
]


def _install_fake(monkeypatch, *, lot_tracked, lot_rows=None, item_loc_rows=None,
                  lot_raise=False, item_loc_raise=False):
    """替换 _get_ido：按 IDO 名返回不同行；calls 记录调用顺序"""
    calls = []

    def _fake(self, ido_name, properties=None, filter_str=None, retry_on_timeout=True):
        calls.append({'ido': ido_name, 'properties': properties, 'filter': filter_str})
        if ido_name == 'SLItems':
            if lot_tracked is None:
                return []
            return [{'Item': 'X', 'LotTracked': '1' if lot_tracked else '0'}]
        if ido_name == 'ue_NAI_SLLotLocs':
            if lot_raise:
                raise RuntimeError('SLLotLocs down')
            return [dict(r) for r in (lot_rows or [])]
        if ido_name == 'SLItemLocs':
            if item_loc_raise:
                raise RuntimeError('SLItemLocs down')
            return [dict(r) for r in (item_loc_rows or [])]
        return []

    monkeypatch.setattr(CSIClient, '_get_ido', _fake)
    # 还原被 conftest autouse fixture 替换掉的真身（见文件头 _REAL_FLOOR_CORE_QTY 注释）
    monkeypatch.setattr(CSIClient, 'get_floor_core_total_qty', _REAL_FLOOR_CORE_QTY)
    csi_service._clear_lot_tracked_cache()
    return calls


# ------------------------------------------------------------------ #
#  get_item_locations
# ------------------------------------------------------------------ #
def test_get_item_locations_non_lot_uses_sl_item_locs(monkeypatch):
    calls = _install_fake(monkeypatch, lot_tracked=False, item_loc_rows=NON_LOT_ROWS)

    data = CSIClient(siteref='310').get_item_locations('H030166')

    # 必须查 SLItemLocs，且**完全没碰**批次表
    assert [c['ido'] for c in calls if c['ido'] != 'SLItems'] == ['SLItemLocs']
    assert 'ue_NAI_SLLotLocs' not in [c['ido'] for c in calls]

    assert data['item'] == 'H030166'
    assert data['unit'] == 'EA'
    # 1000 + 500 + 234（FLOOR-X000 的 11 被排除）
    assert data['total_qty'] == 1734.0
    assert [x['loc'] for x in data['locations']] == ['FLOOR-Core', 'RM-NB002']
    # 非 lot：没有批次概念，lots 恒为空数组
    assert all(x['lots'] == [] for x in data['locations'])
    assert data['locations'][1]['qty'] == 734.0    # 500 + 234 同库位累加
    assert data['excluded'] == [{'loc': 'FLOOR-X000', 'qty': 11.0, 'lots': []}]
    # floor* 车间库位照样返回（供看板展示在制库存）
    assert data['locations'][0]['loc'] == 'FLOOR-Core'

    # 属性集契约：SLItemLocs 没有 Lot / ItemUM（实测会报 Property not found）
    props = next(c for c in calls if c['ido'] == 'SLItemLocs')['properties']
    assert 'Lot' not in props and 'ItemUM' not in props
    assert 'MrbFlag' in props and 'DerUM' in props


def test_get_item_locations_non_lot_include_non_netable(monkeypatch):
    _install_fake(monkeypatch, lot_tracked=False, item_loc_rows=NON_LOT_ROWS)

    data = CSIClient(siteref='310').get_item_locations('H030166', exclude_non_netable=False)

    assert data['excluded'] == []
    assert data['total_qty'] == 1745.0             # 1734 + 11
    locs = {x['loc']: x for x in data['locations']}
    assert locs['FLOOR-X000']['non_netable'] is True
    assert locs['FLOOR-X000']['lots'] == []


def test_get_item_locations_lot_tracked_still_uses_lot_locs(monkeypatch):
    calls = _install_fake(monkeypatch, lot_tracked=True, lot_rows=LOT_ROWS)

    data = CSIClient(siteref='310').get_item_locations('A080507')

    assert [c['ido'] for c in calls if c['ido'] != 'SLItems'] == ['ue_NAI_SLLotLocs']
    assert data['total_qty'] == 43.0
    assert data['locations'][0]['lots'] == [{'lot': 'L1', 'qty': 43.0}]


def test_get_item_locations_unknown_tracked_double_probe(monkeypatch):
    """LotTracked 查询失败 + 批次表无行 → 双探 SLItemLocs 拿到真实库存"""
    calls = _install_fake(monkeypatch, lot_tracked=None, lot_rows=[], item_loc_rows=NON_LOT_ROWS)

    data = CSIClient(siteref='310').get_item_locations('H030166')

    idos = [c['ido'] for c in calls]
    assert 'ue_NAI_SLLotLocs' in idos and 'SLItemLocs' in idos
    assert idos.index('ue_NAI_SLLotLocs') < idos.index('SLItemLocs')
    assert data['total_qty'] == 1734.0


def test_get_item_locations_both_empty_returns_zero(monkeypatch):
    _install_fake(monkeypatch, lot_tracked=None, lot_rows=[], item_loc_rows=[])

    data = CSIClient(siteref='310').get_item_locations('NOPE')

    assert data['total_qty'] == 0
    assert data['locations'] == [] and data['excluded'] == []


def test_get_item_locations_non_lot_query_error_raises(monkeypatch):
    _install_fake(monkeypatch, lot_tracked=False, item_loc_raise=True)

    with pytest.raises(RuntimeError):
        CSIClient(siteref='310').get_item_locations('H030166')


# ------------------------------------------------------------------ #
#  get_floor_core_total_qty
# ------------------------------------------------------------------ #
def test_floor_core_qty_non_lot_uses_item_locs(monkeypatch):
    calls = _install_fake(monkeypatch, lot_tracked=False, item_loc_rows=NON_LOT_ROWS)

    qty = CSIClient(siteref='310').get_floor_core_total_qty('H030166')

    # 只算 floor* 且 MrbFlag<>1：FLOOR-Core 1000（RM-NB002 非 floor，FLOOR-X000 是 MrbFlag=1）
    assert qty == 1000.0
    assert 'ue_NAI_SLLotLocs' not in [c['ido'] for c in calls]


def test_floor_core_qty_lot_tracked_unchanged(monkeypatch):
    calls = _install_fake(monkeypatch, lot_tracked=True, lot_rows=LOT_ROWS)

    qty = CSIClient(siteref='310').get_floor_core_total_qty('A080507')

    assert qty == 43.0
    assert 'SLItemLocs' not in [c['ido'] for c in calls]


def test_floor_core_qty_non_lot_no_stock_returns_zero_not_none(monkeypatch):
    """确认无库存 → 0.0（None 专指查询异常，语义必须区分）"""
    _install_fake(monkeypatch, lot_tracked=False, item_loc_rows=[])

    qty = CSIClient(siteref='310').get_floor_core_total_qty('H030166')

    assert qty == 0.0
    assert qty is not None


def test_floor_core_qty_non_lot_error_returns_none(monkeypatch):
    _install_fake(monkeypatch, lot_tracked=False, item_loc_raise=True)

    assert CSIClient(siteref='310').get_floor_core_total_qty('H030166') is None


def test_floor_core_qty_unknown_tracked_double_probe(monkeypatch):
    """LotTracked 未知（SLItems 查询失败）→ 双探 SLItemLocs，返回真实值"""
    calls = _install_fake(monkeypatch, lot_tracked=None, lot_rows=[], item_loc_rows=NON_LOT_ROWS)

    qty = CSIClient(siteref='310').get_floor_core_total_qty('H030166')

    assert qty == 1000.0
    assert [c['ido'] for c in calls].count('SLItemLocs') == 1


def test_floor_core_qty_unknown_tracked_lot_rows_win(monkeypatch):
    """LotTracked 未知但批次表有行（真 lot 物料）→ 用批次表，不再双探"""
    calls = _install_fake(monkeypatch, lot_tracked=None, lot_rows=LOT_ROWS)

    qty = CSIClient(siteref='310').get_floor_core_total_qty('A080507')

    assert qty == 43.0
    assert 'SLItemLocs' not in [c['ido'] for c in calls]


def test_floor_core_qty_empty_item_returns_none(monkeypatch):
    _install_fake(monkeypatch, lot_tracked=False)
    assert CSIClient(siteref='310').get_floor_core_total_qty('  ') is None


# ------------------------------------------------------------------ #
#  is_lot_tracked 直接抛异常（不只是返回 None）也必须走双探
# ------------------------------------------------------------------ #
def _raise_tracked(self, item):
    raise RuntimeError('mock: SLItems 查询失败')


def test_floor_core_qty_tracked_check_raises_double_probe(monkeypatch):
    _install_fake(monkeypatch, lot_tracked=False)
    monkeypatch.setattr(CSIClient, 'is_lot_tracked', _raise_tracked)
    monkeypatch.setattr(CSIClient, '_get_ido', _fake_for_double_probe)

    qty = CSIClient(siteref='310').get_floor_core_total_qty('H030166')

    assert qty == 1000.0      # 双探 SLItemLocs 拿到真实值，而不是 None/0


def test_item_locations_tracked_check_raises_double_probe(monkeypatch):
    _install_fake(monkeypatch, lot_tracked=False)
    monkeypatch.setattr(CSIClient, 'is_lot_tracked', _raise_tracked)
    monkeypatch.setattr(CSIClient, '_get_ido', _fake_for_double_probe)

    data = CSIClient(siteref='310').get_item_locations('H030166')

    assert data['total_qty'] == 1734.0
    assert all(x['lots'] == [] for x in data['locations'])


def _fake_for_double_probe(self, ido_name, properties=None, filter_str=None,
                           retry_on_timeout=True):
    """批次表返回空（非 lot 物料本就没有批次行），物料表返回固定行"""
    if ido_name == 'ue_NAI_SLLotLocs':
        return []
    if ido_name == 'SLItemLocs':
        return [dict(r) for r in NON_LOT_ROWS]
    return []
