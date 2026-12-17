(function () {
  const ready = document.querySelector("#lookAccountReady");
  if (!ready) return;

  const currentAccount = document.querySelector("#lookCurrentAccount");
  const state = document.querySelector("#lookAccountState");
  const loadButton = document.querySelector("#lookLoadCourses");
  const coursesPanel = document.querySelector("#lookCoursesPanel");
  const courseListSection = document.querySelector("#lookCourseListSection");
  const courses = document.querySelector("#lookCourses");
  const semesterSelect = document.querySelector("#lookSemester");
  const followsPanel = document.querySelector("#lookFollowsPanel");
  const follows = document.querySelector("#lookFollows");
  const followsHeading = document.querySelector("#lookFollowsHeading");
  const followsState = document.querySelector("#lookFollowsState");
  const searchFollowState = document.querySelector("#lookSearchFollowState");

  const searchForm = document.querySelector("#lookSearch");
  const searchTitle = searchForm.elements.namedItem("title");
  const searchTeacher = searchForm.elements.namedItem("realname");
  const searchTerm = document.querySelector("#lookSearchTerm");
  const searchState = document.querySelector("#lookSearchState");
  const searchResults = document.querySelector("#lookSearchResults");
  const searchSummary = document.querySelector("#lookSearchSummary");
  const searchCount = document.querySelector("#lookSearchCount");
  const searchPager = document.querySelector("#lookSearchPager");
  const searchPrevious = document.querySelector("#lookSearchPrevious");
  const searchNext = document.querySelector("#lookSearchNext");
  const searchPageLabel = document.querySelector("#lookSearchPage");
  const searchOfficial = document.querySelector("#lookSearchOfficial");
  let searchGeneration = 0;
  let searchController = null;
  let searchQuery = null;
  let searchAccountId = null;
  let searchTermsLoading = false;
  let searchTermsGeneration = 0;
  let followList = null;
  const searchFollowButtons = new Map();

  // The submitted search has to outlive a trip into a teaching class. Keeping
  // the query and the shown page for this tab means coming back lands on the
  // same results instead of an empty form. Nothing is stored on the server and
  // the snapshot disappears with the tab, so it can never outlive the run.
  const searchStorageKey = "lookSearchSession";
  const searchRuntimeKey = "lookSearchRuntime";

  function searchStore() {
    try {
      return globalThis.sessionStorage || null;
    } catch (_error) {
      // A browser that refuses storage access only loses the restore.
      return null;
    }
  }

  function readSavedSearch() {
    const store = searchStore();
    if (!store) return null;
    try {
      const saved = JSON.parse(store.getItem(searchStorageKey) || "null");
      return saved && saved.query && Array.isArray(saved.page?.classes) ? saved : null;
    } catch (_error) {
      store.removeItem(searchStorageKey);
      return null;
    }
  }

  function writeSavedSearch(snapshot) {
    const store = searchStore();
    if (!store) return;
    try {
      store.setItem(searchStorageKey, JSON.stringify(snapshot));
    } catch (_error) {
      // A full quota only costs the restore, never the search itself.
    }
  }

  function forgetSavedSearch() {
    const store = searchStore();
    if (!store) return;
    try {
      store.removeItem(searchStorageKey);
    } catch (_error) {
      // The next successful search overwrites the snapshot anyway.
    }
  }

  function syncSearchRuntime() {
    // A restarted backend must not revive the previous run's search: the
    // snapshot belongs to one app run, not to the browser tab's lifetime. The
    // page carries the runtime id, so a stale snapshot is dropped on load.
    const store = searchStore();
    const runtime = document.body?.dataset?.lookRuntime || "";
    if (!store || !runtime) return;
    try {
      if (store.getItem(searchRuntimeKey) === runtime) return;
      store.removeItem(searchStorageKey);
      store.setItem(searchRuntimeKey, runtime);
    } catch (_error) {
      // Storage trouble only costs the restore, never the search.
    }
  }

  function forgetSearchUrl() {
    // A cleared search must not come back from the address bar on reload.
    const history = globalThis.history;
    if (typeof history?.replaceState !== "function") return;
    const params = new URLSearchParams(location.search);
    if (!params.has("title")) return;
    ["title", "teacher", "term", "page"].forEach((key) => params.delete(key));
    const query = params.toString();
    try {
      history.replaceState(
        null, "", `${location.pathname || ""}${query ? `?${query}` : ""}${location.hash || ""}`,
      );
    } catch (_error) {
      // A sandboxed document may refuse history writes; the snapshot is already gone.
    }
  }

  function currentScrollY() {
    const offset = Number(globalThis.scrollY);
    return Number.isFinite(offset) && offset > 0 ? offset : 0;
  }

  function rememberSearchScroll() {
    // Opening a class leaves the page immediately, so the offset is written
    // before the navigation instead of being lost with the document.
    const saved = readSavedSearch();
    if (!saved) return;
    saved.scrollY = currentScrollY();
    writeSavedSearch(saved);
  }

  function restoreSearchScroll(offset) {
    const target = Number(offset);
    if (!Number.isFinite(target) || target <= 0) return;
    const scroll = () => globalThis.scrollTo?.(0, target);
    if (typeof globalThis.requestAnimationFrame === "function") {
      // Let the restored rows lay out before jumping to the same row.
      globalThis.requestAnimationFrame(() => globalThis.requestAnimationFrame(scroll));
    } else {
      scroll();
    }
  }

  function saveShownSearch(query, data, notice) {
    writeSavedSearch({
      accountId: searchAccountId,
      query: { ...query },
      page: {
        classes: data.classes, page: data.page, per_page: data.per_page,
        total: data.total, truncated: Boolean(data.truncated), scanned_pages: data.scanned_pages,
      },
      notice,
      scrollY: currentScrollY(),
    });
  }

  async function request(path, options) {
    const response = await fetch(path, options);
    const body = await response.json();
    if (!response.ok || !body.success) {
      const error = new Error(body.message || "请求失败");
      error.data = body.data;
      throw error;
    }
    return body.data;
  }

  function showManagementState(message) {
    ready.hidden = true;
    coursesPanel.hidden = false;
    courseListSection.hidden = true;
    followList = null;
    updateFollowButtons();
    if (followsPanel) followsPanel.hidden = true;
    state.replaceChildren();
    const description = document.createElement("p");
    description.textContent = message;
    const link = document.createElement("a");
    link.className = "button primary";
    link.href = "/settings/tongji-accounts";
    link.textContent = "前往同济账号管理";
    state.append(description, link);
  }

  function requiresAccountManagement(error) {
    return ["no_bound_account", "no_active_account", "reauth_required", "LOOK_AUTH_REQUIRED"].includes(error.data?.code);
  }

  function renderCourses(items) {
    courses.replaceChildren();
    if (!items.length) {
      courses.textContent = "当前同济账号没有可访问的 Look 课程。";
      return;
    }
    items.forEach((course) => {
      const row = document.createElement("article");
      row.className = "look-course-row";
      const title = document.createElement("h3");
      title.textContent = course.name || "未命名课程";
      const teacher = document.createElement("p");
      teacher.className = "muted";
      teacher.textContent = course.teacher || "课程回放";
      const link = document.createElement("a");
      link.className = "button primary";
      link.href = `/look/courses/${encodeURIComponent(course.id)}`;
      link.textContent = "查看课程";
      row.append(title, teacher, link);
      courses.append(row);
    });
  }

  function renderFollows(list) {
    const items = list.courses || [];
    followsPanel.hidden = !items.length;
    followsHeading.textContent = `关注课程（${items.length}）`;
    follows.replaceChildren();
    list.buttons.clear();
    items.forEach((course) => {
      const term = shortSemesterLabel(course.semester);
      const row = teachingClassRow({
        id: course.course_id, name: course.course_name, teacher: course.teacher,
      }, list.accountId, `${term} · ${course.course_id}`, true);
      follows.append(row);
    });
  }

  function updateFollowButtons() {
    followList?.buttons.forEach((button, courseId) => {
      button.disabled = followList.pending.has(courseId);
    });
    searchFollowButtons.forEach(({ button, accountId }, courseId) => {
      const list = followList?.accountId === accountId ? followList : null;
      const followed = list?.courses?.some((course) => course.course_id === courseId);
      button.textContent = followed ? "取消关注" : "关注";
      button.disabled = !list?.courses || list.pending.has(courseId);
    });
  }

  function setFollowError(status, message = "") {
    status.textContent = message;
    status.hidden = !message;
  }

  async function loadFollows(accountId) {
    if (!followsPanel || !accountId || followList?.accountId === accountId) return;
    const list = { accountId, courses: null, pending: new Set(), buttons: new Map() };
    followList = list;
    renderFollows(list);
    updateFollowButtons();
    setFollowError(followsState);
    setFollowError(searchFollowState);
    try {
      const data = await request(`/api/look/follows?account_id=${encodeURIComponent(accountId)}`);
      if (followList !== list) return;
      list.courses = data.courses || [];
      renderFollows(list);
    } catch (error) {
      if (followList !== list) return;
      followList = null;
      setFollowError(searchFollowState, `无法读取关注课程：${error.message}`);
    }
    updateFollowButtons();
  }

  async function toggleFollow(courseId, accountId, button, fromFollows) {
    const list = followList;
    if (list?.accountId !== accountId || !list.courses || list.pending.has(courseId)) return;
    const status = fromFollows ? followsState : searchFollowState;
    const followed = list.courses.some((course) => course.course_id === courseId);
    setFollowError(status);
    list.pending.add(courseId);
    button.disabled = true;
    updateFollowButtons();
    try {
      if (followed) {
        await request(`/api/look/follows/${encodeURIComponent(courseId)}?account_id=${encodeURIComponent(accountId)}`,
          { method: "DELETE" });
        list.courses = list.courses.filter((course) => course.course_id !== courseId);
      } else {
        const data = await request("/api/look/follows", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ course_id: courseId, account_id: accountId }),
        });
        list.courses.unshift(data.course);
      }
      if (followList === list) renderFollows(list);
    } catch (error) {
      if (followList === list) setFollowError(status, error.message);
    } finally {
      list.pending.delete(courseId);
      button.disabled = false;
      updateFollowButtons();
    }
  }

  function renderSemesterOptions(data) {
    semesterSelect.replaceChildren(new Option("全部学期", ""));
    (data.semesters || []).forEach((semester) => {
      semesterSelect.append(new Option(semester.current ? `${semester.label}（当前）` : semester.label, semester.id));
    });
    semesterSelect.value = data.selected_semester || "";
    semesterSelect.disabled = !(data.semesters || []).length;
  }

  async function loadCourses(refresh) {
    loadButton.disabled = true;
    coursesPanel.hidden = false;
    courseListSection.hidden = false;
    courses.textContent = refresh ? "正在同步最新课程…" : "正在获取课程…";
    try {
      const path = refresh ? "/api/look/courses/refresh" : "/api/look/courses";
      const data = await request(path, refresh ? { method: "POST" } : undefined);
      renderSemesterOptions(data);
      renderCourses(data.courses);
      if (!refresh && data.cache?.stale) refreshCoursesSilently();
    } catch (error) {
      if (requiresAccountManagement(error)) showManagementState(error.message);
      else courses.textContent = error.message;
    } finally {
      loadButton.disabled = false;
    }
  }

  async function selectSemester() {
    const selection = semesterSelect.value;
    semesterSelect.disabled = true;
    try {
      const data = await request(`/api/look/courses?semester=${encodeURIComponent(selection)}`);
      await request("/api/look/courses/semester", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ semester: selection }),
      });
      renderSemesterOptions(data);
      renderCourses(data.courses);
    } catch (error) {
      courses.textContent = error.message;
      semesterSelect.disabled = false;
    }
  }

  async function refreshCoursesSilently() {
    try {
      const data = await request("/api/look/courses/refresh", { method: "POST" });
      renderSemesterOptions(data);
      renderCourses(data.courses);
    } catch (_error) {
      // Keep the rendered snapshot usable when Look is temporarily unavailable.
    }
  }

  async function loadActiveAccount() {
    try {
      const data = await request("/api/look/active-account");
      currentAccount.textContent = `当前同济账号：${data.account.username}`;
      ready.hidden = false;
      state.replaceChildren();
      if (!followList) loadFollows(data.account.id);
      await loadCourses(false);
    } catch (error) {
      showManagementState(error.message);
    }
  }

  function setSearchState(message, type) {
    searchState.textContent = message;
    searchState.className = `message ${type || "info"}`;
    searchState.hidden = !message;
  }

  function setSearchAuthState(message) {
    // Keep the feedback beside the search form and offer the same account entry
    // the account panel shows, so a re-auth request never leaves "正在搜索…".
    searchState.className = "message error";
    searchState.textContent = message;
    const link = document.createElement("a");
    link.className = "button";
    link.href = "/settings/tongji-accounts";
    link.textContent = "前往同济账号管理";
    searchState.append(link);
    searchState.hidden = false;
  }

  function resetSearchTerms() {
    // A failed account switch must not leave another account's term options.
    searchTerm.replaceChildren(new Option("请选择学期", ""));
    searchTerm.value = "";
    searchTerm.disabled = true;
  }

  function semesterLabel(semester) {
    // The shared presentation helper turns Look's term code into a readable
    // label; keep the raw label when that script is unavailable.
    const presentation = globalThis.LookLecturePresentation;
    const label = presentation?.formatSemester
      ? presentation.formatSemester(semester)
      : String(semester?.label || "").trim();
    return label || "学期未提供";
  }

  function shortSemesterLabel(semester) {
    return semesterLabel(semester).replace(/^(\d{4}) 年([春秋])季学期$/, "$1 $2季");
  }

  function updateOfficialSearchLink() {
    const query = new URLSearchParams({
      title: searchTitle.value.trim(), realname: searchTeacher.value.trim(),
      trans: "", page: "1", tenant_code: "222",
    });
    searchOfficial.href = `https://look.tongji.edu.cn/searchContent?${query.toString()}`;
  }

  function teachingClassRow(item, accountId, classLabel, fromFollows = false) {
    const row = document.createElement("article");
    row.className = fromFollows ? "look-course-row look-follow-row" : "look-course-row look-search-result";
    const title = document.createElement("h3");
    title.textContent = item.name || "未命名课程";
    if (item.class_name) {
      const className = document.createElement("small");
      className.className = "muted";
      className.textContent = item.class_name;
      title.append(className);
    }
    const teacher = document.createElement("p");
    teacher.className = "muted";
    const teacherName = item.teacher || "教师未提供";
    teacher.textContent = fromFollows ? teacherName : `${teacherName} · ${classLabel}`;
    row.append(title, teacher);
    if (fromFollows) {
      const semester = document.createElement("p");
      semester.className = "muted";
      semester.textContent = classLabel;
      row.append(semester);
    }
    const link = document.createElement("a");
    const query = accountId ? `?account=${encodeURIComponent(accountId)}` : "";
    link.className = "button primary";
    link.href = `/look/courses/${encodeURIComponent(item.id)}${query}`;
    link.textContent = "查看课次";
    const button = document.createElement("button");
    button.className = "button look-follow-button";
    button.type = "button";
    button.textContent = fromFollows ? "取消关注" : "关注";
    button.disabled = fromFollows ? followList.pending.has(item.id) : true;
    button.addEventListener("click", () => toggleFollow(item.id, accountId, button, fromFollows));
    if (fromFollows) followList.buttons.set(item.id, button);
    else searchFollowButtons.set(item.id, { button, accountId });
    const actions = document.createElement("div");
    actions.className = "card-actions";
    actions.append(link, button);
    row.append(actions);
    return row;
  }

  function renderSearchTerms(terms, submitted) {
    if (!terms || !terms.length) {
      searchTerm.replaceChildren(new Option("暂无可用学期", ""));
      searchTerm.value = "";
      searchTerm.disabled = true;
      return null;
    }
    const wanted = String(submitted || "");
    const valueOf = (term) => String(term.id);
    searchTerm.replaceChildren();
    terms.forEach((term) => {
      const option = new Option(semesterLabel(term), valueOf(term));
      option.label = shortSemesterLabel(term);
      searchTerm.append(option);
    });
    const kept = terms.some((term) => valueOf(term) === wanted);
    // Old group links and bookmarks carry the readable term code (for example
    // 20261) instead of the filter id. Match either form so they keep their
    // submitted page instead of looking like an unavailable semester.
    const byCode = terms.find((term) => String(term.code || term.label || "") === wanted);
    // A search always uses one semester. Restore the submitted term when it is
    // still offered; otherwise fall back to the newest option from the server.
    const selected = kept ? wanted : (byCode ? valueOf(byCode) : valueOf(terms[0]));
    searchTerm.value = selected;
    searchTerm.disabled = false;
    return { selected, kept: kept || Boolean(byCode) };
  }

  async function loadSearchTerms(wanted = "", initial = null) {
    const generation = searchGeneration;
    const requestId = ++searchTermsGeneration;
    searchTermsLoading = true;
    try {
      const data = initial || await request("/api/look/search/terms");
      // A late term response must not replace a newer account's options or
      // revive an error after another search has already started.
      if (requestId !== searchTermsGeneration || generation !== searchGeneration) return null;
      if (data.account_id) searchAccountId = data.account_id;
      loadFollows(searchAccountId);
      const selection = renderSearchTerms(data.terms, wanted);
      if (!selection) {
        setSearchState("当前同济 Look 账号没有可用的学期，暂时无法搜索课程。", "error");
      }
      return selection;
    } catch (error) {
      if (requestId !== searchTermsGeneration || generation !== searchGeneration) return null;
      if (requiresAccountManagement(error)) {
        setSearchAuthState(error.message);
        showManagementState(error.message);
      } else {
        setSearchState(error.message, "error");
      }
      resetSearchTerms();
      return null;
    } finally {
      // Only the newest term request owns the loading flag; an older request
      // must not clear it while its replacement is still in flight.
      if (requestId === searchTermsGeneration) searchTermsLoading = false;
    }
  }

  function renderSearchPager(data) {
    const perPage = Number(data.per_page) > 0 ? Number(data.per_page) : data.classes.length || 1;
    const total = Number.isFinite(data.total) ? data.total : data.classes.length;
    const pages = Math.max(1, Math.ceil(total / perPage));
    searchPager.hidden = pages <= 1;
    // One page lists teaching classes, not grouped courses.
    const suffix = data.truncated ? "（仅已读页）" : "";
    searchPageLabel.textContent = `第 ${data.page} / ${pages} 页 · 共 ${total} 个教学班${suffix}`;
    searchPrevious.disabled = data.page <= 1;
    searchNext.disabled = data.page >= pages;
    return pages;
  }

  function renderSearchPage(data) {
    searchFollowButtons.clear();
    searchResults.replaceChildren(...data.classes.map((item) => teachingClassRow(item, searchAccountId, item.id)));
    searchResults.hidden = false;
    const total = Number.isFinite(data.total) ? data.total : data.classes.length;
    searchCount.textContent = `搜索结果 · ${total} 个教学班${data.truncated ? "（仅已读页）" : ""}`;
    searchSummary.hidden = false;
    loadFollows(searchAccountId);
    updateFollowButtons();
    renderSearchPager(data);
  }

  function hideSearchRows() {
    searchResults.hidden = true;
    searchSummary.hidden = true;
    searchFollowButtons.clear();
  }

  function presentSearchResults(data, notice) {
    // A live response and a restored page share this rendering, so the same
    // results always read the same way. Returns the message for the list.
    const scanned = Number(data.scanned_pages) > 0 ? `前 ${data.scanned_pages} 页` : "部分页";
    if (!data.classes.length) {
      searchResults.replaceChildren();
      hideSearchRows();
      // A page beyond the result range can still leave the pager reachable
      // so the user can step back instead of being stranded.
      const pages = renderSearchPager(data);
      if (data.truncated) {
        // An incomplete scan must not be reported as "nothing matched".
        return {
          message: [notice, `匹配结果较多，已读取${scanned}但未读完；可缩小课程名、教师或学期范围，或继续翻页。`]
            .filter(Boolean).join(" "),
          type: "info",
        };
      }
      if (pages > 1) {
        return {
          message: [notice, data.page < pages
            ? "本页没有教学班，可继续翻页查看后续结果。"
            : "本页没有教学班，可返回上一页查看。"].filter(Boolean).join(" "),
          type: "info",
        };
      }
      searchPager.hidden = true;
      return {
        message: [notice, "没有找到匹配的教学班。可以换一个课程名，或调整教师和学期筛选。"]
          .filter(Boolean).join(" "),
        type: "info",
      };
    }
    renderSearchPage(data);
    return {
      message: [notice, data.truncated ? `匹配结果较多，已读取${scanned}；可缩小课程名、教师或学期范围。` : ""]
        .filter(Boolean).join(" "),
      type: "info",
    };
  }

  async function runSearch(page = 1, explicit = null) {
    const title = explicit ? explicit.title : searchTitle.value.trim();
    const teacher = explicit ? explicit.teacher : searchTeacher.value.trim();
    // A restored or retried search carries its own term; a fresh submit reads
    // the dropdown the user is looking at.
    const term = explicit && explicit.term !== undefined ? explicit.term : searchTerm.value;
    const notice = explicit?.notice || "";
    if (!title) {
      setSearchState("请输入课程名后再搜索。", "error");
      searchTitle.focus();
      return;
    }
    if (!term) {
      if (searchTermsLoading) {
        setSearchState("正在加载学期，请稍后再搜索。", "info");
        return;
      }
      // A failed initial term load leaves the selector disabled. Submitting is
      // the user's retry: read the account's options again instead of only
      // repeating "select a semester" with no way forward.
      const selection = await loadSearchTerms();
      if (!selection) return;
      runSearch(1, { title, teacher, term: selection.selected, notice });
      return;
    }
    // An automatic retry reuses the submitted query so a half-edited field
    // cannot change what the replacement request asks for.
    if (!explicit) {
      searchTitle.value = title;
      searchTeacher.value = teacher;
    }
    // A newer search must win even when an older response arrives later.
    searchController?.abort();
    const controller = new AbortController();
    searchController = controller;
    const generation = ++searchGeneration;
    searchQuery = { title, teacher, term, page };
    updateOfficialSearchLink();
    hideSearchRows();
    searchPager.hidden = true;
    setSearchState(page > 1 ? "正在加载更多结果…" : "正在搜索同济 Look…", "info");
    try {
      const params = new URLSearchParams({ title, page: String(page), term });
      if (teacher) params.set("teacher", teacher);
      const data = await request(`/api/look/search/courses?${params.toString()}`, {
        signal: controller.signal, cache: "no-store",
      });
      if (generation !== searchGeneration) return;
      // A response from a different account may have been requested with the
      // previous account's semester or page. Drop it, load that account's
      // semesters, and retry from the first page with its newest semester.
      const accountChanged = Boolean(data.account_id) && searchAccountId !== null
        && data.account_id !== searchAccountId;
      if (data.account_id) searchAccountId = data.account_id;
      if (accountChanged) {
        loadFollows(searchAccountId);
        const selection = await loadSearchTerms();
        if (generation !== searchGeneration) return;
        if (selection) {
          // Retry with the query that produced this response, not whatever the
          // user may have typed while the request was in flight.
          runSearch(1, {
            title: searchQuery.title, teacher: searchQuery.teacher, term: selection.selected, notice,
          });
        }
        return;
      }
      if (data.terms) {
        const selection = renderSearchTerms(data.terms, searchQuery.term);
        if (!selection) {
          setSearchState("当前同济 Look 账号没有可用的学期，暂时无法搜索课程。", "error");
          return;
        }
        if (!selection.kept) {
          // The rows above were fetched with a semester the account no longer
          // offers, so replace them with the newest available semester instead
          // of showing a list that contradicts the controls.
          runSearch(1, {
            title: searchQuery.title, teacher: searchQuery.teacher, term: selection.selected, notice,
          });
          return;
        }
      }
      const shown = presentSearchResults(data, notice);
      setSearchState(shown.message, shown.type);
      // Keep the page the user is looking at so returning from a class can
      // rebuild it without another Look request.
      saveShownSearch(searchQuery, data, notice);
    } catch (error) {
      if (generation !== searchGeneration || error.name === "AbortError") return;
      if (requiresAccountManagement(error)) {
        setSearchAuthState(error.message);
        resetSearchTerms();
        showManagementState(error.message);
      } else if (["LOOK_SEARCH_TERM_REQUIRED", "LOOK_SEARCH_TERM_INVALID"].includes(error.data?.code)) {
        // The term disappeared while the page was open. Reload the account's
        // options and retry once with the newest available term.
        const selection = await loadSearchTerms();
        if (generation !== searchGeneration) return;
        if (selection && selection.selected !== searchQuery.term) {
          runSearch(1, {
            title: searchQuery.title, teacher: searchQuery.teacher, term: selection.selected, notice,
          });
          return;
        }
        setSearchState(error.message, "error");
      } else setSearchState(error.message, "error");
    } finally {
      if (searchController === controller) searchController = null;
    }
  }

  // Paging and the semester filter continue the query behind the shown results,
  // so an unsubmitted edit in the fields cannot silently change the request.
  function runSearchPage(page) {
    runSearch(page, { title: searchQuery.title, teacher: searchQuery.teacher, term: searchQuery.term });
  }
  searchForm.addEventListener("submit", (event) => {
    event.preventDefault();
    runSearch(1);
  });
  searchTerm.addEventListener("change", () => {
    if (searchQuery) {
      runSearch(1, { title: searchQuery.title, teacher: searchQuery.teacher, term: searchTerm.value });
    }
  });
  searchPrevious.addEventListener("click", () => {
    if (searchQuery && Number(searchQuery.page) > 1) runSearchPage(Number(searchQuery.page) - 1);
  });
  searchNext.addEventListener("click", () => {
    if (searchQuery) runSearchPage(Number(searchQuery.page) + 1);
  });
  searchTitle.addEventListener("input", handleTitleInput);
  searchTeacher.addEventListener("input", updateOfficialSearchLink);

  async function restoreSearchFromUrl(initialTerms) {
    // Returning from a course group (or refreshing) restores the submitted
    // search instead of dropping the user back to an empty form. Load the
    // account's semesters first: every search now uses exactly one of them.
    const params = new URLSearchParams(location.search);
    const title = (params.get("title") || "").trim();
    const teacher = (params.get("teacher") || "").trim();
    const term = (params.get("term") || "").trim();
    const page = Math.max(1, Number.parseInt(params.get("page") || "1", 10) || 1);
    const selection = await loadSearchTerms(term, initialTerms);
    if (!title || !selection) return;
    searchTitle.value = title;
    searchTeacher.value = teacher;
    updateOfficialSearchLink();
    // A replaced semester is a new search: its old page number may not exist.
    // Tell the user why the result moved back to the first page.
    const replacedTerm = Boolean(term) && !selection.kept;
    runSearch(replacedTerm ? 1 : page, {
      title, teacher, term: selection.selected,
      notice: replacedTerm ? "原学期已不可用，已改为最新学期并从第 1 页搜索。" : "",
    });
  }

  function dropShownSearch() {
    // The query, the rows and the pager describe one search; none of them may
    // survive alone, or the page would show results no search asked for.
    searchQuery = null;
    searchResults.replaceChildren();
    hideSearchRows();
    searchPager.hidden = true;
    searchPageLabel.textContent = "";
  }

  function forgetShownSearch() {
    // Deleting the course name resets the search:
    // stop a request in flight, empty the list, and drop both the snapshot and
    // the URL query so returning or reloading cannot revive the search.
    searchController?.abort();
    searchController = null;
    searchGeneration += 1;
    dropShownSearch();
    setSearchState("", "info");
    forgetSavedSearch();
    forgetSearchUrl();
  }

  function handleTitleInput() {
    updateOfficialSearchLink();
    // An emptied course name is an explicit reset; keeping the previous rows
    // would contradict the empty form the user now sees.
    if (searchTitle.value.trim()) return;
    if (!searchQuery && searchResults.hidden) return;
    forgetShownSearch();
  }

  function fillSearchFields(query) {
    searchTitle.value = query.title;
    searchTeacher.value = query.teacher;
    updateOfficialSearchLink();
  }

  function showSavedSearch(saved) {
    searchQuery = { ...saved.query };
    // The semester response already named the account these rows belong to.
    fillSearchFields(saved.query);
    const shown = presentSearchResults(saved.page, saved.notice);
    setSearchState(shown.message, shown.type);
    restoreSearchScroll(saved.scrollY);
  }

  async function restoreSearch() {
    // A linked or bookmarked URL names the search the user asked for, so it wins
    // over the tab's snapshot. Otherwise the last shown search comes back.
    const params = new URLSearchParams(location.search);
    const initialTerms = JSON.parse(document.querySelector("#lookInitialSearchTerms")?.textContent || "null");
    if ((params.get("title") || "").trim()) {
      await restoreSearchFromUrl(initialTerms);
      return;
    }
    const saved = readSavedSearch();
    // The page bootstrap or the terms endpoint identifies the active account
    // before restoring any search rows.
    const selection = await loadSearchTerms(saved ? saved.query.term : "", initialTerms);
    if (!saved || !selection) return;
    const accountChanged = Boolean(saved.accountId) && Boolean(searchAccountId)
      && saved.accountId !== searchAccountId;
    if (accountChanged) {
      // Another account's results must never be shown under this one. The typed
      // query stays so it can be searched again here.
      forgetSavedSearch();
      fillSearchFields(saved.query);
      dropShownSearch();
      setSearchState("当前同济 Look 账号已切换，已清空上次的搜索结果。", "info");
      return;
    }
    if (!selection.kept) {
      // The rows belong to a semester this account no longer offers, so search
      // again from the first page instead of showing them under a new filter.
      forgetSavedSearch();
      fillSearchFields(saved.query);
      runSearch(1, {
        title: saved.query.title, teacher: saved.query.teacher, term: selection.selected,
        notice: "原学期已不可用，已改为最新学期并从第 1 页搜索。",
      });
      return;
    }
    showSavedSearch(saved);
  }

  loadButton.addEventListener("click", () => loadCourses(true));
  semesterSelect.addEventListener("change", selectSemester);
  // Opening a class navigates away at once, so the scroll offset is saved on the
  // click itself and again when the tab is hidden.
  searchResults.addEventListener("click", rememberSearchScroll);
  globalThis.addEventListener?.("pagehide", rememberSearchScroll);
  updateOfficialSearchLink();
  loadActiveAccount();
  // Drop a snapshot written by a previous backend run before restoring.
  syncSearchRuntime();
  restoreSearch();
}());
