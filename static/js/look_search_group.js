(function () {
  const groupKey = document.body.dataset.groupKey;
  if (!groupKey) return;

  const filters = {
    title: document.body.dataset.title || "",
    teacher: document.body.dataset.teacher || "",
    term: document.body.dataset.term || "",
    snapshot: document.body.dataset.snapshot || "",
  };
  const searchPage = document.body.dataset.searchPage || "";
  // Search-sourced replays stay behind LOOK_SEARCH_REPLAY_ENABLED; the catalog
  // then shows status without offering a dead link.
  const replayEnabled = document.body.dataset.replayEnabled === "true";
  const presentation = globalThis.LookLecturePresentation;
  const groupName = document.querySelector("#lookGroupName");
  const groupMeta = document.querySelector("#lookGroupMeta");
  const state = document.querySelector("#lookGroupState");
  const classes = document.querySelector("#lookGroupClasses");
  const refreshButton = document.querySelector("#lookGroupRefresh");
  const moreButton = document.querySelector("#lookGroupMore");
  // The page's back link already carries the submitted filters and page, so a
  // state that ends this catalog returns to the same search instead of a blank one.
  const backHref = document.querySelector(".look-course-back")?.href || "/look";
  let loaded = [];
  let loading = false;
  // The snapshot is account-scoped. Pin the class links and replay requests to
  // the account that produced this group so a switch in another tab cannot
  // change the context behind them.
  let accountId = "";
  // A missing, expired or foreign snapshot cannot be fixed from this page, so
  // the catalog becomes read-only until the user starts a new search.
  let terminal = false;

  async function request(path) {
    const response = await fetch(path);
    const body = await response.json();
    if (!response.ok || !body.success) {
      const error = new Error(body.message || "请求失败");
      error.data = body.data;
      throw error;
    }
    return body.data;
  }

  function setState(message, type) {
    state.textContent = message;
    state.className = `message ${type || "info"}`;
    state.hidden = !message;
  }

  function requiresAccountManagement(error) {
    return ["no_bound_account", "no_active_account", "reauth_required", "LOOK_AUTH_REQUIRED"].includes(error.data?.code);
  }

  function filterQuery(extra) {
    const params = new URLSearchParams({ title: filters.title, term: filters.term });
    if (filters.teacher) params.set("teacher", filters.teacher);
    // The snapshot is the search this link belongs to; the API reads its class
    // list from it instead of re-deriving one from a new search.
    if (filters.snapshot) params.set("snapshot", filters.snapshot);
    Object.entries(extra || {}).forEach(([key, value]) => params.set(key, value));
    return params.toString();
  }

  function replayHref(classId, lectureId) {
    const extra = { group: groupKey };
    if (filters.snapshot) extra.snapshot = filters.snapshot;
    if (searchPage) extra.page = searchPage;
    if (accountId) extra.account = accountId;
    return `/look/search/courses/${encodeURIComponent(classId)}/lectures/${encodeURIComponent(lectureId)}/replay`
      + `?${filterQuery(extra)}`;
  }

  function lectureRow(classId, lecture) {
    const row = document.createElement("article");
    row.className = "look-course-row look-search-lecture";
    const title = document.createElement("h4");
    const date = lecture.date || lecture.sequence_label || "课次";
    title.textContent = lecture.period_label ? `${date} · 第 ${lecture.period_label} 节` : date;
    const status = document.createElement("p");
    status.className = "muted";
    // Pending or unconfirmed playback states must not read as "no replay".
    status.textContent = presentation.replayStatusLabel(lecture);
    row.append(title, status);
    if (lecture.has_replay && replayEnabled) {
      const link = document.createElement("a");
      link.className = "button primary";
      link.href = replayHref(classId, lecture.id);
      link.textContent = "观看回放";
      row.append(link);
    } else if (lecture.has_replay) {
      const blocked = document.createElement("p");
      blocked.className = "muted";
      blocked.textContent = "搜索回放待授权开放，可到 Look 官网观看。";
      row.append(blocked);
    }
    return row;
  }

  function classSection(item) {
    const section = document.createElement("section");
    section.className = "look-class-group";
    const heading = document.createElement("a");
    heading.className = "look-class-group-title";
    // Look's course detail exposes the human class code (for example 01008);
    // the search snapshot only has the numeric course id. Show both when the
    // detail read succeeded so the class can be matched to Look's own pages.
    const classLabel = item.code ? `${item.code}（ID ${item.id}）` : item.id;
    const accountQuery = accountId ? `?account=${encodeURIComponent(accountId)}` : "";
    heading.href = `/look/courses/${encodeURIComponent(item.id)}${accountQuery}`;
    heading.title = "进入教学班课次、笔记和处理";
    heading.textContent = item.class_name
      ? `教学班 ${classLabel} · ${item.class_name}`
      : `教学班 ${classLabel}`;
    section.append(heading);
    if (item.error) {
      const failure = document.createElement("p");
      failure.className = "message error";
      failure.textContent = `${item.error}（可点「刷新课次」重试）`;
      section.append(failure);
      return section;
    }
    if (!item.lectures.length) {
      const empty = document.createElement("p");
      empty.className = "muted";
      empty.textContent = "该教学班没有可见课次。";
      section.append(empty);
      return section;
    }
    item.lectures.forEach((lecture) => section.append(lectureRow(item.id, lecture)));
    return section;
  }

  function renderClasses(items) {
    classes.replaceChildren();
    if (!items.length) {
      const empty = document.createElement("p");
      empty.className = "muted";
      empty.textContent = "该课程当前没有可读取的教学班。";
      classes.append(empty);
      return;
    }
    const semesters = new Map();
    items.forEach((item) => {
      const semester = item.semester || {};
      const semesterKey = semester.id || "";
      if (!semesters.has(semesterKey)) {
        semesters.set(semesterKey, { label: semester.label || "学期未提供", items: [] });
      }
      semesters.get(semesterKey).items.push(item);
    });
    semesters.forEach((semester) => {
      const section = document.createElement("section");
      section.className = "look-semester-group";
      const heading = document.createElement("h3");
      heading.textContent = presentation.formatSemester(semester);
      section.append(heading);
      semester.items.forEach((item) => section.append(classSection(item)));
      classes.append(section);
    });
  }

  function showAccountState(message) {
    state.replaceChildren();
    state.className = "message error";
    const description = document.createElement("p");
    description.textContent = message;
    const accounts = document.createElement("a");
    accounts.className = "button";
    accounts.href = "/settings/tongji-accounts";
    accounts.textContent = "前往同济账号管理";
    const retry = document.createElement("a");
    retry.className = "button";
    retry.href = backHref;
    retry.textContent = "返回重新搜索";
    state.append(description, accounts, retry);
    state.hidden = false;
  }

  function showResearchState(message) {
    // A link from another account or a group that no longer exists cannot be
    // fixed by refreshing this page, so the loaded classes are cleared and only
    // a new search remains.
    terminal = true;
    loaded = [];
    classes.replaceChildren();
    moreButton.hidden = true;
    moreButton.disabled = true;
    state.replaceChildren();
    state.className = "message error";
    const description = document.createElement("p");
    description.textContent = message;
    const retry = document.createElement("a");
    retry.className = "button";
    retry.href = backHref;
    retry.textContent = "返回重新搜索";
    state.append(description, retry);
    state.hidden = false;
  }

  async function load(offset = 0) {
    if (terminal || loading) return;
    loading = true;
    refreshButton.disabled = true;
    moreButton.disabled = true;
    if (!offset) {
      loaded = [];
      classes.replaceChildren();
      moreButton.hidden = true;
      setState("正在读取课次…", "info");
    } else {
      setState("正在加载更多教学班…", "info");
    }
    try {
      const extra = offset ? { offset: String(offset) } : {};
      const data = await request(
        `/api/look/search/groups/${encodeURIComponent(groupKey)}?${filterQuery(extra)}`,
      );
      groupName.textContent = data.group.name || "课程课次";
      if (data.account_id) accountId = data.account_id;
      const received = data.classes || [];
      loaded = loaded.concat(received);
      const meta = [data.group.teacher || "教师未提供", `${data.group.class_count} 个教学班`];
      if (data.truncated) meta.push("搜索结果不完整，仅按已读页归组");
      if (data.has_more) meta.push(`已显示 ${loaded.length} / ${data.class_total} 个教学班`);
      if (!replayEnabled) meta.push("搜索回放待授权开放");
      groupMeta.textContent = meta.join(" · ");
      renderClasses(loaded);
      moreButton.hidden = !data.has_more;
      if (offset && !received.length && data.has_more) {
        // The catalog read stopped before the next class, so the button stays and
        // says why instead of looking like the page simply ended.
        setState("本次没有读到新的教学班（读取超时或服务繁忙），可稍后继续加载。", "info");
      } else {
        setState("", "info");
      }
    } catch (error) {
      if (requiresAccountManagement(error)) showAccountState(error.message);
      else if (error.data?.code === "LOOK_GROUP_EXPIRED") showResearchState(error.message);
      else setState(`${error.message}（可点「刷新课次」重试）`, "error");
    } finally {
      loading = false;
      refreshButton.disabled = terminal;
      moreButton.disabled = terminal;
    }
  }

  refreshButton.addEventListener("click", () => load(0));
  moreButton.addEventListener("click", () => load(loaded.length));
  load(0);
}());
