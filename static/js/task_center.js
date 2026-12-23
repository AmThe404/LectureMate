(function () {
  const center = document.querySelector("[data-task-center]");
  if (!center) return;
  if (center.dataset.authenticated !== "true") {
    // Course pages can consume an empty snapshot without querying protected APIs.
    window.TaskCenter = { refresh: () => Promise.resolve([]), ready: Promise.resolve([]) };
    return;
  }
  const toggle = center.querySelector(".task-center-toggle");
  const panel = center.querySelector("#taskCenterPanel");
  const headerActions = center.querySelector("[data-task-header-actions]");
  const list = center.querySelector("[data-task-list]");
  // waiting_retry (deferred Bcut query) is still the same active task: keep
  // polling it, show the countdown and next automatic attempt, never a manual
  // retry button.
  const ACTIVE = new Set(["queued", "running", "waiting_retry"]);
  const TERMINAL = new Set(["completed", "failed", "interrupted", "cancelled"]);
  const labels = { queued: "等待处理", running: "处理中", waiting_retry: "等待转写服务恢复", completed: "已完成", failed: "处理失败", interrupted: "处理已中断", cancelled: "已取消" };
  const failureStages = { preparing: "准备阶段", downloading: "回放获取阶段", extracting_audio: "音频提取阶段", transcribing: "语音转写阶段", generating_slides: "课件生成阶段", generating_timeline: "时间线生成阶段", generating_notes: "笔记生成阶段", analyzing: "课堂分析阶段", saving: "笔记保存阶段" };
  const reviewStages = { extracting_review: "提取课次要点", synthesizing_review: "归纳整门课" };
  let inFlight = null;
  let authFailed = false;
  let tasks = [];
  let retryError = "";
  let pollingTimer = null;
  let pageActive = true;

  function escapeHtml(value) {
    return String(value || "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#039;");
  }

  function taskTitle(task) {
    if (task.source_type === "local_audio") return task.display?.title || "本地音频笔记";
    const source = task.source || {};
    const display = task.display || {};
    const course = display.course_name || source.course_name || `课程 ${source.course_id || ""}`;
    const subject = task.task_type === "course_review" ? "复习提纲"
      : display.lecture_name || source.lecture_name || `课次 ${source.lecture_id || ""}`;
    return `${course} · ${subject}`;
  }

  function taskActions(task) {
    const note = task.note_status === "active" && task.current_note_id
      ? `<a class="task-result" href="/notes/${encodeURIComponent(task.current_note_id)}">查看笔记</a>`
      : task.note_status === "deleted" ? '<span class="muted">笔记已删除</span>' : "";
    const result = task.status === "completed"
      ? note : "";
    const retry = ["failed", "interrupted"].includes(task.status)
      ? `<button class="task-retry" type="button" data-task-retry="${escapeHtml(task.id)}">重试</button>` : "";
    const remove = TERMINAL.has(task.status)
      ? `<button class="task-remove" type="button" data-task-remove="${escapeHtml(task.id)}">移除</button>` : "";
    return [result, retry, remove].filter(Boolean).join(" ");
  }

  function retryAttempt(waiting) {
    const count = Number(waiting?.retry_count);
    const limit = Number(waiting?.retry_limit);
    if (!Number.isInteger(count) || !Number.isInteger(limit) || count < 1 || limit < count) return "";
    return `第 ${count}/${limit} 次`;
  }

  function waitingRetryCountdown(task) {
    // task_center.js is loaded on every page without look_lecture_presentation.js,
    // so it keeps its own copy of the same wording.
    const waiting = task.status === "waiting_retry" && task.waiting_retry && typeof task.waiting_retry === "object"
      ? task.waiting_retry : null;
    const nextAt = Number(waiting?.next_at);
    if (!waiting || !Number.isFinite(nextAt)) return "";
    const seconds = Math.max(0, Math.ceil(nextAt - Date.now() / 1000));
    return [retryAttempt(waiting), `${seconds} 秒后自动重试`].filter(Boolean).join(" · ");
  }

  function renderTaskItems(tasks) {
    return tasks.map((task) => {
      const source = task.source || {};
      const progress = task.progress || {};
      const link = task.source_type === "local_audio" ? "/" : source.course_id ? `/look/courses/${encodeURIComponent(source.course_id)}` : "/look";
      const completedReview = task.task_type === "course_review" && task.status === "completed";
      const label = completedReview && progress.detail
        ? (/^已完成/.test(progress.detail) ? progress.detail : `已完成 · ${progress.detail}`)
        : labels[task.status] || task.status;
      const stage = task.status === "completed" ? "" : task.status === "waiting_retry" ? ""
        : reviewStages[task.stage]
        || (task.status === "failed" ? failureStages[task.stage] || "" : progress.message || task.stage || "");
      const detail = completedReview ? "" : task.task_type === "course_review" ? [task.error?.message, progress.detail].filter(Boolean).join(" · ")
        : task.status === "completed" ? "" : task.status === "failed"
        ? task.error?.message || progress.detail || (progress.message !== label ? progress.message : "")
        : task.status === "waiting_retry"
        ? [progress.detail, progress.message && progress.message !== label ? progress.message : "", waitingRetryCountdown(task)].filter(Boolean).join(" · ")
        : progress.detail;
      return `<article class="task-center-item">
        <a href="${link}"><strong>${escapeHtml(taskTitle(task))}</strong></a>
        <div class="task-center-status-row">
          <span>${escapeHtml([label, stage].filter(Boolean).join(" · "))}</span>
          <div class="task-center-actions">${taskActions(task)}</div>
        </div>
        ${detail ? `<small>${escapeHtml(detail)}</small>` : ""}
      </article>`;
    }).join("");
  }

  function render(tasks) {
    const notice = retryError ? `<p role="alert" class="muted">${escapeHtml(retryError)}</p>` : "";
    center.hidden = false;
    const finished = tasks.filter((task) => TERMINAL.has(task.status));
    const clear = finished.some((task) => ["completed", "cancelled"].includes(task.status))
      ? '<button class="task-clear-finished" type="button" data-task-clear>清除已结束任务</button>' : "";
    if (headerActions) headerActions.innerHTML = clear;
    if (!tasks.length) {
      list.innerHTML = `${notice}<p class="muted">暂无后台任务。</p>`;
      return;
    }
    list.innerHTML = notice + renderTaskItems(tasks);
  }

  function syncPolling() {
    const shouldPoll = pageActive && document.visibilityState === "visible" && !authFailed && tasks.some((task) => ACTIVE.has(task.status));
    if (shouldPoll && !pollingTimer) pollingTimer = window.setInterval(load, 2000);
    else if (!shouldPoll && pollingTimer) {
      window.clearInterval(pollingTimer);
      pollingTimer = null;
    }
  }

  function load() {
    if (authFailed) return Promise.resolve(tasks);
    if (inFlight) return inFlight;
    inFlight = (async () => {
      try {
        const response = await fetch("/api/tasks");
        if (response.status === 401 || response.status === 403) {
          authFailed = true;
          return tasks;
        }
        if (response.ok) {
          const body = await response.json();
          if (body.success) {
            tasks = body.data?.tasks || [];
            render(tasks);
            window.dispatchEvent(new CustomEvent("task-center:updated", { detail: tasks }));
          }
        }
      } catch (_error) {
        // Keep the last snapshot and polling state on temporary server failures.
      } finally {
        inFlight = null;
        syncPolling();
      }
      return tasks;
    })();
    return inFlight;
  }

  toggle.addEventListener("click", (event) => {
    event.stopPropagation();
    panel.hidden = !panel.hidden;
    toggle.setAttribute("aria-expanded", String(!panel.hidden));
    if (!panel.hidden) {
      window.closeAccountMenus?.();
      load();
    }
  });
  panel.addEventListener("click", async (event) => {
    event.stopPropagation();
    const button = event.target.closest("[data-task-retry], [data-task-remove], [data-task-clear]");
    if (!button) return;
    button.disabled = true;
    try {
      const path = button.dataset.taskRetry ? `/api/tasks/${encodeURIComponent(button.dataset.taskRetry)}/retry`
        : button.dataset.taskRemove ? `/api/tasks/${encodeURIComponent(button.dataset.taskRemove)}` : "/api/tasks";
      const response = await fetch(path, { method: button.dataset.taskRetry ? "POST" : "DELETE" });
      const body = await response.json();
      retryError = button.dataset.taskRetry && (!response.ok || !body.success)
        ? body.message || "任务重试失败，请稍后重试。" : "";
      await load();
    } catch (_error) {
      retryError = "任务请求失败，请检查网络和任务状态。";
      render(tasks);
    } finally {
      button.disabled = false;
    }
  });
  document.addEventListener("click", () => {
    panel.hidden = true;
    toggle.setAttribute("aria-expanded", "false");
  });
  document.addEventListener("visibilitychange", () => {
    syncPolling();
    if (document.visibilityState === "visible") load();
  });
  window.addEventListener("pagehide", () => {
    pageActive = false;
    syncPolling();
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      pageActive = true;
      load();
    }
  });
  // Course pages share the initial request and the active-task poller.
  window.TaskCenter = { refresh: load, ready: load() };
}());
