"use strict";
const $ = (id) => document.getElementById(id);
let current = null;          // selected profile name
let lastInput = null;
let previewUrl = null;

async function api(path, options = {}) {
  // The app does what costs money only for its own page, which says so in this header
  // (a page of another site cannot add it).
  const headers = new Headers(options.headers || {});
  headers.set("X-Handwriting-App", "page");
  const res = await fetch(path, { ...options, headers });
  if (!res.ok) {
    let message = `Request failed (${res.status})`;
    try { message = (await res.json()).error || message; } catch (_) { /* not JSON */ }
    const err = new Error(message);
    err.status = res.status;
    throw err;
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
  try { await fn(); } finally {
    button.disabled = false;
    if (button.textContent === label) button.textContent = old;     // unless fn gave it a new one
  }
}

/* ---------- profiles ---------- */
let builtins = [];           // profiles that came with the app: {name, present, pages}
async function loadProfiles(select) {
  const [list, made] = await Promise.all([getJSON("/api/profiles"), getJSON("/api/builtins").catch(() => [])]);
  builtins = made;
  const sel = $("profile-select");
  sel.replaceChildren(...list.map((p) => new Option(`${p.name} (${p.chars} characters)`, p.name)));
  sel.hidden = list.length === 0;
  const mine = list.find((p) => p.builtin);             // the handwriting made for this user
  if (select && list.some((p) => p.name === select)) sel.value = select;
  else if (mine) sel.value = mine.name;
  else if (list.length) sel.value = list.reduce((a, b) => (b.glyphs > a.glyphs ? b : a)).name;   // the fullest one
  current = list.length ? sel.value : null;
  const gone = builtins.find((b) => !b.present);
  $("builtin-restore").hidden = !gone;
  if (gone) {
    $("builtin-restore").textContent = gone.pages
      ? `Bring back your handwriting (made from the ${gone.pages} pages you sent)`
      : `Bring back the profile "${gone.name}" that came with the app`;
    $("builtin-restore").dataset.name = gone.name;
  }
  await showProfile();
}

$("builtin-restore").onclick = (e) => busy(e.target, "Bringing it back…", async () => {
  try {
    const p = await getJSON(`/api/builtins/${e.target.dataset.name}/restore`, { method: "POST" });
    await loadProfiles(leaveProfile() ? p.name : current);
  } catch (err) { status($("profile-status"), err.message, true); }
});

// A profile that can be used as it is: adding handwriting to it is optional.
let readyFor = null;         // the profile this was last shown for
function showReady(p) {
  const ready = Boolean(p && (p.builtin || p.chars >= 60));
  $("ready").hidden = !ready;
  $("sample-heading").textContent = ready ? "Your handwriting" : "Teach it your handwriting";
  $("add-more-summary").textContent = ready ? "Add more handwriting (optional)" : "Add your handwriting";
  if (ready) {
    const what = `${p.glyphs} samples of ${p.chars} different characters`;
    $("ready-text").textContent = p.builtin && p.builtin.pages
      ? `It was made from the ${p.builtin.pages} handwritten pages you sent (${what}), so there is ` +
        "nothing to upload or label: go straight to step 3 below and choose your LaTeX PDF."
      : `This profile has ${what}. Go to step 3 below; adding more pages is optional.`;
  }
  // Closed when there is nothing to do here, but never while pages wait to be labelled.
  // Only when another profile is shown: an upload or a labelled page refreshes this, and
  // what it reports must stay in view, even when it has just made the profile ready.
  if (current !== readyFor) $("add-more").open = !ready || queue.length > 0;
  readyFor = current;
}

async function showProfile() {
  const has = current !== null;
  $("step-sample").hidden = !has;
  $("step-convert").hidden = !has;
  $("step-solve").hidden = !has;
  $("profile-delete").hidden = !has;
  $("profile-export").hidden = !has;
  if (!has) {
    status($("profile-status"), builtins.some((b) => !b.present)
      ? "Bring back your handwriting with the button below, or create a new profile."
      : "Create a profile to begin.");
    return;
  }
  const p = await getJSON(`/api/profiles/${current}`);
  status($("profile-status"), p.builtin && p.builtin.pages
    ? `Your handwriting, made from the ${p.builtin.pages} pages you sent: ${p.glyphs} samples of ${p.chars} different characters.`
    : p.glyphs
    ? `${p.glyphs} handwritten samples covering ${p.chars} different characters.`
    : "This profile is empty. Add your handwriting below.");
  showReady(p);
  $("missing").textContent = p.missing.length
    ? `Not yet written (kept typeset if they occur): ${p.missing.join(" ")}` : "";
  $("standins").textContent = (p.standins || []).length
    ? `Stand-ins, put together from your other letters because your sample had none: ${p.standins.join(" ")}. ` +
      "Write them on the template sheet and upload it, and your own take their place."
    : "";
  const grid = $("glyph-grid");
  const items = p.items.slice().sort((a, b) => a.char.localeCompare(b.char));
  grid.replaceChildren(...items.map((g) => {
    const tile = document.createElement("div");
    tile.className = g.source === "standin" ? "glyph standin" : "glyph";
    if (g.source === "standin") tile.title = "A stand-in: put together from your other letters";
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
  profileGlyphs = p.glyphs;
  solveButtons();
}

$("profile-select").onchange = (e) => {
  if (!leaveProfile()) { e.target.value = current; return; }
  current = e.target.value;
  showProfile();
};
$("profile-create").onclick = async () => {
  const name = $("profile-name").value.trim();
  try {
    await api("/api/profiles", { method: "POST", headers: { "Content-Type": "application/json" },
                                 body: JSON.stringify({ name }) });
    $("profile-name").value = "";
    await loadProfiles(leaveProfile() ? name : current);
  } catch (err) { status($("profile-status"), err.message, true); }
};
// A profile as one file: to keep a copy, or to use it on another computer.
$("profile-export").onclick = () => {
  const a = document.createElement("a");
  a.href = `/api/profiles/${current}/export`;
  a.download = `${current}-handwriting.zip`;
  document.body.append(a);
  a.click();
  a.remove();
};
$("profile-import").onclick = () => $("profile-import-file").click();
$("profile-import-file").onchange = (e) => busy($("profile-import"), "Loading…", async () => {
  const file = e.target.files[0];
  e.target.value = "";
  if (!file) return;
  const form = new FormData();
  form.append("file", file);
  try {
    const p = await getJSON("/api/profiles/import", { method: "POST", body: form });
    await loadProfiles(leaveProfile() ? p.name : current);
  } catch (err) { status($("profile-status"), err.message, true); }
});
$("profile-delete").onclick = async () => {
  const made = builtins.some((b) => b.profile === current);
  if (!confirm(`Delete the profile "${current}" and all its handwriting samples?` +
               (made ? " (It came with the app: a button to bring it back appears after.)" : "") +
               (queue.length ? " The pages waiting to be labelled are set aside too." : ""))) return;
  await api(`/api/profiles/${current}`, { method: "DELETE" });
  leaveProfile(false);
  await loadProfiles();
};

/* ---------- adding handwriting ---------- */
// Every file goes to the same place. The app works out what each image is: a page of
// the template is read at once; anything else is a page of ordinary handwriting, which
// is cut into pieces that are labelled here, one page at a time.
let queue = [];              // pages of ordinary handwriting still to label: {sample, file, pieces}
let labelled = 0;            // pages dealt with since the last upload
let touched = false;         // has anything been typed on the page on screen?
let uploading = false;
// Files the app may be wrong about: taken for the template but not readable, or
// printed (typeset) pages. The user can say that they are pages of handwriting.
let refused = { unreadable: [], typeset: [] };
const MAX_UPLOAD = 200 * 1024 * 1024;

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

// The app can be wrong about what a file shows; the user knows.
function overruleLine(text, files) {
  const li = document.createElement("li");
  const button = document.createElement("button");
  button.className = "secondary";
  button.textContent = text;
  button.onclick = (e) => busy(e.target, "Reading…", () => addFiles(files, true));
  li.append(button);
  return li;
}

// One line per distinct message, with the files it is about.
function groupByMessage(results) {
  const grouped = new Map();
  for (const r of results) {
    const key = `${r.kind}|${r.message || ""}`;
    if (!grouped.has(key)) grouped.set(key, { kind: r.kind, message: r.message || "", files: [] });
    grouped.get(key).files.push(r.file);
  }
  return [...grouped.values()];
}

function showReport(results) {
  const lines = [];
  const known = results.filter((r) => r.kind === "known");
  if (known.length) {
    // The pages a profile was made from, uploaded again: nothing to learn from them.
    const owners = [...new Set(known.map((r) => r.profile))];
    const owner = owners.includes(current) ? current : owners[0];
    const gone = known.some((r) => r.profile === owner && r.gone);
    const files = [...new Set(known.map((r) => r.file.replace(/, page \d+$/, "")))];
    const only = known.length === results.filter((r) => r.kind !== "note").length;   // nothing else in this upload
    const these = known.length === 1 ? "this page is" : "these pages are";
    let text;
    if (gone) {
      text = `${only ? "Nothing to label: " : ""}${these} from the handwriting sample you sent, which came with ` +
             "the app already made into a profile. You deleted that profile: bring it back with the button below " +
             "instead of labelling the pages again.";
    } else if (only) {
      text = `Nothing to do: ${these} from the handwriting sample you sent, which is built into the profile ` +
             `"${owner}" already, so there is nothing to add or label. ` +
             (owner === current ? "Go straight to step 3 below." : `Choose "${owner}" in step 1 to use it.`);
    } else {
      text = `Skipped, because ${these} in the profile "${owner}" already (they are from the handwriting sample you sent).`;
    }
    lines.push(reportLine(text, files));
    if (gone || owner !== current) {
      const li = document.createElement("li");
      const button = document.createElement("button");
      button.className = "secondary";
      button.textContent = gone ? "Bring back your handwriting" : `Use the profile "${owner}"`;
      button.onclick = gone
        ? (e) => busy(e.target, "Bringing it back…", async () => {
            try {
              const p = await getJSON(`/api/builtins/${owner}/restore`, { method: "POST" });
              if (leaveProfile()) await loadProfiles(p.name); else await loadProfiles(current);
            } catch (err) { status($("upload-status"), err.message, true); }
          })
        : () => { if (leaveProfile()) loadProfiles(owner); };
      li.append(button);
      lines.push(li);
    }
  }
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
    const line = reportLine(
      `${pages.length === 1 ? "1 page is" : `${pages.length} pages are`} ordinary writing, not the template. ` +
      `Tell the app what the characters are, below${pages.length > 1 ? ", one page at a time" : ""}.` +
      (pages.length > 2 ? " You need not do them all: what you have added is kept when you stop." : "") +
      (!template.length && pages.length > 2
        ? " That is a lot of typing for many pages: filling in the template (the first box above) is much quicker." : ""));
    line.dataset.kind = "freeform";       // taken away again when the last of these pages is done
    lines.push(line);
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
    if (refused.typeset.length) {
      lines.push(overruleLine("I wrote on these printed pages by hand: read my handwriting on them", refused.typeset));
    }
  }
  for (const g of groupByMessage(results.filter((r) => r.kind === "unreadable" || r.kind === "error"))) {
    const n = g.files.length;
    const lead = g.kind === "unreadable"
      ? `${plural(n, "picture shows", "pictures show")} the template but could not be read. `
      : `${plural(n, "file", "files")} could not be used. `;
    lines.push(reportLine(lead + g.message, g.files, true));
  }
  if (refused.unreadable.length) {
    lines.push(overruleLine(refused.unreadable.length > 1
      ? "These are not the template: they are pages of my own writing"
      : "This is not the template: it is a page of my own writing", refused.unreadable));
  }
  const full = results.filter((r) => r.kind === "full");
  if (full.length) {
    lines.push(reportLine(
      `${plural(full.length, "page was", "pages were")} not taken, because too many pages are waiting to be labelled already. ` +
      `Label or skip the pages that are waiting, then upload ${full.length > 1 ? "these" : "this one"} again.`,
      full.map((r) => r.file), true));
  }
  for (const g of groupByMessage(results.filter((r) => r.kind === "note"))) lines.push(reportLine(g.message, g.files));
  $("upload-report").replaceChildren(...lines);
  $("upload-report").hidden = lines.length === 0;
}

async function addFiles(files, ordinary = false) {
  if (uploading) return;
  uploading = true;
  const out = $("upload-status");
  const locked = [$("upload"), $("profile-select"), $("profile-create"), $("profile-delete"), $("profile-import"),
                  $("builtin-restore")];
  const was = locked.map((el) => el.disabled);
  locked.forEach((el) => { el.disabled = true; });    // the pages are read into the profile chosen now
  $("upload-report").hidden = true;
  status($("sample-status"), "");
  const results = [];
  const again = { unreadable: [], typeset: [] };
  try {
    for (let i = 0; i < files.length; i++) {
      status(out, `Reading ${files.length > 1 ? `file ${i + 1} of ${files.length}` : "the file"}: ${files[i].name}`);
      if (files[i].size > MAX_UPLOAD) {
        results.push({ kind: "error", file: files[i].name,
                       message: "This file is too large for the app (over 200 MB). Save it at a lower quality, or split it into smaller files." });
        continue;
      }
      const form = new FormData();
      form.append("file", files[i]);
      if (ordinary) form.append("ordinary", "1");
      // The pages this window still wants: the app keeps those whatever else arrives.
      form.append("waiting", [...queue, ...results.filter((r) => r.kind === "freeform")].map((r) => r.sample).join(","));
      try {
        const r = await getJSON(`/api/profiles/${current}/upload`, { method: "POST", body: form });
        results.push(...r.results);
        for (const kind of ["unreadable", "typeset"]) {
          if (r.results.some((x) => x.kind === kind)) again[kind].push(files[i]);
        }
      } catch (err) {
        if (!(err instanceof TypeError)) {
          results.push({ kind: "error", file: files[i].name, message: err.message });
          continue;
        }
        // The request itself failed: the app is gone, or the browser could not read the file.
        const alive = await fetch("/api/meta").then((r) => r.ok, () => false);
        results.push({ kind: "error", file: files[i].name, message: alive
          ? "The browser could not read this file. Has it been moved or deleted, or is it on a phone or a drive that is no longer connected?"
          : "The app did not answer. Is it still running?" });
        if (!alive) break;
      }
    }
  } finally {
    locked.forEach((el, i) => { el.disabled = was[i]; });
    uploading = false;
  }
  status(out, "");
  refused = again;
  showReport(results);
  await loadProfiles(current);
  // Pages still waiting from an earlier upload stay in the queue, and the page being
  // labelled is not redrawn: what has been typed under it must not be lost.
  const waiting = queue.length > 0;
  if (!waiting) labelled = 0;
  queue.push(...results.filter((r) => r.kind === "freeform"));
  if (waiting) showSampleTitle();
  else {
    const note = await showSample();
    if (note) status($("sample-status"), note, true);
  }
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
  $("sample-stop").hidden = queue.length < 2;        // with one page left, stopping is skipping
}

function closeLabeller() {
  $("labeller").hidden = true;
  $("label-lines").replaceChildren();
  touched = false;
  // "Tell the app what the characters are, below" is no longer true.
  document.querySelectorAll('#upload-report li[data-kind="freeform"]').forEach((li) => li.remove());
  $("upload-report").hidden = $("upload-report").children.length === 0;
}

// Show the first page that is waiting. Pages the app no longer holds are passed over;
// returns a sentence about those, or "".
async function showSample() {
  const lost = [];
  let r = null;
  while (queue.length && !r) {
    try {
      r = await getJSON(`/api/samples/${queue[0].sample}?profile=${encodeURIComponent(current)}`);
    } catch (err) {
      lost.push(queue.shift().file);
      labelled += 1;
    }
  }
  const note = lost.length
    ? `${plural(lost.length, "page is", "pages are")} no longer in the app's memory and could not be shown: ` +
      `${listed(lost)}. Upload ${lost.length > 1 ? "them" : "it"} again.`
    : "";
  if (!r) { closeLabeller(); return note; }
  const page = queue[0];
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
        touched = true;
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
  touched = false;
  lastInput = null;
  showSampleTitle();
  $("guess-note").hidden = guesses === 0;
  $("labeller").hidden = false;
  $("add-more").open = true;
  countLabels();
  return note;
}

async function nextSample(message, bad = false) {
  queue.shift(); labelled += 1;
  await loadProfiles(current);
  const note = await showSample();
  const out = $("sample-status");
  status(out, [message, note, queue.length ? "" : "All pages are done."].filter(Boolean).join(" "), bad || !!note);
  if (queue.length) $("labeller").scrollIntoView({ behavior: "smooth", block: "start" });
  else out.scrollIntoView({ behavior: "smooth", block: "center" });
}

// Forget the pages that are waiting, here and in the app.
function dropQueue() {
  for (const page of queue) api(`/api/samples/${page.sample}`, { method: "DELETE" }).catch(() => {});
  queue = [];
  closeLabeller();
}

// The three buttons under a page. One action at a time, and none by the second click of
// a double-click: that click would land on the next page, which nobody has looked at yet.
const labelButtons = () => [$("sample-save"), $("sample-skip"), $("sample-stop")];
function onLabelButton(id, label, fn) {
  $(id).onclick = async (e) => {
    if (e.detail > 1 || labelButtons().some((b) => b.disabled)) return;
    labelButtons().forEach((b) => { b.disabled = true; });
    try { await busy(e.target, label, fn); } finally { labelButtons().forEach((b) => { b.disabled = false; }); }
  };
}

onLabelButton("sample-save", "Saving…", async () => {
  const page = queue[0];
  const labels = {};
  document.querySelectorAll("#label-lines input").forEach((i) => {
    const v = i.value.trim();
    if ([...v].length === 1) labels[i.dataset.index] = v;
  });
  const n = Object.keys(labels).length;
  // Guesses nobody looked at must not slip into the profile by one click.
  if (n && !touched && !confirm(
    `The ${n === 1 ? "label" : `${n} labels`} on this page ${n === 1 ? "is the app's guess" : "are the app's guesses"}, ` +
    `and you have not changed anything. Guesses can be wrong.\n\nAdd ${n === 1 ? "it" : "them"} to the profile as ${n === 1 ? "it is" : "they are"}?`)) return;
  try {
    const r = await getJSON(`/api/profiles/${current}/samples/${page.sample}`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ labels }) });
    await nextSample(`Added ${plural(r.added, "character", "characters")} to the profile.`);
  } catch (err) {
    // 404: the app no longer holds this page (it was restarted). Nothing can be done with it here.
    if (err.status === 404) await nextSample(`${page.file}: ${err.message}`, true);
    else status($("sample-status"), err.message, true);
  }
});

onLabelButton("sample-skip", "Skipping…", async () => {
  if (touched && !confirm("Skip this page? The labels you typed on it will not be added to the profile.")) return;
  api(`/api/samples/${queue[0].sample}`, { method: "DELETE" }).catch(() => {});
  await nextSample("Page skipped.");
});

onLabelButton("sample-stop", "Stopping…", async () => {
  if (touched && !confirm("Stop now? The labels you typed on the page on screen have not been added to the profile yet, " +
                          "and will be lost.\n\nTo keep them, press Cancel and then \"Add these characters\" first.")) return;
  dropQueue();
  status($("sample-status"), "The pages that were left were set aside. The characters you added before are kept. " +
                             "Upload the pages again whenever you like.");
});

// Pages waiting to be labelled belong to the profile they were uploaded for. Before another
// profile is shown they are set aside; returns false when the user would rather stay.
function leaveProfile(ask = true) {
  if (ask && queue.length && !confirm(
    `${plural(queue.length, "page is", "pages are")} still waiting to be labelled for the profile "${current}". ` +
    `If you go on, ${queue.length === 1 ? "it is" : "they are"} set aside` +
    `${touched ? ", and the labels typed on the page on screen are lost" : ""}.\n\nGo on?`)) return false;
  dropQueue();
  refused = { unreadable: [], typeset: [] };
  $("upload-report").replaceChildren();
  $("upload-report").hidden = true;
  status($("upload-status"), "");
  status($("sample-status"), "");
  return true;
}

// Closing or reloading the window loses what was typed on the page on screen.
let closing = false;         // the app itself asked this window to close
window.addEventListener("beforeunload", (e) => {
  if (queue.length && touched && !closing) { e.preventDefault(); e.returnValue = ""; }
});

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
  form.append("page_size", $("opt-page").value);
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
    text += " " + sizeReport(report);
    const off = report.off_page || [];
    text += offPageReport(report);
    if (!report.handwritten) {
      text = "No text was found in this PDF, so nothing was changed. " +
             "Scanned documents and PDFs whose text is stored as pictures cannot be converted.";
    }
    status(out, text, !report.handwritten || off.length > 0 || (report.crowded || []).length > 0);
  } catch (err) { status(out, err.message, true); }
});

/** Sentences naming the pages where text runs past the edge of the paper (see
 *  render.convert_pdf), and what to do: past a side, a line too wide; past the top
 *  or bottom, a heading or a figure too tall for the page; a header or the page number
 *  outside the page. Then the pages where words are written over each other at the top
 *  or bottom: a header or footer too long for the page. The first 50 pages are named. */
function offPageReport(report) {
  const named = (pages, more) => {
    const all = pages.map(String).concat(more ? [`${more} more`] : []);
    return all.length === 1 ? `page ${all[0]}` : `pages ${all.slice(0, -1).join(", ")} and ${all[all.length - 1]}`;
  };
  let text = "";
  const off = report.off_page || [];
  if (off.length) {
    const pages = named(off, report.off_page_more);
    const side = report.off_page_side ? report.off_page_side.length > 0 : true;    // reports before 1.6
    const end = (report.off_page_end || []).length > 0, edge = (report.off_page_furniture || []).length > 0;
    const sideWhy = "break long equations (or long words, such as a web address) over several lines, " +
                    "or choose a smaller writing size.";
    const edgeWhy = "shorten it in your LaTeX, or choose a smaller writing size. If your LaTeX does not " +
                    "have the lines under “Writing size”, add them: they keep the page number on the page.";
    if (side && !end && !edge) {
      text += ` On ${pages}, part of a line runs past the side of the paper and is cut off: in your LaTeX, ${sideWhy}`;
    } else if (end && !side && !edge) {
      text += ` On ${pages}, text runs past the top or bottom of the paper and is cut off: a heading ` +
              "(a chapter's, say) or a figure is too tall for the page. Choose a smaller writing size.";
    } else if (edge && !side && !end) {
      text += ` On ${pages}, the header or the footer (with the page number) runs past the edge of the ` +
              `paper and is cut off: ${edgeWhy}`;
    } else {
      text += ` On ${pages}, part of the text runs past the edge of the paper and is cut off.` +
        (side ? ` In your LaTeX, ${sideWhy}` : "") +
        (end ? " A heading or a figure may be too tall for the page." : "") +
        (edge ? ` The header or the footer is outside the page: ${edgeWhy}` : "");
    }
  }
  const crowded = report.crowded || [];
  if (crowded.length) {
    text += ` On ${named(crowded, report.crowded_more)}, words are written over each other, or a line runs ` +
            "through them, at the top or bottom of the page: a header or a footer too long to fit across the " +
            "page at this size, or more text than fits on the page (a chapter's first page, say). Shorten the " +
            "header or footer in your LaTeX, or choose a smaller writing size.";
  }
  return text;
}

/* ---------- writing size ---------- */
const SHEET_INCHES = { letter: [8.5, 11], a4: [8.27, 11.69] };
const LATEX_SIZES = [10, 10.95, 11.95];          // what 10pt, 11pt and 12pt LaTeX text measures

function sizeSnippet() {
  const base = parseFloat($("size-base").value);
  const target = Math.min(48, Math.max(12, parseFloat($("size-target").value) || 30));
  const [w, h] = SHEET_INCHES[$("size-sheet").value];
  const margin = parseFloat($("size-margin").value);
  const k = target / base;
  const inches = (v) => `${(v / k).toFixed(3)}in`;
  // The header and the page number go as far from the text as LaTeX puts them, or nearer
  // where the small page's margin is narrower, but a quarter of an inch at least from the edge
  // of the sheet (printers leave about 0.17in unprinted). They get room for a line of text (as
  // fancyhdr needs), the page number some more below a display that ends a page (a fraction's
  // denominator), and where that does not fit in the margin they go inside it.
  // hwlib/solve.py, page_furniture, does the same: keep the two in step.
  const marginPt = (margin * 72) / k;
  const room = 1.25 * base + 1;
  const below = room + 0.6 * base;
  const edge = 18 / k;
  let headsep = Math.min(25, 0.4 * marginPt);
  let footskip = Math.max(below, Math.min(30, 0.6 * marginPt));
  let inside = "";
  if (marginPt - edge - room >= 0.4 * base) headsep = Math.min(headsep, marginPt - edge - room);
  else inside += ", includehead";
  if (marginPt - edge - 0.3 * base >= below) footskip = Math.min(footskip, marginPt - edge - 0.3 * base);
  else inside += ", includefoot";
  $("size-snippet").textContent =
    `% Written at ${target}pt: LaTeX lays the text out on a small page, and\n` +
    `% LaTeX to Handwriting writes that page on a full ${$("size-sheet").selectedOptions[0].text} sheet.\n` +
    "\\usepackage{geometry}\n" +
    `\\geometry{paperwidth=${inches(w)}, paperheight=${inches(h)}, margin=${inches(margin)}${inside},\n` +
    `          headheight=${room.toFixed(2)}pt, headsep=${headsep.toFixed(2)}pt, footskip=${footskip.toFixed(2)}pt}\n` +
    "\\setlength{\\emergencystretch}{3em}  % so that ordinary lines fit the narrow page\n" +
    "\\AtBeginDocument{\\ifdefined\\headwidth\\setlength{\\headwidth}{\\textwidth}\\fi}  % fancyhdr: headers as wide as the text";
  const words = Math.max(1, Math.round((w - 2 * margin) * 72 / k / (0.5 * base) / 6));
  $("size-note").textContent = k < 1.2
    ? "That is about the size of your text already: the app writes it as it is."
    : `About ${words} word${words === 1 ? "" : "s"} a line. Break long equations over several lines.`;
}
for (const id of ["size-base", "size-target", "size-sheet", "size-margin"]) $(id).oninput = sizeSnippet;
sizeSnippet();
$("size-copy").onclick = async () => {
  try {
    await navigator.clipboard.writeText($("size-snippet").textContent);
    status($("size-note"), "Copied. Paste the lines just before \\begin{document}.");
  } catch (_) {
    getSelection().selectAllChildren($("size-snippet"));
    status($("size-note"), "Press Ctrl+C to copy the selected lines.");
  }
};

/** A sentence on how large the conversion wrote, and the size box set to the PDF's text size. */
function sizeReport(report) {
  if (!report.text_size) return "";
  const base = LATEX_SIZES.reduce((a, b) => (Math.abs(b - report.text_size) < Math.abs(a - report.text_size) ? b : a));
  if (Math.abs(base - report.text_size) < 0.4) { $("size-base").value = String(base); sizeSnippet(); }
  const others = report.other_scale
    ? ` (${report.other_scale} page${report.other_scale === 1 ? " is" : "s are"} at another size)` : "";
  if (report.scale > 1.01) {
    return `The page${report.enlarged === 1 ? " was" : "s were"} enlarged to a full sheet: ` +
           `the writing is about ${Math.round(report.written_size)}pt${others}.`;
  }
  if (report.scale < 0.99) {
    return `The page${report.shrunk === 1 ? " was" : "s were"} made smaller to fit the sheet: ` +
           `the writing is about ${Math.round(report.written_size)}pt${others}.`;
  }
  if (others) return `Some pages were resized to fit the sheet${others}.`;
  return report.text_size < 20
    ? `The text is about ${Math.round(report.text_size)}pt. To write it larger, see “Writing size” below.`
    : "";
}

/* ---------- solving questions ---------- */
let solveRun = null;                 // id of the run shown
let solveWorking = false;            // the run shown is at work
let runningId = null;                // the run at work, shown or not: no second one is started meanwhile
let profileGlyphs = 0;               // samples in the profile chosen: none, no solving
let solverTimer = null;
const MB = (n) => Math.round(n / 1048576);

function solveButtons() {
  const working = solveWorking || Boolean(runningId);
  $("solve").disabled = working || !current || profileGlyphs === 0;
  $("solve-retypeset").disabled = working || !current || profileGlyphs === 0;
  $("solve-other").hidden = !runningId || runningId === solveRun;
}

function runLabel(r) {
  const when = r.created ? new Date(r.created * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "";
  const what = { working: "working", stopped: "stopped", failed: "did not work" }[r.state];
  let title = r.title || "typed questions";
  if (title.length > 60) title = title.slice(0, 59).trimEnd() + "…";
  return `${when} · ${title}${what ? ` (${what})` : ""}`;
}

async function loadSolver() {
  clearTimeout(solverTimer);
  let s;
  try { s = await getJSON("/api/solver"); } catch (_) { return; }
  const access = {
    key: `Claude: using the API key you saved (ending in ${s.key_end}).`,
    environment: "Claude: using the API key set on this computer (ANTHROPIC_API_KEY).",
    signin: "Claude: using your Anthropic sign-in (ant auth login).",
  }[s.access];
  status($("claude-status"), !s.library ? "The library the app uses for Claude is missing: run the installer again."
    : access || "Claude is not set up yet: open “Claude access” below and add an API key.", !s.library);
  $("claude-key-remove").hidden = s.access !== "key";
  if (s.library && !s.access) $("claude-key-box").open = true;
  const L = s.latex;
  const d = L.download;
  let text;
  if (L.downloading && d) {
    text = d.step === "unpack" ? `LaTeX: setting it up (${d.done.toLocaleString()} of ${d.total.toLocaleString()} files)…`
         : d.step === "check" ? "LaTeX: trying it out…"
         : `LaTeX: downloading it (${MB(d.done)} of ${MB(d.total)} MB)…`;
  } else if (L.ready) {
    text = `LaTeX: ${L.name === "LaTeX" ? "found on this computer" : L.name}, for typesetting the answers.`;
  } else {
    text = `LaTeX: ${L.problem}`;           // why there is none, and what to do (hwlib/tex.py, _problem)
  }
  $("latex-status").textContent = text;
  $("latex-get").hidden = L.ready || L.downloading;
  $("latex-get").textContent = L.retry ? "Try LaTeX again" : "Download LaTeX now";
  // While a run is at work that is not the one shown, the list is looked at again
  // until it ends: Solve waits for it, and its label says how it ended.
  runningId = s.running || null;
  solveButtons();
  if (L.downloading || (runningId && runningId !== solveRun)) {
    solverTimer = setTimeout(loadSolver, L.downloading ? 1500 : 3000);
  }
  // Earlier answers, newest first: they are kept on this computer (the last ten).
  const pick = $("solve-history");
  const runs = s.runs || [];
  pick.replaceChildren(...runs.map((r) => {
    const o = document.createElement("option");
    o.value = r.id; o.textContent = runLabel(r);
    return o;
  }));
  $("solve-history-row").hidden = runs.length < 2;
  // After a reload: the run at work, or else the answers made last.
  if (!solveRun && (s.running || s.latest)) follow(s.running || s.latest);
  if (solveRun) pick.value = solveRun;
}

$("solve-history").onchange = (e) => { if (e.target.value) follow(e.target.value); };
$("solve-show-running").onclick = () => { if (runningId) follow(runningId); };

$("claude-key-save").onclick = (e) => busy(e.target, "Checking…", async () => {
  const key = $("claude-key").value.trim();
  if (!key) return status($("claude-key-status"), "Paste the key first.", true);
  try {
    await api("/api/solver/key", { method: "POST", headers: { "Content-Type": "application/json" },
                                   body: JSON.stringify({ api_key: key }) });
    $("claude-key").value = "";
    status($("claude-key-status"), "Saved. Claude is ready.");
    $("claude-key-box").open = false;
  } catch (err) { status($("claude-key-status"), err.message, true); }
  await loadSolver();
});
$("claude-key-remove").onclick = (e) => busy(e.target, "Removing…", async () => {
  await api("/api/solver/key", { method: "DELETE" });
  status($("claude-key-status"), "The saved key was removed from this computer.");
  await loadSolver();
});
$("latex-get").onclick = (e) => busy(e.target, "Starting…", async () => {
  await api("/api/solver/latex", { method: "POST" });
  await loadSolver();
});

function convertForm(form) {
  form.append("profile", current);
  form.append("ink", $("opt-ink").value);
  form.append("paper", $("opt-paper").value);
  form.append("messiness", $("opt-mess").value);
  form.append("dpi", $("opt-dpi").value);
  form.append("page_size", $("opt-page").value);
  return form;
}

/** The options chosen on the page now, for writing answers again. */
function solveOptions() {
  return { profile: current, ink: $("opt-ink").value, paper: $("opt-paper").value,
           messiness: $("opt-mess").value, dpi: $("opt-dpi").value, page_size: $("opt-page").value,
           size: $("solve-size").value, copy: $("solve-copy").checked };
}

$("solve").onclick = (e) => busy(e.target, "Sending…", async () => {
  const files = [...$("questions-file").files];
  const typed = $("questions-text").value.trim();
  if (!files.length && !typed) return status($("solve-status"), "Choose a file with the questions, or type them in.", true);
  const form = convertForm(new FormData());
  for (const f of files) form.append("questions", f);
  form.append("text", typed);
  form.append("size", $("solve-size").value);
  form.append("copy", $("solve-copy").checked ? "1" : "0");
  try {
    const run = await getJSON("/api/solve", { method: "POST", body: form });
    follow(run.id);
    loadSolver();
  } catch (err) { status($("solve-status"), err.message, true); }
}).finally(solveButtons);

$("solve-stop").onclick = (e) => busy(e.target, "Stopping…", async () => {
  if (solveRun) await api(`/api/solve/${solveRun}/stop`, { method: "POST" }).catch(() => {});
});

$("solve-retypeset").onclick = (e) => busy(e.target, "Starting…", async () => {
  if (!solveRun) return;
  try {
    await api(`/api/solve/${solveRun}/typeset`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ body: $("solve-body").value, options: solveOptions() }) });
    follow(solveRun);
  } catch (err) { status($("solve-status"), err.message, true); }
}).finally(solveButtons);

function dollars(run) {
  if (!(run.dollars >= 0.005)) return "";
  return run.cost_floor
    ? ` Claude's work cost at least $${run.dollars.toFixed(2)} (a reply was cut off before Anthropic said its full cost).`
    : ` Claude's work cost about $${run.dollars.toFixed(2)}.`;
}

function follow(id) {
  if (solveRun !== id) {
    $("solve-result").hidden = true;            // the files of another run are not shown under this one
    $("solve-body").value = "";
  }
  solveRun = id;
  if ($("solve-history").value !== id) $("solve-history").value = id;
  clearTimeout(follow.timer);
  const out = $("solve-status");
  let misses = 0, sawWorking = false;
  const tick = async () => {
    let run;
    try { run = await getJSON(`/api/solve/${id}`); } catch (err) {
      if (solveRun !== id) return;
      if (err.status === undefined && misses < 100) {          // the app did not answer: try again
        misses += 1;
        status(out, "Waiting for the app to answer…");
        follow.timer = setTimeout(tick, Math.min(1000 * misses, 5000));
        return;
      }
      out.classList.remove("working");
      $("solve-stop").hidden = true;
      $("solve-body").readOnly = false;
      solveWorking = false;
      if (runningId === id) runningId = null;
      solveButtons();
      return status(out, err.message, true);
    }
    misses = 0;
    if (solveRun !== id) return;
    const working = run.state === "working";
    solveWorking = working;
    if (working) runningId = id;
    else if (runningId === id) runningId = null;
    solveButtons();
    $("solve-stop").hidden = !working;
    $("solve-body").readOnly = working;          // what is being typeset is not changed meanwhile
    out.classList.toggle("working", working);
    if (working) {
      sawWorking = true;
      status(out, run.step + (run.detail ? ` · ${run.detail}` : "") + (run.dollars >= 0.005 ? ` · about $${run.dollars.toFixed(2)} so far` : ""));
      follow.timer = setTimeout(tick, 1200);
      return;
    }
    showRun(run);
    if (sawWorking || runningId) loadSolver();                 // the list shows how it ended
  };
  tick();
}

function showRun(run) {
  const out = $("solve-status");
  const files = run.files || [];
  const base = `/api/solve/${run.id}/file/`;
  for (const [id, kind, name] of [["solve-get-hand", "handwritten", "answers-handwritten.pdf"],
                                  ["solve-get-typeset", "typeset", "answers-typeset.pdf"],
                                  ["solve-get-tex", "tex", "answers.tex"]]) {
    const link = $(id);
    link.hidden = !files.includes(kind);
    link.href = `${base}${kind}?download=1`;
    link.download = name;
  }
  if (run.body) $("solve-body").value = run.body;
  $("solve-result").hidden = !(files.length || run.body);
  const preview = $("solve-preview");
  preview.hidden = !files.includes("handwritten");
  if (!preview.hidden) preview.src = `${base}handwritten?t=${Date.now()}`;
  if (run.state === "done") {
    const r = run.report || {};
    let text = (run.retyped ? "Written again from your LaTeX" : "Done") + (r.pages
      ? `: ${r.pages} page${r.pages === 1 ? "" : "s"} written by hand` +
        (r.written_size ? `, at about ${Math.round(r.written_size)}pt.` : ".")
      : ".");
    if (r.kept) text += ` ${r.kept} characters were left typeset because your handwriting has no sample for them.`;
    text += run.retyped ? " Claude was not asked again, so this cost nothing." : dollars(run);
    status(out, text + (run.warning ? " " + run.warning : ""), Boolean(run.warning));
  } else if (run.state === "stopped") {
    let text = (run.error || "Stopped.") + (run.retyped ? "" : dollars(run));
    if (run.warning) text += " " + run.warning;
    // Unless what was said already tells where the LaTeX is:
    if (run.body && !run.retyped && !/\bbelow\b/.test(run.warning || ""))
      text += " The LaTeX Claude wrote is below: you can typeset it.";
    if (run.stale && files.length) text += " The PDFs below were made from the LaTeX before your last change.";
    status(out, text, Boolean(run.error));
    if (run.body && !files.includes("handwritten")) $("solve-edit").open = true;
  } else {
    let text = (run.error || "It did not work.") + (run.retyped ? "" : dollars(run));
    const note = run.warning || run.answers_note;           // answers missing, say: told whatever went wrong after
    if (note) text += " " + note;
    if (run.stale && files.length) text += " The PDFs below were made from the LaTeX before your last change.";
    status(out, text, true);
    if (run.body) $("solve-edit").open = true;
  }
}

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
    closing = true;
    window.close();
  });
}

/* ---------- start ---------- */
(async () => {
  const meta = await getJSON("/api/meta");
  loadSolver();
  const cap = (s) => s[0].toUpperCase() + s.slice(1);
  $("opt-ink").replaceChildren(...meta.inks.map((v) => new Option(cap(v), v)));
  $("opt-paper").replaceChildren(...meta.papers.map((v) => new Option(cap(v), v)));
  $("palette").replaceChildren(...meta.palette.map((ch) => {
    const b = document.createElement("button");
    b.type = "button"; b.textContent = ch;
    b.onclick = () => {
      if (!lastInput) return;
      lastInput.value = ch;
      lastInput.classList.remove("guess");
      touched = true;
      countLabels();
      lastInput.focus();
    };
    return b;
  }));
  await loadProfiles();
})();
