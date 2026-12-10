"use strict";
const $ = (id) => document.getElementById(id);
let current = null;          // selected profile name
let lastInput = null;
let previewUrl = null;

async function api(path, options = {}) {
  const res = await fetch(path, options);
  if (!res.ok) {
    let message = `Request failed (${res.status})`;
    try { message = (await res.json()).error || message; } catch (_) { /* not JSON */ }
    throw new Error(message);
  }
  return res;
}
const getJSON = async (path, options) => (await api(path, options)).json();

function status(el, text, isError = false) {
  el.textContent = text;
  el.classList.toggle("error", isError);
}

async function busy(button, label, fn) {
  const old = button.textContent;
  button.disabled = true;
  button.textContent = label;
  try { await fn(); } finally { button.disabled = false; button.textContent = old; }
}

/* ---------- profiles ---------- */
async function loadProfiles(select) {
  const list = await getJSON("/api/profiles");
  const sel = $("profile-select");
  sel.replaceChildren(...list.map((p) => new Option(`${p.name} (${p.chars} characters)`, p.name)));
  sel.hidden = list.length === 0;
  if (select && list.some((p) => p.name === select)) sel.value = select;
  current = list.length ? sel.value : null;
  await showProfile();
}

async function showProfile() {
  const has = current !== null;
  $("step-sample").hidden = !has;
  $("step-convert").hidden = !has;
  $("profile-delete").hidden = !has;
  if (!has) { status($("profile-status"), "Create a profile to begin."); return; }
  const p = await getJSON(`/api/profiles/${current}`);
  status($("profile-status"), p.glyphs
    ? `${p.glyphs} handwritten samples covering ${p.chars} different characters.`
    : "This profile is empty. Add your handwriting below.");
  $("missing").textContent = p.missing.length
    ? `Not yet written (kept typeset if they occur): ${p.missing.join(" ")}` : "";
  const grid = $("glyph-grid");
  const items = p.items.slice().sort((a, b) => a.char.localeCompare(b.char));
  grid.replaceChildren(...items.map((g) => {
    const tile = document.createElement("div");
    tile.className = "glyph";
    const ch = document.createElement("span");
    ch.className = "ch"; ch.textContent = g.char;
    const img = new Image();
    img.loading = "lazy"; img.alt = `handwritten ${g.char}`;
    img.src = `/api/profiles/${current}/glyphs/${g.id}.png`;
    const del = document.createElement("button");
    del.textContent = "✕"; del.title = "Remove this sample";
    del.setAttribute("aria-label", `Remove sample of ${g.char}`);
    del.onclick = async () => {
      await api(`/api/profiles/${current}/glyphs/${g.id}`, { method: "DELETE" });
      await loadProfiles(current);
    };
    tile.append(ch, img, del);
    return tile;
  }));
  $("convert").disabled = p.glyphs === 0;
}

$("profile-select").onchange = (e) => { current = e.target.value; showProfile(); };
$("profile-create").onclick = async () => {
  const name = $("profile-name").value.trim();
  try {
    await api("/api/profiles", { method: "POST", headers: { "Content-Type": "application/json" },
                                 body: JSON.stringify({ name }) });
    $("profile-name").value = "";
    await loadProfiles(name);
  } catch (err) { status($("profile-status"), err.message, true); }
};
$("profile-delete").onclick = async () => {
  if (!confirm(`Delete the profile "${current}" and all its handwriting samples?`)) return;
  await api(`/api/profiles/${current}`, { method: "DELETE" });
  await loadProfiles();
};

/* ---------- adding handwriting ---------- */
// Every file goes to the same place. The app works out what each image is: a page of
// the template is read at once; anything else is a page of ordinary handwriting, which
// is cut into pieces that are labelled here, one page at a time.
let queue = [];              // pages of ordinary handwriting still to label: {sample, file, pieces}
let labelled = 0;            // pages dealt with since the last upload

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
function listed(items, limit = 6) {
  const shown = items.slice(0, limit).join(", ");
  return items.length > limit ? `${shown} and ${items.length - limit} more` : shown;
}
function andList(items) {
  return items.length < 2 ? items.join("") : `${items.slice(0, -1).join(", ")} and ${items[items.length - 1]}`;
}

function reportLine(text, files, bad = false) {
  const li = document.createElement("li");
  li.textContent = text;
  li.classList.toggle("bad", bad);
  if (files && files.length) {
    const small = document.createElement("span");
    small.className = "files";
    small.textContent = listed(files);
    li.append(small);
  }
  return li;
}

function showReport(results) {
  const lines = [];
  const template = results.filter((r) => r.kind === "template");
  if (template.length) {
    const pages = [...new Set(template.map((r) => r.page))].sort((a, b) => a - b);
    const added = template.reduce((n, r) => n + r.added, 0);
    const found = template.reduce((n, r) => n + r.found, 0);
    const which = `Template ${pages.length === 1 ? "page" : "pages"} ${andList(pages)}`;
    if (!found) lines.push(reportLine(`${which}: nothing is written in the boxes yet.`, null, true));
    else if (!added) lines.push(reportLine(`${which}: these pictures were added before, so nothing changed.`));
    else lines.push(reportLine(`${which} read: ${plural(added, "character", "characters")} added to the profile.`));
  }
  const pages = results.filter((r) => r.kind === "freeform");
  if (pages.length) {
    lines.push(reportLine(
      `${plural(pages.length, "picture is a page", "pictures are pages")} of ordinary writing, not the template. ` +
      `Tell the app what the characters are, below${pages.length > 1 ? ", one page at a time" : ""}.` +
      (pages.length > 2 ? " You need not do them all: what you have added is kept when you stop." : "") +
      (!template.length && pages.length > 2
        ? " That is a lot of typing for many pages: filling in the template (the first box above) is much quicker." : "")));
  }
  const typeset = results.filter((r) => r.kind === "typeset");
  if (typeset.length) {
    const whole = typeset.every((r) => r.whole);
    lines.push(reportLine(
      (whole ? `${plural(typeset.length, "file is a printed (typeset) document", "files are printed (typeset) documents")}`
             : `${plural(typeset.length, "page is", "pages are")} printed (typeset) text`) +
      ", not handwriting, so the app cannot learn your handwriting from " + (typeset.length > 1 ? "them" : "it") +
      ". The document you want in your handwriting goes in step 3, further down. Here, the app needs pages you wrote by hand.",
      typeset.map((r) => r.file), true));
  }
  const grouped = new Map();          // one line per distinct problem, not one per file
  for (const r of results) {
    if (r.kind !== "unreadable" && r.kind !== "error") continue;
    const key = `${r.kind}|${r.message}`;
    if (!grouped.has(key)) grouped.set(key, { kind: r.kind, message: r.message, files: [] });
    grouped.get(key).files.push(r.file);
  }
  for (const g of grouped.values()) {
    const n = g.files.length;
    const lead = g.kind === "unreadable"
      ? `${plural(n, "picture shows", "pictures show")} the template but could not be read. `
      : `${plural(n, "file", "files")} could not be used. `;
    lines.push(reportLine(lead + g.message, g.files, true));
  }
  if (unread.length) {
    // The app can be wrong about what a picture shows; the user knows.
    const li = document.createElement("li");
    const button = document.createElement("button");
    button.className = "secondary";
    button.textContent = unread.length > 1 ? "These are not the template: they are pages of my own writing"
                                           : "This is not the template: it is a page of my own writing";
    button.onclick = (e) => busy(e.target, "Reading…", () => addFiles(unread, true));
    li.append(button);
    lines.push(li);
  }
  for (const r of results) if (r.kind === "note") lines.push(reportLine(r.message));
  $("upload-report").replaceChildren(...lines);
  $("upload-report").hidden = lines.length === 0;
}

let unread = [];             // files the app took for the template but could not read

async function addFiles(files, ordinary = false) {
  const out = $("upload-status");
  $("upload-report").hidden = true;
  const results = [];
  const again = [];
  for (let i = 0; i < files.length; i++) {
    status(out, `Reading ${files.length > 1 ? `file ${i + 1} of ${files.length}` : "the file"}: ${files[i].name}`);
    const form = new FormData();
    form.append("file", files[i]);
    if (ordinary) form.append("ordinary", "1");
    try {
      const r = await getJSON(`/api/profiles/${current}/upload`, { method: "POST", body: form });
      results.push(...r.results);
      if (r.results.some((x) => x.kind === "unreadable")) again.push(files[i]);
    } catch (err) {
      const lost = err instanceof TypeError;       // the request itself failed: the app is not answering
      results.push({ kind: "error", file: files[i].name,
                     message: lost ? "The app did not answer. Is it still running?" : err.message });
      if (lost) break;
    }
  }
  status(out, "");
  unread = again;
  showReport(results);
  await loadProfiles(current);
  // Pages still waiting from an earlier upload stay in the queue, and the page being
  // labelled is not redrawn: what has been typed under it must not be lost.
  const waiting = queue.length > 0;
  if (!waiting) labelled = 0;
  queue.push(...results.filter((r) => r.kind === "freeform"));
  if (waiting) showSampleTitle(); else await showSample();
}

$("upload").onclick = (e) => busy(e.target, "Reading…", async () => {
  const files = [...$("upload-files").files];
  if (!files.length) return status($("upload-status"), "Choose your photos or scans first.", true);
  await addFiles(files);
  $("upload-files").value = "";
});

function countLabels() {
  const n = [...document.querySelectorAll("#label-lines input")].filter((i) => i.value.trim()).length;
  $("label-count").textContent = `${n} labelled`;
}

function showSampleTitle() {
  const page = queue[0], total = labelled + queue.length;
  $("labeller-title").textContent =
    (total > 1 ? `Page ${labelled + 1} of ${total}: ` : "") + `${page.file} (${plural(page.pieces, "piece", "pieces")})`;
  $("sample-save").textContent = queue.length > 1 ? "Add these characters and show the next page" : "Add these characters";
  $("sample-skip").hidden = $("sample-stop").hidden = queue.length < 2;
}

async function showSample() {
  const out = $("sample-status");
  status(out, "");
  if (!queue.length) { $("labeller").hidden = true; $("label-lines").replaceChildren(); return; }
  const page = queue[0];
  let r;
  try {
    r = await getJSON(`/api/samples/${page.sample}?profile=${encodeURIComponent(current)}`);
  } catch (err) {
    queue.shift(); labelled += 1;
    await showSample();
    status(out, `${page.file}: ${err.message}`, true);
    return;
  }
  const lines = new Map();
  for (const g of r.glyphs) {
    if (!lines.has(g.line)) lines.set(g.line, []);
    lines.get(g.line).push(g);
  }
  let guesses = 0;
  $("label-lines").replaceChildren(...[...lines.values()].map((glyphs) => {
    const row = document.createElement("div");
    row.className = "label-line";
    row.append(...glyphs.map((g) => {
      const piece = document.createElement("div");
      piece.className = "piece";
      const box = document.createElement("div");
      box.className = "img";
      const img = new Image();
      img.loading = "lazy"; img.alt = "";
      img.src = `/api/samples/${page.sample}/${g.index}.png`;
      box.append(img);
      const input = document.createElement("input");
      input.maxLength = 2; input.value = g.suggestion; input.placeholder = "?";
      input.dataset.index = g.index;
      input.setAttribute("aria-label", "Character shown above");
      input.autocapitalize = "off"; input.autocomplete = "off"; input.spellcheck = false;
      if (g.suggestion) { input.classList.add("guess"); guesses += 1; }
      input.onfocus = () => { lastInput = input; input.select(); };
      input.oninput = (ev) => {
        input.classList.remove("guess");
        countLabels();
        // One character typed: go on to the next box, so a page can be typed straight through.
        const typed = ev.inputType && ev.inputType.startsWith("insert") && !ev.isComposing;
        if (typed && [...input.value.trim()].length === 1) {
          const all = [...document.querySelectorAll("#label-lines input")];
          const next = all[all.indexOf(input) + 1];
          if (next) next.focus();
        }
      };
      piece.append(box, input);
      return piece;
    }));
    return row;
  }));
  page.pieces = r.glyphs.length;
  showSampleTitle();
  $("guess-note").hidden = guesses === 0;
  $("labeller").hidden = false;
  countLabels();
}

async function nextSample(message) {
  queue.shift(); labelled += 1;
  await loadProfiles(current);
  await showSample();
  status($("sample-status"), message + (queue.length ? "" : " All pages are done."));
  (queue.length ? $("labeller") : $("step-sample")).scrollIntoView({ behavior: "smooth", block: "start" });
}

$("sample-save").onclick = (e) => busy(e.target, "Saving…", async () => {
  const labels = {};
  document.querySelectorAll("#label-lines input").forEach((i) => {
    const v = i.value.trim();
    if ([...v].length === 1) labels[i.dataset.index] = v;
  });
  try {
    const r = await getJSON(`/api/profiles/${current}/samples/${queue[0].sample}`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ labels }) });
    await nextSample(`Added ${plural(r.added, "character", "characters")} to the profile.`);
  } catch (err) { status($("sample-status"), err.message, true); }
});

$("sample-skip").onclick = async () => {
  api(`/api/samples/${queue[0].sample}`, { method: "DELETE" }).catch(() => {});
  await nextSample("Page skipped.");
};

$("sample-stop").onclick = async () => {
  for (const page of queue) api(`/api/samples/${page.sample}`, { method: "DELETE" }).catch(() => {});
  queue = [];
  await showSample();
  status($("upload-status"), "The remaining pages were set aside. Upload them again whenever you like.");
};

/* ---------- convert ---------- */
$("convert").onclick = (e) => busy(e.target, "Writing it out…", async () => {
  const out = $("convert-status");
  const file = $("pdf-file").files[0];
  if (!file) return status(out, "Choose a PDF first.", true);
  const form = new FormData();
  form.append("pdf", file);
  form.append("profile", current);
  form.append("ink", $("opt-ink").value);
  form.append("paper", $("opt-paper").value);
  form.append("messiness", $("opt-mess").value);
  form.append("dpi", $("opt-dpi").value);
  status(out, "Converting. Long documents take a little while.");
  try {
    const res = await api("/api/convert", { method: "POST", body: form });
    const report = JSON.parse(res.headers.get("X-Report") || "{}");
    const blob = await res.blob();
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = URL.createObjectURL(blob);
    const link = $("download");
    link.href = previewUrl;
    link.download = file.name.replace(/\.pdf$/i, "") + "-handwritten.pdf";
    link.hidden = false;
    $("preview").src = previewUrl;
    $("preview").hidden = false;
    let text = `Done: ${report.pages} page${report.pages === 1 ? "" : "s"}, ${report.handwritten} characters handwritten.`;
    const missing = Object.keys(report.missing || {}).filter((k) => [...k].length === 1);
    if (report.kept) {
      text += ` ${report.kept} were left typeset because the profile has no sample for them`;
      text += missing.length ? `: ${missing.slice(0, 30).join(" ")}` : ".";
    }
    if (!report.handwritten) {
      text = "No text was found in this PDF, so nothing was changed. " +
             "Scanned documents and PDFs whose text is stored as pictures cannot be converted.";
    }
    status(out, text, !report.handwritten);
  } catch (err) { status(out, err.message, true); }
});

/* ---------- connection to the app ---------- */
// The page holds one stream open for as long as it is open. The app uses it to
// stop when its window is closed, and the page uses it to say so if the app stops first.
// A page that is closed or reloaded says goodbye, so the app can tell a closed window
// from a connection that merely broke (the PC went to sleep, say).
window.addEventListener("pagehide", () => { navigator.sendBeacon("/api/goodbye"); });
if (window.EventSource) {
  let failures = 0;
  const link = new EventSource("/api/alive");
  link.onopen = () => { failures = 0; $("stopped").hidden = true; };
  link.onerror = () => { failures += 1; if (failures >= 2) $("stopped").hidden = false; };
  // The installer closed the app to update or remove it. This page must not come back
  // to life on the copy that is started afterwards, nor ask for the app to be started now.
  link.addEventListener("quit", () => {
    link.close();
    $("stopped").textContent = "The app was closed to be updated or removed. You can close this window.";
    $("stopped").hidden = false;
    window.close();
  });
}

/* ---------- start ---------- */
(async () => {
  const meta = await getJSON("/api/meta");
  const cap = (s) => s[0].toUpperCase() + s.slice(1);
  $("opt-ink").replaceChildren(...meta.inks.map((v) => new Option(cap(v), v)));
  $("opt-paper").replaceChildren(...meta.papers.map((v) => new Option(cap(v), v)));
  $("palette").replaceChildren(...meta.palette.map((ch) => {
    const b = document.createElement("button");
    b.type = "button"; b.textContent = ch;
    b.onclick = () => { if (lastInput) { lastInput.value = ch; countLabels(); lastInput.focus(); } };
    return b;
  }));
  await loadProfiles();
})();
