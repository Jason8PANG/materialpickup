# 最小包装申请单 · 外部系统对接指南（面向 AI Agent）

> 读者：对接方开发者 / AI Agent。目标：读完后无需提问即可独立发起申请并跟踪结果。
> 版本基线：2026-11-24（接口行为以代码为准，所有结论标注 `（源：文件:行号）`）。

## 0. 30 秒速览

调用一个 HTTP POST 接口，传「物料号 + 数量」即可创建一张**免审批**的最小包装申请单，单价/库存由服务端查 CSI 自动补全，返回单号 `id`。

```bash
curl -s -X POST http://<base_url>/api/external/minpack-request \
  -H "Content-Type: application/json" \
  -H "X-API-Key: NAI-WIPTRACK-2026" \
  -H "X-Site-Ref: 310" \
  -d '{"requester":"mes-agent","is_urgent":0,"remark":"","items":[{"part_number":"A080507","quantity":5}]}'
```

实测响应（HTTP **200**，不是 201，源：app/routes/external.py:1135-1139）：

```json
{"success": true, "id": 3826, "message": "最小包装申请已创建，仓库将开始备料"}
```

要点：**只有 3 个字段必懂**——`X-API-Key`、`X-Site-Ref`、`items[]`；其余全有默认值。**无幂等键，禁止盲目重试**（见 §5）。

## 1. 业务流程与状态

```mermaid
stateDiagram-v2
    [*] --> pending_prep: 外部接口创建（免审批）
    pending_prep --> prepping: 仓库开始备料
    prepping --> ready_pickup: 备料完成
    prepping --> short: 缺料
    short --> prepping: 缺料恢复
    ready_pickup --> completed: 取料签字（终态）
```

| 状态值 | 中文标签 | 是否终态 | 说明 |
|---|---|---|---|
| `pending_prep` | 待备料 | 否 | **创建后的初始状态**（源：app/services/minpack_service.py:38-44） |
| `prepping` | 备料中 | 否 | 仓库点「开始备料」（源：app/routes/warehouse.py:158） |
| `short` | 缺料 | 否 | 备料发现缺料（源：app/routes/warehouse.py:405） |
| `ready_pickup` | 待取料 | 否 | 备料完成（源：app/routes/warehouse.py:252） |
| `completed` | 已完成 | **是** | 取料签字（源：app/routes/warehouse.py:449） |

标签全集见 app/models/__init__.py:58-63；`pending_return`/`confirmed` 属退料单、`rejected`/`pending_approval` 属审批流，**minpack 单不会出现**。

## 2. 鉴权与站点

| Header | 必填 | 取值 | 失败结果 |
|---|---|---|---|
| `X-API-Key` | 是 | 与 `Config.EXTERNAL_API_KEY` 全等（源：app/routes/external.py:51-55） | 401 `{"success":false,"error":"API Key 无效"}` |
| `X-Site-Ref` | 是 | `310`（苏州）/ `410`（槟城）；也接受 `NAIGROUP_PRD_310` 等公司码（源：app/routes/external.py:58-78、app/config.py:131-140） | 400 `{"success":false,"error":"缺少或无效的站点标识（X-Site-Ref），可选站点: 310, 410"}` |
| `Content-Type` | 是 | `application/json` | 缺省时 body 解析为空 → 400 `items 不能为空`（实测） |

- HTTP 头名大小写不敏感（`x-api-key` 同样有效），但**别用 query 传 key**，代码只读 header（源：external.py:52）。
- 站点取值优先级：`X-Site-Ref` > query `site` > JSON body `site`（源：external.py:91-96）。**站点决定 CSI 公司上下文**（`CSIClient(siteref=site)`，源：external.py:1000）；传错站可能拿到 `price=0` 且库存为 NULL 的「假成功」，见 §7.1。
- 当前部署未在 `.env` 覆盖 `EXTERNAL_API_KEY`，实际使用代码默认值 `NAI-WIPTRACK-2026`（源：app/config.py:20）。若带正确 Key 仍返回 401，说明服务端 env 已覆盖：**停止重试并上报运维**，不要穷举试错。

## 3. 创建申请单

`POST /api/external/minpack-request`（源：app/routes/external.py:1053-1139）

### 3.1 请求体

| 字段 | 类型 | 必填 | 约束 | 缺省 |
|---|---|---|---|---|
| `requester` | string | 否 | 最长 64 字符，超长**静默截断**为 64 并打日志（源：external.py:1103-1107） | `"system"` |
| `is_urgent` | int | 否 | 建议仅 `0`/`1`；非数字按 `0` 处理，不做范围钳制（源：external.py:1109-1112） | `0` |
| `remark` | string | 否 | 允许空串；库列为 `text`，无长度限制 | `""` |
| `items` | array | **是** | 非空数组，每项为对象（源：external.py:1073-1075） | 无 |
| `items[].part_number` | string | **是** | strip 后非空；落库列 `varchar(128)`，**>128 字符 → 500**（实测 `(1406, "Data too long ...")`）；不校验物料是否存在 | 无 |
| `items[].quantity` | number | **是** | `float()` 可解析且 `> 0`；四舍五入保留 **4 位小数**；落库 `decimal(12,4)`，上限 `99999999.9999`，超限 → 500（实测 `(1264, "Out of range ...")`） | 无 |

```json
{
  "requester": "mes-agent",
  "is_urgent": 0,
  "remark": "产线补料 2026-11-24",
  "items": [
    {"part_number": "A080507", "quantity": 5},
    {"part_number": "G130349", "quantity": 1.5}
  ]
}
```

### 3.2 字段约束（逐条来自校验代码）

1. `items` 缺失 / 非数组 / 空数组 → 400 `items 不能为空`（external.py:1073-1075）
2. 明细项不是对象 → 400 `第{i}行格式错误`，`i` 从 1 开始（external.py:1080-1081）
3. `part_number` 缺失或全空白 → 400 `第{i}行缺少 part_number`（external.py:1082-1084）
4. `quantity` 缺失、`null` 或空串 `""` → 400 `第{i}行缺少 quantity`（external.py:1085-1087）
5. `quantity` 非数字（如 `"abc"`、`true`、数组）→ 400 `第{i}行 quantity 必须为数字`（external.py:1088-1091）
6. `quantity <= 0` → 400 `第{i}行 quantity 必须大于0`（external.py:1092-1093）
7. `quantity` 传字符串数字（如 `"5"`）**合法**，代码走 `float()`（external.py:1089）
8. 单次明细条数无上限校验，但**每多一个不同物料多一次 CSI 查询**（见 §3.5、§7）
9. 一次请求内**同物料（大小写不敏感）自动合并**，详见 §3.5

### 3.3 响应

成功（HTTP 200）：

```json
{"success": true, "id": 3826, "message": "最小包装申请已创建，仓库将开始备料"}
```

- 单号字段是 **`id`**（整数），无 `request_id` 字段（源：external.py:1135-1139）。
- 失败统一 `{"success": false, "error": "<message>"}`，`4xx` 用 `error` 键；本路由的 `500` 也用 `error` 键（external.py:1133），但**框架级 500 用 `message` 键**（app/__init__.py:230-232）——判断失败请同时读 `error` 与 `message`。

### 3.4 可复制 curl（实测，示例物料请替换）

```bash
curl -s -w "\nHTTP=%{http_code} TIME=%{time_total}\n" \
  -X POST http://127.0.0.1:5001/api/external/minpack-request \
  -H "Content-Type: application/json" \
  -H "X-API-Key: NAI-WIPTRACK-2026" \
  -H "X-Site-Ref: 310" \
  -d '{"requester":"DOCGEN-TEST-AGENT","is_urgent":0,"remark":"[DOCGEN] 验证单","items":[{"part_number":"A080507","quantity":5}]}'
```

真实返回（2026-11-24 本机实测，单号已清理）：

```json
{"id": 3826, "message": "最小包装申请已创建，仓库将开始备料", "success": true}
```

`HTTP=200 TIME=7.19`（1 个物料约 7 秒，含 CSI 补全 + 单位回填）。可选真实物料号（同库取样）：`A080507`、`G130349`、`C081028`、`H030161`、`D070977`、`N010073`。

### 3.5 自动补全行为（调用方无需提供 price/库存）

- `_enrich_minpack_items` 并发查 CSI（默认 8 线程），每物料 2 次 IDO：`SLItemLocs`（库存）+ `ue_GDL_SLItems`（单位成本）（源：external.py:981-1050）。
- **调用方传了 `price` / `stock_qty` / `stock_loc` 也会被覆盖**：规范化阶段只保留 `part_number` 与 `quantity`（源：external.py:1095-1098）。实测传 `price=999/stock_qty=999999/stock_loc=FAKE`，落库仍是 CSI 真实值。
- 库位口径：排除库位名含 `floor` 的行，其余按 `QtyOnHand` 累加（源：external.py:1010-1017）。
- 查不到 / CSI 异常：`price=0`、`stock_qty=NULL`、`stock_loc=NULL`，**不阻断建单**（源：external.py:998-1005、1020-1021）。实测 `C081028` 有单价 0.775 但无可用库位 → 库存两列为 NULL。
- `stock_loc` 是**多库位拼接串**，成交价与数量无关：单库位 `RM-D060(10000.0)`；多库位 `RM-X000(4.0), STOCK(374.0)`（真实样例）。
- 建单后还会并发查一次 CSI 单位写入 `kr_request_item.unit`，失败不影响建单（源：minpack_service.py:90-114）；因此 `unit` 可能为 `NULL`。

## 4. 查询与跟踪

**事实：当前没有对外查询接口。** `external.py` 全量路由（151~1339 行）中无申请单查询；唯一能读单的是 `GET /api/requests/<id>`，它强制校验登录 session（源：app/routes/request_bp.py:280-284，未登录返回 401 `未登录`）。`GET /api/requests/check-duplicate-part` 同样需要 session（源：request_bp.py:637-642）。

可行的替代路径：

1. **推荐**：调用方持久化 `id` + 业务单号 + `requester`，人工在系统页面 `http://<base_url>/request/<id>` 或 `/kanban` 查看状态与备料结果（需登录）。
2. 若业务必须自动闭环，需要我方新增 `GET /api/external/minpack-request/<id>`（建议返回 `id/siteref/status/status_label/request_time/items[]/logs[]`）。**该接口目前不存在，调用会得到 404**，不要在对接代码里先写死。
3. **库存预检可自动做**：`GET /api/external/part-stock/<part>`（源：external.py:911-975），可用于下单前判断「有无库存」：

```bash
curl -s "http://<base_url>/api/external/part-stock/A080507" \
  -H "X-API-Key: NAI-WIPTRACK-2026" -H "X-Site-Ref: 310"
```

```json
{"success":true,"data":{"item":"A080507","unit":"FT","floor_qty":5729.0,"other_qty":10000.0,
 "total_on_hand":15729.0,"floor_locations":[{"location":"FLOOR-Core","qty":5729.0}],
 "other_locations":[{"location":"RM-D060","qty":10000.0}]}}
```

- **轮询建议（仅用于人工/页面跟踪，接口侧无自动能力）**：首次查询 ≥2 分钟后，间隔 1~5 分钟，上限 24 小时；见到 `completed` 视为成功终态，`short` 视为「仓库缺料，等待人工」并暂停重试。**不要靠重复 POST 来探测状态**（会重复建单）。
- `pending_prep` 停留很久属正常（实测库内 91 张 minpack 单长期停留该状态，等仓库动手），不要因此重建。

## 5. 幂等与去重

**没有幂等键**：创建接口不读任何 `Idempotency-Key` / 业务去重字段（源：external.py:1053-1139，全文无幂等逻辑），重复 POST 会建多张单。

调用方必须自己保证：

1. 业务侧维护唯一键（如「MES 领料需求号」），**同一需求只调用一次**；调用前本地落库「已提交」状态。
2. 调用超时/断网时**不要立即重试**——先记录 `pending_unknown`，由人工在 `/kanban` 核对最大单号附近是否已生成，再决定是否重发。
3. 服务端无对外查重接口可替代（`check-duplicate-part` 需 session，源：request_bp.py:637-642），因此去重责任 100% 在调用方。

## 6. 错误码与处理矩阵

| 触发条件 | HTTP | message（原文） | 源 | Agent 该怎么做 |
|---|---|---|---|---|
| 缺 `X-API-Key` / Key 不符 | 401 | `API Key 无效` | external.py:51-55 | **不重试**；校验配置后上报（Key 可能被 env 覆盖） |
| `X-Site-Ref` 缺失/非法（如 `999`） | 400 | `缺少或无效的站点标识（X-Site-Ref），可选站点: 310, 410` | external.py:100、103-108 | 改参为 `310`/`410` 后重试 1 次；仍失败则上报 |
| body 非 JSON / 缺 `Content-Type` / `items` 缺失或空 | 400 | `items 不能为空` | external.py:1073-1075 | 改参重试（检查 `Content-Type: application/json`） |
| 明细项不是对象 | 400 | `第{i}行格式错误` | external.py:1080-1081 | 改参重试 |
| 明细缺 `part_number` | 400 | `第{i}行缺少 part_number` | external.py:1082-1084 | 改参重试 |
| 明细缺 `quantity`（`null`/`""`） | 400 | `第{i}行缺少 quantity` | external.py:1085-1087 | 改参重试 |
| `quantity` 非数字 | 400 | `第{i}行 quantity 必须为数字` | external.py:1088-1091 | 改参重试 |
| `quantity <= 0` | 400 | `第{i}行 quantity 必须大于0` | external.py:1092-1093 | 改参重试 |
| `part_number` >128 字符 | 500 | `创建最小包装申请失败: (1406, "Data too long for column 'part_number' at row 1")` | external.py:1132-1133（实测） | 截断/修正物料号后重试；此分支**不会**留下半张单 |
| `quantity` > 99999999.9999 | 500 | `创建最小包装申请失败: (1264, "Out of range value for column 'quantity' at row 1")` | 同上（实测） | 修正数量后重试 |
| 数据库不可达 / 其它 DB 异常 | 500 | `创建最小包装申请失败: <原始异常>` 或框架级 `服务器内部错误: ...` | external.py:1132-1133 / app/__init__.py:230-232 | 退避重试最多 2 次（间隔 5s/30s）；仍失败上报，**不要无限重试** |
| 用 GET 调该地址 | 405 | 空 body（Flask 默认） | 实测 | 改 POST |
| 业务需要「查询单状态」 | 404 | 无此接口 | §4 | 走人工/页面；不要尝试伪造 session |

## 7. 常见坑与最佳实践

1. **站点与 `X-Site-Ref` 不匹配**：站点决定查询用的 CSI 公司上下文（源：external.py:1000 `CSIClient(siteref=site)`），物料若未在该站点公司维护，补全拿不到值，单**照样建成功**但 `price=0`、库存 NULL——肉眼像「成功」，实际仓库在该站点无此料。实测 `A080507` 在 310、410 都存在，所以「跨站也能查到」不能作为站点传对的证据；请按物料实际所属工厂传站。
2. **物料号大小写**：合并逻辑按 `upper()` 判重（minpack_service.py:52-55），落库**保留首次出现的写法**（minpack_service.py:65）——传 `a080507` 就存 `a080507`。建议统一大写，避免同物料在两个请求里写法不一致导致「看起来重复」。
3. **`quantity` 小数位**：服务端 `round(...,4)`（external.py:1089、1097），第 5 位起四舍五入；库列 `decimal(12,4)`。传 `1.23456` 落库 `1.2346`，不要用落库值反推输入。
4. **接口耗时**：补全是同步 CSI 调用。实测 1 物料 7.19s、4 物料 5.17s；6 物料日志记录 5.95s（external.py:1049 日志「minpack 补全 6 项物料…耗时 5.95s」）。**客户端超时请设 ≥30s**，并把重试策略做在「未收到响应」的幂等保护之下（见 §5）。
5. **明细条数 ≠ 传入条数**：同单同物料合并，`len(items)` 可能大于落库行数（实测 3 条入参 → 2 条明细）。核对请用 `id` 建单成功 + 物料集合，不要用条数。
6. **操作日志里也是「传入条数」**：`SUBMIT_MINPACK` 的 detail 写的是 `len(items)`（external.py:1123-1129），实测 3 项入参写「3项物料」，实际明细 2 条——不要拿日志核对明细。
7. **物料不存在不报错**：`ZZ_NOT_EXIST_9X` 也能建单（`price=0`、库存 NULL、`unit=NULL`）。建议下单前先调 `part-stock` 预检，或至少对 `price=0` 的明细做人工复核。
8. **`requester` 决定谁能取消**：取消接口要求 `requester == 登录用户名` 或 admin，且只允许 `pending_prep` 状态，取消是逻辑删除 `is_deleted=1`（源：request_bp.py:228-275）。外部传 `system` / 系统账号名后，业务人员无法自行取消，只能由 admin 处理——建议 `requester` 填**真实业务账号**或带业务前缀的值。
9. **无幂等**：见 §5，这是本接口最大的使用风险点。
10. **不要在请求体里传 `price`/`stock_qty`/`stock_loc`**：会被静默覆盖，徒增困惑（external.py:1094-1098）。

## 8. 完整样例（中文备注）

```bash
curl -s -X POST http://<base_url>/api/external/minpack-request \
  -H "Content-Type: application/json" \
  -H "X-API-Key: NAI-WIPTRACK-2026" \
  -H "X-Site-Ref: 410" \
  -d '{
        "requester": "mes.agent",
        "is_urgent": 1,
        "remark": "线体 A 夜班补料，请 18:00 前备妥",
        "items": [
          {"part_number": "A080507", "quantity": 5},
          {"part_number": "G130349", "quantity": 1.5},
          {"part_number": "a080507", "quantity": 2}
        ]
      }'
```

预期：HTTP 200，返回 `{"success": true, "id": <单号>, "message": "最小包装申请已创建，仓库将开始备料"}`。

落库效果（实测同构）：

- 主表：`request_type='minpack'`、`status='pending_prep'`、`is_urgent=1`、`remark='线体 A 夜班补料，请 18:00 前备妥'`。
- 明细：**2 条**（`A080507` 与 `a080507` 合并为 1 条，数量 `5 + 2 = 7`，物料号保留首次写法）；`price`/`stock_qty`/`stock_loc`/`unit` 均由服务端补全。
- 日志：`kr_operation_log` 一条 `SUBMIT_MINPACK`，detail 为「外部接口创建最小包装申请：3项物料（requester=mes.agent）」。

Agent 判定成功的最小充分条件：`HTTP 200` + `success == true` + `id` 为正整数。三者任一不满足即视为失败，按 §6 处理。
