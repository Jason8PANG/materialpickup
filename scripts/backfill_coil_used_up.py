# -*- coding: utf-8 -*-
"""历史数据订正：把「累计消耗 ≥ 期初长度」但状态仍是 in_stock / in_shop 的卷标
落库为 used_up（已耗完）。

背景
----
「已耗完」原先只是前端按剩余量临时算出来的展示态，库内 status 从不更新，
于是页面显示「已耗完」而 CSV 导出仍显示「在车间」（实例 261129004）。
补齐 used_up 状态后，本脚本做一次性历史订正。

判定口径（与 app/services/coil_status.py 完全一致）
--------------------------------------------------
    剩余量(mm) = 期初长度 × 换算系数 - 累计消耗(mm)      ≤ 0 即命中
    期初长度   = COALESCE(initial_length, coil_length)   （initial_length 优先）
    累计消耗   = kr_wire_coil_consumption 中 consume_type IN ('consumption','count_adjust','split_out')
                 （scrap 报废不扣剩余）
    换算系数   = M=1000 / FT=304.8 / CM=10 / IN=25.4，单位未收录 → 跳过不判断

只订正 status IN ('in_stock','in_shop') 的行；
issued（已出库）/ scrapped（报废）/ counting（盘点中）即使剩余 ≤ 0 也不动（计为「跳过非预期状态」）。

安全措施
--------
  1. 默认 --dry-run：只打印统计，不写库；
  2. --apply 先写备份 CSV 到项目根 _coil_used_up_backfill_<YYYYmmdd>.csv
     （coil_id / 原status / 期初 / 累计消耗 / 剩余），再分批 200 条 UPDATE；
  3. UPDATE 带 status IN ('in_stock','in_shop') 条件，执行期间状态被别的流程改过则不覆盖。

用法
----
    python scripts/backfill_coil_used_up.py              # dry-run（默认，只打印）
    python scripts/backfill_coil_used_up.py --apply      # 备份 CSV + 真正写库
"""
import argparse
import csv
import os
import sys
from datetime import datetime

import pymysql
from pymysql.cursors import DictCursor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(ROOT, '.env'))
except ImportError:
    pass

# 与 Config.UNIT_CONVERT_FACTOR 保持一致（不 import app 包，避免触发 Flask 初始化）
UNIT_CONVERT_FACTOR = {'M': 1000, 'FT': 304.8, 'CM': 10, 'IN': 25.4}

TARGET_STATUS = 'used_up'
SOURCE_STATUSES = ('in_stock', 'in_shop')
BATCH_SIZE = 200

SQL_SELECT = """
SELECT c.coil_id, c.status, c.unit, c.initial_length, c.coil_length,
       COALESCE(k.used, 0) AS used_mm
FROM kr_wire_coil c
LEFT JOIN (
    SELECT coil_id, SUM(out_length) AS used
    FROM kr_wire_coil_consumption
    WHERE consume_type IN ('consumption', 'count_adjust', 'split_out')
    GROUP BY coil_id
) k ON k.coil_id = c.coil_id
WHERE c.is_deleted = 0
"""


def _connect():
    return pymysql.connect(
        host=os.getenv('MYSQL_HOST', 'localhost'),
        port=int(os.getenv('MYSQL_PORT', '3306')),
        user=os.getenv('MYSQL_USER', 'root'),
        password=os.getenv('MYSQL_PASSWORD', ''),
        database=os.getenv('MYSQL_DB', 'materialpickup'),
        charset='utf8mb4',
        cursorclass=DictCursor,
    )


def _remain_mm(row):
    """剩余量(mm)；期初缺失 / 单位未收录系数 → None。"""
    base = row['initial_length']
    if base is None:
        base = row['coil_length']
    if base is None:
        return None
    factor = UNIT_CONVERT_FACTOR.get((row.get('unit') or '').strip().upper())
    if not factor:
        return None
    return round(float(base) * factor - float(row.get('used_mm') or 0), 4)


def main():
    ap = argparse.ArgumentParser(description='把耗尽卷标的 status 订正为 used_up（已耗完）')
    ap.add_argument('--apply', action='store_true', help='真正写库（默认 dry-run）')
    ap.add_argument('--dry-run', action='store_true', help='只打印统计、不写库（默认行为）')
    args = ap.parse_args()
    apply_mode = args.apply and not args.dry_run

    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(SQL_SELECT)
        rows = cur.fetchall()

        hits, skipped_status, skipped_unit = [], {}, 0
        for r in rows:
            remain = _remain_mm(r)
            if remain is None:
                skipped_unit += 1
                continue
            if remain > 0:
                continue
            if r['status'] in SOURCE_STATUSES:
                hits.append({**r, 'remain_mm': remain})
            else:
                skipped_status[r['status']] = skipped_status.get(r['status'], 0) + 1

        print(f'[扫描] 卷标 {len(rows)} 条（is_deleted=0）')
        print(f'[命中] 剩余 <= 0 且状态 in_stock/in_shop：{len(hits)} 条'
              f"（in_shop={sum(1 for h in hits if h['status'] == 'in_shop')}，"
              f"in_stock={sum(1 for h in hits if h['status'] == 'in_stock')}）")
        skip_desc = ', '.join(f'{k}={v}' for k, v in sorted(skipped_status.items())) or '无'
        print(f'[跳过] 剩余 <= 0 但非预期状态（issued/scrapped/counting 等）：'
              f'{sum(skipped_status.values())} 条（{skip_desc}）')
        print(f'[跳过] 单位无换算系数 / 期初缺失：{skipped_unit} 条')

        if not hits:
            print('[完成] 无需订正')
            return 0

        if not apply_mode:
            for h in hits[:10]:
                print(f"  - {h['coil_id']} 原状态={h['status']} "
                      f"期初={h['initial_length'] if h['initial_length'] is not None else h['coil_length']} "
                      f"{h['unit'] or ''} 累计消耗={h['used_mm']:g}mm 剩余={h['remain_mm']:g}mm")
            if len(hits) > 10:
                print(f'  ... 其余 {len(hits) - 10} 条省略')
            print('[DRY-RUN] 未写库。加 --apply 执行（会先备份 CSV 再更新）')
            return 0

        # ---- 1. 备份 CSV ----
        stamp = datetime.now().strftime('%Y%m%d')
        backup = os.path.join(ROOT, f'_coil_used_up_backfill_{stamp}.csv')
        with open(backup, 'w', newline='', encoding='utf-8-sig') as f:
            w = csv.writer(f)
            w.writerow(['coil_id', '原status', '期初长度', '单位', '累计消耗mm', '剩余mm'])
            for h in hits:
                w.writerow([
                    h['coil_id'], h['status'],
                    h['initial_length'] if h['initial_length'] is not None else h['coil_length'],
                    h['unit'] or '', f"{h['used_mm']:g}", f"{h['remain_mm']:g}",
                ])
        print(f'[备份] {backup}（{len(hits)} 行）')

        # ---- 2. 分批 UPDATE ----
        ids = [h['coil_id'] for h in hits]
        updated = 0
        for i in range(0, len(ids), BATCH_SIZE):
            chunk = ids[i:i + BATCH_SIZE]
            ph = ','.join(['%s'] * len(chunk))
            cur.execute(
                f"UPDATE kr_wire_coil SET status = %s, updated_at = NOW() "
                f"WHERE coil_id IN ({ph}) AND status IN ('in_stock','in_shop') AND is_deleted = 0",
                [TARGET_STATUS, *chunk]
            )
            updated += cur.rowcount
        conn.commit()
        print(f'[更新] status → {TARGET_STATUS}：{updated} 条')
        print(f'[统计] 命中 {len(hits)} / 更新 {updated} / '
              f'跳过非预期状态 {sum(skipped_status.values())} / 跳过无换算单位 {skipped_unit}')
        if updated != len(hits):
            print(f'[提示] 命中与更新不一致 {len(hits) - updated} 条：'
                  f'执行期间状态被其它流程改动（UPDATE 条件保护已跳过），可重跑补齐')
        return 0
    finally:
        conn.close()


if __name__ == '__main__':
    sys.exit(main())
