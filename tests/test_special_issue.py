# -*- coding: utf-8 -*-
"""特殊领用物料申请：AD 查人 / 审批人解析 / 路由权限与校验 单测。"""

from app.services.ad_service import build_search_filter
from app.services.special_issue_service import (
    match_ad_user, resolve_approvers, generate_approval_token, APPROVAL_ROLES,
)


# ============================================================
#  AD 查询 filter / 结果匹配
# ============================================================
class TestAdSearch:
    def test_filter_matches_cn_displayname_samaccount(self):
        f = build_search_filter('张')
        assert 'cn=*张*' in f
        assert 'displayName=*张*' in f
        assert 'sAMAccountName=*张*' in f
        assert 'objectClass=user' in f

    def test_filter_escapes_special_chars(self):
        f = build_search_filter('a*b(c)')
        assert '\\2a' in f and '\\28' in f and '\\29' in f
        assert '(*' not in f.replace('=*', '')

    def test_match_prefers_exact_display_name(self):
        results = [
            {'display_name': '张伟', 'account': 'zhangwei2', 'email': 'z2@x.com'},
            {'display_name': '张伟明', 'account': 'zhangweiming', 'email': 'zm@x.com'},
        ]
        assert match_ad_user(results, '张伟')['account'] == 'zhangwei2'

    def test_match_by_account_when_provided(self):
        results = [
            {'display_name': '张伟', 'account': 'zhangwei2', 'email': 'z2@x.com'},
            {'display_name': '张伟明', 'account': 'zhangweiming', 'email': 'zm@x.com'},
        ]
        assert match_ad_user(results, '张伟', account='zhangweiming')['account'] == 'zhangweiming'

    def test_match_single_fuzzy_result(self):
        results = [{'display_name': 'Joyce Chen', 'account': 'joyce.chen', 'email': 'j@x.com'}]
        assert match_ad_user(results, 'joyce')['account'] == 'joyce.chen'

    def test_match_multiple_without_exact_returns_none(self):
        results = [
            {'display_name': 'Joyce Chen', 'account': 'joyce.chen', 'email': 'j@x.com'},
            {'display_name': 'Joyce Li', 'account': 'joyce.li', 'email': 'l@x.com'},
        ]
        assert match_ad_user(results, 'joyce') is None

    def test_match_empty(self):
        assert match_ad_user([], '张三') is None


# ============================================================
#  3 个审批人解析
# ============================================================
def _fake_search(query):
    table = {
        '张主管': [{'display_name': '张主管', 'account': 'zhangzg', 'email': 'zhangzg@x.com'}],
        '李计划': [{'display_name': '李计划', 'account': 'lijh', 'email': 'lijh@x.com'}],
        '王会计': [{'display_name': '王会计', 'account': 'wangkj', 'email': 'wangkj@x.com'}],
        '无邮箱': [{'display_name': '无邮箱', 'account': 'nonomail', 'email': ''}],
        '重名': [
            {'display_name': '重名', 'account': 'dup1', 'email': 'd1@x.com'},
            {'display_name': '重名', 'account': 'dup2', 'email': 'd2@x.com'},
        ],
    }
    return table.get(query, [])


def _approvers(supervisor='张主管', planner='李计划', accountant='王会计'):
    return {
        'manufacturing_supervisor': {'name': supervisor},
        'planner': {'name': planner},
        'cost_accountant': {'name': accountant},
    }


class TestResolveApprovers:
    def test_all_roles_resolved_in_order(self):
        resolved, errors = resolve_approvers(_approvers(), _fake_search)
        assert errors == []
        assert [r['role_code'] for r in resolved] == [c for c, _ in APPROVAL_ROLES]
        assert [r['role_name'] for r in resolved] == ['制造主管', '计划员', '成本会计']
        assert resolved[0]['ad_account'] == 'zhangzg'
        assert resolved[0]['email'] == 'zhangzg@x.com'
        assert resolved[0]['approver_name'] == '张主管'

    def test_missing_role_name_reports_role(self):
        data = _approvers()
        data['planner'] = {'name': '  '}
        resolved, errors = resolve_approvers(data, _fake_search)
        assert len(resolved) == 2
        assert len(errors) == 1
        assert '计划员' in errors[0] and '请输入' in errors[0]

    def test_not_found_in_ad_reports_role(self):
        resolved, errors = resolve_approvers(_approvers(planner='查无此人'), _fake_search)
        assert len(resolved) == 2
        assert len(errors) == 1
        assert '计划员' in errors[0] and '查无此人' in errors[0] and '未找到' in errors[0]

    def test_duplicate_name_without_account_asks_to_choose(self):
        resolved, errors = resolve_approvers(_approvers(supervisor='重名'), _fake_search)
        assert len(resolved) == 2
        assert len(errors) == 1
        assert '制造主管' in errors[0] and '多个' in errors[0]

    def test_duplicate_name_with_account_selected_ok(self):
        data = _approvers(supervisor='重名')
        data['manufacturing_supervisor']['account'] = 'dup2'
        resolved, errors = resolve_approvers(data, _fake_search)
        assert errors == []
        assert resolved[0]['ad_account'] == 'dup2'

    def test_missing_email_blocks(self):
        resolved, errors = resolve_approvers(_approvers(accountant='无邮箱'), _fake_search)
        assert len(resolved) == 2
        assert len(errors) == 1
        assert '成本会计' in errors[0] and '邮箱' in errors[0]

    def test_ad_exception_becomes_error_message(self):
        def boom(_):
            raise RuntimeError('LDAP down')
        resolved, errors = resolve_approvers(_approvers(), boom)
        assert resolved == []
        assert len(errors) == 3
        assert all('AD 查询失败' in e for e in errors)

    def test_token_length_fits_column(self):
        t = generate_approval_token()
        assert 20 <= len(t) <= 64
        assert generate_approval_token() != t


# ============================================================
#  接口：权限与参数校验
# ============================================================
class TestSpecialRoutes:
    def test_special_reasons_requires_login(self, client, mock_db):
        resp = client.get('/api/special-reasons')
        assert resp.status_code == 401

    def test_admin_special_reasons_forbidden_for_requester(self, client, mock_db, login_as_requester):
        resp = client.get('/api/admin/special-reasons')
        assert resp.status_code == 403

    def test_admin_reason_codes_forbidden_for_requester(self, client, mock_db, login_as_requester):
        resp = client.get('/api/admin/reason-codes')
        assert resp.status_code == 403

    def test_create_special_requires_requester_role(self, client, mock_db, login_as_supervisor):
        resp = client.post('/api/requests/special', json={'items': []})
        assert resp.status_code == 403

    def test_create_special_empty_items(self, client, mock_db, login_as_requester):
        resp = client.post('/api/requests/special', json={'items': []})
        assert resp.status_code == 400
        assert '至少添加一行' in resp.get_json()['message']

    def test_create_special_quantity_must_be_positive(self, client, mock_db, login_as_requester):
        resp = client.post('/api/requests/special', json={
            'items': [{'part_number': 'A0001', 'quantity': 0, 'reason_code': 'test'}],
            'approvers': _approvers(),
        })
        assert resp.status_code == 400
        assert '数量必须大于 0' in resp.get_json()['message']

    def test_create_special_reason_required(self, client, mock_db, login_as_requester):
        resp = client.post('/api/requests/special', json={
            'items': [{'part_number': 'A0001', 'quantity': 2}],
            'approvers': _approvers(),
        })
        assert resp.status_code == 400
        assert '领用原因' in resp.get_json()['message']

    def test_create_special_approver_not_found(self, client, mock_db, login_as_requester, monkeypatch):
        monkeypatch.setattr('app.services.ad_service.search_ad_users', lambda q, limit=20: [])
        resp = client.post('/api/requests/special', json={
            'items': [{'part_number': 'A0001', 'quantity': 2, 'reason_code': 'test'}],
            'approvers': _approvers(),
        })
        assert resp.status_code == 400
        msg = resp.get_json()['message']
        assert '制造主管' in msg and '计划员' in msg and '成本会计' in msg

    def test_ad_search_requires_login(self, client, mock_db):
        resp = client.get('/api/ad/search-user?q=joyce')
        assert resp.status_code == 401

    def test_ad_search_empty_query(self, client, mock_db, login_as_requester):
        resp = client.get('/api/ad/search-user?q=')
        assert resp.status_code == 200
        assert resp.get_json()['data'] == []

    def test_ad_search_returns_users(self, client, mock_db, login_as_requester, monkeypatch):
        users = [{'display_name': 'Joyce Chen', 'account': 'joyce.chen', 'email': 'joyce.chen@nai-group.com'}]
        monkeypatch.setattr('app.services.ad_service.search_ad_users', lambda q, limit=20: users)
        resp = client.get('/api/ad/search-user?q=joyce')
        assert resp.status_code == 200
        assert resp.get_json()['data'] == users

    def test_ad_search_ldap_error_returns_500(self, client, mock_db, login_as_requester, monkeypatch):
        def boom(q, limit=20):
            raise RuntimeError('LDAP connect timeout')
        monkeypatch.setattr('app.services.ad_service.search_ad_users', boom)
        resp = client.get('/api/ad/search-user?q=joyce')
        assert resp.status_code == 500
        body = resp.get_json()
        assert body['success'] is False and 'AD 查询失败' in body['message']
