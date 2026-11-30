# -*- coding: utf-8 -*-
"""卷标「已耗完(used_up)」状态计算/落库逻辑单元测试。

覆盖 app/services/coil_status.py：
  - 剩余量换算（FT/M/未知单位/期初缺失）
  - 耗尽 → used_up；退料冲销后剩余回正 → 回退 in_shop
  - issued / scrapped / counting 一律不动
"""
import pytest

from app.services.coil_status import (compute_remain_mm, coil_remain_mm,
                                      refresh_coil_status)


class _FakeCursor:
    """最小 pymysql cursor 替身：只识别 coil_status 里用到的 3 类 SQL。"""

    def __init__(self, coil=None, used=0):
        self.coil = coil
        self.used = used
        self.updates = []      # 记录 UPDATE 的 params
        self.rowcount = 0
        self._result = None

    def execute(self, sql, params=None):
        s = ' '.join(sql.split())
        if s.startswith('SELECT coil_id, coil_length, initial_length, unit, status'):
            self._result = self.coil
            self.rowcount = 1 if self.coil else 0
        elif 'SUM(out_length)' in s:
            self._result = {'used': self.used}
        elif s.startswith('UPDATE kr_wire_coil'):
            self.updates.append(params)
            self.rowcount = 1
        return 0

    def fetchone(self):
        return self._result


def _coil(status='in_shop', initial=10, unit='FT', coil_length=10):
    return {'coil_id': 'C1', 'coil_length': coil_length,
            'initial_length': initial, 'unit': unit, 'status': status}


class TestComputeRemainMm:
    def test_ft_exact_exhaust(self):
        assert compute_remain_mm(100, 'FT', 30480) == 0.0

    def test_ft_partial(self):
        assert compute_remain_mm(100, 'FT', 30000) == 480.0

    def test_metre(self):
        assert compute_remain_mm(2.5, 'M', 2000) == 500.0

    def test_unit_case_insensitive(self):
        assert compute_remain_mm(1, 'ft', 0) == 304.8

    def test_unknown_unit_returns_none(self):
        assert compute_remain_mm(1, 'EA', 0) is None

    def test_missing_initial_returns_none(self):
        assert compute_remain_mm(None, 'FT', 0) is None

    def test_used_none_treated_as_zero(self):
        assert compute_remain_mm(1, 'FT', None) == 304.8

    def test_coil_remain_falls_back_to_coil_length(self):
        coil = {'initial_length': None, 'coil_length': 10, 'unit': 'FT'}
        assert coil_remain_mm(coil, 3048) == 0.0

    def test_coil_remain_prefers_initial_length(self):
        # coil_length 被退料回写成剩余值，期初仍应以 initial_length 为准
        coil = {'initial_length': 10, 'coil_length': 2, 'unit': 'FT'}
        assert coil_remain_mm(coil, 0) == 3048.0


class TestRefreshCoilStatus:
    def test_exhausted_becomes_used_up(self):
        cur = _FakeCursor(_coil(status='in_shop', initial=10), used=3048)
        r = refresh_coil_status(cur, 'C1')
        assert r['to'] == 'used_up' and r['changed'] is True
        assert cur.updates == [('used_up', 'C1', 'in_shop')]

    def test_partial_keeps_status(self):
        cur = _FakeCursor(_coil(status='in_shop', initial=10), used=3000)
        r = refresh_coil_status(cur, 'C1')
        assert r['changed'] is False
        assert cur.updates == []

    def test_fallback_to_in_shop_when_remain_positive(self):
        cur = _FakeCursor(_coil(status='used_up', initial=10), used=1000)
        r = refresh_coil_status(cur, 'C1')
        assert r['to'] == 'in_shop' and r['changed'] is True
        assert cur.updates == [('in_shop', 'C1', 'used_up')]

    @pytest.mark.parametrize('status', ['issued', 'scrapped', 'counting'])
    def test_final_statuses_untouched(self, status):
        cur = _FakeCursor(_coil(status=status, initial=10), used=99999)
        assert refresh_coil_status(cur, 'C1') is None
        assert cur.updates == []

    def test_unknown_unit_no_update(self):
        cur = _FakeCursor(_coil(status='in_shop', initial=10, unit='EA'), used=0)
        assert refresh_coil_status(cur, 'C1') is None
        assert cur.updates == []

    def test_missing_coil_returns_none(self):
        cur = _FakeCursor(None, used=0)
        assert refresh_coil_status(cur, 'C1') is None

    def test_exception_swallowed(self):
        class _Boom:
            rowcount = 0

            def execute(self, *a, **kw):
                raise RuntimeError('db down')

        assert refresh_coil_status(_Boom(), 'C1') is None
