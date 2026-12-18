/* Claude chats panel shared by Android MCP and Windows MCP. Keep both copies identical.
   new ClaudeChat({root, call(method, path, body) -> Promise<data>, toast(text, isError),
                   openTerminal(sessionId) -> Promise|null, device: 'phone'|'PC'}) */
(function () {
  'use strict';
  const MODES = [['default', 'Safe: deny unapproved tools'], ['acceptEdits', 'Auto-accept file edits'],
    ['plan', 'Plan only, no changes'], ['bypassPermissions', 'Allow every tool']];
  const SID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }
  function button(text, cls, fn) {
    const b = el('button', cls || 'cc-btn', text); b.type = 'button';
    if (fn) b.addEventListener('click', fn);
    return b;
  }
  function ago(seconds) {
    const d = Math.max(0, Date.now() / 1000 - seconds);
    if (d < 60) return 'just now';
    if (d < 3600) return Math.floor(d / 60) + ' min ago';
    if (d < 86400) return Math.floor(d / 3600) + ' h ago';
    if (d < 604800) return Math.floor(d / 86400) + ' d ago';
    return new Date(seconds * 1000).toLocaleDateString();
  }
  function shortModel(id) { return (id || '').replace(/^claude-/, ''); }
  function richText(target, text) {
    const parts = String(text).split(/```[^\n]*\n?/);
    parts.forEach((part, i) => {
      if (!part) return;
      if (i % 2) { const pre = el('pre', 'cc-code'); pre.textContent = part.replace(/\n$/, ''); target.append(pre); }
      else target.append(el('div', 'cc-text', part.trim()));
    });
  }

  class ClaudeChat {
    constructor(opts) {
      this.o = opts; this.device = opts.device || 'device';
      this.session = null; this.run = null; this.after = 0; this.timer = 0; this.listTimer = 0;
      this.sessions = []; this.models = null; this.visible = false; this.busy = false;
      this.build();
    }

    build() {
      const root = this.o.root; root.classList.add('cc'); root.replaceChildren();
      // List
      this.listCard = el('div', 'cc-card');
      const head = el('div', 'cc-head');
      const titles = el('div'); titles.append(el('h2', null, 'Chats'),
        el('p', 'cc-sub', 'Claude Code sessions on this ' + this.device + ', including ones started in the terminal.'));
      const acts = el('div', 'cc-actions');
      acts.append(button('New chat', 'cc-btn primary', () => this.open(null)), button('Refresh', 'cc-btn', () => this.refresh(true)));
      head.append(titles, acts);
      this.search = el('input', 'cc-search'); this.search.placeholder = 'Search chats'; this.search.type = 'search';
      this.search.addEventListener('input', () => this.renderList());
      this.list = el('div', 'cc-list');
      this.listNote = el('p', 'cc-sub', 'Loading chats…');
      this.listCard.append(head, this.search, this.listNote, this.list);

      // Chat
      this.chatCard = el('div', 'cc-card cc-chat'); this.chatCard.hidden = true;
      const bar = el('div', 'cc-head');
      const left = el('div', 'cc-titlebox');
      left.append(button('← Chats', 'cc-btn small', () => this.close()));
      this.title = el('h2', 'cc-title', 'New chat');
      this.titleInput = el('input', 'cc-title-input'); this.titleInput.hidden = true; this.titleInput.maxLength = 80;
      this.titleInput.addEventListener('keydown', e => { if (e.key === 'Enter') this.saveTitle(); if (e.key === 'Escape') this.editTitle(false); });
      this.meta = el('p', 'cc-sub');
      const tbox = el('div', 'cc-titletext'); tbox.append(this.title, this.titleInput, this.meta);
      left.append(tbox);
      this.chatActs = el('div', 'cc-actions');
      this.termBtn = button('Open in terminal', 'cc-btn small', () => this.terminal());
      this.renameBtn = button('Rename', 'cc-btn small', () => this.titleInput.hidden ? this.editTitle(true) : this.saveTitle());
      this.deleteBtn = button('Delete', 'cc-btn small danger', () => this.remove());
      if (!this.o.openTerminal) this.termBtn.hidden = true;
      this.chatActs.append(this.termBtn, this.renameBtn, this.deleteBtn);
      bar.append(left, this.chatActs);
      this.log = el('div', 'cc-log');
      const comp = el('div', 'cc-composer');
      this.input = el('textarea', 'cc-input'); this.input.rows = 3; this.input.maxLength = 16000;
      this.input.placeholder = 'Message Claude… (Ctrl+Enter to send)';
      this.input.addEventListener('keydown', e => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); this.send(); } });
      const opts = el('div', 'cc-opts');
      this.model = el('select', 'cc-select'); this.model.setAttribute('aria-label', 'Model');
      this.mode = el('select', 'cc-select'); this.mode.setAttribute('aria-label', 'Permission mode');
      MODES.forEach(([v, t]) => { const o = el('option', null, t); o.value = v; this.mode.append(o); });
      const allow = el('label', 'cc-check'); this.allow = el('input'); this.allow.type = 'checkbox'; this.allow.checked = true;
      allow.append(this.allow, document.createTextNode(' Use this ' + this.device + '’s MCP tools'));
      opts.append(this.model, this.mode, allow);
      const send = el('div', 'cc-actions');
      this.sendBtn = button('Send', 'cc-btn primary', () => this.send());
      this.stopBtn = button('Stop', 'cc-btn danger', () => this.stop()); this.stopBtn.hidden = true;
      this.status = el('span', 'cc-status');
      send.append(this.status, this.stopBtn, this.sendBtn);
      comp.append(this.input, opts, send);
      this.chatCard.append(bar, this.log, comp);

      // Models
      this.modelCard = el('div', 'cc-card');
      const mh = el('div', 'cc-head'); const mt = el('div');
      this.plan = el('p', 'cc-sub', 'Checking account…');
      mt.append(el('h2', null, 'Models'), this.plan);
      this.checkBtn = button('Check available models', 'cc-btn', () => this.checkModels());
      mh.append(mt, this.checkBtn);
      this.modelList = el('div', 'cc-models');
      this.modelNote = el('p', 'cc-sub', 'Sends one tiny test prompt per model through Claude Code. This uses a small amount of your plan’s usage.');
      this.modelCard.append(mh, this.modelList, this.modelNote);

      root.append(this.listCard, this.chatCard, this.modelCard);
      this.fillModels();
    }

    // ---- lifecycle
    show() { this.visible = true; this.refresh(false); this.loadModels(); this.loop(); }
    hide() { this.visible = false; clearTimeout(this.listTimer); }
    loop() {
      clearTimeout(this.listTimer);
      if (!this.visible) return;
      this.listTimer = setTimeout(() => { if (this.chatCard.hidden) this.refresh(false).finally(() => this.loop()); else this.loop(); }, 6000);
    }
    err(e) { this.o.toast(e && e.message || String(e), true); }

    async refresh(loud) {
      try {
        const data = await this.o.call('GET', '/sessions?limit=80');
        this.sessions = data.sessions || []; this.renderList();
        if (loud) this.o.toast('Chats refreshed');
      } catch (e) { this.listNote.textContent = e.message || String(e); this.listNote.hidden = false; this.list.replaceChildren(); }
    }
    renderList() {
      const q = this.search.value.trim().toLowerCase();
      const rows = this.sessions.filter(s => !q || (s.title + ' ' + s.first + ' ' + s.cwd).toLowerCase().includes(q));
      this.listNote.hidden = rows.length > 0;
      this.listNote.textContent = this.sessions.length ? 'No chats match your search.' : 'No chats yet. Start one with New chat.';
      this.list.replaceChildren(...rows.map(s => {
        const row = button('', 'cc-row', () => this.open(s.id));
        const top = el('span', 'cc-row-top'); top.append(el('strong', null, s.title));
        if (s.running) top.append(el('span', 'cc-badge live', 'REPLYING'));
        const sub = el('span', 'cc-row-sub', [ago(s.updated), shortModel(s.model), s.messages + ' messages', s.cwd].filter(Boolean).join(' · '));
        row.append(top, sub); return row;
      }));
    }

    // ---- chat
    compose(text) { this.open(null); this.input.value = text || ''; this.input.focus(); }
    async open(id) {
      this.stopPolling(); this.session = id; this.run = null; this.after = 0;
      this.listCard.hidden = true; this.chatCard.hidden = false; this.editTitle(false);
      this.log.replaceChildren(); this.setBusy(false);
      this.title.textContent = id ? 'Loading…' : 'New chat'; this.meta.textContent = id ? '' : 'Your first message starts a new Claude Code session.';
      this.deleteBtn.disabled = this.renameBtn.disabled = this.termBtn.disabled = !id;
      if (id) await this.load(); else this.input.focus();
    }
    close() { this.stopPolling(); this.chatCard.hidden = true; this.listCard.hidden = false; this.session = null; this.refresh(false); }
    async load() {
      const id = this.session;
      try {
        const data = await this.o.call('GET', '/sessions/' + id + '?limit=400');
        if (this.session !== id) return;
        const s = data.session;
        this.title.textContent = s.title;
        this.meta.textContent = [shortModel(s.model), s.messages + ' messages', s.cwd].filter(Boolean).join(' · ');
        this.log.replaceChildren();
        if (data.total > data.items.length) this.log.append(el('p', 'cc-sub cc-center', 'Showing the latest ' + data.items.length + ' of ' + data.total + ' items.'));
        data.items.forEach(item => this.addItem(item));
        this.scroll(true);
        if (data.run && !this.run) this.attach(data.run, null, true);
      } catch (e) { this.err(e); }
    }
    addItem(item) {
      if (item.type === 'text') {
        const b = el('div', 'cc-msg ' + (item.role === 'user' ? 'user' : 'assistant'));
        richText(b, item.text); this.log.append(b);
      } else {
        const d = el('details', 'cc-tool' + (item.is_error ? ' error' : ''));
        const sum = el('summary', null, item.type === 'tool_use' ? 'Tool · ' + item.name : item.is_error ? 'Tool error' : 'Tool result');
        const pre = el('pre', 'cc-code'); pre.textContent = item.type === 'tool_use' ? item.input : item.text || '(empty)';
        d.append(sum, pre); this.log.append(d);
      }
    }
    scroll(force) {
      const near = this.log.scrollHeight - this.log.scrollTop - this.log.clientHeight < 160;
      if (force || near) this.log.scrollTop = this.log.scrollHeight;
    }
    setBusy(on) {
      this.busy = on; this.sendBtn.disabled = on; this.stopBtn.hidden = !on;
      this.status.textContent = on ? 'Claude is working…' : '';
      this.deleteBtn.disabled = on || !this.session;
    }
    async send() {
      const text = this.input.value.trim();
      if (!text) { this.input.focus(); return; }
      if (this.busy) return;
      this.setBusy(true);
      try {
        const run = await this.o.call('POST', '/runs', {prompt: text, session: this.session, model: this.model.value,
          mode: this.mode.value, allow_mcp: this.allow.checked});
        this.input.value = '';
        this.attach(run.id, run);
      } catch (e) { this.setBusy(false); this.err(e); }
    }
    attach(id, first, skipPrompt) {
      this.run = id; this.after = 0; this.skipPrompt = !!skipPrompt; this.setBusy(true);
      if (first) this.consume(first); else this.poll();
    }
    consume(v) {
      if (!v || v.id !== this.run) return;
      // The prompt is the first run event; a reloaded transcript already shows it.
      v.events.forEach((e, i) => { if (!(this.skipPrompt && this.after === 0 && i === 0)) this.addItem(e); });
      this.skipPrompt = false; this.after = v.next; this.scroll(false);
      if (v.session && SID.test(v.session) && this.session !== v.session) {
        this.session = v.session; this.renameBtn.disabled = this.termBtn.disabled = false;
        if (this.title.textContent === 'New chat') this.title.textContent = 'New chat (saving…)';
      }
      if (v.model && !this.session) this.meta.textContent = shortModel(v.model);
      if (v.state === 'running' || v.state === 'stopping') { this.timer = setTimeout(() => this.poll(), 700); return; }
      this.run = null; this.setBusy(false);
      if (v.state === 'error') { const n = el('div', 'cc-msg error'); n.textContent = v.error || 'Claude Code reported an error.'; this.log.append(n); this.scroll(true); }
      else if (v.state === 'stopped') this.o.toast('Reply stopped');
      if (v.state !== 'error' && this.session) setTimeout(() => { if (!this.run) this.load(); }, 300);
    }
    async poll() {
      const id = this.run; if (!id) return;
      try { this.consume(await this.o.call('GET', '/runs/' + id + '?after=' + this.after)); }
      catch (e) { if (this.run === id) { this.run = null; this.setBusy(false); this.err(e); } }
    }
    stopPolling() { clearTimeout(this.timer); this.run = null; }
    async stop() {
      if (!this.run) return;
      try { await this.o.call('POST', '/runs/' + this.run + '/stop'); } catch (e) { this.err(e); }
    }
    editTitle(on) {
      this.titleInput.hidden = !on; this.title.hidden = on; this.renameBtn.textContent = on ? 'Save name' : 'Rename';
      if (on) { this.titleInput.value = this.title.textContent; this.titleInput.focus(); this.titleInput.select(); }
    }
    async saveTitle() {
      if (!this.session) return;
      try { const r = await this.o.call('POST', '/sessions/' + this.session + '/title', {title: this.titleInput.value});
        if (r.title) this.title.textContent = r.title; this.editTitle(false); if (!r.title) this.load(); }
      catch (e) { this.err(e); }
    }
    async remove() {
      if (!this.session) return;
      if (this.deleteBtn.dataset.armed !== '1') {
        this.deleteBtn.dataset.armed = '1'; this.deleteBtn.textContent = 'Tap again to delete';
        setTimeout(() => { this.deleteBtn.dataset.armed = ''; this.deleteBtn.textContent = 'Delete'; }, 3500);
        return;
      }
      this.deleteBtn.dataset.armed = ''; this.deleteBtn.textContent = 'Delete';
      try { await this.o.call('DELETE', '/sessions/' + this.session); this.o.toast('Chat deleted'); this.close(); }
      catch (e) { this.err(e); }
    }
    async terminal() {
      if (!this.session || !this.o.openTerminal) return;
      try { await this.o.openTerminal(this.session); this.o.toast('Opening this chat in the terminal'); } catch (e) { this.err(e); }
    }

    // ---- models
    async loadModels() {
      try { this.renderModels(await this.o.call('GET', '/models')); } catch (e) { this.plan.textContent = e.message || String(e); }
    }
    async checkModels() {
      try { this.renderModels(await this.o.call('POST', '/models/check', {})); } catch (e) { this.err(e); }
    }
    renderModels(m) {
      this.models = m;
      const a = m.account || {};
      const plan = a.plan ? 'Signed in · ' + a.plan.replace(/_/g, ' ').replace(/^./, c => c.toUpperCase()) + ' plan' : a.api_key ? 'Using an API key' : 'Account not detected';
      this.plan.textContent = plan + (m.checked ? ' · checked ' + ago(m.checked) : ' · models not checked yet');
      this.checkBtn.disabled = !!m.running; this.checkBtn.textContent = m.running ? 'Checking…' : 'Check available models';
      this.modelList.replaceChildren(...(m.results || []).map(r => {
        const row = el('div', 'cc-model ' + (r.available ? 'ok' : 'no'));
        row.append(el('strong', null, r.model), el('span', 'cc-badge' + (r.available ? ' good' : ''), r.available ? 'AVAILABLE' : 'UNAVAILABLE'),
          el('span', 'cc-row-sub', r.available ? shortModel(r.resolved) : r.detail));
        return row;
      }));
      this.fillModels();
      if (m.running) setTimeout(() => this.loadModels(), 2500);
    }
    fillModels() {
      const keep = this.model.value;
      const results = this.models && this.models.results || [];
      const names = results.length ? results.map(r => r.model) : (this.models && this.models.candidates || ['opus', 'sonnet', 'haiku']);
      const opts = [['', 'Default model']].concat(names.map(n => {
        const r = results.find(x => x.model === n);
        return [n, n[0].toUpperCase() + n.slice(1) + (r ? r.available ? ' · ' + shortModel(r.resolved) : ' (unavailable)' : '')];
      }));
      this.model.replaceChildren(...opts.map(([v, t]) => {
        const o = el('option', null, t); o.value = v;
        const r = results.find(x => x.model === v); if (r && !r.available) o.disabled = true;
        return o;
      }));
      if (opts.some(([v]) => v === keep)) this.model.value = keep;
    }
  }
  window.ClaudeChat = ClaudeChat;
})();
