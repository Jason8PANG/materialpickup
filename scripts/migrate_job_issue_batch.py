# -*- coding: utf-8 -*-
"""job-issue 批次分配表迁移（幂等，可重复执行）

  1. 建表 kr_job_issue_batch（外部工单发料「一次申请 → N 条批次行」的头部）
  2. 给 kr_csi_interface 加列 batch_id（先查 information_schema，已存在则跳过）

用法：
    python scripts/migrate_job_issue_batch.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pymysql  # noqa: E402
from pymysql.cursors import DictCursor  # noqa: E402

from app.config import Config  # noqa: E402

CREATE_BATCH_TABLE = """
CREATE TABLE IF NOT EXISTS kr_job_issue_batch (
  id             BIGINT AUTO_INCREMENT PRIMARY KEY,
  siteref        VARCHAR(10)   NOT NULL,
  documentnumber VARCHAR(64)   NOT NULL COMMENT '工单号',
  job            VARCHAR(32)   NOT NULL,
  item           VARCHAR(64)   NOT NULL,
  requested_qty  DECIMAL(18,4) NOT NULL COMMENT '原始申请量',
  allocated_qty  DECIMAL(18,4) NOT NULL COMMENT '已分配（可提交部分）',
  shortage_qty   DECIMAL(18,4) NOT NULL DEFAULT 0 COMMENT '缺口量',
  line_count     INT           NOT NULL DEFAULT 0,
  status         VARCHAR(20)   NOT NULL COMMENT 'allocated/partial/succeeded/failed',
  traceid        VARCHAR(64)   NULL,
  raw_request    JSON          NULL,
  createby       VARCHAR(64)   NULL,
  created_at     DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at     DATETIME      NULL,
  KEY idx_lookup (siteref, job, item, created_at),
  KEY idx_doc (siteref, documentnumber)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

ADD_BATCH_ID_COLUMN = (
    "ALTER TABLE kr_csi_interface ADD COLUMN batch_id BIGINT NULL "
    "COMMENT '关联 kr_job_issue_batch.id'"
)
ADD_BATCH_ID_INDEX = "ALTER TABLE kr_csi_interface ADD KEY idx_batch (batch_id)"


def _column_exists(cur, table, column):
    cur.execute(
        "SELECT COUNT(*) AS n FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s",
        (table, column),
    )
    return int((cur.fetchone() or {}).get('n') or 0) > 0


def _index_exists(cur, table, index):
    cur.execute(
        "SELECT COUNT(*) AS n FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND INDEX_NAME = %s",
        (table, index),
    )
    return int((cur.fetchone() or {}).get('n') or 0) > 0


def main():
    conn = pymysql.connect(
        host=Config.MYSQL_HOST, port=Config.MYSQL_PORT,
        user=Config.MYSQL_USER, password=Config.MYSQL_PASSWORD,
        database=Config.MYSQL_DB, charset='utf8mb4', cursorclass=DictCursor,
        autocommit=True,
    )
    cur = conn.cursor()
    try:
        cur.execute(CREATE_BATCH_TABLE)
        print('[OK] 表 kr_job_issue_batch 已就绪')

        if _column_exists(cur, 'kr_csi_interface', 'batch_id'):
            print('[SKIP] kr_csi_interface.batch_id 已存在')
        else:
            cur.execute(ADD_BATCH_ID_COLUMN)
            print('[OK] 已加列 kr_csi_interface.batch_id')

        if _index_exists(cur, 'kr_csi_interface', 'idx_batch'):
            print('[SKIP] 索引 idx_batch 已存在')
        else:
            cur.execute(ADD_BATCH_ID_INDEX)
            print('[OK] 已加索引 idx_batch(batch_id)')

        cur.execute('SHOW CREATE TABLE kr_job_issue_batch')
        print(cur.fetchone()['Create Table'])
    finally:
        cur.close()
        conn.close()


if __name__ == '__main__':
    main()
