# -*- coding: utf-8 -*-
"""job-issue 按 Floor-Core 批次自动分配：同步器侧串行/库存校验 + 批次重发

覆盖点：
  1. 快照聚合：只统计 floor 库位、按 lot 聚合、CreateDate 升序
  2. 提交前库存校验：lot 可用量不足 → 该行失败（errormessage 明确），同组其他行照常成功
  3. 快照在组内逐行扣减（同 lot 两行时第二行看到扣减后的余量）
  4. 串行锁：GET_LOCK 拿不到 → 本轮跳过该组（下一轮再试），不提交
  5. 串行锁：正常拿到 → 锁名 ji:{site}:{item}，处理完释放
  6. 批次重发：删除未成功行 → 实时重查 Floor-Core 重新分配 → 刷新批次头
全程 mock _http_post 与 CSI 客户端，绝不真实过账。
"""
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import csi_sync_worker as w  # noqa: E402
from app.services import job_issue_alloc as alloc  # noqa: E402

SITE = '310'
ITEM = 'B052552'


# ====================================================================== #
#  替身
# ====================================================================== #
class FakeRepo:
    """带命名锁的最小仓储替身（模拟 _Repo.try_lock / release_lock）"""

    def __init__(self, rows, lock_ok=True):
        self.rows = {r['id']: dict(r) for r in rows}
        self.lock_ok = lock_ok
        self.lock_calls = []
        self.release_calls = []
        self.updates = []

    def fetch_candidates(self, limit=None):
        return [dict(r) for r in self.rows.values()
                if r.get('is_sync') == 0
                and r.get('status') in ('PENDING', 'QUEUED', 'SUBMITTING')
                and r.get('last_poll_at') is None][:limit or 20]

    def claim(self, row_id):
        row = self.rows.get(row_id)
        if not row or row.get('is_sync') != 0 \
                or row.get('status') not in ('PENDING', 'QUEUED', 'SUBMITTING'):
            return False
        row['status'] = 'SUBMITTING'
        return True

    def update(self, row_id, **fields):
        self.rows[row_id].update(fields)
        self.updates.append((row_id, dict(fields)))

    def try_lock(self, name, timeout=30):
        self.lock_calls.append((name, timeout))
        return self.lock_ok

    def release_lock(self, name):
        self.release_calls.append(name)


def _row(row_id, lot, qty, **over):
    base = {
        'id': row_id, 'request_id': None, 'item_id': None, 'coil_id': None, 'lot_id': None,
        'api_name': w.API_JOB_ISSUE, 'siteRef': 310, 'item': ITEM, 'lot': lot,
        'quantity': qty, 'um': 'EA', 'job': 'J000029867', 'warehouse': 'C1M1',
        'from_location': None, 'to_location': 'Floor-Core', 'reasoncode': None,
        'account': None, 'unitcode1': None, 'unitcode2': None,
        'documentnumber': 'J000029867', 'line_seq': 1, 'direction': 'F',
        'status': 'PENDING', 'retry_count': 0, 'transient_count': 0,
        'traceid': f'JIJ000029867-{ITEM}-{row_id}', 'is_sync': 0, 'last_poll_at': None,
        'batch_id': 99,
    }
    base.update(over)
    return base


def _ok(ion=None):
    data = {'status': 'SUCCESS'}
    if ion is not None:
        data['ion'] = ion
    return {'success': True, 'data': data}


def _resp(code=200, payload=None):
    r = MagicMock()
    r.status_code = code
    r.text = ''
    r.json.return_value = payload if payload is not None else {}
    return r


def _lots(*pairs):
    """(lot, qty, create_date) → get_item_lots 行（每个 loc 一行，全部 floor）"""
    return [{'lot': lot, 'loc': 'Floor-Core', 'qty_on_hand': qty, 'create_date': cd}
            for lot, qty, cd in pairs]


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    from app.config import Config
    monkeypatch.setattr(Config, 'CSI_SYNC_POLL_INTERVAL', 0)
    monkeypatch.setattr(Config, 'CSI_SYNC_POLL_ATTEMPTS', 1)
    monkeypatch.setattr(Config, 'CSI_SYNC_MAX_RETRY', 3)
    monkeypatch.setattr(Config, 'CSI_SYTELINE_TOKEN', 'slt_test')
    monkeypatch.setattr(Config, 'CSI_ALERT_ENABLED', False)


def _client_stub(lot_rows):
    client = MagicMock()
    client.get_item_lots_strict.return_value = lot_rows
    client.clear_job_matl_backflush.return_value = (True, 'already_zero')
    return client


def _run(repo):
    return w.run_once(repo=repo, sleep_func=lambda s: None)


# ====================================================================== #
#  1. 快照聚合 / 纯函数
# ====================================================================== #
class TestSnapshot:
    def test_aggregate_filters_floor_and_sums_same_lot(self):
        rows = [
            {'lot': 'A', 'loc': 'Floor-Core', 'qty_on_hand': 4, 'create_date': '2025-02-01'},
            {'lot': 'A', 'loc': 'FLOOR-X', 'qty_on_hand': 6, 'create_date': '2025-02-05'},
            {'lot': 'B', 'loc': 'WH-01', 'qty_on_hand': 100, 'create_date': '2025-01-01'},
        ]
        out = alloc.aggregate_floor_batches(rows)
        assert [(b['lot'], b['qty']) for b in out] == [('A', 10.0)]

    def test_create_date_mixed_formats_order_kept(self):
        """CSI 的 '20260618 00:00:00.000' 与 ISO '2026-11-30 …' 混排时仍按时间升序"""
        rows = [
            {'lot': 'B', 'loc': 'Floor-Core', 'qty_on_hand': 1, 'create_date': '2026-11-30 00:00:00'},
            {'lot': 'A', 'loc': 'Floor-Core', 'qty_on_hand': 1, 'create_date': '20260618 00:00:00.000'},
            {'lot': 'C', 'loc': 'Floor-Core', 'qty_on_hand': 1, 'create_date': ''},
        ]
        assert [b['lot'] for b in alloc.aggregate_floor_batches(rows)] == ['A', 'B', 'C']
        assert alloc._date_key('20260618 00:00:00.000') == alloc._date_key('2026-06-18 00:00:00')

    def test_snapshot_uses_strict_query(self, monkeypatch):
        client = _client_stub(_lots(('A', 5, '2025-01-01'), ('B', 7, '2025-01-02')))
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))
        snap = w.floor_core_snapshot(SITE, ITEM)
        assert snap == {'A': 5.0, 'B': 7.0}

    def test_snapshot_none_on_query_failure(self, monkeypatch):
        client = _client_stub(None)
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))
        assert w.floor_core_snapshot(SITE, ITEM) is None


# ====================================================================== #
#  2/3. 提交前库存校验
# ====================================================================== #
class TestStockCheck:
    def test_insufficient_lot_fails_that_row_only(self, monkeypatch):
        """lot A 只剩 3（需 5）→ 该行失败不提交；lot B 足够 → 照常成功"""
        rows = [_row(1, 'A', 5), _row(2, 'B', 4)]
        repo = FakeRepo(rows)
        client = _client_stub(_lots(('A', 3, '2025-01-01'), ('B', 10, '2025-01-02')))
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))

        with patch('app.csi_sync_worker._http_post', return_value=_resp(200, _ok())) as post:
            stats = _run(repo)

        assert post.call_count == 1                       # 只提交了 B
        bad = repo.rows[1]
        assert bad['status'] == 'FAILED_MANUAL' and bad['is_sync'] == 2
        assert '库位 Floor-Core 该批次可用量不足（需 5，可用 3）' == bad['errormessage']
        assert repo.rows[2]['status'] == 'SUCCESS'
        assert stats['success'] == 1 and stats['manual'] == 1

    def test_snapshot_deducted_across_rows_in_same_group(self, monkeypatch):
        """同一 lot 两行：存货 5，第一行扣 3 后只剩 2 → 第二行（需 3）失败"""
        rows = [_row(1, 'A', 3), _row(2, 'A', 3)]
        repo = FakeRepo(rows)
        client = _client_stub(_lots(('A', 5, '2025-01-01')))
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))

        with patch('app.csi_sync_worker._http_post', return_value=_resp(200, _ok())) as post:
            _run(repo)

        assert post.call_count == 1
        assert repo.rows[1]['status'] == 'SUCCESS'
        assert repo.rows[2]['status'] == 'FAILED_MANUAL'
        assert '可用 2' in repo.rows[2]['errormessage']

    def test_null_lot_shortage_row_falls_through(self, monkeypatch):
        """缺口行（lot=NULL）不参与库存校验，直接走现有流程（由 CSI 拒绝）"""
        rows = [_row(1, None, 30)]
        repo = FakeRepo(rows)
        client = _client_stub(_lots(('A', 100, '2025-01-01')))
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))

        with patch('app.csi_sync_worker._http_post', return_value=_resp(200, _ok())) as post:
            _run(repo)

        assert post.call_count == 1
        assert repo.rows[1]['status'] == 'SUCCESS'        # 机会性成功（mock 平台放行）

    def test_snapshot_failure_does_not_block(self, monkeypatch):
        """快照查询失败（None）→ 不阻断，照常提交"""
        rows = [_row(1, 'A', 5)]
        repo = FakeRepo(rows)
        client = _client_stub(None)
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))

        with patch('app.csi_sync_worker._http_post', return_value=_resp(200, _ok())) as post:
            _run(repo)

        assert post.call_count == 1
        assert repo.rows[1]['status'] == 'SUCCESS'


# ====================================================================== #
#  2b. 按行上的实际库位（to_location）校验，而不是只看 Floor-Core
# ====================================================================== #
SITE_410 = 410
ITEM_537 = 'D000537'
LOT_537 = '202611120000002'
LOC_537 = 'RM-A012-2-003'

# 现场事实：该批次只在 RM-A012-2-003 有 20 EA，Floor-Core 一个都没有
LOT_ROWS_537 = [{'lot': LOT_537, 'loc': LOC_537, 'qty_on_hand': 20.0,
                 'create_date': '2026-11-12 00:00:00'}]


def _row_537(row_id=1, qty=20, **over):
    return _row(row_id, LOT_537, qty, siteRef=SITE_410, item=ITEM_537,
                to_location=LOC_537, **over)


def _snapshot(rows):
    """用替身 CSIClient 构造 location_snapshot"""
    with patch.object(w, 'CSIClient') as cli:
        cli.return_value.get_item_lots_strict.return_value = rows
        return w.location_snapshot(SITE_410, ITEM_537)


class TestLocationCheck:
    """申请单 4151 场景：料在 RM-A012-2-003（非 floor 库位），旧逻辑判「可用 0」"""

    def test_snapshot_keeps_by_lot_and_by_loc(self, monkeypatch):
        snap = _snapshot(LOT_ROWS_537 + [
            {'lot': LOT_537, 'loc': 'FLOOR-CORE', 'qty_on_hand': 5.0, 'create_date': ''},
        ])
        assert snap['by_lot'] == {LOT_537: 25.0}
        # 库位 key 统一小写，避免 'Floor-Core' / 'floor-core' 差异漏判
        assert snap['by_loc'] == {(LOT_537, 'rm-a012-2-003'): 20.0,
                                  (LOT_537, 'floor-core'): 5.0}
        assert len(snap['raw']) == 2

    def test_snapshot_none_on_query_failure(self):
        with patch.object(w, 'CSIClient') as cli:
            cli.return_value.get_item_lots_strict.side_effect = RuntimeError('IDO down')
            assert w.location_snapshot(SITE_410, ITEM_537) is None

    def test_request_4151_non_floor_location_passes(self, monkeypatch):
        """改前：Floor-Core 可用 0 → 判失败；改后：按 to_location 核对 → 放行提交"""
        repo = FakeRepo([_row_537()])
        client = _client_stub(list(LOT_ROWS_537))
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))

        with patch('app.csi_sync_worker._http_post', return_value=_resp(200, _ok())) as post:
            stats = _run(repo)

        assert post.call_count == 1
        assert repo.rows[1]['status'] == 'SUCCESS'
        assert stats['success'] == 1 and stats.get('manual', 0) == 0

    def test_insufficient_at_actual_location_fails_without_floor_core_text(self, monkeypatch, caplog):
        repo = FakeRepo([_row_537(1, 999999)])
        client = _client_stub(list(LOT_ROWS_537))
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))

        with patch('app.csi_sync_worker._http_post', return_value=_resp(200, _ok())) as post:
            _run(repo)

        assert post.call_count == 0
        bad = repo.rows[1]
        assert bad['status'] == 'FAILED_MANUAL'
        assert bad['errormessage'] == (
            f'库位 {LOC_537} 该批次可用量不足（需 999999，可用 20）')
        assert 'Floor-Core' not in bad['errormessage']

    def test_floor_location_still_passes(self, monkeypatch):
        rows = [{'lot': 'A', 'loc': 'Floor-Core', 'qty_on_hand': 10.0, 'create_date': ''}]
        repo = FakeRepo([_row(1, 'A', 10)])
        client = _client_stub(rows)
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))

        with patch('app.csi_sync_worker._http_post', return_value=_resp(200, _ok())) as post:
            _run(repo)

        assert post.call_count == 1
        assert repo.rows[1]['status'] == 'SUCCESS'

    def test_location_case_insensitive(self, monkeypatch):
        rows = [{'lot': 'A', 'loc': 'Floor-Core', 'qty_on_hand': 10.0, 'create_date': ''}]
        repo = FakeRepo([_row(1, 'A', 10, to_location='floor-core')])
        client = _client_stub(rows)
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))

        with patch('app.csi_sync_worker._http_post', return_value=_resp(200, _ok())) as post:
            _run(repo)

        assert post.call_count == 1
        assert repo.rows[1]['status'] == 'SUCCESS'

    def test_location_miss_falls_back_to_lot_total(self, monkeypatch, caplog):
        """to_location 写错（该库位没这个批次）→ 全库位合计够就放行，并留 warning"""
        repo = FakeRepo([_row(1, 'A', 8, to_location='RM-ZZZ-9-999')])
        client = _client_stub(
            [{'lot': 'A', 'loc': 'Floor-Core', 'qty_on_hand': 10.0, 'create_date': ''}])
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))

        with caplog.at_level('WARNING'), \
                patch('app.csi_sync_worker._http_post', return_value=_resp(200, _ok())) as post:
            _run(repo)

        assert post.call_count == 1
        assert repo.rows[1]['status'] == 'SUCCESS'
        assert any('无该批次' in r.message and '全库位合计' in r.message for r in caplog.records)

    def test_location_miss_and_total_insufficient_fails(self, monkeypatch):
        repo = FakeRepo([_row(1, 'A', 99, to_location='RM-ZZZ-9-999')])
        client = _client_stub(
            [{'lot': 'A', 'loc': 'Floor-Core', 'qty_on_hand': 10.0, 'create_date': ''}])
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))

        with patch('app.csi_sync_worker._http_post', return_value=_resp(200, _ok())) as post:
            _run(repo)

        assert post.call_count == 0
        assert repo.rows[1]['errormessage'] == '库位 RM-ZZZ-9-999 该批次可用量不足（需 99，可用 10）'

    def test_lot_query_exception_passes(self, monkeypatch):
        """查询异常（strict 抛错）→ 快照 None → 放行"""
        repo = FakeRepo([_row(1, 'A', 5)])
        client = _client_stub(None)
        client.get_item_lots_strict.side_effect = RuntimeError('boom')
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))

        with patch('app.csi_sync_worker._http_post', return_value=_resp(200, _ok())) as post:
            _run(repo)

        assert post.call_count == 1
        assert repo.rows[1]['status'] == 'SUCCESS'

    def test_deduction_visible_to_next_row_same_location(self, monkeypatch):
        """同 item 两行（同库位）：第一行吃掉 15，第二行只剩 5 → 需 8 判失败"""
        rows = [_row_537(1, 15), _row_537(2, 8, line_seq=2)]
        repo = FakeRepo(rows)
        client = _client_stub(list(LOT_ROWS_537))
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))

        with patch('app.csi_sync_worker._http_post', return_value=_resp(200, _ok())) as post:
            _run(repo)

        assert post.call_count == 1
        assert repo.rows[1]['status'] == 'SUCCESS'
        assert repo.rows[2]['status'] == 'FAILED_MANUAL'
        assert '可用 5' in repo.rows[2]['errormessage']


# ====================================================================== #
#  4/5. 串行锁
# ====================================================================== #
class TestSerialLock:
    def test_lock_name_and_release(self, monkeypatch):
        rows = [_row(1, 'A', 5), _row(2, 'B', 5)]
        repo = FakeRepo(rows)
        client = _client_stub(_lots(('A', 100, '2025-01-01'), ('B', 100, '2025-01-02')))
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))

        with patch('app.csi_sync_worker._http_post', return_value=_resp(200, _ok())):
            _run(repo)

        assert repo.lock_calls == [('ji:310:B052552', w.JOB_ISSUE_LOCK_TIMEOUT)]
        assert repo.release_calls == ['ji:310:B052552']
        assert w.job_issue_lock_name(310, ITEM) == 'ji:310:B052552'

    def test_lock_busy_skips_whole_group(self, monkeypatch):
        """第二个 worker 拿不到锁 → 整组跳过（不提交、不改状态），下一轮再试"""
        rows = [_row(1, 'A', 5), _row(2, 'B', 5)]
        repo = FakeRepo(rows, lock_ok=False)
        client = _client_stub(_lots(('A', 100, '2025-01-01'), ('B', 100, '2025-01-02')))
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))

        with patch('app.csi_sync_worker._http_post', return_value=_resp(200, _ok())) as post:
            stats = _run(repo)

        assert post.call_count == 0
        assert stats['lock_skipped'] == 2
        assert all(r['status'] == 'PENDING' for r in repo.rows.values())
        assert repo.release_calls == []                   # 没拿到锁不释放

    def test_two_sites_use_different_locks(self, monkeypatch):
        rows = [_row(1, 'A', 5), _row(2, 'A', 5, siteRef=410, item='B099999')]
        repo = FakeRepo(rows)
        client = _client_stub(_lots(('A', 100, '2025-01-01')))
        monkeypatch.setattr(w, 'CSIClient', MagicMock(return_value=client))

        with patch('app.csi_sync_worker._http_post', return_value=_resp(200, _ok())):
            _run(repo)

        assert [c[0] for c in repo.lock_calls] == ['ji:310:B052552', 'ji:410:B099999']


# ====================================================================== #
#  6. 批次重发（删未成功行 → 重查 → 重新分配）
# ====================================================================== #
class FakeBatchCursor:
    def __init__(self, um='EA', warehouse='C1M1', rowcount=2):
        self.statements = []
        self._rowcount = rowcount
        self.rowcount = 0
        self.lastrowid = 8000
        self._one = None
        self._um = um
        self._warehouse = warehouse

    def execute(self, sql, params=None):
        self.statements.append((' '.join(sql.split()), params))
        up = self.statements[-1][0].upper()
        if up.startswith('SELECT UM, WAREHOUSE'):
            self._one = {'um': self._um, 'warehouse': self._warehouse}
            return 1
        if up.startswith('DELETE'):
            self.rowcount = self._rowcount
            return self._rowcount
        if up.startswith('INSERT INTO KR_CSI_INTERFACE'):
            self.lastrowid += 1
            return 1
        self._one = None
        return 1

    def fetchone(self):
        return self._one

    def close(self):
        pass


BATCH = {
    'id': 77, 'siteref': '310', 'documentnumber': 'J000029867', 'job': 'J000029867',
    'item': ITEM, 'requested_qty': 100, 'allocated_qty': 40, 'shortage_qty': 60,
    'line_count': 2, 'status': 'partial', 'createby': 'wang.wu', 'traceid': None,
}


class TestReallocate:
    def test_deletes_unsuccessful_then_allocates(self):
        cur = FakeBatchCursor()
        client = MagicMock()
        client.get_item_lots_strict.return_value = _lots(
            ('A', 60, '2025-01-01'), ('B', 60, '2025-01-02'))
        result = alloc.reallocate_batch(cur, BATCH, client=client)

        assert result['deleted'] == 2
        delete_sql, delete_params = [s for s in cur.statements if s[0].upper().startswith('DELETE')][0]
        assert "COALESCE(status, '') NOT IN" in delete_sql
        assert "is_sync <> 1" in delete_sql
        assert delete_params[0] == 77
        assert delete_params[1:] == alloc.LINE_SUCCESS_STATUSES

        # 100 → A 60 + B 40，无缺口
        inserts = [p for s, p in cur.statements if s.upper().startswith('INSERT INTO KR_CSI_INTERFACE')]
        assert [(p[3], p[4]) for p in inserts] == [('A', 60), ('B', 40)]
        assert result['allocated_qty'] == 100 and result['shortage_qty'] == 0
        assert result['line_count'] == 2 and result['status'] == alloc.STATUS_ALLOCATED
        # 新行 id 必然递增（排到队列末尾）
        assert result['line_ids'] == [8001, 8002]

        upd = [s for s in cur.statements if s[0].upper().startswith('UPDATE KR_JOB_ISSUE_BATCH')]
        assert len(upd) == 1
        assert 'allocated_qty' in upd[0][0] and 'shortage_qty' in upd[0][0]
        assert upd[0][1][0] == 100 and upd[0][1][1] == 0

    def test_shortage_after_resend(self):
        cur = FakeBatchCursor()
        client = MagicMock()
        client.get_item_lots_strict.return_value = _lots(('A', 30, '2025-01-01'))
        result = alloc.reallocate_batch(cur, BATCH, client=client)

        assert result['allocated_qty'] == 30 and result['shortage_qty'] == 70
        inserts = [p for s, p in cur.statements if s.upper().startswith('INSERT INTO KR_CSI_INTERFACE')]
        assert inserts[-1][3] is None                      # 缺口行 lot=NULL
        assert '缺 70 EA' in inserts[-1][15]
        assert result['status'] == alloc.STATUS_PARTIAL

    def test_query_failure_reports_error_without_writing(self):
        cur = FakeBatchCursor()
        client = MagicMock()
        client.get_item_lots_strict.return_value = None
        result = alloc.reallocate_batch(cur, BATCH, client=client)

        assert result['error']
        assert not [s for s in cur.statements if s[0].upper().startswith('INSERT')]

    def test_keeps_unit_and_warehouse_from_existing_line(self):
        cur = FakeBatchCursor(um='FT', warehouse='M1M1')
        client = MagicMock()
        client.get_item_lots_strict.return_value = _lots(('A', 100, '2025-01-01'))
        alloc.reallocate_batch(cur, BATCH, client=client)
        inserts = [p for s, p in cur.statements if s.upper().startswith('INSERT INTO KR_CSI_INTERFACE')]
        assert inserts[0][5] == 'FT' and inserts[0][7] == 'M1M1'
