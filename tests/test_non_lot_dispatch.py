# -*- coding: utf-8 -*-
"""非 lot 跟踪物料「实际发放」维护 + 完成备料生成 sl-qty-move 单测。

覆盖点：
  1. POST /non-lot-dispatch 保存成功（lot_no=NULL 行写入 kr_request_item_lot）
  2. 已存在则更新（upsert 不新增第二行）
  3. lot 跟踪物料调用 → 400 提示走批次维护
  4. LotTracked 未知（CSI 失败）→ 400
  5. 发放数量 > 该库位可用库存 → 400；floor 库位库存不计入可用量
  6. floor / 非净值库位 → 400；A/B 物料 → 400；缺库位/数量非法 → 400
  7. GET /non-lot-dispatch 返回 lot_tracked=False + 已保存 loc/qty
  8. 详情接口 GET /api/requests/<id> 的 items 带出 kr_request_item_lot（lot_no=None 可区分）
  9. _lot_rows / enqueue_qty_move：lot_no=NULL 的行生成 sl-qty-move
     （lot=NULL, from_location=所选库位, to_location=Floor-Core, quantity=发放数量）
 10. csi_sync_worker._build_payload 对 qty-move + lot=None 正常组装
"""
import os
import sys
from contextlib import contextmanager

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import Config  # noqa: E402
from app.services import csi_interface as ci  # noqa: E402


# ====================================================================== #
#  路由端测试替身：内存 kr_request_item_lot / kr_operation_log
# ====================================================================== #
class FakeDispatchCursor:
    def __init__(self, db):
        self.db = db
        self._rows = []
        self._idx = 0
        self.lastrowid = None
        self.rowcount = 0

    def execute(self, sql, params=None):
        s = ' '.join(sql.split())
        low = s.lower()
        params = tuple(params or ())

        if low.startswith('select * from kr_material_request where id = %s'):
            self._rows = [dict(self.db.req)] if params[0] == self.db.req['id'] else []
        elif low.startswith('select id, request_id, part_number, quantity from kr_request_item'):
            item_id, rid = params
            ok = item_id == self.db.item['id'] and rid == self.db.item['request_id']
            self._rows = [dict(self.db.item)] if ok else []
        elif low.startswith('select id from kr_request_item_lot'):
            rid, iid = params
            self._rows = [{'id': l['id']} for l in self.db.lots
                          if l['request_id'] == rid and l['item_id'] == iid
                          and l.get('lot_no') is None]
        elif low.startswith('select id, qty, loc from kr_request_item_lot'):
            rid, iid = params
            self._rows = [{'id': l['id'], 'qty': l['qty'], 'loc': l['loc']}
                          for l in self.db.lots
                          if l['request_id'] == rid and l['item_id'] == iid
                          and l.get('lot_no') is None]
        elif low.startswith('insert into kr_request_item_lot'):
            rid, iid, qty, siteref, loc = params
            new_id = max([l['id'] for l in self.db.lots] or [0]) + 1
            self.db.lots.append({'id': new_id, 'request_id': rid, 'item_id': iid,
                                 'lot_no': None, 'qty': qty, 'siteref': siteref, 'loc': loc})
            self.lastrowid = new_id
            self._rows = [{'id': new_id}]
        elif low.startswith('update kr_request_item_lot set qty'):
            qty, loc, siteref, lid = params
            for l in self.db.lots:
                if l['id'] == lid:
                    l['qty'], l['loc'], l['siteref'] = qty, loc, siteref
            self.rowcount = 1
            self._rows = []
        elif low.startswith('insert into kr_operation_log'):
            self.db.logs.append(params)
            self._rows = []
        else:
            raise AssertionError('未预期的 SQL: ' + sql)
        self._idx = 0
        return self.rowcount

    def fetchone(self):
        if self._idx < len(self._rows):
            row = self._rows[self._idx]
            self._idx += 1
            return row
        return None

    def fetchall(self):
        rows = list(self._rows[self._idx:])
        self._idx = len(self._rows)
        return rows

    def close(self):
        pass


class FakeDispatchDB:
    def __init__(self, req, item, lots=None):
        self.req = req
        self.item = item
        self.lots = list(lots or [])
        self.logs = []
        self.committed = False
        self.rolled_back = False
        self.cursor_obj = FakeDispatchCursor(self)

    def cursor(self):
        return self.cursor_obj

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        pass


REQ = {'id': 3015, 'siteref': '310', 'status': 'prepping', 'request_type': None,
       'is_deleted': 0, 'requester': 'worker1'}
ITEM = {'id': 5001, 'request_id': 3015, 'part_number': 'H000052', 'quantity': 12.0}


@pytest.fixture
def dispatch_db(monkeypatch):
    db = FakeDispatchDB(REQ, ITEM)

    @contextmanager
    def _fake_conn():
        yield db

    monkeypatch.setattr('app.routes.warehouse.get_db_connection', _fake_conn)
    return db


def _patch_csi(monkeypatch, tracked=False, inventory=None):
    inv = inventory if inventory is not None else [
        {'Item': 'H000052', 'Loc': 'RM-P015-1', 'QtyOnHand': 50.0},
        {'Item': 'H000052', 'Loc': 'Floor-Core', 'QtyOnHand': 999.0},
    ]
    monkeypatch.setattr('app.routes.warehouse.CSIClient.is_lot_tracked',
                        lambda self, item: tracked)
    monkeypatch.setattr('app.routes.warehouse.CSIClient.get_inventory',
                        lambda self, item: [dict(x) for x in inv])


URL = '/api/requests/3015/items/5001/non-lot-dispatch'


# ====================================================================== #
#  1/2. 保存成功 / upsert
# ====================================================================== #
def test_save_non_lot_dispatch_success(client, login_as_warehouse, dispatch_db, monkeypatch):
    _patch_csi(monkeypatch, tracked=False)
    resp = client.post(URL, json={'loc': 'RM-P015-1', 'qty': 10})

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['success'] is True
    assert data['data']['loc'] == 'RM-P015-1' and data['data']['qty'] == 10.0
    assert len(dispatch_db.lots) == 1
    row = dispatch_db.lots[0]
    assert row['lot_no'] is None
    assert row['loc'] == 'RM-P015-1' and float(row['qty']) == 10.0
    assert row['siteref'] == '310'
    assert any('NON_LOT_DISPATCH' in str(params) for params in dispatch_db.logs)
    assert dispatch_db.committed is True


def test_save_upserts_existing_non_lot_row(client, login_as_warehouse, dispatch_db, monkeypatch):
    dispatch_db.lots.append({'id': 9, 'request_id': 3015, 'item_id': 5001, 'lot_no': None,
                             'qty': 5.0, 'siteref': '310', 'loc': 'RM-OLD'})
    _patch_csi(monkeypatch, tracked=False)
    resp = client.post(URL, json={'loc': 'RM-P015-1', 'qty': 8})

    assert resp.status_code == 200
    assert len(dispatch_db.lots) == 1          # 不新增第二行
    assert dispatch_db.lots[0]['id'] == 9
    assert dispatch_db.lots[0]['loc'] == 'RM-P015-1'
    assert float(dispatch_db.lots[0]['qty']) == 8.0


# ====================================================================== #
#  3/4/5/6. 校验分支
# ====================================================================== #
def test_lot_tracked_material_rejected(client, login_as_warehouse, dispatch_db, monkeypatch):
    _patch_csi(monkeypatch, tracked=True)
    resp = client.post(URL, json={'loc': 'RM-P015-1', 'qty': 10})
    assert resp.status_code == 400
    msg = resp.get_json()['message']
    assert '批次' in msg and '批次维护' in msg
    assert dispatch_db.lots == []


def test_unknown_tracked_rejected(client, login_as_warehouse, dispatch_db, monkeypatch):
    _patch_csi(monkeypatch, tracked=None)
    resp = client.post(URL, json={'loc': 'RM-P015-1', 'qty': 10})
    assert resp.status_code == 400
    assert '无法确认' in resp.get_json()['message']


def test_qty_over_stock_rejected(client, login_as_warehouse, dispatch_db, monkeypatch):
    _patch_csi(monkeypatch, tracked=False)
    resp = client.post(URL, json={'loc': 'RM-P015-1', 'qty': 50.0001})
    assert resp.status_code == 400
    msg = resp.get_json()['message']
    assert '超过' in msg and '50' in msg
    assert dispatch_db.lots == []


def test_floor_stock_not_counted(client, login_as_warehouse, dispatch_db, monkeypatch):
    # 只有 Floor-Core 有库存 → 仓库库位可用量为 0
    _patch_csi(monkeypatch, tracked=False, inventory=[
        {'Item': 'H000052', 'Loc': 'Floor-Core', 'QtyOnHand': 999.0},
    ])
    resp = client.post(URL, json={'loc': 'RM-P015-1', 'qty': 1})
    assert resp.status_code == 400
    assert '无可用库存' in resp.get_json()['message']


def test_floor_loc_rejected(client, login_as_warehouse, dispatch_db, monkeypatch):
    _patch_csi(monkeypatch, tracked=False)
    resp = client.post(URL, json={'loc': 'Floor-Core', 'qty': 1})
    assert resp.status_code == 400
    assert '不可作为发放源库位' in resp.get_json()['message']


def test_ab_part_rejected(client, login_as_warehouse, dispatch_db, monkeypatch):
    from app.config import Config
    monkeypatch.setattr(Config, 'COIL_MANAGEMENT_SITES', ('310', '410'), raising=False)   # 310 启用卷标管理
    dispatch_db.item = {'id': 5001, 'request_id': 3015, 'part_number': 'A12345', 'quantity': 12.0}
    _patch_csi(monkeypatch, tracked=False)
    resp = client.post(URL, json={'loc': 'RM-P015-1', 'qty': 1})
    assert resp.status_code == 400
    assert '卷标' in resp.get_json()['message']


@pytest.mark.parametrize('payload', [
    {'qty': 5},
    {'loc': '  ', 'qty': 5},
    {'loc': 'RM-P015-1'},
    {'loc': 'RM-P015-1', 'qty': 0},
    {'loc': 'RM-P015-1', 'qty': -1},
    {'loc': 'RM-P015-1', 'qty': 'abc'},
])
def test_invalid_payload_rejected(client, login_as_warehouse, dispatch_db, monkeypatch, payload):
    _patch_csi(monkeypatch, tracked=False)
    resp = client.post(URL, json=payload)
    assert resp.status_code == 400
    assert dispatch_db.lots == []


# ====================================================================== #
#  7. GET 返回 lot_tracked + 已保存数据
# ====================================================================== #
def test_get_non_lot_dispatch(client, login_as_warehouse, dispatch_db, monkeypatch):
    dispatch_db.lots.append({'id': 3, 'request_id': 3015, 'item_id': 5001, 'lot_no': None,
                             'qty': 10.0, 'siteref': '310', 'loc': 'RM-P015-1'})
    _patch_csi(monkeypatch, tracked=False)
    resp = client.get(URL)
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['lot_tracked'] is False
    assert data['data'] == {'id': 3, 'loc': 'RM-P015-1', 'qty': 10.0}


# ====================================================================== #
#  8. 详情接口带出 kr_request_item_lot（lot_no=None）
# ====================================================================== #
class DetailCursor:
    def __init__(self):
        self._rows = []
        self._idx = 0

    def execute(self, sql, params=None):
        low = ' '.join(sql.split()).lower()
        if low.startswith('select * from kr_material_request'):
            self._rows = [dict(REQ, request_type=None, reason_code=None)]
        elif low.startswith('select * from kr_request_item where request_id'):
            self._rows = [dict(ITEM, unit='M', job_order='WO-1', price=None,
                               total_amount=None, stock_qty=None, stock_loc=None,
                               replenish_reason=None, short_reason=None, reason_code=None)]
        elif low.startswith('select item_id, sum(coil_length)'):
            self._rows = []
        elif low.startswith('select item_id, sum(qty)'):
            self._rows = [{'item_id': 5001, 'total': 10.0}]
        elif low.startswith('select id, item_id, lot_no, qty, loc from kr_request_item_lot'):
            self._rows = [{'id': 3, 'item_id': 5001, 'lot_no': None, 'qty': 10.0, 'loc': 'RM-P015-1'}]
        elif low.startswith('select * from kr_operation_log'):
            self._rows = []
        else:
            self._rows = []
        self._idx = 0

    def fetchone(self):
        if self._idx < len(self._rows):
            row = self._rows[self._idx]
            self._idx += 1
            return row
        return None

    def fetchall(self):
        rows = list(self._rows[self._idx:])
        self._idx = len(self._rows)
        return rows

    def close(self):
        pass


def test_detail_api_includes_lots_with_null_lot_no(client, login_as_requester, monkeypatch):
    cur = DetailCursor()

    class _DB:
        def cursor(self):
            return cur

        def close(self):
            pass

    @contextmanager
    def _conn():
        yield _DB()

    monkeypatch.setattr('app.routes.request_bp.get_db_connection', _conn)
    resp = client.get('/api/requests/3015')
    assert resp.status_code == 200
    item = resp.get_json()['request']['items'][0]
    assert item['actual_qty'] == 10.0
    assert item['lots'] == [{'id': 3, 'lot_no': None, 'qty': 10.0, 'loc': 'RM-P015-1'}]


# ====================================================================== #
#  9. 完成备料入队：lot_no=NULL 行 → sl-qty-move（lot=NULL）
# ====================================================================== #
class EnqueueFakeCursor:
    def __init__(self, items, lots, max_seq=0):
        self.items = [dict(i) for i in items]
        self.lots = {int(k): [dict(v) for v in val] for k, val in lots.items()}
        self.max_seq = max_seq
        self.inserts = []
        self._rows = []

    def execute(self, sql, params=None):
        s = ' '.join(sql.split()).lower()
        params = params or ()
        if s.startswith('select id, part_number, unit, job_order from kr_request_item'):
            self._rows = [dict(i) for i in self.items]
        elif s.startswith('select id, lot_no, qty, loc from kr_request_item_lot'):
            self._rows = [dict(v) for v in self.lots.get(int(params[1]), [])]
        elif 'coalesce(max(line_seq)' in s:
            self._rows = [{'max_seq': self.max_seq}]
        elif s.startswith('select coil_id, lot_id from kr_csi_interface'):
            self._rows = []
        elif s.startswith('insert into kr_csi_interface'):
            cols = [c.strip().strip('`') for c in sql.split('(', 1)[1].split(')', 1)[0].split(',')]
            literal = {'direction': 'F', 'is_sync': 0, 'status': 'PENDING', 'retry_count': 0}
            rest = list(params)
            rec = {c: rest.pop(0) for c in cols if c not in literal}
            assert not rest
            rec.update(literal)
            self.inserts.append(rec)
            self._rows = []
        else:
            raise AssertionError('未预期的 SQL: ' + sql)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


def test_enqueue_qty_move_generates_for_null_lot():
    cursor = EnqueueFakeCursor(
        items=[{'id': 5001, 'part_number': 'H000052', 'unit': 'M', 'job_order': None}],
        lots={5001: [{'id': 77, 'lot_no': None, 'qty': 10, 'loc': 'RM-P015-1'}]},
    )
    inserted = ci.enqueue_qty_move(cursor, {'id': 3015, 'siteref': '410'}, 'warehouse1')

    assert inserted == 1
    row = cursor.inserts[0]
    assert row['api_name'] == 'sl-qty-move'
    assert row['lot'] is None
    assert row['lot_id'] == 77 and row['coil_id'] is None
    assert row['item'] == 'H000052'
    assert float(row['quantity']) == 10.0
    assert row['um'] == 'M'
    assert row['from_location'] == 'RM-P015-1'
    assert row['to_location'] == Config.CSI_TO_LOCATION
    assert row['warehouse'] == Config.CSI_WAREHOUSE_MAP['410']
    assert row['traceid'].startswith('MP3015-L77-')
    assert row['documentnumber'] == 'MP301501'


def test_lot_rows_still_handles_lot_and_skips_missing_id():
    cursor = EnqueueFakeCursor(
        items=[{'id': 5002, 'part_number': 'D041636', 'unit': 'EA', 'job_order': None}],
        lots={5002: [
            {'id': None, 'lot_no': 'LOT-X', 'qty': 1, 'loc': 'RM-A'},
            {'id': 90, 'lot_no': 'LOT-Y', 'qty': 2, 'loc': 'RM-B'},
        ]},
    )
    inserted = ci.enqueue_qty_move(cursor, {'id': 3016, 'siteref': '410'}, 'warehouse1')
    assert inserted == 1
    assert cursor.inserts[0]['lot'] == 'LOT-Y' and cursor.inserts[0]['lot_id'] == 90


# ====================================================================== #
# 10. 同步器 payload：qty-move + lot=None
# ====================================================================== #
def test_sync_worker_build_payload_qty_move_null_lot():
    from app.csi_sync_worker import _build_payload
    row = {
        'api_name': 'sl-qty-move', 'traceid': 'MP3015-L77-abc', 'siteRef': 410,
        'documentnumber': 'MP301501', 'item': 'H000052', 'quantity': 10,
        'warehouse': 'M1M1', 'from_location': 'RM-P015-1', 'to_location': 'Floor-Core',
        'lot': None, 'reasoncode': Config.CSI_REASON_CODE,
    }
    body = _build_payload(row)
    assert body['lot'] == ''
    assert body['fromLocation'] == 'RM-P015-1'
    assert body['toLocation'] == 'Floor-Core'
    assert body['quantity'] == 10
    assert body['documentNumber'] == 'MP301501'
