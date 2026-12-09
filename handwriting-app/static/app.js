"use strict";
const $ = (id) => document.getElementById(id);
let current = null;          // selected profile name
let session = null;          // free-form labelling session id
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

/* ---------- tabs ---------- */
document.querySelectorAll(".tabs button").forEach((tab) => {
  tab.onclick = () => {
    document.querySelectorAll(".tabs button").forEach((t) => {
      const on = t === tab;
      t.setAttribute("aria-selected", on);
      $(t.dataset.tab).hidden = !on;
    });
  };
});

function filesForm(input) {
  const form = new FormData();
  for (const f of input.files) form.append("files", f);
  return form;
}

/* ---------- template ---------- */
$("template-upload").onclick = (e) => busy(e.target, "Reading…", async () => {
  const out = $("template-status");
  if (!$("template-files").files.length) return status(out, "Choose the scanned pages first.", true);
  try {
    const r = await getJSON(`/api/profiles/${current}/template`,
                            { method: "POST", body: filesForm($("template-files")) });
    const parts = [];
    if (r.added) parts.push(`Added ${r.added} characters from template page${r.pages.length > 1 ? "s" : ""} ${r.pages.join(", ")}.`);
    parts.push(...r.warnings);
    status(out, parts.join(" ") || "No characters found.", r.added === 0);
    await loadProfiles(current);
  } catch (err) { status(out, err.message, true); }
});

/* ---------- free-form ---------- */
function countLabels() {
  const n = [...document.querySelectorAll("#label-lines input")].filter((i) => i.value.trim()).length;
  $("label-count").textContent = `${n} labelled`;
}

$("freeform-upload").onclick = (e) => busy(e.target, "Looking…", async () => {
  const out = $("freeform-status");
  if (!$("freeform-files").files.length) return status(out, "Choose an image first.", true);
  try {
    const r = await getJSON("/api/freeform", { method: "POST", body: filesForm($("freeform-files")) });
    session = r.session;
    const lines = new Map();
    for (const g of r.glyphs) {
      if (!lines.has(g.line)) lines.set(g.line, []);
      lines.get(g.line).push(g);
    }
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
        img.src = `/api/freeform/${session}/${g.index}.png`;
        box.append(img);
        const input = document.createElement("input");
        input.maxLength = 2; input.value = g.suggestion; input.placeholder = "?";
        input.dataset.index = g.index;
        input.setAttribute("aria-label", "Character shown above");
        input.autocapitalize = "off"; input.autocomplete = "off"; input.spellcheck = false;
        input.onfocus = () => { lastInput = input; input.select(); };
        input.oninput = countLabels;
        piece.append(box, input);
        return piece;
      }));
      return row;
    }));
    $("labeller").hidden = false;
    countLabels();
    status(out, `Found ${r.glyphs.length} pieces on ${lines.size} lines. Check the guesses below.`);
  } catch (err) { status(out, err.message, true); $("labeller").hidden = true; }
});

$("freeform-save").onclick = (e) => busy(e.target, "Saving…", async () => {
  const out = $("freeform-status");
  const labels = {};
  document.querySelectorAll("#label-lines input").forEach((i) => {
    const v = i.value.trim();
    if ([...v].length === 1) labels[i.dataset.index] = v;
  });
  try {
    const r = await getJSON(`/api/profiles/${current}/freeform`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session, labels }) });
    status(out, `Added ${r.added} characters to the profile.`);
    $("labeller").hidden = true;
    await loadProfiles(current);
  } catch (err) { status(out, err.message, true); }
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
