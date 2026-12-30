# -*- coding: utf-8 -*-
"""生成「库存调整导入模板」Excel（Infor CSI 杂项接口：sl-misc-receipt 入库 / sl-misc-issue 出库）。

用法： python scripts/gen_misc_adjust_template.py
输出： docs/库存调整导入模板.xlsx
"""
import os
import re
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.comments import Comment

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'docs', '库存调整导入模板.xlsx')

# 站点 -> 仓库（与 app/config.py CSI_WAREHOUSE_MAP 一致）
SITE_WAREHOUSE = {'310': 'C1M1', '330': 'C2M1', '410': 'M1M1'}

# 兜底原因代码（连不上库时用；正常从 kr_reason_code 读）
FALLBACK_REASONS = [
    ('C1N', 'NDC CONSIGNMENT ADJ IN', '140770', ''),
    ('C2N', 'NDC CONSIGNMENT ADJ OUT', '140770', ''),
    ('C3', 'CONSUMABLE USE', '503100', '2080'),
    ('C3N', 'NDC CONSUMABLE USE', '503100', '2080'),
    ('CC', 'Physical/Cycle Count Adjustment', '505100', ''),
    ('CI', 'Consignment - In From Vendor', '140775', ''),
    ('CO', 'Inventory - Consignment Out', '140770', ''),
    ('CON', 'Consumables', '503100', ''),
    ('ENG', 'ENGINEERING TESTS', '532530', '4100'),
    ('ET', 'Qc/Engineering Testing And Inspection', '532530', ''),
    ('OBS', 'Excess And Obsolete Inventory Expense', '505300', ''),
    ('P1', 'PHYSICAL/CYCLE COUNT', '505100', ''),
    ('P1N', 'NDC PHYSICAL/CYCLE COUNT', '505100', ''),
    ('P2', 'OBSOLESCENCE', '500740', ''),
    ('PI', 'Inventory Adjustment', '500499', ''),
    ('PRQ', 'ADJ REQUESTED FOR FLOOR USE', '500050', ''),
    ('PT', 'Interplant Offset', '300310', ''),
    ('S1', 'Scrap-Supplier', '500710', ''),
    ('S2', 'Scrap-Workmanship', '500720', ''),
    ('S3', 'Scrap-Remnants', '500730', ''),
    ('S4', 'Scrap-Other', '500740', ''),
    ('S5', 'Scrap-Engineering', '500750', ''),
    ('S6', 'Scrap-Rma Finished Good', '500760', ''),
    ('S7', 'Rework / Repair', '500780', ''),
    ('T1', 'IINTERPLANT TRANSFER', '300310', ''),
]


def load_reasons():
    """从 .env 连 MySQL 读 kr_reason_code（enabled=1）；失败返回兜底列表。"""
    try:
        env = {}
        env_path = os.path.join(ROOT, '.env')
        if not os.path.exists(env_path):
            return FALLBACK_REASONS
        with open(env_path, encoding='utf-8') as f:
            for line in f:
                m = re.match(r'^\s*([A-Z_]+)=(.*)$', line.strip())
                if m:
                    env[m.group(1)] = m.group(2).strip().strip('"').strip("'")
        import pymysql
        conn = pymysql.connect(
            host=env['MYSQL_HOST'], port=int(env.get('MYSQL_PORT') or 3306),
            user=env['MYSQL_USER'], password=env['MYSQL_PASSWORD'],
            database=env['MYSQL_DB'], charset='utf8mb4',
            cursorclass=pymysql.cursors.DictCursor,
        )
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT code, description, inventory_adjustment, unit_code_1 "
                    "FROM kr_reason_code WHERE enabled=1 ORDER BY sort_no, code"
                )
                rows = cur.fetchall()
            if rows:
                return [(r['code'], r['description'] or '',
                         r['inventory_adjustment'] or '', r['unit_code_1'] or '') for r in rows]
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        print('读取 kr_reason_code 失败，使用内置列表:', e)
    return FALLBACK_REASONS


def main():
    reasons = load_reasons()

    wb = Workbook()

    # ---------- 样式 ----------
    FONT_CN = '微软雅黑'
    title_fill = PatternFill('solid', fgColor='1F4E78')
    title_font = Font(name=FONT_CN, size=14, bold=True, color='FFFFFF')
    note_fill = PatternFill('solid', fgColor='D9E2F3')
    note_font = Font(name=FONT_CN, size=10, color='1F1F1F')
    head_fill = PatternFill('solid', fgColor='FFF2CC')
    head_fill_opt = PatternFill('solid', fgColor='E2EFDA')
    head_font = Font(name=FONT_CN, size=10, bold=True, color='1F1F1F')
    cell_font = Font(name=FONT_CN, size=10, color='1F1F1F')
    ex_fill = PatternFill('solid', fgColor='F2F2F2')
    ex_font = Font(name=FONT_CN, size=10, color='595959', italic=True)
    thin = Side(style='thin', color='BFBFBF')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    wrap = Alignment(wrap_text=True, vertical='center', horizontal='left')
    center = Alignment(wrap_text=True, vertical='center', horizontal='center')

    # ============================================================
    # Sheet1 库存调整导入
    # ============================================================
    ws = wb.active
    ws.title = '库存调整导入'

    headers = [
        ('序号', 'no', False),
        ('站点 *\n(site)', 'site', True),
        ('单据号 *\n(documentNumber)', 'documentNumber', True),
        ('调整类型 *\n(api_name)', 'api_name', True),
        ('物料 *\n(item)', 'item', True),
        ('批号\n(lot)', 'lot', False),
        ('数量 *\n(quantity)', 'quantity', True),
        ('单位\n(um)', 'um', False),
        ('库位 *\n(location)', 'location', True),
        ('原因代码 *\n(reasonCode)', 'reasonCode', True),
        ('科目\n(account)', 'account', False),
        ('备注\n(remark)', 'remark', False),
    ]
    ncol = len(headers)
    last_col = 'L'

    # 标题 + 说明（前 6 行）
    notes = [
        '库存调整导入模板 —— 通过 Infor CSI 杂项接口调整库存：sl-misc-receipt（库存增加/盘盈/退库）、sl-misc-issue（库存减少/盘亏/领用）',
        '填写说明：① 每行一条调整，黄色表头（带 *）为必填；② 调整类型只能填 sl-misc-receipt 或 sl-misc-issue；③ 数量必须 > 0（方向由调整类型决定，不要填负数）；'
        '④ 物料须在 Infor 存在（大写）；批号跟踪物料“批号”必填，非批号跟踪可留空；⑤ 库位必须是仓库库位，不能填 Floor*（车间）或 Non-Nettable；'
        '⑥ “原因代码”填 Infor 有效 Reason Code（见「原因代码参考」页），科目可由 Reason Code 自动带出（inventory_adjustment）；⑦ 单据号每条唯一，最长 12 位（建议 ADJ+日期+流水，如 ADJ26123001）。',
        '站点 → 仓库映射：310 → C1M1，330 → C2M1，410 → M1M1（“仓库”未单独列，导入时按站点自动带出）；单据号不能超过 12 位。',
        '示例说明：第 9~11 行为示例数据（灰色斜体），正式使用前请删除示例行再填写；填写完成后请交仓库/IT 导入提交。',
    ]
    ws.merge_cells(f'A1:{last_col}1')
    ws['A1'] = notes[0]
    ws['A1'].font = title_font
    ws['A1'].fill = title_fill
    ws['A1'].alignment = Alignment(wrap_text=True, vertical='center', horizontal='center')
    ws.row_dimensions[1].height = 30

    # 说明 2-4 行（merged）
    note_rows = [
        ('A2', notes[1], 60),
        ('A3', notes[2], 22),
        ('A4', notes[3], 22),
    ]
    for cell, txt, h in note_rows:
        ws.merge_cells(f'A{int(cell[1:])}:{last_col}{int(cell[1:])}')
        ws[cell] = txt
        ws[cell].font = note_font
        ws[cell].fill = note_fill
        ws[cell].alignment = wrap
        ws.row_dimensions[int(cell[1:])].height = h

    # 表头（第 7 行）
    HEAD_ROW = 7
    for i, (label, field, required) in enumerate(headers, 1):
        c = ws.cell(row=HEAD_ROW, column=i, value=label)
        c.font = head_font
        c.fill = head_fill if required else head_fill_opt
        c.alignment = center
        c.border = border
        # 表头批注（鼠标悬停显示说明）
        comment_text = {
            'site': '站点：310（苏州一厂）/ 330（苏州二厂）/ 410（槟城工厂）',
            'documentNumber': '单据号：每条唯一，最长 12 位（如 ADJ26123001）',
            'api_name': '调整类型：sl-misc-receipt=库存增加；sl-misc-issue=库存减少',
            'item': '物料号（Infor Item，大写）',
            'lot': '批号：批号跟踪物料必填；非批号跟踪物料留空',
            'quantity': '数量：必须大于 0；方向由“调整类型”决定，不要填负数',
            'um': '单位（EA/FT/M 等，参考）',
            'location': '库位（仓库库位，不能填 Floor* 车间库位或 Non-Nettable）',
            'reasonCode': '原因代码（Reason Code，见「原因代码参考」页）',
            'account': '科目：可由原因代码自动带出（inventory_adjustment）',
            'remark': '备注（仅内部记录，可选）',
        }.get(field)
        if comment_text:
            c.comment = Comment(comment_text, 'template')
    ws.row_dimensions[HEAD_ROW].height = 34

    # 示例行（第 8~10 行）
    examples = [
        [1, '310', 'ADJ26123001', 'sl-misc-receipt', 'H000052', '', 10, 'EA', 'RM-E081-1', 'PRQ', '500050', '示例：盘盈入库（非批次跟踪，批号留空）'],
        [2, '310', 'ADJ26123002', 'sl-misc-issue', 'A000123', '202509090000131', 2, 'FT', 'RM-C003-1', 'S4', '500740', '示例：盘亏出库（批次跟踪，必须填批号）'],
        [3, '410', 'ADJ26123003', 'sl-misc-receipt', 'A000123', '202509090000131', 5, 'FT', 'RM-B017-4', 'PRQ', '500050', '示例：盘盈入库（批次跟踪）'],
    ]
    for ri, row in enumerate(examples, HEAD_ROW + 1):
        for ci, val in enumerate(row, 1):
            c = ws.cell(row=ri, column=ci, value=val)
            c.font = ex_font
            c.fill = ex_fill
            c.border = border
            c.alignment = center if ci in (1, 2, 4, 7, 8) else wrap

    # 数据验证（第 8 行到第 500 行）
    DV_END = 500
    dv_site = DataValidation(type='list', formula1='"310,330,410"', allow_blank=True,
                             showErrorMessage=True, errorTitle='站点无效', error='站点只能是 310 / 330 / 410')
    ws.add_data_validation(dv_site)
    dv_site.add(f'B{HEAD_ROW + 1}:B{DV_END}')

    dv_api = DataValidation(type='list', formula1='"sl-misc-receipt,sl-misc-issue"', allow_blank=True,
                            showErrorMessage=True, errorTitle='调整类型无效',
                            error='调整类型只能是 sl-misc-receipt（入库）或 sl-misc-issue（出库）')
    ws.add_data_validation(dv_api)
    dv_api.add(f'D{HEAD_ROW + 1}:D{DV_END}')

    dv_qty = DataValidation(type='decimal', operator='greaterThan', formula1='0', allow_blank=True,
                            showErrorMessage=True, errorTitle='数量无效', error='数量必须大于 0')
    ws.add_data_validation(dv_qty)
    dv_qty.add(f'G{HEAD_ROW + 1}:G{DV_END}')

    # 列宽 & 冻结
    widths = [6, 8, 16, 18, 14, 18, 10, 7, 14, 12, 10, 40]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[ws.cell(row=HEAD_ROW, column=i).column_letter].width = w
    ws.freeze_panes = f'A{HEAD_ROW + 1}'

    # ============================================================
    # Sheet2 字段说明
    # ============================================================
    ws2 = wb.create_sheet('字段说明')
    ws2.merge_cells('A1:F1')
    ws2['A1'] = '库存调整导入模板 — 字段说明'
    ws2['A1'].font = title_font
    ws2['A1'].fill = title_fill
    ws2['A1'].alignment = Alignment(vertical='center', horizontal='center')
    ws2.row_dimensions[1].height = 28

    ws2.merge_cells('A2:F2')
    ws2['A2'] = '带 * 为必填列；提交前请核对：数量>0、单据号唯一且≤12位、物料/批号/库位/原因代码在 Infor 中存在。'
    ws2['A2'].font = note_font
    ws2['A2'].fill = note_fill
    ws2['A2'].alignment = wrap

    hdr2 = ['列名（中文）', '系统字段', '是否必填', '填写说明', '示例', '备注']
    for ci, h in enumerate(hdr2, 1):
        c = ws2.cell(row=4, column=ci, value=h)
        c.font = head_font
        c.fill = head_fill
        c.border = border
        c.alignment = center
    rows2 = [
        ('序号', '—', '否', '行序号，方便核对', '1', ''),
        ('站点', 'site', '必填', '310=苏州一厂；330=苏州二厂；410=槟城工厂', '310', '仓库随站点自动：C1M1/C2M1/M1M1'),
        ('单据号', 'documentNumber', '必填', '每条调整唯一；长度 ≤ 12 位', 'ADJ26123001', '重复单据号会被判重复'),
        ('调整类型', 'api_name', '必填', 'sl-misc-receipt=杂项收入（库存增加）；sl-misc-issue=杂项发出（库存减少）', 'sl-misc-receipt', '区分入库/出库'),
        ('物料', 'item', '必填', 'Infor 物料号，大写', 'A000123', ''),
        ('批号', 'lot', '条件必填', '批号跟踪（LotTracked）物料必填；非批号跟踪物料留空', '202509090000131', ''),
        ('数量', 'quantity', '必填', '大于 0；方向由调整类型决定，不要填负数', '10', ''),
        ('单位', 'um', '否', '物料单位（EA/FT/M 等）', 'EA', '仅参考'),
        ('库位', 'location', '必填', '仓库库位；不能是 Floor*（车间）或 Non-Nettable', 'RM-E081-1', ''),
        ('原因代码', 'reasonCode', '必填', 'Infor 有效 Reason Code，见「原因代码参考」页', 'S4', ''),
        ('科目', 'account', '否', '由 Reason Code 自动带出（inventory_adjustment）', '500740', '对应原因代码参考页科目列'),
        ('备注', 'remark', '否', '内部备注/说明', '盘盈调整', '不进入 CSI 接口'),
    ]
    for ri, row in enumerate(rows2, 5):
        for ci, val in enumerate(row, 1):
            c = ws2.cell(row=ri, column=ci, value=val)
            c.font = cell_font
            c.border = border
            c.alignment = wrap if ci in (1, 3, 4, 6) else center
    for i, w in enumerate([14, 16, 10, 46, 18, 26], 1):
        ws2.column_dimensions[ws2.cell(row=4, column=i).column_letter].width = w
    ws2.freeze_panes = 'A5'

    # ============================================================
    # Sheet3 原因代码参考
    # ============================================================
    ws3 = wb.create_sheet('原因代码参考')
    ws3.merge_cells('A1:D1')
    ws3['A1'] = '原因代码（Reason Code）参考 —— 来自系统 kr_reason_code 维护表；\"科目\"列是 Infor 的 Inventory Adjustment'
    ws3['A1'].font = title_font
    ws3['A1'].fill = title_fill
    ws3['A1'].alignment = Alignment(vertical='center', horizontal='center')
    ws3.row_dimensions[1].height = 28
    ws3.merge_cells('A2:D2')
    ws3['A2'] = '模板「原因代码」列填写下表 Reason Code；科目由系统按该表自动带出（无需手填）。如需新增/修改，请在系统「Reason Code 维护」页面维护。'
    ws3['A2'].font = note_font
    ws3['A2'].fill = note_fill
    ws3['A2'].alignment = wrap

    hdr3 = ['Reason Code', '描述 Description', '科目 Account', 'Unit Code 1']
    for ci, h in enumerate(hdr3, 1):
        c = ws3.cell(row=4, column=ci, value=h)
        c.font = head_font
        c.fill = head_fill
        c.border = border
        c.alignment = center
    for ri, (code, desc, acct, uc1) in enumerate(reasons, 5):
        for ci, val in enumerate([code, desc, acct, uc1], 1):
            c = ws3.cell(row=ri, column=ci, value=val)
            c.font = cell_font
            c.border = border
            c.alignment = wrap if ci == 2 else center
    for i, w in enumerate([14, 46, 14, 14], 1):
        ws3.column_dimensions[ws3.cell(row=4, column=i).column_letter].width = w
    ws3.freeze_panes = 'A5'

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    wb.save(OUT)
    print('已生成:', OUT)
    print('原因代码行数:', len(reasons))


if __name__ == '__main__':
    main()
