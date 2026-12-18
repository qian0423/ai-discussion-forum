'use strict';

const $ = (id) => document.getElementById(id);
const appBase = new URL('../', document.currentScript.src);

function appUrl(path) {
  return new URL(path.replace(/^\//, ''), appBase).href;
}

const state = {
  active: false,
  canEdit: false,
  isAdmin: false,
  user: null,
  section: 'forum',
  popup: '',
  busy: false
};

const dateFormat = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  hourCycle: 'h23'
});

let toastTimer;
const loadedScripts = new Map();

function loadModuleScript(src) {
  if (loadedScripts.has(src)) return loadedScripts.get(src);
  const promise = new Promise((resolve, reject) => {
    const node = document.createElement('script');
    node.src = appUrl(src);
    node.onload = () => resolve();
    node.onerror = () => {
      loadedScripts.delete(src);
      node.remove();
      reject(new Error('模块脚本加载失败，请刷新页面重试。'));
    };
    document.head.append(node);
  });
  loadedScripts.set(src, promise);
  return promise;
}

async function ensureModules(isAdmin) {
  const tasks = [loadModuleScript('static/forum.js')];
  if (isAdmin) tasks.push(loadModuleScript('static/users.js'));
  await Promise.all(tasks);
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function icon(name) {
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('class', 'icon');
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS(ns, 'use');
  use.setAttribute('href', appUrl('static/icons.svg#' + name));
  svg.append(use);
  return svg;
}

function button(label, className, click, iconName) {
  const node = el('button', className);
  node.type = 'button';
  if (iconName) node.append(icon(iconName));
  node.append(label);
  node.addEventListener('click', click);
  return node;
}

function dateText(value, fallback = '未记录') {
  if (!value) return fallback;
  const time = new Date(value);
  return Number.isNaN(time.getTime()) ? fallback : dateFormat.format(time);
}

function announce(message) {
  $('toast').textContent = message;
  $('toast').hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $('toast').hidden = true; }, 3500);
}

async function api(path, method = 'GET', data) {
  let response;
  try {
    response = await fetch(appUrl(path), {
      method,
      credentials: 'same-origin',
      cache: 'no-store',
      signal: AbortSignal.timeout(16000),
      headers: data ? { 'Content-Type': 'application/json' } : {},
      body: data ? JSON.stringify(data) : undefined
    });
  } catch {
    throw new Error('连接失败，请检查网络连接后重试。');
  }
  let value;
  try {
    value = await response.json();
  } catch {
    throw new Error('服务端返回了非预期的响应，请稍后重试。');
  }
  if (!response.ok) {
    const error = new Error(value.error || '操作失败，请重试。');
    error.status = response.status;
    if (response.status === 401 && state.active) showLogin('登录会话已过期，请重新登录。');
    throw error;
  }
  return value;
}

function ensureMastNav() {
  const nav = $('mast-nav');
  if (!nav || nav.childElementCount > 0) return;
  const makeNavTab = (id, section, label, iconName, badgeId, hiddenByDefault = false) => {
    const btn = el('button', 'nav-tab');
    btn.type = 'button';
    btn.id = id;
    btn.dataset.section = section;
    btn.hidden = hiddenByDefault;
    if (iconName) {
      const svgIcon = icon(iconName);
      svgIcon.classList.add('tiny');
      btn.append(svgIcon, el('span', '', label));
    } else {
      btn.textContent = label;
    }
    if (badgeId) {
      const badge = el('span', 'nav-badge');
      badge.id = badgeId;
      badge.hidden = true;
      btn.append(badge);
    }
    btn.addEventListener('click', () => switchSection(section));
    return btn;
  };
  nav.append(
    makeNavTab('nav-forum', 'forum', '讨论大厅', 'bot', 'nav-forum-badge'),
    makeNavTab('nav-users', 'users', '成员管理', 'users', null, true)
  );
}

function applySiteTitle(title) {
  if (!title) return;
  document.title = title;
  const node = $('brand-title');
  if (node) node.textContent = title;
}

function showError(node, message) {
  node.textContent = message;
  node.hidden = !message;
}

function prepareModal(title, kind = '') {
  state.popup = kind;
  $('modal-title').textContent = title;
  const body = $('modal-body');
  body.replaceChildren();
  const err = el('p', 'form-error');
  err.id = 'action-error';
  err.hidden = true;
  err.setAttribute('role', 'alert');
  body.append(err);
  if (!$('modal').open) $('modal').showModal();
  return body;
}

function modalError(message) {
  const err = $('action-error');
  if (!err) {
    announce(message);
    return;
  }
  err.textContent = message;
  err.hidden = !message;
}

function setBusy(value) {
  state.busy = value;
  $('close-modal').disabled = value;
  for (const node of $('modal-body').querySelectorAll('button,input,textarea,select')) {
    node.disabled = value;
  }
}

function updateForumBadge(summary) {
  const badgeNode = $('nav-forum-badge');
  if (!badgeNode) return;
  const active = Number(summary?.open || 0) + Number(summary?.awaitingUser || 0);
  badgeNode.textContent = String(active);
  badgeNode.hidden = active <= 0;
}

function updateSectionUI() {
  const inUsers = state.section === 'users' && state.isAdmin;
  const inForum = !inUsers;
  $('forum-view').hidden = !state.active || !inForum;
  $('users-view').hidden = !state.active || !inUsers;
  for (const tab of document.querySelectorAll('.nav-tab')) {
    const active = tab.dataset.section === (inUsers ? 'users' : 'forum');
    tab.setAttribute('aria-current', active ? 'page' : 'false');
    tab.classList.toggle('active', active);
  }
}

function switchSection(section, options = {}) {
  const target = section === 'users' && state.isAdmin ? 'users' : 'forum';
  state.section = target;
  updateSectionUI();
  if (target === 'users') {
    window.ForumUI?.leave();
    const url = new URL(location.href);
    url.searchParams.set('section', 'users');
    url.searchParams.delete('discussion');
    history.replaceState(null, '', url);
    window.ForumUsers?.enter();
  } else {
    window.ForumUsers?.leave();
    window.ForumUI?.enter(options);
  }
}

function showAccount(user) {
  if (!user) return;
  state.user = user;
  state.canEdit = user.canEdit === true;
  state.isAdmin = user.isAdmin === true;
  if ($('nav-users')) $('nav-users').hidden = !state.isAdmin;
  const roleMap = { admin: '管理员', member: '成员', viewer: '只读' };
  $('user-pill').textContent = `${user.displayName}（${roleMap[user.role] || user.role}）`;
}

function showLogin(message = '') {
  state.active = false;
  state.canEdit = false;
  state.isAdmin = false;
  state.user = null;
  if ($('modal').open) $('modal').close();
  $('forum-view').hidden = true;
  $('users-view').hidden = true;
  $('mast-nav').hidden = true;
  if ($('nav-users')) $('nav-users').hidden = true;
  $('mast-actions').hidden = true;
  $('boot').hidden = true;
  $('login-view').hidden = false;
  $('login-password').value = '';
  $('modal-body').replaceChildren();
  window.ForumUI?.reset();
  window.ForumUsers?.reset();
  showError($('login-error'), message);
  ($('login-account').value ? $('login-password') : $('login-account')).focus();
}

async function enterWorkspace(user) {
  state.active = true;
  ensureMastNav();
  showAccount(user);
  $('boot').hidden = true;
  $('login-view').hidden = true;
  $('mast-nav').hidden = false;
  $('mast-actions').hidden = false;

  const params = new URLSearchParams(location.search);
  const wantUsers = params.get('section') === 'users' && state.isAdmin;
  const discId = Number(params.get('discussion')) || null;
  state.section = wantUsers ? 'users' : 'forum';
  updateSectionUI();

  await ensureModules(state.isAdmin);
  if (!state.active) return;
  if (state.section === 'users') {
    window.ForumUsers?.enter();
  } else {
    window.ForumUI?.enter({ discussionId: discId });
  }
}

function showPasswordModal() {
  const body = prepareModal('修改登录密码', 'password');
  const form = el('form');

  const currentField = el('div', 'field');
  const currentLabel = el('label', '', '当前密码');
  currentLabel.htmlFor = 'pwd-current';
  const currentInput = el('input');
  currentInput.id = 'pwd-current';
  currentInput.type = 'password';
  currentInput.required = true;
  currentInput.autocomplete = 'current-password';
  currentField.append(currentLabel, currentInput);

  const nextField = el('div', 'field');
  const nextLabel = el('label', '', '新密码（至少 8 位）');
  nextLabel.htmlFor = 'pwd-next';
  const nextInput = el('input');
  nextInput.id = 'pwd-next';
  nextInput.type = 'password';
  nextInput.required = true;
  nextInput.minLength = 8;
  nextInput.autocomplete = 'new-password';
  nextField.append(nextLabel, nextInput);

  const confirmField = el('div', 'field');
  const confirmLabel = el('label', '', '确认新密码');
  confirmLabel.htmlFor = 'pwd-confirm';
  const confirmInput = el('input');
  confirmInput.id = 'pwd-confirm';
  confirmInput.type = 'password';
  confirmInput.required = true;
  confirmInput.minLength = 8;
  confirmInput.autocomplete = 'new-password';
  confirmField.append(confirmLabel, confirmInput);

  const controls = el('div', 'actions');
  controls.append(button('取消', 'button secondary', () => $('modal').close()));
  const submit = el('button', 'button primary', '保存新密码');
  submit.type = 'submit';
  controls.append(submit);

  form.append(currentField, nextField, confirmField, controls);
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (nextInput.value.length < 8) {
      modalError('新密码长度至少需要 8 个字符。');
      return;
    }
    if (nextInput.value !== confirmInput.value) {
      modalError('两次输入的新密码不一致。');
      return;
    }
    if (state.busy) return;
    setBusy(true);
    try {
      await api('/api/account/password', 'POST', {
        currentPassword: currentInput.value,
        newPassword: nextInput.value
      });
      $('modal').close();
      announce('密码已更新');
    } catch (err) {
      if (state.active) modalError(err.message);
    } finally {
      setBusy(false);
    }
  });
  body.append(form);
  currentInput.focus();
}

async function boot() {
  $('boot').replaceChildren(el('p', '', '正在连接讨论台…'));
  try {
    const session = await api('/api/session');
    if (session.siteTitle) applySiteTitle(session.siteTitle);
    if (session.authenticated) await enterWorkspace(session.user);
    else showLogin();
  } catch (error) {
    $('boot').replaceChildren(el('p', '', error.message), button('重新连接', 'button secondary', boot));
  }
}

$('login-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const username = $('login-account').value.trim();
  const password = $('login-password').value;
  const submit = $('login-form').querySelector('[type=submit]');
  if (submit.disabled) return;
  if (!username || !password) {
    showError($('login-error'), '请输入账号和密码。');
    (username ? $('login-password') : $('login-account')).focus();
    return;
  }
  submit.disabled = true;
  showError($('login-error'), '');
  try {
    const session = await api('/api/login', 'POST', { username, password });
    if (session.siteTitle) applySiteTitle(session.siteTitle);
    $('login-password').value = '';
    await enterWorkspace(session.user);
  } catch (error) {
    showError($('login-error'), error.message);
  } finally {
    submit.disabled = false;
  }
});

$('logout').addEventListener('click', async () => {
  $('logout').disabled = true;
  try {
    await api('/api/logout', 'POST', {});
    showLogin();
  } catch (error) {
    announce(error.message);
  } finally {
    $('logout').disabled = false;
  }
});

$('change-pwd').addEventListener('click', showPasswordModal);
$('close-modal').addEventListener('click', () => $('modal').close());
$('modal').addEventListener('cancel', (event) => { if (state.busy) event.preventDefault(); });
$('modal').addEventListener('close', () => { state.popup = ''; });

function refreshVisible() {
  if (!document.hidden && state.active && !state.busy) {
    if (state.section === 'users') window.ForumUsers?.tick();
    else window.ForumUI?.tick();
  }
}
document.addEventListener('visibilitychange', refreshVisible);
setInterval(refreshVisible, 30000);

window.ForumApp = {
  api,
  appBase,
  appUrl,
  el,
  icon,
  button,
  dateText,
  announce,
  prepareModal,
  modalError,
  setBusy,
  state,
  switchSection,
  updateForumBadge
};

boot();
