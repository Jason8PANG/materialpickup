# -*- coding: utf-8 -*-
"""已完成（completed）申请单：批次信息只读（不能新增/修改/删除/实际发放维护）。"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app.routes import warehouse as wh  # noqa: E402


class _Cur:
    def close(self):
        pass


class _DB:
    def cursor(self):
        return _Cur()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _setup(monkeypatch, status):
    req = {'id': 3015, 'siteref': '410', 'status': status, 'request_type': 'normal'}
    item = {'id': 5001, 'part_number': 'E010048', 'quantity': 4}
    user = {'username': 'warehouse1', 'role': 'warehouse', 'siteref': '410'}
    monkeypatch.setattr(wh, 'check_warehouse_or_admin', lambda: (user, None, None))
    monkeypatch.setattr(wh, '_check_request_item', lambda c, rid, iid, u: (req, item, None))
    monkeypatch.setattr(wh, 'get_db_connection', lambda: _DB())
    return req


@pytest.fixture(scope='module')
def flask_app():
    return create_app()


def test_create_item_lot_completed_rejected(flask_app, monkeypatch):
    _setup(monkeypatch, 'completed')
    with flask_app.test_request_context(json={'lot_no': 'LOT-1', 'qty': 1, 'loc': 'RM-A01'}):
        resp, code = wh.create_item_lot(3015, 5001)
    assert code == 400
    assert '只能查看' in resp.get_json()['message']


def test_update_item_lot_completed_rejected(flask_app, monkeypatch):
    _setup(monkeypatch, 'completed')
    with flask_app.test_request_context(json={'lot_no': 'LOT-1', 'qty': 2, 'loc': 'RM-A01'}):
        resp, code = wh.update_item_lot(3015, 5001, 1)
    assert code == 400
    assert '只能查看' in resp.get_json()['message']


def test_delete_item_lot_completed_rejected(flask_app, monkeypatch):
    _setup(monkeypatch, 'completed')
    with flask_app.test_request_context():
        resp, code = wh.delete_item_lot(3015, 5001, 1)
    assert code == 400
    assert '只能查看' in resp.get_json()['message']


def test_non_lot_dispatch_completed_rejected(flask_app, monkeypatch):
    _setup(monkeypatch, 'completed')
    with flask_app.test_request_context(json={'loc': 'RM-A01', 'qty': 1}):
        resp, code = wh.save_non_lot_dispatch(3015, 5001)
    assert code == 400
    assert '只能查看' in resp.get_json()['message']


def test_completed_readonly_helper_prepping_passes():
    assert wh._completed_lot_readonly({'status': 'prepping'}) is None
    assert wh._completed_lot_readonly({'status': None}) is None
    with create_app().test_request_context():
        r = wh._completed_lot_readonly({'status': 'completed'})
        assert r is not None
