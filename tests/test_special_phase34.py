# -*- coding: utf-8 -*-
"""阶段 3+4：特殊领用备料入队 sl-misc-issue / 特殊退库入队 sl-misc-receipt /
取消备料撤回（CANCELLED / 已过账报错 / 幂等）/ 页面与菜单。"""

import pytest

from app.services import csi_interface as ci
from app.services.email_service import send_special_prep_email


# ====================================================================== #
#  FakeCursor：按 SQL 语义返回预置数据，并记录 INSERT / UPDATE
# ====================================================================== #
class FakeCursor:
    def __init__(self, items, lots=(), coils=(), csi_rows=(), max_seq=0, existing=()):
        self.items = [dict(i) for i in items]
        self.lots = {int(k): [dict(v) for v in val] for k, val in dict(lots).items()}
        self.coils = {int(k): [dict(c) for c in val] for k, val in dict(coils).items()}
        self.csi_rows = [dict(r) for r in csi_rows]
        self.max_seq = max_seq
        self.existing = [dict(e) for e in existing]
        self.inserts = []
        self.updates = []
        self._rows = []
        self.rowcount = 0

    def execute(self, sql, params=None):
        s = ' '.join(sql.split()).lower()
        params = tuple(params or ())
        if s.startswith('select id, part_number, unit from kr_request_item'):
            self._rows = [dict(i) for i in self.items]
        elif s.startswith('select id, lot_no, qty, loc from kr_request_item_lot'):
            self._rows = [dict(v) for v in self.lots.get(int(params[1]), [])]
        elif s.startswith('select coil_id, lot_no, coil_length, unit, loc from kr_wire_coil'):
            self._rows = [dict(c) for c in self.coils.get(int(params[1]), [])]
        elif 'coalesce(max(line_seq)' in s:
            self._rows = [{'max_seq': self.max_seq}]
        elif s.startswith('select item_id, lot from kr_csi_interface'):
            self._rows = [dict(e) for e in self.existing]
        elif s.startswith('insert into kr_csi_interface'):
            cols = [c.strip().strip('`') for c in sql.split('(', 1)[1].split(')', 1)[0].split(',')]
            vals_raw = sql.split('VALUES', 1)[1].strip()
            if vals_raw.startswith('('):
                vals_raw = vals_raw[1:]
            if vals_raw.endswith(')'):
                vals_raw = vals_raw[:-1]
            vals = []
            # 值段只有 %s / 数字 / '字符串' / NULL，按逗号切分即可
            for tok in vals_raw.split(','):
                tok = tok.strip()
                if tok == '%s':
                    vals.append('__PARAM__')
                elif tok.upper() == 'NULL':
                    vals.append(None)
                elif tok.startswith("'"):
                    vals.append(tok.strip("'"))
                else:
                    vals.append(int(tok))
            rest = list(params)
            rec = {}
            for c, v in zip(cols, vals):
                rec[c] = rest.pop(0) if v == '__PARAM__' else v
            assert not rest, '参数个数与列不一致'
            self.inserts.append(rec)
            self.rowcount = 1
            self._rows = []
        elif s.startswith('select id, status, is_sync from kr_csi_interface'):
            self._rows = [dict(r) for r in self.csi_rows]
        elif s.startswith('update kr_csi_interface set status = \'cancelled\''):
            inflight = ('PENDING', 'QUEUED', 'SUBMITTING')
            n = 0
            for r in self.csi_rows:
                if (r.get('is_sync') == 0 and str(r.get('status') or '').upper() in inflight
                        and str(r.get('api_name') or '') in (ci.API_MISC_ISSUE, ci.API_MISC_RECEIPT)):
                    r['status'] = 'CANCELLED'
                    r['is_sync'] = 2
                    n += 1
            self.updates.append({'sql': sql, 'params': params, 'affected': n})
            self.rowcount = n
            self._rows = []
        else:
            raise AssertionError(f'未预期的 SQL: {sql}')
        return self.rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def close(self):
        pass


def _req(request_type='special_issue', request_id=9999, siteref='310'):
    return {'id': request_id, 'request_type': request_type, 'siteref': siteref}


def _reason(**kw):
    base = {'code': 'S4', 'description': 'Scrap-Other',
            'inventory_adjustment': '500740', 'unit_code_1': None}
    base.update(kw)
    return base


# ====================================================================== #
#  1. 入队 sl-misc-issue / sl-misc-receipt
# ====================================================================== #
class TestEnqueueSpecialMisc:
    def test_issue_enqueues_sl_misc_issue_with_reason_code(self):
        cursor = FakeCursor(
            items=[{'id': 501, 'part_number': 'H030166', 'unit': 'EA'}],
            lots={501: [{'id': 71, 'lot_no': 'LOT-A', 'qty': 4.5, 'loc': 'RM-A01'}]},
        )
        n = ci.enqueue_special_misc(cursor, _req('special_issue'), _reason(), 'warehouse1')

        assert n == 1
        row = cursor.inserts[0]
        assert row['api_name'] == 'sl-misc-issue'
        assert row['request_id'] == 9999 and row['item_id'] == 501
        assert row['item'] == 'H030166' and row['lot'] == 'LOT-A'
        assert float(row['quantity']) == 4.5 and row['um'] == 'EA'
        assert row['to_location'] == 'RM-A01' and row['from_location'] is None
        assert row['reasoncode'] == 'S4'
        assert row['account'] == '500740'
        assert row['unitcode1'] is None
        assert row['warehouse'] == 'C1M1'
        assert row['documentnumber'] == 'MP999901'
        assert row['line_seq'] == 1
        assert row['status'] == 'PENDING' and row['is_sync'] == 0

    def test_return_enqueues_sl_misc_receipt(self):
        cursor = FakeCursor(
            items=[{'id': 502, 'part_number': 'W0303408', 'unit': 'FT'}],
            lots={502: [{'id': 72, 'lot_no': 'LOT-B', 'qty': 10, 'loc': 'RM-B02'}]},
        )
        n = ci.enqueue_special_misc(cursor, _req('special_return'), _reason(), 'warehouse1')

        assert n == 1
        row = cursor.inserts[0]
        assert row['api_name'] == 'sl-misc-receipt'
        assert row['reasoncode'] == 'S4' and row['account'] == '500740'
        assert row['to_location'] == 'RM-B02' and row['lot'] == 'LOT-B'
        assert float(row['quantity']) == 10.0

    def test_unit_code_1_copied_from_reason(self):
        cursor = FakeCursor(
            items=[{'id': 501, 'part_number': 'H030166', 'unit': 'EA'}],
            lots={501: [{'id': 71, 'lot_no': 'LOT-A', 'qty': 1, 'loc': 'RM-A01'}]},
        )
        ci.enqueue_special_misc(
            cursor, _req('special_issue'),
            _reason(code='C3', description='CONSUMABLE USE', inventory_adjustment='503100',
                    unit_code_1='2080'),
            'warehouse1',
        )
        row = cursor.inserts[0]
        assert row['reasoncode'] == 'C3'
        assert row['account'] == '503100'
        assert row['unitcode1'] == '2080'

    def test_multiple_lots_each_one_row_with_increasing_seq(self):
        cursor = FakeCursor(
            items=[{'id': 501, 'part_number': 'H030166', 'unit': 'EA'}],
            lots={501: [
                {'id': 71, 'lot_no': 'LOT-A', 'qty': 2, 'loc': 'RM-A01'},
                {'id': 72, 'lot_no': 'LOT-B', 'qty': 3, 'loc': 'RM-A02'},
            ]},
        )
        n = ci.enqueue_special_misc(cursor, _req('special_issue'), _reason(), 'warehouse1')
        assert n == 2
        assert [r['documentnumber'] for r in cursor.inserts] == ['MP999901', 'MP999902']
        assert [r['line_seq'] for r in cursor.inserts] == [1, 2]
        assert [r['lot'] for r in cursor.inserts] == ['LOT-A', 'LOT-B']

    def test_idempotent_skips_existing_active_row(self):
        cursor = FakeCursor(
            items=[{'id': 501, 'part_number': 'H030166', 'unit': 'EA'}],
            lots={501: [{'id': 71, 'lot_no': 'LOT-A', 'qty': 2, 'loc': 'RM-A01'}]},
            existing=[{'item_id': 501, 'lot': 'LOT-A'}],
        )
        assert ci.enqueue_special_misc(cursor, _req('special_issue'), _reason(), 'w') == 0
        assert cursor.inserts == []

    def test_missing_account_raises(self):
        cursor = FakeCursor(
            items=[{'id': 501, 'part_number': 'H030166', 'unit': 'EA'}],
            lots={501: [{'id': 71, 'lot_no': 'LOT-A', 'qty': 2, 'loc': 'RM-A01'}]},
        )
        with pytest.raises(ValueError) as ei:
            ci.enqueue_special_misc(cursor, _req('special_issue'), _reason(inventory_adjustment=None), 'w')
        assert 'inventory_adjustment' in str(ei.value)

    def test_missing_loc_raises(self):
        cursor = FakeCursor(
            items=[{'id': 501, 'part_number': 'H030166', 'unit': 'EA'}],
            lots={501: [{'id': 71, 'lot_no': 'LOT-A', 'qty': 2, 'loc': None}]},
        )
        with pytest.raises(ValueError) as ei:
            ci.enqueue_special_misc(cursor, _req('special_issue'), _reason(), 'w')
        assert '缺少库位' in str(ei.value)

    def test_no_lots_raises(self):
        cursor = FakeCursor(items=[{'id': 501, 'part_number': 'H030166', 'unit': 'EA'}])
        with pytest.raises(ValueError) as ei:
            ci.enqueue_special_misc(cursor, _req('special_issue'), _reason(), 'w')
        assert '未维护批次' in str(ei.value)

    def test_ab_part_falls_back_to_coil_when_no_lot(self):
        cursor = FakeCursor(
            items=[{'id': 503, 'part_number': 'A123456', 'unit': 'FT'}],
            coils={503: [{'coil_id': 'C001', 'lot_no': 'LOT-C', 'coil_length': 100, 'unit': 'FT', 'loc': 'RM-C01'}]},
        )
        n = ci.enqueue_special_misc(cursor, _req('special_issue', siteref='410'), _reason(), 'w')
        assert n == 1
        assert cursor.inserts[0]['lot'] == 'LOT-C'
        assert cursor.inserts[0]['coil_id'] == 'C001'
        assert float(cursor.inserts[0]['quantity']) == 100.0


# ====================================================================== #
#  2. 取消备料撤回
# ====================================================================== #
class TestCancelSpecialMisc:
    def test_inflight_row_cancelled_not_deleted(self):
        cursor = FakeCursor(
            items=[], csi_rows=[
                {'id': 1, 'api_name': 'sl-misc-issue', 'status': 'PENDING', 'is_sync': 0},
                {'id': 2, 'api_name': 'sl-misc-issue', 'status': 'QUEUED', 'is_sync': 0},
            ],
        )
        n = ci.cancel_special_misc(cursor, _req('special_issue'), 'warehouse1')
        assert n == 2
        assert all(r['status'] == 'CANCELLED' and r['is_sync'] == 2 for r in cursor.csi_rows)

    def test_success_row_blocks_cancel(self):
        cursor = FakeCursor(
            items=[], csi_rows=[
                {'id': 1, 'api_name': 'sl-misc-issue', 'status': 'SUCCESS', 'is_sync': 1},
            ],
        )
        with pytest.raises(ci.CsiAlreadyPostedError) as ei:
            ci.cancel_special_misc(cursor, _req('special_issue'), 'warehouse1')
        assert '已过账无法撤回' in str(ei.value)
        assert cursor.csi_rows[0]['status'] == 'SUCCESS'
        assert cursor.updates == []

    def test_no_rows_is_idempotent(self):
        cursor = FakeCursor(items=[], csi_rows=[])
        assert ci.cancel_special_misc(cursor, _req('special_issue'), 'warehouse1') == 0


# ====================================================================== #
#  3. 备料结果通知邮件
# ====================================================================== #
class TestSpecialPrepEmail:
    def test_withdrawn_email_sent_to_applicant(self, monkeypatch):
        calls = []

        def fake_send(to_email, subject, html_content, **kw):
            calls.append({'to': to_email, 'subject': subject, 'html': html_content, 'kw': kw})
            return True

        monkeypatch.setattr('app.services.email_service.send_email', fake_send)
        ok = send_special_prep_email({
            'request_id': 123,
            'requester': 'worker1',
            'requester_email': 'worker1@test.com',
            'siteref': '310',
            'request_type': 'special_return',
            'reason_code': 'S4',
            'reason_desc': 'Scrap-Other',
            'items': [{'part_number': 'H030166', 'quantity': 2, 'reason_name': '测试'}],
            'operator': 'warehouse1',
        }, stage='withdrawn')
        assert ok is True
        assert len(calls) == 1
        assert calls[0]['to'] == 'worker1@test.com'
        assert '撤回' in calls[0]['subject']
        assert '特殊退库' in calls[0]['subject']
        assert calls[0]['kw']['module'] == 'special_prep'

    def test_empty_email_skips(self):
        assert send_special_prep_email({
            'request_id': 1, 'requester': 'x', 'requester_email': '', 'items': []
        }, stage='prepared') is False


# ====================================================================== #
#  4. 路由权限 / 页面 / 菜单
# ====================================================================== #
class TestSpecialReturnRoutes:
    def test_reason_codes_requires_login(self, client, mock_db):
        assert client.get('/api/reason-codes').status_code == 401

    def test_reason_codes_ok_for_logged_in(self, client, mock_db, login_as_requester):
        resp = client.get('/api/reason-codes')
        assert resp.status_code == 200
        assert resp.get_json()['success'] is True

    def test_create_special_return_requires_requester_role(self, client, mock_db, login_as_supervisor):
        resp = client.post('/api/requests/special-return', json={'items': []})
        assert resp.status_code == 403

    def test_create_special_return_empty_items(self, client, mock_db, login_as_requester):
        resp = client.post('/api/requests/special-return', json={'items': []})
        assert resp.status_code == 400
        assert '至少添加一行' in resp.get_json()['message']

    def test_create_special_return_requires_return_reason(self, client, mock_db, login_as_requester):
        resp = client.post('/api/requests/special-return', json={
            'items': [{'part_number': 'H030166', 'quantity': 1}],
        })
        assert resp.status_code == 400
        assert '退库原因' in resp.get_json()['message']

    def test_cancel_prep_requires_warehouse(self, client, mock_db, login_as_requester):
        resp = client.post('/api/requests/2/cancel-prep')
        assert resp.status_code == 403

    def test_cancel_prep_rejects_non_special(self, client, mock_db, login_as_warehouse):
        resp = client.post('/api/requests/2/cancel-prep')
        assert resp.status_code == 400
        assert '仅特殊领用' in resp.get_json()['message']

    def test_special_page_200(self, client, mock_db, login_as_requester):
        resp = client.get('/request/special/new')
        assert resp.status_code == 200
        assert '特殊领用物料申请' in resp.get_data(as_text=True)

    def test_special_return_page_200_and_menu_order(self, client, mock_db, login_as_requester):
        resp = client.get('/request/special-return/new')
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert '特殊领用物料退库申请' in html
        # 菜单顺序：特殊领用 → 特殊退库
        menu_html = client.get('/kanban').get_data(as_text=True)
        i1 = menu_html.find('href="/request/special/new"')
        i2 = menu_html.find('href="/request/special-return/new"')
        assert i1 != -1 and i2 != -1 and i1 < i2
