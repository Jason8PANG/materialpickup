#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""迁移脚本：特殊领用物料申请（幂等，可重复执行）

  - ① kr_special_reason  领用原因字典（预置 6 条）
  - ② kr_reason_code      Infor Reason Code（预置 25 条）
  - ③ kr_request_approval 多级并行审批（3 角色各一行）
  - ④ kr_request_item ADD COLUMN reason_code（不存在才加）

用法:
    python scripts/migrate_special_issue.py
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.models import get_db_connection  # noqa: E402

CREATE_SPECIAL_REASON = """
CREATE TABLE IF NOT EXISTS kr_special_reason (
  id        BIGINT AUTO_INCREMENT PRIMARY KEY,
  code      VARCHAR(32)  NOT NULL UNIQUE,
  name_zh   VARCHAR(64)  NOT NULL,
  name_en   VARCHAR(64)  NULL,
  sort_no   INT          NOT NULL DEFAULT 0,
  enabled   TINYINT      NOT NULL DEFAULT 1,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

CREATE_REASON_CODE = """
CREATE TABLE IF NOT EXISTS kr_reason_code (
  id                   BIGINT AUTO_INCREMENT PRIMARY KEY,
  code                 VARCHAR(16)  NOT NULL UNIQUE,
  description          VARCHAR(128) NOT NULL,
  inventory_adjustment VARCHAR(16)  NULL COMMENT '科目',
  unit_code_1          VARCHAR(16)  NULL,
  sort_no              INT NOT NULL DEFAULT 0,
  enabled              TINYINT NOT NULL DEFAULT 1,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

CREATE_REQUEST_APPROVAL = """
CREATE TABLE IF NOT EXISTS kr_request_approval (
  id            BIGINT AUTO_INCREMENT PRIMARY KEY,
  request_id    INT NOT NULL,
  role_code     VARCHAR(32) NOT NULL COMMENT 'manufacturing_supervisor/planner/cost_accountant',
  role_name     VARCHAR(64) NOT NULL COMMENT '制造主管/计划员/成本会计',
  approver_name VARCHAR(64) NOT NULL COMMENT '申请人输入的名字',
  ad_account    VARCHAR(64) NULL COMMENT 'AD sAMAccountName',
  email         VARCHAR(128) NULL,
  status        VARCHAR(16) NOT NULL DEFAULT 'pending' COMMENT 'pending/approved/rejected',
  token         VARCHAR(64) NULL COMMENT '邮件审批令牌',
  approve_time  DATETIME NULL,
  comment       VARCHAR(500) NULL,
  created_at    DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at    DATETIME NULL,
  UNIQUE KEY uk_req_role (request_id, role_code),
  KEY idx_token (token)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

# 预置领用原因字典（code, name_zh, name_en, sort_no）
PRESET_SPECIAL_REASONS = [
    ('test', '测试', 'Test', 10),
    ('sample', '样品', 'Sample', 20),
    ('repair', '维修', 'Repair', 30),
    ('defect_analysis', '不良分析', 'Defect Analysis', 40),
    ('temp_shortage', '临时缺料', 'Temporary Shortage', 50),
    ('other', '其他', 'Other', 90),
]

# 预置 Infor Reason Code（code, description, inventory_adjustment, unit_code_1, sort_no）
# 逐条照抄需求附件截图：inventory_adjustment = "Inventory Adjustment"，unit_code_1 = "Unit Code 1"
PRESET_REASON_CODES = [
    ('C1N', 'NDC CONSIGNMENT ADJ IN', '140770', None, 10),
    ('C2N', 'NDC CONSIGNMENT ADJ OUT', '140770', None, 20),
    ('C3', 'CONSUMABLE USE', '503100', '2080', 30),
    ('C3N', 'NDC CONSUMABLE USE', '503100', '2080', 40),
    ('CC', 'Physical/Cycle Count Adjustment', '505100', None, 50),
    ('CI', 'Consignment - In From Vendor', '140775', None, 60),
    ('CO', 'Inventory - Consignment Out', '140770', None, 70),
    ('CON', 'Consumables', '503100', None, 80),
    ('ENG', 'ENGINEERING TESTS', '532530', '4100', 90),
    ('ET', 'Qc/Engineering Testing And Inspection', '532530', None, 100),
    ('OBS', 'Excess And Obsolete Inventory Expense', '505300', None, 110),
    ('P1', 'PHYSICAL/CYCLE COUNT', '505100', None, 120),
    ('P1N', 'NDC PHYSICAL/CYCLE COUNT', '505100', None, 130),
    ('P2', 'OBSOLESCENCE', '500740', None, 140),
    ('PI', 'Inventory Adjustment', '500499', None, 150),
    ('PRQ', 'ADJ REQUESTED FOR FLOOR USE', '500050', None, 160),
    ('PT', 'Interplant Offset', '300310', None, 170),
    ('S1', 'Scrap-Supplier', '500710', None, 180),
    ('S2', 'Scrap-Workmanship', '500720', None, 190),
    ('S3', 'Scrap-Remnants', '500730', None, 200),
    ('S4', 'Scrap-Other', '500740', None, 210),
    ('S5', 'Scrap-Engineering', '500750', None, 220),
    ('S6', 'Scrap-Rma Finished Good', '500760', None, 230),
    ('S7', 'Rework / Repair', '500780', None, 240),
    ('T1', 'IINTERPLANT TRANSFER', '300310', None, 250),
]


def _column_exists(cursor, table, column):
    cursor.execute(
        "SELECT COUNT(*) AS c FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s",
        (table, column),
    )
    return int(cursor.fetchone()['c']) > 0


def ensure_schema():
    """建表 + 补列 + 灌预置数据（全部幂等）"""
    with get_db_connection() as db:
        cursor = db.cursor()

        # ① 领用原因字典
        cursor.execute(CREATE_SPECIAL_REASON)
        cursor.executemany(
            "INSERT IGNORE INTO kr_special_reason (code, name_zh, name_en, sort_no) "
            "VALUES (%s, %s, %s, %s)",
            PRESET_SPECIAL_REASONS,
        )

        # ② Infor Reason Code
        cursor.execute(CREATE_REASON_CODE)
        cursor.executemany(
            "INSERT IGNORE INTO kr_reason_code "
            "(code, description, inventory_adjustment, unit_code_1, sort_no) "
            "VALUES (%s, %s, %s, %s, %s)",
            PRESET_REASON_CODES,
        )

        # ③ 多级并行审批
        cursor.execute(CREATE_REQUEST_APPROVAL)

        # ④ 明细表 reason_code 列
        added_reason_code = False
        if not _column_exists(cursor, 'kr_request_item', 'reason_code'):
            cursor.execute(
                "ALTER TABLE kr_request_item ADD COLUMN reason_code VARCHAR(32) NULL "
                "COMMENT '特殊领用原因 code（kr_special_reason.code）'"
            )
            added_reason_code = True

        db.commit()

        # 统计
        cursor.execute("SELECT COUNT(*) AS c FROM kr_special_reason")
        n_reason = int(cursor.fetchone()['c'])
        cursor.execute("SELECT COUNT(*) AS c FROM kr_reason_code")
        n_code = int(cursor.fetchone()['c'])
        cursor.close()

    return {
        'special_reason_count': n_reason,
        'reason_code_count': n_code,
        'reason_code_column_added': added_reason_code,
    }


def main():
    stats = ensure_schema()
    print(f"kr_special_reason: {stats['special_reason_count']} 条")
    print(f"kr_reason_code: {stats['reason_code_count']} 条")
    print(f"kr_request_item.reason_code 新增列: {'是' if stats['reason_code_column_added'] else '已存在'}")
    print('迁移完成')


if __name__ == '__main__':
    main()
