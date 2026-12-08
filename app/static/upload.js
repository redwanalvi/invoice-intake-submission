const form = document.querySelector("#upload");
const fileInput = document.querySelector("#file");
const submit = form.querySelector("button");
const list = document.querySelector("#batch-files");
const progress = document.querySelector("#batch-progress");
const documents = document.querySelector("#documents");
let active = false;
let rows = [];

function label(row, status, tone, detail = "") {
  row.status.textContent = status;
  row.status.className = `badge ${tone}`;
  row.detail.textContent = detail;
}

fileInput.addEventListener("change", () => {
  list.replaceChildren();
  rows = Array.from(fileInput.files, (file) => {
    const item = document.createElement("li");
    const filename = document.createElement("strong");
    const status = document.createElement("span");
    const time = document.createElement("span");
    const detail = document.createElement("p");
    const link = document.createElement("a");
    filename.textContent = file.name;
    time.className = "muted";
    detail.className = "muted";
    item.append(filename, status, time, detail, link);
    list.append(item);
    const row = { file, status, time, detail, link };
    label(row, "Waiting", "neutral");
    return row;
  });
  progress.hidden = true;
});

function showTime(row, start, completed = false) {
  const seconds = ((performance.now() - start) / 1000).toFixed(1);
  row.time.textContent = completed ? `Request took ${seconds} s` : `${seconds} s elapsed`;
}

function preventClose(event) {
  event.preventDefault();
  event.returnValue = true;
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (active || rows.length === 0) return;
  active = true;
  fileInput.disabled = true;
  submit.disabled = true;
  window.addEventListener("beforeunload", preventClose);
  progress.hidden = false;
  let complete = 0;
  progress.textContent = `0 of ${rows.length} requests finished`;

  try {
    for (const row of rows) {
      const start = performance.now();
      label(row, "Processing", "neutral busy");
      showTime(row, start);
      const timer = setInterval(() => showTime(row, start), 200);
      try {
        const body = new FormData();
        body.append("file", row.file);
        const response = await fetch(form.action, {
          method: "POST",
          body,
          headers: { Accept: "application/json" },
        });
        const result = await response.json();
        if (!response.ok) {
          const message = result.detail?.message || result.detail;
          label(row, "Processing failed", "danger",
            typeof message === "string" ? message : "The upload could not be accepted.");
        } else {
          const detail = [
            result.already_received ? "This file was already received." : "",
            result.reason,
            result.accounting_id ? `Accounting ID ${result.accounting_id}.` : "",
          ].filter(Boolean).join(" ");
          label(row, result.status, result.tone, detail);
          row.link.href = result.review_url;
          row.link.textContent = result.status === "Registered" ? "View invoice" : "Open review";
          documents.innerHTML = result.documents_html;
        }
      } catch {
        label(row, "Result unavailable", "danger",
          "The request was interrupted. Check the document list before trying again.");
      } finally {
        clearInterval(timer);
        showTime(row, start, true);
        complete += 1;
        progress.textContent = `${complete} of ${rows.length} requests finished`;
      }
    }
  } finally {
    active = false;
    fileInput.disabled = false;
    submit.disabled = false;
    form.reset();
    rows = [];
    window.removeEventListener("beforeunload", preventClose);
  }
});
