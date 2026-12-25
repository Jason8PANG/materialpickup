# -*- coding: utf-8 -*-
"""迁移：kr_request_item_lot.lot_no 允许为 NULL（非 lot 跟踪物料的实际发放记录）。

背景：
  非 lot 跟踪物料（SLItems.LotTracked=0）备料时需维护「库位 + 实际发放数量」，
  复用 kr_request_item_lot 存一行 lot_no=NULL, loc=所选库位, qty=发放数量；
  完成备料时 _lot_rows 将其生成 sl-qty-move（lot 为 NULL）。

幂等：lot_no 已可空时直接跳过。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pymysql  # noqa: E402
from pymysql.cursors import DictCursor  # noqa: E402

from app.config import Config  # noqa: E402


def main():
    conn = pymysql.connect(
        host=Config.MYSQL_HOST, port=int(Config.MYSQL_PORT),
        user=Config.MYSQL_USER, password=Config.MYSQL_PASSWORD,
        database=Config.MYSQL_DB, charset='utf8mb4', cursorclass=DictCursor,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT IS_NULLABLE FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = 'kr_request_item_lot' "
                "AND COLUMN_NAME = 'lot_no'",
                (Config.MYSQL_DB,),
            )
            row = cur.fetchone()
            if not row:
                raise SystemExit('kr_request_item_lot.lot_no 不存在，请先初始化表结构')
            if row['IS_NULLABLE'] == 'YES':
                print('kr_request_item_lot.lot_no 已允许 NULL，无需迁移')
                return
            cur.execute(
                "ALTER TABLE kr_request_item_lot "
                "MODIFY COLUMN lot_no VARCHAR(64) NULL COMMENT '批号（非 lot 跟踪物料为 NULL）'"
            )
        conn.commit()
        print('迁移完成：kr_request_item_lot.lot_no 已改为可空')
    finally:
        conn.close()


if __name__ == '__main__':
    main()
