# -*- coding: utf-8 -*-
"""卷标拆分（kr_coil_split）优化点单元测试。

覆盖本次三项优化：
  1. 拆分历史分页（page / page_size 白名单 20-50-100-200，返回 total/pages）
  2. 校验收紧（仅 in_shop 可拆；split_qty 必须为有限正数且最多 4 位小数）
  3. 目标库位（排除 floor* 车间库位；下拉选项过滤）

测试只依赖 Flask test_client + 内存游标替身，不连真实数据库。
"""
import pytest

from app.routes import wire
from app.routes.wire import _split_parse_qty


# ============================================================
# 内存游标：只识别卷标拆分用到的 4 类 SQL
# ============================================================
class _FakeCursor:
    def __init__(self, coil=None, used=0, split_total=0, split_rows=None):
        self.coil = coil
        self.used = used
        self.split_total = split_total
        self.split_rows = split_rows or []
        self.executed = []       # [(sql, params)]
        self.rowcount = 0
        self.lastrowid = 1
        self._result = None
        self._rows = []

    def execute(self, sql, params=None):
        s = ' '.join(sql.split())
        self.executed.append((s, params))
        low = s.lower()
        if low.startswith('select coil_id, part_number'):
            self._result = dict(self.coil) if self.coil else None
        elif 'sum(out_length)' in low:
            self._result = {'used': self.used}
        elif low.startswith('select count(*)') and 'kr_coil_split' in low:
            self._result = {'total': self.split_total}
        elif 'from kr_coil_split s' in low:
            self._rows = [dict(r) for r in self.split_rows]
            self._result = None
        else:
            self._result = None
            self._rows = []
        return 0

    def fetchone(self):
        return self._result

    def fetchall(self):
        rows = self._rows
        self._rows = []
        return rows

    def close(self):
        pass


class _FakeDB:
    def __init__(self, cursor):
        self._cur = cursor

    def cursor(self):
        return self._cur

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def _make_coil(status='in_shop', loc='Floor-Core'):
    return {'coil_id': '261105036', 'part_number': 'A0001', 'lot_no': 'L1', 'unit': 'FT',
            'loc': loc, 'status': status, 'siteref': '310', 'coil_length': 100,
            'initial_length': 100, 'is_deleted': 0}


@pytest.fixture
def fake_db(monkeypatch):
    """按用例需要替换 pymysql.connect（覆盖 conftest 的 MockDB）"""
    state = {'cur': _FakeCursor()}

    def _install(**kwargs):
        state['cur'] = _FakeCursor(**kwargs)
        monkeypatch.setattr('pymysql.connect', lambda *a, **kw: _FakeDB(state['cur']))
        return state['cur']

    return _install


# ============================================================
# 1. 拆分数量解析
# ============================================================
class TestSplitParseQty:
    @pytest.mark.parametrize('raw,expect', [
        ('1', '1'), ('0.0001', '0.0001'), ('12.3456', '12.3456'), (' 2.5 ', '2.5'), (3, '3'),
    ])
    def test_valid(self, raw, expect):
        qty, err = _split_parse_qty(raw)
        assert err is None
        assert str(qty) == expect

    @pytest.mark.parametrize('raw,msg', [
        ('0', '拆分数量必须大于 0'),
        ('-1', '拆分数量必须大于 0'),
        ('abc', '拆分数量格式无效'),
        (None, '请输入拆分数量'),
        ('', '请输入拆分数量'),
        ('NaN', '拆分数量格式无效'),
        ('Infinity', '拆分数量格式无效'),
        ('1.23456', '拆分数量最多 4 位小数'),
    ])
    def test_invalid(self, raw, msg):
        qty, err = _split_parse_qty(raw)
        assert qty is None and err == msg


# ============================================================
# 2. 状态 / 数量 / 库位校验（POST）
# ============================================================
class TestSplitCreateValidation:
    def _post(self, client, **kw):
        payload = {'coil_id': '261105036', 'split_qty': 10, 'reason_code': 'tail_adjust',
                   'to_location': 'STOCK'}
        payload.update(kw)
        return client.post('/api/wire/coil-split', json=payload)

    def test_in_stock_rejected(self, client, login_as_warehouse, fake_db):
        fake_db(coil=_make_coil(status='in_stock'))
        r = self._post(client)
        assert r.status_code == 400
        msg = r.get_json()['message']
        assert '在库' in msg and '仅「在车间」' in msg

    def test_zero_and_negative_rejected(self, client, login_as_warehouse, fake_db):
        fake_db(coil=_make_coil())
        for qty in (0, -1):
            r = self._post(client, split_qty=qty)
            assert r.status_code == 400
            assert r.get_json()['message'] == '拆分数量必须大于 0'

    def test_nan_and_text_rejected(self, client, login_as_warehouse, fake_db):
        fake_db(coil=_make_coil())
        for qty in ('abc', 'NaN', 'Infinity'):
            r = self._post(client, split_qty=qty)
            assert r.status_code == 400
            assert r.get_json()['message'] == '拆分数量格式无效'

    def test_too_many_decimals_rejected(self, client, login_as_warehouse, fake_db):
        fake_db(coil=_make_coil())
        r = self._post(client, split_qty='1.12345')
        assert r.status_code == 400
        assert r.get_json()['message'] == '拆分数量最多 4 位小数'

    @pytest.mark.parametrize('loc', ['FLoor-Core', 'floor-xx', 'Floor-Core'])
    def test_floor_location_rejected(self, client, login_as_warehouse, fake_db, loc):
        fake_db(coil=_make_coil())
        r = self._post(client, to_location=loc)
        assert r.status_code == 400
        assert '车间库位' in r.get_json()['message']

    def test_floor_check_runs_before_db_coil_lookup(self, client, login_as_warehouse, fake_db):
        """库位非法时直接 400，不查库（避免无谓连接）"""
        cur = fake_db(coil=_make_coil())
        self._post(client, to_location='floor-a')
        assert cur.executed == []


# ============================================================
# 3. 目标库位下拉：过滤 floor*
# ============================================================
class TestSplitOptions:
    def test_floor_locations_filtered(self, client, login_as_warehouse, monkeypatch):
        class _CSI:
            def __init__(self, *a, **kw):
                pass

            def get_locations(self):
                return ['STOCK', 'Floor-Core', 'floor-a1', 'RM-01', 'STOCK']

        monkeypatch.setattr(wire, 'CSIClient', _CSI)
        r = client.get('/api/wire/coil-split/options')
        locs = r.get_json()['data']['locations']
        assert locs == ['STOCK', 'RM-01']
        assert not any(l.lower().startswith('floor') for l in locs)

    def test_csi_failure_falls_back_to_stock(self, client, login_as_warehouse, monkeypatch):
        class _CSI:
            def __init__(self, *a, **kw):
                pass

            def get_locations(self):
                raise RuntimeError('csi down')

        monkeypatch.setattr(wire, 'CSIClient', _CSI)
        r = client.get('/api/wire/coil-split/options')
        assert r.get_json()['data']['locations'] == ['STOCK']

    def test_all_floor_falls_back_to_stock(self, client, login_as_warehouse, monkeypatch):
        class _CSI:
            def __init__(self, *a, **kw):
                pass

            def get_locations(self):
                return ['Floor-A', 'floor-b']

        monkeypatch.setattr(wire, 'CSIClient', _CSI)
        r = client.get('/api/wire/coil-split/options')
        assert r.get_json()['data']['locations'] == ['STOCK']


# ============================================================
# 4. 拆分历史分页
# ============================================================
class TestSplitListPaging:
    def _rows(self, n):
        return [{'id': 100 - i, 'coil_id': f'C{i}', 'split_qty': 1, 'split_mm': 304.8,
                 'reason_code': 'tail_adjust', 'to_location': 'STOCK',
                 'from_location': 'Floor-Core', 'operator': 'w', 'csi_status': None,
                 'created_at': None} for i in range(n)]

    def test_default_page_size_and_meta(self, client, login_as_warehouse, fake_db):
        cur = fake_db(split_total=45, split_rows=self._rows(20))
        r = client.get('/api/wire/coil-split')
        body = r.get_json()
        assert body['page'] == 1 and body['page_size'] == 20
        assert body['total'] == 45 and body['pages'] == 3
        assert len(body['data']) == 20
        sql, params = cur.executed[-1]
        assert 'ORDER BY s.id DESC LIMIT %s OFFSET %s' in sql
        assert params[-2:] == [20, 0]

    def test_page_two_offset(self, client, login_as_warehouse, fake_db):
        cur = fake_db(split_total=25, split_rows=self._rows(5))
        body = client.get('/api/wire/coil-split?page=2&page_size=20').get_json()
        assert body['page'] == 2 and body['pages'] == 2 and len(body['data']) == 5
        assert cur.executed[-1][1][-2:] == [20, 20]

    @pytest.mark.parametrize('size', [10, 50, 100, 200])
    def test_page_size_whitelist_ok(self, client, login_as_warehouse, fake_db, size):
        cur = fake_db(split_total=1, split_rows=self._rows(1))
        body = client.get(f'/api/wire/coil-split?page_size={size}').get_json()
        assert body['page_size'] == size
        assert cur.executed[-1][1][-2:] == [size, 0]

    @pytest.mark.parametrize('size', ['33', '0', '-5', 'abc', '1000'])
    def test_page_size_illegal_falls_back_20(self, client, login_as_warehouse, fake_db, size):
        cur = fake_db(split_total=1, split_rows=self._rows(1))
        body = client.get(f'/api/wire/coil-split?page_size={size}').get_json()
        assert body['page_size'] == 20
        assert cur.executed[-1][1][-2:] == [20, 0]

    def test_page_size_10_meta(self, client, login_as_warehouse, fake_db):
        """每页 10 条：返回 10 条，total/pages 按 10 计算"""
        cur = fake_db(split_total=25, split_rows=self._rows(10))
        body = client.get('/api/wire/coil-split?page_size=10').get_json()
        assert body['page_size'] == 10
        assert body['total'] == 25 and body['pages'] == 3
        assert len(body['data']) == 10
        assert cur.executed[-1][1][-2:] == [10, 0]

    def test_pages_is_ceil(self, client, login_as_warehouse, fake_db):
        fake_db(split_total=25, split_rows=self._rows(20))
        body = client.get('/api/wire/coil-split?page_size=20').get_json()
        assert body['pages'] == 2

    def test_empty_total(self, client, login_as_warehouse, fake_db):
        fake_db(split_total=0, split_rows=[])
        body = client.get('/api/wire/coil-split').get_json()
        assert body['total'] == 0 and body['pages'] == 0 and body['data'] == []


# ============================================================
# 5. lookup：非 in_shop 不可拆
# ============================================================
class TestSplitLookup:
    def test_in_stock_cannot_split(self, client, login_as_warehouse, fake_db):
        fake_db(coil=_make_coil(status='in_stock'))
        body = client.get('/api/wire/coil-split/lookup/261105036').get_json()
        assert body['data']['can_split'] is False

    def test_in_shop_can_split(self, client, login_as_warehouse, fake_db):
        fake_db(coil=_make_coil(status='in_shop'))
        body = client.get('/api/wire/coil-split/lookup/261105036').get_json()
        assert body['data']['can_split'] is True
