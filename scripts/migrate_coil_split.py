"""卷标拆分单表（kr_coil_split）建表迁移

背景
----
车间卷标领用后，因尾数调整 / MRB 料处理 / 品质问题等原因，需要把**部分数量退回仓库**
（默认库位 STOCK）。业务已确认采用「不生成新卷标」方案（方案 C）：

  - 原卷标扣减（写一条 consume_type='split_out' 的消耗流水，out_length 为正值 mm）；
  - 退回的量只记流水，**以后不能再领用**（要再用需重新生成新卷标）；
  - 拆分单本身落在本表 kr_coil_split（谁在什么时候把哪卷拆了多少、为什么、退到哪个库位、
    对应的 CSI 过账行 id），用于追溯与页面查询。

迁移内容（幂等，可重复执行）：
  1. CREATE TABLE IF NOT EXISTS kr_coil_split (...)
  2. 核对列 / 索引是否齐全，缺则补齐
  3. 打印表结构与行数

运行: python scripts/migrate_coil_split.py
说明: 连接参数统一取 app.config.Config（已从项目根目录 .env 载入），脚本内不保存任何凭据。
"""
import os
import sys

import pymysql
from pymysql.cursors import DictCursor

# 允许 `python scripts/migrate_coil_split.py` 直接跑（把项目根目录加入 sys.path）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import Config  # noqa: E402

TABLE = 'kr_coil_split'

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS kr_coil_split (
  id            BIGINT AUTO_INCREMENT PRIMARY KEY,
  siteref       VARCHAR(10)  NOT NULL,
  coil_id       VARCHAR(32)  NOT NULL COMMENT '原卷标号',
  part_number   VARCHAR(64)  NOT NULL,
  lot_no        VARCHAR(64)  NULL,
  unit          VARCHAR(10)  NOT NULL,
  split_qty     DECIMAL(18,4) NOT NULL COMMENT '拆分数量（原始单位）',
  split_mm      DECIMAL(18,4) NOT NULL COMMENT '拆分数量（mm）',
  reason_code   VARCHAR(20)  NOT NULL COMMENT 'tail_adjust/mrb/quality/other',
  reason_text   VARCHAR(255) NULL,
  to_location   VARCHAR(64)  NOT NULL COMMENT '目标库位，默认 STOCK',
  from_location VARCHAR(64)  NULL COMMENT '源库位（卷标车间库位）',
  operator      VARCHAR(64)  NOT NULL,
  csi_row_id    BIGINT NULL COMMENT '关联 kr_csi_interface.id',
  remark        VARCHAR(255) NULL,
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY idx_coil (coil_id),
  KEY idx_site_created (siteref, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

# 表已存在时的兜底补列（老库升级用）：列名 -> ADD COLUMN 片段
NEW_COLUMNS = [
    ('siteref', "ADD COLUMN `siteref` VARCHAR(10) NOT NULL DEFAULT '' COMMENT '站点'"),
    ('coil_id', "ADD COLUMN `coil_id` VARCHAR(32) NOT NULL DEFAULT '' COMMENT '原卷标号'"),
    ('part_number', "ADD COLUMN `part_number` VARCHAR(64) NOT NULL DEFAULT ''"),
    ('lot_no', "ADD COLUMN `lot_no` VARCHAR(64) NULL"),
    ('unit', "ADD COLUMN `unit` VARCHAR(10) NOT NULL DEFAULT ''"),
    ('split_qty', "ADD COLUMN `split_qty` DECIMAL(18,4) NOT NULL DEFAULT 0 COMMENT '拆分数量（原始单位）'"),
    ('split_mm', "ADD COLUMN `split_mm` DECIMAL(18,4) NOT NULL DEFAULT 0 COMMENT '拆分数量（mm）'"),
    ('reason_code', "ADD COLUMN `reason_code` VARCHAR(20) NOT NULL DEFAULT '' "
                    "COMMENT 'tail_adjust/mrb/quality/other'"),
    ('reason_text', "ADD COLUMN `reason_text` VARCHAR(255) NULL"),
    ('to_location', "ADD COLUMN `to_location` VARCHAR(64) NOT NULL DEFAULT 'STOCK' COMMENT '目标库位，默认 STOCK'"),
    ('from_location', "ADD COLUMN `from_location` VARCHAR(64) NULL COMMENT '源库位（卷标车间库位）'"),
    ('operator', "ADD COLUMN `operator` VARCHAR(64) NOT NULL DEFAULT ''"),
    ('csi_row_id', "ADD COLUMN `csi_row_id` BIGINT NULL COMMENT '关联 kr_csi_interface.id'"),
    ('remark', "ADD COLUMN `remark` VARCHAR(255) NULL"),
    ('created_at', "ADD COLUMN `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP"),
]

INDEXES = [
    ('idx_coil', "ADD INDEX `idx_coil` (`coil_id`)"),
    ('idx_site_created', "ADD INDEX `idx_site_created` (`siteref`, `created_at`)"),
]


def get_connection():
    return pymysql.connect(
        host=Config.MYSQL_HOST,
        port=Config.MYSQL_PORT,
        user=Config.MYSQL_USER,
        password=Config.MYSQL_PASSWORD,
        database=Config.MYSQL_DB,
        charset='utf8mb4',
        cursorclass=DictCursor,
    )


def table_exists(cursor, table):
    cursor.execute(
        "SELECT COUNT(*) AS n FROM information_schema.tables "
        "WHERE table_schema = DATABASE() AND table_name = %s",
        (table,)
    )
    return bool(cursor.fetchone()['n'])


def column_exists(cursor, table, column):
    cursor.execute(
        "SELECT COUNT(*) AS n FROM information_schema.columns "
        "WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s",
        (table, column)
    )
    return bool(cursor.fetchone()['n'])


def index_exists(cursor, table, index_name):
    cursor.execute(f"SHOW INDEX FROM `{table}` WHERE Key_name = %s", (index_name,))
    return bool(cursor.fetchall())


def ensure_columns(conn, cursor):
    for name, alter_sql in NEW_COLUMNS:
        if column_exists(cursor, TABLE, name):
            print(f'[SKIP] {TABLE}.{name} 列已存在')
            continue
        cursor.execute(f"ALTER TABLE `{TABLE}` {alter_sql}")
        conn.commit()
        print(f'[OK] {TABLE} 已补列 {name}')


def ensure_indexes(conn, cursor):
    for name, alter_sql in INDEXES:
        if index_exists(cursor, TABLE, name):
            print(f'[SKIP] {TABLE} 索引 {name} 已存在')
            continue
        cursor.execute(f"ALTER TABLE `{TABLE}` {alter_sql}")
        conn.commit()
        print(f'[OK] {TABLE} 已补索引 {name}')


def verify(cursor):
    print(f'\n=== {TABLE} 迁移后核对 ===')
    cursor.execute(f"SHOW FULL COLUMNS FROM `{TABLE}`")
    cols = {row['Field']: row for row in cursor.fetchall()}
    for name, _ in NEW_COLUMNS:
        row = cols.get(name) or {}
        print(f"  {name:<13} {row.get('Type')} "
              f"{'NULL' if row.get('Null') == 'YES' else 'NOT NULL'} "
              f"default={row.get('Default')} comment={row.get('Comment')}")
    missing = [n for n, _ in NEW_COLUMNS if n not in cols]
    print(f"  列齐全: {'是' if not missing else '否 缺 ' + ', '.join(missing)}")
    for name, _ in INDEXES:
        print(f"  索引 {name}: {'存在' if index_exists(cursor, TABLE, name) else '缺失'}")
    cursor.execute(f"SELECT COUNT(*) AS n FROM `{TABLE}`")
    print(f"  当前行数: {cursor.fetchone()['n']}")


def main():
    conn = get_connection()
    try:
        cursor = conn.cursor()
        print('=== kr_coil_split 卷标拆分单建表开始（materialpickup） ===')
        existed = table_exists(cursor, TABLE)
        cursor.execute(CREATE_SQL)
        conn.commit()
        print(f"[{'SKIP' if existed else 'OK'}] {TABLE} "
              f"{'表已存在' if existed else '表已创建'}")
        ensure_columns(conn, cursor)
        ensure_indexes(conn, cursor)
        verify(cursor)
        print('\n=== 迁移完成（幂等：仅建表/补列补索引，未改任何已有数据） ===')
        return 0
    finally:
        conn.close()


if __name__ == '__main__':
    sys.exit(main())
