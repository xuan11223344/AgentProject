// 页面共用状态：当前会话 ID 用于把多轮消息写到同一条 MySQL 会话。
const $ = (selector) => document.querySelector(selector);
let currentSession = null;
let toastTimer = null;
let modelControlsLoaded = false;
let previousEnabledIds = new Set();

// 所有 JSON API 都通过同一个函数访问，服务端错误会变成页面提示。
async function api(url, options = {}) {
  const response = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    ...options
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `请求失败 (${response.status})`);
  return data;
}

// 逐段读取 SSE，保留跨网络分片的半条消息。
async function readEvents(url, payload, onEvent) {
  const response = await fetch(url, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload)
  });
  if (!response.ok) {
    const body = await response.json();
    throw new Error(body.error || '请求失败');
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  while (true) {
    const { value, done } = await reader.read();
    buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
    const events = buffer.split('\n\n');
    buffer = events.pop() || '';
    for (const event of events) {
      const line = event.split('\n').find(part => part.startsWith('data: '));
      if (line) onEvent(JSON.parse(line.slice(6)));
    }
    if (done) break;
  }
}

// 显示短暂的操作结果或错误信息。
function notify(message) {
  const toast = $('#toast');
  toast.textContent = message;
  toast.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove('show'), 2600);
}

// 切换主导航，并在进入页面时刷新对应的数据。
function showView(name) {
  document.querySelectorAll('.page').forEach(page => page.classList.toggle('active', page.id === `view-${name}`));
  document.querySelectorAll('.nav-item').forEach(button => button.classList.toggle('active', button.dataset.view === name));
  const labels = { home: '项目概览', rag: '知识库问答', agent: 'Agent 工具流', gateway: '模型网关', logs: '调用记录' };
  $('#crumb').textContent = labels[name] || '项目概览';
  if (name === 'rag') loadDocuments();
  if (name === 'gateway') { loadModels(); loadPrompt(); }
  if (name === 'logs') loadLogs();
}
document.querySelectorAll('.nav-item').forEach(button => button.addEventListener('click', () => showView(button.dataset.view)));

function bytesLabel(bytes) {
  return bytes < 1024 ? `${bytes} B` : bytes < 1024 * 1024 ? `${(bytes / 1024).toFixed(1)} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

// 从 MySQL 读取文档列表，并把删除动作绑定到每一行。
async function loadDocuments() {
  try {
    const { items } = await api('/api/documents');
    $('#docBadge').textContent = items.length;
    $('#docCount').textContent = items.length ? `${items.length} 份文档已建立索引` : '尚未添加文档';
    $('#homeDocs').textContent = `${items.length} 份文档`;
    $('#docList').innerHTML = items.length ? items.map(item => `
      <div class="doc-row"><div class="file-icon">${item.name.toLowerCase().endsWith('.pdf') ? '▧' : '▤'}</div>
      <div class="doc-info"><strong title="${escapeHtml(item.name)}">${escapeHtml(item.name)}</strong><small>${item.chunks} 个片段 · ${bytesLabel(item.size)}</small></div>
      <button class="reindex-doc" data-reindex-doc="${item.id}" title="按当前 Embedding 配置重建索引">↻</button>
      <button class="delete-doc" data-delete-doc="${item.id}" title="删除文档">×</button></div>`).join('') : '<div class="empty-state"><div class="empty-icon">▤</div><strong>还没有文档</strong><span>上传文档开始构建知识库</span></div>';
    // 模型安装或配置发生变化后，可对旧文档手动重建索引。
    document.querySelectorAll('[data-reindex-doc]').forEach(button => button.addEventListener('click', async () => {
      button.disabled = true;
      try {
        await api(`/api/documents/${button.dataset.reindexDoc}/reindex`, { method: 'POST', body: '{}' });
        notify('文档索引已重建');
        loadDocuments();
      } catch (error) { notify(error.message); }
      finally { button.disabled = false; }
    }));
    document.querySelectorAll('[data-delete-doc]').forEach(button => button.addEventListener('click', async () => {
      try { await fetch(`/api/documents/${button.dataset.deleteDoc}`, { method: 'DELETE' }); loadDocuments(); notify('文档已删除'); }
      catch (error) { notify(error.message); }
    }));
  } catch (error) { notify(error.message); }
}

// 把文件名和模型返回内容当作文字插入，避免当作 HTML 执行。
function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[char]);
}

// 读取文件二进制后用 Base64 发送，服务端负责保存和建立索引。
$('#uploadBtn').addEventListener('click', () => $('#fileInput').click());
$('#fileInput').addEventListener('change', async event => {
  const files = [...event.target.files];
  for (const file of files) {
    if (file.size > 15 * 1024 * 1024) { notify(`${file.name} 超过 15 MB，已跳过`); continue; }
    try {
      const bytes = new Uint8Array(await file.arrayBuffer());
      let binary = '';
      for (let i = 0; i < bytes.length; i += 32768) binary += String.fromCharCode(...bytes.subarray(i, i + 32768));
      const content_base64 = btoa(binary);
      await api('/api/documents', { method: 'POST', body: JSON.stringify({ name: file.name, content_base64 }) });
      notify(`${file.name} 已加入知识库`);
    } catch (error) { notify(`${file.name}：${error.message}`); }
  }
  event.target.value = '';
  loadDocuments();
});

// 创建一条聊天消息；来源标签只根据服务端返回的引用生成。
function addChatMessage(role, content, citations = []) {
  const host = $('#chatMessages');
  host.querySelector('.welcome-message')?.remove();
  const row = document.createElement('div');
  row.className = `chat-row ${role}`;
  const avatar = document.createElement('div'); avatar.className = 'chat-avatar'; avatar.textContent = role === 'user' ? '陈' : '✳';
  const bubble = document.createElement('div'); bubble.className = 'chat-bubble'; bubble.textContent = content;
  if (citations.length) {
    const list = document.createElement('div'); list.className = 'citation-list';
    citations.forEach(citation => {
      const tag = document.createElement('span'); tag.className = 'citation';
      tag.textContent = `${citation.document} · 片段 ${citation.chunk}`;
      list.appendChild(tag);
    });
    bubble.appendChild(list);
  }
  row.append(avatar, bubble); host.appendChild(row); host.scrollTop = host.scrollHeight;
  return bubble;
}

// 以 SSE 接收回答片段，同时把本轮 session_id 保存到前端状态。
$('#chatForm').addEventListener('submit', async event => {
  event.preventDefault();
  const question = $('#chatInput').value.trim();
  if (!question) return;
  $('#chatInput').value = '';
  addChatMessage('user', question);
  const bubble = addChatMessage('assistant', '正在检索并整理回答…');
  let answer = '';
  let citations = [];
  try {
    await readEvents('/api/chat/stream', { question, session_id: currentSession, model_id: $('#chatModel').value || null }, data => {
      if (data.delta) { answer += data.delta; bubble.textContent = answer; $('#chatMessages').scrollTop = $('#chatMessages').scrollHeight; }
      if (data.session_id) currentSession = data.session_id;
      if (data.citations) citations = data.citations;
      if (data.warning) notify(data.warning);
    });
    bubble.textContent = answer;
    if (citations.length) {
      const list = document.createElement('div'); list.className = 'citation-list';
      citations.forEach(citation => { const tag = document.createElement('span'); tag.className = 'citation'; tag.textContent = `${citation.document} · 片段 ${citation.chunk}`; list.appendChild(tag); });
      bubble.appendChild(list);
    }
  } catch (error) { bubble.textContent = error.message; }
});
$('#chatInput').addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); $('#chatForm').requestSubmit(); }
});
document.querySelectorAll('[data-question]').forEach(button => button.addEventListener('click', () => { $('#chatInput').value = button.dataset.question; $('#chatInput').focus(); }));
$('#newChatBtn').addEventListener('click', () => {
  currentSession = null;
  $('#chatMessages').innerHTML = '<div class="welcome-message"><div class="welcome-spark">✦</div><h3>从你的资料中寻找答案</h3><p>上传文档后，可以直接提问。回答会附上相关来源片段。</p></div>';
  notify('已开始新对话');
});

// 根据所选 Agent 工具显示该工具需要的输入字段。
async function updateToolArgs() {
  const tool = $('#agentTool').value;
  const host = $('#toolArgs');
  if (tool === 'json_query') host.innerHTML = '<textarea id="jsonData" placeholder="JSON 数组，例如 [{&quot;score&quot;: 82},{&quot;score&quot;: 91}]"></textarea><select id="jsonOperation"><option value="average">计算平均值</option><option value="sum">计算总和</option><option value="count">统计数量</option><option value="keys">列出字段</option></select><input id="jsonField" placeholder="数值字段名，如 score">';
  else if (tool === 'http_get') host.innerHTML = '<input class="full" id="httpUrl" placeholder="https://example.com/api">';
  else if (tool === 'document_summary') {
    host.innerHTML = '<select class="full" id="agentDocument"><option value="">正在读取文档</option></select>';
    try {
      const { items } = await api('/api/documents');
      const select = $('#agentDocument');
      if (select) select.innerHTML = items.length ? items.map(item => `<option value="${item.id}">${escapeHtml(item.name)}</option>`).join('') : '<option value="">请先上传文档</option>';
    } catch (error) { notify(error.message); }
  }
  else host.innerHTML = '';
}
$('#agentTool').addEventListener('change', updateToolArgs);
updateToolArgs();
// 提交任务并按「选工具 → 执行 → 回答」顺序展示执行轨迹。
$('#runAgent').addEventListener('click', async () => {
  const task = $('#agentTask').value.trim();
  if (!task) return notify('请先写下任务描述');
  const tool = $('#agentTool').value;
  const args = { model_id: $('#agentModel').value || null };
  if (tool !== 'auto') args.tool = tool;
  if (tool === 'json_query') {
    try { args.tool_args = { data: JSON.parse($('#jsonData').value || '[]'), operation: $('#jsonOperation').value, field: $('#jsonField').value.trim() }; }
    catch { return notify('JSON 格式有误，请检查后重试'); }
  } else if (tool === 'http_get') args.tool_args = { url: $('#httpUrl').value.trim() };
  else if (tool === 'document_summary') args.tool_args = { document_id: Number($('#agentDocument').value) };
  else if (tool === 'kb_search') args.tool_args = { query: task };
  const trace = $('#trace');
  trace.innerHTML = '';
  $('#runAgent').disabled = true;
  let answer = '';
  let answerBox = null;
  let finished = false;
  function addStep(label, title, text = '') {
    const step = document.createElement('div'); step.className = 'trace-step';
    const small = document.createElement('small'); small.textContent = label;
    const heading = document.createElement('strong'); heading.textContent = title;
    const pre = document.createElement('pre'); pre.textContent = text;
    step.append(small, heading, pre); trace.appendChild(step);
    return pre;
  }
  try {
    await readEvents('/api/agent/stream', { task, ...args }, event => {
      if (event.type === 'plan') addStep('STEP 01 · TOOL', event.tool === 'direct' ? '直接回答' : event.tool, JSON.stringify(event.tool_args, null, 2));
      if (event.type === 'result') addStep('STEP 02 · RESULT', '工具结果', JSON.stringify(event.result, null, 2));
      if (event.type === 'delta') {
        if (!answerBox) answerBox = addStep('STEP 03 · RESPONSE', 'Agent 回复');
        answer += event.delta; answerBox.textContent = answer;
      }
      if (event.type === 'warning' || event.type === 'error') addStep('NOTICE', '调用提示', event.message);
      if (event.type === 'done') {
        finished = true;
        addStep('DONE', event.ok === false ? '任务结束，回答可能不完整' : '任务完成', `${event.duration_ms} ms`);
      }
    });
    // 网络断开时保留已显示的正文，并提示用户回答可能不完整。
    if (!finished) addStep('NOTICE', '连接提前结束', '已保留收到的内容，请重试以获取完整回答。');
  } catch (error) { addStep('ERROR', '任务未完成', error.message); }
  finally { $('#runAgent').disabled = false; }
});

// 保存当前配置供编辑表单使用，服务端不会返回密钥。
let currentModels = [];
let editingModelId = null;

// 切换编辑状态时清空密钥输入，避免意外覆盖已保存的密钥。
function editModel(model) {
  editingModelId = model.id;
  $('#modelName').value = model.name;
  $('#modelProvider').value = model.provider;
  $('#modelUrl').value = model.base_url;
  $('#modelModel').value = model.model;
  $('#modelKey').value = '';
  $('#modelKey').placeholder = '留空保留原密钥';
  $('#clearKey').checked = false;
  $('#clearKeyWrap').hidden = false;
  $('#cancelModelEdit').hidden = false;
  $('#modelFormTitle').textContent = '编辑连接';
  $('#saveModel').textContent = '保存修改';
  $('#modelName').focus();
}

function resetModelForm() {
  editingModelId = null;
  $('#modelName').value = '';
  $('#modelKey').value = '';
  $('#modelKey').placeholder = 'sk-…';
  $('#clearKey').checked = false;
  $('#clearKeyWrap').hidden = true;
  $('#cancelModelEdit').hidden = true;
  $('#modelFormTitle').textContent = '添加连接';
  $('#saveModel').textContent = '保存模型连接';
}

// 读取模型配置并隐藏 API Key；支持编辑、启停和删除。
async function loadModels() {
  try {
    const { items } = await api('/api/models');
    currentModels = items;
    $('#homeModels').textContent = `${items.length} 个模型`;
    const enabled = items.filter(model => model.enabled);
    // 保留当前选择，停用的模型会自动从调用列表中移除。
    for (const selector of ['#chatModel', '#agentModel']) {
      const select = $(selector);
      const selected = select.value;
      const defaultModel = enabled.find(model => model.is_default);
      const defaultLabel = defaultModel ? `默认模型（${escapeHtml(defaultModel.name)}）` : '默认模型';
      select.innerHTML = `<option value="">${defaultLabel}</option>` + enabled.map(model => `<option value="${model.id}">${escapeHtml(model.name)}</option>`).join('');
      select.value = enabled.some(model => String(model.id) === selected) ? selected : '';
    }
    const compare = $('#compareModels');
    const selectedIds = new Set([...compare.selectedOptions].map(option => option.value));
    compare.innerHTML = enabled.map(model => `<option value="${model.id}" ${!modelControlsLoaded || !previousEnabledIds.has(String(model.id)) || selectedIds.has(String(model.id)) ? 'selected' : ''}>${escapeHtml(model.name)}</option>`).join('');
    previousEnabledIds = new Set(enabled.map(model => String(model.id)));
    modelControlsLoaded = true;
    $('#modelList').innerHTML = items.length ? items.map(model => `<div class="model-row"><div class="provider-icon ${model.provider}">${model.provider === 'ollama' ? '◉' : '✦'}</div><div class="model-details"><strong>${escapeHtml(model.name)}</strong><small>${escapeHtml(model.model)} · ${escapeHtml(model.base_url)}</small></div><button class="model-toggle ${model.enabled ? 'enabled' : ''}" data-toggle-model="${model.id}" data-enabled="${Boolean(model.enabled)}">${model.enabled ? '停用' : '启用'}</button><button class="remove-model" data-remove-model="${model.id}" title="删除连接">×</button></div>`).join('') : '<div class="compare-empty">还没有模型连接</div>';
    // 默认开关只允许选中已启用模型，选中后自动替换原默认模型。
    document.querySelectorAll('.model-row').forEach((row, index) => {
      const model = items[index];
      const defaultButton = document.createElement('button');
      defaultButton.type = 'button';
      defaultButton.className = 'default-model-switch';
      defaultButton.setAttribute('role', 'switch');
      defaultButton.setAttribute('aria-checked', String(Boolean(model.is_default)));
      defaultButton.setAttribute('aria-label', `${model.name} 设为默认模型`);
      defaultButton.innerHTML = '<span class="default-switch-track"></span><span>默认</span>';
      defaultButton.disabled = !model.enabled;
      defaultButton.title = model.enabled ? '设为默认模型' : '请先启用模型';
      defaultButton.addEventListener('click', async () => {
        if (model.is_default) return notify('请选择其他模型来切换默认值');
        const switches = [...document.querySelectorAll('.default-model-switch')];
        switches.forEach(button => { button.disabled = true; });
        try {
          await api(`/api/models/${model.id}/default`, { method: 'POST', body: '{}' });
          await loadModels();
          notify('默认模型已更新');
        } catch (error) {
          notify(error.message);
          switches.forEach(button => { button.disabled = false; });
          document.querySelectorAll('.model-row').forEach((item, i) => {
            item.querySelector('.default-model-switch').disabled = !items[i].enabled;
          });
        }
      });
      row.insertBefore(defaultButton, row.querySelector('[data-toggle-model]'));
      const button = document.createElement('button');
      button.className = 'edit-model';
      button.textContent = '编辑';
      button.addEventListener('click', () => editModel(model));
      row.insertBefore(button, row.querySelector('[data-toggle-model]'));
    });
    document.querySelectorAll('[data-toggle-model]').forEach(button => button.addEventListener('click', async () => {
      try {
        await api(`/api/models/${button.dataset.toggleModel}/status`, { method: 'POST', body: JSON.stringify({ enabled: button.dataset.enabled !== 'true' }) });
        await loadModels();
        notify('模型状态已更新');
      } catch (error) { notify(error.message); }
    }));
    document.querySelectorAll('[data-remove-model]').forEach(button => button.addEventListener('click', async () => {
      if (!confirm('确定删除此模型连接？')) return;
      try {
        await api(`/api/models/${button.dataset.removeModel}`, { method: 'DELETE' });
        if (String(editingModelId) === button.dataset.removeModel) resetModelForm();
        await loadModels();
      }
      catch (error) { notify(error.message); }
    }));
  } catch (error) { notify(error.message); }
}
$('#modelProvider').addEventListener('change', () => {
  const ollama = $('#modelProvider').value === 'ollama';
  $('#modelUrl').value = ollama ? 'http://localhost:11434' : 'https://api.openai.com/v1';
  $('#modelModel').value = ollama ? 'qwen2.5:7b' : 'gpt-4o-mini';
});
$('#addModelBtn').addEventListener('click', () => { resetModelForm(); $('#modelName').focus(); });
$('#cancelModelEdit').addEventListener('click', resetModelForm);
// 保存模型 Provider 配置；密钥只发送给本机后端并保存在 MySQL。
$('#saveModel').addEventListener('click', async () => {
  const model = { name: $('#modelName').value.trim(), provider: $('#modelProvider').value, base_url: $('#modelUrl').value.trim(), model: $('#modelModel').value.trim(), api_key: $('#modelKey').value.trim() };
  model.clear_key = $('#clearKey').checked;
  const url = editingModelId === null ? '/api/models' : `/api/models/${editingModelId}/update`;
  try {
    await api(url, { method: 'POST', body: JSON.stringify(model) });
    resetModelForm();
    await loadModels();
    notify('模型连接已保存');
  }
  catch (error) { notify(error.message); }
});

// 将同一 Prompt 并发发送到选中的模型，分别显示回答和耗时。
$('#compareBtn').addEventListener('click', async () => {
  const prompt = $('#comparePrompt').value.trim();
  if (!prompt) return notify('请先填写测试问题');
  const model_ids = [...$('#compareModels').selectedOptions].map(option => Number(option.value));
  if (!model_ids.length) return notify('请选择至少一个已启用模型');
  $('#compareResults').innerHTML = '<div class="compare-empty">正在并发请求已启用模型…</div>';
  $('#compareBtn').disabled = true;
  const cards = new Map();
  try {
    await readEvents('/api/models/compare/stream', { prompt, model_ids }, event => {
      if (event.type === 'start') {
        if (!cards.size) $('#compareResults').innerHTML = '';
        const card = document.createElement('div'); card.className = 'compare-card';
        card.innerHTML = `<div class="compare-card-head"><strong>${escapeHtml(event.name)}</strong><span>生成中</span></div><p></p>`;
        $('#compareResults').appendChild(card); cards.set(event.id, card);
      }
      const card = cards.get(event.id);
      if (card && event.type === 'delta') card.querySelector('p').textContent += event.delta;
      if (card && event.type === 'error') { card.querySelector('p').textContent += event.message; card.querySelector('span').textContent = '调用失败'; }
      if (card && event.type === 'finish' && card.querySelector('span').textContent !== '调用失败') card.querySelector('span').textContent = `${event.duration_ms} ms`;
    });
  } catch (error) { $('#compareResults').innerHTML = `<div class="compare-empty">${escapeHtml(error.message)}</div>`; }
  finally { $('#compareBtn').disabled = false; }
});

// 初次打开网关时载入当前 Prompt 模板。
async function loadPrompt() {
  try {
    const { items } = await api('/api/prompts');
    if (items.length) { $('#promptName').value = items[0].name; $('#promptTemplate').value = items[0].template; $('#savePrompt').dataset.id = items[0].id; }
  } catch (error) { notify(error.message); }
}
// 保存 Prompt 内容；服务端会在更新时增加版本号。
$('#savePrompt').addEventListener('click', async () => {
  const payload = { id: Number($('#savePrompt').dataset.id) || undefined, name: $('#promptName').value.trim(), template: $('#promptTemplate').value.trim() };
  try { await api('/api/prompts', { method: 'POST', body: JSON.stringify(payload) }); await loadPrompt(); notify('Prompt 模板已保存'); }
  catch (error) { notify(error.message); }
});

// 刷新调用总量、平均耗时和最近请求表格。
async function loadLogs() {
  try {
    const { items, stats } = await api('/api/logs?limit=100');
    $('#statTotal').textContent = stats.total || 0;
    $('#statLatency').textContent = stats.total ? Math.round(stats.avg_ms) : '—';
    $('#statErrors').textContent = stats.errors || 0;
    $('#logRows').innerHTML = items.length ? items.map(item => `<tr><td>${new Date(item.created_at).toLocaleString()}</td><td>${escapeHtml(item.model_name)}</td><td>${escapeHtml(item.purpose)}</td><td>${item.duration_ms} ms</td><td><span class="${item.status === 'success' ? 'status-success' : 'status-error'}">${item.status === 'success' ? '成功' : '异常'}</span></td><td title="${escapeHtml(item.input_preview)}">${escapeHtml(item.input_preview || '—')}</td><td class="log-detail-cell"><details><summary>查看详情</summary><strong>输入</strong><pre>${escapeHtml(item.input_preview || '—')}</pre><strong>输出</strong><pre>${escapeHtml(item.output_preview || '—')}</pre>${item.error ? `<strong>错误</strong><pre>${escapeHtml(item.error)}</pre>` : ''}</details></td></tr>`).join('') : '<tr><td colspan="7" class="table-empty">暂无调用记录</td></tr>';
  } catch (error) {
    $('#logRows').innerHTML = `<tr><td colspan="7" class="table-empty">记录加载失败，${escapeHtml(error.message)}</td></tr>`;
    notify(error.message);
  }
}
$('#refreshLogs').addEventListener('click', loadLogs);

// 首屏轻量初始化：确认服务可达并加载导航卡片的统计数字。
api('/api/health').then(() => { $('#serviceText').textContent = '服务已连接'; }).catch(() => { $('#serviceText').textContent = '服务未连接'; });
loadDocuments();
loadModels();
