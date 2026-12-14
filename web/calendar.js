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

function isEventEditable(ev, sourceById) {
  if (ev.editable === true) return true;
  if (ev.editable === false) return false;
  if (ev.source === "local") return true;
  const src = sourceById.get(ev.source);
  return src?.kind === "local";
}

function defaultDateForMonth(year, month) {
  const now = new Date();
  if (now.getUTCFullYear() === year && now.getUTCMonth() === month) {
    return now.toISOString().slice(0, 10);
  }
  return new Date(Date.UTC(year, month, 1)).toISOString().slice(0, 10);
}

function openCalendarEventModal(container, ctx, existingEvt = null) {
  const { state, api, openModal, closeModal } = ctx;
  const isEdit = Boolean(existingEvt);
  const initDate = existingEvt?.start
    ? String(existingEvt.start).slice(0, 10)
    : defaultDateForMonth(state.calYear, state.calMonth);
  const initAllDay = Boolean(existingEvt?.all_day);
  const initStartTime = !initAllDay && existingEvt?.start && String(existingEvt.start).length >= 16
    ? String(existingEvt.start).slice(11, 16)
    : "09:00";
  const initEndTime = !initAllDay && existingEvt?.end && String(existingEvt.end).length >= 16
    ? String(existingEvt.end).slice(11, 16)
    : "10:00";

  openModal(
    isEdit ? "Edit Calendar Event" : "New Calendar Event",
    `
      <form id="cal-evt-form" style="display:flex;flex-direction:column;gap:12px;">
        <div class="form-field">
          <label for="ce-title">Title</label>
          <input id="ce-title" class="form-input" type="text" value="${escapeHtml(existingEvt?.title || "")}" placeholder="e.g. Key handoff" required>
        </div>
        <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end;">
          <div class="form-field" style="flex:1;min-width:150px;">
            <label for="ce-date">Date (UTC)</label>
            <input id="ce-date" class="form-input" type="date" value="${escapeHtml(initDate)}" required>
          </div>
          <label style="display:inline-flex;align-items:center;gap:6px;padding-bottom:8px;font-size:13.5px;cursor:pointer;">
            <input id="ce-all-day" type="checkbox" ${initAllDay ? "checked" : ""}>
            All day
          </label>
        </div>
        <div id="ce-time-row" style="display:${initAllDay ? "none" : "flex"};gap:10px;flex-wrap:wrap;">
          <div class="form-field" style="flex:1;min-width:120px;">
            <label for="ce-start-time">Start time (UTC, optional)</label>
            <input id="ce-start-time" class="form-input" type="time" value="${escapeHtml(initStartTime)}">
          </div>
          <div class="form-field" style="flex:1;min-width:120px;">
            <label for="ce-end-time">End time (UTC, optional)</label>
            <input id="ce-end-time" class="form-input" type="time" value="${escapeHtml(initEndTime)}">
          </div>
        </div>
        <div class="form-field">
          <label for="ce-location">Location (optional)</label>
          <input id="ce-location" class="form-input" type="text" value="${escapeHtml(existingEvt?.location || "")}" placeholder="e.g. Terminal 2">
        </div>
        <div class="form-field">
          <label for="ce-slug">Linked wiki slug (optional)</label>
          <input id="ce-slug" class="form-input" type="text" value="${escapeHtml(existingEvt?.linked_wiki_slug || "")}" placeholder="e.g. Move_Checklist">
        </div>
        <div class="form-field">
          <label for="ce-notes">Notes (optional)</label>
          <textarea id="ce-notes" class="form-textarea" rows="3" placeholder="Additional context…">${escapeHtml(existingEvt?.notes || "")}</textarea>
        </div>
        <div id="cal-evt-err" class="notice-row warn hidden"></div>
        <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:4px;">
          <button type="button" class="secondary-btn" id="ce-cancel">Cancel</button>
          <button type="submit" class="primary-btn">${isEdit ? "Save Changes" : "Create Event"}</button>
        </div>
      </form>
    `
  );

  const allDayEl = document.getElementById("ce-all-day");
  const timeRowEl = document.getElementById("ce-time-row");
  allDayEl?.addEventListener("change", () => {
    if (timeRowEl) timeRowEl.style.display = allDayEl.checked ? "none" : "flex";
  });

  document.getElementById("ce-cancel")?.addEventListener("click", closeModal);
  document.getElementById("cal-evt-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const title = document.getElementById("ce-title").value.trim();
    const date = document.getElementById("ce-date").value.trim();
    const all_day = Boolean(allDayEl?.checked);
    const startTime = document.getElementById("ce-start-time").value.trim();
    const endTime = document.getElementById("ce-end-time").value.trim();
    const location = document.getElementById("ce-location").value.trim();
    const rawSlug = document.getElementById("ce-slug").value.trim();
    const notes = document.getElementById("ce-notes").value.trim();

    if (!title || !date) return;

    const start = all_day ? `${date}T00:00:00Z` : `${date}T${startTime || "09:00"}:00Z`;
    const end = all_day ? `${date}T23:59:59Z` : `${date}T${endTime || startTime || "09:00"}:00Z`;
    const payload = {
      title,
      start,
      end,
      all_day,
      location,
      linked_wiki_slug: rawSlug ? normalizeSlug(rawSlug) : null,
      notes,
    };

    try {
      if (isEdit) {
        await api.updateCalendarEvent(existingEvt.id, payload);
      } else {
        await api.createCalendarEvent({ source: "local", ...payload });
      }
      closeModal();
      await renderCalendarView(container, ctx);
    } catch (err) {
      const errEl = document.getElementById("cal-evt-err");
      if (errEl) {
        errEl.textContent = err.message || "Failed to save event";
        errEl.classList.remove("hidden");
      }
    }
  });
}

export async function renderCalendarView(container, ctx) {
  const { state, api, navigate, setContextPill, openRedlinkSheet } = ctx;
  const year = state.calYear;
  const month = state.calMonth; // 0-indexed

  const startOfMonth = new Date(Date.UTC(year, month, 1));
  const endOfMonth = new Date(Date.UTC(year, month + 1, 0, 23, 59, 59));
  let data = null;
  let calendarUnavailable = false;
  try {
    data = await api.getCalendarEvents(startOfMonth.toISOString(), endOfMonth.toISOString());
  } catch (err) {
    if (err?.status === 404) {
      calendarUnavailable = true;
      data = { sources: [], events: [] };
    } else {
      container.innerHTML = `<div class="calendar-shell"><div class="notice-row warn">Could not load calendar: ${escapeHtml(err.message)}</div></div>`;
      return;
    }
  }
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
      const editable = isEventEditable(ev, sourceById);
      const slug = ev.linked_wiki_slug ? normalizeSlug(ev.linked_wiki_slug) : "";
      const slugExists = slug ? state.knownWikiSlugs.has(slug) : false;
      const wikiLinkHtml = slug
        ? `<a href="#/wiki/${encodeURIComponent(slug)}" class="wikilink ${slugExists ? "" : "redlink"}" data-cal-slug="${escapeHtml(
            slug
          )}" data-exists="${slugExists ? "1" : "0"}">[[${escapeHtml(slugToTitle(slug))}]]</a>`
        : "";
      const sourceLabel = src ? src.label : ev.source === "local" ? "Local" : "";
      return `
        <div class="agenda-card" id="evt-card-${escapeHtml(ev.id)}">
          <div>
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <strong style="font-size:15px;">${escapeHtml(ev.title)}</strong>
              <span class="chip">${escapeHtml(String(ev.start).slice(0, 10))} · ${escapeHtml(formatEventTime(ev))}</span>
              ${ev.location ? `<span class="chip">📍 ${escapeHtml(ev.location)}</span>` : ""}
              ${sourceLabel ? `<span class="chip">${escapeHtml(sourceLabel)}</span>` : ""}
              ${
                ev.untrusted_notes
                  ? `<span class="chip warn" title="External ICS body: reading notes into a session sets the per-turn taint bit">external ICS notes (taints session)</span>`
                  : ""
              }
            </div>
            ${ev.notes ? `<div style="margin-top:4px;font-size:13px;color:var(--text-secondary);white-space:pre-wrap;">${escapeHtml(ev.notes)}</div>` : ""}
            ${wikiLinkHtml ? `<div style="margin-top:6px;font-size:13.5px;">Linked wiki page: ${wikiLinkHtml}</div>` : ""}
          </div>
          <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
            ${
              editable
                ? `
                  <button type="button" class="secondary-btn compact-btn" data-edit-cal="${escapeHtml(ev.id)}">Edit</button>
                  <button type="button" class="danger-btn compact-btn" data-del-cal="${escapeHtml(ev.id)}">Delete</button>
                `
                : ""
            }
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
          <button type="button" class="primary-btn compact-btn" id="cal-new-event" ${calendarUnavailable ? "disabled" : ""}>+ New Event</button>
        </div>
      </div>
      ${
        calendarUnavailable
          ? `<div class="notice-row">Calendar backend endpoints are not active on this server yet — track dates in Wiki pages or Harness sessions in the meantime.</div>`
          : ""
      }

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

  container.querySelector("#cal-new-event")?.addEventListener("click", () => {
    openCalendarEventModal(container, ctx, null);
  });

  container.querySelectorAll("[data-edit-cal]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-edit-cal");
      const ev = events.find((x) => x.id === id);
      if (ev) openCalendarEventModal(container, ctx, ev);
    });
  });

  container.querySelectorAll("[data-del-cal]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.getAttribute("data-del-cal");
      const ev = events.find((x) => x.id === id);
      if (!ev) return;
      if (!window.confirm(`Delete event "${ev.title}"?`)) return;
      try {
        await api.deleteCalendarEvent(ev.id);
        await renderCalendarView(container, ctx);
      } catch (err) {
        window.alert(`Delete failed: ${err.message}`);
      }
    });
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
