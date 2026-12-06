// State management
const state = {
  files: [],
  activeFile: null,
  fileContents: {},
  fileDiffs: {},
  viewingDiff: false,
  isRunning: false,
  pendingApproval: null
};

let sessionToken = null;

async function getSessionToken() {
  if (sessionToken) return sessionToken;
  const res = await fetch('/api/session', { cache: 'no-store' });
  if (!res.ok) {
    throw new Error(`Failed to obtain session token (${res.status})`);
  }
  const data = await res.json();
  sessionToken = data.token;
  return sessionToken;
}

async function apiFetch(url, options = {}) {
  const method = (options.method || 'GET').toUpperCase();
  const needsToken = url.startsWith('/api/') && url !== '/api/session' && method !== 'OPTIONS';
  const headers = { ...(options.headers || {}) };
  if (needsToken) {
    headers['X-Session-Token'] = await getSessionToken();
  }
  let res = await fetch(url, { ...options, headers });
  if (needsToken && res.status === 401) {
    sessionToken = null;
    headers['X-Session-Token'] = await getSessionToken();
    res = await fetch(url, { ...options, headers });
  }
  return res;
}

// DOM Elements
const statusBadge = document.getElementById('statusBadge');
const statusText = document.getElementById('statusText');
const btnUndo = document.getElementById('btnUndo');
const btnReset = document.getElementById('btnReset');
const feedScroll = document.getElementById('feedScroll');
const activityFeed = document.getElementById('activityFeed');
const composerForm = document.getElementById('composerForm');
const promptInput = document.getElementById('promptInput');
const autoApproveToggle = document.getElementById('autoApproveToggle');
const btnSend = document.getElementById('btnSend');
const fileTabs = document.getElementById('fileTabs');
const btnToggleDiff = document.getElementById('btnToggleDiff');
const btnCopyCode = document.getElementById('btnCopyCode');
const viewerContent = document.getElementById('viewerContent');

function setStatus(mode, text) {
  statusBadge.className = 'status-badge ' + mode;
  statusText.textContent = text;
}

function escapeHtml(str) {
  if (!str) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}

function scrollFeedBottom() {
  feedScroll.scrollTop = feedScroll.scrollHeight;
}

// Workspace & File Viewer Sync
async function refreshWorkspace(preferredFile = null) {
  try {
    const res = await apiFetch('/api/workspace');
    if (!res.ok) return;
    const data = await res.json();
    state.files = (data.files || []).filter(f => f.type === 'file');

    renderTabs();

    if (preferredFile && state.files.some(f => f.path === preferredFile)) {
      selectFile(preferredFile);
    } else if (state.activeFile && state.files.some(f => f.path === state.activeFile)) {
      selectFile(state.activeFile);
    } else if (state.files.length > 0) {
      selectFile(state.files[0].path);
    } else {
      state.activeFile = null;
      renderEmptyState();
    }
  } catch (e) {
    console.error('Error refreshing workspace:', e);
  }
}

function renderTabs() {
  fileTabs.innerHTML = '';
  if (state.files.length === 0) {
    return;
  }

  state.files.forEach(file => {
    const tab = document.createElement('button');
    tab.type = 'button';
    tab.className = 'file-tab' + (file.path === state.activeFile ? ' active' : '');
    tab.innerHTML = `<span>📄</span><span>${escapeHtml(file.name || file.path)}</span>`;
    tab.onclick = () => selectFile(file.path);
    fileTabs.appendChild(tab);
  });
}

async function selectFile(path) {
  state.activeFile = path;
  renderTabs();

  if (state.fileDiffs[path]) {
    btnToggleDiff.style.display = 'inline-flex';
    btnToggleDiff.textContent = state.viewingDiff ? '📄 Show Code' : '⇄ Show Changes (Diff)';
  } else {
    btnToggleDiff.style.display = 'none';
    state.viewingDiff = false;
  }

  if (state.viewingDiff && state.fileDiffs[path]) {
    renderDiff(state.fileDiffs[path]);
    return;
  }

  try {
    const res = await apiFetch(`/api/file?path=${encodeURIComponent(path)}`);
    if (!res.ok) {
      renderEmptyState(`Unable to load file: ${path}`);
      return;
    }
    const data = await res.json();
    state.fileContents[path] = data.content || '';
    renderCode(state.fileContents[path]);
  } catch (e) {
    renderEmptyState(`Error loading ${path}: ${e}`);
  }
}

function renderCode(code) {
  const lines = code.split('\n');
  let lineNumsHtml = '';
  let codeLinesHtml = '';

  lines.forEach((line, idx) => {
    lineNumsHtml += `<div>${idx + 1}</div>`;
    codeLinesHtml += `${escapeHtml(line) || ' '}\n`;
  });

  viewerContent.innerHTML = `
    <div class="code-container">
      <div class="line-numbers">${lineNumsHtml}</div>
      <div class="code-lines">${codeLinesHtml}</div>
    </div>
  `;
}

function renderDiff(diffLines) {
  let rowsHtml = '';
  diffLines.forEach(line => {
    const type = line.type;
    const text = line.text;
    const sign = text.startsWith('+') ? '+' : text.startsWith('-') ? '-' : ' ';
    rowsHtml += `
      <tr class="diff-row ${type}">
        <td class="sign">${sign}</td>
        <td>${escapeHtml(text)}</td>
      </tr>
    `;
  });

  viewerContent.innerHTML = `
    <div style="padding: 12px; overflow-x: auto;">
      <table class="diff-table">
        <tbody>${rowsHtml}</tbody>
      </table>
    </div>
  `;
}

function renderEmptyState(msg = null) {
  viewerContent.innerHTML = `
    <div class="empty-state">
      <div class="empty-state-icon">📁</div>
      <div class="empty-state-title">${msg ? 'Notice' : 'No files in workspace yet'}</div>
      <div class="empty-state-desc">
        ${msg ? escapeHtml(msg) : 'Files created by the assistant will appear here automatically. Click one of the quick-start cards on the left to begin!'}
      </div>
    </div>
  `;
  btnToggleDiff.style.display = 'none';
}

btnToggleDiff.onclick = () => {
  state.viewingDiff = !state.viewingDiff;
  if (state.activeFile) {
    selectFile(state.activeFile);
  }
};

btnCopyCode.onclick = () => {
  if (!state.activeFile || !state.fileContents[state.activeFile]) return;
  navigator.clipboard.writeText(state.fileContents[state.activeFile]).then(() => {
    const orig = btnCopyCode.textContent;
    btnCopyCode.textContent = '✓ Copied!';
    setTimeout(() => { btnCopyCode.textContent = orig; }, 1500);
  });
};

document.querySelectorAll('.quick-card').forEach(btn => {
  btn.onclick = () => {
    const prompt = btn.getAttribute('data-prompt');
    if (prompt && !state.isRunning) {
      promptInput.value = prompt;
      submitPrompt();
    }
  };
});

promptInput.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    submitPrompt();
  }
});

composerForm.onsubmit = (e) => {
  e.preventDefault();
  submitPrompt();
};

async function submitPrompt() {
  const prompt = promptInput.value.trim();
  if (!prompt || state.isRunning) return;

  state.isRunning = true;
  btnSend.disabled = true;
  setStatus('working', 'Working...');

  const userCard = document.createElement('div');
  userCard.className = 'feed-card user-prompt';
  userCard.innerHTML = `
    <div class="card-header">
      <span class="card-title" style="color:var(--accent);">💬 Your Request</span>
    </div>
    <div class="card-body" style="font-weight: 500;">${escapeHtml(prompt)}</div>
  `;
  activityFeed.appendChild(userCard);

  const thinkingCard = document.createElement('div');
  thinkingCard.id = 'thinkingCard';
  thinkingCard.className = 'feed-card running';
  thinkingCard.innerHTML = `
    <div class="card-header">
      <div class="card-badge-wrap">
        <span class="spinner-ring"></span>
        <span class="card-title">Thinking &amp; Planning...</span>
      </div>
      <span class="card-meta">Starting</span>
    </div>
    <div class="card-body" style="color:var(--text-secondary);">
      Analyzing request and preparing autonomous execution...
    </div>
  `;
  activityFeed.appendChild(thinkingCard);
  scrollFeedBottom();

  promptInput.value = '';

  try {
    const response = await apiFetch('/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        prompt: prompt,
        auto_approve: autoApproveToggle.checked,
        max_steps: 15
      })
    });

    if (!response.ok) {
      const errText = await response.text();
      throw new Error(errText || `Server responded with ${response.status}`);
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder('utf-8');
    let buffer = '';

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split('\n\n');
      buffer = parts.pop();

      for (const chunk of parts) {
        const line = chunk.trim();
        if (line.startsWith(':')) {
          continue;
        }
        if (!line.startsWith('data: ')) continue;
        const jsonStr = line.slice(6).trim();
        if (!jsonStr) continue;

        try {
          const event = JSON.parse(jsonStr);
          handleStreamEvent(event);
        } catch (err) {
          console.error('Error parsing SSE event:', err, jsonStr);
        }
      }
    }
  } catch (err) {
    removeThinkingCard();
    renderErrorCard('Stream Connection Error', err.message || String(err));
  } finally {
    removeThinkingCard();
    state.isRunning = false;
    btnSend.disabled = false;
    setStatus('ready', 'Ready');
    refreshWorkspace();
  }
}

function removeThinkingCard() {
  const tc = document.getElementById('thinkingCard');
  if (tc && tc.parentNode) {
    tc.parentNode.removeChild(tc);
  }
}

function renderErrorCard(title, message) {
  const errCard = document.createElement('div');
  errCard.className = 'feed-card error';
  errCard.innerHTML = `
    <div class="card-header">
      <div class="card-badge-wrap">
        <span style="font-size: 16px;">⚠️</span>
        <span class="card-title" style="color:var(--red);">${escapeHtml(title)}</span>
      </div>
      <span class="card-meta">Failed</span>
    </div>
    <div class="card-body">
      <p>${escapeHtml(message)}</p>
      ${title.includes('GEMINI_API_KEY') || message.includes('GEMINI_API_KEY') ? `
        <div style="background:var(--canvas); border:1px solid var(--border); border-radius:6px; padding:8px 10px; margin-top:6px; font-size:11px; color:var(--text-secondary);">
          <strong>How to fix:</strong> Open or create a <code>.env</code> file in the project folder and add:
          <pre style="margin-top:4px;">GEMINI_API_KEY=your_actual_gemini_key_here</pre>
        </div>
      ` : ''}
    </div>
  `;
  activityFeed.appendChild(errCard);
  scrollFeedBottom();
}

function handleStreamEvent(event) {
  removeThinkingCard();

  if (event.type === 'error') {
    renderErrorCard(event.title || 'Error Encountered', event.message || 'An unknown error occurred.');
    return;
  }

  if (event.type === 'plan_update' || event.type === 'plan') {
    renderPlanCard(event.tasks || [], event.completed || []);
    return;
  }

  if (event.type === 'tool_call') {
    renderToolCallCard(event);
    return;
  }

  if (event.type === 'approval_required') {
    renderApprovalCard(event);
    return;
  }

  if (event.type === 'security_block') {
    renderSecurityBlockCard(event);
    return;
  }

  if (event.type === 'file_updated') {
    refreshWorkspace(event.file_path);
    return;
  }

  if (event.type === 'diff_ready') {
    state.fileDiffs[event.file_path] = event.diff_lines || [];
    if (state.activeFile === event.file_path) {
      btnToggleDiff.style.display = 'inline-flex';
    }
    return;
  }

  if (event.type === 'assistant_done') {
    renderAssistantDoneCard(event);
  }
}

function renderPlanCard(tasks, completed) {
  let existingPlanCard = document.getElementById('activePlanCard');
  if (!existingPlanCard) {
    existingPlanCard = document.createElement('div');
    existingPlanCard.id = 'activePlanCard';
    existingPlanCard.className = 'feed-card';
    activityFeed.appendChild(existingPlanCard);
  }

  let itemsHtml = '';
  tasks.forEach(task => {
    const isDone = (completed || []).includes(task);
    itemsHtml += `
      <li class="checklist-item ${isDone ? 'done' : ''}">
        <span class="checklist-box">${isDone ? '☑' : '☐'}</span>
        <span>${escapeHtml(task)}</span>
      </li>
    `;
  });

  existingPlanCard.innerHTML = `
    <div class="card-header">
      <div class="card-badge-wrap">
        <span>📋</span>
        <span class="card-title">Task Checklist</span>
      </div>
      <span class="card-meta">${(completed || []).length}/${tasks.length} Completed</span>
    </div>
    <div class="card-body">
      <ul class="checklist-list">${itemsHtml}</ul>
    </div>
  `;
  scrollFeedBottom();
}

function renderToolCallCard(event) {
  const tool = event.tool;
  const args = event.args || {};
  const card = document.createElement('div');
  card.className = 'feed-card';

  if (tool === 'write_file') {
    const file = args.file_path || 'file';
    card.innerHTML = `
      <div class="card-header">
        <div class="card-badge-wrap">
          <span>📄</span>
          <span class="card-title">Created <code>${escapeHtml(file)}</code></span>
        </div>
        <button type="button" class="btn btn-secondary btn-sm" data-select-file="1">
          View File
        </button>
      </div>
      <div class="card-body" style="color:var(--text-secondary); font-size:11px;">
        Writing code content to <code>workspace/${escapeHtml(file)}</code>.
      </div>
    `;
    card.querySelector('[data-select-file]').addEventListener('click', () => selectFile(file));
  } else if (tool === 'edit_file') {
    const file = args.file_path || 'file';
    card.innerHTML = `
      <div class="card-header">
        <div class="card-badge-wrap">
          <span>✏️</span>
          <span class="card-title">Editing <code>${escapeHtml(file)}</code></span>
        </div>
        <button type="button" class="btn btn-secondary btn-sm" data-select-file="1">
          View Changes
        </button>
      </div>
      <div class="card-body" style="color:var(--text-secondary); font-size:11px;">
        Targeted replacement applied to <code>${escapeHtml(file)}</code>.
      </div>
    `;
    card.querySelector('[data-select-file]').addEventListener('click', () => selectFile(file));
  } else if (tool === 'run_command') {
    const cmd = args.command || '';
    card.innerHTML = `
      <div class="card-header">
        <div class="card-badge-wrap">
          <span>💻</span>
          <span class="card-title">Running Command</span>
        </div>
      </div>
      <div class="card-body">
        <pre><code>${escapeHtml(cmd)}</code></pre>
      </div>
    `;
  } else if (tool === 'read_file' || tool === 'list_files') {
    card.innerHTML = `
      <div class="card-header">
        <div class="card-badge-wrap">
          <span>🔍</span>
          <span class="card-title">Inspecting Files</span>
        </div>
      </div>
      <div class="card-body" style="color:var(--text-secondary); font-size:11px;">
        Reading workspace files to understand context.
      </div>
    `;
  } else {
    card.innerHTML = `
      <div class="card-header">
        <span class="card-title">Tool: ${escapeHtml(tool)}</span>
      </div>
    `;
  }

  activityFeed.appendChild(card);
  scrollFeedBottom();
}

function renderApprovalCard(event) {
  setStatus('approval', 'Needs Approval');
  const approvalId = event.approval_id;
  const cmd = event.command || '';

  const card = document.createElement('div');
  card.id = `approval-card-${approvalId}`;
  card.className = 'feed-card approval';
  card.innerHTML = `
    <div class="card-header">
      <div class="card-badge-wrap">
        <span style="font-size: 16px;">⚠️</span>
        <span class="card-title" style="color:var(--amber);">Permission Needed</span>
      </div>
      <span class="card-meta">Awaiting Confirmation</span>
    </div>
    <div class="card-body">
      <p>The assistant wants to run this terminal command in your workspace:</p>
      <pre><code>${escapeHtml(cmd)}</code></pre>
      <div class="approval-actions">
        <button type="button" class="btn btn-approve" data-approve="true">
          ✓ Approve &amp; Run
        </button>
        <button type="button" class="btn btn-deny" data-approve="false">
          ✕ Cancel
        </button>
      </div>
    </div>
  `;
  card.querySelector('[data-approve="true"]').addEventListener('click', () => respondApproval(true, approvalId));
  card.querySelector('[data-approve="false"]').addEventListener('click', () => respondApproval(false, approvalId));
  activityFeed.appendChild(card);
  scrollFeedBottom();
}

async function respondApproval(approved, approvalId) {
  try {
    const card = document.getElementById(`approval-card-${approvalId}`);
    if (card) {
      card.className = 'feed-card';
      card.innerHTML = `
        <div class="card-header">
          <span class="card-title">${approved ? '✓ Command Approved' : '✕ Command Cancelled'}</span>
        </div>
      `;
    }

    await apiFetch('/api/approve', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ approved: approved, approval_id: approvalId })
    });
  } catch (e) {
    console.error('Error submitting approval:', e);
  } finally {
    setStatus('working', 'Working...');
  }
}

function renderSecurityBlockCard(event) {
  const card = document.createElement('div');
  card.className = 'feed-card security';
  card.innerHTML = `
    <div class="card-header">
      <div class="card-badge-wrap">
        <span>🛡️</span>
        <span class="card-title" style="color:var(--red);">Security Sandbox Block</span>
      </div>
      <span class="card-meta">Protected</span>
    </div>
    <div class="card-body">
      <p><strong>Action Rejected:</strong> Attempted to access an unsafe or parent path.</p>
      <pre><code>${escapeHtml(event.reason || 'Access denied outside workspace/')}</code></pre>
      <div style="font-size: 11px; color: var(--text-secondary); margin-top: 6px;">
        The assistant is strictly confined to <code>workspace/</code>. System files like <code>../.env</code> cannot be accessed.
      </div>
    </div>
  `;
  activityFeed.appendChild(card);
  scrollFeedBottom();
}

function renderAssistantDoneCard(event) {
  const card = document.createElement('div');
  card.className = 'feed-card';
  card.style.borderColor = 'var(--green)';
  card.innerHTML = `
    <div class="card-header">
      <div class="card-badge-wrap">
        <span>✨</span>
        <span class="card-title" style="color:var(--green);">Task Completed</span>
      </div>
      <span class="card-meta">${event.elapsed ? event.elapsed + 's' : ''}</span>
    </div>
    <div class="card-body" style="white-space: pre-wrap;">${escapeHtml(event.text || 'Task finished.')}</div>
  `;
  activityFeed.appendChild(card);
  scrollFeedBottom();
}

btnUndo.onclick = async () => {
  if (state.isRunning) return;
  btnUndo.disabled = true;
  try {
    const res = await apiFetch('/api/undo', { method: 'POST' });
    const data = await res.json();

    const card = document.createElement('div');
    card.className = 'feed-card';
    card.innerHTML = `
      <div class="card-header">
        <span class="card-title">↩ Undo Executed</span>
      </div>
      <div class="card-body">${escapeHtml(data.message || 'Workspace restored to previous checkpoint.')}</div>
    `;
    activityFeed.appendChild(card);
    scrollFeedBottom();
    await refreshWorkspace();
  } catch (e) {
    alert('Error performing undo: ' + e);
  } finally {
    btnUndo.disabled = false;
  }
};

btnReset.onclick = async () => {
  if (state.isRunning) return;
  if (!confirm('Start fresh? This clears the activity log and resets session state.')) return;

  try {
    await apiFetch('/api/reset', { method: 'POST' });
    activityFeed.innerHTML = '';
    state.fileDiffs = {};
    await refreshWorkspace();
  } catch (e) {
    alert('Error resetting session: ' + e);
  }
};

window.addEventListener('keydown', (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z' && !state.isRunning) {
    if (document.activeElement !== promptInput) {
      e.preventDefault();
      btnUndo.click();
    }
  }
});

// Initial load
getSessionToken().catch(err => console.error('Session token error:', err));
refreshWorkspace();
