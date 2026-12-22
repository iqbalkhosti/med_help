"use strict";

const state = {
  drugs: [],
  providers: [],
  provider: null,
  docId: null,      // medicine of the open chat
  chats: [],        // [{id, docId, history: [{question, answer}], log: [{question, result|error}], busy, el}]
  activeId: null,
  nextChatId: 1,
  messageCount: 0,
};

const MAX_CHATS = 12;

const SUGGESTIONS = [
  "What is this medicine used for?",
  "What should I do if I miss a dose?",
  "What are the common side effects?",
  "Can I drink alcohol while taking it?",
];

const SOURCE_LABELS = { health_canada: "Health Canada", local: "Local file", upload: "Uploaded PDF" };

const PUBLIC = document.body.dataset.public === "1";

const $ = (selector) => document.querySelector(selector);

function escapeHtml(text) {
  return String(text ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

async function api(path, options = {}) {
  const response = await fetch(path, options);
  let body = null;
  try { body = await response.json(); } catch { /* non-JSON error page */ }
  if (!response.ok) throw new Error(body?.error || `Request failed (${response.status})`);
  return body;
}

function remember(key, value) {
  try { localStorage.setItem(key, value); } catch { /* storage unavailable */ }
}
function recall(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}

// ---------- budget ----------

function showBudget(spent, budget) {
  if (!$("#budget") || spent === undefined) return;  // the public site doesn't show spending
  $("#budget").textContent = `Spent $${spent.toFixed(2)} of $${budget.toFixed(2)}`;
}

async function loadBudget() {
  if (!$("#budget")) return;
  try {
    const usage = await api("/api/usage");
    showBudget(usage.spent_usd, usage.budget_usd);
  } catch {
    $("#budget").textContent = "Budget unavailable";
  }
}

// ---------- AI provider switch ----------

function chooseProvider(id) {
  state.provider = id;
  remember("medhelp.provider", id);
  document.querySelectorAll("#provider-toggle button").forEach((button) => {
    button.setAttribute("aria-checked", String(button.dataset.provider === id));
  });
}

async function loadProviders() {
  try {
    state.providers = await api("/api/providers");
  } catch {
    state.providers = [];
  }
  const toggle = $("#provider-toggle");
  toggle.innerHTML = "";
  toggle.hidden = state.providers.length < 2;  // nothing to choose between
  for (const provider of state.providers) {
    const button = document.createElement("button");
    button.type = "button";
    button.setAttribute("role", "radio");
    button.dataset.provider = provider.id;
    button.textContent = provider.label;
    button.disabled = !provider.available;
    button.title = provider.available ? `Answers from ${provider.model}` : provider.missing;
    button.addEventListener("click", () => chooseProvider(provider.id));
    toggle.append(button);
  }
  const available = state.providers.filter((p) => p.available).map((p) => p.id);
  const saved = recall("medhelp.provider");
  chooseProvider(available.includes(saved) ? saved : available[0] ?? null);
}

// ---------- library ----------

async function loadDrugs(selectId) {
  state.drugs = await api("/api/drugs");
  renderDrugList();
  if (!state.drugs.length) {
    selectDrug(null);
    return;
  }
  if (!state.chats.length) restoreChats();
  if (selectId && state.drugs.some((d) => d.id === selectId)) {
    selectDrug(selectId);
  } else {
    activateChat(state.activeId);
  }
}

// The list is always visible; typing in the search box narrows it at once.
function renderDrugList() {
  const list = $("#drug-list");
  const typed = $("#search-input").value.trim().toLowerCase();
  const digits = typed.replace(/^0+/, "");
  const shown = state.drugs.filter((drug) => !typed
    || [drug.brand_name, drug.ingredients, drug.proper_name].some((text) => text?.toLowerCase().includes(typed))
    || (/^\d+$/.test(typed) && drug.din?.replace(/^0+/, "").startsWith(digits)));
  list.innerHTML = "";
  for (const drug of shown) {
    const item = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.setAttribute("aria-pressed", String(drug.id === state.docId));
    // 'atorvastatin (atorvastatin calcium)' -> 'atorvastatin'
    const ingredient = (drug.ingredients ?? "").replace(/\s*\([^)]*\)/g, "");
    button.innerHTML = `<span class="name">${escapeHtml(drug.brand_name)}</span><span class="meta">${escapeHtml(ingredient)}</span>`;
    button.addEventListener("click", () => {
      if (drug.id !== state.docId) selectDrug(drug.id);
    });
    item.append(button);
    list.append(item);
  }
  list.hidden = !shown.length;
}

// Picking a medicine changes the open chat if it is still empty; otherwise it opens a new tab,
// so an earlier conversation is never wiped.
function selectDrug(id) {
  const chat = activeChat();
  if (chat && !chat.log.length && !chat.busy) {
    chat.docId = id;
    renderEmptyChat(chat);
    activateChat(chat.id);
  } else {
    openChat(id);
  }
}

function showDrug(id) {
  state.docId = id;
  const drug = state.drugs.find((d) => d.id === id);
  if (id) remember("medhelp.docId", id);
  document.querySelectorAll("#drug-list button").forEach((button) => button.setAttribute("aria-pressed", "false"));
  renderDrugList();
  $("#drug-panel").hidden = !drug;

  $("#chat-drug").textContent = drug ? drug.brand_name : "a medicine";
  $("#question").disabled = !drug;
  $("#ask-button").disabled = !drug;
  $("#downloads").hidden = !drug;

  const details = $("#drug-details");
  details.innerHTML = "";
  if (drug) {
    const rows = [
      ["Name", drug.brand_name],
      ["Ingredient", drug.ingredients],
      // Title-page text is sometimes a long run-on line; only show it when it reads like a name.
      ["Common name", drug.proper_name && drug.proper_name.length <= 60 ? drug.proper_name : null],
      ["DIN", drug.din],
      ["Company", drug.company],
      ["Dated", drug.version_date],
      ["Source", SOURCE_LABELS[drug.source] || drug.source],
    ];
    for (const [label, value] of rows) {
      if (!value) continue;
      details.insertAdjacentHTML("beforeend", `<dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd>`);
    }
    for (const kind of ["pdf", "json", "md"]) $(`#dl-${kind}`).href = `/download/${drug.id}/${kind}`;
  }
}

// ---------- chat tabs ----------

function activeChat() {
  return state.chats.find((c) => c.id === state.activeId) ?? null;
}

function makeChat(docId, id = state.nextChatId++) {
  const el = document.createElement("div");
  el.className = "messages";
  el.setAttribute("role", "tabpanel");
  el.setAttribute("aria-live", "polite");
  el.id = `chat-panel-${id}`;
  $("#chat-panels").append(el);
  return { id, docId, history: [], log: [], busy: false, el };
}

function openChat(docId) {
  if (state.chats.length >= MAX_CHATS) {
    // Drop the oldest idle chat so the tab strip stays usable.
    const oldest = state.chats.find((c) => !c.busy);
    if (oldest) closeChat(oldest.id, false);
  }
  const chat = makeChat(docId ?? state.docId ?? state.drugs[0]?.id ?? null);
  state.chats.push(chat);
  renderEmptyChat(chat);
  activateChat(chat.id);
  $("#question").focus();
  return chat;
}

function closeChat(id, activateNeighbour = true) {
  const index = state.chats.findIndex((c) => c.id === id);
  if (index < 0) return;
  const [chat] = state.chats.splice(index, 1);
  chat.el.remove();
  if (!state.chats.length) {
    openChat(chat.docId);
    return;
  }
  if (activateNeighbour && state.activeId === id) {
    activateChat(state.chats[Math.min(index, state.chats.length - 1)].id);
  } else {
    renderTabs();
    saveChats();
  }
}

function activateChat(id) {
  if (!state.chats.length) {
    openChat(null);
    return;
  }
  const chat = state.chats.find((c) => c.id === id) ?? state.chats[state.chats.length - 1];
  state.activeId = chat.id;
  for (const other of state.chats) other.el.hidden = other !== chat;
  showDrug(chat.docId);
  const drug = state.drugs.find((d) => d.id === chat.docId);
  $("#chat-drug").textContent = drug ? drug.brand_name : "a medicine";
  $("#question").disabled = !drug;
  $("#ask-button").disabled = !drug || chat.busy;
  $("#downloads").hidden = !drug;
  renderTabs();
  saveChats();
}

function chatTitle(chat) {
  const drug = state.drugs.find((d) => d.id === chat.docId);
  const name = drug ? drug.brand_name : "New chat";
  const first = chat.log[0]?.question;
  return first ? `${name}: ${first}` : name;
}

function renderTabs() {
  const strip = $("#chat-tabs");
  strip.innerHTML = "";
  for (const chat of state.chats) {
    const tab = document.createElement("div");
    tab.className = "chat-tab";
    tab.setAttribute("role", "tab");
    tab.setAttribute("tabindex", chat.id === state.activeId ? "0" : "-1");
    tab.setAttribute("aria-selected", String(chat.id === state.activeId));
    tab.setAttribute("aria-controls", chat.el.id);
    tab.title = chatTitle(chat);
    tab.innerHTML = `${chat.busy ? '<span class="busy-dot" aria-label="Waiting for an answer"></span>' : ""}
      <span class="label">${escapeHtml(chatTitle(chat))}</span>
      <button type="button" class="close" aria-label="Close this chat">×</button>`;
    tab.addEventListener("click", (event) => {
      if (event.target.closest(".close")) closeChat(chat.id);
      else activateChat(chat.id);
    });
    tab.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); activateChat(chat.id); }
      if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
        const step = event.key === "ArrowRight" ? 1 : -1;
        const index = state.chats.indexOf(chat);
        const next = state.chats[(index + step + state.chats.length) % state.chats.length];
        activateChat(next.id);
        strip.querySelector('[aria-selected="true"]')?.focus();
      }
    });
    strip.append(tab);
  }
  strip.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest", inline: "nearest" });
}

// Chats are kept in this browser only, so a reload keeps the tabs.
function saveChats() {
  const saved = state.chats.map((c) => ({
    id: c.id, docId: c.docId, history: c.history,
    log: c.log.filter((entry) => entry.result || entry.error),
  }));
  remember("medhelp.chats", JSON.stringify({ activeId: state.activeId, chats: saved }));
}

function restoreChats() {
  let saved = null;
  try { saved = JSON.parse(recall("medhelp.chats") || "null"); } catch { saved = null; }
  const offered = new Set(state.drugs.map((d) => d.id));
  for (const item of saved?.chats ?? []) {
    if (!offered.has(item.docId)) continue;
    const chat = makeChat(item.docId, item.id);
    chat.history = item.history ?? [];
    chat.log = item.log ?? [];
    state.chats.push(chat);
    state.nextChatId = Math.max(state.nextChatId, item.id + 1);
    if (!chat.log.length) { renderEmptyChat(chat); continue; }
    for (const entry of chat.log) {
      addMessage(chat, "user", escapeHtml(entry.question));
      if (entry.result) addMessage(chat, "assistant", renderAnswer(entry.result));
      else addMessage(chat, "assistant error", escapeHtml(entry.error));
    }
  }
  if (!state.chats.length) {
    const remembered = Number(recall("medhelp.docId"));
    openChat(offered.has(remembered) ? remembered : state.drugs[0]?.id ?? null);
    return;
  }
  state.activeId = saved?.activeId ?? state.chats[state.chats.length - 1].id;
}

// ---------- chat ----------

function renderEmptyChat(chat) {
  const drug = state.drugs.find((d) => d.id === chat.docId);
  const messages = chat.el;
  if (!drug) {
    messages.innerHTML = '<div class="empty"><p>Add a monograph to start asking questions.</p></div>';
    return;
  }
  messages.innerHTML = `
    <div class="empty">
      <p>Ask anything about <strong>${escapeHtml(drug.brand_name)}</strong>. Answers come only from its
      product monograph, with the exact text they're based on.</p>
      <div class="suggestions">${SUGGESTIONS.map((s) => `<button type="button">${escapeHtml(s)}</button>`).join("")}</div>
    </div>`;
  messages.querySelectorAll(".suggestions button").forEach((button) => {
    button.addEventListener("click", () => ask(button.textContent));
  });
}

function addMessage(chat, className, html) {
  const messages = chat.el;
  messages.querySelector(".empty")?.remove();
  const element = document.createElement("div");
  element.className = `message ${className}`;
  element.innerHTML = html;
  messages.append(element);
  messages.scrollTop = messages.scrollHeight;
  return element;
}

function inlineMarkdown(text) {
  return text
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*\w])\*(?!\s)([^*]+?)\*(?!\w)/g, "$1<em>$2</em>");
}

// Small Markdown subset for answers: paragraphs, bullet/numbered lists, bold, italics.
// Input must already be HTML-escaped.
function renderMarkdown(text) {
  let html = "";
  let list = null;
  let paragraph = [];
  const flushParagraph = () => {
    if (paragraph.length) html += `<p>${inlineMarkdown(paragraph.join(" "))}</p>`;
    paragraph = [];
  };
  const closeList = () => {
    if (list) html += `</${list}>`;
    list = null;
  };
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    const bullet = line.match(/^[-*•▪]\s+(.*)/);
    const numbered = line.match(/^\d+[.)]\s+(.*)/);
    if (bullet || numbered) {
      flushParagraph();
      const type = bullet ? "ul" : "ol";
      if (list !== type) { closeList(); html += `<${type}>`; list = type; }
      html += `<li>${inlineMarkdown((bullet || numbered)[1])}</li>`;
    } else if (!line) {
      flushParagraph();
      closeList();
    } else if (/^#{1,6}\s/.test(line)) {
      flushParagraph();
      closeList();
      html += `<p><strong>${inlineMarkdown(line.replace(/^#+\s*/, ""))}</strong></p>`;
    } else {
      closeList();
      paragraph.push(line);
    }
  }
  flushParagraph();
  closeList();
  return html;
}

// A table row arrives as '| Pancreatitis: ... | | | ✓ Stop taking drug |'; show its filled cells only.
function readableQuote(quote) {
  if (!quote.startsWith("|")) return quote.replace(/^[-•]\s+/, "");
  return quote.split("|").map((cell) => cell.trim()).filter(Boolean).join("  →  ");
}

function renderAnswer(result) {
  const id = ++state.messageCount;
  // Put a numbered marker after each cited piece of text, before any trailing whitespace.
  let text = "";
  for (const segment of result.segments) {
    const markers = segment.sources.map((n) => `⟦${n}⟧`).join("");
    text += markers ? segment.text.replace(/(\s*)$/, `${markers}$1`) : segment.text;
  }
  if (!result.segments.length) text = result.answer;

  let html = renderMarkdown(escapeHtml(text.trim())).replace(
    /⟦(\d+)⟧/g,
    (_, n) => `<sup class="cite"><a href="#src-${id}-${n}" title="Source ${n}">${n}</a></sup>`,
  );

  const doc = result.document ?? {};
  if (result.sources.length) {
    const items = result.sources.map((source, index) => {
      const quote = readableQuote(source.quote);
      const audience = { patient: "Patient leaflet", professional: "For healthcare professionals", scientific: "Scientific information" }[source.part];
      const page = source.page
        ? `<a href="/download/${Number(doc.id)}/pdf?view#page=${Number(source.page)}" target="_blank" rel="noopener">Open PDF at page ${Number(source.page)}</a>`
        : "";
      return `<li id="src-${id}-${index + 1}">
          <blockquote>${escapeHtml(quote.length > 700 ? `${quote.slice(0, 700)}...` : quote)}</blockquote>
          <div class="where">${[audience, source.section?.split(" > ").slice(1).join(" > ")].filter(Boolean).map(escapeHtml).join(" · ")}${page && ` · ${page}`}</div>
        </li>`;
    }).join("");
    html += `<details class="sources" open><summary>What the monograph says (${result.sources.length})</summary><ol>${items}</ol></details>`;
  }
  if (doc.version_date) {
    const original = /^https:\/\/pdf\.hres\.ca\//.test(doc.source_url ?? "")
      ? ` · <a href="${escapeHtml(doc.source_url)}" target="_blank" rel="noopener">Original on Health Canada</a>` : "";
    html += `<div class="provenance">${escapeHtml(doc.brand_name)} monograph dated ${escapeHtml(doc.version_date)}${original}</div>`;
  }

  if (result.removed?.length) {
    const count = result.removed.length;
    html += `<div class="uncited">${count} statement${count === 1 ? " was" : "s were"} left out because ${count === 1 ? "it" : "they"} couldn't be matched to the monograph.</div>`;
  }
  // Chats saved before answers were checked in code still carry these.
  if (result.uncited?.length) {
    const count = result.uncited.length;
    html += `<details class="uncited">
        <summary>${count} statement${count === 1 ? "" : "s"} in this answer ${count === 1 ? "isn't" : "aren't"} linked to a quote from the monograph</summary>
        <ul>${result.uncited.map((s) => `<li>${escapeHtml(s)}</li>`).join("")}</ul>
      </details>`;
  }

  if (result.unverified_quotes?.length) {
    const count = result.unverified_quotes.length;
    html += `<details class="uncited">
        <summary>${count} quote${count === 1 ? "" : "s"} the AI gave couldn't be found in the monograph and ${count === 1 ? "was" : "were"} removed</summary>
        <ul>${result.unverified_quotes.map((q) => `<li>"${escapeHtml(q)}"</li>`).join("")}</ul>
      </details>`;
  }

  const who = result.provider === "gemini" ? "Gemini" : "Claude";
  let price = "";
  if (result.cost_usd !== undefined) price = result.provider === "gemini" ? " · free" : ` · $${result.cost_usd.toFixed(3)}`;
  html += `<div class="answered-by">Written by AI, which can make mistakes · ${who} (${escapeHtml(result.model)})${price}</div>`;
  return html;
}

async function ask(question) {
  question = question.trim();
  const chat = activeChat();
  if (!question || !chat || chat.busy || !chat.docId) return;
  if (!state.provider) {
    addMessage(chat, "assistant error", "No AI is set up yet. Add GEMINI_API_KEY or ANTHROPIC_API_KEY to the .env file and restart the app.");
    return;
  }
  chat.busy = true;
  $("#ask-button").disabled = true;
  $("#question").value = "";

  addMessage(chat, "user", escapeHtml(question));
  const pending = addMessage(chat, "assistant pending", "Looking it up in the monograph. This usually takes 3 to 10 seconds...");
  const entry = { question };
  chat.log.push(entry);
  renderTabs();

  try {
    const result = await api("/api/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ doc_id: chat.docId, question, history: chat.history, provider: state.provider }),
    });
    pending.className = "message assistant";
    pending.innerHTML = renderAnswer(result);
    chat.history.push({ question, answer: result.answer });
    entry.result = result;
    showBudget(result.total_spent_usd, result.budget_usd);
  } catch (error) {
    pending.className = "message assistant error";
    pending.textContent = error.message;
    entry.error = error.message;
  } finally {
    chat.busy = false;
    if (state.activeId === chat.id) $("#ask-button").disabled = !chat.docId;
    // Start reading at the question, not at the end of a long answer.
    const asked = pending.previousElementSibling ?? pending;
    chat.el.scrollTop = asked.offsetTop - chat.el.offsetTop - 8;
    renderTabs();
    saveChats();
  }
}

// ---------- adding monographs ----------

function trackJob(job, onFinish = () => {}) {
  const item = document.createElement("li");
  $("#jobs").prepend(item);
  const render = (current) => {
    item.className = current.status;
    item.innerHTML = `<span class="label">${escapeHtml(current.label)}</span>${escapeHtml(current.message)}`;
  };
  render(job);
  if (!job.id || job.status === "error") return;

  const poll = async () => {
    try {
      const current = await api(`/api/jobs/${job.id}`);
      render(current);
      if (current.status === "done") {
        await loadDrugs(current.doc_id);
        onFinish(current);
        return;
      }
      if (current.status === "error") {
        onFinish(current);
        return;
      }
    } catch (error) {
      render({ ...job, status: "error", message: error.message });
      onFinish({ status: "error" });
      return;
    }
    setTimeout(poll, 2000);
  };
  setTimeout(poll, 1500);
}

async function search(event) {
  event.preventDefault();
  const query = $("#search-input").value.trim();
  const status = $("#search-status");
  const list = $("#search-results");
  list.innerHTML = "";
  if (query.length < 2) {
    status.textContent = "Type a name or DIN first.";
    return;
  }
  status.textContent = "Searching Health Canada...";
  let data;
  try {
    data = await api(`/api/search?q=${encodeURIComponent(query)}`);
  } catch (error) {
    status.textContent = error.message;
    return;
  }
  if ($("#search-input").value.trim() !== query) return;  // something else was typed meanwhile
  if (!data.results.length) {
    status.textContent = "Nothing found. Try the brand name printed on the box, or the 8-digit DIN.";
    return;
  }
  const count = data.total > data.results.length ? `First ${data.results.length} of ${data.total}` : `${data.total}`;
  status.textContent = `${count} on Health Canada. `
    + (PUBLIC ? `Get PDF opens the official monograph, if there is one. You can only ask questions about the ${state.drugs.length} medicines on this site's own list; clear the search box to see them.`
      : "Get PDF opens the official monograph, if there is one. Add lets you ask questions about it.");
  for (const product of data.results) {
    const item = document.createElement("li");
    item.innerHTML = `
      <div>
        <div class="name">${escapeHtml(product.brand_name)}</div>
        <div class="meta">DIN ${escapeHtml(product.din)} · ${escapeHtml(product.company)}${product.marketed ? "" : " · no longer sold"}</div>
      </div>
      <div class="actions"><a href="/monograph/${Number(product.drug_code)}" target="_blank" rel="noopener">Get PDF</a></div>`;
    const actions = item.querySelector(".actions");
    if (product.doc_id) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = "Ask";
      button.addEventListener("click", () => selectDrug(product.doc_id));
      actions.append(button);
    } else if (!PUBLIC) {
      actions.append(addButton(product));
    }
    list.append(item);
  }
}

function addButton(product) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = "Add";
  button.addEventListener("click", async () => {
    button.disabled = true;
    button.textContent = "Adding...";
    const finish = (added) => {
      button.textContent = added ? "Added" : "Add";
      button.disabled = added;
    };
    try {
      const job = await api("/api/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ din: product.din }),
      });
      trackJob(job, (finished) => finish(finished.status === "done"));
    } catch (error) {
      finish(false);
      $("#search-status").textContent = error.message;
    }
  });
  return button;
}

async function upload(event) {
  event.preventDefault();
  const input = $("#upload-input");
  if (!input.files.length) return;
  const form = new FormData();
  form.append("pdf", input.files[0]);
  const button = event.submitter || $("#upload-form button");
  button.disabled = true;
  try {
    trackJob(await api("/api/upload", { method: "POST", body: form }));
    input.value = "";
  } catch (error) {
    trackJob({ id: null, label: "Upload", status: "error", message: error.message });
  } finally {
    button.disabled = false;
  }
}

// ---------- wiring ----------

$("#search-input").addEventListener("input", () => {
  renderDrugList();
  $("#search-results").innerHTML = "";
  $("#search-status").textContent = $("#drug-list").hidden
    ? "Not in the list above. Press Search to look on Health Canada."
    : "Can't see yours? Type its name or DIN and press Search.";
});
$("#new-chat").addEventListener("click", () => openChat(state.docId));
$("#ask-form").addEventListener("submit", (event) => { event.preventDefault(); ask($("#question").value); });
$("#question").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    ask($("#question").value);
  }
});
$("#search-form").addEventListener("submit", search);
// Uploading is left out of the public site.
$("#upload-form")?.addEventListener("submit", upload);

loadBudget();
loadProviders();
loadDrugs().catch((error) => { $("#chat-panels").textContent = error.message; });
