/* ==========================================================
 * 线卷全库存管理 - 前端交互
 * 卷标信息录入弹窗 / 出库登记弹窗 / 标签预览
 * 依赖：main.js 中的 apiGet/apiPost/showToast/escapeHtml
 * ========================================================== */

// 批次号比对 warning 视觉（浅黄色边框）：内联注入样式，不动其他文件
(function () {
    if (typeof document === 'undefined') return;
    var s = document.createElement('style');
    s.textContent = '.coil-lot-input.is-warning{border-color:#ffc107 !important;' +
                    'box-shadow:0 0 0 0.2rem rgba(255,193,7,.25) !important;}' +
                    /* 用 Select2 时原始 <select> 被隐藏，状态色改到它的容器上 */
                    '.coil-lot-input.is-warning + .select2-container .select2-selection{border-color:#ffc107 !important;box-shadow:0 0 0 0.2rem rgba(255,193,7,.25) !important;}' +
                    '.coil-lot-input.is-invalid + .select2-container .select2-selection{border-color:#dc3545 !important;}' +
                    '.coil-lot-input.is-valid + .select2-container .select2-selection{border-color:#198754 !important;}';
    document.head.appendChild(s);
})();

/* ==========================================================
 * 批次号可搜索下拉（Select2）：显示批号 + CSI 实时可用库存 + 分库位明细
 * 依赖 jQuery / Select2（base 页面按需从 CDN 引入）；
 * 未加载时自动降级为原生 <select>，输入与保存流程保持不变。
 * ========================================================== */
function initLotCombobox(el, partNumber, onPicked) {
    if (!el || !partNumber) return null;
    if (!window.jQuery || !window.jQuery.fn.select2) return null;   // 降级：保留原生文本框
    var $ = window.jQuery, $el = $(el);
    if ($el.data('select2')) return $el.data('select2');

    // 文本框 → 下拉：Select2 只能从 <option> 读取当前选中值（input 的 value 不会显示）。
    // 仅在 Select2 可用时替换，CDN 不可用时保留文本框，业务不受影响。
    if (el.tagName.toLowerCase() !== 'select') {
        var input = el;
        var sel = document.createElement('select');
        sel.id = input.id;
        sel.className = (input.className || '').replace(/form-control/g, 'form-select');
        if (input.getAttribute('data-idx') !== null) sel.setAttribute('data-idx', input.getAttribute('data-idx'));
        sel.title = input.title || '批号(Lot)：输入关键字搜索 CSI 实时库存';
        var cur = (input.value || '').trim();
        sel.innerHTML = cur
            ? '<option value="' + escapeHtml(cur) + '" selected>' + escapeHtml(cur) + '</option>'
            : '<option value=""></option>';
        input.parentNode.replaceChild(sel, input);
        el = sel;
        $el = $(sel);
    }

    $el.select2({
        width: '100%',
        tags: true,                 // 允许自由输入：CSI 查不到/接口失败时仍可手填批号
        minimumInputLength: 0,      // 打开/按↓即列出该物料全部可用批次（同 item 批次不多）
        placeholder: '批号(Lot)：点击展开全部可用批次',
        dropdownParent: $($el.closest('.modal')[0] || document.body),
        ajax: {
            url: '/api/validate/lot-stock',
            dataType: 'json',
            delay: 100,             // 轻微防抖即可
            cache: false,           // 每次打开都重新拉最新库存（方案B：准确性优先）
            data: function (params) {
                return {part_number: partNumber, q: params.term || ''};
            },
            processResults: function (resp, params) {
                if (!resp || !resp.success) {
                    // CSI 不可用：提示后返回空列表，用户可按回车直接输入批号
                    if (resp && resp.message && typeof showToast === 'function') {
                        showToast('warning', resp.message);
                    }
                    return {results: []};
                }
                var term = String(params.term || '').toUpperCase();
                var rows = (resp.data || []).filter(function (r) {
                    return !term || String(r.lot).toUpperCase().indexOf(term) >= 0;
                });
                return {results: rows.map(function (r) {
                    return {
                        id: r.lot,
                        text: r.lot + ' — 可用 ' + r.total_qty + (r.unit ? ' ' + r.unit : ''),
                        locations: r.locations || []
                    };
                })};
            }
        },
        templateResult: function (d) {
            if (d.loading || !d.locations) return d.text;
            var locHtml = d.locations.map(function (l) {
                return escapeHtml(l.loc) + '(' + l.qty + ')';
            }).join(' / ');
            return $('<div><div class="lot-opt-main">' + escapeHtml(d.text) + '</div>' +
                     (locHtml ? '<div class="lot-opt-locs">' + locHtml + '</div>' : '') + '</div>');
        },
        templateSelection: function (d) { return d.id ? d.id : ''; },
        language: {
            inputTooShort: function () { return '可直接选择批次，或输入关键字筛选'; },
            noResults: function () { return 'CSI 无此批号，可直接按回车输入'; },
            searching: function () { return '查询 CSI 库存…'; },
            loadError: function () { return 'CSI 查询失败，可直接手动输入批号'; }
        }
    });

    // 每次打开都重新拉全量：清掉上一轮残留的搜索词，配合 cache:false 保证数量最新
    $el.on('select2:opening', function () {
        var s2 = $el.data('select2');
        if (s2 && s2.$search) s2.$search.val('');
    });

    // 选中/关闭即触发原有校验（批号存在性 + 数量比对），保持既有保存流程
    $el.on('select2:select', function () { if (onPicked) onPicked($el.val()); });
    $el.on('select2:close', function () { if (onPicked && $el.val()) onPicked($el.val()); });
    return $el.data('select2');
}

/* 程序化回填/清空批次号下拉（Select2 已初始化时同步 UI） */
function setLotComboboxValue(el, value) {
    if (!el) return;
    if (window.jQuery && window.jQuery(el).data('select2')) {
        var $el = window.jQuery(el);
        $el.empty().append(new Option(value || '', value || '', true, true)).trigger('change');
        return;
    }
    el.value = value || '';
}


let coilState = {
    requestId: null,
    request: null,
    requestItems: [],   // 本单去重后的物料列表
    unitMap: {},        // part_number -> unit（CSI 只读回填）
    batchByPart: {},    // part_number -> 去重批次号数组（明细 batch_no 拆分后）
    rows: [],           // 录入行 {part_number, coil_id, length}
    existingCoils: [],  // 已录入卷标
    lotLocs: {},        // 'part_number|lot_no' -> 库位（validate-lot 校验通过时缓存）
    previewCoil: null,  // 当前预览的卷标
    itemId: null,       // 按行维护：当前打开的申请单行 id
    defaultPart: ''     // 按行维护：该行默认物料
};

/* 录入行唯一标识自增序号：行被删除/重排后按 _uid 定位，避免用错行下标 */
let coilRowSeq = 0;

let outboundState = {
    requestId: null,
    coils: []           // in_stock 卷标
};

// 单位换算系数（文档 2.3.1，与服务端 Config.UNIT_CONVERT_FACTOR 保持一致；
// 前端仅做实时预览，converted_length/converted_unit 最终以后端计算为准）
const UNIT_CONVERT_FACTOR = {M: 1000, FT: 304.8, CM: 10, IN: 25.4};

// 出库登记宽表字段 id（与后端 CONSUMPTION_EXTRA_FIELDS 键一致，用于汇总提交）
const OUTBOUND_EXTRA_FIELDS = [
    'job_part_number', 'shear_qty', 'shear_length', 'length_tolerance',
    'shear_equipment', 'actual_shear_equipment'
];

function convertPreview(length, unit) {
    // 前端实时预览：converted = out_length(mm) ÷ 系数；系数表外 / 空单位返回 '-'
    // 舍入与服务端 app/services/unit_convert.py 保持一致：ceil 向上进位保留 3 位小数
    // （CSI 侧数量只支持 3 位小数，超出即被拒收）；先 round 9 位避免二进制浮点误差
    if (!(length > 0)) return '';
    const factor = UNIT_CONVERT_FACTOR[(unit || '').toUpperCase()];
    if (!factor) return '-';
    const raw = Math.round((length / factor) * 1e9) / 1e9;
    return (Math.ceil(raw * 1000) / 1000).toFixed(3);
}

function coilTotalMm(coil) {
    // 卷长换算为 mm：coil_length × 系数；单位未知返回 null（无法换算）
    const factor = UNIT_CONVERT_FACTOR[(coil.unit || '').toUpperCase()];
    if (!factor) return null;
    return Math.round(parseFloat(coil.coil_length) * factor * 10000) / 10000;
}

/* ================= 卷标信息弹窗 ================= */

function openCoilModal(requestId, itemId, partNumber) {
    coilState = {requestId: requestId, request: null, requestItems: [], unitMap: {},
                 batchByPart: {}, rows: [], existingCoils: [], lotLocs: {}, previewCoil: null,
                 itemId: itemId || null,
                 defaultPart: partNumber || '', defaultLot: ''};

    document.getElementById('coilModalTitle').textContent = '#' + requestId;

    apiGet('/api/requests/' + requestId, function (resp) {
        coilState.request = resp.request;
        const items = resp.request.items || [];
        // 物料列表（保留所有申请单行，同一物料多行不合并；
        // item_id 为空录入时由后端自动分配到未覆盖行）
        coilState.requestItems = items.map(function (it) { return it.part_number; });
        // 批次号映射：按 part_number 聚合明细 batch_no，供卷标 Lot 录入比对用。
        // 兼容 "LOT001(100), LOT002(50)" 与直接 "LOT001"：按逗号拆分，取每段括号前部分，
        // trim 后去重（大小写不敏感）存入数组；空 batch_no / 空物料跳过。
        coilState.batchByPart = {};
        items.forEach(function (it) {
            var p = it.part_number, b = it.batch_no;
            if (!p || !b || !String(b).trim()) return;
            if (!coilState.batchByPart[p]) coilState.batchByPart[p] = [];
            String(b).split(',').forEach(function (seg) {
                var one = seg.split('(')[0].trim();
                if (!one) return;
                var exists = coilState.batchByPart[p].some(function (x) {
                    return x.toUpperCase() === one.toUpperCase();
                });
                if (!exists) coilState.batchByPart[p].push(one);
            });
        });
        // Lot 默认值：仅从「维护卷标图标所在行」带出（无该行则留空白，不 fallback）
        let defItem = null;
        if (coilState.itemId) { defItem = items.find(function (it) { return it.id === coilState.itemId; }); }
        coilState.defaultLot = (defItem && defItem.lot_no) || '';
        if (coilState.requestItems.length === 0) {
            showToast('error', '申请单没有物料明细，无法录入卷标');
            return;
        }
        apiGet('/api/requests/' + requestId + '/coil-units', function (resp2) {
            coilState.unitMap = resp2.data || {};
            // 备料参考：加载该申请单物料的「在库」卷标（建议优先使用）
            apiGet('/api/requests/' + requestId + '/in-stock-coils', function (ins) {
                renderInStockCoils(ins.data || {});
            }, function () { /* 提示加载失败不阻断 */ });
            // 若从某一行打开，自动添加一行且默认选中该行物料
            if (coilState.defaultPart) {
                addCoilRow(coilState.defaultPart);
            }
            apiGet('/api/requests/' + requestId + '/coils' + (coilState.itemId ? '?item_id=' + coilState.itemId : ''), function (resp3) {
                coilState.existingCoils = resp3.data || [];
                renderCoilRows();
                renderExistingCoils();
                const modal = new bootstrap.Modal(document.getElementById('coilModal'));
                modal.show();
            }, showError);
        }, showError);
    }, showError);
}

/* ---- 行操作 ---- */

function renderInStockCoils(data) {
    // 备料参考：退料回来的在库卷标优先推荐，可点击「使用」绑定到本单
    // （sign 确认取料后自动转在车间，再次发往车间）——表格方式显示
    const box = document.getElementById('inStockCoilsBox');
    if (!box) return;
    const parts = Object.keys(data).filter(function (p) { return data[p] && data[p].length > 0; });
    if (parts.length === 0) { box.classList.add('d-none'); return; }
    let html = '<div class="fw-bold mb-1"><i class="fas fa-info-circle me-1"></i>' + __('instock.title') + '</div>';
    html += '<div class="table-responsive"><table class="table table-sm table-bordered table-hover mb-0 align-middle">' +
            '<thead class="table-light"><tr>' +
            '<th>' + __('instock.part') + '</th><th>' + __('instock.coil_id') + '</th><th class="text-end">' + __('instock.remain') + '</th><th>' + __('instock.unit') + '</th><th class="text-center">' + __('instock.source') + '</th><th class="text-center" style="width:80px">' + __('instock.action') + '</th>' +
            '</tr></thead><tbody>';
    parts.forEach(function (p) {
        data[p].forEach(function (c, idx) {
            const source = c.is_return
                ? '<span class="badge bg-success">' + __('instock.returned') + '</span>'
                : '<span class="badge bg-secondary">' + __('instock.in_stock') + '</span>';
            html += '<tr>' +
                (idx === 0 ? '<td rowspan="' + data[p].length + '" class="fw-bold">' + escapeHtml(p) + '</td>' : '') +
                '<td>' + escapeHtml(c.coil_id) + '</td>' +
                '<td class="text-end">' + c.remain_length + '</td>' +
                '<td>' + escapeHtml(c.unit || '-') + '</td>' +
                '<td class="text-center">' + source + '</td>' +
                '<td class="text-center"><button class="btn btn-outline-primary btn-sm py-0 px-2" onclick="useStockCoil(\'' +
                escapeHtml(c.coil_id) + '\')"><i class="fas fa-check me-1"></i>' + __('instock.use') + '</button></td>' +
                '</tr>';
        });
    });
    html += '</tbody></table></div>';
    box.innerHTML = html;
    box.classList.remove('d-none');
}

function useStockCoil(coilId) {
    // 选用在库卷标：绑定到当前申请单 → 刷新已录入列表与在库提示
    if (!coilState.requestId) return;
    apiPost('/api/requests/' + coilState.requestId + '/coils/use-stock',
        {coil_id: coilId},
        function (resp) {
            showToast('success', resp.message || __('instock.use_ok'));
            refreshCoilLists();
        },
        function (err) { showToast('error', err.message || __('instock.use_fail')); });
}

function unuseStockCoil(coilId) {
    // 取消选用：从本单解除绑定，卷标回到可选清单
    if (!coilState.requestId) return;
    apiPost('/api/requests/' + coilState.requestId + '/coils/unuse-stock',
        {coil_id: coilId},
        function (resp) {
            showToast('success', resp.message || __('instock.unuse_ok'));
            refreshCoilLists();
        },
        function (err) { showToast('error', err.message || __('instock.unuse_fail')); });
}

function refreshCoilLists() {
    // 刷新已录入卷标 + 在库可选清单
    if (!coilState.requestId) return;
    apiGet('/api/requests/' + coilState.requestId + '/coils', function (resp3) {
        coilState.existingCoils = resp3.data || [];
        renderExistingCoils();
    }, function () {});
    apiGet('/api/requests/' + coilState.requestId + '/in-stock-coils', function (ins) {
        renderInStockCoils(ins.data || {});
    }, function () {});
}

function addCoilRow(part_number) {
    // 录入区仅保留一行（用户要求：只能添加一行，保存后转入已录入列表）
    if (coilState.rows.length >= 1) {
        return;
    }
    const firstPart = part_number || (coilState.requestItems[0] || '');
    const idx = coilState.rows.length;
    coilState.rows.push({part_number: firstPart, lot_no: coilState.defaultLot || '', coil_id: '', length: '', is_initial_half: false, _uid: ++coilRowSeq});
    renderCoilRows();
    updatePreview();
    // 自动生成卷标ID（全局唯一）
    genCoilIdForRow(idx);
}

function removeCoilRow(idx) {
    // 删除录入区的一行（未保存的临时行）
    coilState.rows.splice(idx, 1);
    renderCoilRows();
    updatePreview();
}

function genCoilIdForRow(idx) {
    // 按行唯一标识（_uid）定位目标行：删除/重排后行序号会变，
    // 用 idx 直接回写会写到别的行上，故先捕获 _uid，回调时再按 _uid 找行。
    const row = coilState.rows[idx];
    if (!row) return;
    const uid = row._uid;
    apiGet('/api/coils/next-id', function (resp) {
        const target = coilState.rows.find(function (r) { return r._uid === uid; });
        if (!target || target.coil_id) return;   // 行已被删除或已取号
        target.coil_id = resp.data.coil_id;
        renderCoilRows();
        updatePreview();
    }, function (err) {
        showToast('error', err.message || '生成卷号失败');
    });
}

function genAllCoilIds() {
    const emptyIdx = [];
    coilState.rows.forEach(function (r, i) {
        if (!r.coil_id) emptyIdx.push(i);
    });
    if (emptyIdx.length === 0) {
        showToast('info', '所有录入行均已填写卷号');
        return;
    }
    genNextFor(emptyIdx, 0);
}

function genNextFor(idxs, k) {
    if (k >= idxs.length) {
        renderCoilRows();
        updatePreview();
        return;
    }
    apiGet('/api/coils/next-id', function (resp) {
        coilState.rows[idxs[k]].coil_id = resp.data.coil_id;
        genNextFor(idxs, k + 1);
    }, function (err) {
        showToast('error', err.message || '生成卷号失败');
    });
}

function isABPart(p) {
    return p && /^[ab]/i.test(p);
}

/* ---- 渲染 ---- */

function renderCoilRows() {
    const tbody = document.getElementById('coilRowsBody');
    if (!tbody) return;
    tbody.innerHTML = '';
    if (coilState.rows.length === 0) {
        tbody.innerHTML = '<tr><td colspan="9" class="text-center text-muted py-3">暂无录入行，点击「添加一行」开始录入</td></tr>';
        return;
    }
    coilState.rows.forEach(function (row, idx) {
        const isAB = isABPart(row.part_number);
        const unit = coilState.unitMap[row.part_number] || '-';
        const lotLoc = coilState.lotLocs[row.part_number + '|' + (row.lot_no || '').trim()] || '';
        const tr = document.createElement('tr');
        tr.innerHTML = `
            <td>
                <input type="text" class="form-control form-control-sm coil-part-input" data-idx="${idx}"
                       value="${escapeHtml(row.part_number)}" readonly style="background:#f5f5f5">
            </td>
            <td>
                <input type="text" class="form-control form-control-sm coil-unit-input" data-idx="${idx}"
                       value="${escapeHtml(unit)}" readonly style="background:#f5f5f5">
            </td>
            <td>
                <input type="text" class="form-control form-control-sm coil-id-input" data-idx="${idx}"
                       value="${escapeHtml(row.coil_id)}" placeholder="${__('coils.coilid_placeholder')}" maxlength="9" readonly style="background:#f5f5f5">
            </td>
            <td style="width:16%">
                <input type="text" class="form-control form-control-sm coil-lot-input" data-idx="${idx}"
                       value="${escapeHtml(row.lot_no || '')}" placeholder="Lot" maxlength="64"
                       onblur="validateLotForRow(${idx})">
                <span class="coil-lot-checking text-muted small d-none" id="coil_lot_checking_${idx}">${__('coil.validating')}</span>
            </td>
            <td>
                <input type="number" class="form-control form-control-sm coil-length-input" data-idx="${idx}"
                       value="${row.length}" min="0" step="0.0001" placeholder="${__('coils.length_placeholder')}${unit && unit !== '-' ? ' (' + escapeHtml(unit) + ')' : ''}"
                       onblur="validateLotForRow(${idx})">
            </td>
            <td style="width:12%">
                <div class="form-control form-control-sm bg-light text-muted text-truncate" id="coil_loc_${idx}" title="${escapeHtml(lotLoc || '-')}">${escapeHtml(lotLoc || '-')}</div>
            </td>
            <td class="text-center align-middle">
                <input type="checkbox" class="form-check-input coil-initial-input" data-idx="${idx}"
                       ${row.is_initial_half ? 'checked' : ''}
                       title="期初半卷：勾选后打印标签时右上角加「始」角标">
            </td>
            <td class="text-center" style="width:90px">
                <button type="button" class="btn btn-sm btn-success" onclick="saveCoilRow(${idx})" title="保存该卷标"><i class="fas fa-save"></i></button>
            </td>
            <td class="text-center" style="width:66px">
                <button type="button" class="btn btn-sm btn-outline-danger" onclick="removeCoilRow(${idx})" title="${escapeHtml(__('coils.remove_row'))}"><i class="fas fa-trash"></i></button>
            </td>
        `;
        tbody.appendChild(tr);
    });

    // 批次号改为可搜索下拉：显示批号 + CSI 实时可用量 + 分库位明细；
    // 未加载 Select2（CDN 不可用）时保持普通下拉，不影响输入与保存
    tbody.querySelectorAll('.coil-lot-input').forEach(function (sel) {
        var idx = parseInt(sel.dataset.idx, 10);
        var row = coilState.rows[idx];
        if (!row) return;
        initLotCombobox(sel, (row.part_number || '').trim(), function (lotNo) {
            row.lot_no = (lotNo || '').trim();
            validateLotForRow(idx);
        });
    });
}

// 正在验证的批号（part_number|lot_no）：防止 Lot 框与长度框先后失焦时重复发请求
const coilLotInFlight = {};

function setLotChecking(idx, checking) {
    const el = document.getElementById('coil_lot_checking_' + idx);
    if (!el) return;
    if (checking) {
        el.textContent = __('coil.validating');
        el.classList.remove('d-none');
    } else {
        el.classList.add('d-none');
    }
}

function validateLotForRow(idx) {
    // Lot + 长度验证：连接 Infor IDO SLLots（按 Item 过滤验证 Lot），
    // 长度（mm）与 DerQtyOnHand（×换算系数 → mm）对比。
    // 输入框失焦时触发；验证期间行内显示「验证中…」，结果行内反馈（绿=通过/红=失败），Lot 为空跳过。
    const row = coilState.rows[idx];
    if (!row) return;
    const lotNo = (row.lot_no || '').trim();
    const partNumber = (row.part_number || '').trim();
    if (!lotNo) return;  // 未填 Lot 不验证

    const lotInput = document.querySelector('.coil-lot-input[data-idx="' + idx + '"]');
    const lenInput = document.querySelector('.coil-length-input[data-idx="' + idx + '"]');

    // 同一批号正在验证中 → 直接复用上次结果，不重复请求
    const inFlightKey = partNumber + '|' + lotNo;
    if (coilLotInFlight[inFlightKey]) return;
    coilLotInFlight[inFlightKey] = true;
    setLotChecking(idx, true);

    function finish() {
        coilLotInFlight[inFlightKey] = false;
        setLotChecking(idx, false);
    }

    apiPost('/api/coils/validate-lot', {
        part_number: partNumber,
        lot_no: lotNo,
        length: row.length,
        unit: coilState.unitMap[partNumber] || ''
    }, function (resp) {
        finish();
        // 通过
        if (lotInput) lotInput.classList.remove('is-invalid');
        if (lotInput) lotInput.classList.add('is-valid');
        if (lenInput) lenInput.classList.remove('is-invalid');
        if (lenInput) lenInput.classList.add('is-valid');
        // 缓存 Lot 所在库位（后端 validate-lot 返回 loc，可能为 null），供保存时回传
        coilState.lotLocs[partNumber + '|' + lotNo] = (resp && resp.loc) || '';
        setLotLocHint(idx, coilState.lotLocs[partNumber + '|' + lotNo]);
        if (!resp.loc && resp.loc_excluded_mrb) {
            // 该批号只在 Non-Nettable/MRB 库位有货：库位留空（不带出 MRB 库位），预警提示
            showToast('warning', '该批号仅在不合格(Non-Nettable/MRB)库位有货，不能发料，请确认后再录入');
        } else {
            showToast('success', resp.message || 'Lot 验证通过');
        }
    }, function (err) {
        finish();
        // 失败：Lot 不存在 或 长度超 DerQtyOnHand
        const msg = err.message || 'Lot 验证失败';
        delete coilState.lotLocs[partNumber + '|' + lotNo];
        setLotLocHint(idx, '');
        if (lotInput) lotInput.classList.remove('is-valid');
        if (lotInput) lotInput.classList.add('is-invalid');
        if (lenInput) lenInput.classList.remove('is-valid');
        if (lenInput) lenInput.classList.add('is-invalid');
        showToast('error', msg);
    });

    // 批次号比对（叠加检查，不影响上面 SLLots 的 is-valid/is-invalid）：
    // Lot 与申请单明细 batch_no 不一致时仅黄色 warning 提示，不阻断输入与保存
    checkLotAgainstBatch(lotInput, partNumber, lotNo);
}

function setLotLocHint(idx, loc) {
    // 录入行「库位」只读提示：无值统一显示 '-'
    const el = document.getElementById('coil_loc_' + idx);
    if (el) { el.textContent = loc || '-'; el.title = loc || '-'; }
}

function setLotWarning(lotInput) {
    if (!lotInput) return;
    lotInput.classList.add('is-warning');
}

function clearLotWarning(lotInput) {
    if (!lotInput) return;
    lotInput.classList.remove('is-warning');
}

function checkLotAgainstBatch(lotInput, partNumber, lotNo) {
    // 明细批次号集合；为空（该物料明细均未填 batch_no）→ 跳过比对
    const batchList = coilState.batchByPart[partNumber];
    if (!batchList || batchList.length === 0) {
        clearLotWarning(lotInput);
        return;
    }
    // 大小写不敏感比较：输入的 lot 与任一批次号相等即匹配
    const want = lotNo.toUpperCase();
    const matched = batchList.some(function (b) {
        return String(b).toUpperCase() === want;
    });
    if (matched) {
        clearLotWarning(lotInput);
        return;
    }
    // 不匹配：仅 warning 提示，保留原值、不加 is-invalid、不阻断
    setLotWarning(lotInput);
    showToast('info', 'Lot ' + lotNo + ' 与物料明细批次号 ' + batchList.join(', ') + ' 不一致');
}

function saveCoilRow(idx, retryCount) {
    const row = coilState.rows[idx];
    if (!row) return;
    const partNumber = (row.part_number || '').trim();
    const coilId = (row.coil_id || '').trim();
    const length = parseFloat(row.length);
    if (!partNumber) { showToast('error', __('coils.need_part') || '请选择物料'); return; }
    if (!coilId) { showToast('error', __('coils.need_coilid')); return; }
    if (!(length > 0)) { showToast('error', __('coils.length_positive')); return; }
    retryCount = retryCount || 0;

    // 库位：validate-lot 校验通过时已缓存，有值才随保存提交（后端字段可选）
    const lotNo = (row.lot_no || '').trim();
    const item = {
        part_number: partNumber,
        coil_id: coilId,
        length: length,
        lot_no: lotNo,
        unit: coilState.unitMap[partNumber] || '',
        item_id: coilState.itemId,  // 按申请单行绑定
        is_initial_half: !!row.is_initial_half  // 期初半卷：勾选后标签右上角加「始」角标
    };
    const lotLoc = coilState.lotLocs[partNumber + '|' + lotNo];
    if (lotLoc) item.loc = lotLoc;

    apiPost('/api/requests/' + coilState.requestId + '/coils', {
        items: [item]
    }, function (resp) {
        showToast('success', resp.message || __('coils.saved'));
        // 保存成功后：清空录入行并重置一行（自动生成新卷号，便于连续录入下一卷），刷新已录入列表
        coilState.rows = [];
        renderCoilRows();
        addCoilRow(coilState.defaultPart);
        apiGet('/api/requests/' + coilState.requestId + '/coils' + (coilState.itemId ? '?item_id=' + coilState.itemId : ''), function (resp2) {
            coilState.existingCoils = resp2.data || [];
            renderExistingCoils();
        }, showError);
    }, function (err) {
        // 卷号已存在 → 自动重新生成新卷号并重试（最多2次），无需用户手动操作
        const msg = err.message || '';
        if (msg.indexOf('已存在') >= 0 && retryCount < 2) {
            genCoilIdForRow(idx);
            setTimeout(function () { saveCoilRow(idx, retryCount + 1); }, 300);
            return;
        }
        showToast('error', msg || '保存失败');
    });
}

/* ---- 移出本单（不是删除）：卷标回到在库，可重新录入 ---- */

function releaseCoil(id, coilId) {
    // 移出本单：解绑归属关系，卷标仍在库（status 不变）
    //   - 本次新登记（新剪）卷标：回填到「录入新卷标」区，可改长度后重新录入；
    //   - 从在库选用的历史卷标：只还原到原归属单，不回填（回填会与原归属冲突）。
    if (!id || !coilId || !coilState.requestId) return;
    if (!confirm(__('coils.release_confirm'))) return;
    apiPost('/api/requests/' + coilState.requestId + '/coils/release/' + encodeURIComponent(coilId), {},
        function (resp) {
            const restored = !!(resp.data && resp.data.restored);
            if (restored) {
                // 历史卷标：只还原到原单，不回填到录入区
                showToast('info', __('coils.release_restored'));
            } else {
                // 新剪卷标：回填到「录入新卷标」区，卷号保留原值（卷标仍在库，不是新卷）
                const src = coilState.existingCoils.find(function (c) { return c.id === id; }) || {};
                const refilled = {
                    part_number: src.part_number || coilState.defaultPart || '',
                    lot_no: src.lot_no || '',
                    coil_id: coilId,
                    length: src.coil_length != null ? src.coil_length : '',
                    is_initial_half: !!src.is_initial_half,
                    _uid: ++coilRowSeq
                };
                // 录入区默认有一行「自动生成卷号但未填长度」的空行：回填时替换它，
                // 避免出现两行导致用户误保存新卷号；用户已填过长度的行则追加。
                const blankIdx = coilState.rows.findIndex(function (r) {
                    return !(parseFloat(r.length) > 0);
                });
                if (blankIdx >= 0) {
                    coilState.rows.splice(blankIdx, 1, refilled);
                } else {
                    coilState.rows.push(refilled);
                }
                renderCoilRows();
                updatePreview();
                showToast('info', __('coils.release_back').replace('{coil}', coilId));
            }
            refreshCoilLists();
        },
        function (err) {
            showToast('error', err.message || __('coils.release_fail'));
        });
}

function deleteCoil(id, coilId) {
    if (!id) return;
    if (!confirm('确认删除卷标 ' + (coilId || id) + ' 吗？')) return;
    apiDelete('/api/coils/' + id, function (resp) {
        showToast('success', '卷标已删除');
        apiGet('/api/requests/' + coilState.requestId + '/coils' + (coilState.itemId ? '?item_id=' + coilState.itemId : ''), function (resp2) {
            coilState.existingCoils = resp2.data || [];
            renderExistingCoils();
        }, showError);
    }, function (err) {
        showToast('error', err.message || '删除失败');
    });
}

function saveCoilEdit(id, coilId) {
    // 保存行内修改的 Lot / 长度：仅提交有变化（或清空 Lot）的字段，成功后刷新已录入列表
    if (!id || !coilState.requestId) return;
    const lotInput = document.getElementById('edit_lot_' + id);
    const lenInput = document.getElementById('edit_len_' + id);
    if (!lotInput && !lenInput) return;
    const current = coilState.existingCoils.find(function (x) { return x.id === id; }) || {};
    const body = {};
    let changed = false;

    if (lotInput) {
        const newLot = lotInput.value.trim();
        if (newLot !== ((current.lot_no || ''))) {
            body.lot_no = newLot;   // 空串 = 清空 Lot
            changed = true;
        }
    }
    if (lenInput && lenInput.value.trim() !== '') {
        const newLen = parseFloat(lenInput.value);
        if (!(newLen > 0)) { showToast('error', '长度必须大于0'); return; }
        const curLen = current.coil_length != null ? parseFloat(current.coil_length) : null;
        if (curLen == null || Math.abs(newLen - curLen) > 1e-9) {
            body.coil_length = newLen;
            changed = true;
        }
    }
    if (!changed) { showToast('info', '没有需要保存的修改'); return; }

    apiPut('/api/coils/' + id, body, function (resp) {
        showToast('success', resp.message || '卷标信息已更新');
        apiGet('/api/requests/' + coilState.requestId + '/coils' + (coilState.itemId ? '?item_id=' + coilState.itemId : ''), function (resp2) {
            coilState.existingCoils = resp2.data || [];
            renderExistingCoils();
        }, showError);
    }, function (err) {
        // 后端中文原因直接透出（如「新长度小于已消耗，无法修改」）
        showToast('error', err.message || '保存失败');
    });
}

function renderExistingCoils() {
    const tbody = document.getElementById('existingCoilsBody');
    if (!tbody) return;
    tbody.innerHTML = '';
    if (!coilState.existingCoils || coilState.existingCoils.length === 0) {
        tbody.innerHTML = '<tr><td colspan="15" class="text-center text-muted py-3">' + __('coils.empty') + '</td></tr>';
        return;
    }
    // 从后往前删除：仅最后一条（id 最大，列表末尾）允许删除
    const maxId = coilState.existingCoils.reduce(function (m, c) {
        return (c.id > m) ? c.id : m;
    }, 0);
    // 仅备料中（prepping）的申请单允许行内修改 Lot/长度（与服务端校验一致）
    const editableAllowed = !!(coilState.request && coilState.request.status === 'prepping');
    coilState.existingCoils.forEach(function (c) {
        const isLast = (c.id === maxId);
        const delBtn = isLast
            ? '<button class="btn btn-sm btn-outline-danger" onclick="deleteCoil(' + c.id + ', \'' + escapeHtml(c.coil_id) + '\')" title="删除卷标（从后往前删）"><i class="fas fa-trash"></i></button>'
            : '<button class="btn btn-sm btn-outline-secondary" disabled title="请先从最后一条开始删除"><i class="fas fa-trash"></i></button>';
        // 从在库选用的卷标：独立列显示「取消选用」按钮（还原回可选清单）
        // 注意：prev_request_id 可能为 0（可选池），须用 null 判断，不能当 falsy
        const isFromStock = (c.prev_request_id !== null && c.prev_request_id !== undefined);
        const unuseBtn = isFromStock
            ? '<button class="btn btn-sm btn-outline-warning" onclick="unuseStockCoil(\'' + escapeHtml(c.coil_id) + '\')" title="取消选用，卷标回到在库可选清单"><i class="fas fa-undo-alt"></i></button>'
            : '';
        // 可编辑：申请单备料中 + 该卷在库（在库外的卷不允许事后改数据，保持只读文本展示）
        const editable = editableAllowed && c.status === 'in_stock';
        // 历史卷标（从在库选用的，prev_request_id 非空）：长度只读，不允许事后改数据；
        // 但 Lot / 库位仍可改（服务端 PUT 只拦长度，与前端保持一致）。
        const lenEditable = editable && !isFromStock;
        let lotCell, lenCell, saveBtnCell;
        if (editable) {
            lotCell = '<td onclick="event.stopPropagation()"><input type="text" id="edit_lot_' + c.id +
                '" class="form-control form-control-sm" value="' + escapeHtml(c.lot_no || '') +
                '" placeholder="Lot" maxlength="64" style="min-width:110px"></td>';
            saveBtnCell = '<td class="text-center" onclick="event.stopPropagation()">' +
                '<button class="btn btn-sm btn-primary" onclick="saveCoilEdit(' + c.id + ', \'' + escapeHtml(c.coil_id) +
                '\')" title="保存Lot/长度修改"><i class="fas fa-save"></i></button></td>';
        } else {
            lotCell = '<td>' + escapeHtml(c.lot_no || '-') + '</td>';
            saveBtnCell = '<td class="text-center" onclick="event.stopPropagation()"></td>';
        }
        if (lenEditable) {
            lenCell = '<td onclick="event.stopPropagation()"><input type="number" id="edit_len_' + c.id +
                '" class="form-control form-control-sm" value="' + c.coil_length +
                '" min="0.01" step="0.0001" style="min-width:90px"></td>';
        } else {
            // 历史卷标：长度列渲染为纯文本 + 「历史」徽章（无 edit_len_ 输入框）
            const historyBadge = isFromStock
                ? ' <span class="badge bg-secondary" title="' + escapeHtml(__('coils.history_title')) + '">' +
                  escapeHtml(__('coils.history_badge')) + '</span>'
                : '';
            const lenTitle = isFromStock ? ' title="' + escapeHtml(__('coils.history_title')) + '"' : '';
            lenCell = '<td' + lenTitle + '>' + c.coil_length + historyBadge + '</td>';
        }
        // 「移出」按钮：仅在库且该单未打印过标签的卷标可移出（服务端会再校验消耗/退料）
        const canRelease = (c.can_release !== undefined) ? !!c.can_release : (c.status === 'in_stock');
        const releaseBtn = canRelease
            ? '<button class="btn btn-sm btn-outline-primary" onclick="releaseCoil(' + c.id + ', \'' +
              escapeHtml(c.coil_id) + '\')" title="' + escapeHtml(__('coils.release_title')) + '"><i class="fas fa-sign-out-alt"></i></button>'
            : '<button class="btn btn-sm btn-outline-secondary" disabled title="' +
              escapeHtml(__('coils.release_disabled_title')) + '"><i class="fas fa-sign-out-alt"></i></button>';
        const tr = document.createElement('tr');
        // 鼠标所在行背景浅色高亮（table-hover 由父表格启用，这里补充行内样式保证生效）
        tr.style.cursor = 'pointer';
        // 点击所在行 → 预览显示该行卷标（含卷标ID）
        tr.onclick = function () { previewExistingCoil(c.coil_id); };
        tr.innerHTML = `
            <td class="text-center" onclick="event.stopPropagation()">
                <input type="checkbox" class="form-check-input coil-select" value="${c.id}" data-coil="${escapeHtml(c.coil_id)}"
                       onchange="this.closest('tr').classList.toggle('coil-row-selected', this.checked); updateBatchPrintBtn();" title="选择该行">
            </td>
            <td>${escapeHtml(c.coil_id)}</td>
            ${lotCell}
            <td>${escapeHtml(c.loc || '-')}</td>
            <td>${escapeHtml(c.part_number)}</td>
            ${lenCell}
            <td>${escapeHtml(c.unit || '-')}</td>
            <td><span class="badge ${c.status === 'in_stock' ? 'bg-success' : c.status === 'issued' ? 'bg-secondary' : 'bg-danger'}">${escapeHtml(c.status_label || c.status)}</span></td>
            <td class="text-center">${c.is_initial_half ? '<span class="badge bg-danger" title="期初半卷">始</span>' : ''}</td>
            ${saveBtnCell}
            <td class="text-center" onclick="event.stopPropagation()">
                <button class="btn btn-sm btn-outline-success" onclick="printCoils(['${escapeHtml(c.coil_id)}'])" title="打印本行卷标"><i class="fas fa-print"></i></button>
            </td>
            <td class="text-center" onclick="event.stopPropagation()">
                <button class="btn btn-sm btn-outline-info" onclick="previewExistingCoil('${escapeHtml(c.coil_id)}')"><i class="fas fa-eye"></i></button>
            </td>
            <td class="text-center" onclick="event.stopPropagation()">${unuseBtn}</td>
            <td class="text-center" onclick="event.stopPropagation()">${releaseBtn}</td>
            <td class="text-center" onclick="event.stopPropagation()">${delBtn}</td>
        `;
        tbody.appendChild(tr);
    });
    // 渲染后重置批量打印按钮状态（勾选已清空 → 禁用）
    updateBatchPrintBtn();
}

function printBatchSelected() {
    // 批量打印：打印所有勾选的行（仅多选时按钮可用）
    const selected = getSelectedCoils();
    if (selected.length < 2) {
        showToast('error', '请先勾选多行卷标');
        return;
    }
    printCoils(selected);
}

function getSelectedCoils() {
    // 收集已录入卷标表格中勾选行的卷标ID
    return Array.from(document.querySelectorAll('#existingCoilsBody .coil-select:checked'))
        .map(function (cb) { return cb.getAttribute('data-coil'); })
        .filter(Boolean);
}

function updateBatchPrintBtn() {
    // 批量打印按钮：仅当勾选 ≥2 行（多选）时启用
    const btn = document.getElementById('batchPrintBtn');
    if (!btn) return;
    btn.disabled = getSelectedCoils().length < 2;
}

function previewExistingCoil(coilId) {
    // 优先用后端渲染数据，保证与打印版式一致
    apiGet('/api/coils/' + encodeURIComponent(coilId) + '/label', function (resp) {
        renderLabelPreview(resp.data);
    }, function (err) {
        // 兜底：用列表数据渲染
        const coil = coilState.existingCoils.find(function (c) { return c.coil_id === coilId; });
        if (coil) renderLabelPreview(coil);
        else showToast('error', err.message || '预览失败');
    });
}

/* ---- 标签预览（方案 C：80×26mm 等比缩放为 320×104px = 4px/mm，5mm margin≈20px，两行左右分栏） ---- */

function updatePreview() {
    const row = coilState.rows.find(function (r) { return r.coil_id; });
    if (row) {
        renderLabelPreview({
            coil_id: row.coil_id,
            part_number: row.part_number,
            length: parseFloat(row.length) || 0,
            unit: coilState.unitMap[row.part_number] || '',
            is_initial_half: !!row.is_initial_half
        });
    } else {
        const box = document.getElementById('labelPreviewBox');
        if (box) box.classList.add('d-none');
    }
}

function renderLabelPreview(coil) {
    const box = document.getElementById('labelPreviewBox');
    if (!box || !coil) return;
    const coilId = coil.coil_id || '';
    const part = coil.part_number || '';
    const lengthText = (coil.length != null ? parseFloat(coil.length).toString() : '') +
                       (coil.unit ? ' ' + coil.unit : '');
    box.classList.remove('d-none');
    box.style.width = '320px';
    box.style.height = '104px';
    box.style.border = '1px dashed #999';
    box.style.position = 'relative';
    box.style.background = '#fff';
    // 与 ZPL/TSPL/GDI 版式一致（80×26mm → 320×104px，4px/mm，dot→px = ÷2，右 margin 5mm=20px → 内容右缘 300px）：
    //   行1（顶 y40dot→20px）：左列 键名 "Coil ID:" 10px(y20) 上 / 卷号大字 18px(y32=64dot，右缘远 <150px)；
    //                           右 = Code128 条码（高 44dot→22px，左缘固定 150px=x300dot，条码底 42px）
    //   行1↔行2 间隔 24dot→12px：条码底 42px / 卷号底 50px → 行2 文字顶 y108dot→54px
    //   行2：左=Part(54px) | 右=Lenght（左缘 150px 与条码左缘一致），文字 18px bold（底 72px ≤ 内容底 84px）
    //   角标「始」：期初半卷时右上角（y16dot→8px，右缘贴 300px），随条码左移仍不重叠
    const initialBadge = coil.is_initial_half
        ? '<div style="position:absolute;right:20px;top:8px;font-size:12px;font-weight:bold;">始</div>'
        : '';
    box.innerHTML = `
        <div style="position:absolute;left:20px;top:20px;font-size:10px;font-weight:bold;white-space:nowrap;">Coil ID:</div>
        ${initialBadge}
        <div style="position:absolute;left:20px;top:32px;font-size:18px;font-weight:bold;white-space:nowrap;">${escapeHtml(coilId)}</div>
        <svg id="previewBarcodeCoil" style="position:absolute;left:150px;top:20px;height:22px;"></svg>
        <div style="position:absolute;left:20px;top:54px;font-size:18px;font-weight:bold;white-space:nowrap;">Part : ${escapeHtml(part)}</div>
        <div id="previewLenghtText" style="position:absolute;left:150px;top:54px;font-size:18px;font-weight:bold;white-space:nowrap;">Lenght :${escapeHtml(lengthText)}</div>
    `;
    if (window.JsBarcode) {
        try {
            JsBarcode('#previewBarcodeCoil', coilId, {format: 'CODE128', width: 1.4, height: 22, displayValue: false, margin: 0});
            // 方案 C：条码与 Lenght 都以「左缘固定 x300dot = 150px」定位（打印端两者左缘同为 x300），
            // 不要按条码渲染后的实际宽度动态右对齐，否则 Lenght 会跟条码右缘走导致与打印错位。
        } catch (e) {
            console.warn('JsBarcode 渲染失败', e);
        }
    }
}

/* ---- 保存 ---- */

function saveCoils(printAfter) {
    const items = [];
    const seenCoil = {};
    const submittedParts = {};
    const errors = [];

    coilState.rows.forEach(function (row, i) {
        if (!row.part_number) {
            errors.push('第' + (i + 1) + '行未选择物料');
            return;
        }
        if (!row.coil_id) {
            errors.push('第' + (i + 1) + '行（' + row.part_number + '）未填写卷号');
            return;
        }
        if (!/^\d{9}$/.test(row.coil_id)) {
            errors.push('第' + (i + 1) + '行卷号 ' + row.coil_id + ' 格式无效（应为9位数字 YYMMDD+3位）');
            return;
        }
        const len = parseFloat(row.length);
        if (!(len > 0)) {
            errors.push(__('coils.row_length_positive').replace('{row}', i + 1).replace('{part}', row.part_number));
            return;
        }
        if (seenCoil[row.coil_id]) {
            errors.push('卷号 ' + row.coil_id + ' 重复');
            return;
        }
        seenCoil[row.coil_id] = true;
        submittedParts[row.part_number] = true;
        const lotNo = (row.lot_no || '').trim();
        const item = {
            part_number: row.part_number,
            coil_id: row.coil_id,
            length: len,
            lot_no: lotNo,
            unit: coilState.unitMap[row.part_number] || '',
            is_initial_half: !!row.is_initial_half  // 期初半卷
        };
        const lotLoc = coilState.lotLocs[row.part_number + '|' + lotNo];
        if (lotLoc) item.loc = lotLoc;
        items.push(item);
    });

    if (errors.length) {
        showToast('error', errors[0]);
        return;
    }

    // A/B 开头物料必须录入（前端拦截）
    const seenReq = {};
    (coilState.request.items || []).forEach(function (it) { seenReq[it.part_number] = true; });
    for (var p in seenReq) {
        if (isABPart(p) && window.__currentCoilManaged !== false && !submittedParts[p]) {
            showToast('error', '物料 ' + p + ' 以 A/B 开头，必须录入卷标信息');
            return;
        }
    }

    apiPost('/api/requests/' + coilState.requestId + '/coils', {items: items}, function (resp) {
        showToast('success', resp.message || '保存成功');
        // 刷新已录入卷标
        apiGet('/api/requests/' + coilState.requestId + '/coils', function (resp2) {
            coilState.existingCoils = resp2.data || [];
            coilState.rows = [];
            renderCoilRows();
            renderExistingCoils();
            if (printAfter && resp.inserted > 0) {
                printCoils((resp.data || []).map(function (c) { return c.coil_id; }));
            }
        }, showError);
    }, function (err) {
        showToast('error', err.message || '保存失败');
    });
}

function printCoils(coilIds) {
    if (!coilIds || coilIds.length === 0) {
        showToast('error', '没有可打印的卷标');
        return;
    }
    apiPost('/api/requests/' + coilState.requestId + '/coils/print',
            {coil_ids: coilIds}, function (resp) {
        showToast('success', resp.message || '打印成功');
    }, function (err) {
        // 打印失败不影响卷标保存等其他操作
        showToast('error', err.message || '打印失败（不影响已保存的卷标）');
    });
}

/* ================= 出库登记弹窗 ================= */

function openOutboundModal(requestId) {
    outboundState = {requestId: requestId, coils: []};
    document.getElementById('outboundModalTitle').textContent = '#' + requestId;
    loadConsumptionRecords(requestId);

    apiGet('/api/requests/' + requestId + '/coils', function (resp) {
        outboundState.coils = (resp.data || []).filter(function (c) { return c.status === 'in_stock'; });
        renderOutboundRows();
        const modal = new bootstrap.Modal(document.getElementById('outboundModal'));
        modal.show();
    }, showError);
}

function renderOutboundRows() {
    const tbody = document.getElementById('outboundRowsBody');
    if (!tbody) return;
    tbody.innerHTML = '';
    if (outboundState.coils.length === 0) {
        tbody.innerHTML = '<tr><td colspan="7" class="text-center text-muted py-3">该申请单没有「在库」状态的卷标，无法出库</td></tr>';
        return;
    }
    outboundState.coils.forEach(function (c, idx) {
        const unit = c.unit || '';
        const totalMm = coilTotalMm(c);
        // 出库长度默认填该卷总长（mm），整卷出库；单位未知时直接用原值
        const defLen = totalMm != null ? totalMm : c.coil_length;
        const preview = unit ? (escapeHtml(unit) + ': ' + convertPreview(defLen, unit)) : '-';
        const tr = document.createElement('tr');
        tr.innerHTML = `
            <td class="text-center"><input type="checkbox" class="form-check-input outbound-check" data-idx="${idx}" checked></td>
            <td>${escapeHtml(c.coil_id)}</td>
            <td>${escapeHtml(c.part_number)}</td>
            <td>${c.coil_length} ${escapeHtml(unit || '-')}</td>
            <td><input type="number" class="form-control form-control-sm outbound-length" data-idx="${idx}" value="${defLen}" min="0" step="0.0001"></td>
            <td class="small text-muted outbound-preview" data-idx="${idx}">${preview}</td>
            <td><input type="text" class="form-control form-control-sm outbound-job" data-idx="${idx}" placeholder="${__('coils.job_placeholder')}"></td>
        `;
        tbody.appendChild(tr);
    });
}

function loadConsumptionRecords(requestId) {
    const tbody = document.getElementById('consumptionBody');
    if (!tbody) return;
    apiGet('/api/requests/' + requestId + '/consumption', function (resp) {
        const rows = resp.data || [];
        tbody.innerHTML = '';
        if (rows.length === 0) {
            tbody.innerHTML = '<tr><td colspan="7" class="text-center text-muted py-2">暂无出库记录</td></tr>';
            return;
        }
        rows.forEach(function (r) {
            let conv = '-';
            if (r.converted_length != null && r.converted_unit) {
                conv = r.converted_length + ' ' + escapeHtml(r.converted_unit);
            }
            const tr = document.createElement('tr');
            tr.innerHTML = `
                <td>${escapeHtml(r.coil_id)}</td>
                <td>${escapeHtml(r.part_number)}</td>
                <td>${r.out_length} mm</td>
                <td>${conv}</td>
                <td>${escapeHtml(r.job_order || '-')}</td>
                <td>${escapeHtml(r.operator)}</td>
                <td>${r.created_at || '-'}</td>
            `;
            tbody.appendChild(tr);
        });
    }, function () {
        // 查询失败不阻断弹窗
        tbody.innerHTML = '<tr><td colspan="7" class="text-center text-muted py-2">出库记录加载失败</td></tr>';
    });
}

function submitOutbound() {
    const items = [];
    const rows = document.querySelectorAll('#outboundRowsBody tr');
    let firstError = null;

    // 汇总 6 组折叠面板的宽表加工参数（全部选填，空值提交为空字符串由后端按 NULL 处理）
    const extra = {};
    OUTBOUND_EXTRA_FIELDS.forEach(function (f) {
        const el = document.getElementById('ob_' + f);
        extra[f] = el ? el.value.trim() : '';
    });

    rows.forEach(function (tr, i) {
        const check = tr.querySelector('.outbound-check');
        if (!check || !check.checked) return;
        const coil = outboundState.coils[i];
        if (!coil) return;
        const len = parseFloat(tr.querySelector('.outbound-length').value);
        if (!(len > 0)) {
            if (!firstError) firstError = '卷标 ' + coil.coil_id + ' 出库长度必须大于0';
            return;
        }
        const job = tr.querySelector('.outbound-job').value.trim();
        const item = {coil_id: coil.coil_id, job_order: job, out_length: len};
        Object.keys(extra).forEach(function (k) { item[k] = extra[k]; });
        items.push(item);
    });

    if (firstError) {
        showToast('error', firstError);
        return;
    }
    if (items.length === 0) {
        showToast('error', '请至少勾选一条出库记录');
        return;
    }

    apiPost('/api/requests/' + outboundState.requestId + '/consumption', {items: items}, function (resp) {
        showToast('success', resp.message || '出库登记成功');
        const modalEl = document.getElementById('outboundModal');
        const m = bootstrap.Modal.getInstance(modalEl);
        if (m) m.hide();
        setTimeout(function () { window.location.reload(); }, 800);
    }, function (err) {
        showToast('error', err.message || '出库登记失败');
    });
}

/* ================= 事件委托（行内输入变更同步 state） ================= */

document.addEventListener('DOMContentLoaded', function () {
    const rowsBody = document.getElementById('coilRowsBody');
    if (rowsBody) {
        rowsBody.addEventListener('input', function (e) {
            const idx = parseInt(e.target.dataset.idx, 10);
            if (isNaN(idx) || !coilState.rows[idx]) return;
            if (e.target.classList.contains('coil-id-input')) {
                coilState.rows[idx].coil_id = e.target.value.trim();
                updatePreview();
            } else if (e.target.classList.contains('coil-length-input')) {
                coilState.rows[idx].length = e.target.value;
            } else if (e.target.classList.contains('coil-lot-input')) {
                coilState.rows[idx].lot_no = e.target.value;
            }
        });
        rowsBody.addEventListener('change', function (e) {
            if (e.target.classList.contains('coil-part-select')) {
                const idx = parseInt(e.target.dataset.idx, 10);
                if (isNaN(idx) || !coilState.rows[idx]) return;
                coilState.rows[idx].part_number = e.target.value;
                renderCoilRows();
                updatePreview();
            } else if (e.target.classList.contains('coil-initial-input')) {
                // 期初半卷：行内复选框 → state + 预览角标实时同步
                const idx = parseInt(e.target.dataset.idx, 10);
                if (isNaN(idx) || !coilState.rows[idx]) return;
                coilState.rows[idx].is_initial_half = e.target.checked;
                updatePreview();
            }
        });
    }

    // 出库长度：实时刷新换算预览；失焦校验不超过卷长（mm）
    const outBody = document.getElementById('outboundRowsBody');
    if (outBody) {
        outBody.addEventListener('input', function (e) {
            if (!e.target.classList.contains('outbound-length')) return;
            const idx = parseInt(e.target.dataset.idx, 10);
            const coil = outboundState.coils[idx];
            if (!coil) return;
            const len = parseFloat(e.target.value);
            const previewCell = outBody.querySelector('.outbound-preview[data-idx="' + idx + '"]');
            if (previewCell) {
                const unit = coil.unit || '';
                previewCell.textContent = (unit ? unit + ': ' : '') + convertPreview(len, unit);
            }
        });
        outBody.addEventListener('change', function (e) {
            if (!e.target.classList.contains('outbound-length')) return;
            const idx = parseInt(e.target.dataset.idx, 10);
            const coil = outboundState.coils[idx];
            if (!coil) return;
            const len = parseFloat(e.target.value);
            const totalMm = coilTotalMm(coil);
            if (totalMm != null && len > totalMm) {
                showToast('error', '卷标 ' + coil.coil_id + ' 出库长度不能超过卷长 ' + totalMm + 'mm');
                e.target.value = totalMm;
                const previewCell = outBody.querySelector('.outbound-preview[data-idx="' + idx + '"]');
                if (previewCell) {
                    const unit = coil.unit || '';
                    previewCell.textContent = (unit ? unit + ': ' : '') + convertPreview(totalMm, unit);
                }
            }
        });
    }
});
