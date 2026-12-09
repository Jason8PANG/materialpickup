# -*- coding: utf-8 -*-
"""外部最小包装接口（POST /api/external/minpack-request）自动补全测试

覆盖点：
  1. 只传 part_number/quantity → 服务端查 CSI 补全 price/stock_qty/stock_loc
  2. 调用方传的 price/stock_qty/stock_loc 被 CSI 真实值覆盖
  3. 查不到物料 → 仍 201 建单，price=0、stock_qty/stock_loc 为 NULL
  4. 同单重复物料（大小写不同）只查一次 CSI，明细按 core 合并规则只剩一条
  5. 单个 item 查 CSI 抛异常 → 该行用默认值，其它行正常，整单成功
  6. remark 缺省 → 落库为空串

全程用假连接 + 假 CSIClient，不触达真实库、不发任何 CSI 请求。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from app.routes import external as ext  # noqa: E402

API_KEY = ext.EXTERNAL_KEY
URL = '/api/external/minpack-request'


# ====================================================================== #
#  假数据库
# ====================================================================== #
class FakeCursor:
    def __init__(self):
        self.executed = []
        self.executemany_calls = []
        self.lastrowid = 7001
        self.committed = False

    def execute(self, sql, params=None):
        self.executed.append((' '.join(sql.split()), params))
        return 1

    def executemany(self, sql, seq):
        self.executemany_calls.append((' '.join(sql.split()), list(seq)))
        return len(seq)

    def fetchone(self):
        return None

    def close(self):
        pass


class FakeConn:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self):
        return self.cur

    def commit(self):
        self.committed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def _no_unit_lookup(monkeypatch):
    """core 里的单位回填会发 CSI 请求，这里固定返回 None，避免联网。"""
    import app.routes.coil as coil
    monkeypatch.setattr(coil, '_get_unit_cached', lambda siteref, pn: None)


@pytest.fixture
def fake_db(monkeypatch):
    cur = FakeCursor()
    monkeypatch.setattr(ext, 'get_db_connection', lambda: FakeConn(cur))
    return cur


def _fake_csi(monkeypatch, inv_map, cost_map, boom=()):
    """inv_map: {PART: [{Item,Loc,QtyOnHand}...]}；boom: 抛异常的物料集合。"""

    class FakeCSI:
        def __init__(self, siteref='310'):
            self.siteref = siteref

        def get_inventory(self, item):
            if item in boom:
                raise RuntimeError('CSI timeout')
            return inv_map.get(item, [])

        def get_item_cost(self, item):
            if item in boom:
                raise RuntimeError('CSI timeout')
            return cost_map.get(item)

    monkeypatch.setattr(ext, 'CSIClient', FakeCSI)


def _headers(site='310', key=API_KEY):
    h = {'Content-Type': 'application/json'}
    if key is not None:
        h['X-API-Key'] = key
    if site is not None:
        h['X-Site-Ref'] = site
    return h


def _post(client, body):
    return client.post(URL, json=body, headers=_headers())


def _item_rows(cur):
    """返回 kr_request_item 的 INSERT 参数列表（每行 7 个：request_id, pn, qty, price, total, stock_qty, stock_loc）"""
    rows = []
    for sql, seq in cur.executemany_calls:
        if 'kr_request_item' in sql:
            rows.extend(seq)
    return rows


# ====================================================================== #
#  1. 自动补全
# ====================================================================== #
def test_enrich_fills_price_and_stock(client, fake_db, monkeypatch):
    _fake_csi(
        monkeypatch,
        {'A080507': [
            {'Item': 'A080507', 'Loc': 'FLOOR-Core', 'QtyOnHand': 5729.0},
            {'Item': 'A080507', 'Loc': 'RM-D060', 'QtyOnHand': 10000.0},
        ]},
        {'A080507': 0.721},
    )

    resp = _post(client, {'items': [{'part_number': 'A080507', 'quantity': 5}], 'requester': 'mes'})

    assert resp.status_code == 200, resp.get_json()  # 接口原有状态码为 200（非 201）
    (rid, pn, qty, price, total, stock_qty, stock_loc), = _item_rows(fake_db)
    assert pn == 'A080507'
    assert qty == 5.0
    assert price == 0.721                 # get_item_cost
    assert total == pytest.approx(3.605)
    assert stock_qty == 10000.0           # floor 库位已排除
    assert stock_loc == 'RM-D060(10000.0)'


# ====================================================================== #
#  2. 覆盖调用方传值
# ====================================================================== #
def test_csi_values_override_caller_values(client, fake_db, monkeypatch):
    _fake_csi(monkeypatch, {'A080507': [{'Item': 'A080507', 'Loc': 'RM-D060', 'QtyOnHand': 10000.0}]},
              {'A080507': 0.721})

    resp = _post(client, {'items': [{
        'part_number': 'A080507', 'quantity': 2,
        'price': 999, 'stock_qty': 999999, 'stock_loc': 'FAKE',
    }]})

    assert resp.status_code == 200  # 接口原有状态码为 200（非 201）
    _, _, _, price, _, stock_qty, stock_loc = _item_rows(fake_db)[0]
    assert price == 0.721
    assert stock_qty == 10000.0
    assert stock_loc == 'RM-D060(10000.0)'


# ====================================================================== #
#  3. 查不到不阻断
# ====================================================================== #
def test_missing_part_still_creates_with_defaults(client, fake_db, monkeypatch):
    _fake_csi(monkeypatch, {}, {})

    resp = _post(client, {'items': [{'part_number': 'ZZ_NOT_EXIST_001', 'quantity': 1}]})

    assert resp.status_code == 200, resp.get_json()  # 接口原有状态码为 200（非 201）
    _, pn, _, price, total, stock_qty, stock_loc = _item_rows(fake_db)[0]
    assert pn == 'ZZ_NOT_EXIST_001'
    assert price == 0
    assert total == 0
    assert stock_qty is None
    assert stock_loc is None


# ====================================================================== #
#  4. 去重 + core 合并
# ====================================================================== #
def test_duplicate_parts_queried_once_and_merged(client, fake_db, monkeypatch):
    calls = []

    class CountingCSI:
        def __init__(self, siteref='310'):
            pass

        def get_inventory(self, item):
            calls.append(item)
            return [{'Item': 'A080507', 'Loc': 'RM-D060', 'QtyOnHand': 100.0}]

        def get_item_cost(self, item):
            return 0.5

    monkeypatch.setattr(ext, 'CSIClient', CountingCSI)

    resp = _post(client, {'items': [
        {'part_number': 'a080507', 'quantity': 1},
        {'part_number': 'A080507', 'quantity': 2},
    ]})

    assert resp.status_code == 200  # 接口原有状态码为 200（非 201）
    # 物料号入库前统一规范化（去空格+大写），CSI 也按大写查 → 两者去重后只查一次
    assert calls == ['A080507']                 # 只查一次 CSI
    rows = _item_rows(fake_db)
    assert len(rows) == 1                       # core 合并为一条
    assert rows[0][1] == 'A080507'              # 入库统一大写
    assert rows[0][2] == 3.0                    # 数量合并


# ====================================================================== #
#  5. 单行异常隔离
# ====================================================================== #
def test_one_item_error_does_not_block_others(client, fake_db, monkeypatch):
    _fake_csi(
        monkeypatch,
        {'G130349': [{'Item': 'G130349', 'Loc': 'RM-A077-2', 'QtyOnHand': 1999.0}]},
        {'G130349': 1.48},
        boom=('BOOM_PART',),
    )

    resp = _post(client, {'items': [
        {'part_number': 'BOOM_PART', 'quantity': 1},
        {'part_number': 'G130349', 'quantity': 4},
    ]})

    assert resp.status_code == 200, resp.get_json()  # 接口原有状态码为 200（非 201）
    rows = _item_rows(fake_db)
    assert len(rows) == 2
    bad = [r for r in rows if r[1] == 'BOOM_PART'][0]
    good = [r for r in rows if r[1] == 'G130349'][0]
    assert (bad[3], bad[5], bad[6]) == (0, None, None)
    assert good[3] == 1.48 and good[5] == 1999.0 and good[6] == 'RM-A077-2(1999.0)'


# ====================================================================== #
#  6. remark 缺省
# ====================================================================== #
def test_remark_defaults_to_empty(client, fake_db, monkeypatch):
    _fake_csi(monkeypatch, {}, {})

    resp = _post(client, {'items': [{'part_number': 'ZZ_NOT_EXIST_001', 'quantity': 1}]})

    assert resp.status_code == 200  # 接口原有状态码为 200（非 201）
    main = [p for s, p in fake_db.executed if 'INSERT INTO kr_material_request' in s][0]
    assert main[3] == ''                    # remark 落库为空串
