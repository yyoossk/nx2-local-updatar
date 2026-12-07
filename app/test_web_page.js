/* Browser-side tests for the NX2LocalUpdatar web page (node + jsdom).
 *
 * Usage:
 *   .venv/bin/python -c "import sys; sys.path.insert(0,'app'); import importlib.util; \
 *     s=importlib.util.spec_from_file_location('m','app/main.py'); m=importlib.util.module_from_spec(s); \
 *     s.loader.exec_module(m); open('build/page.html','wb').write(m.render_page(m.WebApp()))"
 *   NODE_PATH=build/webtest/node_modules node app/test_web_page.js build/page.html
 *
 * fetch / EventSource are stubbed in beforeParse (the CivInstaller
 * verify pattern). Checks: key functions exist on window, every page-*
 * div is a direct child of BODY, page switching really changes the
 * effective visibility (no display:none ancestor), language switching
 * works, and t(key) returns sentences rather than key names.
 */
"use strict";
const fs = require("fs");
const { JSDOM } = require("jsdom");

const htmlPath = process.argv[2] || "build/page.html";
const html = fs.readFileSync(htmlPath, "utf-8");

let failures = 0;
function check(cond, label) {
  console.log((cond ? "[PASS] " : "[FAIL] ") + label);
  if (!cond) { failures++; }
}

const stateStub = {
  lang: "ja",
  values: { keys: "", nx1: "", nx2: "", bin: "", nickname: "PCUpdater", carrier_folder: "" },
  channel: "auto",
  ports: ["COM3"], selected_port: "COM3",
  status: "STATUS-TEXT", results: { "1": "R1", "2": "R2", "3": "R3" },
  carrier: "CARRIER-TEXT", log: ["boot line 1"],
  pokeldn: "POKELDN-TEXT", version: "0",
  update: {
    tag: "20261208-0330",
    html_url: "https://example.invalid/releases/20261208-0330",
    text: "UPDATE-TEXT", can_update: false,
  },
};

const dom = new JSDOM(html, {
  url: "http://127.0.0.1:47931/",
  runScripts: "dangerously",
  beforeParse(window) {
    window.fetch = (url, _opts) => Promise.resolve({
      json: () => Promise.resolve(
        String(url).includes("/api/ports") ? { ports: ["COM3"], selected: "COM3" } : stateStub),
    });
    window.EventSource = class {
      constructor(_url) {}
      addEventListener() {}
      close() {}
    };
  },
});
const { window } = dom;
const { document } = window;

function effectivelyVisible(elm) {
  let e = elm;
  while (e && e !== document.documentElement) {
    if (window.getComputedStyle(e).display === "none") { return false; }
    e = e.parentElement;
  }
  return true;
}

window.addEventListener("load", () => {
  setTimeout(() => {
    // ---- key functions exist on window ----
    for (const fn of ["t", "applyLang", "showPage", "nextPage", "prevPage",
                      "copyLog", "appendLog", "fillPorts", "fillState", "showUpdate", "init"]) {
      check(typeof window[fn] === "function", `window.${fn} is a function`);
    }

    // ---- page structure: page-* divs are direct children of BODY ----
    const pages = [1, 2, 3, 4].map((n) => document.getElementById("page-" + n));
    check(pages.every((p) => p !== null), "all four page-* divs exist");
    check(pages.every((p) => p.parentNode === document.body),
      "every page-* div's parent is BODY");

    // ---- initial visibility ----
    check(effectivelyVisible(pages[0]), "page-1 visible at start");
    check(!effectivelyVisible(pages[1]) && !effectivelyVisible(pages[3]),
      "page-2 and page-4 hidden at start");
    check(document.getElementById("pageind").textContent === "1 / 4",
      "page indicator shows 1 / 4");

    // ---- page switching really switches ----
    window.nextPage();
    check(!effectivelyVisible(pages[0]) && effectivelyVisible(pages[1]),
      "nextPage() shows page-2 only");
    check(document.getElementById("pageind").textContent === "2 / 4",
      "page indicator shows 2 / 4");
    window.showPage(3);
    check(effectivelyVisible(pages[3]) && !effectivelyVisible(pages[2]),
      "showPage(3) shows page-4 only");
    check(document.getElementById("next").disabled === true, "next disabled on last page");
    window.prevPage();
    check(effectivelyVisible(pages[2]), "prevPage() shows page-3");
    check(document.getElementById("prev").disabled === false, "prev enabled on page-3");

    // ---- t() returns sentences, not key names ----
    const jaTitle = window.I18N.ja.step1_title;
    check(window.t("step1_title") === jaTitle && jaTitle !== "step1_title",
      "t('step1_title') returns the Japanese sentence");
    check(window.t("page_indicator", { cur: 2, total: 4 }) === "2 / 4",
      "t() substitutes placeholders");

    // ---- language switching ----
    window.applyLang("en");
    const enTitle = document.querySelector('[data-i18n="step1_title"]').textContent;
    check(enTitle === window.I18N.en.step1_title && enTitle !== jaTitle,
      "applyLang('en') switches labels to English");
    check(document.title === window.I18N.en.app_title, "document title follows language");
    check(window.I18N.en.app_title.startsWith("NX2LocalUpdatar"),
      "app title carries the new name");
    const sel = document.getElementById("langsel");
    check(sel.options.length === 12, "language selector has 12 options");
    window.applyLang("ja");
    check(document.querySelector('[data-i18n="step1_title"]').textContent === jaTitle,
      "applyLang('ja') switches labels back");

    // ---- state fill from the stubbed API ----
    check(document.getElementById("result1").textContent === "R1",
      "state fills result 1");
    check(document.getElementById("status").textContent === "STATUS-TEXT",
      "state fills the delivery status");
    check(document.getElementById("carrier_result").textContent === "CARRIER-TEXT",
      "state fills the carrier summary");
    const portSel = document.getElementById("port");
    check(portSel.options.length === 1 && portSel.value === "COM3",
      "state fills the COM port list");

    // ---- guide links on page 4 ----
    const backupLink = document.getElementById("backuplink");
    check(backupLink !== null
      && backupLink.getAttribute("href") === "https://yyoossk.blogspot.com/2020/08/nspdb-installer.html"
      && backupLink.textContent === backupLink.getAttribute("href")
      && backupLink.getAttribute("target") === "_blank",
      "backup guide link shows its URL and opens in a new tab");
    const backupLabel = document.querySelector('[data-i18n="backup_link_label"]');
    check(backupLabel !== null && backupLabel.textContent === window.I18N.ja.backup_link_label
      && backupLabel.textContent !== "backup_link_label",
      "backup link label is translated");
    check(document.getElementById("log").textContent.includes("boot line 1"),
      "state fills the log");

    // ---- base library state, version corner, update banner ----
    check(document.getElementById("pokeldn_state").textContent === "POKELDN-TEXT",
      "state fills the pokeldn base-library line");
    check(document.getElementById("version").textContent === "0",
      "state fills the version corner");
    const bar = document.getElementById("updatebar");
    check(bar !== null && bar.style.display !== "none",
      "update banner is shown when a newer release exists");
    check(document.getElementById("updatetext").textContent === "UPDATE-TEXT",
      "update banner carries the server-rendered text");
    check(document.getElementById("updatebtn").style.display === "none",
      "source runs hide the update button");
    const ulink = document.getElementById("updatelink");
    check(ulink.style.display !== "none"
      && ulink.getAttribute("href") === "https://example.invalid/releases/20261208-0330",
      "source runs link the banner to the release page");
    window.showUpdate({ tag: "20261209-0000", html_url: "https://example.invalid/r2",
                        text: "UPDATE-2", can_update: true });
    check(document.getElementById("updatetext").textContent === "UPDATE-2"
      && document.getElementById("updatebtn").style.display !== "none"
      && ulink.style.display === "none",
      "exe runs show the update button instead of the link");
    window.showUpdate(null);
    check(bar.style.display === "none", "banner hides when no update is available");

    console.log();
    if (failures) {
      console.log(failures + " FAILURE(S)");
      process.exit(1);
    }
    console.log("ALL TESTS PASSED");
  }, 300);
});
