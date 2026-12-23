// The pages work without this file. It fits email previews to their length, shows an edit while it is typed,
// says when the team has something new, and tells people that a long step is running.
"use strict";

function fit(frame) {
  const page = frame.contentDocument && frame.contentDocument.documentElement;
  if (!page) return;
  frame.style.height = "0";
  frame.style.height = page.scrollHeight + "px";
}

function fitAll(root) {
  for (const frame of root.querySelectorAll(".window.email iframe")) {
    frame.addEventListener("load", () => fit(frame));
    fit(frame);
  }
  for (const choice of root.querySelectorAll(".window.email > input")) {
    choice.addEventListener("change", () => fitAll(choice.parentElement));
  }
}

// Edit form: draw the message again shortly after each change. Nothing is saved.
function livePreview(form) {
  const shown = form.querySelector("[data-shown]");
  let timer, latest = 0;
  form.addEventListener("input", (event) => {
    if (shown.contains(event.target)) return;
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const mine = ++latest;
      const reply = await fetch(form.dataset.preview, { method: "POST", body: new URLSearchParams(new FormData(form)) });
      if (!reply.ok || mine !== latest) return;
      const narrow = shown.querySelector(".narrow:checked") !== null;
      shown.innerHTML = await reply.text();
      const phone = shown.querySelector(".narrow");
      if (narrow && phone) phone.checked = true;
      fitAll(shown);
    }, 350);
  });
}

// Steps that wait for a language model take minutes: say so, and count.
function busy(form) {
  form.addEventListener("submit", (event) => {
    const pressed = event.submitter;
    if (!pressed || pressed.dataset.quick !== undefined) return;
    const started = Date.now();
    const note = document.createElement("p");
    note.className = "at-work";
    note.setAttribute("role", "status");
    const tell = () => {
      const seconds = Math.round((Date.now() - started) / 1000);
      const clock = Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
      note.textContent = `${pressed.dataset.busy || form.dataset.busy} (${clock})`;
    };
    tell();
    setInterval(tell, 1000);
    pressed.after(note);
    // Disabled only after the browser has read the form, or the pressed button's own value would be lost.
    setTimeout(() => { for (const b of form.querySelectorAll("button")) b.disabled = true; });
  });
}

// Ask now and then whether something new has arrived. The page follows on its own, unless someone is in the
// middle of something: writing, or deciding on the message in front of them.
function watch(marker) {
  const interval = marker.dataset.working !== undefined ? 4000 : 30000;
  setInterval(async () => {
    if (document.hidden) return;
    const reply = await fetch(marker.dataset.pulse).catch(() => null);
    if (!reply || !reply.ok) return;
    const now = await reply.json();
    if (now.stamp === marker.dataset.stamp) return;
    const deciding = marker.dataset.follow === undefined && document.querySelector(".review");
    if (!deciding && !document.querySelector("details[open], input:focus, textarea:focus")) {
      location.reload();
      return;
    }
    marker.dataset.stamp = now.stamp;
    if (document.querySelector(".news")) return;
    const news = document.createElement("div");
    news.className = "told news";
    news.setAttribute("role", "status");
    news.innerHTML = "<p>Something new has arrived.</p><button type=\"button\">Show it</button>";
    news.querySelector("button").addEventListener("click", () => location.assign(location.pathname));
    document.querySelector("main").before(news);
  }, interval);
}

// The interview, while the team works on what comes next: count the time, show what it has read, and go on
// when it is done.
function wait(page) {
  const clock = page.querySelector("[data-clock]");
  const started = Date.now() - 1000 * Number(clock.dataset.clock);
  setInterval(() => {
    const seconds = Math.round((Date.now() - started) / 1000);
    clock.textContent = Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
  }, 1000);
  const lines = page.querySelector("[data-lines]");
  setInterval(async () => {
    const reply = await fetch(page.dataset.wait).catch(() => null);
    if (!reply || !reply.ok) return;
    const now = await reply.json();
    if (now.ready !== false) {
      location.replace(page.dataset.then);
      return;
    }
    page.querySelector("[data-title]").textContent = now.title;
    page.querySelector("[data-first]").textContent = now.first;
    now.lines.slice(lines.children.length).forEach((text) => {
      const line = document.createElement("li");
      line.textContent = text;
      lines.append(line);
    });
  }, 1500);
}

// The same behind a page the person is busy with: one line, which never gets in the way.
function meanwhile(line) {
  const timer = setInterval(async () => {
    const reply = await fetch(line.dataset.meanwhile).catch(() => null);
    if (!reply || !reply.ok) return;
    const now = await reply.json();
    line.textContent = now.meanwhile || "";
    line.classList.toggle("at-work", now.working === true);
    if (!now.working) clearInterval(timer);
  }, 3000);
}

// Choosing a value in a field also picks the option it belongs to.
function picks(field) {
  field.addEventListener("input", () => { document.getElementById(field.dataset.picks).checked = true; });
}

// A letter keeps its links behind their words; a program that takes plain text only gets the plain version.
function copy(button) {
  button.addEventListener("click", async () => {
    const shown = document.getElementById(button.dataset.copy);
    const plain = document.getElementById(button.dataset.plain);
    if (plain && window.ClipboardItem) {
      const kinds = { "text/html": shown.innerHTML, "text/plain": plain.textContent };
      const parts = Object.entries(kinds).map(([type, text]) => [type, new Blob([text], { type })]);
      await navigator.clipboard.write([new ClipboardItem(Object.fromEntries(parts))]);
    } else {
      await navigator.clipboard.writeText((plain || shown).textContent);
    }
    button.textContent = "Copied";
  });
}

fitAll(document);
document.querySelectorAll("[data-picks]").forEach(picks); // before the preview reads the form
document.querySelectorAll("form[data-preview]").forEach(livePreview);
document.querySelectorAll("form[data-busy]").forEach(busy);
document.querySelectorAll("[data-pulse]").forEach(watch);
document.querySelectorAll("[data-wait]").forEach(wait);
document.querySelectorAll("[data-meanwhile]").forEach(meanwhile);
document.querySelectorAll("[data-copy]").forEach(copy);
