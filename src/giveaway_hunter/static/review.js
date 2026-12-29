// Only explicit requests can inspect a public page. No review control opens an
// entry page, prepares a handoff, or grants verification from extracted text.
function ruleSummary(signals) {
  return definition([
    ["OPENS LOCALLY", date(signals.start)],
    ["ENTRY ROUTE", signals.route || "unknown"],
    ["PURCHASE", signals.purchase || "unknown"],
    ["MARKETING OPT-IN", signals.marketing || "unknown"],
    ["AUTOMATED ENTRY", signals.automation || "unknown"],
    ["THIRD-PARTY ENTRY", signals.third_party || "unknown"],
  ]);
}

function reviewInput(label, value = "", type = "text") {
  const field = node(type === "textarea" ? "textarea" : "input");
  if (type !== "textarea") field.type = type;
  field.value = value ?? "";
  field.autocomplete = "off";
  return append(node("label", label), field);
}

function renderInterests(profile) {
  const weights = $("#interests");
  weights.replaceChildren();
  const categories = new Set([...(state.schema.prize_categories || []), ...Object.keys(profile.categories || {})]);
  for (const key of [...categories].sort()) {
    const title = key === "gpus" ? "GPUs" : labels(key).replace(/^./, (c) => c.toUpperCase());
    const importance = profile.categories?.[key] ?? 0.25;
    const wrapper = reviewInput(title, Number((importance * 100).toFixed(6)), "number");
    const input = $("input", wrapper);
    input.dataset.category = key;
    input.dataset.initial = input.value;
    input.min = "0";
    input.max = "100";
    input.step = "any";
    input.required = true;
    weights.append(wrapper);
  }
  $("#likes").value = (profile.keywords || []).join("\n");
  $("#dislikes").value = (profile.negative_keywords || []).join("\n");
}

function saveInterests(event) {
  event.preventDefault();
  const current = state.overview.profile;
  const categories = new Map(Object.entries(current.categories || {}));
  for (const input of $$("#interests input")) {
    if (input.value !== input.dataset.initial)
      categories.set(input.dataset.category, input.valueAsNumber / 100);
  }
  const phrases = (id) => [...new Set($(id).value.split("\n").map((s) => s.trim()).filter(Boolean))];
  const profile = {categories: Object.fromEntries(categories),
    keywords: phrases("#likes"), negative_keywords: phrases("#dislikes")};
  run(() => mutate("/api/v1/profile", {profile, version: current.version}, "PUT",
    "Save prize interests and update the ranking? This invalidates prepared entry reviews."));
}

function mailReference(record) {
  const c = record.candidate;
  const box = node("details", undefined, "mail-reference");
  const label = reviewInput("Saved rules", c.rules_text, "textarea");
  const source = $("textarea", label);
  source.readOnly = true;
  source.rows = 10;
  const hint = node("p", "Select the passage with the address, card wording and size, handwriting, envelope and both postmark and arrival deadlines. The download includes the exact selection.", "small muted");
  hint.setAttribute("role", "status");
  const download = button("Download selected instructions", () => {
    if (state.current !== record || state.observed.get(record.id)?.version > record.version)
      throw new Error("Reopen the current opportunity before copying instructions.");
    const selection = source.value.slice(source.selectionStart, source.selectionEnd);
    if (!selection.trim()) {
      hint.textContent = "Select the mail-in section of the saved rules first.";
      source.focus();
      return;
    }
    const lines = [c.title, c.sponsor, c.rules_url, "",
      "Check the address and the card and envelope requirements before sending.",
      "Confirm the postmark and delivery dates separately. Check whether an online entry counts toward the same limit.",
      "", "Selected official rules", "", selection, ""];
    const anchor = node("a");
    anchor.href = URL.createObjectURL(new Blob([lines.join("\n")], {type: "text/plain;charset=utf-8"}));
    anchor.download = "mail-in-instructions.txt";
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(anchor.href), 1000);
  });
  return append(box, node("summary", "Mail-in reference"), hint, label, download);
}

function previewTable(record, changes) {
  const original = record.candidate;
  const format = (value) => {
    if (Array.isArray(value)) return value.join(" · ") || "None recorded";
    if (typeof value === "boolean") return value ? "Yes" : "No";
    return value == null || value === "" ? "Unknown" : String(value);
  };
  const table = node("div", undefined, "table-scroll changes");
  const rows = [];
  const group = ["entry_limit", "entry_frequency", "limit_scope", "entry_timezone"];
  const limit = (item) => [limitText(item), item.entry_timezone].filter(Boolean).join(" · ");
  rows.push(["Entry limit", limit(original), limit({ ...original, ...changes })]);
  for (const [key, value] of Object.entries(changes)) {
    if (group.includes(key) || key === "rules_text") continue;
    if (json(original[key]) === json(value)) continue;
    const label = ({msrp: "Retail value", rules_url: "Rules URL", source_urls: "Sources",
      deadline: "Closes locally"})[key] || labels(key).replace(/^./, (c) => c.toUpperCase());
    const display = key === "deadline" ? date : format;
    rows.push([label, display(original[key]), display(value)]);
  }
  fillTable(table, ["Fact", "Saved", "Proposed"], rows);
  return table;
}

function compareRules(record) {
  const c = record.candidate;
  const path = "/api/v1/candidates/" + encodeURIComponent(record.id);
  const box = node("details", undefined, "rules-tool");
  const urlLabel = reviewInput("Official rules URL", c.rules_url, "url");
  const copyLabel = reviewInput("Copied rules text", "", "textarea");
  const url = $("input", urlLabel), copy = $("textarea", copyLabel);
  url.maxLength = 4096;
  url.placeholder = "https://…";
  copy.rows = 4;
  copy.maxLength = 250000;
  copy.placeholder = "Paste the official terms here for a private, offline comparison.";
  const output = node("div", undefined, "rules-preview");
  const status = node("p", "", "small muted");
  status.setAttribute("role", "status");
  let revision = 0;
  const reset = () => {
    revision++;
    output.replaceChildren();
    status.textContent = "";
  };
  url.addEventListener("input", reset);
  copy.addEventListener("input", reset);

  async function inspect(mode) {
    const listing = mode === "listing", pasted = mode === "paste";
    const target = listing ? c.url : url.value.trim();
    if (!target || (!listing && !url.reportValidity()))
      throw new Error("Supply the official rules URL for this draw.");
    if (pasted && !copy.value.trim()) throw new Error("Paste the rules text first.");
    if (!pasted && !window.confirm(
      "I checked that this page permits automated reading. Read the public page at " +
      target + "? The hunter respects robots.txt and does not follow page links or submit anything.",
    )) return;
    reset();
    const ticket = revision;
    const request = { url: target, version: record.version };
    if (listing) request.listing = true;
    if (pasted) request.text = copy.value;
    else request.read_public = true;
    status.textContent = pasted ? "Reading copied rules…" : "Checking the public page…";
    const current = () => revision === ticket && state.current === record && box.isConnected;
    let result;
    try {
      result = await api(path + "/rules-preview", { method: "POST", body: request });
    } catch (error) {
      if (!current()) return;
      status.textContent = error.message;
      return;
    }
    if (!current()) return;
    if (result.id !== record.id || result.version !== record.version ||
        state.observed.get(record.id)?.version > record.version) {
      status.textContent = "The opportunity changed. Reopen its details.";
      return;
    }
    if (listing) {
      if (result.suggested_rules_url) url.value = result.suggested_rules_url;
      status.textContent = result.suggested_rules_url
        ? "Possible link found. Check the domain before reading the rules."
        : "No rules link found. Supply the URL and paste the terms.";
      url.focus();
      return;
    }
    const changes = result.changes;
    status.textContent = "Preview only. Check each change against the source. Nothing saved.";
    const save = button("Save unverified facts", async () => {
      if (!current() || state.observed.get(record.id)?.version > record.version)
        throw new Error("Reopen the current opportunity and compare the rules again.");
      await mutate(path, { candidate: changes, version: record.version }, "PATCH",
        "Save the proposed facts and replace the previous source text? This returns the opportunity to discovered and clears verification and prefill permission.",
        record.id);
    }, "primary");
    append(output,
      ruleSummary(result.rule_signals),
      previewTable(record, changes),
      append(node("details"), node("summary", "Compare source text"),
        append(node("div", undefined, "source-pair"),
          append(node("div"), node("h3", "Saved"), node("pre", c.rules_text || "No saved text", "rules-text")),
          append(node("div"), node("h3", "Proposed"), node("pre", changes.rules_text, "rules-text")))),
      save,
    );
    status.tabIndex = -1;
    status.focus();
  }

  return append(box,
    node("summary", "Compare official rules"),
    node("p", "Paste the official terms, or check a public page after reviewing its access policy. Use pasted text for manual-only sites.", "small muted"),
    append(node("div", undefined, "listing-ref"),
      node("span", c.url), button("Find rules link", () => inspect("listing"))),
    urlLabel, copyLabel,
    append(node("div", undefined, "preview-actions"),
      button("Preview pasted rules", () => inspect("paste"), "primary"),
      button("Read public rules", () => inspect("public"))),
    status, output,
  );
}

// Checking a saved source is a separate manual action from extracting it.
function checkFacts(record) {
  const c = record.candidate;
  const block = node("details", undefined, "fact-check");
  const form = node("form");
  const grid = node("div", undefined, "fact-fields");
  const fields = {};
  function field(key, label, value, type = "text", required = true) {
    const wrapper = reviewInput(label, value, type);
    const input = $("input", wrapper);
    input.required = required;
    if (type === "number") input.min = "0";
    fields[key] = input;
    grid.append(wrapper);
    return input;
  }
  function choices(key, label, values, selected) {
    const select = node("select");
    for (const [code, name] of Object.entries(values)) {
      const option = node("option", name);
      option.value = code;
      select.append(option);
    }
    select.value = selected ?? "";
    select.required = true;
    fields[key] = select;
    grid.append(append(node("label", label), select));
  }
  field("sponsor", "Sponsor", c.sponsor);
  field("sponsor_domain", "Sponsor domain", c.sponsor_domain);
  field("countries", "Countries (codes)", (c.countries || []).join(", ")).placeholder = "US, CA";
  field("minimum_age", "Minimum age", c.minimum_age, "number").max = "120";
  field("regions", "Allowed regions", (c.regions || []).join(", "), "text", false);
  field("excluded_regions", "Excluded regions", (c.excluded_regions || []).join(", "), "text", false);
  field("entry_limit", "Entry limit", c.entry_limit, "number").min = "1";
  choices("entry_frequency", "Entry period", { "": "Choose…", single: "Entire draw",
    "calendar-day": "Calendar day", "rolling-24h": "Rolling 24 hours", weekly: "Week" },
    c.entry_limit == null ? "" : c.entry_frequency);
  choices("limit_scope", "Applies to", { person: "Person", household: "Household" }, c.limit_scope);
  const zone = field("entry_timezone", "Daily reset zone", c.entry_timezone, "text", false);
  zone.placeholder = "America/New_York";
  const daily = () => {
    zone.required = fields.entry_frequency.value === "calendar-day";
    zone.disabled = !zone.required;
  };
  daily();
  field("deadline", "Closing time with offset", c.deadline).placeholder = "2030-12-31T23:59:00-05:00";
  field("useful_value", "Personal value", c.useful_value, "number", false).step = "0.01";
  field("effort_minutes", "Minutes to enter", c.effort_minutes, "number").step = "any";
  const sponsor = reviewInput("I checked the sponsor and its domain.", "", "checkbox");
  const rules = reviewInput("I checked the official rules, eligibility, free entry method, required actions and limits.", "", "checkbox");
  for (const label of [sponsor, rules]) {
    label.className = "check";
    const input = $("input", label);
    input.required = true;
    label.prepend(input);
  }
  grid.addEventListener("input", () => {
    daily();
    $("input", sponsor).checked = $("input", rules).checked = false;
  });
  const save = node("button", "Save checked facts", "primary");
  save.type = "submit";
  append(form, grid,
    node("p", "Use commas for lists. Leave regions blank only if no restriction applies. For other conditions use the structured facts below.", "small muted"),
    sponsor, rules, save);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    run(async () => {
      if (!form.reportValidity() || !form.isConnected || state.current !== record) return;
      const facts = {};
      for (const [key, input] of Object.entries(fields)) {
        const value = input.value.trim();
        if (input.type === "number") facts[key] = value ? input.valueAsNumber : null;
        else if (["countries", "regions", "excluded_regions"].includes(key))
          facts[key] = value.split(",").map((x) => x.trim()).filter(Boolean);
        else facts[key] = input.disabled ? null : value;
      }
      if (!/T\d\d:\d\d.*(?:Z|[+-]\d\d:\d\d)$/i.test(facts.deadline) || !validTime(facts.deadline))
        throw new Error("Use an explicit time and offset, such as 2030-12-31T23:59:00-05:00.");
      facts.rules_verified = $("input", rules).checked;
      facts.sponsor_verified = $("input", sponsor).checked;
      await mutate("/api/v1/candidates/" + encodeURIComponent(record.id),
        { candidate: facts, version: record.version }, "PATCH",
        "Record your checks and return this opportunity to discovered? This does not prepare or submit an entry.",
        record.id);
    });
  });
  return append(block, node("summary", "Confirm sponsor and rules"),
    node("p", "Compare the saved source with each field. Use the sponsor’s domain, which can differ from the listing website.", "small muted"),
    append(node("div", undefined, "fact-review-content"), form,
      append(node("section"), node("h3", "Saved rules"),
        node("p", c.rules_url, "small"), node("pre", c.rules_text, "rules-text"))));
}
