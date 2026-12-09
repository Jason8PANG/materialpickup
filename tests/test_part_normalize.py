# -*- coding: utf-8 -*-
"""物料号统一大写：规范化工具 + 建单入库前规范化。

背景：人工手输物料号可能存成小写（申请单 4260 的 b053000/a080179），
CSI 查询不区分大小写所以功能没坏，但库内大小写混杂会让 GROUP BY / 精确匹配分裂。
代码侧统一走 app.utils.normalize.norm_part（去空格 + 大写）。
"""
from app.utils.normalize import norm_part


class TestNormPart:
    def test_lower_to_upper(self):
        assert norm_part('a080179') == 'A080179'

    def test_strip_spaces(self):
        assert norm_part('  a080179  ') == 'A080179'

    def test_already_upper(self):
        assert norm_part('A080179') == 'A080179'

    def test_mixed(self):
        assert norm_part('b053000') == 'B053000'

    def test_none_kept(self):
        # None 不能被转成字符串 'NONE'
        assert norm_part(None) is None

    def test_empty_kept(self):
        assert norm_part('') == ''
        assert norm_part('   ') == ''

    def test_non_str(self):
        assert norm_part(123) == '123'


class TestRequestCreateNormalized:
    def test_part_number_stored_upper(self, client, mock_db, login_as_requester, monkeypatch):
        """建单时小写物料号 → 入库前规范化为大写"""
        # 工单校验/单位获取走 CSI，单测里用假实现，避免触网
        from app.services import csi_service
        import app.routes.coil as coil_mod

        class _FakeClient:
            def __init__(self, *a, **kw):
                pass

            def validate_job(self, job, suffix):
                return {'Stat': 'R'}

            def get_item_unit(self, part):
                return 'M'

        monkeypatch.setattr(csi_service, 'CSIClient', _FakeClient)
        monkeypatch.setattr(coil_mod, '_get_unit_cached', lambda siteref, p: 'M')

        # 隔离共享 mock 状态：本用例会插入一张申请单，若不隔离会覆盖 MOCK_REQUESTS[101]
        # （后续卷标用例依赖它），导致跨用例污染
        import tests.conftest as cf
        monkeypatch.setattr(cf, 'MOCK_REQUESTS', dict(cf.MOCK_REQUESTS))
        monkeypatch.setattr(cf, 'request_id_counter', [100])
        monkeypatch.setattr(cf, 'item_id_counter', [1000])

        resp = client.post('/api/requests', json={
            'items': [{
                'job_order': 'J000002124-0004',
                'part_number': ' a080179 ',
                'quantity': 1,
            }]
        })
        assert resp.status_code == 200, resp.get_json()

        inserts = [
            (sql, params) for sql, params in mock_db.cursor_obj._sql_log
            if 'INSERT INTO kr_request_item' in sql
        ]
        assert inserts, '未捕获到 kr_request_item 插入'
        _, params = inserts[0]
        part_cols = [row[2] for row in params]   # (request_id, job_order, part_number, ...)
        assert part_cols == ['A080179']
