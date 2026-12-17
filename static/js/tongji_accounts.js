(function () {
  const list = document.querySelector("#tongjiAccountList");
  if (!list) return;
  const empty = document.querySelector("#tongjiAccountEmpty");
  const bindForm = document.querySelector("#tongjiBindForm");
  const showBind = document.querySelector("#tongjiShowBind");
  const username = document.querySelector("#tongjiUsername");
  const password = document.querySelector("#tongjiPassword");
  const reauthForm = document.querySelector("#tongjiReauthForm");
  const reauthAccount = document.querySelector("#tongjiReauthAccount");
  const reauthPassword = document.querySelector("#tongjiReauthPassword");
  const message = document.querySelector("#tongjiAccountMessage");
  let reauthAccountId = null;

  function show(text, type) { message.textContent = text; message.className = `message ${type || "info"}`; message.hidden = false; }
  async function request(path, options) {
    const response = await fetch(path, options);
    const body = await response.json();
    if (!response.ok || !body.success) throw new Error(body.message || "请求失败");
    return body.data;
  }
  function button(text, handler) {
    const element = document.createElement("button");
    element.type = "button"; element.className = "button"; element.textContent = text; element.onclick = handler;
    return element;
  }
  function openReauth(account) {
    reauthAccountId = account.id;
    reauthAccount.textContent = `同济账号：${account.username}`;
    reauthPassword.value = "";
    reauthForm.hidden = false;
    reauthPassword.focus();
  }
  function render(accounts) {
    list.replaceChildren();
    empty.hidden = accounts.length > 0;
    accounts.forEach((account) => {
      const row = document.createElement("div"); row.className = "section-row";
      const detail = document.createElement("span");
      detail.textContent = `${account.is_default ? "●" : "○"} ${account.username} · 状态：${account.auth_status === "valid" ? "已连接" : "需要重新认证"}${account.is_default ? " · 当前使用中" : ""}`;
      const actions = document.createElement("div");
      actions.className = "tongji-account-actions";
      if (!account.is_default) {
        actions.append(button("设为当前账号", async () => {
          await request(`/api/look/accounts/${encodeURIComponent(account.id)}/default`, { method: "POST" });
          await load();
        }));
      }
      actions.append(button("重新认证", () => openReauth(account)));
      actions.append(button("解绑", async () => { await request(`/api/look/accounts/${encodeURIComponent(account.id)}`, { method: "DELETE" }); reauthForm.hidden = true; await load(); }));
      row.append(detail, actions);
      list.append(row);
    });
  }
  async function load() {
    try { render((await request("/api/look/accounts")).accounts || []); }
    catch (error) { show(error.message, "error"); }
  }
  showBind.onclick = () => { bindForm.hidden = false; username.focus(); };
  bindForm.onsubmit = async (event) => {
    event.preventDefault();
    const submit = bindForm.querySelector('button[type="submit"]');
    submit.disabled = true;
    try {
      await request("/api/look/accounts", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username: username.value.trim(), password: password.value }) });
      username.value = ""; password.value = ""; bindForm.hidden = true; await load(); show("同济账号绑定成功", "success");
    } catch (error) { password.value = ""; show(error.message, "error"); }
    finally { submit.disabled = false; }
  };
  reauthForm.onsubmit = async (event) => {
    event.preventDefault();
    try {
      await request(`/api/look/accounts/${encodeURIComponent(reauthAccountId)}/reauth`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ password: reauthPassword.value }) });
      reauthPassword.value = ""; reauthForm.hidden = true; await load(); show("同济账号认证成功", "success");
    } catch (error) { reauthPassword.value = ""; show(error.message, "error"); }
  };
  load();
}());
