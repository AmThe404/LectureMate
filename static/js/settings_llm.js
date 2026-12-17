(function () {
  const form = document.querySelector("#llmSettingsForm");
  if (!form) return;
  const provider = document.querySelector("#llmProvider");
  const baseUrl = document.querySelector("#llmBaseUrl");
  const model = document.querySelector("#llmModel");
  const apiKey = document.querySelector("#llmApiKey");
  const fetchModels = document.querySelector("#llmFetchModels");
  const modelOptions = document.querySelector("#llmModelOptions");
  const modelStatus = document.querySelector("#llmModelStatus");
  const test = document.querySelector("#llmTest");
  const testTools = document.querySelector("#llmTestTools");
  const removeKey = document.querySelector("#llmDeleteKey");
  const message = document.querySelector("#llmSettingsMessage");
  const defaults = { deepseek: ["https://api.deepseek.com", "deepseek-chat"], qwen: ["https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-plus"], tongji: ["https://agi.tongji.edu.cn/v1", ""], custom: ["", ""] };
  let modelRequest;
  let connectionTest;
  let modelIds = [];
  let activeModelIndex = -1;
  function show(text, type, source = "") { message.textContent = text; message.className = `message ${type || "info"}`; message.dataset.source = source; message.hidden = false; }
  async function request(path, options) { const response = await fetch(path, options); const body = await response.json(); if (!response.ok || !body.success) throw new Error(body.message || "请求失败"); return body.data; }
  function payload() { return { provider: provider.value, base_url: baseUrl.value.trim(), model: model.value.trim(), api_key: apiKey.value }; }
  function closeModelOptions() {
    modelOptions.hidden = true;
    modelOptions.replaceChildren();
    model.setAttribute("aria-expanded", "false");
    model.removeAttribute("aria-activedescendant");
    activeModelIndex = -1;
  }
  function showModelOptions(query = "") {
    closeModelOptions();
    const match = query.trim().toLowerCase();
    const matches = modelIds.filter((id) => id.toLowerCase().includes(match));
    if (!matches.length) return;
    const options = document.createDocumentFragment();
    matches.forEach((id, index) => {
      const option = document.createElement("li");
      option.id = `llmModelOption-${index}`;
      option.setAttribute("role", "option");
      option.setAttribute("aria-selected", "false");
      option.textContent = id;
      options.append(option);
    });
    modelOptions.append(options);
    modelOptions.hidden = false;
    model.setAttribute("aria-expanded", "true");
  }
  function chooseModel(option) {
    if (!option) return;
    model.value = option.textContent;
    closeModelOptions();
    clearConnectionTest();
  }
  function clearModelOptions() {
    modelRequest?.abort();
    modelRequest = undefined;
    fetchModels.disabled = false;
    modelIds = [];
    closeModelOptions();
    modelStatus.textContent = "";
  }
  function clearConnectionTest() {
    connectionTest?.abort();
    connectionTest = undefined;
    test.disabled = testTools.disabled = false;
    if (message.dataset.source === "connection-test") message.hidden = true;
  }
  function clearKey() { apiKey.value = ""; clearModelOptions(); }
  function apply(data) { provider.value = data.provider === "openai" ? "custom" : data.provider; baseUrl.value = data.base_url; model.value = data.model; clearKey(); clearConnectionTest(); apiKey.placeholder = data.api_key_configured ? "已配置，留空则保持不变" : "未配置"; removeKey.hidden = !data.api_key_configured; }
  form.addEventListener("input", clearConnectionTest);
  provider.onchange = () => { const value = defaults[provider.value]; baseUrl.value = value[0]; model.value = value[1]; clearModelOptions(); };
  baseUrl.oninput = apiKey.oninput = clearModelOptions;
  model.onfocus = model.onclick = () => { if (modelOptions.hidden) showModelOptions(); };
  model.oninput = () => showModelOptions(model.value);
  model.onblur = closeModelOptions;
  model.onkeydown = (event) => {
    if (event.isComposing) return;
    const { key } = event;
    if (key === "Escape" && !modelOptions.hidden) {
      event.preventDefault();
      closeModelOptions();
    } else if (key === "Enter" && activeModelIndex >= 0) {
      event.preventDefault();
      chooseModel(modelOptions.children[activeModelIndex]);
    } else if (key === "ArrowDown" || key === "ArrowUp") {
      if (modelOptions.hidden) showModelOptions();
      const count = modelOptions.children.length;
      if (!count) return;
      event.preventDefault();
      modelOptions.children[activeModelIndex]?.setAttribute("aria-selected", "false");
      if (key === "ArrowDown") activeModelIndex = Math.min(activeModelIndex + 1, count - 1);
      else activeModelIndex = activeModelIndex < 0 ? count - 1 : Math.max(activeModelIndex - 1, 0);
      const option = modelOptions.children[activeModelIndex];
      option.setAttribute("aria-selected", "true");
      model.setAttribute("aria-activedescendant", option.id);
      option.scrollIntoView({ block: "nearest" });
    }
  };
  modelOptions.onmousedown = (event) => event.preventDefault();
  modelOptions.onclick = (event) => chooseModel(event.target.closest('[role="option"]'));
  fetchModels.onclick = async () => {
    if (!baseUrl.reportValidity()) return;
    clearModelOptions();
    const controller = new AbortController();
    modelRequest = controller;
    fetchModels.disabled = true;
    try {
      const data = await request("/api/settings/llm/models", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ base_url: baseUrl.value.trim(), api_key: apiKey.value }),
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      if (!data.models.length) {
        modelStatus.textContent = "服务未返回可选模型，可以手动填写模型 ID。";
        return;
      }
      modelIds = data.models;
      if ([document.body, fetchModels, model].includes(document.activeElement)) {
        model.focus();
        if (modelOptions.hidden) showModelOptions();
      }
    } catch (error) {
      if (!controller.signal.aborted) modelStatus.textContent = error.message;
    } finally {
      if (modelRequest === controller) {
        modelRequest = undefined;
        fetchModels.disabled = false;
      }
    }
  };
  form.onsubmit = async (event) => { event.preventDefault(); try { apply(await request("/api/settings/llm", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload()) })); show("模型设置已保存", "success"); } catch (error) { clearKey(); show(error.message, "error"); } };
  async function runConnectionTest(path, pendingMessage, successMessage) {
    if (!baseUrl.reportValidity() || !model.reportValidity()) return;
    const controller = new AbortController();
    connectionTest = controller;
    test.disabled = testTools.disabled = true;
    show(pendingMessage, "info", "connection-test");
    try {
      await request(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload()),
        signal: controller.signal,
      });
      if (!controller.signal.aborted) show(successMessage, "success", "connection-test");
    } catch (error) {
      if (!controller.signal.aborted) show(error.message, "error", "connection-test");
    } finally {
      if (connectionTest === controller) {
        connectionTest = undefined;
        test.disabled = testTools.disabled = false;
      }
    }
  }
  test.onclick = () => runConnectionTest("/api/settings/llm/test",
    "正在验证 OpenAI 兼容的 Chat Completions…", "已验证 OpenAI 兼容的 Chat Completions，可生成文本。");
  testTools.onclick = () => runConnectionTest("/api/settings/llm/test-tools",
    "正在验证函数调用…", "已验证函数调用，模型可发起调用并读取返回值。");
  removeKey.onclick = async () => { try { apply(await request("/api/settings/llm/api-key", { method: "DELETE" })); show("API Key 已清除", "success"); } catch (error) { show(error.message, "error"); } };
  request("/api/settings/llm").then(apply).catch((error) => show(error.message, "error"));
}());
