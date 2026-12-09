# -*- coding: utf-8 -*-
"""物料号（Part Number）规范化工具。

背景：人工手输物料号时可能输入小写（如 a080179），而 CSI 查询不区分大小写，
导致库里存出大小写混杂的数据，GROUP BY / 精确匹配会分裂。

约定：所有物料号**入库前**、**作为查询条件前**统一走 norm_part()：
    去首尾空格 + 转大写；None/空值原样返回（不会变成 'NONE'/'NULL'）。
"""


def norm_part(v):
    """物料号规范化：strip + upper。

    >>> norm_part(' a080179 ')
    'A080179'
    >>> norm_part(None) is None
    True
    >>> norm_part('')
    ''
    """
    if v is None:
        return None
    if not isinstance(v, str):
        v = str(v)
    return v.strip().upper()
