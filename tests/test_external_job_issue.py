# -*- coding: utf-8 -*-
"""外部工单发料 API（POST /api/external/job-issue）测试

新口径（按 Floor-Core 批次自动分配）覆盖点：
  1. 正常提交 → 201，按 Floor-Core 批次拆分多行，字段映射正确
     （api_name/siteRef/job/warehouse/to_location/documentnumber/um/createby/batch_id/line_seq）
  2. documentNumber 为空 → 取 job[:12]（10 位不截断 / 14 位截断到 12）；
     13 位 → 400
  3. 鉴权与站点：缺 X-API-Key → 401；X-Site-Ref=999 → 400
  4. quantity 非法（0 / -1 / 非数字）→ 400
  5. 调用方传的 lot 一律忽略（批次由分配决定）
  6. 多批次分配：按 CreateDate 升序分段，数量合计 = 申请量，line_seq 递增
  7. 缺口：超出 Floor-Core 总量 → 可提交部分 + 1 条 lot=NULL 缺口行
  8. 5 分钟防重窗口：同 job+item 已有 allocated/partial/succeeded 批次 → duplicated
  9. 非批号跟踪物料 → lot=NULL 单行（现状不变）；跟踪状态未知 → 单行沿用调用方 lot
 10. CSI 批次查询失败 → 503，不入队、不占防重窗口

写入路径用假连接注入（不触达真实库、不发任何 CSI 请求）；
真实库校验用例在数据库不可达时自动 skip。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pymysql  # noqa: E402

from app.config import Config  # noqa: E402
from app.routes import external as ext  # noqa: E402
from app.services import csi_service  # noqa: E402
from app.services import job_issue_alloc as alloc  # noqa: E402

_REAL_CONNECT = pymysql.connect
API_KEY = ext.EXTERNAL_KEY
URL = '/api/external/job-issue'

BODY = {
    'job': 'J000029867',
    'item': 'B052552',
    'lot': 'CALLER-LOT-IGNORED',      # 规则 1：一律忽略
    'quantity': 68,
    'unit': 'EA',
    'submitter': 'wang.wu',
    'documentNumber': 'JOB00001',
}

# Floor-Core 批次样本：LOT-A（早）40 + LOT-B（晚）50（另有一条非 floor 库位，必须被过滤）
FLOOR_LOTS = [
    {'lot': 'LOT-B', 'loc': 'Floor-Core', 'qty_on_hand': 50.0,
     'create_date': '2025-04-01 08:00:00', 'whse': 'C1'},
    {'lot': 'LOT-A', 'loc': 'Floor-Core', 'qty_on_hand': 40.0,
     'create_date': '2025-03-01 08:00:00', 'whse': 'C1'},
    {'lot': 'LOT-A', 'loc': 'FLOOR-A2', 'qty_on_hand': 10.0,
     'create_date': '2025-03-01 08:00:00', 'whse': 'C1'},
    {'lot': 'WH-LOT', 'loc': 'A-01-01', 'qty_on_hand': 999.0,
     'create_date': '2025-01-01 08:00:00', 'whse': 'C1'},
]


# ====================================================================== #
#  假数据库（记录 SQL/参数，可模拟已有批次）
# ====================================================================== #
class FakeCursor:
    def __init__(self, existing_batch=None, batch_id=5001, first_line_id=9000):
        self.existing_batch = existing_batch
        self.executed = []
        self.lastrowid = None
        self._one = None
        self.committed = False
        self._batch_id = batch_id
        self._next_line_id = first_line_id

    def execute(self, sql, params=None):
        s = ' '.join(sql.split())
        self.executed.append((s, params))
        up = s.upper()
        if up.startswith('SELECT') and 'KR_JOB_ISSUE_BATCH' in up:
            self._one = {'id': self.existing_batch} if self.existing_batch else None
            return 1
        if up.startswith('INSERT INTO KR_JOB_ISSUE_BATCH'):
            self.lastrowid = self._batch_id
            return 1
        if up.startswith('INSERT INTO KR_CSI_INTERFACE'):
            self._next_line_id += 1
            self.lastrowid = self._next_line_id
            return 1
        self._one = None
        return 1

    def fetchone(self):
        return self._one

    def close(self):
        pass


class FakeConn:
    def __init__(self, cursor):
        self.cur = cursor
        self.committed = False
        self.rolled_back = False

    def cursor(self):
        return self.cur

    def commit(self):
        self.committed = True
        self.cur.committed = True

    def rollback(self):
        self.rolled_back = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def fake_db(monkeypatch):
    cursor = FakeCursor()

    def _use(existing_batch=None, **kwargs):
        c = FakeCursor(existing_batch, **kwargs)
        monkeypatch.setattr(ext, 'get_db_connection', lambda: FakeConn(c))
        return c

    return _use


@pytest.fixture(autouse=True)
def _stub_lot_tracked(monkeypatch):
    """默认按「批号跟踪」处理；非跟踪/未知的用例自行覆盖"""
    csi_service._clear_lot_tracked_cache()
    monkeypatch.setattr(csi_service.CSIClient, 'is_lot_tracked', lambda self, item: True)
    yield
    csi_service._clear_lot_tracked_cache()


@pytest.fixture(autouse=True)
def _stub_job_matl(monkeypatch):
    """默认物料都在工单 BOM 中；非 BOM / 查询异常的用例自行覆盖"""
    csi_service._clear_job_matl_cache()
    monkeypatch.setattr(csi_service.CSIClient, 'is_job_matl',
                        lambda self, job, suffix, item: True)
    yield
    csi_service._clear_job_matl_cache()


@pytest.fixture(autouse=True)
def _stub_floor_core_total(monkeypatch):
    """默认 Floor-Core 总可用量充足；方案A（不足即拒）的用例自行覆盖"""
    monkeypatch.setattr(csi_service.CSIClient, 'get_floor_core_total_qty',
                        lambda self, item: 999999.0)


@pytest.fixture(autouse=True)
def _stub_floor_lots(monkeypatch):
    """默认 Floor-Core 有 LOT-A(40+10) / LOT-B(50) 两批；返回 None 的用例自行覆盖"""
    monkeypatch.setattr(csi_service.CSIClient, 'get_item_lots_strict',
                        lambda self, item, exclude_floor=False: list(FLOOR_LOTS))


def _headers(site='310', key=API_KEY):
    h = {'Content-Type': 'application/json'}
    if key is not None:
        h['X-API-Key'] = key
    if site is not None:
        h['X-Site-Ref'] = site
    return h


def _post(client, body=None, site='310', key=API_KEY):
    return client.post(URL, json=BODY if body is None else body, headers=_headers(site, key))


def _batch_insert(cur):
    rows = [(s, p) for s, p in cur.executed if s.upper().startswith('INSERT INTO KR_JOB_ISSUE_BATCH')]
    assert len(rows) == 1, f'期望 1 条批次 INSERT，实际 {len(rows)}'
    return rows[0][1]


def _line_inserts(cur):
    return [p for s, p in cur.executed if s.upper().startswith('INSERT INTO KR_CSI_INTERFACE')]


# 行参数下标（与 LINE_INSERT_SQL 的列顺序一一对应）
L_LOT, L_QTY, L_DOC, L_SEQ, L_BATCH, L_ERR = 3, 4, 9, 10, 14, 15
L_TO_LOC = 8          # to_location：取该 lot 的实际库位（不再写死 Floor-Core）


# ====================================================================== #
#  1/2. 正常提交（多批次分配）与 documentNumber 规则
# ====================================================================== #
class TestCreate:
    def test_create_success_maps_all_columns(self, client, fake_db):
        cur = fake_db()
        resp = _post(client)

        assert resp.status_code == 201, resp.get_json()
        body = resp.get_json()
        assert body['success'] is True
        assert body['id'] == 9001                 # 第一条行的 id
        assert body['batch_id'] == 5001
        assert body['documentnumber'] == 'JOB00001'
        assert body['requested_qty'] == 68
        assert body['allocated_qty'] == 68
        assert body['shortage_qty'] == 0
        assert body['line_count'] == 3            # LOT-A 按库位拆 2 段 + LOT-B 1 段
        assert body['message'] == '已入队'

        # 批次头
        bp = _batch_insert(cur)
        assert bp[0] == '310'                     # siteref
        assert bp[1] == 'JOB00001'                # documentnumber = 工单号
        assert bp[2] == 'J000029867'              # job
        assert bp[3] == 'B052552'                 # item
        assert float(bp[4]) == 68                 # requested_qty
        assert float(bp[5]) == 68                 # allocated_qty（按库位拆分后合计不变）
        assert float(bp[6]) == 0                  # shortage_qty
        assert bp[7] == 3                         # line_count（按库位再拆一层）
        assert bp[8] == alloc.STATUS_ALLOCATED
        assert bp[9] == 'wang.wu'                 # createby = submitter

        # 三条接口行：LOT-A 50 → Floor-Core 40 + FLOOR-A2 10（同一 lot 两个库位按库位拆分），
        # LOT-B 18（CreateDate 升序先扣 LOT-A），documentnumber 相同；to_location 取实际库位
        lines = _line_inserts(cur)
        assert len(lines) == 3
        assert [(p[L_LOT], p[L_QTY], p[L_TO_LOC]) for p in lines] == [
            ('LOT-A', 40, 'Floor-Core'), ('LOT-A', 10, 'FLOOR-A2'), ('LOT-B', 18, 'Floor-Core'),
        ]
        assert sum(p[L_QTY] for p in lines) == 68
        assert [p[L_SEQ] for p in lines] == [1, 2, 3]
        assert all(p[L_BATCH] == 5001 for p in lines)
        assert all(p[L_DOC] == 'JOB00001' for p in lines)
        assert all(p[5] == 'EA' for p in lines)          # um
        assert all(p[7] == 'C1M1' for p in lines)        # warehouse（310 映射）
        assert all(p[13] == 'wang.wu' for p in lines)    # createby
        assert all(p[L_ERR] is None for p in lines)
        assert cur.committed is True

    def test_to_location_uses_actual_csi_location(self, client, fake_db, monkeypatch):
        """to_location 取 CSI 实际库位（不是写死的 Floor-Core）；缺口行回落默认库位"""
        monkeypatch.setattr(csi_service.CSIClient, 'get_item_lots_strict',
                            lambda self, item, exclude_floor=False: [
                                {'lot': 'RM-LOT', 'loc': 'RM-A012-2-003', 'qty_on_hand': 20.0,
                                 'create_date': '2025-01-01 08:00:00'},
                                {'lot': 'FL-LOT', 'loc': 'Floor-Core', 'qty_on_hand': 5.0,
                                 'create_date': '2025-02-01 08:00:00'},
                            ])
        cur = fake_db()
        resp = _post(client, dict(BODY, quantity=10))

        assert resp.status_code == 201, resp.get_json()
        lines = _line_inserts(cur)
        # 分配口径仍只统计 floor：10 全需求 → FL-LOT 5（实际库位 Floor-Core）+ 缺口 5
        assert [(p[L_LOT], p[L_QTY], p[L_TO_LOC]) for p in lines] == [
            ('FL-LOT', 5, 'Floor-Core'), (None, 5, Config.CSI_TO_LOCATION),
        ]

    def test_same_lot_multiple_warehouse_locations_split(self, client, fake_db, monkeypatch):
        """同一批次分散在多个库位 → 按库位拆分，to_location 各写各的实际库位"""
        monkeypatch.setattr(csi_service.CSIClient, 'get_item_lots_strict',
                            lambda self, item, exclude_floor=False: [
                                {'lot': 'L-1', 'loc': ' FLOOR-B1 ', 'qty_on_hand': 4.0,
                                 'create_date': '2025-01-01 08:00:00'},
                                {'lot': 'L-1', 'loc': 'Floor-Core', 'qty_on_hand': 6.0,
                                 'create_date': '2025-01-01 08:00:00'},
                            ])
        cur = fake_db()
        resp = _post(client, dict(BODY, quantity=8))

        assert resp.status_code == 201, resp.get_json()
        lines = _line_inserts(cur)
        # 同一 lot 库存 10（Floor-Core 6 + FLOOR-B1 4）→ 申请 8 按库位拆成 6 + 2
        assert [(p[L_LOT], p[L_QTY], p[L_TO_LOC]) for p in lines] == [
            ('L-1', 6, 'Floor-Core'), ('L-1', 2, 'FLOOR-B1'),
        ]
        assert resp.get_json()['allocated_qty'] == 8
        assert resp.get_json()['shortage_qty'] == 0

    def test_caller_lot_is_ignored(self, client, fake_db):
        """规则 1：调用方传的 lot 一律不采用，全部来自 Floor-Core 批次"""
        cur = fake_db()
        resp = _post(client, dict(BODY, lot='SOME-OTHER-LOT'))
        assert resp.status_code == 201
        lots = [p[L_LOT] for p in _line_inserts(cur)]
        assert 'SOME-OTHER-LOT' not in lots
        # LOT-A 50 按库位拆成 Floor-Core 40 + FLOOR-A2 10
        assert lots == ['LOT-A', 'LOT-A', 'LOT-B']

    def test_site_410_uses_m1m1(self, client, fake_db):
        cur = fake_db()
        resp = _post(client, site='410')

        assert resp.status_code == 201
        assert all(p[7] == 'M1M1' for p in _line_inserts(cur))

    def test_document_number_defaults_to_job_when_empty(self, client, fake_db):
        cur = fake_db()
        body = dict(BODY, job='J123456789', documentNumber='')
        resp = _post(client, body)

        assert resp.status_code == 201
        assert resp.get_json()['documentnumber'] == 'J123456789'
        assert all(p[L_DOC] == 'J123456789' for p in _line_inserts(cur))

    def test_document_number_defaults_to_job_when_missing(self, client, fake_db):
        fake_db()
        body = dict(BODY)
        body.pop('documentNumber')
        resp = _post(client, body)

        assert resp.status_code == 201
        assert resp.get_json()['documentnumber'] == 'J000029867'

    def test_document_number_truncates_long_job_to_12(self, client, fake_db):
        cur = fake_db()
        job = 'J0000298670001'                 # 14 位
        body = dict(BODY, job=job, documentNumber='')
        resp = _post(client, body)

        assert resp.status_code == 201
        assert resp.get_json()['documentnumber'] == job[:12]
        assert all(p[L_DOC] == job[:12] for p in _line_inserts(cur))

    def test_document_number_13_chars_rejected(self, client, fake_db):
        fake_db()
        resp = _post(client, dict(BODY, documentNumber='1234567890123'))

        assert resp.status_code == 400
        assert 'documentNumber 超过 CSI 长度 12' in resp.get_json()['message']


# ====================================================================== #
#  3/4. 鉴权、站点、quantity 校验
# ====================================================================== #
class TestValidation:
    def test_missing_api_key(self, client, fake_db):
        fake_db()
        resp = _post(client, key=None)
        assert resp.status_code == 401
        assert resp.get_json() == {'success': False, 'message': 'API Key 无效'}

    def test_wrong_api_key(self, client, fake_db):
        fake_db()
        assert _post(client, key='wrong-key').status_code == 401

    def test_invalid_site(self, client, fake_db):
        fake_db()
        resp = _post(client, site='999')
        assert resp.status_code == 400
        assert resp.get_json()['success'] is False
        assert 'X-Site-Ref' in resp.get_json()['message']

    def test_missing_site(self, client, fake_db):
        fake_db()
        assert _post(client, site=None).status_code == 400

    @pytest.mark.parametrize('qty', [0, -1, 'abc', None, ''])
    def test_invalid_quantity(self, client, fake_db, qty):
        fake_db()
        resp = _post(client, dict(BODY, quantity=qty))
        assert resp.status_code == 400
        assert 'quantity' in resp.get_json()['message']

    @pytest.mark.parametrize('field', ['job', 'item', 'unit', 'submitter'])
    def test_missing_required_field(self, client, fake_db, field):
        fake_db()
        body = dict(BODY)
        body.pop(field)
        resp = _post(client, body)
        assert resp.status_code == 400
        assert field in resp.get_json()['message']

    def test_lot_is_not_required(self, client, fake_db):
        """lot 不再必填（已忽略）：缺省时照样 201"""
        cur = fake_db()
        body = dict(BODY)
        body.pop('lot')
        resp = _post(client, body)
        assert resp.status_code == 201
        assert len(_line_inserts(cur)) == 3

    def test_lot_absent_message_never_mentions_lot(self, client, fake_db):
        """缺 job 时 message 只报 job，不含 lot"""
        fake_db()
        body = dict(BODY)
        body.pop('job')
        body.pop('lot')
        resp = _post(client, body)

        assert resp.status_code == 400
        msg = resp.get_json()['message']
        assert 'job' in msg and 'lot' not in msg


# ====================================================================== #
#  5/6/7. 批次分配：多批次 / 缺口 / lot 聚合与 floor 过滤
# ====================================================================== #
class TestAllocation:
    def test_split_by_create_date_ascending(self, client, fake_db):
        """LOT-A 合计 40+10=50（两个 floor 库位聚合）、LOT-B 50；申请 60 → 50 + 10"""
        cur = fake_db()
        resp = _post(client, dict(BODY, quantity=60))

        assert resp.status_code == 201
        lines = _line_inserts(cur)
        assert [(p[L_LOT], p[L_QTY], p[L_TO_LOC]) for p in lines] == [
            ('LOT-A', 40, 'Floor-Core'), ('LOT-A', 10, 'FLOOR-A2'), ('LOT-B', 10, 'Floor-Core'),
        ]
        assert resp.get_json()['allocated_qty'] == 60
        assert resp.get_json()['shortage_qty'] == 0
        assert resp.get_json()['line_count'] == 3

    def test_shortage_creates_extra_null_lot_line(self, client, fake_db):
        """申请 130（Floor-Core 仅 50+50=100）→ 2 条批次行 + 1 条 lot=NULL 缺口行"""
        cur = fake_db()
        resp = _post(client, dict(BODY, quantity=130))

        assert resp.status_code == 201
        body = resp.get_json()
        assert body['allocated_qty'] == 100
        assert body['shortage_qty'] == 30
        assert body['line_count'] == 4

        lines = _line_inserts(cur)
        assert len(lines) == 4
        assert [(p[L_LOT], p[L_QTY], p[L_TO_LOC]) for p in lines[:3]] == [
            ('LOT-A', 40, 'Floor-Core'), ('LOT-A', 10, 'FLOOR-A2'), ('LOT-B', 50, 'Floor-Core'),
        ]
        assert lines[3][L_LOT] is None and lines[3][L_QTY] == 30
        assert lines[3][L_SEQ] == 4
        assert lines[3][L_TO_LOC] == Config.CSI_TO_LOCATION   # 缺口行回落默认库位
        assert '缺 30 EA' in lines[3][L_ERR]
        assert '请仓库转移库存后重发' in lines[3][L_ERR]

        bp = _batch_insert(cur)
        assert bp[8] == alloc.STATUS_PARTIAL
        assert float(bp[6]) == 30          # shortage_qty
        assert bp[7] == 4                  # line_count 含缺口行

    def test_nothing_on_floor_all_shortage(self, client, fake_db, monkeypatch):
        """Floor-Core 无批次（非 floor 库位有 999 也不算）→ 单条全缺口行"""
        monkeypatch.setattr(csi_service.CSIClient, 'get_item_lots_strict',
                            lambda self, item, exclude_floor=False:
                            [{'lot': 'WH-LOT', 'loc': 'A-01-01', 'qty_on_hand': 999.0,
                              'create_date': '2025-01-01 08:00:00'}])
        cur = fake_db()
        resp = _post(client, dict(BODY, quantity=68))

        assert resp.status_code == 201
        lines = _line_inserts(cur)
        assert len(lines) == 1
        assert lines[0][L_LOT] is None and lines[0][L_QTY] == 68
        assert resp.get_json()['allocated_qty'] == 0
        assert resp.get_json()['shortage_qty'] == 68

    def test_lot_query_failure_returns_503_and_skips_enqueue(self, client, fake_db, monkeypatch):
        """CSI 批次查询失败 → 503，不写批次、不写行（不占 5 分钟窗口）"""
        monkeypatch.setattr(csi_service.CSIClient, 'get_item_lots_strict',
                            lambda self, item, exclude_floor=False: None)
        cur = fake_db()
        resp = _post(client)

        assert resp.status_code == 503
        assert 'CSI 批次库存查询失败' in resp.get_json()['message']
        assert not _line_inserts(cur)
        assert not [s for s, _ in cur.executed
                    if s.upper().startswith('INSERT INTO KR_JOB_ISSUE_BATCH')]

    def test_aggregate_helper_filters_floor_and_sorts(self):
        batches = alloc.aggregate_floor_batches(FLOOR_LOTS)
        assert [(b['lot'], b['qty']) for b in batches] == [('LOT-A', 50.0), ('LOT-B', 50.0)]
        assert all('floor' in loc.lower() for b in batches for loc in b['locs'])

    def test_allocate_stops_at_need(self):
        segs, shortage = alloc.allocate(
            [{'lot': 'A', 'qty': 10}, {'lot': 'B', 'qty': 10}], 4)
        assert segs == [{'lot': 'A', 'quantity': 4}]
        assert shortage == 0


# ====================================================================== #
#  8. 5 分钟防重窗口
# ====================================================================== #
class TestIdempotency:
    def test_recent_batch_returns_duplicated(self, client, fake_db):
        cur = fake_db(existing_batch=777)
        resp = _post(client)

        assert resp.status_code == 200
        body = resp.get_json()
        assert body['success'] is True
        assert body['duplicated'] is True
        assert body['id'] == 777
        assert body['batch_id'] == 777
        assert body['message'] == '5 分钟内已提交过同工单同物料，请勿重复提交'
        assert not _line_inserts(cur)
        # 查窗口的 SQL 覆盖 站点 + job + item + 5 分钟 + 成功入队状态
        select_sql, select_params = cur.executed[0]
        assert 'FROM kr_job_issue_batch' in select_sql
        assert 'INTERVAL %s MINUTE' in select_sql
        assert "status IN (%s, %s, %s)" in select_sql
        assert select_params[:3] == ('310', 'J000029867', 'B052552')
        assert select_params[3] == 5

    def test_window_check_happens_before_allocation(self, client, fake_db, monkeypatch):
        """窗口命中时不查 CSI 库存（省一次远端调用）"""
        calls = []
        monkeypatch.setattr(csi_service.CSIClient, 'get_item_lots_strict',
                            lambda self, item, exclude_floor=False: calls.append(item) or [])
        fake_db(existing_batch=778)
        resp = _post(client)

        assert resp.status_code == 200
        assert resp.get_json()['duplicated'] is True
        assert calls == []

    def test_no_recent_batch_enqueues(self, client, fake_db):
        cur = fake_db(existing_batch=None)
        resp = _post(client)
        assert resp.status_code == 201
        assert 'duplicated' not in resp.get_json()
        assert len(_line_inserts(cur)) == 3


# ====================================================================== #
#  9. 批号跟踪：非跟踪 / 未知
# ====================================================================== #
class TestLotTrackedFilter:
    def test_untracked_item_single_null_lot_line(self, client, fake_db, monkeypatch):
        """LotTracked=0/null → lot=NULL 单行（现状不变），不查 Floor-Core 批次"""
        def _boom(self, item, exclude_floor=False):
            raise AssertionError('非批号跟踪物料不应查 Floor-Core 批次')

        monkeypatch.setattr(csi_service.CSIClient, 'is_lot_tracked', lambda self, item: False)
        monkeypatch.setattr(csi_service.CSIClient, 'get_item_lots_strict', _boom)
        cur = fake_db()
        resp = _post(client)

        assert resp.status_code == 201, resp.get_json()
        lines = _line_inserts(cur)
        assert len(lines) == 1
        assert lines[0][L_LOT] is None
        assert lines[0][L_QTY] == 68
        assert resp.get_json()['line_count'] == 1
        assert resp.get_json()['shortage_qty'] == 0
        assert _batch_insert(cur)[8] == alloc.STATUS_ALLOCATED

    def test_unknown_tracking_keeps_caller_lot(self, client, fake_db, monkeypatch):
        """LotTracked 查询失败（None）→ 单行沿用调用方 lot，绝不擅自清空真实批次"""
        monkeypatch.setattr(csi_service.CSIClient, 'is_lot_tracked', lambda self, item: None)
        cur = fake_db()
        resp = _post(client)

        assert resp.status_code == 201, resp.get_json()
        lines = _line_inserts(cur)
        assert len(lines) == 1
        assert lines[0][L_LOT] == BODY['lot']
        assert lines[0][L_QTY] == 68


# ====================================================================== #
#  真实库（不可达时 skip）：落库字段与 5 分钟窗口
# ====================================================================== #
def _real_conn():
    from pymysql.cursors import DictCursor
    try:
        return _REAL_CONNECT(
            host=Config.MYSQL_HOST, port=Config.MYSQL_PORT,
            user=Config.MYSQL_USER, password=Config.MYSQL_PASSWORD,
            database=Config.MYSQL_DB, charset='utf8mb4',
            cursorclass=DictCursor, connect_timeout=8,
        )
    except Exception as e:
        pytest.skip(f'真实数据库不可用：{e}')


class _RealConnCtx:
    """把真实连接包成 contextmanager（不关闭，用例自己管）"""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        return False


class TestRealDatabase:
    DOC = 'PYTESTJI0001'
    JOB = 'PYTESTJ001'        # 真实库用例专用工单号：避免与生产数据撞 5 分钟窗口

    def _cleanup(self, conn):
        cur = conn.cursor()
        cur.execute("DELETE FROM kr_csi_interface WHERE documentnumber = %s", (self.DOC,))
        cur.execute("DELETE FROM kr_job_issue_batch WHERE documentnumber = %s", (self.DOC,))
        conn.commit()
        cur.close()

    def test_insert_and_duplicate_detected(self, client, monkeypatch):
        conn = _real_conn()
        try:
            self._cleanup(conn)
            monkeypatch.setattr(ext, 'get_db_connection', lambda: _RealConnCtx(conn))

            body = dict(BODY, job=self.JOB, documentNumber=self.DOC)
            r1 = _post(client, body)
            r2 = _post(client, body)

            assert r1.status_code == 201, r1.get_json()
            assert r2.status_code == 200 and r2.get_json()['duplicated'] is True

            cur = conn.cursor()
            cur.execute(
                "SELECT api_name, siteRef, job, warehouse, to_location, documentnumber, um, "
                "       createby, batch_id, line_seq, lot "
                "FROM kr_csi_interface WHERE documentnumber = %s ORDER BY line_seq", (self.DOC,)
            )
            rows = cur.fetchall()
            cur.execute(
                "SELECT requested_qty, allocated_qty, shortage_qty, line_count, status "
                "FROM kr_job_issue_batch WHERE documentnumber = %s", (self.DOC,))
            batch = cur.fetchone()
            cur.close()
            assert len(rows) == 3
            assert all(r['api_name'] == 'sl-job-issue' for r in rows)
            assert all(int(r['siteRef']) == 310 for r in rows)
            assert all(r['warehouse'] == 'C1M1' for r in rows)
            # to_location 取该 lot 的实际库位（LOT-A 在 Floor-Core / FLOOR-A2，LOT-B 在 Floor-Core）
            assert [(r['lot'], r['to_location']) for r in rows] == [
                ('LOT-A', 'Floor-Core'), ('LOT-A', 'FLOOR-A2'), ('LOT-B', 'Floor-Core'),
            ]
            assert all(r['um'] == 'EA' for r in rows)
            assert all(r['createby'] == 'wang.wu' for r in rows)
            assert [r['line_seq'] for r in rows] == [1, 2, 3]
            assert rows[0]['batch_id'] == rows[1]['batch_id'] == rows[2]['batch_id']
            assert float(batch['requested_qty']) == 68
            assert float(batch['allocated_qty']) == 68
            assert float(batch['shortage_qty']) == 0
            assert int(batch['line_count']) == 3
            assert batch['status'] == alloc.STATUS_ALLOCATED
        finally:
            try:
                self._cleanup(conn)
            finally:
                conn.close()

    def test_shortage_line_inserted_with_null_lot(self, client, monkeypatch):
        """超出 Floor-Core 总量 → 缺口行 lot 落库为 NULL"""
        conn = _real_conn()
        doc = 'PYTESTJI0002'
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM kr_csi_interface WHERE documentnumber = %s", (doc,))
            cur.execute("DELETE FROM kr_job_issue_batch WHERE documentnumber = %s", (doc,))
            conn.commit()
            cur.close()
            monkeypatch.setattr(ext, 'get_db_connection', lambda: _RealConnCtx(conn))

            body = dict(BODY, job='PYTESTJ002', documentNumber=doc, quantity=130)
            r1 = _post(client, body)
            assert r1.status_code == 201, r1.get_json()
            assert r1.get_json()['shortage_qty'] == 30

            cur = conn.cursor()
            cur.execute(
                "SELECT lot, quantity, line_seq, errormessage FROM kr_csi_interface "
                "WHERE documentnumber = %s ORDER BY line_seq", (doc,))
            rows = cur.fetchall()
            cur.close()
            assert len(rows) == 4
            assert rows[3]['lot'] is None
            assert float(rows[3]['quantity']) == 30
            assert '缺 30 EA' in (rows[3]['errormessage'] or '')
        finally:
            try:
                cur = conn.cursor()
                cur.execute("DELETE FROM kr_csi_interface WHERE documentnumber = %s", (doc,))
                cur.execute("DELETE FROM kr_job_issue_batch WHERE documentnumber = %s", (doc,))
                conn.commit()
                cur.close()
            finally:
                conn.close()


# ====================================================================== #
# 11. 入队前置校验：物料必须属于该工单 BOM（SLJobMatls）
# ====================================================================== #
class TestBomCheck:
    def test_non_bom_item_rejected_400_and_no_write(self, client, fake_db, monkeypatch):
        """非 BOM 物料 → 400，且不写 kr_csi_interface / kr_job_issue_batch"""
        seen = []

        def _not_bom(self, job, suffix, item):
            seen.append((job, suffix, item))
            return False

        monkeypatch.setattr(csi_service.CSIClient, 'is_job_matl', _not_bom)
        cur = fake_db()
        body = dict(BODY, job='J000005296-0000', item='H031302')

        resp = _post(client, body)

        assert resp.status_code == 400, resp.get_json()
        data = resp.get_json()
        assert data['success'] is False
        assert data['error'] == '物料 H031302 不属于工单 J000005296-0000 的 BOM，拒绝发料'
        # job 后缀按同步器同一套规则拆开
        assert seen == [('J000005296', '0000', 'H031302')]
        # 未触达任何写库语句
        assert cur.executed == []

    def test_bom_item_passes(self, client, fake_db):
        """BOM 物料 → 正常入队 201"""
        cur = fake_db()
        resp = _post(client)
        assert resp.status_code == 201, resp.get_json()
        assert len(_line_inserts(cur)) == 3

    def test_query_error_passes_through_with_warning(self, client, fake_db, monkeypatch, caplog):
        """BOM 查询异常 → 放行（201），并有 warning 留痕"""
        def _boom(self, job, suffix, item):
            raise RuntimeError('IDO down')

        monkeypatch.setattr(csi_service.CSIClient, 'is_job_matl', _boom)
        cur = fake_db()
        with caplog.at_level('WARNING'):
            resp = _post(client)

        assert resp.status_code == 201, resp.get_json()
        assert len(_line_inserts(cur)) == 3
        assert any('BOM 校验异常' in r.message for r in caplog.records)

    def test_unknown_result_passes_through(self, client, fake_db, monkeypatch):
        """is_job_matl 返回 None（查询失败）→ 放行"""
        monkeypatch.setattr(csi_service.CSIClient, 'is_job_matl',
                            lambda self, job, suffix, item: None)
        resp = _post(client)
        assert resp.status_code == 201, resp.get_json()

    def test_check_happens_before_window_and_allocation(self, client, fake_db, monkeypatch):
        """BOM 校验在防重窗口之前：非 BOM 时不查窗口、不查批次库存"""
        def _boom(*a, **kw):
            raise AssertionError('非 BOM 物料不应查窗口/批次')

        monkeypatch.setattr(csi_service.CSIClient, 'is_job_matl',
                            lambda self, job, suffix, item: False)
        monkeypatch.setattr(alloc, 'find_recent_batch', _boom)
        monkeypatch.setattr(csi_service.CSIClient, 'get_item_lots_strict', _boom)
        cur = fake_db()
        resp = _post(client)
        assert resp.status_code == 400, resp.get_json()
        assert cur.executed == []

class TestFloorCoreQtyGate:
    """方案A：外部提交量 >= Floor-Core 可用总量时直接拒绝（含可用为 0）"""

    def test_zero_available_rejected(self, client, fake_db, monkeypatch):
        monkeypatch.setattr(csi_service.CSIClient, 'get_floor_core_total_qty',
                            lambda self, item: 0.0)
        fake_db()
        resp = _post(client, dict(BODY, quantity=68))
        assert resp.status_code == 400
        body = resp.get_json()
        assert 'Floor-Core 可用数量 0 不足' in body['error']
        assert body['floor_core_qty'] == 0.0

    def test_equal_quantity_passes(self, client, fake_db, monkeypatch):
        """刚好等于可用量放行（正好用完是允许的）"""
        monkeypatch.setattr(csi_service.CSIClient, 'get_floor_core_total_qty',
                            lambda self, item: 68.0)
        fake_db()
        assert _post(client, dict(BODY, quantity=68)).status_code == 201

    def test_exceed_by_tiny_amount_rejected(self, client, fake_db, monkeypatch):
        """只要超过哪怕一点点就拒"""
        monkeypatch.setattr(csi_service.CSIClient, 'get_floor_core_total_qty',
                            lambda self, item: 67.999)
        fake_db()
        assert _post(client, dict(BODY, quantity=68)).status_code == 400

    def test_less_than_available_passes(self, client, fake_db, monkeypatch):
        monkeypatch.setattr(csi_service.CSIClient, 'get_floor_core_total_qty',
                            lambda self, item: 100.0)
        fake_db()
        assert _post(client, dict(BODY, quantity=68)).status_code == 201

    def test_query_error_passes_through(self, client, fake_db, monkeypatch):
        def boom(self, item):
            raise RuntimeError('CSI timeout')
        monkeypatch.setattr(csi_service.CSIClient, 'get_floor_core_total_qty', boom)
        fake_db()
        assert _post(client, dict(BODY, quantity=68)).status_code == 201
