"use strict";

const state = {
  drugs: [],
  providers: [],
  provider: null,
  docId: null,
  history: [],      // [{question, answer}] for the current chat
  busy: false,
  messageCount: 0,
};

const SUGGESTIONS = [
  "What is this medicine used for?",
  "What should I do if I miss a dose?",
  "What are the common side effects?",
  "Can I drink alcohol while taking it?",
];

const SOURCE_LABELS = { health_canada: "Health Canada", local: "Local file", upload: "Uploaded PDF" };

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
  $("#budget").textContent = `Spent $${spent.toFixed(2)} of $${budget.toFixed(2)}`;
}

async function loadBudget() {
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
  const select = $("#drug-select");
  select.innerHTML = "";
  if (!state.drugs.length) {
    select.innerHTML = '<option value="">No monographs yet: add one below</option>';
    select.disabled = true;
    selectDrug(null);
    return;
  }
  select.disabled = false;
  for (const drug of state.drugs) {
    const option = document.createElement("option");
    option.value = drug.id;
    option.textContent = drug.ingredients ? `${drug.brand_name} (${drug.ingredients})` : drug.brand_name;
    select.append(option);
  }
  const wanted = [selectId, state.docId, Number(recall("medhelp.docId"))]
    .find((id) => id && state.drugs.some((d) => d.id === id));
  const id = wanted ?? state.drugs[0].id;
  select.value = id;
  if (id !== state.docId) selectDrug(id);
}

function selectDrug(id) {
  state.docId = id;
  state.history = [];
  const drug = state.drugs.find((d) => d.id === id);
  if (id) remember("medhelp.docId", id);

  $("#chat-drug").textContent = drug ? drug.brand_name : "a medicine";
  $("#question").disabled = !drug;
  $("#ask-button").disabled = !drug;
  $("#downloads").hidden = !drug;

  const details = $("#drug-details");
  details.innerHTML = "";
  if (drug) {
    const rows = [
      ["Ingredient", drug.ingredients],
      // Title-page text is sometimes a long run-on line; only show it when it reads like a name.
      ["Common name", drug.proper_name && drug.proper_name.length <= 60 ? drug.proper_name : null],
      ["DIN", drug.din],
      ["Source", SOURCE_LABELS[drug.source] || drug.source],
      ["File", drug.filename],
    ];
    for (const [label, value] of rows) {
      if (!value) continue;
      details.insertAdjacentHTML("beforeend", `<dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd>`);
    }
    for (const kind of ["pdf", "json", "md"]) $(`#dl-${kind}`).href = `/download/${drug.id}/${kind}`;
  }
  renderEmptyChat();
}

// ---------- chat ----------

function renderEmptyChat() {
  const drug = state.drugs.find((d) => d.id === state.docId);
  const messages = $("#messages");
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

function addMessage(className, html) {
  const messages = $("#messages");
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

  if (result.sources.length) {
    const items = result.sources.map((source, index) => {
      const where = source.location === "section"
        ? source.section
        : [source.location, source.section].filter(Boolean).join(" · ");
      const quote = source.quote.length > 700 ? `${source.quote.slice(0, 700)}...` : source.quote;
      return `<li id="src-${id}-${index + 1}">
          <div class="where">${escapeHtml(where || "Monograph")}</div>
          <blockquote>${escapeHtml(quote)}</blockquote>
        </li>`;
    }).join("");
    html += `<details class="sources"><summary>Sources from the monograph (${result.sources.length})</summary><ol>${items}</ol></details>`;
  }

  if (result.uncited.length) {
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
  const price = result.provider === "gemini" ? "free" : `$${result.cost_usd.toFixed(3)}`;
  html += `<div class="answered-by">Answered by ${who} (${escapeHtml(result.model)}) · ${price}</div>`;
  return html;
}

async function ask(question) {
  question = question.trim();
  if (!question || state.busy || !state.docId) return;
  if (!state.provider) {
    addMessage("assistant error", "No AI is set up yet. Add GEMINI_API_KEY or ANTHROPIC_API_KEY to the .env file and restart the app.");
    return;
  }
  state.busy = true;
  $("#ask-button").disabled = true;
  $("#question").value = "";

  addMessage("user", escapeHtml(question));
  const pending = addMessage("assistant pending", "Reading the monograph...");
  const docId = state.docId;

  try {
    const result = await api("/api/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ doc_id: docId, question, history: state.history, provider: state.provider }),
    });
    if (docId !== state.docId) return;  // the person switched medicine while waiting
    pending.className = "message assistant";
    pending.innerHTML = renderAnswer(result);
    state.history.push({ question, answer: result.answer });
    showBudget(result.total_spent_usd, result.budget_usd);
  } catch (error) {
    pending.className = "message assistant error";
    pending.textContent = error.message;
  } finally {
    state.busy = false;
    $("#ask-button").disabled = !state.docId;
    $("#messages").scrollTop = $("#messages").scrollHeight;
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
  if (!query) return;
  status.textContent = "Searching Health Canada...";
  try {
    const data = await api(`/api/search?q=${encodeURIComponent(query)}`);
    if (!data.results.length) {
      status.textContent = "No products found. Try the brand name printed on the box, or the 8-digit DIN.";
      return;
    }
    status.textContent = data.total > data.results.length
      ? `Showing ${data.results.length} of ${data.total} products. Add the brand name or DIN to narrow it down.`
      : `${data.total} product${data.total === 1 ? "" : "s"} found.`;
    for (const product of data.results) {
      const item = document.createElement("li");
      item.innerHTML = `
        <div>
          <div class="name">${escapeHtml(product.brand_name)}</div>
          <div class="meta">DIN ${escapeHtml(product.din)} · ${escapeHtml(product.company)}</div>
        </div>`;
      const button = document.createElement("button");
      button.type = "button";
      if (product.in_library) {
        button.textContent = "Open";
        button.className = "secondary";
        button.addEventListener("click", () => {
          const drug = state.drugs.find((d) => d.din === product.din);
          if (drug) { $("#drug-select").value = drug.id; selectDrug(drug.id); }
        });
      } else {
        button.textContent = "Add";
        button.addEventListener("click", async () => {
          button.disabled = true;
          button.textContent = "Adding...";
          try {
            const job = await api("/api/fetch", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ drug_code: product.drug_code, brand_name: product.brand_name, din: product.din }),
            });
            trackJob(job, (finished) => {
              const added = finished.status === "done";
              button.textContent = added ? "Added" : "Add";
              button.className = added ? "secondary" : "";
              button.disabled = added;
            });
          } catch (error) {
            button.disabled = false;
            button.textContent = "Add";
            status.textContent = error.message;
          }
        });
      }
      item.append(button);
      list.append(item);
    }
  } catch (error) {
    status.textContent = error.message;
  }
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

document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((t) => {
      t.classList.toggle("active", t === tab);
      t.setAttribute("aria-selected", String(t === tab));
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.hidden = panel.dataset.panel !== tab.dataset.tab;
    });
  });
});

$("#drug-select").addEventListener("change", (event) => selectDrug(Number(event.target.value)));
$("#new-chat").addEventListener("click", () => selectDrug(state.docId));
$("#ask-form").addEventListener("submit", (event) => { event.preventDefault(); ask($("#question").value); });
$("#question").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    ask($("#question").value);
  }
});
$("#search-form").addEventListener("submit", search);
$("#upload-form").addEventListener("submit", upload);

loadBudget();
loadProviders();
loadDrugs().catch((error) => { $("#messages").textContent = error.message; });
