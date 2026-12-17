const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const root = path.join(__dirname, "..");
const source = fs.readFileSync(path.join(root, "static/js/note_detail.js"), "utf8");
const courseSource = fs.readFileSync(path.join(root, "static/js/look_course.js"), "utf8");
const listSource = fs.readFileSync(path.join(root, "static/js/main.js"), "utf8");
const listTemplate = fs.readFileSync(path.join(root, "templates/notes.html"), "utf8");

function detailLinks(query, note) {
  const elements = new Map([["#lookReturnLink", { href: "/notes" }]]);
  const context = {
    window: { location: { search: query } },
    URLSearchParams,
    noteId: "note / 1",
    look: { hidden: true },
    document: { querySelector(selector) {
      if (!elements.has(selector)) elements.set(selector, { hidden: true, addEventListener() {} });
      return elements.get(selector);
    } },
    appendClassAnalysis() {}, appendNotifications() {}, renderMarkdown() {}, renderSlides() {},
  };
  const functions = source.slice(source.indexOf("  function renderManual"), source.indexOf("  request(`/api/notes/"));
  vm.runInNewContext(`const fromCourse = new URLSearchParams(window.location.search).get("from") === "course"; ${functions}; renderLook(note);`, { ...context, note });
  return elements;
}

test("course entry returns to the note's own course and preserves origin for edit", () => {
  const links = detailLinks("?from=course", { source: { course_id: "course / 2" }, title: "Lecture" });
  assert.equal(links.get("#lookReturnLink").href, "/look/courses/course%20%2F%202");
  assert.equal(links.get("#lookEditLink").href, "/edit?id=note%20%2F%201&from=course");
  assert.match(courseSource, /view\.href = `\/notes\/\$\{encodeURIComponent\(noteId\)\}\?from=course`/);
});

test("list or unknown origin defaults to notes even for a course note", () => {
  for (const query of ["", "?from=notes", "?from=unknown"]) {
    const links = detailLinks(query, { source: { course_id: "course-2" } });
    assert.equal(links.get("#lookReturnLink").href, "/notes");
    assert.equal(links.get("#lookEditLink").href, "/edit?id=note%20%2F%201");
  }
});

test("list card has no old export entry", () => {
  assert.doesNotMatch(listSource.slice(listSource.indexOf("function renderNotes("), listSource.indexOf("async function loadNotes(")), /export-menu|export-format/);
  assert.doesNotMatch(listTemplate, /exportDetailButton|detailExportMenu/);
});
