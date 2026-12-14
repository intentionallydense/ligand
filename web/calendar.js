import { escapeHtml, normalizeSlug, slugToTitle } from "./markdown.js";

const MONTH_NAMES = [
  "January", "February", "March", "April", "May", "June",
  "July", "August", "September", "October", "November", "December",
];
const DOW = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

function formatEventTime(evt) {
  if (evt.all_day) return "All day";
  try {
    const s = new Date(evt.start).toISOString().slice(11, 16);
    const e = evt.end ? new Date(evt.end).toISOString().slice(11, 16) : "";
    return e ? `${s}–${e} UTC` : `${s} UTC`;
  } catch (_) {
    return "";
  }
}

export async function renderCalendarView(container, ctx) {
  const { state, api, navigate, setContextPill, openRedlinkSheet } = ctx;
  const year = state.calYear;
  const month = state.calMonth; // 0-indexed

  const startOfMonth = new Date(Date.UTC(year, month, 1));
  const endOfMonth = new Date(Date.UTC(year, month + 1, 0, 23, 59, 59));
  const data = await api.getCalendarEvents(startOfMonth.toISOString(), endOfMonth.toISOString());
  const sources = data?.sources || [];
  const events = (data?.events || []).slice().sort((a, b) => String(a.start).localeCompare(String(b.start)));
  const sourceById = new Map(sources.map((s) => [s.id, s]));

  // Build Monday-first 6-week calendar cells
  const firstDowMon0 = (startOfMonth.getUTCDay() + 6) % 7;
  const gridStart = new Date(Date.UTC(year, month, 1 - firstDowMon0));
  const todayKey = new Date().toISOString().slice(0, 10);

  const eventsByDay = new Map();
  for (const ev of events) {
    const dayKey = String(ev.start || "").slice(0, 10);
    if (!eventsByDay.has(dayKey)) eventsByDay.set(dayKey, []);
    eventsByDay.get(dayKey).push(ev);
  }

  const cells = [];
  for (let i = 0; i < 42; i++) {
    const d = new Date(gridStart.getTime() + i * 86400000);
    const key = d.toISOString().slice(0, 10);
    const inMonth = d.getUTCMonth() === month;
    const isToday = key === todayKey;
    const dayEvents = eventsByDay.get(key) || [];
    const pills = dayEvents
      .map(
        (ev) =>
          `<div class="cal-evt-pill" data-jump-evt="${escapeHtml(ev.id)}" title="${escapeHtml(ev.title)}">${escapeHtml(
            ev.all_day ? "● " : `${String(ev.start).slice(11, 16)} `
          )}${escapeHtml(ev.title)}</div>`
      )
      .join("");
    cells.push(`
      <div class="cal-cell ${inMonth ? "" : "outside"}">
        <div><span class="cal-day-num ${isToday ? "today" : ""}">${d.getUTCDate()}</span></div>
        ${pills}
      </div>
    `);
  }

  const sourcesHtml = sources
    .map(
      (s) =>
        `<span class="chip">${escapeHtml(s.label)} <span style="color:var(--muted);">(${escapeHtml(s.kind)})</span></span>`
    )
    .join(" ");

  const agendaHtml = events
    .filter((ev) => {
      const d = new Date(ev.start);
      return d.getUTCFullYear() === year && d.getUTCMonth() === month;
    })
    .map((ev) => {
      const src = sourceById.get(ev.source);
      const slug = ev.linked_wiki_slug ? normalizeSlug(ev.linked_wiki_slug) : "";
      const slugExists = slug ? state.knownWikiSlugs.has(slug) : false;
      const wikiLinkHtml = slug
        ? `<a href="#/wiki/${encodeURIComponent(slug)}" class="wikilink ${slugExists ? "" : "redlink"}" data-cal-slug="${escapeHtml(
            slug
          )}" data-exists="${slugExists ? "1" : "0"}">[[${escapeHtml(slugToTitle(slug))}]]</a>`
        : "";
      return `
        <div class="agenda-card" id="evt-card-${escapeHtml(ev.id)}">
          <div>
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <strong style="font-size:15px;">${escapeHtml(ev.title)}</strong>
              <span class="chip">${escapeHtml(String(ev.start).slice(0, 10))} · ${escapeHtml(formatEventTime(ev))}</span>
              ${ev.location ? `<span class="chip">📍 ${escapeHtml(ev.location)}</span>` : ""}
              ${src ? `<span class="chip">${escapeHtml(src.label)}</span>` : ""}
              ${
                ev.untrusted_notes
                  ? `<span class="chip warn" title="External ICS body: reading notes into a session sets the per-turn taint bit">external ICS notes (taints session)</span>`
                  : ""
              }
            </div>
            ${wikiLinkHtml ? `<div style="margin-top:6px;font-size:13.5px;">Linked wiki page: ${wikiLinkHtml}</div>` : ""}
          </div>
          <div style="display:flex;gap:6px;align-items:center;">
            <button type="button" class="secondary-btn compact-btn" data-ask-cal="${escapeHtml(ev.id)}">📎 Ask Harness</button>
          </div>
        </div>
      `;
    })
    .join("");

  container.innerHTML = `
    <div class="calendar-shell">
      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;">
        <div style="display:flex;align-items:center;gap:8px;">
          <button type="button" class="secondary-btn compact-btn" id="cal-prev">← Prev</button>
          <h1 style="margin:0;font-family:var(--serif);font-size:1.6rem;font-weight:400;min-width:190px;text-align:center;">
            ${MONTH_NAMES[month]} ${year}
          </h1>
          <button type="button" class="secondary-btn compact-btn" id="cal-next">Next →</button>
          <button type="button" class="ghost-btn compact-btn" id="cal-today">Today</button>
        </div>
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
          ${sourcesHtml}
        </div>
      </div>

      <div class="cal-grid">
        ${DOW.map((d) => `<div class="cal-dow">${d}</div>`).join("")}
        ${cells.join("")}
      </div>

      <div>
        <h2 style="font-size:14px;text-transform:uppercase;letter-spacing:0.05em;color:var(--muted);margin:8px 0 10px;">
          ${MONTH_NAMES[month]} Agenda
        </h2>
        <div class="agenda-list">
          ${agendaHtml || `<div style="color:var(--muted);">No events scheduled in ${MONTH_NAMES[month]} ${year}.</div>`}
        </div>
      </div>
    </div>
  `;

  container.querySelector("#cal-prev")?.addEventListener("click", () => {
    if (state.calMonth === 0) {
      state.calMonth = 11;
      state.calYear -= 1;
    } else {
      state.calMonth -= 1;
    }
    renderCalendarView(container, ctx);
  });

  container.querySelector("#cal-next")?.addEventListener("click", () => {
    if (state.calMonth === 11) {
      state.calMonth = 0;
      state.calYear += 1;
    } else {
      state.calMonth += 1;
    }
    renderCalendarView(container, ctx);
  });

  container.querySelector("#cal-today")?.addEventListener("click", () => {
    const now = new Date();
    state.calYear = now.getUTCFullYear();
    state.calMonth = now.getUTCMonth();
    renderCalendarView(container, ctx);
  });

  container.querySelectorAll("[data-jump-evt]").forEach((el) => {
    el.addEventListener("click", () => {
      const id = el.getAttribute("data-jump-evt");
      document.getElementById(`evt-card-${id}`)?.scrollIntoView({ behavior: "smooth", block: "center" });
    });
  });

  container.querySelectorAll("[data-cal-slug]").forEach((a) => {
    if (a.getAttribute("data-exists") === "0") {
      a.addEventListener("click", (e) => {
        e.preventDefault();
        openRedlinkSheet(a.getAttribute("data-cal-slug"));
      });
    }
  });

  container.querySelectorAll("[data-ask-cal]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-ask-cal");
      const ev = events.find((x) => x.id === id);
      if (!ev) return;
      setContextPill({
        view: "calendar",
        slug: ev.linked_wiki_slug || "",
        rev: "",
        selection: `${ev.title} (${String(ev.start).slice(0, 10)})`,
      });
      navigate("#/harness");
    });
  });
}
