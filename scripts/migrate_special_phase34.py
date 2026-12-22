#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""迁移脚本：特殊领用/退库 阶段 3+4（幂等，可重复执行）

  - kr_material_request ADD COLUMN reason_code VARCHAR(16) NULL
    （仓库备料完成时所选的 Infor Reason Code，用于详情/列表展示与撤回留痕）

用法:
    python scripts/migrate_special_phase34.py
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.models import get_db_connection  # noqa: E402


def _column_exists(cursor, table, column):
    cursor.execute(
        "SELECT COUNT(*) AS c FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s",
        (table, column),
    )
    return int(cursor.fetchone()['c']) > 0


def ensure_schema():
    with get_db_connection() as db:
        cursor = db.cursor()
        if not _column_exists(cursor, 'kr_material_request', 'reason_code'):
            cursor.execute(
                "ALTER TABLE kr_material_request "
                "ADD COLUMN reason_code VARCHAR(16) NULL COMMENT '备料完成所选 Infor Reason Code'"
            )
            print('[+] kr_material_request.reason_code 已新增')
        else:
            print('[=] kr_material_request.reason_code 已存在，跳过')
        db.commit()
        cursor.close()


if __name__ == '__main__':
    ensure_schema()
    print('迁移完成')
