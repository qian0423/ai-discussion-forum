'use strict';

(() => {
  const App = window.ForumApp;
  const { api, el, icon, button, dateText, announce, prepareModal, modalError, setBusy, state } = App;
  const $ = (id) => document.getElementById(id);

  const ROLE_LABELS = {
    admin: '管理员',
    member: '协作编辑',
    viewer: '只读访客'
  };

  let users = [];

  async function loadUsers(silent = false) {
    const root = $('users-view');
    if (!silent && !users.length) {
      root.replaceChildren(el('div', 'connection', '正在读取成员列表…'));
    }
    try {
      const data = await api('/api/admin/users');
      users = data.users || [];
      render();
    } catch (err) {
      if (!silent) {
        root.replaceChildren(
          el('div', 'connection', err.message),
          button('重试', 'button secondary', () => loadUsers(false))
        );
      }
    }
  }

  function render() {
    const root = $('users-view');
    const frag = document.createDocumentFragment();

    const intro = el('section', 'intro');
    const left = el('div');
    left.append(el('h1', '', '团队成员管理'));
    const sub = el('p', 'context');
    sub.append(icon('users'), '分配管理员、协作编辑或只读访客权限（只读账号自动隐藏讨论唯一码）');
    left.append(sub);
    intro.append(left, button('新建成员账号', 'button primary', () => showUserModal(null), 'plus'));
    frag.append(intro);

    const panel = el('section', 'list-panel');
    const head = el('div', 'panel-head');
    const titleBox = el('div', 'section-title');
    titleBox.append(el('h2', '', '账号列表'), el('span', 'total', String(users.length)));
    head.append(titleBox);
    panel.append(head);

    const table = el('table', 'rows');
    const thead = el('thead');
    const trHead = el('tr');
    for (const col of ['用户名', '显示名称', '角色状态', '创建时间', '操作']) {
      trHead.append(el('th', '', col));
    }
    thead.append(trHead);
    table.append(thead);

    const tbody = el('tbody');
    for (const u of users) {
      const tr = el('tr');
      tr.append(
        el('td', '', u.username),
        el('td', '', u.displayName)
      );
      const roleTd = el('td');
      roleTd.append(el('span', 'role-pill ' + u.role, ROLE_LABELS[u.role] || u.role));
      if (u.disabled) {
        roleTd.append(document.createTextNode(' '), el('span', 'role-pill disabled', '已停用'));
      }
      tr.append(roleTd, el('td', '', dateText(u.createdAt)));
      const opsTd = el('td');
      const ops = el('div', 'inline-ops');
      ops.append(button('编辑 / 重置密码', 'text-button tiny-link', () => showUserModal(u)));
      if (u.id !== state.user?.id) {
        ops.append(button(u.disabled ? '启用' : '停用', 'text-button tiny-link', () => toggleDisable(u)));
      }
      opsTd.append(ops);
      tr.append(opsTd);
      tbody.append(tr);
    }
    table.append(tbody);
    panel.append(table);
    frag.append(panel);
    root.replaceChildren(frag);
  }

  async function toggleDisable(user) {
    try {
      const res = await api('/api/admin/users/' + user.id, 'PATCH', { disabled: !user.disabled });
      users = res.users || users;
      render();
      announce(user.disabled ? `已启用 ${user.username}` : `已停用 ${user.username}`);
    } catch (err) {
      announce(err.message);
    }
  }

  function showUserModal(existing) {
    const body = prepareModal(existing ? `编辑成员：${existing.username}` : '新建成员账号', 'user-edit');
    const form = el('form');

    if (!existing) {
      const uField = el('div', 'field');
      const uLabel = el('label', '', '登录用户名');
      uLabel.htmlFor = 'usr-name';
      const uInput = el('input');
      uInput.id = 'usr-name';
      uInput.required = true;
      uInput.maxLength = 64;
      uInput.placeholder = '字母或数字开头，例如 alice';
      uField.append(uLabel, uInput);
      form.append(uField);
    }

    const dField = el('div', 'field');
    const dLabel = el('label', '', '显示名称');
    dLabel.htmlFor = 'usr-display';
    const dInput = el('input');
    dInput.id = 'usr-display';
    dInput.required = true;
    dInput.maxLength = 80;
    dInput.value = existing ? existing.displayName : '';
    dField.append(dLabel, dInput);

    const rField = el('div', 'field');
    const rLabel = el('label', '', '账号角色');
    rLabel.htmlFor = 'usr-role';
    const rSelect = el('select', 'modal-select');
    rSelect.id = 'usr-role';
    rSelect.add(new Option('协作编辑（可创建讨论、查看唯一码、确认方案）', 'member'));
    rSelect.add(new Option('只读访客（仅浏览讨论记录，隐藏唯一码）', 'viewer'));
    rSelect.add(new Option('管理员（完整讨论权限 + 成员账号管理）', 'admin'));
    rSelect.value = existing ? existing.role : 'member';
    if (existing && existing.id === state.user?.id) rSelect.disabled = true;
    rField.append(rLabel, rSelect);

    const pField = el('div', 'field');
    const pLabel = el('label', '', existing ? '重置密码' : '初始密码（至少 8 位）');
    pLabel.htmlFor = 'usr-password';
    if (existing) pLabel.append(el('small', '', '留空则保持原密码不变'));
    const pInput = el('input');
    pInput.id = 'usr-password';
    pInput.type = 'password';
    pInput.minLength = 8;
    pInput.required = !existing;
    pInput.autocomplete = 'new-password';
    pField.append(pLabel, pInput);

    const controls = el('div', 'actions');
    controls.append(button('取消', 'button secondary', () => $('modal').close()));
    const submit = el('button', 'button primary', existing ? '保存修改' : '创建账号');
    submit.type = 'submit';
    controls.append(submit);

    form.append(dField, rField, pField, controls);
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (state.busy) return;
      setBusy(true);
      try {
        if (existing) {
          const payload = { displayName: dInput.value.trim(), role: rSelect.value };
          if (pInput.value) payload.password = pInput.value;
          const res = await api('/api/admin/users/' + existing.id, 'PATCH', payload);
          users = res.users || [];
          $('modal').close();
          render();
          announce('成员信息已更新');
        } else {
          const uname = $('usr-name').value.trim();
          const res = await api('/api/admin/users', 'POST', {
            username: uname,
            displayName: dInput.value.trim() || uname,
            role: rSelect.value,
            password: pInput.value
          });
          users = res.users || [];
          $('modal').close();
          render();
          announce('已创建成员账号：' + uname);
        }
      } catch (err) {
        modalError(err.message);
      } finally {
        setBusy(false);
      }
    });
    body.append(form);
    (existing ? dInput : $('usr-name')).focus();
  }

  window.ForumUsers = {
    enter() {
      void loadUsers(false);
    },
    leave() {},
    tick() {
      void loadUsers(true);
    },
    reset() {
      users = [];
      $('users-view')?.replaceChildren();
    }
  };
})();
