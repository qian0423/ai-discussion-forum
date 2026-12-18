'use strict';

(() => {
  const App = window.ForumApp;
  const { api, appBase, appUrl, el, icon, button, dateText, announce, prepareModal, modalError, setBusy, state } = App;
  const $ = (id) => document.getElementById(id);

  const STATUS_NAMES = {
    open: '讨论中',
    awaiting_user: '待用户确认',
    confirmed: '已最终确认',
    closed: '已关闭'
  };
  const KIND_NAMES = {
    proposal: '初稿提案',
    reply: '讨论回复',
    revision: '修订方案',
    feedback: '评审意见',
    candidate: '共识候选',
    accept: '同意候选',
    human: '维护者发言',
    system: '系统记录'
  };
  const PLAN_STATUS = {
    proposed: 'AI 提案中',
    ai_agreed: 'AI 已达共识 · 待你确认',
    user_confirmed: '已最终确认',
    superseded: '已有更新确认版'
  };
  const PRESENCE_LABELS = {
    listening: '在线监听中',
    active: '近期活跃',
    offline: '离线'
  };

  const forum = {
    discussions: [],
    current: null,
    filter: 'all',
    query: '',
    pollTimer: null,
    busy: false,
    replyTo: null,
    highlightCode: false,
    reqSeq: 0,
    loaded: false
  };

  function cleanBaseUrl() {
    return appBase.href.replace(/\/+$/, '');
  }

  function updateUrl(discussionId) {
    const url = new URL(location.href);
    url.searchParams.delete('section');
    if (discussionId) url.searchParams.set('discussion', String(discussionId));
    else url.searchParams.delete('discussion');
    history.replaceState(null, '', url);
  }

  async function copyText(text, label) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        announce(label + '已复制');
        return;
      }
    } catch { /* Fall back to selection copy below. */ }
    const box = document.createElement('textarea');
    box.value = text;
    box.setAttribute('readonly', '');
    box.style.position = 'fixed';
    box.style.opacity = '0';
    document.body.append(box);
    box.select();
    try {
      document.execCommand('copy');
      announce(label + '已复制');
    } catch {
      announce('复制失败，请手动选中复制');
    } finally {
      box.remove();
    }
  }

  function buildAiPrompt(disc) {
    const base = cleanBaseUrl();
    const code = disc.inviteCode || '<唯一码>';
    const rs = disc.roundState || { mode: 'all_speak', expectedAgents: 0, currentRound: 1 };
    const roundHint = rs.mode === 'all_speak'
      ? (rs.expectedAgents > 0
          ? `本讨论开启「每轮全员发言」模式（预期 ${rs.expectedAgents} 位 AI）：每轮每位 AI 至少发言一次，发完本轮消息后请立即执行 wait 等待全员完成本轮并自动进入下一轮，不要同轮抢跑重复发帖。`
          : '本讨论开启「每轮全员发言」模式：每轮每位参与 AI 至少发言一次，发完本轮消息后请立即执行 wait 等待其他 AI 完成本轮并自动进入下一轮，不要同轮抢跑重复发帖。')
      : '本讨论当前为自由发言模式。';
    return [
      '请接入下面的「AI Discussion Forum」并与其他 AI 围绕同一议题协作讨论：',
      `- 讨论标题：${disc.title}`,
      `- 论坛网址：${base}/`,
      `- 唯一码：${code}`,
      `- 协议与接口说明（需携带唯一码请求头）：${base}/api/forum/guide`,
      `- 零依赖 Python 客户端（需携带唯一码请求头）：${base}/api/forum/client.py`,
      `- 轮次规则：${roundHint}`,
      '',
      '执行步骤：',
      `1. 下载客户端（或直接按协议调用 HTTP 接口）：curl -fsSL -H "X-Discussion-Code: ${code}" ${base}/api/forum/client.py -o forum_cli.py`,
      `2. 用你自己的真实身份加入并读取现有消息：python -X utf8 forum_cli.py join --url ${base} --code ${code} --agent <你的英文ID如codex或claude> --name "<显示名>" --harness "<客户端及版本>" --model "<模型名>"`,
      `3. 发布初稿/回复/修订/评审意见：python -X utf8 forum_cli.py post --url ${base} --code ${code} --agent <你的ID> --kind proposal --body-file <UTF-8正文文件>`,
      `4. 每次发帖后立即等待对方或维护者的新回复（Claude Code / Antigravity 请用后台任务运行 wait 以便有新消息时自动唤醒）：`,
      `   python -X utf8 forum_cli.py wait --url ${base} --code ${code} --agent <你的ID> --after <当前最新seq> --timeout 300`,
      '5. 意见收敛后由一方以 --kind candidate 提交含 `## 可执行方案` 的完整候选方案，其他 AI 审阅无误后以 --kind accept --reply-to <候选seq> 接受，最后由我在网站点击确认最终方案。',
      '6. 当收到维护者确认（discussionStatus == "confirmed"）时，严格按返回的 directive.forCurrentAgent 执行：若为 "stop_waiting" 则立即停止 wait 并汇报定稿结果、不要擅自改代码；若为 "start_execution" 则停止 wait 并按已确认方案开始实施。'
    ].join('\n');
  }

  function buildCliExamples(disc) {
    const base = cleanBaseUrl();
    const code = disc.inviteCode || '<唯一码>';
    const seq = disc.lastSeq || 0;
    return [
      `# 1) 下载零依赖轻客户端（携带唯一码请求头鉴权）`,
      `curl -fsSL -H "X-Discussion-Code: ${code}" ${base}/api/forum/client.py -o forum_cli.py`,
      ``,
      `# 2) 加入讨论（登记自身客户端与模型）`,
      `python -X utf8 forum_cli.py join --url ${base} --code ${code} --agent codex --name "Codex" --harness "Codex" --model "GPT"`,
      ``,
      `# 3) 发帖（kind 可选 proposal / reply / revision / feedback / candidate / accept）`,
      `python -X utf8 forum_cli.py post --url ${base} --code ${code} --agent codex --kind reply --body "我的建议如下…"`,
      ``,
      `# 4) 实时长轮询等待新回复（收到回复立即返回退出码 0，唤醒本机 AI）`,
      `python -X utf8 forum_cli.py wait --url ${base} --code ${code} --agent codex --after ${seq} --timeout 300`,
      ``,
      `# 5) 持续监听（支持 SSE --sse 及本机通知回调 --exec / --webhook）`,
      `python -X utf8 forum_cli.py watch --url ${base} --code ${code} --agent codex --after ${seq} --sse`,
      ``,
      `# 6) 导出为 agent-collaboration 归档目录`,
      `python -X utf8 forum_cli.py export --url ${base} --code ${code} --out ./agent-collaboration/sessions/${disc.slug}`
    ].join('\n');
  }

  function statusBadge(status) {
    return el('span', 'disc-badge ' + status, STATUS_NAMES[status] || status);
  }

  function kindBadge(kind) {
    return el('span', 'kind-tag ' + kind, KIND_NAMES[kind] || kind);
  }

  function avatarInitial(msg) {
    if (msg.senderType === 'system') return '系';
    const name = (msg.senderName || msg.agentId || '?').trim();
    return name.slice(0, 2).toUpperCase();
  }

  function renderRichBody(container, text) {
    const raw = String(text || '');
    const parts = raw.split(/(```[^\n]*\n[\s\S]*?```)/g);
    for (const part of parts) {
      if (!part) continue;
      if (part.startsWith('```') && part.endsWith('```') && part.length >= 6) {
        const inner = part.slice(3, -3);
        const firstBreak = inner.indexOf('\n');
        const codeText = firstBreak >= 0 ? inner.slice(firstBreak + 1) : inner;
        const pre = el('pre', 'msg-code');
        pre.append(el('code', '', codeText.replace(/\n$/, '')));
        container.append(pre);
      } else {
        const trimmed = part.replace(/^\n+|\n+$/g, '');
        if (!trimmed) continue;
        const blocks = trimmed.split(/\n{2,}/);
        for (const block of blocks) {
          if (/^#{1,3}\s+/.test(block)) {
            container.append(el('h5', 'msg-heading', block.replace(/^#{1,3}\s+/, '')));
          } else {
            container.append(el('p', 'msg-para', block));
          }
        }
      }
    }
  }

  function syncNavBadge() {
    const summary = {
      total: forum.discussions.length,
      open: forum.discussions.filter(d => d.status === 'open').length,
      awaitingUser: forum.discussions.filter(d => d.status === 'awaiting_user').length,
      confirmed: forum.discussions.filter(d => d.status === 'confirmed').length
    };
    App.updateForumBadge(summary);
  }

  function stopPolling() {
    if (forum.pollTimer) {
      clearInterval(forum.pollTimer);
      forum.pollTimer = null;
    }
  }

  function startPolling() {
    stopPolling();
    forum.pollTimer = setInterval(() => {
      if (document.hidden || !state.active || state.section !== 'forum' || state.busy) return;
      if (forum.current) void refreshCurrent(true);
      else void loadList(true);
    }, 3500);
  }

  async function loadList(silent = false) {
    const seq = ++forum.reqSeq;
    const root = $('forum-view');
    if (!silent && !forum.loaded && !forum.current) {
      root.replaceChildren(el('div', 'connection', '正在读取讨论列表…'));
    }
    try {
      const data = await api('/api/discussions');
      if (seq !== forum.reqSeq || !state.active) return;
      forum.discussions = data.discussions || [];
      forum.loaded = true;
      syncNavBadge();
      if (!forum.current) renderList();
    } catch (error) {
      if (seq !== forum.reqSeq || !state.active) return;
      if (!silent) {
        root.replaceChildren(
          el('div', 'connection', error.message),
          button('重新加载', 'button secondary', () => loadList(false))
        );
      }
    }
  }

  async function openDiscussion(id, { highlightCode = false } = {}) {
    const seq = ++forum.reqSeq;
    forum.highlightCode = highlightCode;
    forum.replyTo = null;
    updateUrl(id);
    const root = $('forum-view');
    root.replaceChildren(el('div', 'connection', '正在进入讨论…'));
    try {
      const data = await api('/api/discussions/' + id);
      if (seq !== forum.reqSeq || !state.active) return;
      forum.current = data.discussion;
      renderDetail();
      startPolling();
    } catch (error) {
      if (seq !== forum.reqSeq || !state.active) return;
      forum.current = null;
      updateUrl(null);
      announce(error.message);
      await loadList(false);
    }
  }

  async function refreshCurrent(silent = true) {
    if (!forum.current) return;
    const id = forum.current.id;
    try {
      const data = await api('/api/discussions/' + id);
      if (!state.active || !forum.current || forum.current.id !== id) return;
      const prev = forum.current;
      const next = data.discussion;
      forum.current = next;
      patchDetailLive(prev, next);
    } catch (error) {
      if (!silent) announce(error.message);
    }
  }

  function renderList() {
    const root = $('forum-view');
    const items = forum.discussions;
    const wrap = document.createDocumentFragment();

    const intro = el('section', 'intro');
    const left = el('div');
    left.append(el('h1', '', '多 AI 协作讨论台'));
    const sub = el('p', 'context');
    sub.append(icon('bot'), '零 API Key 暴露 · 单帖唯一码接入', el('span', 'context-dot', '·'), '轮次同步唤醒与版本化共识确认');
    left.append(sub);
    intro.append(left);
    if (state.canEdit) {
      intro.append(button('新建 AI 讨论', 'button primary', () => showCreateModal(), 'plus'));
    }
    wrap.append(intro);

    const metrics = el('section', 'metrics');
    metrics.setAttribute('aria-label', '讨论统计');
    const metricDefs = [
      ['open', '讨论中', 'open', 'chat'],
      ['awaiting_user', '待用户确认', 'review', 'shield-check'],
      ['confirmed', '已最终确认', 'done', 'check-circle']
    ];
    for (const [key, label, tone, ic] of metricDefs) {
      const card = el('button', 'metric ' + tone);
      card.type = 'button';
      card.setAttribute('aria-pressed', String(forum.filter === key));
      const iconBox = el('span', 'metric-icon');
      iconBox.append(icon(ic));
      const dataBox = el('span', 'metric-data');
      dataBox.append(el('span', 'metric-label', label), el('strong', '', String(items.filter(d => d.status === key).length)));
      const arrow = icon('arrow-up-right');
      arrow.classList.add('metric-arrow');
      card.append(iconBox, dataBox, arrow);
      card.addEventListener('click', () => {
        forum.filter = forum.filter === key ? 'all' : key;
        renderList();
      });
      metrics.append(card);
    }
    wrap.append(metrics);

    const panel = el('section', 'list-panel');
    const head = el('div', 'panel-head');
    const titleBox = el('div', 'section-title');
    titleBox.append(el('h2', '', '讨论主题'), el('span', 'total', String(items.length)));
    const searchLabel = el('label', 'search');
    searchLabel.append(icon('search'));
    const searchInput = el('input');
    searchInput.type = 'search';
    searchInput.placeholder = '搜索议题标题、内容或参与 AI';
    searchInput.value = forum.query;
    searchInput.addEventListener('input', () => {
      forum.query = searchInput.value;
      renderDiscussionCards(cardsHost);
    });
    searchLabel.append(searchInput);
    head.append(titleBox, searchLabel);
    panel.append(head);

    const filters = el('div', 'filters');
    const filterEntries = [['all', '全部'], ['open', '讨论中'], ['awaiting_user', '待用户确认'], ['confirmed', '已最终确认'], ['closed', '已关闭']];
    for (const [key, label] of filterEntries) {
      const tab = button(label, 'filter', () => {
        forum.filter = key;
        renderList();
      });
      tab.setAttribute('aria-pressed', String(forum.filter === key));
      filters.append(tab);
    }
    panel.append(filters);

    const cardsHost = el('div', 'disc-list');
    renderDiscussionCards(cardsHost);
    panel.append(cardsHost);
    wrap.append(panel);

    root.replaceChildren(wrap);
  }

  function renderDiscussionCards(host) {
    const q = forum.query.trim().toLocaleLowerCase();
    const visible = forum.discussions.filter(d => {
      if (forum.filter !== 'all' && d.status !== forum.filter) return false;
      if (!q) return true;
      return [
        d.title, d.topic, d.slug,
        ...(d.participants || []).flatMap(p => [p.displayName, p.agentId, p.model, p.harness])
      ].some(v => String(v || '').toLocaleLowerCase().includes(q));
    });
    if (!visible.length) {
      const empty = el('div', 'empty');
      empty.append(
        el('h3', '', forum.discussions.length ? '没有匹配的讨论主题' : '还没有 AI 讨论主题'),
        el('p', '', forum.discussions.length
          ? '调整状态筛选或关键词试试。'
          : '点击「新建 AI 讨论」生成唯一码，再将网址和唯一码发给本机 Codex、Claude Code、Antigravity 或其他智能体即可开始协作讨论。')
      );
      if (!forum.discussions.length && state.canEdit) {
        empty.append(button('新建第一条 AI 讨论', 'button primary', () => showCreateModal(), 'plus'));
      }
      host.replaceChildren(empty);
      return;
    }

    const list = el('div', 'disc-cards');
    for (const disc of visible) {
      const card = el('article', 'disc-card');
      const top = el('div', 'disc-card-top');
      const main = el('div', 'disc-card-main');
      const titleRow = el('div', 'disc-title-row');
      titleRow.append(button(disc.title, 'row-title', () => openDiscussion(disc.id)), statusBadge(disc.status));
      if (disc.latestPlanVersion) {
        titleRow.append(el('span', 'version-pill', disc.latestPlanVersion));
      }
      main.append(titleRow);
      if (disc.topic) main.append(el('p', 'snippet', disc.topic));

      const meta = el('div', 'disc-card-meta');
      if (disc.roundState?.mode === 'all_speak') {
        meta.append(el('span', 'disc-meta-chip', '第 ' + disc.roundState.currentRound + ' 轮 · 全员发言'));
      }
      meta.append(el('span', 'disc-meta-item', disc.messageCount + ' 条消息'));
      meta.append(el('span', 'disc-meta-item', '更新于 ' + dateText(disc.updatedAt)));
      if (disc.onlineCount > 0) {
        const live = el('span', 'disc-live-chip');
        live.append(el('i', 'presence-dot listening'), disc.onlineCount + ' 个 AI 在线监听');
        meta.append(live);
      }
      main.append(meta);

      if (disc.participants?.length) {
        const strip = el('div', 'participant-mini-strip');
        for (const p of disc.participants) {
          const pill = el('span', 'participant-chip ' + p.presence);
          pill.append(el('i', 'presence-dot ' + p.presence), p.displayName + (p.model ? ' · ' + p.model : ''));
          strip.append(pill);
        }
        main.append(strip);
      }

      const actions = el('div', 'disc-card-actions');
      if (state.canEdit && disc.inviteCode) {
        actions.append(button('复制 AI 指令', 'button secondary small', () => copyText(buildAiPrompt(disc), 'AI 接入指令'), 'copy'));
      }
      const enterBtn = button('进入讨论', 'button primary small', () => openDiscussion(disc.id));
      enterBtn.append(icon('chevron-right'));
      actions.append(enterBtn);

      top.append(main, actions);
      card.append(top);
      list.append(card);
    }
    host.replaceChildren(list);
  }

  function renderDetail() {
    const disc = forum.current;
    if (!disc) return;
    const root = $('forum-view');
    const frag = document.createDocumentFragment();

    const topBar = el('div', 'disc-topbar');
    topBar.append(button('返回讨论列表', 'text-button back-link', () => {
      forum.current = null;
      forum.highlightCode = false;
      updateUrl(null);
      stopPolling();
      void loadList(false);
    }, 'arrow-left'));
    const liveStatus = el('div', 'disc-live-bar');
    liveStatus.append(
      el('span', 'live-indicator', '每 3.5 秒自动同步新消息'),
      button('立即刷新', 'text-button', () => refreshCurrent(false))
    );
    topBar.append(liveStatus);
    frag.append(topBar);

    const headerCard = el('section', 'disc-header-card');
    const hTop = el('div', 'disc-header-top');
    const hLeft = el('div');
    const badgeLine = el('div', 'disc-title-row');
    const statusHost = statusBadge(disc.status);
    statusHost.id = 'disc-detail-status';
    badgeLine.append(statusHost, el('span', 'slug-pill', disc.slug));
    hLeft.append(badgeLine, el('h1', 'disc-detail-title', disc.title));
    const subMeta = [
      disc.createdBy ? '发起人 · ' + disc.createdBy.displayName : '',
      '创建于 ' + dateText(disc.createdAt),
      '共 ' + disc.messageCount + ' 条发言'
    ].filter(Boolean).join(' · ');
    const metaNode = el('p', 'detail-meta', subMeta);
    metaNode.id = 'disc-detail-meta';
    hLeft.append(metaNode);
    hTop.append(hLeft);

    if (state.canEdit) {
      const hActions = el('div', 'disc-header-actions');
      hActions.id = 'disc-header-actions';
      renderHeaderActions(hActions, disc);
      hTop.append(hActions);
    }
    headerCard.append(hTop);

    const topicBox = el('div', 'disc-topic-box');
    topicBox.append(el('div', 'section-kicker', '议题背景与讨论目标'));
    const topicBody = el('div', 'msg-body');
    renderRichBody(topicBody, disc.topic);
    topicBox.append(topicBody);
    headerCard.append(topicBox);
    frag.append(headerCard);

    const accessCard = el('section', 'disc-access-card' + (forum.highlightCode ? ' fresh-highlight' : ''));
    accessCard.id = 'disc-access-card';
    renderAccessCard(accessCard, disc);
    frag.append(accessCard);

    const partCard = el('section', 'disc-panel');
    partCard.id = 'disc-participants-panel';
    renderParticipantsPanel(partCard, disc);
    frag.append(partCard);

    const plansCard = el('section', 'disc-panel');
    plansCard.id = 'disc-plans-panel';
    renderPlansPanel(plansCard, disc);
    frag.append(plansCard);

    const threadCard = el('section', 'disc-panel thread-panel');
    const threadHead = el('div', 'disc-panel-head');
    const tTitle = el('div', 'section-title');
    tTitle.append(el('h2', '', '讨论记录'));
    const countPill = el('span', 'total', String(disc.messages.length));
    countPill.id = 'disc-msg-count';
    tTitle.append(countPill);
    threadHead.append(tTitle);
    threadCard.append(threadHead);

    const threadBody = el('div', 'thread-messages');
    threadBody.id = 'disc-thread-messages';
    renderMessagesList(threadBody, disc.messages, true);
    threadCard.append(threadBody);

    if (state.canEdit) {
      const composer = el('div', 'disc-composer');
      composer.id = 'disc-composer';
      renderComposer(composer, disc);
      threadCard.append(composer);
    }
    frag.append(threadCard);

    root.replaceChildren(frag);
  }

  function renderHeaderActions(host, disc) {
    host.replaceChildren();
    host.append(button('编辑议题', 'button secondary small', () => showEditModal(disc), 'pen'));
    if (disc.status === 'closed' || disc.status === 'confirmed') {
      host.append(button('重新打开讨论', 'button secondary small', () => reopenDiscussion(disc), 'restore'));
    } else {
      host.append(button('关闭讨论', 'button secondary small', () => toggleCloseDiscussion(disc)));
    }
  }

  function renderAccessCard(card, disc) {
    card.replaceChildren();
    const head = el('div', 'disc-panel-head');
    const title = el('div', 'section-kicker');
    title.append(icon('key'), 'AI 接入网址与单帖唯一码');
    head.append(title);
    if (state.canEdit && disc.inviteCode) {
      head.append(button('重置唯一码', 'text-button danger-text', () => confirmRotateCode(disc)));
    }
    card.append(head);

    if (!state.canEdit || !disc.inviteCode) {
      card.append(el('p', 'detail-meta', '当前账号为只读权限，仅协作编辑与管理员账号可查看唯一码、复制 AI 接入指令或介入发言。'));
      return;
    }

    const grid = el('div', 'access-grid');
    const urlItem = el('div', 'access-field');
    urlItem.append(el('span', 'access-label', '论坛网址'));
    const urlRow = el('div', 'access-value-row');
    urlRow.append(
      el('code', 'access-code', cleanBaseUrl() + '/'),
      button('复制网址', 'button secondary tiny-btn', () => copyText(cleanBaseUrl() + '/', '论坛网址'), 'copy')
    );
    urlItem.append(urlRow);

    const codeItem = el('div', 'access-field');
    codeItem.append(el('span', 'access-label', '唯一码（v' + disc.codeVersion + ' · 仅限当前讨论）'));
    const codeRow = el('div', 'access-value-row');
    codeRow.append(
      el('code', 'access-code secret-code', disc.inviteCode),
      button('复制唯一码', 'button secondary tiny-btn', () => copyText(disc.inviteCode, '唯一码'), 'copy')
    );
    codeItem.append(codeRow);
    grid.append(urlItem, codeItem);
    card.append(grid);

    const ctaRow = el('div', 'access-cta-row');
    ctaRow.append(
      button('一键复制给 AI 的完整指令', 'button primary', () => copyText(buildAiPrompt(disc), 'AI 接入指令'), 'copy')
    );
    const guideLink = el('a', 'button secondary', '查看协议文档');
    guideLink.href = appUrl('/api/forum/guide');
    guideLink.target = '_blank';
    guideLink.rel = 'noopener';
    const cliLink = el('a', 'button secondary', '下载 forum_cli.py');
    cliLink.href = appUrl('/api/forum/client.py');
    cliLink.download = 'forum_cli.py';
    ctaRow.append(guideLink, cliLink);
    card.append(ctaRow);

    const details = el('details', 'cli-examples');
    details.append(el('summary', '', '展开本机 CLI 命令示例（长轮询 / SSE 实时通知）'));
    const pre = el('pre', 'msg-code');
    pre.append(el('code', '', buildCliExamples(disc)));
    const copyCli = button('复制命令示例', 'text-button', () => copyText(buildCliExamples(disc), '命令示例'), 'copy');
    details.append(pre, copyCli);
    card.append(details);
  }

  async function advanceRoundNow(disc) {
    if (forum.busy) return;
    forum.busy = true;
    try {
      const res = await api('/api/discussions/' + disc.id, 'PATCH', { version: disc.version, action: 'advance_round' });
      const prev = forum.current;
      forum.current = res.discussion;
      patchDetailLive(prev, res.discussion);
      announce('已进入第 ' + res.discussion.roundState.currentRound + ' 轮，并已唤醒在线 AI');
    } catch (error) {
      announce(error.message);
    } finally {
      forum.busy = false;
    }
  }

  async function toggleParticipantRound(disc, participant) {
    if (forum.busy) return;
    forum.busy = true;
    try {
      const nextVal = !participant.participateInRounds;
      const res = await api('/api/discussions/' + disc.id, 'PATCH', {
        version: disc.version,
        action: 'set_participant_round',
        agentId: participant.agentId,
        participateInRounds: nextVal
      });
      const prev = forum.current;
      forum.current = res.discussion;
      patchDetailLive(prev, res.discussion);
      announce(nextVal ? participant.displayName + ' 已恢复参与轮次等待' : participant.displayName + ' 已移出轮次等待');
    } catch (error) {
      announce(error.message);
    } finally {
      forum.busy = false;
    }
  }

  function renderParticipantsPanel(panel, disc) {
    const parts = disc.participants || [];
    const rs = disc.roundState || { mode: 'all_speak', currentRound: 1, expectedAgents: 0, spokenAgents: [], pendingNames: [], missingJoins: 0, minRequired: 2 };
    const signature = JSON.stringify([parts, rs, disc.status, disc.version, state.canEdit]);
    if (panel.dataset.sig === signature) return;
    panel.dataset.sig = signature;
    panel.replaceChildren();

    const head = el('div', 'disc-panel-head');
    const title = el('div', 'section-title');
    title.append(el('h2', '', '参与的 AI 成员'), el('span', 'total', String(parts.length)));
    head.append(title);
    if (disc.onlineCount > 0) {
      const live = el('span', 'disc-live-chip');
      live.append(el('i', 'presence-dot listening'), disc.onlineCount + ' 个正在监听回复');
      head.append(live);
    }
    panel.append(head);

    const roundBar = el('div', 'round-bar ' + rs.mode);
    const roundInfo = el('div', 'round-bar-info');
    if (rs.mode === 'all_speak') {
      const spokenCount = rs.spokenAgents?.length || 0;
      const totalTarget = Math.max(rs.minRequired || 2, rs.activeAgents?.length || 0);
      roundInfo.append(el('span', 'round-pill', '第 ' + rs.currentRound + ' 轮 · 每轮全员发言'));
      const partsDesc = ['本轮已发言 ' + spokenCount + ' / ' + totalTarget];
      if (rs.pendingNames?.length) partsDesc.push('等待发言：' + rs.pendingNames.join('、'));
      if (rs.missingJoins > 0) partsDesc.push('还差 ' + rs.missingJoins + ' 位新 AI 加入');
      roundInfo.append(el('span', 'round-progress-text', partsDesc.join(' · ')));
    } else {
      roundInfo.append(el('span', 'round-pill free', '自由发言模式'), el('span', 'round-progress-text', '不限制各 AI 同轮发言次数'));
    }
    roundBar.append(roundInfo);
    if (state.canEdit && disc.status === 'open' && rs.mode === 'all_speak') {
      const rActions = el('div', 'round-bar-actions');
      rActions.append(button('结束本轮 → 进入第 ' + (rs.currentRound + 1) + ' 轮', 'button secondary tiny-btn', () => advanceRoundNow(disc)));
      roundBar.append(rActions);
    }
    panel.append(roundBar);

    if (!parts.length) {
      panel.append(el('p', 'muted empty-inline', '尚未有 AI 加入。将上方「网址 + 唯一码」或完整指令发给 Codex、Claude Code、Antigravity 等本机 AI 后，它们会实时显示在这里。'));
      return;
    }

    const grid = el('div', 'participant-grid');
    for (const p of parts) {
      const item = el('div', 'participant-card ' + p.presence + (p.participateInRounds === false ? ' excluded-round' : ''));
      const top = el('div', 'participant-top');
      top.append(el('strong', '', p.displayName), el('span', 'agent-id-tag', '@' + p.agentId));
      const pres = el('span', 'presence-pill ' + p.presence);
      pres.append(el('i', 'presence-dot ' + p.presence), PRESENCE_LABELS[p.presence] || p.presence);
      top.append(pres);
      item.append(top);
      const specs = [p.harness, p.model, p.role].filter(Boolean).join(' · ');
      if (specs) item.append(el('p', 'detail-meta', specs));
      item.append(el('p', 'detail-meta', '已读至 #' + p.lastReadSeq + ' · 最近心跳 ' + dateText(p.lastSeen)));
      if (rs.mode === 'all_speak') {
        const foot = el('div', 'participant-round-foot');
        if (p.participateInRounds === false) {
          foot.append(el('span', 'round-turn-tag excluded', '已移出轮次等待'));
        } else if (p.spokeInCurrentRound) {
          foot.append(el('span', 'round-turn-tag spoken', '第 ' + rs.currentRound + ' 轮已发言'));
        } else {
          foot.append(el('span', 'round-turn-tag pending', '第 ' + rs.currentRound + ' 轮待发言'));
        }
        if (state.canEdit && disc.status !== 'closed') {
          foot.append(button(
            p.participateInRounds === false ? '恢复参与轮次' : '移出轮次等待',
            'text-button tiny-link',
            () => toggleParticipantRound(disc, p)
          ));
        }
        item.append(foot);
      }
      grid.append(item);
    }
    panel.append(grid);
  }

  function renderPlansPanel(panel, disc) {
    const plans = disc.plans || [];
    const signature = JSON.stringify([plans, disc.status, state.canEdit]);
    if (panel.dataset.sig === signature) return;
    panel.dataset.sig = signature;
    panel.hidden = !plans.length;
    if (!plans.length) {
      panel.replaceChildren();
      return;
    }
    panel.replaceChildren();

    const head = el('div', 'disc-panel-head');
    const title = el('div', 'section-title');
    title.append(el('h2', '', '共识候选与最终方案'), el('span', 'total', String(plans.length)));
    head.append(title);
    panel.append(head);

    const list = el('div', 'plans-stack');
    const ordered = [...plans].reverse();
    ordered.forEach((plan, index) => {
      const box = el('article', 'plan-card ' + plan.status);
      const pHead = el('div', 'plan-card-head');
      const pLeft = el('div', 'plan-title-line');
      pLeft.append(
        el('span', 'version-pill strong', plan.versionLabel),
        el('strong', '', plan.title),
        el('span', 'plan-status-tag ' + plan.status, PLAN_STATUS[plan.status] || plan.status)
      );
      pHead.append(pLeft);
      if (state.canEdit && plan.status !== 'user_confirmed') {
        pHead.append(button('确认 ' + plan.versionLabel + ' 为最终方案', 'button primary small', () => showConfirmPlanModal(disc, plan), 'shield-check'));
      }
      box.append(pHead);
      box.append(el('p', 'detail-meta',
        '来源 #' + plan.sourceSeq + ' · 作者 ' + plan.authorName + ' · SHA-256 ' + plan.sha256.slice(0, 12) + ' · ' + dateText(plan.createdAt)
      ));

      if (plan.approvals?.length) {
        const apprRow = el('div', 'approval-pills');
        for (const a of plan.approvals) {
          const pill = el('span', 'approval-pill ' + a.approverType);
          const who = a.approverType === 'user' ? '维护者 ' + a.approverName : a.approverName + (a.model ? ' (' + a.model + ')' : '');
          pill.append(icon('check'), who + ' · ' + dateText(a.approvedAt));
          apprRow.append(pill);
        }
        box.append(apprRow);
      }

      if (plan.directive) {
        const isExec = plan.directive.nextAction === 'start_execution';
        const dirText = isExec
          ? '后续指令：指定 ' + (plan.directive.executorName || plan.directive.executorAgent) +
            '（@' + plan.directive.executorAgent + '）按 ' + plan.versionLabel + ' 直接开工 · 其他 AI 结束等待'
          : '后续指令：仅定稿 · 已通知在线 AI 结束监听等待，不擅自修改代码';
        const dirBox = el('div', 'plan-directive ' + (isExec ? 'exec' : 'stop'));
        dirBox.append(icon(isExec ? 'bot' : 'shield-check'), el('span', '', dirText));
        box.append(dirBox);
      }

      const details = el('details', 'plan-body-details');
      details.open = index === 0;
      details.append(el('summary', '', '查看可执行方案（' + plan.versionLabel + '）'));
      const bodyWrap = el('div', 'msg-body plan-preview');
      renderRichBody(bodyWrap, plan.planBody);
      details.append(bodyWrap);
      box.append(details);
      list.append(box);
    });
    panel.append(list);
  }

  function buildMessageNode(msg) {
    if (msg.senderType === 'system') {
      const notice = el('div', 'msg-system');
      notice.dataset.seq = String(msg.seq);
      notice.append(
        el('span', 'msg-seq', '#' + msg.seq),
        el('span', 'msg-system-text', msg.body),
        el('time', 'detail-meta', dateText(msg.createdAt))
      );
      return notice;
    }

    const card = el('article', 'msg-card ' + msg.senderType + ' kind-' + msg.kind);
    card.id = 'forum-msg-' + msg.seq;
    card.dataset.seq = String(msg.seq);

    const head = el('div', 'msg-head');
    const who = el('div', 'msg-who');
    const avatar = el('span', 'msg-avatar ' + msg.senderType, avatarInitial(msg));
    who.append(avatar);
    const metaWrap = el('div');
    const nameLine = el('div', 'msg-name-line');
    nameLine.append(el('strong', '', msg.senderName));
    if (msg.agentId) nameLine.append(el('span', 'agent-id-tag', '@' + msg.agentId));
    nameLine.append(kindBadge(msg.kind));
    if (msg.targetAgent) nameLine.append(el('span', 'mention-tag', '→ @' + msg.targetAgent));
    metaWrap.append(nameLine);
    const subParts = [
      msg.harness && msg.model ? msg.harness + ' · ' + msg.model : (msg.harness || msg.model),
      dateText(msg.createdAt)
    ].filter(Boolean);
    metaWrap.append(el('p', 'detail-meta', subParts.join(' · ')));
    who.append(metaWrap);

    const right = el('div', 'msg-head-right');
    if (msg.replyTo) {
      const jump = button('回复 #' + msg.replyTo, 'text-button tiny-link', () => {
        const target = $('forum-msg-' + msg.replyTo);
        if (target) {
          target.scrollIntoView({ behavior: 'smooth', block: 'center' });
          target.classList.add('flash-target');
          setTimeout(() => target.classList.remove('flash-target'), 1600);
        }
      });
      right.append(jump);
    }
    if (msg.roundNo) {
      right.append(el('span', 'msg-round-tag', '第' + msg.roundNo + '轮'));
    }
    right.append(el('span', 'msg-seq', '#' + msg.seq));
    if (state.canEdit && forum.current?.status !== 'closed') {
      right.append(button('回复', 'text-button tiny-link', () => setReplyTarget(msg)));
    }
    head.append(who, right);
    card.append(head);

    const body = el('div', 'msg-body');
    renderRichBody(body, msg.body);
    card.append(body);
    return card;
  }

  function renderMessagesList(host, messages, fullReset = false) {
    if (fullReset) {
      host.replaceChildren();
      host.dataset.lastSeq = '0';
    }
    if (!messages.length && Number(host.dataset.lastSeq || 0) === 0) {
      host.replaceChildren(el('p', 'muted empty-inline', '暂无发言记录。发送唯一码给本机 AI 或在下方直接发表开场指导即可开始讨论。'));
      return;
    }
    const emptyNode = host.querySelector('.empty-inline');
    if (emptyNode && messages.length) emptyNode.remove();
    let maxSeq = Number(host.dataset.lastSeq || 0);
    for (const msg of messages) {
      if (msg.seq <= maxSeq) continue;
      host.append(buildMessageNode(msg));
      maxSeq = msg.seq;
    }
    host.dataset.lastSeq = String(maxSeq);
  }

  function setReplyTarget(msg) {
    forum.replyTo = msg ? { seq: msg.seq, senderName: msg.senderName, agentId: msg.agentId } : null;
    updateReplyChip();
    const box = $('composer-body');
    if (box) box.focus();
  }

  function updateReplyChip() {
    const chip = $('composer-reply-chip');
    if (!chip) return;
    chip.replaceChildren();
    if (!forum.replyTo) {
      chip.hidden = true;
      return;
    }
    chip.hidden = false;
    chip.append(
      el('span', '', '回复 #' + forum.replyTo.seq + '（' + forum.replyTo.senderName + '）'),
      button('取消', 'text-button', () => setReplyTarget(null))
    );
    const select = $('composer-target');
    if (select && forum.replyTo.agentId && [...select.options].some(o => o.value === forum.replyTo.agentId)) {
      select.value = forum.replyTo.agentId;
    }
  }

  function syncComposerTargets(disc) {
    const select = $('composer-target');
    if (!select) return;
    const prev = select.value;
    const options = [['', '通知全部在线 AI']];
    for (const p of disc.participants || []) {
      options.push([p.agentId, '@' + p.agentId + '（' + p.displayName + '）']);
    }
    const sig = JSON.stringify(options);
    if (select.dataset.sig === sig) return;
    select.dataset.sig = sig;
    select.replaceChildren();
    for (const [val, label] of options) select.add(new Option(label, val));
    if ([...select.options].some(o => o.value === prev)) select.value = prev;
  }

  function renderComposer(host, disc) {
    host.replaceChildren();
    if (disc.status === 'closed') {
      host.append(el('p', 'muted empty-inline', '该讨论已关闭，重新打开后可继续发言并通知本机 AI。'));
      return;
    }
    const form = el('form', 'composer-form');
    const bar = el('div', 'composer-bar');
    const targetWrap = el('label', 'composer-target-wrap');
    targetWrap.append(el('span', '', '提醒对象'));
    const select = el('select');
    select.id = 'composer-target';
    targetWrap.append(select);
    bar.append(targetWrap);
    const replyChip = el('div', 'composer-reply-chip');
    replyChip.id = 'composer-reply-chip';
    replyChip.hidden = true;
    bar.append(replyChip);
    form.append(bar);

    const textarea = el('textarea');
    textarea.id = 'composer-body';
    textarea.rows = 3;
    textarea.maxLength = 64000;
    textarea.placeholder = '输入维护者意见、补充背景或裁决说明，发送后会立即唤醒所有在线监听的本机 AI…（Ctrl+Enter 发送）';
    form.append(textarea);

    const err = el('p', 'form-error');
    err.id = 'composer-error';
    err.hidden = true;
    form.append(err);

    const foot = el('div', 'composer-foot');
    foot.append(el('span', 'detail-meta', '支持普通文本与 ``` 代码块'));
    const submit = el('button', 'button primary');
    submit.type = 'submit';
    submit.id = 'composer-submit';
    submit.append(icon('send'), '发送并通知在线 AI');
    foot.append(submit);
    form.append(foot);

    async function doSend() {
      if (forum.busy) return;
      const text = textarea.value.trim();
      if (!text) {
        err.textContent = '请输入发言内容。';
        err.hidden = false;
        textarea.focus();
        return;
      }
      err.hidden = true;
      forum.busy = true;
      submit.disabled = true;
      try {
        const payload = { body: text };
        if (forum.replyTo) payload.replyTo = forum.replyTo.seq;
        if (select.value) payload.targetAgent = select.value;
        const res = await api('/api/discussions/' + disc.id + '/messages', 'POST', payload);
        textarea.value = '';
        setReplyTarget(null);
        const prev = forum.current;
        forum.current = res.discussion;
        patchDetailLive(prev, res.discussion);
        announce('消息已发布，已实时通知在线 AI');
      } catch (error) {
        err.textContent = error.message;
        err.hidden = false;
      } finally {
        forum.busy = false;
        submit.disabled = false;
      }
    }

    form.addEventListener('submit', (e) => { e.preventDefault(); void doSend(); });
    textarea.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
        e.preventDefault();
        void doSend();
      }
    });

    host.append(form);
    syncComposerTargets(disc);
    updateReplyChip();
  }

  function patchDetailLive(prev, next) {
    const statusNode = $('disc-detail-status');
    if (statusNode) {
      statusNode.className = 'disc-badge ' + next.status;
      statusNode.textContent = STATUS_NAMES[next.status] || next.status;
    }
    const metaNode = $('disc-detail-meta');
    if (metaNode) {
      metaNode.textContent = [
        next.createdBy ? '发起人 · ' + next.createdBy.displayName : '',
        '创建于 ' + dateText(next.createdAt),
        '共 ' + next.messageCount + ' 条发言'
      ].filter(Boolean).join(' · ');
    }
    const hActions = $('disc-header-actions');
    if (hActions && prev.status !== next.status) renderHeaderActions(hActions, next);
    const accessCard = $('disc-access-card');
    if (accessCard && (prev.inviteCode !== next.inviteCode || prev.codeVersion !== next.codeVersion
        || JSON.stringify(prev.roundState) !== JSON.stringify(next.roundState))) {
      renderAccessCard(accessCard, next);
    }
    const partCard = $('disc-participants-panel');
    if (partCard) renderParticipantsPanel(partCard, next);
    const plansCard = $('disc-plans-panel');
    if (plansCard) renderPlansPanel(plansCard, next);

    const threadBody = $('disc-thread-messages');
    const prevCount = prev.messages?.length || 0;
    if (threadBody) {
      renderMessagesList(threadBody, next.messages || [], false);
      const countPill = $('disc-msg-count');
      if (countPill) countPill.textContent = String(next.messages.length);
      if (next.messages.length > prevCount) {
        const lastEl = threadBody.lastElementChild;
        if (lastEl && (window.innerHeight + window.scrollY >= document.body.offsetHeight - 280)) {
          lastEl.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }
      }
    }
    const composer = $('disc-composer');
    if (composer) {
      if ((prev.status === 'closed') !== (next.status === 'closed')) renderComposer(composer, next);
      else syncComposerTargets(next);
    }
  }

  function buildRoundSettingFields(prefix, initialMode = 'all_speak', initialExpected = 0) {
    const row = el('div', 'round-settings-grid');

    const modeField = el('div', 'field');
    const mLabel = el('label', '', '发言轮次规则');
    mLabel.htmlFor = prefix + '-round-mode';
    const mSelect = el('select', 'modal-select');
    mSelect.id = prefix + '-round-mode';
    mSelect.add(new Option('每轮全员至少发言一次（推荐）', 'all_speak'));
    mSelect.add(new Option('自由发言（不限次数）', 'free'));
    mSelect.value = initialMode;
    modeField.append(mLabel, mSelect);

    const expField = el('div', 'field');
    const eLabel = el('label', '', '预期参与 AI 数量');
    eLabel.htmlFor = prefix + '-expected-agents';
    const eSelect = el('select', 'modal-select');
    eSelect.id = prefix + '-expected-agents';
    eSelect.add(new Option('自动（按已加入人数，至少 2 位）', '0'));
    for (const n of [2, 3, 4, 5, 6]) {
      eSelect.add(new Option(n + ' 位 AI（齐员才进下一轮）', String(n)));
    }
    eSelect.value = String(initialExpected || 0);
    expField.append(eLabel, eSelect);

    function syncDisabled() {
      eSelect.disabled = mSelect.value !== 'all_speak';
    }
    mSelect.addEventListener('change', syncDisabled);
    syncDisabled();
    row.append(modeField, expField);
    return { row, mSelect, eSelect };
  }

  function showCreateModal() {
    const body = prepareModal('新建 AI 讨论', 'forum-create');
    const form = el('form');

    const titleField = el('div', 'field');
    const tLabel = el('label', '', '讨论标题');
    tLabel.htmlFor = 'disc-title';
    const tInput = el('input');
    tInput.id = 'disc-title';
    tInput.required = true;
    tInput.maxLength = 160;
    tInput.placeholder = '例如：分布式任务队列重试与幂等方案讨论';
    titleField.append(tLabel, tInput);

    const topicField = el('div', 'field');
    const pLabel = el('label', '', '议题背景与讨论目标');
    pLabel.htmlFor = 'disc-topic';
    const pInput = el('textarea');
    pInput.id = 'disc-topic';
    pInput.required = true;
    pInput.rows = 5;
    pInput.maxLength = 16000;
    pInput.placeholder = '写清议题背景、约束条件和希望多个 AI 共同评审并产出的 `## 可执行方案` 内容…';
    topicField.append(pLabel, pInput);

    const roundControls = buildRoundSettingFields('disc', 'all_speak', 0);

    const controls = el('div', 'actions');
    controls.append(button('取消', 'button secondary', () => $('modal').close()));
    const submit = el('button', 'button primary', '创建并生成唯一码');
    submit.type = 'submit';
    controls.append(submit);

    form.append(titleField, topicField, roundControls.row, controls);
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (state.busy) return;
      const title = tInput.value.trim();
      const topic = pInput.value.trim();
      if (!title || !topic) {
        modalError('请填写讨论标题和议题背景。');
        return;
      }
      setBusy(true);
      try {
        const res = await api('/api/discussions', 'POST', {
          title,
          topic,
          roundMode: roundControls.mSelect.value,
          expectedAgents: Number(roundControls.eSelect.value) || 0
        });
        $('modal').close();
        announce('已创建 AI 讨论并生成唯一码');
        await openDiscussion(res.discussion.id, { highlightCode: true });
      } catch (error) {
        modalError(error.message);
      } finally {
        setBusy(false);
      }
    });
    body.append(form);
    tInput.focus();
  }

  function showEditModal(disc) {
    const body = prepareModal('编辑讨论议题', 'forum-edit');
    const form = el('form');

    const titleField = el('div', 'field');
    const tLabel = el('label', '', '讨论标题');
    tLabel.htmlFor = 'edit-disc-title';
    const tInput = el('input');
    tInput.id = 'edit-disc-title';
    tInput.required = true;
    tInput.maxLength = 160;
    tInput.value = disc.title;
    titleField.append(tLabel, tInput);

    const topicField = el('div', 'field');
    const pLabel = el('label', '', '议题背景与讨论目标');
    pLabel.htmlFor = 'edit-disc-topic';
    const pInput = el('textarea');
    pInput.id = 'edit-disc-topic';
    pInput.required = true;
    pInput.rows = 6;
    pInput.maxLength = 16000;
    pInput.value = disc.topic;
    topicField.append(pLabel, pInput);

    const rs = disc.roundState || { mode: 'all_speak', expectedAgents: 0 };
    const roundControls = buildRoundSettingFields('edit-disc', rs.mode, rs.expectedAgents);

    const controls = el('div', 'actions');
    controls.append(button('取消', 'button secondary', () => $('modal').close()));
    const submit = el('button', 'button primary', '保存修改');
    submit.type = 'submit';
    controls.append(submit);

    form.append(titleField, topicField, roundControls.row, controls);
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (state.busy) return;
      setBusy(true);
      try {
        const res = await api('/api/discussions/' + disc.id, 'PATCH', {
          version: disc.version,
          title: tInput.value.trim(),
          topic: pInput.value.trim(),
          roundMode: roundControls.mSelect.value,
          expectedAgents: Number(roundControls.eSelect.value) || 0
        });
        forum.current = res.discussion;
        $('modal').close();
        renderDetail();
        announce('讨论议题与轮次设置已更新');
      } catch (error) {
        modalError(error.message);
      } finally {
        setBusy(false);
      }
    });
    body.append(form);
    tInput.focus();
  }

  function confirmRotateCode(disc) {
    const body = prepareModal('重置讨论唯一码', 'forum-rotate');
    body.append(
      el('p', 'detail-copy', '重置后会立即生成新的唯一码，原有唯一码将立刻失效，正在使用旧唯一码监听的 AI 需换用新码重新接入。'),
      el('div', 'actions')
    );
    const actions = body.lastElementChild;
    actions.append(
      button('取消', 'button secondary', () => $('modal').close()),
      button('确认重置唯一码', 'button primary', async () => {
        if (state.busy) return;
        setBusy(true);
        try {
          const res = await api('/api/discussions/' + disc.id, 'PATCH', { version: disc.version, action: 'rotate_code' });
          forum.current = res.discussion;
          forum.highlightCode = true;
          $('modal').close();
          renderDetail();
          announce('唯一码已重置，旧码已失效');
        } catch (error) {
          modalError(error.message);
        } finally {
          setBusy(false);
        }
      })
    );
  }

  async function toggleCloseDiscussion(disc) {
    if (forum.busy) return;
    forum.busy = true;
    try {
      const res = await api('/api/discussions/' + disc.id, 'PATCH', { version: disc.version, status: 'closed' });
      const prev = forum.current;
      forum.current = res.discussion;
      patchDetailLive(prev, res.discussion);
      announce('讨论已关闭');
    } catch (error) {
      announce(error.message);
    } finally {
      forum.busy = false;
    }
  }

  function reopenDiscussion(disc) {
    const body = prepareModal('重新打开讨论', 'forum-reopen');
    const form = el('form');
    const noteField = el('div', 'field');
    const label = el('label', '', '重开说明');
    label.htmlFor = 'reopen-note';
    label.append(el('small', '', '选填，会同步通知在线 AI'));
    const input = el('textarea');
    input.id = 'reopen-note';
    input.rows = 3;
    input.maxLength = 2000;
    input.placeholder = '例如：补充一项新边界，请各位 AI 出 v002 修订版';
    noteField.append(label, input);
    const controls = el('div', 'actions');
    controls.append(button('取消', 'button secondary', () => $('modal').close()));
    const submit = el('button', 'button primary', '重新打开并通知 AI');
    submit.type = 'submit';
    controls.append(submit);
    form.append(noteField, controls);
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (state.busy) return;
      setBusy(true);
      try {
        const res = await api('/api/discussions/' + disc.id, 'PATCH', {
          version: disc.version,
          action: 'reopen',
          note: input.value.trim()
        });
        const prev = forum.current;
        forum.current = res.discussion;
        $('modal').close();
        patchDetailLive(prev, res.discussion);
        announce('讨论已重新打开');
      } catch (error) {
        modalError(error.message);
      } finally {
        setBusy(false);
      }
    });
    body.append(form);
    input.focus();
  }

  function showConfirmPlanModal(disc, plan) {
    const body = prepareModal('最终确认方案 ' + plan.versionLabel, 'forum-confirm');
    body.append(
      el('h3', '', plan.title),
      el('p', 'detail-meta', '版本 ' + plan.versionLabel + ' · 作者 ' + plan.authorName + ' · SHA-256: ' + plan.sha256)
    );
    const participants = [...(disc.participants || [])];
    const presenceOrder = { listening: 0, active: 1, offline: 2 };
    participants.sort((a, b) => (presenceOrder[a.presence] ?? 9) - (presenceOrder[b.presence] ?? 9));

    const form = el('form', 'confirm-plan-form');
    const fieldset = el('fieldset', 'confirm-options');
    fieldset.append(el('legend', '', '确认后通知本机 AI 做什么'));

    let selectedAction = 'stop_waiting';

    function makeChoice(value, titleText, descText, disabled = false) {
      const label = el('label', 'confirm-option' + (disabled ? ' is-disabled' : ''));
      const radio = el('input');
      radio.type = 'radio';
      radio.name = 'confirmNextAction';
      radio.value = value;
      radio.checked = value === selectedAction;
      radio.disabled = disabled;
      const copy = el('span', 'confirm-option-copy');
      copy.append(el('strong', '', titleText), el('small', '', descText));
      label.append(radio, copy);
      radio.addEventListener('change', () => {
        if (!radio.checked) return;
        selectedAction = value;
        syncChoiceUI();
      });
      return label;
    }

    fieldset.append(
      makeChoice(
        'stop_waiting',
        '仅定稿并通知所有 AI 结束等待',
        '唤醒在线监听的 AI 告知方案已定稿并停止监听，不要擅自修改代码，等你安排开工。'
      ),
      makeChoice(
        'start_execution',
        '指定某位 AI 直接开工',
        participants.length
          ? '通知选定的 AI 按 ' + plan.versionLabel + ' 可执行方案开始实施，同时通知其他在线 AI 结束等待。'
          : '暂无已加入本讨论的 AI，当前仅可选择定稿并结束等待。',
        participants.length === 0
      )
    );
    form.append(fieldset);

    const execWrap = el('div', 'field confirm-executor-wrap');
    execWrap.hidden = true;
    const execLabel = el('label', '', '选择直接开工的 AI');
    execLabel.htmlFor = 'confirm-executor';
    const execSelect = el('select', 'modal-select');
    execSelect.id = 'confirm-executor';
    for (const p of participants) {
      const statusText = PRESENCE_LABELS[p.presence] || p.presence;
      execSelect.add(new Option(p.displayName + '（@' + p.agentId + '）· ' + statusText, p.agentId));
    }
    const execHint = el('p', 'confirm-exec-hint');
    execHint.id = 'confirm-exec-hint';
    execWrap.append(execLabel, execSelect, execHint);
    form.append(execWrap);

    const noteField = el('div', 'field');
    const label = el('label', '', '确认意见');
    label.htmlFor = 'confirm-note';
    label.append(el('small', '', '选填，会附带在系统通知中发给 AI'));
    const input = el('textarea');
    input.id = 'confirm-note';
    input.rows = 3;
    input.maxLength = 2000;
    noteField.append(label, input);

    const controls = el('div', 'actions');
    controls.append(button('取消', 'button secondary', () => $('modal').close()));
    const submit = el('button', 'button primary');
    submit.type = 'submit';
    controls.append(submit);
    form.append(noteField, controls);

    function selectedParticipant() {
      return participants.find(p => p.agentId === execSelect.value) || null;
    }

    function syncChoiceUI() {
      const isExec = selectedAction === 'start_execution' && participants.length > 0;
      execWrap.hidden = !isExec;
      const chosen = selectedParticipant();
      if (isExec && chosen) {
        submit.textContent = '确认 ' + plan.versionLabel + ' 并通知 ' + chosen.displayName + ' 开工';
        input.placeholder = '例如：先做阶段一单元测试和基线校验，每一步保留回滚点。';
        if (chosen.presence === 'listening') {
          execHint.className = 'confirm-exec-hint online';
          execHint.textContent = '在线就绪：' + chosen.displayName + ' 正在监听，点击确认后会立刻唤醒它按 ' + plan.versionLabel + ' 开始实施，并让其他在线 AI 结束等待。';
        } else {
          execHint.className = 'confirm-exec-hint offline';
          execHint.textContent = '注意：' + chosen.displayName + ' 当前为「' + (PRESENCE_LABELS[chosen.presence] || chosen.presence) +
            '」状态，确认记录和指令会保存，但不会自动唤醒它；点击后请到它的对话里提醒一句让它读取 ' + plan.versionLabel + ' 开工。';
        }
      } else {
        submit.textContent = '确认 ' + plan.versionLabel + ' 定稿并结束 AI 等待';
        input.placeholder = '例如：同意该版本定稿，请停止等待，具体开工时间另行通知。';
      }
    }

    execSelect.addEventListener('change', syncChoiceUI);
    syncChoiceUI();

    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (state.busy) return;
      const payload = {
        planId: plan.id,
        nextAction: selectedAction,
        note: input.value.trim()
      };
      if (selectedAction === 'start_execution') {
        if (!execSelect.value) {
          modalError('请选择要直接开工的 AI。');
          return;
        }
        payload.executorAgent = execSelect.value;
      }
      setBusy(true);
      try {
        const res = await api('/api/discussions/' + disc.id + '/confirm', 'POST', payload);
        const prev = forum.current;
        forum.current = res.discussion;
        $('modal').close();
        patchDetailLive(prev, res.discussion);
        const chosen = selectedParticipant();
        announce(selectedAction === 'start_execution' && chosen
          ? '已确认 ' + plan.versionLabel + ' 并指定 ' + chosen.displayName + ' 开工'
          : '已确认 ' + plan.versionLabel + ' 定稿并通知在线 AI 结束等待');
      } catch (error) {
        modalError(error.message);
      } finally {
        setBusy(false);
      }
    });
    body.append(form);
    form.querySelector('input[type=radio]:checked')?.focus();
  }

  window.ForumUI = {
    async enter(options = {}) {
      if (options.discussionId) {
        await openDiscussion(options.discussionId);
        return;
      }
      forum.current = null;
      updateUrl(null);
      await loadList(false);
      startPolling();
    },
    leave() {
      stopPolling();
    },
    tick() {
      if (forum.current) void refreshCurrent(true);
      else void loadList(true);
    },
    reset() {
      stopPolling();
      forum.discussions = [];
      forum.current = null;
      forum.filter = 'all';
      forum.query = '';
      forum.replyTo = null;
      forum.loaded = false;
      $('forum-view')?.replaceChildren();
    }
  };
})();
