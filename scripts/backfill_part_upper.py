# -*- coding: utf-8 -*-
"""历史数据订正：物料号（part_number）统一大写。

背景
----
人工手输申请单时物料号可能存成小写（如申请单 4260 的 b053000 / a080179），
CSI 查询不区分大小写所以功能没坏，但库内大小写混杂会让 GROUP BY / 精确匹配分裂。
本脚本对历史数据做一次性订正（源头规范化已在代码里做：入库/查询前 norm_part）。

订正范围（默认只动这两张主表）
------------------------------
    1. kr_request_item.part_number
    2. kr_wire_coil.part_number

其它含物料号的表（kr_csi_interface / kr_coil_split / kr_job_issue_batch /
kr_cutting_check / kr_return_item / kr_wire_coil_consumption / kr_scrap_reason /
kr_inventory_count_item）**只统计、不订正**，输出小写残留清单供人工决定。

安全措施
--------
  1. 默认 --dry-run：只统计，不写库；
  2. --apply 先写备份 CSV（表名 / 主键 / 原值 / 新值）到项目根
     _part_upper_backfill_<YYYYmmdd_HHMMSS>.csv，再执行 UPDATE；
  3. UPDATE 前做「同键大小写变体」冲突检查（kr_request_item 按 request_id+物料），
     发现冲突直接中止，不写库；
  4. UPDATE 后校验受影响行数与预期一致、两表总行数不变，否则回滚并报错。

用法
----
    python scripts/backfill_part_upper.py            # dry-run（默认，只统计）
    python scripts/backfill_part_upper.py --apply    # 备份 CSV + 真正写库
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

# 需要订正的主表：(表名, 主键列, 物料号列)
TARGETS = [
    ('kr_request_item', 'id', 'part_number'),
    ('kr_wire_coil', 'id', 'part_number'),
]

# 仅统计、不订正的其它含物料号列
SCAN_ONLY = [
    ('kr_csi_interface', 'item'),
    ('kr_job_issue_batch', 'item'),
    ('kr_coil_split', 'part_number'),
    ('kr_cutting_check', 'part_number'),
    ('kr_cutting_check', 'job_part_number'),
    ('kr_inventory_count_item', 'part_number'),
    ('kr_return_item', 'part_number'),
    ('kr_wire_coil_consumption', 'part_number'),
    ('kr_wire_coil_consumption', 'job_part_number'),
    ('kr_scrap_reason', 'part_number'),
    ('kr_scrap_reason', 'job_part_number'),
    ('kr_cutting_ref', 'wire_part'),
    ('kr_cutting_ref', 'finished_part'),
    ('cutting_no_cut_exempt', 'finished_part'),
]


def connect():
    return pymysql.connect(
        host=os.getenv('MYSQL_HOST', '10.0.6.86'),
        port=int(os.getenv('MYSQL_PORT', '33306')),
        user=os.getenv('MYSQL_USER', 'root'),
        password=os.getenv('MYSQL_PASSWORD', ''),
        database=os.getenv('MYSQL_DB', 'materialpickup'),
        charset='utf8mb4',
        cursorclass=DictCursor,
        autocommit=False,
    )


def table_exists(cur, table):
    cur.execute(
        "SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
        (table,)
    )
    return cur.fetchone() is not None


def count_lower(cur, table, col):
    """返回 (小写/混合行数, 总行数)"""
    cur.execute(
        f"SELECT COUNT(*) AS c FROM `{table}` "
        f"WHERE `{col}` IS NOT NULL AND BINARY `{col}` <> BINARY UPPER(`{col}`)"
    )
    lower = cur.fetchone()['c']
    cur.execute(f"SELECT COUNT(*) AS c FROM `{table}`")
    total = cur.fetchone()['c']
    return lower, total


def fetch_lower_rows(cur, table, pk, col):
    cur.execute(
        f"SELECT `{pk}` AS pk_val, `{col}` AS part_val FROM `{table}` "
        f"WHERE `{col}` IS NOT NULL AND BINARY `{col}` <> BINARY UPPER(`{col}`) "
        f"ORDER BY `{pk}`"
    )
    return cur.fetchall()


def check_conflicts(cur, table, hits):
    """同键大小写变体冲突检查。

    kr_request_item：同一 request_id 下若已存在 UPPER 后的物料（另一行），
    转大写后会出现同单两条同物料 → 报冲突（不写库）。
    kr_wire_coil：coil_id 唯一，物料号无唯一约束 → 只做记录，不阻断。
    """
    conflicts = []
    if table != 'kr_request_item':
        return conflicts
    for row in hits:
        cur.execute(
            "SELECT id, part_number FROM kr_request_item "
            "WHERE request_id = (SELECT request_id FROM kr_request_item WHERE id = %s) "
            "AND UPPER(part_number) = UPPER(%s) AND id <> %s",
            (row['pk_val'], row['part_val'], row['pk_val'])
        )
        for other in cur.fetchall():
            conflicts.append({
                'table': table, 'id': row['pk_val'], 'part': row['part_val'],
                'conflict_with_id': other['id'], 'conflict_part': other['part_number'],
            })
    return conflicts


def main():
    ap = argparse.ArgumentParser(description='物料号统一大写：历史数据订正')
    ap.add_argument('--apply', action='store_true',
                    help='真正写库（缺省为 dry-run，只统计不写库）')
    args = ap.parse_args()

    db = connect()
    cur = db.cursor()
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    report = []

    try:
        # ---------- 1. 统计 + 备份 ----------
        plan = {}
        for table, pk, col in TARGETS:
            if not table_exists(cur, table):
                print(f'[跳过] 表 {table} 不存在')
                continue
            lower, total = count_lower(cur, table, col)
            hits = fetch_lower_rows(cur, table, pk, col)
            plan[table] = {'col': col, 'pk': pk, 'hits': hits, 'total': total}
            print(f'{table}.{col}: 小写/混合 {lower} 行 / 总计 {total} 行')

        # ---------- 2. 冲突检查 ----------
        all_conflicts = []
        for table, info in plan.items():
            all_conflicts += check_conflicts(cur, table, info['hits'])
        if all_conflicts:
            print('\n[中止] 发现同键大小写变体冲突，未写库：')
            for c in all_conflicts[:20]:
                print(f"  {c['table']} id={c['id']} {c['part']} ↔ id={c['conflict_with_id']} {c['conflict_part']}")
            db.rollback()
            return 2
        print('冲突检查通过：无同键大小写变体')

        total_hits = sum(len(i['hits']) for i in plan.values())
        if not args.apply:
            print(f'\n[dry-run] 共命中 {total_hits} 行，未写库。加 --apply 执行订正。')
            _scan_other(cur)
            return 0

        if total_hits == 0:
            print('\n没有需要订正的行，退出。')
            _scan_other(cur)
            return 0

        # 备份 CSV
        backup_path = os.path.join(ROOT, f'_part_upper_backfill_{stamp}.csv')
        with open(backup_path, 'w', newline='', encoding='utf-8-sig') as f:
            w = csv.writer(f)
            w.writerow(['table', 'pk_col', 'pk_value', 'part_number_old', 'part_number_new'])
            for table, info in plan.items():
                for row in info['hits']:
                    w.writerow([table, info['pk'], row['pk_val'], row['part_val'],
                                (row['part_val'] or '').strip().upper()])
        print(f'备份已写入: {backup_path}')

        # ---------- 3. 执行订正 ----------
        for table, info in plan.items():
            col = info['col']
            expected = len(info['hits'])
            before_total = info['total']
            cur.execute(
                f"UPDATE `{table}` SET `{col}` = UPPER(`{col}`) "
                f"WHERE `{col}` IS NOT NULL AND BINARY `{col}` <> BINARY UPPER(`{col}`)"
            )
            affected = cur.rowcount
            if affected != expected:
                db.rollback()
                print(f'[回滚] {table} 受影响行数 {affected} != 预期 {expected}，已回滚')
                return 3
            _, after_total = count_lower(cur, table, col)
            if after_total != before_total:
                db.rollback()
                print(f'[回滚] {table} 总行数 {before_total} → {after_total}，已回滚')
                return 3
            report.append((table, col, expected, affected, before_total, after_total))
            print(f'{table}.{col}: 订正 {affected} 行，总行数 {before_total} → {after_total}')

        db.commit()
        print('\n已提交。')
        for table, col, exp, aff, b, a in report:
            (l, _) = count_lower(cur, table, col)
            print(f'校验 {table}.{col}: 订正 {aff}/{exp}，剩余小写 {l} 行')

        _scan_other(cur)
        return 0
    except Exception as e:
        db.rollback()
        print(f'[异常] {e}，已回滚')
        raise
    finally:
        cur.close()
        db.close()


def _scan_other(cur):
    """其它含物料号的表：只列出小写残留，不订正。"""
    print('\n=== 其它含物料号表的小写残留（只统计、不订正，是否订正待人工决定）===')
    any_hit = False
    for table, col in SCAN_ONLY:
        if not table_exists(cur, table):
            continue
        try:
            lower, total = count_lower(cur, table, col)
        except Exception as e:
            print(f'  {table}.{col}: 查询失败 {e}')
            continue
        if lower:
            any_hit = True
            cur.execute(
                f"SELECT `{col}` AS v FROM `{table}` "
                f"WHERE `{col}` IS NOT NULL AND BINARY `{col}` <> BINARY UPPER(`{col}`) "
                f"LIMIT 5"
            )
            samples = [r['v'] for r in cur.fetchall()]
            print(f'  {table}.{col}: {lower} / {total} 行小写，样例 {samples}')
    if not any_hit:
        print('  （无）')


if __name__ == '__main__':
    sys.exit(main() or 0)
