# -*- coding: utf-8 -*-
"""CSIClient.is_job_matl：job-issue 入队前「物料是否属于工单 BOM」校验

覆盖点：
  1. SLJobMatls 有记录 → True；无记录 → False
  2. 过滤条件带 Job / Suffix / Item，suffix 缺省按 0
  3. 查询异常 → None（调用方放行），且不写缓存（下次仍会重查）
  4. 结论缓存 300 秒（按 siteref 隔离），过期后重查
  5. 只缓存结论：True/False 都命中缓存

全程 mock IDO，不触达真实 CSI。
"""
import os
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services import csi_service  # noqa: E402
from app.services.csi_service import CSIClient  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_cache():
    csi_service._clear_job_matl_cache()
    yield
    csi_service._clear_job_matl_cache()


def _client(site='410'):
    c = CSIClient(site)
    c._token = 'tok_old'
    c._token_expires_at = 9e18
    return c


class TestIsJobMatl:
    def test_exists_true_and_filter(self):
        c = _client()
        c._get_ido = MagicMock(return_value=[
            {'Job': 'J000005296', 'Suffix': '0', 'Item': 'H031302'}])

        assert c.is_job_matl('J000005296', '0000', 'H031302') is True

        kwargs = c._get_ido.call_args
        assert kwargs[0][0] == 'SLJobMatls'
        assert kwargs[1]['filter_str'] == (
            "Job = N'J000005296' And Suffix = 0 And Item = N'H031302' "
            "And JobStat IN (N'R', N'F', N'O')")

    def test_missing_false(self):
        c = _client()
        c._get_ido = MagicMock(return_value=[])
        assert c.is_job_matl('J000005296', '0000', 'H031302') is False

    @pytest.mark.parametrize('suffix', [None, '', '0000'])
    def test_suffix_defaults_to_zero(self, suffix):
        c = _client()
        c._get_ido = MagicMock(return_value=[{'Item': 'X'}])
        assert c.is_job_matl('J000000001', suffix, 'X') is True
        assert 'Suffix = 0' in c._get_ido.call_args[1]['filter_str']

    def test_exception_returns_none_and_not_cached(self):
        c = _client()
        c._get_ido = MagicMock(side_effect=RuntimeError('IDO down'))

        assert c.is_job_matl('J1', '0', 'I1') is None
        assert c.is_job_matl('J1', '0', 'I1') is None
        assert c._get_ido.call_count == 2          # 异常不入缓存，每次都重查

    def test_cache_hit_avoids_second_query(self):
        c = _client()
        c._get_ido = MagicMock(return_value=[{'Item': 'I1'}])

        assert c.is_job_matl('J1', '0', 'I1') is True
        assert c.is_job_matl('J1', '0', 'I1') is True
        assert c._get_ido.call_count == 1

    def test_cache_is_site_scoped(self):
        c410 = _client('410')
        c410._get_ido = MagicMock(return_value=[{'Item': 'I1'}])
        c310 = _client('310')
        c310._get_ido = MagicMock(return_value=[])

        assert c410.is_job_matl('J1', '0', 'I1') is True
        assert c310.is_job_matl('J1', '0', 'I1') is False
        assert c410._get_ido.call_count == 1
        assert c310._get_ido.call_count == 1

    def test_cache_expires_after_ttl(self):
        c = _client()
        c._get_ido = MagicMock(return_value=[{'Item': 'I1'}])
        assert c.is_job_matl('J1', '0', 'I1') is True
        assert c.is_job_matl('J1', '0', 'I1') is True
        assert c._get_ido.call_count == 1

        # 把缓存时间戳人为拨回 301 秒前 → 视为过期，应重查
        key = ('410', 'J1', 0, 'I1')
        assert key in csi_service._JOB_MATL_CACHE
        csi_service._JOB_MATL_CACHE[key] = (
            True, csi_service._JOB_MATL_CACHE[key][1] - 301)
        assert c.is_job_matl('J1', '0', 'I1') is True
        assert c._get_ido.call_count == 2

    def test_empty_job_or_item_skips_query(self):
        c = _client()
        c._get_ido = MagicMock(return_value=[{'Item': 'I1'}])
        assert c.is_job_matl('', '0', 'I1') is None
        assert c.is_job_matl('J1', '0', '') is None
        assert c._get_ido.call_count == 0
