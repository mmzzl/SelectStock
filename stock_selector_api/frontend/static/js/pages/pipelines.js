/* 交易流水线页：可视化编排 step（元数据驱动）→ 强校验 → 试运行 → 应用写真源。
 * 保存≠生效：草稿存库，点「应用」校验+闸门+当前密码二次确认后原子写 config/pipeline_active.json。
 * 超管专属：所有按钮按 App.can('pipeline:*') 显隐；服务端重复校验，前端只是便利性。
 */
(function () {
  const esc = AppUI.escapeHtml;
  let opts = null;          // /pipelines/options
  let rows = [];
  let active = null;
  let curPage = 1;
  let host = null;
  let editor = null;        // 当前编辑的草稿 {id,name,remark,dry_run,steps}

  function fmtTime(value) {
    const s = String(value || '');
    if (!s) return '';
    const hasOffset = /Z$|[+-]\d{2}:?\d{2}$/.test(s);
    const d = new Date(hasOffset ? s : s.replace(' ', 'T') + 'Z');
    return Number.isNaN(d.getTime()) ? s : d.toLocaleString('zh-CN', { hour12: false });
  }

  function selOptions(values, current, empty) {
    const list = (empty ? [empty] : []).concat(values || []);
    return list.map((v) => {
      const value = typeof v === 'string' ? v : v.value;
      const label = typeof v === 'string' ? v : v.label;
      return '<option value="' + esc(value) + '"' + (value === current ? ' selected' : '') + '>' + esc(label) + '</option>';
    }).join('');
  }

  // ---------- step 卡片（state → DOM → state） ----------
  function stepCard(step, idx, total) {
    const o = opts || {};
    const paramsMeta = (o.params_meta && o.params_meta[step.action]) || {};
    let paramsHtml = '';
    Object.keys(paramsMeta).forEach((key) => {
      const spec = paramsMeta[key] || {};
      const value = (step.params || {})[key] || '';
      if (spec.type === 'list[str]') {
        paramsHtml += '<label class="mini-label">' + esc(key) + '（逗号分隔）</label>' +
          '<input class="mini-input" data-p="' + esc(key) + '" data-pt="list" value="' + esc(Array.isArray(value) ? value.join(',') : value) + '">';
      } else {
        paramsHtml += '<label class="mini-label">' + esc(key) + '</label>' +
          '<select class="mini-sel" data-p="' + esc(key) + '" data-pt="str">' +
          selOptions(spec.choices || [], value, { value: '', label: '（默认）' }) + '</select>';
      }
    });

    let routesHtml = '';
    if (step.action === 'watch') {
      routesHtml = '<div class="rs-routes"><span class="mini-label">outcome 路由</span>' +
        (o.routes || []).map((outcome) =>
          '<label class="mini-label">' + esc(outcome) + ' →</label>' +
          '<select class="mini-sel" data-r="' + esc(outcome) + '">' +
          selOptions((editor.steps || []).map((s) => s.name), (step.routes || {})[outcome] || '',
            { value: '', label: '（顺序）' }) + '</select>').join('') + '</div>';
    }

    return '<div class="row-card pl-step" data-idx="' + idx + '">' +
      '<div class="pl-step-head">' +
        '<strong>#' + (idx + 1) + '</strong>' +
        '<input class="mini-input pl-name" data-k="name" value="' + esc(step.name || '') + '" placeholder="step 名">' +
        '<select class="mini-sel pl-action" data-k="action">' +
          selOptions(o.actions || [], step.action) + '</select>' +
        '<button class="btn btn-sm" data-mv="up"' + (idx === 0 ? ' disabled' : '') + '>↑</button>' +
        '<button class="btn btn-sm" data-mv="down"' + (idx === total - 1 ? ' disabled' : '') + '>↓</button>' +
        '<button class="btn btn-sm btn-danger" data-rm="1">删</button>' +
      '</div>' +
      '<div class="pl-step-body">' +
        '<label class="mini-label">when</label><select class="mini-sel" data-k="when">' +
          selOptions([''].concat([].concat.apply([], Object.keys(o.when || {}).map((sec) =>
            (o.when[sec] || []).map((k) => sec + ':' + k)))), step.when || '',
            { value: '', label: '（总是执行）' }) + '</select>' +
        '<label class="mini-label">on_success</label><select class="mini-sel" data-k="on_success">' +
          selOptions((editor.steps || []).map((s) => s.name), step.on_success || '',
            { value: '', label: '（顺序下一步）' }) + '</select>' +
        '<label class="mini-label">on_fail</label><select class="mini-sel" data-k="on_fail">' +
          selOptions(['halt', 'skip', 'retry:2', 'goto:report'], step.on_fail || '',
            { value: '', label: '（默认 halt）' }) + '</select>' +
        paramsHtml + routesHtml +
      '</div></div>';
  }

  // modal 由 AppUI.openForm 插到 document.body，不在页面 host 内：统一从 modal 取编辑器节点
  function editorRoot() {
    return (host && host.querySelector('.modal-mask')) ||
      document.querySelector('.modal-mask') || host;
  }

  function renderSteps() {
    const box = editorRoot().querySelector('#pl-steps');
    if (!box || !editor) return;
    box.innerHTML = (editor.steps || []).map((s, i) => stepCard(s, i, editor.steps.length)).join('') ||
      '<div class="hint">还没有 step，点下方「+ 添加 step」开始编排。</div>';
  }

  function readSteps() {
    const cards = Array.from(editorRoot().querySelectorAll('#pl-steps .pl-step'));
    return cards.map((card) => {
      const step = { name: '', action: '', when: null, params: {}, on_success: null, on_fail: null, routes: {} };
      card.querySelectorAll('[data-k]').forEach((el) => {
        const v = el.value;
        if (el.dataset.k === 'when') step.when = v || null;
        else step[el.dataset.k] = v || null;
      });
      card.querySelectorAll('[data-p]').forEach((el) => {
        if (!el.value) return;
        step.params[el.dataset.p] = el.dataset.pt === 'list'
          ? el.value.split(',').map((x) => x.trim()).filter(Boolean) : el.value;
      });
      card.querySelectorAll('[data-r]').forEach((el) => {
        if (el.value) step.routes[el.dataset.r] = el.value;
      });
      if (step.action !== 'watch') step.routes = {};
      if (!Object.keys(step.params || {}).length) step.params = {};
      return step;
    });
  }

  function syncEditor() {
    if (!editor) return;
    editor.steps = readSteps();
  }

  function bindStepEvents() {
    const box = editorRoot().querySelector('#pl-steps');
    if (!box) return;
    box.onclick = (e) => {
      const btn = e.target.closest('button');
      if (!btn) return;
      const card = btn.closest('.pl-step');
      if (!card) return;
      syncEditor();
      const idx = Number(card.dataset.idx);
      if (btn.dataset.rm) editor.steps.splice(idx, 1);
      if (btn.dataset.mv === 'up' && idx > 0) {
        [editor.steps[idx - 1], editor.steps[idx]] = [editor.steps[idx], editor.steps[idx - 1]];
      }
      if (btn.dataset.mv === 'down' && idx < editor.steps.length - 1) {
        [editor.steps[idx + 1], editor.steps[idx]] = [editor.steps[idx], editor.steps[idx + 1]];
      }
      renderSteps();
    };
    box.onchange = (e) => {
      if (e.target.dataset.k === 'action') { syncEditor(); renderSteps(); }
    };
  }

  function editorHtml(ed) {
    const o = opts || {};
    return '<div class="pl-editor">' +
      '<div class="card-head"><h3>编排 step</h3><span class="hint">动作来自服务端白名单；写动作（place/cancel）后必须跟 read_orders 回读，否则服务端拒存。</span></div>' +
      '<div class="pl-meta">' +
        '<label class="mini-label">名称</label><input id="pl-name" class="mini-input" value="' + esc(ed.name || '') + '">' +
        '<label class="mini-label">备注</label><input id="pl-remark" class="mini-input" value="' + esc(ed.remark || '') + '">' +
        '<label class="mini-label">模式</label><select id="pl-dry" class="mini-sel">' +
          '<option value="true"' + (ed.dry_run !== false ? ' selected' : '') + '>演练 dry-run（推荐）</option>' +
          '<option value="false"' + (ed.dry_run === false ? ' selected' : '') + '>真机 LIVE（需 P0 校准+总闸未拉响）</option>' +
        '</select>' +
      '</div>' +
      '<div id="pl-steps"></div>' +
      '<button class="btn btn-sm" id="pl-add">+ 添加 step</button>' +
      '<div id="pl-errors" class="pl-errors"></div>' +
      '<div class="pl-actions">' +
        '<button class="btn" id="pl-save">保存草稿</button>' +
        '<button class="btn" id="pl-validate">校验</button>' +
        '<button class="btn" id="pl-dryrun">试运行</button>' +
        '<button class="btn btn-primary" id="pl-apply">应用（写真源）</button>' +
      '</div>' +
      '<div id="pl-run" class="pl-run"></div>' +
      '</div>';
  }

  function openEditor(row) {
    const isNew = !row;
    editor = isNew
      ? { id: '', name: '', remark: '', dry_run: true,
          steps: [
            { name: 'preflight', action: 'preflight', on_fail: 'halt' },
            { name: 'read_positions', action: 'read_positions', on_fail: 'halt' },
            { name: 'place', action: 'place', params: { intent: 'condition_order' }, on_success: 'verify_place' },
            { name: 'verify_place', action: 'read_orders', params: { assert: ['code', 'price', 'qty', 'side'] } },
            { name: 'watch', action: 'watch', when: 'session:continuous', routes: {
              filled: 'report', partial: 'report', untouched: 'cancel_rest', closed: 'cancel_rest', invalid: 'cancel_invalid' } },
            { name: 'cancel_rest', action: 'cancel', params: { target: 'rest' }, on_success: 'verify_cancel_rest' },
            { name: 'verify_cancel_rest', action: 'read_orders', on_fail: 'halt' },
            { name: 'cancel_invalid', action: 'cancel', params: { target: 'invalid' }, on_success: 'verify_cancel_invalid' },
            { name: 'verify_cancel_invalid', action: 'read_orders', on_fail: 'halt' },
            { name: 'report', action: 'report' },
          ] }
      : { id: row.id, name: row.name, remark: row.remark || '', dry_run: row.dry_run !== false,
          steps: JSON.parse(JSON.stringify(row.steps || [])) };
    // openForm 只负责挂 modal 外壳；默认「确定」按钮被移除，操作全走自定义按钮
    AppUI.openForm(isNew ? '新建流水线' : '编辑流水线 · ' + row.name, editorHtml(editor), async () => {});
    bindEditorButtons(isNew);
    renderSteps();
    bindStepEvents();
  }

  function bindEditorButtons(isNew) {
    const modal = host.querySelector('.modal-mask') || document.querySelector('.modal-mask');
    if (!modal) return;
    const hideOk = modal.querySelector('#modal-ok');
    if (hideOk) hideOk.remove();   // 用自定义操作区代替默认「确定」

    const sync = () => {
      syncEditor();
      editor.name = modal.querySelector('#pl-name').value;
      editor.remark = modal.querySelector('#pl-remark').value;
      editor.dry_run = modal.querySelector('#pl-dry').value === 'true';
    };
    const payload = () => ({ name: editor.name, remark: editor.remark, dry_run: editor.dry_run, steps: editor.steps });
    const showErrors = (errors) => {
      const box = modal.querySelector('#pl-errors');
      box.innerHTML = (errors || []).map((e) => '<div class="err-line">✗ ' + esc(e) + '</div>').join('');
    };
    const showRun = (run) => {
      const box = modal.querySelector('#pl-run');
      if (!run || !run.events) { box.innerHTML = ''; return; }
      box.innerHTML = '<div class="card-head"><h3>试运行事件流</h3>' +
        '<span class="tag ' + (run.halted ? 'red' : 'green') + '">' + (run.halted ? 'HALTED' : 'OK') + '</span></div>' +
        run.events.map((e) => '<div class="small">' +
          '<span class="tag ' + (e.halted ? 'red' : e.skipped ? 'gray' : e.ok ? 'green' : 'red') + '">' + esc(e.step) + '</span> ' +
          esc(e.action) + (e.error ? ' — ' + esc(e.error) : '') + '</div>').join('');
    };

    modal.querySelector('#pl-add').onclick = () => {
      sync();
      editor.steps.push({ name: 'step' + (editor.steps.length + 1), action: 'report' });
      renderSteps(); bindStepEvents();
    };
    modal.querySelector('#pl-validate').onclick = async () => {
      sync();
      if (!editor.id) {
        const r = await API.pipelineValidateDraft(payload()).catch((e) => ({ ok: false, errors: [e.message] }));
        showErrors(r.errors || (r.ok ? [] : ['校验失败'])); return;
      }
      const r = await API.pipelineValidate(editor.id);
      showErrors(r.errors || []);
      if ((r.errors || []).length === 0) AppUI.toast('校验通过', 'success');
    };
    modal.querySelector('#pl-save').onclick = async () => {
      sync();
      try {
        if (isNew) await API.createPipeline(payload());
        else await API.updatePipeline(editor.id, payload());
        AppUI.toast('草稿已保存；保存≠生效，点「应用」才写真源', 'success');
        modal.remove(); loadRows();
      } catch (e) { /* toast 已提示 */ }
    };
    modal.querySelector('#pl-dryrun').onclick = async () => {
      sync();
      try {
        if (!editor.id) {
          const v = await API.pipelineValidateDraft(payload());
          if (!v.ok) { showErrors(v.errors); return; }
          AppUI.toast('新草稿请先保存再试运行', 'error'); return;
        }
        const run = await API.pipelineDryRun(editor.id);
        showRun(run); showErrors([]);
        AppUI.toast(run.halted ? '试运行停机：请修好步骤' : '试运行通过', run.halted ? 'error' : 'success');
      } catch (e) { /* toast 已提示 */ }
    };
    modal.querySelector('#pl-apply').onclick = async () => {
      sync();
      if (!editor.id) { AppUI.toast('请先保存草稿', 'error'); return; }
      AppUI.openForm('应用流水线 · 当前密码二次确认',
        AppUI.fPassword('password_current', '当前登录密码') +
        '<div class="hint">应用后原子写真源，执行器下一轮读取即生效。真机模式需 P0 校准且总闸未拉响。</div>',
        async (f) => {
          const data = await API.applyPipeline(editor.id, { confirm: true, password_current: f.password_current });
          AppUI.toast('已应用：' + data.name + '（' + (data.dry_run ? '演练' : '真机') + '）', 'success');
          modal.remove(); loadRows();
        });
    };
  }

  // ---------- 列表 ----------
  const COLUMNS = [
    { label: '名称', width: '150px', render: (r) => esc(r.name) +
        (r.is_active ? ' <span class="tag green">生效中</span>' : '') },
    { label: '步数', width: '60px', render: (r) => (r.steps || []).length },
    { label: '模式', width: '90px', render: (r) => r.dry_run === false
        ? '<span class="tag red">真机</span>' : '<span class="tag gray">演练</span>' },
    { label: '校验', width: '80px', render: (r) => r.validate_ok
        ? '<span class="tag green">通过</span>' : '<span class="tag red">未过</span>' },
    { label: '试运行', width: '80px', render: (r) => r.last_dry_run_ok
        ? '<span class="tag green">已过</span>' : '<span class="tag gray">未试</span>' },
    { label: '应用时间', width: '150px', render: (r) => '<span class="small">' + esc(fmtTime(r.applied_at)) + '</span>' },
  ];
  const ACTIONS = [
    { key: 'edit', label: '编辑', perm: 'pipeline:update', onClick: (r) => openEditor(r) },
    { key: 'validate', label: '校验', perm: 'pipeline:update', onClick: async (r) => {
        const v = await API.pipelineValidate(r.id);
        AppUI.toast((v.errors || []).length ? v.errors[0] : '校验通过', (v.errors || []).length ? 'error' : 'success');
      } },
    { key: 'dryrun', label: '试运行', perm: 'pipeline:dry_run', onClick: async (r) => {
        const run = await API.pipelineDryRun(r.id);
        AppUI.toast(run.halted ? '试运行停机：' + (run.halt_reason || '') : '试运行通过（' + run.events.length + ' 步）',
          run.halted ? 'error' : 'success');
      } },
    { key: 'apply', label: '应用', perm: 'pipeline:apply', onClick: (r) => {
        AppUI.openForm('应用 · 当前密码二次确认',
          AppUI.fPassword('password_current', '当前登录密码'),
          async (f) => {
            const data = await API.applyPipeline(r.id, { confirm: true, password_current: f.password_current });
            AppUI.toast('已应用：' + data.name, 'success'); loadRows();
          });
      } },
    { key: 'delete', label: '删除', perm: 'pipeline:delete', onClick: async (r) => {
        if (!AppUI.confirmBox('确认删除流水线「' + r.name + '」？（生效中的不能删）')) return;
        await API.deletePipeline(r.id);
        AppUI.toast('已删除', 'success'); loadRows();
      } },
  ];

  async function loadRows() {
    const el = host && host.querySelector('#pl-table');
    if (!el) return;
    const [page, act] = await Promise.all([
      API.pipelines({ page: curPage, size: 20 }),
      API.pipelineActive().catch(() => null),
    ]);
    rows = page.items || [];
    active = act;
    AppTable.renderTable(el, {
      columns: COLUMNS, rows,
      actions: ACTIONS.filter((a) => !a.perm || App.can(a.perm)),
      total: page.total || 0, page: curPage, size: 20,
      onPage: (p) => { curPage = p; loadRows().catch(() => {}); },
    });
    const status = host.querySelector('#pl-active');
    if (status) status.innerHTML = active
      ? '<span class="tag green">真源已应用：' + esc(active.name) + '</span>' +
        '<span class="hint">模式 ' + (active.dry_run === false ? '真机 LIVE' : '演练') +
        '；执行器每轮只读 config/pipeline_active.json，改配置无需重启。</span>'
      : '<span class="tag gray">未应用任何流水线</span><span class="hint">执行器退回内置默认日流水线（安全默认）。</span>';
  }

  App.registerPage('#/pipelines', {
    render: async (el) => {
      host = el;
      if (!opts) opts = await API.pipelineOptions();
      el.innerHTML = '<div class="page-head"><h2>自动化交易流水线</h2>' +
        '<button class="btn btn-primary" id="pl-new"' + (App.can('pipeline:create') ? '' : ' hidden') + '>+ 新建流水线</button></div>' +
        '<div id="pl-active" class="status-card"></div>' +
        '<div id="pl-table"></div>';
      el.querySelector('#pl-new').onclick = () => openEditor(null);
      await loadRows();
    },
  });
})();
